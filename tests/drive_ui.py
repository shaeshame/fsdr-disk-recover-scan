"""Drive the real window on an image and save screenshots.  usage: python3 -m tests.drive_ui IMAGEDIR OUTDIR"""
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Gtk

from filescav.app import FileScav
from filescav.model import Results
from filescav.results import ResultsPage
from filescav import store
from tests.test_worker import Scan
from tests.made_up import made_up

IMAGES, OUT = Path(sys.argv[1]), sys.argv[2]
assert "XDG_DATA_HOME" in os.environ, "point XDG_DATA_HOME at a temporary folder first"


def wait(seconds=0.5, until=None):
    end, ctx = time.time() + seconds, GLib.MainContext.default()
    while time.time() < end:
        ctx.iteration(False)
        if until and until():
            return
        time.sleep(0.002)
    assert not until, "timed out"


def shot(win, name):
    wait()
    snap = Gtk.Snapshot()
    Gtk.WidgetPaintable.new(win).snapshot(snap, win.get_width(), win.get_height())
    win.get_renderer().render_texture(snap.to_node(), None).save_to_png(f"{OUT}/{name}.png")


def drive(app):
    win = app.props.active_window
    start = win.start
    assert not start.scan.get_sensitive()
    shot(win, "1-start")
    whole = next((p for p, c in start.checks.items() if p == "/dev/sda"), None)
    if whole:
        start.checks[whole].set_active(True)
        assert not start.scan.get_sensitive()           # deleted files need a partition
        start.cases["failing"].set_active(True)
        assert start.scan.get_sensitive()
        start.cases["deleted"].set_active(True)

    img = IMAGES / "ntfs-formatted.img"
    start.add_image(str(img)); start.cases["formatted"].set_active(True)
    start.scan.emit("clicked")
    wait(60, lambda: isinstance(win.page, ResultsPage) and not win.page.running)
    page = win.page
    n = page.store.get_n_items()
    page.selection.select_item(next(k for k in range(n) if page.store[k].ext == "png"), True)
    wait(5, lambda: page.preview.get_visible_child_name() == "picture")
    check, node = next(v for v in page.bound_folders.values() if v[1].name == "Holiday 0")
    check.set_active(True); wait(0.2); assert node.state == "all"
    shot(win, "3-results")
    page.selection.select_item(next(k for k in range(n) if page.store[k].ext == "txt"), True)
    wait(5, lambda: page.preview.get_visible_child_name() == "text")
    page.tick(list(page.store))

    with tempfile.TemporaryDirectory() as d:
        page.open_recover(); dlg = page.recover_dialog
        assert not dlg.go.get_sensitive()
        dlg.set_path(d); assert dlg.go.get_sensitive()
        shot(win, "4-recover")
        dlg.go.emit("clicked"); wait(30, lambda: dlg.done); shot(win, "5-saved"); dlg.close()
        lost = json.loads(img.with_suffix(".json").read_text())["lost"]
        got = {hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(d).rglob("*") if p.is_file()}
        ok = sum(m["sha256"] in got for m in lost.values())
        print(f"saved through the window: {ok}/{len(lost)} exact")
        assert ok == len(lost)
    shot(win, "6-after")
    pid = win.session.proc
    win.leave(); wait(20, lambda: pid.poll() is not None)
    assert win.nav.get_visible_page() is start

    bad = Path(OUT) / "empty.img"; bad.write_bytes(b"\0" * (4 << 20))
    start.add_image(str(bad)); start.scan.emit("clicked")
    wait(60, lambda: isinstance(win.page, ResultsPage) and not win.page.running); shot(win, "7-nothing")
    win.leave(); bad.unlink()

    with tempfile.TemporaryDirectory() as d:                # browse while scanning, close, continue
        big = Scan().big_image(d)
        start.add_image(str(big)); start.cases["formatted"].set_active(True); start.scan.emit("clicked")
        wait(30, lambda: isinstance(win.page, ResultsPage) and win.page.bar.get_fraction() > 0.15 and "content" in win.page.stage.get_text())
        page = win.page
        page.files.sort_by_column(page.columns["size"], Gtk.SortType.DESCENDING); wait(0.2)
        pic = next(k for k in range(page.store.get_n_items()) if page.store[k].ext == "png")
        page.selection.select_item(pic, True); chosen = page.store[pic]
        page.tick([chosen]); shot(win, "8-live")
        assert page.running and page.preview.get_visible_child_name() == "picture"
        page.pause.emit("clicked"); wait(20, lambda: not page.running); shot(win, "9-paused")
        page.pause.emit("clicked"); wait(20, lambda: page.running and page.bar.get_fraction() > 0.3)
        assert win.on_close(win) is True                 # closing mid-scan asks first
        wait(0.4); shot(win, "10-leave"); win.get_visible_dialog().close(); wait(0.5)
        proc = win.session.proc; win.leave(); wait(30, lambda: proc.poll() is not None)
        start.load(); shot(win, "11-saved")
        folder, meta = store.saved_scans()[0]; assert meta["stage"] == "deep", meta
        before = meta["count"]
        win.open_saved(folder)
        wait(60, lambda: isinstance(win.page, ResultsPage) and not win.page.running)
        page = win.page
        assert page.results.ticked_count == 1 and next(i for i in page.results.items if i.ticked).name == chosen.name
        sizes = [i.size for i in page.store]; assert len(page.store) == len(set(page.store)) > before
        print(f"continued after closing: {before} files before, {len(page.results.items)} at the end, tick kept")
        page.files.sort_by_column(page.columns["kind"], Gtk.SortType.ASCENDING); shot(win, "12-finished")
        assert page.results.root.total == sum(not i.system for i in page.results.items)
        assert not page.pause.get_visible()
        win.leave(); wait(1)
        for f, _ in store.saved_scans():
            store.delete(f)
        assert store.saved_scans() == []

    # live arrivals keep the order, the selection and the folder
    page = ResultsPage(type("S", (), {"title": "T", "path": "/"}), Results("T", made_up(3000)), type("Q", (), {"send": lambda *a, **k: 0})(), lambda: 0)
    page.selection.select_item(100, True); sel = page.store[100]
    more = [dict(id=10_000 + n, name=f"file {n:06}x.jpg", folder="Users/New person", size=n, modified=None, status="Good",
                 reason="", engines=["PhotoRec"], system=False, named=True) for n in range(50)]
    page.on_items(more)
    names = [i.name.lower() for i in page.store]; assert names == sorted(names) and len(names) == 3050
    assert page.selected() == [sel]
    page.on_updates({"items": [{**more[0], "status": "Poor"}], "dropped": [[10_001, 10_000]]})
    assert page.by_id[10_000].status == "Poor" and page.store.get_n_items() == 3049 and 10_001 not in page.by_id

    items = made_up(200_000)
    class Quiet:
        def send(self, *a, **k): pass
    t = time.time(); page = ResultsPage(type("S", (), {"title": "Stress", "path": "/"}), Results("Stress", items), Quiet(), lambda: 0)
    print(f"200,000 files open in {time.time() - t:.1f}s")
    print("UI OK")


def main():
    app, failed = FileScav(flags=Gio.ApplicationFlags.NON_UNIQUE), []

    def go():
        try:
            drive(app)
        except BaseException:
            import traceback
            traceback.print_exc(); failed.append(1)
        win = app.props.active_window
        if win.session:
            win.session.close()
        app.quit()
        return False
    app.connect_after("activate", lambda *_: GLib.timeout_add(500, go))
    app.run([])
    sys.exit(bool(failed))


main()
