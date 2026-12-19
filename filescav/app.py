"""Application, start page and scan page."""
import os
import time
from dataclasses import asdict

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from . import disks, store
from .model import Item, Results, human
from .results import ResultsPage
from .session import Session

CASES = {
    "deleted": ("Files were deleted", "Looks for names and folders first, then for lost content"),
    "formatted": ("The drive was formatted, or a partition is missing", "Searches for the old folders, then for lost content"),
    "failing": ("The disk is failing", "Copies the disk to an image first, then recovers from the copy"),
}
CSS = """
.status-good, .status-recovered { color: @success_color; } .status-unknown { opacity: .65; }
.status-poor, .status-failed { color: @error_color; } .status-incomplete { color: @warning_color; }
.filterbar { padding: 6px 12px; } .bottombar { padding: 8px 12px; }
.textpreview { font-family: monospace; font-size: .85em; padding: 8px; }
"""


class StartPage(Adw.NavigationPage):
    def __init__(self, on_scan, on_continue):
        super().__init__(title="FileScav", tag="start")
        self.on_continue = on_continue
        self.on_scan, self.source, self.images, self.checks = on_scan, None, [], {}
        header = Adw.HeaderBar()
        image = Gtk.Button(label="Open Image…", tooltip_text="Recover from a disk image file")
        image.connect("clicked", self.on_open_image)
        reload = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Look for disks again")
        reload.connect("clicked", lambda *_: self.load())
        saved = Gtk.Button(label="Open Saved Scan…", tooltip_text="Open a scan saved in a folder you chose")
        saved.connect("clicked", self.on_open_saved)
        header.pack_start(image)
        header.pack_start(saved)
        header.pack_end(reload)

        self.hint = Gtk.Label(wrap=True, css_classes=["dim-label"])
        self.scan = Gtk.Button(label="Scan", halign=Gtk.Align.CENTER, css_classes=["pill", "suggested-action"])
        self.scan.connect("clicked", lambda *_: self.on_scan(self.source, self.case()))
        self.view = Adw.ToolbarView()
        self.view.add_top_bar(header)
        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=10, margin_bottom=14,
                         margin_start=12, margin_end=12)
        bottom.append(self.hint)
        bottom.append(self.scan)
        self.view.add_bottom_bar(bottom)
        self.set_child(self.view)
        self.cases = {}
        self.load()

    def load(self):
        case, chosen = self.case() if self.cases else "deleted", self.source.path if self.source else None
        self.source, self.checks, self.cases = None, {}, {}
        page = Adw.PreferencesPage()
        if scans := store.saved_scans():
            page.add(self.saved_group(scans))

        what = Adw.PreferencesGroup(title="What happened?")
        group = None
        for key, (title, sub) in CASES.items():
            row = Adw.ActionRow(title=title, subtitle=sub)
            check = Gtk.CheckButton(group=group, valign=Gtk.Align.CENTER, active=key == case)
            group = group or check
            check.connect("toggled", lambda c: c.get_active() and self.update())
            row.add_prefix(check)
            row.set_activatable_widget(check)
            what.add(row)
            self.cases[key] = check
        page.add(what)

        try:
            groups = disks.list_disks()
        except Exception as e:
            groups = []
            page.add(Adw.PreferencesGroup(title="Disks can’t be listed", description=GLib.markup_escape_text(str(e))))
        if self.images:
            groups.insert(0, ("Image files", self.images))
        group = None
        for title, rows in groups:
            box = Adw.PreferencesGroup(title=GLib.markup_escape_text(title))
            for s in rows:
                row = Adw.ActionRow(title=s.title, subtitle=s.details, use_markup=False)
                check = Gtk.CheckButton(group=group, valign=Gtk.Align.CENTER)
                group = group or check
                check.connect("toggled", self.on_source, s)
                row.add_prefix(Gtk.Image(icon_name="drive-harddisk-symbolic" if s.is_disk else "drive-multidisk-symbolic"
                                         if s.is_image else "folder-symbolic"))
                row.add_prefix(check)
                row.set_activatable_widget(check)
                box.add(row)
                self.checks[s.path] = check
            page.add(box)
        self.view.set_content(page)
        if chosen in self.checks:
            self.checks[chosen].set_active(True)
        self.update()

    def saved_group(self, scans):
        box = Adw.PreferencesGroup(title="Saved scans")
        for folder, meta in scans:
            done = {"done": "finished", "copy": "copying was paused"}.get(meta["stage"], "paused")
            when = time.strftime("%d %b %Y, %H:%M", time.localtime(meta["time"]))
            row = Adw.ActionRow(title=meta["source"]["title"], use_markup=False,
                                subtitle=f"{human(meta['source']['size'])} · {meta['count']:,} files · {done} · {when}")
            remove = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, css_classes=["flat"],
                                tooltip_text="Delete this saved scan")
            remove.connect("clicked", self.on_delete, folder, meta)
            go = Gtk.Button(label="Open" if meta["stage"] == "done" else "Continue", valign=Gtk.Align.CENTER)
            go.connect("clicked", lambda *_, f=folder: self.on_continue(f))
            row.add_suffix(remove)
            row.add_suffix(go)
            box.add(row)
        return box

    def on_delete(self, _, folder, meta):
        d = Adw.AlertDialog(heading="Delete this saved scan?",
                            body=f"You’d need to scan “{meta['source']['title']}” again. Files you’ve already recovered aren’t affected.")
        d.add_response("keep", "Keep")
        d.add_response("delete", "Delete")
        d.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        d.connect("response", lambda _, r: r == "delete" and (store.delete(folder), self.load()))
        d.present(self)

    def on_open_saved(self, _):
        def chosen(dialog, result):
            try:
                self.on_continue(dialog.select_folder_finish(result).get_path())
            except GLib.Error:
                pass
        Gtk.FileDialog(title="Choose the Saved Scan’s Folder").select_folder(self.get_root(), None, chosen)

    def case(self):
        return next(k for k, c in self.cases.items() if c.get_active())

    def on_source(self, check, source):
        if check.get_active():
            self.source = source
            self.update()

    def update(self):
        s, hint, ok = self.source, "", True
        if not s:
            hint, ok = "Choose the disk or partition your files were on.", False
        elif self.case() == "deleted" and s.is_disk:
            hint, ok = "For deleted files, choose the partition they were on rather than the whole disk.", False
        elif self.case() == "failing" and s.is_image:
            hint, ok = "This is already an image, so choose one of the other two.", False
        elif s.fs == "crypto_LUKS":
            hint, ok = "This partition is locked. Unlock it first, then refresh and choose the unlocked volume.", False
        elif s.mounts:
            hint = "This disk is in use. Anything written to it can destroy lost files, so unmount it first if you can."
        self.hint.set_text(hint)
        self.hint.set_visible(bool(hint))
        self.scan.set_sensitive(ok)

    def on_open_image(self, _):
        Gtk.FileDialog(title="Open a Disk Image").open(self.get_root(), None, self.on_image)

    def on_image(self, dialog, result):
        try:
            path = dialog.open_finish(result).get_path()
        except GLib.Error:
            return
        self.add_image(path)

    def add_image(self, path):
        if path not in self.checks:
            self.images.append(disks.image_source(path))
            self.load()
        self.checks[path].set_active(True)


class ScanPage(Adw.NavigationPage):
    def __init__(self, source, on_cancel, on_skip):
        super().__init__(title=f"Scanning {source.title}", tag="scan", can_pop=False)
        self.bar = Gtk.ProgressBar()
        self.text = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
        self.notes = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, css_classes=["dim-label"])
        self.stop = Gtk.Button(label="Skip This Step", sensitive=False, tooltip_text="Go straight to searching by content")
        self.stop.connect("clicked", lambda *_: (self.stop.set_sensitive(False), on_skip()))
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: on_cancel())
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        buttons.append(cancel)
        buttons.append(self.stop)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for w in (self.bar, self.text, buttons, self.notes):
            box.append(w)
        self.status = Adw.StatusPage(icon_name="system-search-symbolic", title="Opening the disk",
                                     description="Enter your password if asked. The disk is opened read-only.",
                                     child=Adw.Clamp(child=box, maximum_size=480))
        view = Adw.ToolbarView(content=self.status)
        view.add_top_bar(Adw.HeaderBar(show_back_button=False))
        self.set_child(view)
        self.known = False
        GLib.timeout_add(150, self.pulse)

    def pulse(self):
        if not self.get_root():
            return GLib.SOURCE_REMOVE
        if not self.known:
            self.bar.pulse()
        return GLib.SOURCE_CONTINUE

    def on_progress(self, msg):
        self.status.set_title(msg["stage"])
        self.status.set_description(None)
        self.known = msg.get("fraction") is not None
        if self.known:
            self.bar.set_fraction(msg["fraction"])
        self.text.set_text(msg.get("text") or "")
        self.stop.set_sensitive(msg["stage"].startswith(("Looking for names", "Searching for lost", "Reading the old")))

    def on_note(self, text):
        self.notes.set_text(f"{self.notes.get_text()}\n{text}".strip())


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="FileScav", default_width=1340, default_height=800)
        self.app, self.session, self.items, self.page, self.cookie = app, None, [], None, 0
        self.saving, self.ticks = False, set()
        self.nav = Adw.NavigationView()
        self.set_content(self.nav)
        self.start = StartPage(self.scan, self.open_saved)
        self.nav.add(self.start)
        self.connect("close-request", self.on_close)

    # ---- starting

    def scan(self, source, case):
        if case == "failing":
            dialog = Gtk.FileDialog(title="Choose Where to Save the Copy of the Disk")
            dialog.select_folder(self, None, lambda d, r: self.on_copy_folder(d, r, source))
        else:
            self.begin(source, case)

    def on_copy_folder(self, dialog, result, source):
        try:
            folder = dialog.select_folder_finish(result).get_path()
        except GLib.Error:
            return
        name = "".join(c if c.isalnum() else "-" for c in f"{source.serial or 'disk'}-{os.path.basename(source.path)}-{source.size}")
        image = os.path.join(folder, f"filescav-{name}.img")
        # an unfinished copy already takes up part of the space
        have = os.stat(image).st_blocks * 512 if os.path.exists(image) else 0
        problem = disks.destination_problem(folder, max(0, source.size - have), disks.device_number(source.path))
        if problem:
            self.alert("Can’t use that folder", problem)
        else:
            self.begin(source, "failing", image)

    def begin(self, source, case, image=None):
        """Work out where the scan can be saved, then start it."""
        home, origin = store.default_home(), disks.device_number(source.path)
        os.makedirs(home, mode=0o700, exist_ok=True)
        if disks.destination_problem(home, 0, origin) is None:
            self.start_scan(source, case, image, store.new_folder(home))
            return
        d = Adw.AlertDialog(heading="Where should this scan be saved?",
                            body="Your home folder is on the disk you’re scanning, so saving there could destroy lost files. "
                                 "Choose a folder on another disk to be able to continue this scan later.")
        d.add_response("no", "Don’t Save")
        d.add_response("yes", "Choose Folder…")
        d.set_response_appearance("yes", Adw.ResponseAppearance.SUGGESTED)
        d.set_close_response("cancel")

        def chosen(dialog, result):
            try:
                folder = dialog.select_folder_finish(result).get_path()
            except GLib.Error:
                return
            problem = disks.destination_problem(folder, 0, origin)
            if problem:
                self.alert("Can’t use that folder", problem)
            else:
                self.start_scan(source, case, image, store.new_folder(folder))

        def answered(_, r):
            if r == "yes":
                Gtk.FileDialog(title="Choose Where to Save the Scan").select_folder(self, None, chosen)
            elif r == "no":
                self.start_scan(source, case, image, None)
        d.connect("response", answered)
        d.present(self)

    def open_saved(self, folder):
        meta = store.read_meta(folder)
        if not meta:
            self.alert("No saved scan there", "Choose the folder whose name starts with “scan-”.")
            return
        was = meta["source"]
        source = disks.same_source(was)
        if meta["image"] and meta["stage"] != "copy":       # the copy is all that's needed now
            original = source
            if not os.path.exists(meta["image"]):
                self.alert("The copy of the disk is missing", f"Connect the disk that holds {meta['image']}.")
                return
            source = disks.image_source(meta["image"])
            source.title = was["title"]
            source.avoid = disks.device_number(original.path) if original else None
        if not source:
            self.alert("That disk isn’t connected", f"Connect the disk with “{was['title']}” ({human(was['size'])}), then try again.")
            return
        self.start_scan(source, meta["case"], meta["image"], folder, meta)

    def start_scan(self, source, case, image, save, meta=None):
        self.source, self.items, self.saving = source, [], bool(save)
        self.ticks = set(meta.get("ticks") or []) if meta else set()
        self.request = dict(case=case, image=image, save=save, source=asdict(source), resume=bool(meta), avoid=source.avoid)
        self.page = ScanPage(source, self.leave, lambda: self.session.send("stop"))
        self.nav.push(self.page)
        self.keep_awake(True)
        self.session = Session(source, self.on_event)

    def keep_awake(self, on):
        if on and not self.cookie:
            self.cookie = self.app.inhibit(self, Gtk.ApplicationInhibitFlags.SUSPEND, "Scanning a disk")
        elif not on and self.cookie:
            self.app.uninhibit(self.cookie)
            self.cookie = 0

    # ---- messages from the scanner

    def on_event(self, name, msg):
        waiting = isinstance(self.page, ScanPage)
        if name == "ready":
            self.session.send("scan", **self.request)
        elif name == "progress":
            self.page.on_progress(msg)
        elif name == "note":
            self.page.on_note(msg["text"])
        elif name == "items":
            if waiting:
                self.items += [Item(**i) for i in msg["items"]]
            else:
                self.page.on_items(msg["items"])
        elif name == "listed" and waiting:
            self.show_results()
        elif name == "updates" and not waiting:
            self.page.on_updates(msg)
        elif name == "paused":
            self.keep_awake(False)
            self.page.on_paused()
        elif name == "scanned":
            self.keep_awake(False)
            self.page.on_scanned()
            if not msg["count"]:
                self.alert("Nothing was found", "If this is an SSD, deleted data may already have been erased.")
        elif name == "saving":
            self.saving = False
            self.alert("This scan is no longer being saved", msg["text"])
        elif name == "data":
            self.page.on_data(msg)
        elif name == "recovered":
            self.page.on_saved(msg)
        elif name == "finished":
            self.page.on_finished(msg)
        elif name == "error":
            if waiting:
                self.leave()
                self.alert("The scan couldn’t continue", msg["text"])
            elif msg.get("during") in ("scan", "go"):
                self.keep_awake(False)
                self.page.on_paused()
                self.alert("The scan was interrupted", msg["text"])
            else:
                self.page.on_error(msg["text"])
        elif name == "closed":
            cancelled = msg["code"] in (126, 127) and not self.source.is_image
            if waiting:
                self.leave()
                if not cancelled:
                    self.alert("The scanner stopped", f"It ended unexpectedly (code {msg['code']}).")
            else:
                self.keep_awake(False)
                self.page.on_error("The scanner has stopped.")
                self.page.on_paused()
                self.page.pause.set_sensitive(False)
                self.alert("The scanner stopped", "Go back to the start page and continue the saved scan."
                           if self.saving else "You’ll need to scan again.")

    def show_results(self):
        self.page = ResultsPage(self.source, Results(self.source.title, self.items), self.session,
                                self.confirm_leave, self.on_pause)
        if self.ticks:
            self.page.tick([i for i in self.items if i.id in self.ticks])
        self.nav.replace([self.start, self.page])

    def on_pause(self, running):
        self.session.send("stop" if running else "go")
        if not running:
            self.keep_awake(True)
            self.page.set_activity(True, "Continuing…")

    # ---- leaving

    def leave(self):
        if self.session:
            if isinstance(self.page, ResultsPage):
                self.session.send("ticks", ids=[i.id for i in self.page.results.items if i.ticked])
            self.session.close()
            self.session = None
        self.keep_awake(False)
        self.page, self.items = None, []
        self.nav.replace([self.start])
        self.start.load()

    def confirm_leave(self, then=None):
        busy = isinstance(self.page, ResultsPage) and self.page.running
        dialog = getattr(self.page, "recover_dialog", None)
        if self.saving and not busy and not (dialog and dialog.busy):
            self.leave()                    # nothing to lose
            if then:
                then()
            return
        d = Adw.AlertDialog(
            heading="Pause and leave?" if self.saving else "Leave these results?",
            body="The scan is saved. You can continue it from the start page." if self.saving
            else "This scan isn’t being saved, so you’d need to start again.")
        d.add_response("stay", "Stay")
        d.add_response("leave", "Leave")
        d.set_response_appearance("leave", Adw.ResponseAppearance.DESTRUCTIVE)
        d.connect("response", lambda _, r: r == "leave" and (self.leave(), then and then()))
        d.present(self)

    def on_close(self, _):
        if not self.session:
            return False
        self.confirm_leave(self.close)      # closes the window again once the scan has been let go
        return True

    def alert(self, heading, body):
        d = Adw.AlertDialog(heading=heading, body=body)
        d.add_response("ok", "OK")
        d.present(self)


class FileScav(Adw.Application):
    def __init__(self, **kw):
        super().__init__(application_id="local.filescav.FileScav", **kw)

    def do_startup(self):
        Adw.Application.do_startup(self)
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        close = Gio.SimpleAction(name="quit")
        close.connect("activate", lambda *_: self.props.active_window and self.props.active_window.close())
        self.add_action(close)
        self.set_accels_for_action("app.quit", ["<Control>q"])

    def do_activate(self):
        (self.props.active_window or Window(self)).present()
