"""Choose a destination, save the ticked files, and report how it went."""
import shutil

from gi.repository import Adw, GLib, Gtk

from .disks import destination_problem, device_number
from .model import human


class RecoverDialog(Adw.Dialog):
    def __init__(self, source, results, session):
        super().__init__(title="Recover Files", content_width=540)
        self.session, self.busy, self.path = session, False, None
        self.items = [i for i in results.items if i.ticked]
        self.need = results.ticked_size
        self.origin = device_number(source.path) or source.avoid

        self.group = Adw.PreferencesGroup(
            title=f"{len(self.items):,} files, {human(self.need)}",
            description="Choose a folder on a different disk from the one you’re recovering.")
        self.row = Adw.ActionRow(title="Destination", subtitle="No folder chosen", use_markup=False)
        self.choose = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER)
        self.choose.connect("clicked", self.on_choose)
        self.row.add_suffix(self.choose)
        self.keep = Adw.SwitchRow(title="Keep folder structure", subtitle="Otherwise everything goes into one folder", active=True)
        self.group.add(self.row)
        self.group.add(self.keep)

        self.note = Gtk.Label(wrap=True, xalign=0)
        poor = sum(i.status == "Poor" for i in self.items)
        if poor:
            self.note.set_text(f"{poor:,} of these are marked Poor and may not open.")
        self.bar = Gtk.ProgressBar(show_text=True, visible=False)
        self.go = Gtk.Button(label="Recover", halign=Gtk.Align.CENTER, css_classes=["pill", "suggested-action"])
        self.go.connect("clicked", self.on_go)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=12, margin_bottom=24,
                      margin_start=18, margin_end=18)
        for w in (self.group, self.note, self.bar, self.go):
            box.append(w)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        self.connect("close-attempt", lambda *_: self.session.send("stop_recover"))     # closing while saving stops it first
        self.done = False
        self.set_path(None)

    def set_path(self, path):
        self.path = path
        problem = destination_problem(path, self.need, self.origin)
        if path:
            self.row.set_subtitle(f"{path}\n{problem or human(shutil.disk_usage(path).free) + ' free'}")
        self.go.set_sensitive(problem is None)

    def on_choose(self, _):
        Gtk.FileDialog(title="Choose a Destination").select_folder(self.get_root(), None, self.on_chosen)

    def on_chosen(self, dialog, result):
        try:
            self.set_path(dialog.select_folder_finish(result).get_path())
        except GLib.Error:
            pass                            # cancelled

    def on_go(self, _):
        if self.done:
            self.close()
        elif self.busy:
            self.go.set_sensitive(False)
            self.session.send("stop_recover")
        else:
            self.busy = True
            self.set_can_close(False)
            self.choose.set_sensitive(False)
            self.keep.set_sensitive(False)
            self.bar.set_visible(True)
            self.go.set_label("Stop")
            self.go.remove_css_class("suggested-action")
            self.session.send("recover", ids=[i.id for i in self.items], dest=self.path, keep=self.keep.get_active())

    def on_progress(self, msg):
        self.bar.set_fraction(msg["fraction"])
        self.bar.set_text(msg["text"] or None)

    def end(self, text):
        self.busy, self.done = False, True
        self.set_can_close(True)
        self.note.set_text(text)
        self.bar.set_visible(False)
        self.go.set_label("Close")
        self.go.set_sensitive(True)

    def on_finished(self, msg):
        c = msg["counts"]
        text = [f"{c['Recovered']:,} files saved to {msg['dest']}."]
        if c["Incomplete"]:
            text.append(f"{c['Incomplete']:,} were only partly readable.")
        if c["Failed"]:
            text.append(f"{c['Failed']:,} failed. {msg['why']}.")
        if msg["skipped"]:
            text.append(f"{msg['skipped']:,} were not attempted.")
        text.append("Open the important ones to make sure they’re intact.")
        self.end(" ".join(text))

    def on_failed(self, text):
        self.end(f"Nothing more was saved. {text}")
