"""Results page: folder tree, file list, preview, filters and the running total."""
import base64
from datetime import datetime, timedelta

from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from .model import KINDS, SORT_KEYS, STATUSES, Filter, Item, human
from .recover import RecoverDialog

PREVIEW_LIMIT = 15_000_000
TEXT = ("txt", "csv", "md", "html", "xml", "json", "ini", "log")
SIZES = [("Any size", 0), ("Over 100 KB", 10**5), ("Over 1 MB", 10**6), ("Over 10 MB", 10**7), ("Over 100 MB", 10**8)]
DATES = [("Any date", None), ("Last 7 days", 7), ("Last 30 days", 30), ("Last year", 365), ("Last 5 years", 1826)]
STATUS_ICON = {"Good": "emblem-ok-symbolic", "Poor": "dialog-warning-symbolic", "Unknown": "dialog-question-symbolic",
               "Recovered": "document-save-symbolic", "Incomplete": "dialog-warning-symbolic", "Failed": "dialog-error-symbolic"}


class ResultsPage(Adw.NavigationPage):
    def __init__(self, source, results, session, on_leave, on_pause=None):
        super().__init__(title=f"Found on {source.title}", tag="results", can_pop=False)
        self.source, self.results, self.session = source, results, session
        self.recover_dialog = None
        self.by_id = {i.id: i for i in results.items}
        self.filter, self.folder = Filter(), None
        self.sort, self.descending = "name", False
        self.on_pause, self.running = on_pause, True
        self.bound_status = {}
        self.bound_files, self.bound_folders = {}, {}   # visible rows, so ticks can be redrawn
        self.updating = False

        self.store = Gio.ListStore()
        self.selection = Gtk.MultiSelection(model=self.store)
        self.selection.connect("selection-changed", lambda *_: self.update_preview())

        header = Adw.HeaderBar()
        self.tree_button = Gtk.ToggleButton(icon_name="sidebar-show-symbolic", active=True, tooltip_text="Show folders")
        self.tree_button.connect("toggled", self.on_tree_toggled)
        self.preview_button = Gtk.ToggleButton(icon_name="sidebar-show-right-symbolic", active=True, tooltip_text="Show preview")
        leave = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="New scan")
        leave.connect("clicked", lambda *_: on_leave())
        header.pack_start(leave)
        header.pack_start(self.tree_button)
        header.pack_end(self.preview_button)

        self.files = self.build_files()
        self.empty = Adw.StatusPage(icon_name="edit-find-symbolic", title="No files to show",
                                    description="Change the filters or choose another folder")
        self.stack = Gtk.Stack(hexpand=True)
        self.stack.add_named(Gtk.ScrolledWindow(child=self.files), "files")
        self.stack.add_named(self.empty, "empty")

        self.tree_panel = Gtk.ScrolledWindow(child=self.build_tree(), width_request=200)
        self.preview_panel = self.build_preview()
        self.preview_button.bind_property("active", self.preview_panel, "visible")
        right = Gtk.Paned(start_child=self.stack, end_child=self.preview_panel, resize_end_child=False,
                          shrink_start_child=False, shrink_end_child=False)
        panes = Gtk.Paned(start_child=self.tree_panel, end_child=right, position=250, resize_start_child=False,
                          shrink_start_child=False, shrink_end_child=False, vexpand=True)

        view = Adw.ToolbarView(content=panes, bottom_bar_style=Adw.ToolbarStyle.RAISED)
        view.add_top_bar(header)
        view.add_top_bar(self.build_filters())
        view.add_top_bar(self.build_activity())
        view.add_bottom_bar(self.build_bottom())
        self.set_child(view)
        self.refresh()

    # ---- building

    def build_filters(self):
        bar = Gtk.Box(spacing=8, css_classes=["filterbar"])
        self.search = Gtk.SearchEntry(placeholder_text="Name or folder", hexpand=True)
        self.search.connect("search-changed", self.on_filter)
        bar.append(self.search)

        def drop(labels, tip):
            d = Gtk.DropDown.new_from_strings(labels)
            d.set_tooltip_text(tip)
            d.connect("notify::selected", self.on_filter)
            bar.append(d)
            return d
        self.kind = drop(["All types", *KINDS, "Other"], "File type")
        self.status = drop(["Any status", *STATUSES], "Chance of recovery, or the outcome after saving")
        self.size = drop([s for s, _ in SIZES], "Size")
        self.date = drop([d for d, _ in DATES], "Modified date. Files with no known date are hidden when this is set")
        self.system = Gtk.CheckButton(label="System files", tooltip_text="Show the filesystem’s own files, such as $MFT")
        self.system.connect("toggled", self.on_filter)
        bar.append(self.system)
        return bar

    def build_activity(self):
        self.stage = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.bar = Gtk.ProgressBar(hexpand=True, valign=Gtk.Align.CENTER)
        self.spinner = Adw.Spinner()
        self.pause = Gtk.Button(label="Pause")
        self.pause.connect("clicked", self.on_pause_clicked)
        self.activity = Gtk.Box(spacing=12, css_classes=["filterbar"])
        for w in (self.spinner, self.stage, self.bar, self.pause):
            self.activity.append(w)
        self.stage.set_text("Starting…")
        return self.activity

    def build_bottom(self):
        bar = Gtk.Box(spacing=8, css_classes=["bottombar"])
        self.total = Gtk.Label(hexpand=True, xalign=0, ellipsize=Pango.EllipsizeMode.END)
        select = Gtk.Button(label="Tick All Shown")
        select.connect("clicked", lambda *_: self.tick(list(self.store)))
        clear = Gtk.Button(label="Clear Ticks")
        clear.connect("clicked", lambda *_: self.tick(list(self.results.items), False))
        self.recover = Gtk.Button(label="Recover…", css_classes=["suggested-action"])
        self.recover.connect("clicked", lambda *_: self.open_recover())
        for w in (self.total, select, clear, self.recover):
            bar.append(w)
        return bar

    def tree_rows(self):
        def children(node):
            found = [n for n in node.children.values() if n.total or not self.filter.hide_system]
            if not found:
                return None
            store = Gio.ListStore()
            store.splice(0, 0, sorted(found, key=lambda n: n.name.lower()))
            return store
        roots = Gio.ListStore()
        roots.append(self.results.root)
        rows = Gtk.TreeListModel.new(roots, False, False, children)
        i = 0                               # open the first two levels
        while (row := rows.get_row(i)) and i < 200:
            if row.get_depth() < 2:
                row.set_expanded(True)
            i += 1
        return rows

    def build_tree(self):
        self.chosen = Gtk.SingleSelection(model=self.tree_rows())
        self.chosen.connect("notify::selected-item", self.on_folder)

        factory = Gtk.SignalListItemFactory()

        def setup(_, li):
            box = Gtk.Box(spacing=6)
            check = Gtk.CheckButton(tooltip_text="Tick everything shown in this folder")
            check.connect("toggled", self.on_folder_tick, li)
            box.append(check)
            box.append(Gtk.Image())
            box.append(Gtk.Label(ellipsize=Pango.EllipsizeMode.END, xalign=0))
            li.set_child(Gtk.TreeExpander(child=box))

        def bind(_, li):
            row = li.get_item()
            node, expander = row.get_item(), li.get_child()
            expander.set_list_row(row)
            check = expander.get_child().get_first_child()
            icon, label = check.get_next_sibling(), expander.get_child().get_last_child()
            icon.set_from_icon_name("folder-symbolic" if node.parent else "drive-harddisk-symbolic")
            label.set_text(node.name)
            self.bound_folders[li] = (check, node)
            self.draw_folder(check, node)
        factory.connect("setup", setup)
        factory.connect("bind", bind)
        factory.connect("unbind", lambda _, li: self.bound_folders.pop(li, None))
        return Gtk.ListView(model=self.chosen, factory=factory, css_classes=["navigation-sidebar"])

    def build_files(self):
        view = Gtk.ColumnView(model=self.selection, show_row_separators=True, css_classes=["data-table"])

        tick = Gtk.SignalListItemFactory()

        def setup(_, li):
            check = Gtk.CheckButton()
            check.connect("toggled", self.on_file_tick, li)
            li.set_child(check)

        def bind(_, li):
            self.bound_files[li] = (li.get_child(), li.get_item())
            self.draw_file(*self.bound_files[li])
        tick.connect("setup", setup)
        tick.connect("bind", bind)
        tick.connect("unbind", lambda _, li: self.bound_files.pop(li, None))
        view.append_column(Gtk.ColumnViewColumn(factory=tick))

        self.columns = {}

        def column(key, title, text, width=None, expand=False, right=False):
            f = Gtk.SignalListItemFactory()

            def bind_text(_, li):
                label = li.get_child()
                label.set_text(text(li.get_item()))
                label.set_tooltip_text(text(li.get_item()) if expand else None)
            f.connect("setup", lambda _, li: li.set_child(Gtk.Label(
                xalign=1 if right else 0, ellipsize=Pango.EllipsizeMode.END)))
            f.connect("bind", bind_text)
            self.add_column(view, key, title, f, width, expand)

        column("name", "Name", lambda i: i.name, 200)
        column("kind", "Type", lambda i: f"{i.ext.upper()} file" if i.ext and len(i.ext) < 6 else "File", 85)
        column("folder", "Folder", lambda i: i.folder or "—", expand=True)

        f = Gtk.SignalListItemFactory()

        def setup_status(_, li):
            box = Gtk.Box(spacing=6)
            box.append(Gtk.Image())
            box.append(Gtk.Label(xalign=0))
            li.set_child(box)

        def bind_status(_, li):
            self.bound_status[li] = (li.get_child(), li.get_item())
            draw_status(*self.bound_status[li])

        def draw_status(box, i):
            box.get_first_child().set_from_icon_name(STATUS_ICON[i.status])
            box.get_last_child().set_text(i.status)
            box.set_css_classes([f"status-{i.status.lower()}"])
            box.set_tooltip_text(i.reason)
        f.connect("setup", setup_status)
        self.draw_status = draw_status
        f.connect("bind", bind_status)
        f.connect("unbind", lambda _, li: self.bound_status.pop(li, None))
        self.add_column(view, "status", "Status", f, 115)

        column("size", "Size", lambda i: human(i.size), 90, right=True)
        column("modified", "Modified", lambda i: i.modified.strftime("%Y-%m-%d %H:%M") if i.modified else "—", 140)

        # GTK draws the sort arrows; the sorting itself is done in model.py, which is far faster
        view.sort_by_column(self.columns["name"], Gtk.SortType.ASCENDING)
        view.get_sorter().connect("changed", self.on_sort)

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self.on_key)
        view.add_controller(keys)
        return view

    def add_column(self, view, key, title, factory, width=None, expand=False):
        c = Gtk.ColumnViewColumn(title=title, factory=factory, resizable=True, expand=expand, id=key)
        if width:
            c.set_fixed_width(width)
        c.set_sorter(Gtk.CustomSorter.new(lambda *_: 0))
        view.append_column(c)
        self.columns[key] = c

    def build_preview(self):
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.SCALE_DOWN, vexpand=True)
        self.text = Gtk.TextView(editable=False, cursor_visible=False, css_classes=["textpreview"])
        self.message = Adw.StatusPage(css_classes=["compact"])
        self.preview = Gtk.Stack(vexpand=True)
        self.preview.add_named(self.message, "message")
        self.preview.add_named(self.picture, "picture")
        self.preview.add_named(Gtk.ScrolledWindow(child=self.text), "text")
        self.details = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True,
                                 margin_top=8, margin_bottom=12, margin_start=12, margin_end=12)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, width_request=280)
        box.append(self.preview)
        box.append(Gtk.Separator())
        box.append(self.details)
        self.update_preview()
        return box

    # ---- reacting

    def on_filter(self, *_):
        f = self.filter
        f.text = self.search.get_text().strip().lower()
        pick = lambda d: d.get_selected_item().get_string() if d.get_selected() else None
        f.kind, f.status = pick(self.kind), pick(self.status)
        f.min_size = SIZES[self.size.get_selected()][1]
        days = DATES[self.date.get_selected()][1]
        f.since = datetime.now() - timedelta(days=days) if days else None
        hide = not self.system.get_active()
        if hide != f.hide_system:           # system-only folders come and go with this option
            f.hide_system = hide
            self.chosen.set_model(self.tree_rows())
        self.refresh()

    def on_folder(self, chosen, _):
        if self.updating:
            return
        row = chosen.get_selected_item()
        self.folder = row.get_item() if row else None
        self.refresh()

    def on_tree_toggled(self, button):
        self.tree_panel.set_visible(button.get_active())
        self.refresh()

    def on_sort(self, sorter, _):
        column = sorter.get_primary_sort_column()
        self.sort = column.get_id() if column else "name"
        self.descending = bool(column) and sorter.get_primary_sort_order() == Gtk.SortType.DESCENDING
        self.refresh()

    def on_file_tick(self, check, li):
        if not self.updating and li.get_item():
            self.tick([li.get_item()], check.get_active())

    def on_folder_tick(self, check, li):
        if self.updating or not li.get_item():
            return
        node = li.get_item().get_item()
        items = list(filter(self.filter.accepts, node.all_items()))
        # everything shown already ticked: untick it, otherwise tick the rest
        self.tick(items, not all(i.ticked for i in items))

    def on_key(self, _, key, _code, _state):
        if key != Gdk.KEY_space:
            return False
        items = self.selected()
        if items:
            self.tick(items, not all(i.ticked for i in items))
        return True

    # ---- updating

    def selected(self):
        bits = self.selection.get_selection()
        return [self.store.get_item(bits.get_nth(n)) for n in range(bits.get_size())]

    def visible_folder(self):
        return self.folder if self.tree_button.get_active() else None

    def refresh(self):
        shown = self.results.shown(self.filter, self.visible_folder(), self.sort, self.descending)
        self.store.splice(0, self.store.get_n_items(), shown)
        self.stack.set_visible_child_name("files" if shown else "empty")
        self.update_total()
        self.update_preview()

    def tick(self, items, on=True):
        self.results.tick(items, on)
        for check, item in self.bound_files.values():
            self.draw_file(check, item)
        for check, node in self.bound_folders.values():
            self.draw_folder(check, node)
        self.update_total()

    def draw_file(self, check, item):
        self.updating = True
        check.set_active(item.ticked)
        self.updating = False

    def draw_folder(self, check, node):
        self.updating = True
        check.set_inconsistent(node.state == "some")
        check.set_active(node.state == "all")
        self.updating = False

    def update_total(self):
        r, shown = self.results, self.store.get_n_items()
        text = f"{len(r.items):,} found · {shown:,} shown · {r.ticked_count:,} ticked"
        if r.ticked_count:
            text += f", {human(r.ticked_size)}"
            hidden = r.ticked_count - sum(i.ticked for i in self.store)
            if hidden:
                text += f" ({hidden:,} not in this view)"
        self.total.set_text(text)
        self.recover.set_sensitive(r.ticked_count > 0)

    def show_message(self, icon, title, description=""):
        self.message.set_icon_name(icon)
        self.message.set_title(title)
        self.message.set_description(description)
        self.preview.set_visible_child_name("message")

    def update_preview(self):
        if not hasattr(self, "details"):
            return
        bits = self.selection.get_selection()
        if bits.get_size() != 1:
            self.details.set_text("")
            n = bits.get_size()
            self.show_message("view-reveal-symbolic", f"{n:,} files selected" if n else "Preview",
                              "Press Space to tick them" if n else "Select a file to see it here")
            return
        i = self.store.get_item(bits.get_nth(0))
        self.show_details(i)
        picture = i.kind == "Pictures" and i.size <= PREVIEW_LIMIT
        if picture or i.ext in TEXT:
            self.show_message("content-loading-symbolic", "Loading…")
            self.session.send("read", id=i.id, limit=PREVIEW_LIMIT if picture else 64_000)
        elif i.kind == "Pictures":
            self.show_message("text-x-generic-symbolic", "Too large to preview")
        else:
            self.show_message("text-x-generic-symbolic", "No preview for this file")
            if i.reason.startswith("Not checked"):
                self.session.send("read", id=i.id, limit=PREVIEW_LIMIT)

    def show_details(self, i):
        self.details.set_text("\n".join((
            i.name, f"Folder: {i.folder or '—'}", f"Size: {human(i.size)} ({i.size:,} bytes)",
            f"Modified: {i.modified:%Y-%m-%d %H:%M}" if i.modified else "Modified: not known",
            f"Status: {i.status}. {i.reason}", f"Found by: {', '.join(i.engines)}")))

    # ---- messages from the scanner

    def on_pause_clicked(self, _):
        self.pause.set_sensitive(False)
        self.on_pause(self.running)

    def on_progress(self, msg):
        self.set_activity(True, f"{msg['stage']}: {msg['text']}" if msg.get("text") else msg["stage"], msg.get("fraction"))

    def set_activity(self, running, text, fraction=None):
        if running != self.running:
            self.pause.set_sensitive(True)
        self.running = running
        self.stage.set_text(text)
        self.stage.set_tooltip_text(text)
        self.spinner.set_visible(running)
        self.bar.set_visible(fraction is not None)
        self.bar.set_fraction(fraction or 0)
        self.pause.set_label("Pause" if running else "Continue")

    def on_note(self, text):
        self.notes = [*getattr(self, "notes", []), text]
        self.activity.set_tooltip_text("\n".join(self.notes))

    def on_paused(self):
        self.set_activity(False, "Paused")
        self.pause.set_sensitive(True)

    def on_scanned(self):
        self.set_activity(False, "Scan finished")
        self.pause.set_visible(False)

    def on_items(self, items):
        """New files: slot them in without disturbing the selection or scrolling."""
        new = [Item(**i) for i in items]
        for i in new:
            self.by_id[i.id] = i
        self.place(new)

    def on_updates(self, msg):
        moved = []
        for d in msg["items"]:
            i = self.by_id.get(d["id"])
            if i is None:
                continue
            if (d["name"], i.named) != (i.name, d["named"]):     # a nameless file whose type is now known
                ticked = i.ticked
                self.take_out(i)
                i.set(**d)
                moved.append((i, ticked))
            else:
                i.status, i.reason, i.engines = d["status"], d["reason"], tuple(d["engines"])
        self.place([i for i, _ in moved])
        self.tick([i for i, t in moved if t])
        for id, keep in msg["dropped"]:     # the same file found twice
            i, other = self.by_id.pop(id, None), self.by_id.get(keep)
            if i:
                ticked = i.ticked
                self.take_out(i)
                if ticked and other:
                    self.tick([other])
        self.redraw_status()
        self.update_total()

    def take_out(self, i):
        found, at = self.store.find(i)
        if found:
            self.store.remove(at)
        self.results.remove(i)

    def place(self, items):
        if not items:
            return
        for i in items:
            self.results.add(i)
        folder = self.visible_folder()
        def inside(i):
            n = i.node
            while n and n is not folder:
                n = n.parent
            return n is folder
        shown = [i for i in items if self.filter.accepts(i) and (folder is None or inside(i))]
        if len(shown) > 500 and not self.selection.get_selection().get_size():
            self.refresh()                  # quicker for a big delivery
        else:
            key = SORT_KEYS[self.sort]
            for i in shown:
                k, lo, hi = key(i), 0, self.store.get_n_items()
                while lo < hi:
                    mid = (lo + hi) // 2
                    other = key(self.store.get_item(mid))
                    if (other >= k) if self.descending else (other <= k):
                        lo = mid + 1
                    else:
                        hi = mid
                self.store.insert(lo, i)
            self.stack.set_visible_child_name("files" if self.store.get_n_items() else "empty")
        self.update_tree()
        self.tick([])                       # redraws ticks and totals

    def update_tree(self):
        """Rebuild the folder tree if folders have appeared or emptied, keeping what's open and chosen."""
        rows, open_nodes, shape, n = self.chosen.get_model(), set(), [], 0
        while row := rows.get_row(n):
            node = row.get_item()
            if row.get_expanded():
                open_nodes.add(node)
            kids = {c for c in node.children.values() if c.total or not self.filter.hide_system}
            shape.append(row.is_expandable() != bool(kids) or (row.get_expanded() and row.get_children().get_n_items() != len(kids)))
            n += 1
        if not any(shape):
            return
        chosen, self.updating = self.folder, True
        rows, n, at = self.tree_rows(), 0, 0
        while row := rows.get_row(n):
            if row.get_item() in open_nodes:
                row.set_expanded(True)
            if row.get_item() is chosen:
                at = n
            n += 1
        self.chosen.set_model(rows)
        self.chosen.set_selected(at)
        self.updating = False
        if chosen and self.chosen.get_selected_item().get_item() is not chosen:
            self.on_folder(self.chosen, None)

    def on_data(self, msg):
        i = self.by_id.get(msg["id"])
        bits = self.selection.get_selection()
        if i is None or bits.get_size() != 1 or self.store.get_item(bits.get_nth(0)) is not i:
            return                          # another file has been selected since
        self.show_details(i)
        data = base64.b64decode(msg["data"])
        if i.kind == "Pictures":
            try:
                self.picture.set_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(data)))
                self.preview.set_visible_child_name("picture")
            except GLib.Error:
                self.show_message("image-missing-symbolic", "Can’t show this picture", "The file may be damaged")
        elif i.ext in TEXT:
            self.text.get_buffer().set_text(data.decode("utf-8", "replace").replace("\0", "�"))
            self.preview.set_visible_child_name("text")

    def on_saved(self, msg):
        for id, outcome, reason in msg["results"]:
            i = self.by_id.get(id)
            if i is None:
                continue
            i.status, i.reason = outcome, reason
        self.redraw_status()
        if self.recover_dialog:
            self.recover_dialog.on_progress(msg)

    def redraw_status(self):
        for box, item in self.bound_status.values():
            self.draw_status(box, item)

    def open_recover(self):
        self.recover_dialog = RecoverDialog(self.source, self.results, self.session)
        self.recover_dialog.present(self)

    def on_finished(self, msg):
        if self.recover_dialog:
            self.recover_dialog.on_finished(msg)

    def on_error(self, text):
        if self.recover_dialog and self.recover_dialog.busy:
            self.recover_dialog.on_failed(text)
        else:
            self.show_message("dialog-warning-symbolic", "Can’t read this file", GLib.markup_escape_text(text))
