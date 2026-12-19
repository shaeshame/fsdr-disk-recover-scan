"""Scan the trial images with the real scanner and compare recovered files by checksum.

Needs images from trial/make_images.py:  FILESCAV_IMAGES=DIR python3 -m unittest tests.test_worker -v
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from filescav import engines, store

IMAGES = os.environ.get("FILESCAV_IMAGES")
# deleted/formatted: at least this many of the lost files must come back exactly
EXPECT = {"fat-deleted": 11, "fat-formatted": 21, "ntfs-deleted": 11, "ntfs-formatted": 21, "ext4-deleted": 10, "ext4-formatted": 20}


class Client:
    def __init__(self, path):
        self.p = subprocess.Popen([sys.executable, "-m", "filescav.worker", str(path)], text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.until("ready")

    def send(self, cmd, **kw):
        self.p.stdin.write(json.dumps({"cmd": cmd, **kw}) + "\n"); self.p.stdin.flush()

    def until(self, *names):
        self.log = []
        for line in self.p.stdout:
            m = json.loads(line); self.log.append(m)
            if m["event"] in names or m["event"] == "error":
                return m
        raise AssertionError("scanner ended")

    def scan(self, case, **kw):
        self.send("scan", case=case, **kw)
        return self.results()

    def results(self, end="scanned"):
        """Follow the messages the way the window does."""
        end = self.until(end)
        have = {}
        for m in self.log:
            for i in m.get("items", []):
                if m["event"] == "items" or i["id"] in have:
                    have[i["id"]] = i
            for id, _ in m.get("dropped", []):
                have.pop(id, None)
        return end, list(have.values())

    def close(self):
        self.p.stdin.close(); code = self.p.wait(20); self.p.stdout.close()
        return code


@unittest.skipUnless(IMAGES, "set FILESCAV_IMAGES")
class Scan(unittest.TestCase):
    def run_one(self, stem):
        lost = json.loads((Path(IMAGES) / f"{stem}.json").read_text())["lost"]
        img = Path(IMAGES) / f"{stem}.img"
        before = hashlib.sha256(img.read_bytes()).hexdigest()
        c = Client(img)
        end, items = c.scan(stem.split("-")[1])
        self.assertEqual(end["event"], "scanned", end)
        with tempfile.TemporaryDirectory() as d:
            c.send("recover", ids=[i["id"] for i in items if not i["system"]], dest=d, keep=True)
            fin = c.until("finished")
            self.assertEqual(fin["event"], "finished", fin)
            got = {hashlib.sha256(p.read_bytes()).hexdigest(): str(p.relative_to(d)) for p in Path(d).rglob("*") if p.is_file()}
            self.assertEqual(fin["counts"]["Recovered"], sum(not i["system"] for i in items), fin)
        self.assertEqual(c.close(), 0)
        self.assertEqual(before, hashlib.sha256(img.read_bytes()).hexdigest(), "source changed")
        exact = [n for n, m in lost.items() if m["sha256"] in got]
        named = [n for n in exact if os.path.basename(n) == os.path.basename(got[lost[n]["sha256"]])]
        print(f"{stem}: {len(exact)}/{len(lost)} exact, {len(named)} with name, {len(items)} listed")
        self.assertGreaterEqual(len(exact), EXPECT[stem])

    def test_images(self):
        for stem in EXPECT:
            with self.subTest(stem):
                self.run_one(stem)

    def test_lost_partition_table(self):
        with tempfile.TemporaryDirectory() as d:
            disk = Path(d) / "disk.img"
            with open(disk, "wb") as f:
                f.truncate(120 << 20); f.seek(1 << 20)
                f.write((Path(IMAGES) / "ntfs-deleted.img").read_bytes())
            c = Client(disk)
            end, items = c.scan("formatted")
            names = {i["name"] for i in items if i["named"]}
            self.assertIn("img_0.png", names)           # a file that was never deleted
            c.close()

    def big_image(self, d, size=9 << 30):
        """Lost files at both ends of a mostly empty image."""
        big, data = Path(d) / "big.img", (Path(IMAGES) / "fat-formatted.img").read_bytes()
        with open(big, "wb") as f:
            f.write(data)
            f.seek(size - len(data) - (1 << 20)); f.write((Path(IMAGES) / "ext4-formatted.img").read_bytes())
            f.truncate(size)
        return big

    def wait_deep(self, c, fraction):
        while True:
            m = c.until("progress")
            self.assertEqual(m["event"], "progress", m)
            if m["stage"] == "Searching by content" and m["fraction"] > fraction:
                return m

    def ids(self, items):
        return sorted((i["size"], i["name"].rpartition(".")[2], i["named"]) for i in items)

    def test_pause_close_and_continue(self):
        with tempfile.TemporaryDirectory() as d:
            big = self.big_image(d)
            c = Client(big)
            c.send("scan", case="formatted"); _, straight = c.results(); c.close()

            save = f"{d}/saved/scan-1"
            c = Client(big)
            c.send("scan", case="formatted", save=save, source={"title": "x"})
            self.assertEqual(c.until("listed")["event"], "listed")      # names are usable before the deep scan
            self.wait_deep(c, 0.2)
            c.send("recover", ids=[0], dest=d, keep=True)               # saving works while scanning
            fin = c.until("finished"); self.assertEqual(fin["counts"]["Recovered"], 1, fin)
            c.send("stop"); c.until("paused"); c.send("go"); self.wait_deep(c, 0.4)
            c.send("ticks", ids=[1, 2])
            c.close()                                                    # the window is closed mid-scan
            meta = store.read_meta(save)
            self.assertEqual((meta["stage"], meta["ticks"]), ("deep", [1, 2]))
            self.assertGreater(meta["deep"]["read"], big.stat().st_size * 0.35)

            c = Client(big)
            c.send("scan", case="formatted", save=save, resume=True)
            end, items = c.results(); self.assertEqual(end["event"], "scanned", end)
            first = next(m["fraction"] for m in c.log if m.get("stage") == "Searching by content")
            self.assertGreater(first, 0.35)                             # it didn't start over
            self.assertEqual(self.ids(items), self.ids(straight))
            self.assertEqual(next(i for i in items if i["id"] == 0)["status"], "Recovered")
            c.close()
            self.assertEqual(store.read_meta(save)["stage"], "done")

            with open(f"{save}/found.jsonl", "ab") as f:
                f.write(b'{"torn')                                       # a crash in the middle of a line
            c = Client(big)
            end, again = c.scan("formatted", save=save, resume=True)
            self.assertEqual(self.ids(again), self.ids(straight)); c.close()
            store.delete(save); self.assertFalse(os.path.exists(save))

    def test_killed_scanner_can_continue(self):
        with tempfile.TemporaryDirectory() as d:
            big, save = self.big_image(d), f"{d}/s/scan-1"
            c = Client(big)
            c.send("scan", case="formatted"); _, straight = c.results(); c.close()
            c = Client(big)
            c.send("scan", case="formatted", save=save, source={"title": "x"}); self.wait_deep(c, 0.2)
            c.p.kill(); c.p.wait(); c.p.stdin.close(); c.p.stdout.close()
            subprocess.run(["pkill", "-9", "-f", f"photorec.*{big}"])
            c = Client(big)
            end, items = c.scan("formatted", save=save, resume=True)
            self.assertEqual(self.ids(items), self.ids(straight)); c.close()

    def test_small_free_space(self):
        for stem in ("ntfs-deleted", "ext4-deleted", "fat-deleted"):
            img = str(Path(IMAGES) / f"{stem}.img")
            n = engines.free_bytes(engines.Runner(), img, engines.fs_type(engines.Runner(), img))
            self.assertTrue(60_000_000 < n < 101_000_000, (stem, n))


if __name__ == "__main__":
    unittest.main()
