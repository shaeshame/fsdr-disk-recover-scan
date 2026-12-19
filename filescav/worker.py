"""The scanner. Runs as an ordinary user and talks to the window in JSON lines.

usage: python3 -m filescav.worker SOURCE
in:   scan (case, image, save, source, resume, avoid), stop (pause), go (continue),
      read (id, limit), recover (ids, dest, keep), stop_recover, ticks (ids)
out:  ready, progress, note, listed (names are in, deep scan starts), items, updates, paused, scanned,
      data, recovered, finished, saving, error
"""
import base64
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import signal
import stat
import struct
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from . import disks, engines, ntfs
from .model import human
from .store import Store

CHECK_LIMIT = 20_000_000                    # files up to this size are opened to judge them
COPY_LIMIT = 100_000_000                    # larger for PhotoRec's copies, which cost no disk time
CHECK_FIRST = 120                           # seconds of checking before the deep scan; the rest wait until after it
NOT_CHECKED = "Not checked yet. Select the file to check it."
MAGIC = {"jpg": b"\xff\xd8\xff", "jpeg": b"\xff\xd8\xff", "png": b"\x89PNG", "gif": b"GIF8", "pdf": b"%PDF",
         "zip": b"PK", "docx": b"PK", "xlsx": b"PK", "pptx": b"PK", "odt": b"PK", "ods": b"PK", "odp": b"PK",
         "7z": b"7z\xbc\xaf", "gz": b"\x1f\x8b", "bmp": b"BM", "flac": b"fLaC", "doc": b"\xd0\xcf\x11\xe0",
         "xls": b"\xd0\xcf\x11\xe0", "ppt": b"\xd0\xcf\x11\xe0"}
out_lock = threading.Lock()


def send(event, **kw):
    with out_lock:
        try:
            sys.stdout.write(json.dumps({"event": event, **kw}) + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, ValueError):
            pass                            # the window has gone; carry on so the scan gets saved


def sniff(head):
    for ext in ("jpg", "png", "gif", "pdf", "zip", "7z", "gz", "flac"):
        if head.startswith(MAGIC[ext]):
            return ext
    if head[4:8] == b"ftyp":
        return "mp4"
    return "txt" if head and b"\0" not in head and all(c >= 32 or c in b"\t\r\n\f" for c in head) else "bin"


def judge(data, ext, whole):
    """(status, reason) from the content itself"""
    if not data.strip(b"\0"):
        return "Poor", "The space where this file was is blank."
    magic = MAGIC.get(ext)
    if magic and not data.startswith(magic):
        return "Poor", "The start of the file has been overwritten."
    if not whole:
        return "Unknown", "Only the start was checked because the file is large." if magic else NOT_CHECKED
    if ext in ("jpg", "jpeg", "png", "gif", "bmp"):
        try:
            from PIL import Image
        except ImportError:
            return "Unknown", "Pictures can’t be checked without python3-pil."
        try:
            Image.open(io.BytesIO(data)).load()
            return "Good", "The picture opens completely."
        except Image.DecompressionBombError:
            return "Unknown", "The picture is too large to check."
        except Exception:
            return "Poor", "The picture is damaged or partly overwritten."
    if magic == b"PK":
        try:
            bad = zipfile.ZipFile(io.BytesIO(data)).testzip()
            return ("Poor", "Part of the contents is damaged.") if bad else ("Good", "The contents pass their own checks.")
        except RuntimeError:
            return "Unknown", "Password-protected, so the contents can’t be checked."
        except Exception:
            return "Poor", "The file is damaged or partly overwritten."
    if ext == "pdf":
        return ("Unknown", "The start and end are intact; the middle can’t be checked.") if b"%%EOF" in data[-2048:] \
            else ("Poor", "The end of the file is missing.")
    if ext in ("txt", "csv", "md", "html", "xml", "json", "ini", "log"):
        return ("Poor", "Contains data that isn’t text.") if b"\0" in data and data[:2] not in (b"\xff\xfe", b"\xfe\xff") \
            else ("Good", "Reads as plain text.")
    return "Unknown", "This file type can’t be checked automatically."


def safe_name(name, strict=False):
    name = re.sub(r"[\0-\x1f/]", "_", name)
    if strict:                              # for FAT and NTFS destinations
        name = re.sub(r'[<>:"\\|?*]', "_", name).rstrip(". ")
    if name in ("", ".", ".."):
        name = "_"
    while len(name.encode()) > 200:
        stem, dot, ext = name.rpartition(".")
        name = stem[:-1] + dot + ext if dot and len(ext) < 12 and stem else name[:-1]
    return name


class Worker:
    def __init__(self, path):
        self.origin = disks.device_number(path)             # the disk that must never be written to
        self.fd = None
        self.run = engines.Runner()
        self.recover_stop = threading.Event()
        self.recs, self.seen, self.store, self.stage = [], {}, None, None
        self.unnamed, self.notes, self.closing = 0, [], False
        self.lock = threading.RLock()                       # guards recs, seen, the store and the outbox
        self.outbox, self.changes = [], []
        self.open(path)

    def open(self, path):
        if self.fd is not None:
            os.close(self.fd)
        self.path, self.fd = path, os.open(path, os.O_RDONLY)
        self.size = os.lseek(self.fd, 0, os.SEEK_END)
        self.sector = 512
        if stat.S_ISBLK(os.fstat(self.fd).st_mode):
            self.sector = struct.unpack("i", fcntl.ioctl(self.fd, 0x1268, b"\0" * 4))[0]    # BLKSSZGET

    # ---- reading

    def pread(self, pos, n, rec=None):
        """Read from the source; unreadable parts become zeros and are remembered on rec."""
        out = b""
        while n > 0 and pos < self.size:
            try:
                b = os.pread(self.fd, min(n, 1 << 20), pos)
            except OSError:
                step = min(n, 4096 - pos % 4096)
                b = b"\0" * step
                if rec is not None:
                    rec["bad"] = True
            if not b:
                break
            out += b
            pos += len(b)
            n -= len(b)
        return out

    def content(self, rec, limit=None):
        left = rec["size"] if limit is None else min(limit, rec["size"])
        if rec.get("inode"):
            yield from engines.icat(rec, self.path, limit)
        elif rec.get("data") is not None:
            yield rec["data"][:left]
        else:
            for start, n in rec["runs"] or ():
                done = 0
                while left > 0 and done < n:
                    step = min(left, n - done, 1 << 20)
                    b = bytes(step) if start is None else self.pread(rec.get("offset", 0) + start + done, step, rec)
                    if not b:
                        return
                    yield b
                    done += len(b)
                    left -= len(b)

    # ---- keeping the window and the saved scan up to date

    def saved(self, action):
        """Do something with the saved scan, if there is one. Trouble saving never stops the scan."""
        with self.lock:
            if not self.store:
                return
            try:
                action(self.store)
            except OSError as e:
                self.store = None
                send("saving", ok=False, text=f"This scan can’t be saved any more: {e.strerror}")

    def add(self, rec, show=True):
        with self.lock:
            rec["id"] = len(self.recs)
            rec.setdefault("status", "Unknown")
            rec.setdefault("reason", NOT_CHECKED)
            if not rec["named"]:
                self.unnamed += 1
                rec["number"] = self.unnamed
                self.give_name(rec)
            self.recs.append(rec)
            self.saved(lambda s: s.add(rec))
            if show:
                self.outbox.append(rec)

    @staticmethod
    def give_name(rec):
        ext = rec.get("ext") or "bin"
        rec["name"] = f"{rec['title']} ({rec['number']:06}).{ext}" if rec.get("title") else f"Unknown {rec['number']:06}.{ext}"

    def change(self, rec, show=True, **fields):
        with self.lock:
            rec.update(fields)
            self.saved(lambda s: s.update(rec["id"], fields))
            if show:
                self.changes.append(rec)

    def flush(self):
        with self.lock:
            new, self.outbox = self.outbox, []
            changed, self.changes = self.changes, []
            fresh = {r["id"] for r in new}
            for a in range(0, len(new), 500):
                send("items", items=[self.public(r) for r in new[a:a + 500] if not r.get("dropped")])
            changed = {r["id"]: r for r in changed if r["id"] not in fresh}.values()
            if changed:
                send("updates", items=[self.public(r) for r in changed if not r.get("dropped")],
                     dropped=[[r["id"], r["dropped"]] for r in changed if r.get("dropped") is not None])

    @staticmethod
    def public(r):
        status, reason = r.get("outcome") or (r["status"], r["reason"])
        return {"id": r["id"], "status": status, "reason": reason,
                **{k: r.get(k) for k in ("name", "folder", "size", "modified", "engines", "system", "named")}}

    def progress(self, stage, **kw):
        self.flush()
        send("progress", stage=stage, **kw)

    def note(self, text):
        self.notes.append(text)
        send("note", text=text)

    def set_stage(self, stage):
        self.stage = stage
        self.saved(lambda s: s.meta(stage=stage, count=self.count(), notes=self.notes))

    def count(self):
        return sum(r.get("dropped") is None for r in self.recs)

    # ---- scanning

    def scan(self, case, image=None, save=None, source=None, resume=False, avoid=None):
        self.case, self.image = case, image
        if avoid is not None and self.origin is None:
            self.origin = avoid
        self.deep = {"free_only": False, "read": 0, "total": None}
        self.stage = "copy" if case == "failing" and disks.device_number(self.path) is not None else "names"
        if save:
            self.open_store(save, source, resume)
        self.go()

    def open_store(self, folder, source, resume):
        parent = os.path.dirname(folder)
        os.makedirs(parent, mode=0o700, exist_ok=True)
        problem = disks.destination_problem(parent, 0, self.origin)
        if problem:
            raise RuntimeError(f"The scan can’t be saved there. {problem}.")
        self.store = Store(folder)
        if not resume:
            self.store.meta(source=source, case=self.case, image=self.image, stage=self.stage, size=self.size,
                            count=0, notes=[], deep=self.deep)
            return
        recs = self.store.load()
        info = self.store.info
        if not info:
            raise RuntimeError("The saved scan can’t be read.")
        if info["stage"] not in ("copy", "names"):
            if info["size"] != self.size:
                raise RuntimeError("This isn’t the disk the saved scan belongs to: its size is different.")
            self.stage, self.notes, self.recs = info["stage"], info["notes"], recs
            self.deep = info["deep"]
            for r in recs:
                self.unnamed = max(self.unnamed, r.get("number", 0))
                if r.get("sha") and r.get("dropped") is None:
                    self.remember(r)
            self.outbox = [r for r in recs if r.get("dropped") is None]

    def go(self):
        """Work through the stages from wherever we are."""
        self.run.stopping = self.closing
        if self.stage == "copy":
            self.copy_first(self.image)
            self.saved(lambda s: s.meta(size=self.size))
            self.set_stage("names")
        with tempfile.TemporaryDirectory(prefix=f"filescav-{os.getpid()}-", dir=self.work_folder()) as tmp:
            if self.stage == "names":
                self.recs, self.seen, self.unnamed, self.notes = [], {}, 0, []
                self.saved(lambda s: s.clear())
                volumes = self.volumes(tmp)
                self.names(volumes)
                if self.closing:
                    return                  # names are quick to redo, so start them afresh next time
                if self.run.stopping:
                    self.note("The search for names was cut short, so some files may be missing their names.")
                    self.run.stopping = False
                kind = volumes[0][1] if volumes and volumes[0][0] == 0 else ""
                free = self.case == "deleted" and kind in engines.CARVE_FREE_SPACE
                if self.case == "deleted" and not free:
                    self.note("PhotoRec can’t tell free space from used space here, so existing files are listed too.")
                total = engines.free_bytes(self.run, self.path, kind, self.sector) if free else self.size
                self.deep = {"free_only": free, "read": 0, "total": total}
                self.saved(lambda s: s.meta(deep=self.deep))
                self.set_stage("deep")
                self.flush()
                send("listed")
                self.check(CHECK_FIRST)     # the quick ones first, so there's something to judge by
            else:
                self.flush()
                send("listed")
                for text in self.notes:
                    send("note", text=text)
            if self.stage == "deep" and not self.run.stopping:
                if self.carve(tmp):
                    self.set_stage("check")
            if self.stage == "check" and not self.run.stopping and self.check():
                self.set_stage("done")
        self.saved(lambda s: s.meta(count=self.count()))
        self.flush()
        send("scanned" if self.stage == "done" else "paused", count=self.count())

    def work_folder(self):
        """Roomiest temporary folder that isn't on the source disk."""
        options = [(shutil.disk_usage(d).free, d) for d in ("/tmp", "/dev/shm", "/var/tmp")
                   if disks.destination_problem(d, 0, self.origin) is None]
        for _, d in options:                # clear up after a scanner that was killed
            for p in Path(d).glob("filescav-*-*"):
                pid = p.name.split("-")[1]
                if pid.isdigit() and not os.path.exists(f"/proc/{pid}") and p.lstat().st_uid == os.getuid() and not p.is_symlink():
                    shutil.rmtree(p, ignore_errors=True)
        if not options:
            raise RuntimeError("There is no temporary folder that isn’t on the disk being scanned.")
        return max(options)[1]

    def copy_first(self, image):
        problem = disks.destination_problem(os.path.dirname(image), 0, self.origin)
        if problem:
            raise RuntimeError(problem)
        have = os.stat(image).st_blocks * 512 if os.path.exists(image) else 0
        if have and not os.path.exists(image + ".map"):
            raise RuntimeError(f"{image} already exists and isn’t an unfinished copy. Choose another folder.")
        free = shutil.disk_usage(os.path.dirname(image)).free
        if free + have < self.size:
            raise RuntimeError(f"The copy needs {human(self.size)}, but that folder has {human(free)} free.")
        engines.copy_disk(self.run, self.path, image, self.sector, True,
                          lambda f: send("progress", stage="Copying the disk", fraction=f, text=f"{f:.1%} rescued"))
        if self.run.stopping:
            raise RuntimeError("Copying paused. Scan again with the same folder to continue.")
        self.open(image)
        send("note", text=f"Recovering from the copy: {image}")

    def volumes(self, tmp):
        """[(offset, filesystem)]"""
        self.progress("Looking for filesystems")
        kind = engines.fs_type(self.run, self.path, 0, self.sector)
        if kind:
            return [(0, kind)]
        offsets = engines.partitions(self.run, self.path, self.sector)
        if not offsets and self.case != "deleted" and not self.run.stopping:
            self.progress("Searching for lost partitions")
            offsets = engines.lost_partitions(self.run, self.path, tmp, self.sector)
        found = [(o, k) for o in offsets if (k := engines.fs_type(self.run, self.path, o, self.sector))]
        if not found:
            self.note("No supported filesystem was found, so names and folders can’t be recovered.")
        return found

    def names(self, volumes):
        for offset, kind in volumes:
            if self.run.stopping:
                return
            where = f"Volume at {human(offset)}" if len(volumes) > 1 else ""
            last = 0
            live = self.case == "failing" or (self.case == "formatted" and offset > 0)
            for rec in engines.list_files(self.run, self.path, offset, self.sector, live):
                rec["engines"] = ["Sleuth Kit"]
                rec["folder"] = "/".join(filter(None, (where, rec["folder"])))
                if rec["reused"]:
                    rec["status"], rec["reason"] = "Poor", "Its record now belongs to a newer file, so the content is probably wrong."
                self.add(rec)
                if time.time() - last > 0.3:
                    last = time.time()
                    send("progress", stage="Looking for names and folders", text=f"{len(self.recs):,} files found")
            if self.case == "formatted" and kind == "ntfs" and not self.run.stopping:
                self.progress("Reading the old file table")
                for rec in ntfs.old_files(lambda p, n: self.pread(offset + p, n), self.size - offset,
                                          lambda: self.run.stopping):
                    rec.update(named=True, system=rec["name"].startswith("$"), offset=offset, engines=["Old NTFS records"])
                    rec["folder"] = "/".join(filter(None, (where, rec["folder"])))
                    if rec["note"] or (rec["runs"] is None and rec["data"] is None):
                        rec["status"], rec["reason"] = "Poor", rec["note"] or "Its location on the disk is incomplete."
                    self.add(rec)

    def carve(self, tmp):
        """Deep scan. Each file is judged from the copy PhotoRec has just written, not by reading the disk again."""
        start, base, total = time.time(), self.deep["read"], self.deep["total"]
        known = {(r["runs"][0][0], r["size"]) for r in self.recs if r["engines"] == ["PhotoRec"] and r.get("runs")}
        jobs, last = set(), [0]

        def crowded():
            jobs.difference_update([j for j in jobs if j.done()])
            space = shutil.disk_usage(tmp)
            return len(jobs) > 500 or (bool(jobs) and space.free < min(2 * 10**9, space.total // 5))

        def progress(read):
            if time.time() - last[0] < 1:
                return
            last[0] = time.time()
            f = min((base + read) / total, 0.99) if total else None
            spent, left = time.time() - start, ""
            if f and read / total > 0.005 and spent > 10:
                minutes = spent * (total - base - read) / read / 60
                left = f" · about {minutes / 60:.1f} hours left" if minutes > 90 else f" · about {max(1, round(minutes))} min left"
            of = f" of {human(total)}" if total else ""
            self.progress("Searching by content", fraction=f, text=f"{human(base + read)}{of} read{left}")

        def checkpoint(text, read):
            self.deep["read"] = base + read
            self.saved(lambda s: (s.checkpoint(text), s.meta(deep=self.deep, count=self.count())))

        resume = self.store.last_checkpoint() if self.store else None
        resume = resume or self.deep_session
        with ThreadPoolExecutor(min(4, os.cpu_count() or 1)) as pool:
            files = engines.carve(self.run, self.path, tmp, self.deep["free_only"], progress, resume,
                                  lambda t, r: (setattr(self, "deep_session", t), checkpoint(t, r)), crowded)
            while True:
                try:
                    rec, copy = next(files)
                except StopIteration as end:
                    finished = end.value
                    break
                if (rec["runs"][0][0], rec["size"]) in known:       # found before the last pause
                    if copy:
                        copy.unlink(missing_ok=True)
                    continue
                rec.update(engines=["PhotoRec"], named=False, system=False, modified=None, folder="")
                self.add(rec, show=False)
                jobs.add(pool.submit(self.judge_copy, rec, copy))
        self.flush()
        return finished

    deep_session = None                     # lets a scan that isn't being saved pause and continue too

    def judge_copy(self, rec, copy):
        try:
            if copy:
                whole = rec["size"] <= COPY_LIMIT
                with open(copy, "rb") as f:
                    data = f.read() if whole else f.read(4096)
                copy.unlink(missing_ok=True)
                self.assess(rec, data, whole, show=False)
        except FileNotFoundError:
            pass                            # PhotoRec took it away again; read it from the disk later
        except Exception as e:              # leave it unchecked; it gets another try later
            print("check failed:", e, file=sys.stderr)
        with self.lock:
            if rec.get("dropped") is None:
                self.outbox.append(rec)

    # ---- judging

    def assess(self, rec, data, whole, show=True):
        """Judge a file from its content, and merge it with an identical find from another engine."""
        ext = rec["name"].rpartition(".")[2].lower() if rec["named"] and "." in rec["name"] else rec.get("ext") or sniff(data[:4096])
        fields = {}
        if rec["reason"] == NOT_CHECKED:
            if len(data) < (rec["size"] if whole else min(rec["size"], 4096)):
                fields["status"], fields["reason"] = "Poor", "Part of the file couldn’t be read."
            elif rec.get("bad"):
                fields["status"], fields["reason"] = "Poor", "Part of the disk under this file couldn’t be read."
            else:
                fields["status"], fields["reason"] = judge(data, ext, whole)
        sha = hashlib.sha256(data).hexdigest() if whole else None
        with self.lock:
            if rec.get("ext") != ext:
                fields["ext"] = rec["ext"] = ext
                if not rec["named"]:
                    self.give_name(rec)
                    fields["name"] = rec["name"]
            if sha:
                fields["sha"] = sha
            fields["looked"] = True
            self.change(rec, show, **fields)
            if sha:
                self.remember(rec, merge=True)

    def remember(self, rec, merge=False):
        """Index a file by its whole content. Only files with identical content are ever merged."""
        other = self.seen.get(rec["sha"])
        if other is None or other is rec:
            self.seen[rec["sha"]] = rec
            return
        same = not (rec["named"] and other["named"]) or rec["name"] == other["name"]
        if merge and same and not set(rec["engines"]) & set(other["engines"]):
            keep, drop = (rec, other) if rec["named"] and not other["named"] else (other, rec)
            self.change(keep, engines=keep["engines"] + drop["engines"])
            self.change(drop, dropped=keep["id"])
            self.seen[rec["sha"]] = keep
        elif rec["named"] and not other["named"]:
            self.seen[rec["sha"]] = rec

    def look(self, rec):
        """Read a file from the source to judge it. Returns its content when small enough, otherwise its start."""
        whole = rec["size"] <= CHECK_LIMIT
        data = b"".join(self.content(rec, None if whole else 4096))
        self.assess(rec, data, whole)
        return data

    def check(self, seconds=None):
        """Judge files not looked at yet. True when none are left."""
        todo = [r for r in self.recs if not r.get("looked") and r.get("dropped") is None]
        t0, last = time.time(), 0
        for n, rec in enumerate(todo):
            if self.run.stopping or (seconds and time.time() - t0 > seconds):
                return False
            if time.time() - last > 0.5:
                last = time.time()
                self.progress("Checking files", fraction=n / len(todo), text=f"{n:,} of {len(todo):,}")
            if rec.get("dropped") is None:
                try:
                    self.look(rec)
                except OSError:
                    self.change(rec, status="Poor", reason="The file couldn’t be read.", looked=True)
        return True

    # ---- preview and recovery

    def read(self, id, limit):
        rec = self.recs[id]
        if rec["size"] <= min(limit, CHECK_LIMIT):
            data = self.look(rec) if not rec.get("looked") else b"".join(self.content(rec))
        else:
            data = b"".join(self.content(rec, limit))
        self.flush()
        send("data", id=id, data=base64.b64encode(data).decode())

    def ticks(self, ids):
        self.saved(lambda s: s.meta(ticks=ids))

    def recover(self, ids, dest, keep):
        dest = os.path.realpath(dest)
        need = sum(self.recs[i]["size"] for i in ids)
        problem = disks.destination_problem(dest, need, self.origin)        # checked here too, just before writing
        if problem:
            raise RuntimeError(problem)
        counts, done, last = {"Recovered": 0, "Incomplete": 0, "Failed": 0}, 0, 0
        results, why = [], ""
        self.recover_stop.clear()
        for n, i in enumerate(ids):
            if self.recover_stop.is_set():
                break
            rec = self.recs[i]
            try:
                wrote = self.save(rec, dest, keep)
                outcome = "Recovered" if wrote == rec["size"] and not rec.get("bad") else "Incomplete"
                reason = "Saved. Open it to make sure it’s intact." if outcome == "Recovered" else \
                    f"Only {human(wrote)} of {human(rec['size'])} could be read." if wrote != rec["size"] else "Unreadable parts were filled with blanks."
            except OSError as e:
                if e.errno == 125:          # stopped part-way through this file, which has been removed again
                    break
                outcome, reason = "Failed", f"Couldn’t be saved: {e.strerror}"
                why = why or reason
                if e.errno == 28:           # disk full
                    results.append([i, outcome, reason])
                    counts[outcome] += 1
                    self.change(rec, False, outcome=[outcome, reason])
                    break
            counts[outcome] += 1
            results.append([i, outcome, reason])
            self.change(rec, False, outcome=[outcome, reason])
            done += rec["size"]
            if time.time() - last > 0.2:
                last = time.time()
                send("recovered", results=results, fraction=done / max(need, 1), text=f"{n + 1:,} of {len(ids):,}")
                results = []
        send("recovered", results=results, fraction=1, text="")
        send("finished", dest=dest, counts=counts, skipped=len(ids) - sum(counts.values()), why=why)

    def save(self, rec, dest, keep):
        for strict in (False, True):
            try:
                folder = dest
                for part in filter(None, rec["folder"].split("/") if keep else ()):
                    folder = os.path.join(folder, safe_name(part, strict))
                if keep and not rec["named"]:
                    folder = os.path.join(dest, "Files without names")
                os.makedirs(folder, exist_ok=True)
                stem, dot, ext = safe_name(rec["name"], strict).rpartition(".")
                for n in range(100_000):    # never overwrite anything
                    extra = f" ({n})" if n else ""
                    path = os.path.join(folder, f"{stem}{extra}{dot}{ext}" if stem else f"{dot}{ext}{extra}")
                    try:
                        f = open(path, "xb")
                        break
                    except FileExistsError:
                        continue
                break
            except OSError as e:
                if strict or e.errno not in (22, 36, 84):
                    raise
        wrote = 0
        try:
            with f:
                for b in self.content(rec):
                    if self.recover_stop.is_set():
                        raise OSError(125, "stopped")
                    f.write(b)
                    wrote += len(b)
        except OSError:
            os.unlink(path)
            raise
        if rec.get("modified"):
            t = datetime.fromisoformat(rec["modified"]).timestamp()
            os.utime(path, (t, t))
        return wrote


def main():
    try:
        w = Worker(sys.argv[1])
    except OSError as e:
        send("error", text=f"Can’t open the source: {e.strerror}", fatal=True)
        return
    send("ready", size=w.size)
    jobs = {}

    def work(f, kw):
        try:
            f(**kw)
        except Exception as e:
            if not isinstance(e, (RuntimeError, OSError)):
                traceback.print_exc()
            w.flush()
            send("error", text=str(e) or type(e).__name__, during=f.__name__)

    def leave(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, leave)    # logging out counts as closing the window
    signal.signal(signal.SIGHUP, leave)
    try:
        for line in sys.stdin:
            msg = json.loads(line)
            cmd = msg.pop("cmd")
            if cmd == "stop":
                w.run.stop()
            elif cmd == "stop_recover":
                w.recover_stop.set()
            elif cmd == "ticks":
                w.ticks(**msg)
            elif cmd == "read":
                threading.Thread(target=work, args=(w.read, msg), daemon=True).start()
            elif cmd in ("scan", "go", "recover"):
                kind = "recover" if cmd == "recover" else "scan"
                if kind in jobs and jobs[kind].is_alive():
                    if cmd == "recover":
                        send("error", text="Still saving the previous files.", during="recover")
                        continue
                    jobs[kind].join(30)     # it has been told to pause and is finishing
                jobs[kind] = threading.Thread(target=work, args=(getattr(w, cmd), msg), daemon=True)
                jobs[kind].start()
    except KeyboardInterrupt:
        pass
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, signal.SIG_IGN)
    w.closing = True                        # the window has gone: pause, save, and tidy up
    w.run.stop()
    w.recover_stop.set()
    for job in jobs.values():
        job.join(60)
    w.saved(lambda s: (s.sync(), s.close()))


if __name__ == "__main__":
    main()
    os._exit(0)                             # everything is saved; don't trip over a closed window
