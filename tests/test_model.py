import os
import tempfile
import unittest
from datetime import datetime

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from filescav import disks
from filescav.model import Filter, Item, Results, human
from filescav.disks import destination_problem
from filescav.worker import safe_name


def sample():
    return Results("Disk", [
        Item("b.jpg", "Photos/Trip", 2_000_000, "2024-05-01 10:00", "Good"),
        Item("a.txt", "Photos", 10, None, "Unknown"),
        Item("$MFT", "", 500, system=True),
        Item("Unknown 0001.zip", "", 700, status="Poor", named=False)])


class Model(unittest.TestCase):
    def names(self, r, folder=None, sort="name", desc=False, **f):
        return [i.name for i in r.shown(Filter(**f), folder, sort, desc)]

    def test_folders_and_nameless_files(self):
        root = sample().root
        self.assertEqual(set(root.children), {"Photos", "Files without names"})
        self.assertEqual((root.total, root.system_total), (3, 1))
        self.assertEqual(len(root.children["Files without names"].children["Archives"].items), 1)

    def test_filters(self):
        r = sample()
        self.assertEqual(self.names(r), ["a.txt", "b.jpg", "Unknown 0001.zip"])
        self.assertEqual(len(self.names(r, hide_system=False)), 4)
        self.assertEqual(self.names(r, kind="Pictures"), ["b.jpg"])
        self.assertEqual(self.names(r, status="Poor"), ["Unknown 0001.zip"])
        self.assertEqual(self.names(r, text="trip"), ["b.jpg"])
        self.assertEqual(self.names(r, min_size=10**6), ["b.jpg"])
        self.assertEqual(self.names(r, since=datetime(2024, 1, 1)), ["b.jpg"])

    def test_folder_view_and_sorting(self):
        r = sample()
        self.assertEqual(self.names(r, r.root.children["Photos"], "size", True), ["b.jpg", "a.txt"])

    def test_ticks_and_totals(self):
        r = sample()
        photos = r.root.children["Photos"]
        first = next(iter(r.items))
        r.tick([first, first])
        self.assertEqual((r.ticked_count, r.ticked_size, photos.state, r.root.state), (1, 2_000_000, "some", "some"))
        r.tick(photos.all_items())
        self.assertEqual(photos.state, "all")
        r.tick([i for i in r.items if not i.system])
        self.assertEqual(r.root.state, "all")
        r.tick(r.items, False)
        self.assertEqual((r.ticked_count, r.ticked_size, r.root.state), (0, 0, "none"))

    def test_files_can_come_and_go(self):
        r = sample()
        i = Item("c.png", "Photos/New", 5)
        r.add(i); r.tick([i])
        self.assertEqual((r.root.total, r.ticked_size), (4, 5))
        r.remove(i)
        self.assertEqual((r.root.total, r.ticked_count, r.root.state), (3, 0, "none"))

    def test_human(self):
        self.assertEqual([human(n) for n in (0, 999, 1500, 230_380)], ["0 bytes", "999 bytes", "1.5 KB", "230 KB"])

    def test_destination(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(destination_problem(d, 1))
            self.assertIn("space", destination_problem(d, 10**18))
            self.assertTrue(destination_problem(os.path.join(d, "missing"), 1))
        self.assertTrue(destination_problem(None, 1))

    def test_source_disk_is_refused(self):
        here = os.path.dirname(os.path.abspath(__file__))
        mine = disks.disks_of_folder(here)
        self.assertTrue(mine)
        for _, rows in disks.list_disks():
            for s in rows:
                dev = disks.device_number(s.path)
                blocked = "disk you’re recovering" in (destination_problem(here, 1, dev) or "")
                self.assertEqual(blocked, bool(disks.physical(dev) & mine), s.path)

    def test_safe_names(self):
        self.assertEqual(safe_name("../../etc/passwd"), ".._.._etc_passwd")
        self.assertEqual(safe_name(".."), "_")
        self.assertEqual(safe_name("a:b?.txt", True), "a_b_.txt")
        self.assertLessEqual(len(safe_name("é" * 300 + ".jpg").encode()), 200)
        self.assertTrue(safe_name("é" * 300 + ".jpg").endswith(".jpg"))


if __name__ == "__main__":
    unittest.main()
