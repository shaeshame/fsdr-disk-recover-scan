"""Runs the recovery programs and turns their output into plain records. No admin rights needed."""
import os
import pty
import re
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

ENV = {**os.environ, "TERM": "xterm", "LANG": "C.UTF-8", "TZ": os.environ.get("TZ", "")}
if not ENV["TZ"]:
    del ENV["TZ"]
CARVE_FREE_SPACE = {"ext2", "ext3", "ext4", "fat12", "fat16", "fat32", "ntfs"}
NOT_FILES = {"ext", "mft", "fat"}           # filesystem structures that PhotoRec also reports


class Stopped(Exception):
    pass


class Runner:
    """Starts child programs and can stop the current one from another thread."""

    def __init__(self):
        self.child, self.stopping = None, False

    def stop(self):
        self.stopping = True
        c = self.child
        if c and c.poll() is None:
            c.send_signal(signal.SIGINT)
            c.send_signal(signal.SIGCONT)   # in case it was being held back

    def start(self, cmd, **kw):
        kw.setdefault("stdout", subprocess.PIPE)
        kw.setdefault("stdin", subprocess.DEVNULL)
        self.child = subprocess.Popen(cmd, env=ENV, **kw)
        if self.stopping:
            self.child.send_signal(signal.SIGINT)
        return self.child

    def finish(self, child, seconds=10):
        try:
            child.wait(seconds)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()

    def output(self, cmd, **kw):
        c = self.start(cmd, stderr=subprocess.PIPE, **kw)
        out, err = c.communicate()
        return c.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


# ---- Sleuth Kit

def where(offset, sector):
    return ["-b", str(sector), "-o", str(offset // sector)] if offset else []


def fs_type(run, src, offset=0, sector=512):
    code, out, _ = run.output(["fsstat", "-t", *where(offset, sector), src])
    return out.strip() if code == 0 else ""


def partitions(run, src, sector=512):
    """Byte offsets of partitions in the disk's own table."""
    code, out, _ = run.output(["mmls", "-a", "-b", str(sector), src])
    return [int(m[1]) * sector for m in re.finditer(r"^\d+:\s+(?!Meta)\S+\s+(\d+)\s+\d+\s+\d+", out, re.M)] if code == 0 else []


def lost_partitions(run, src, work, sector=512):
    """Byte offsets TestDisk finds by searching, for disks whose table is gone. It writes nothing to the disk."""
    c = run.start(["testdisk", "/log", "/cmd", src, "partition_gpt,analyze,search"], cwd=work,
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while c.poll() is None:
        time.sleep(0.2)
    found, log = [], Path(work) / "testdisk.log"
    if log.exists():
        for m in re.finditer(r"^.*?\s(\d+)\s+(\d+)\s+(\d+)(?: \[.*\])?\s*$", log.read_text(errors="replace"), re.M):
            a, b, n = map(int, m.groups())
            if n and b - a + 1 == n and a * sector not in found:
                found.append(a * sector)
    return found


def list_files(run, src, offset=0, sector=512, include_live=False):
    """Yield records for deleted files (and existing ones if asked)."""
    c = run.start(["fls", "-rpl", *where(offset, sector), src], stderr=subprocess.DEVNULL)
    for raw in c.stdout:
        if run.stopping:
            break
        parts = raw.decode("utf-8", "replace").rstrip("\n").rsplit("\t", 7)
        if len(parts) != 8:
            continue
        head, _, path = parts[0].partition("\t")
        m = re.match(r"(\S)/(\S) (\* )?([\d-]+)(\(realloc\))?:$", head)
        if not m or m[2] != "r" or not parts[5].isdigit() or not int(parts[5]):
            continue
        system = path.startswith("$") and not path.startswith("$OrphanFiles") or ":" in path.rpartition("/")[2]
        if not (m[3] or include_live or system):
            continue
        if path.startswith("$BadClus"):     # a placeholder as big as the whole volume
            continue
        folder, _, name = path.rpartition("/")
        modified = parts[1][:19]
        yield {"name": name, "folder": folder.replace("$OrphanFiles", "Unknown folder"),
               "named": not name.startswith("OrphanFile-"), "size": int(parts[5]), "system": system,
               "modified": None if modified.startswith("0000") else modified,
               "reused": bool(m[5]), "inode": m[4], "offset": offset, "sector": sector}
    c.stdout.close()
    run.finish(c)


def icat(rec, src, limit=None):
    """Yield the file's content in pieces."""
    c = subprocess.Popen(["icat", "-r", *where(rec["offset"], rec["sector"]), src, rec["inode"]],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=ENV)
    left = rec["size"] if limit is None else min(limit, rec["size"])
    try:
        while left > 0 and (b := c.stdout.read(min(left, 1 << 20))):
            left -= len(b)
            yield b
    finally:
        c.stdout.close()
        c.kill()
        c.wait()


# ---- PhotoRec

def bytes_read(pid):
    try:
        with open(f"/proc/{pid}/io") as f:
            return int(re.search(r"rchar: (\d+)", f.read())[1])
    except (OSError, TypeError):
        return 0


def free_bytes(run, src, kind, sector=512):
    """How much free space a filesystem has, for showing progress. None if unknown."""
    if kind == "ntfs":                      # count the clusters marked unused in its own map
        with open(src, "rb") as f:
            b = f.read(512)
        cluster = int.from_bytes(b[11:13], "little") * (b[13] if b[13] < 128 else 1 << (256 - b[13]))
        total, used = int.from_bytes(b[40:48], "little") * int.from_bytes(b[11:13], "little") // cluster, 0
        c = run.start(["icat", src, "6-128"], stderr=subprocess.DEVNULL)
        while b := c.stdout.read(1 << 20):
            used += int.from_bytes(b, "little").bit_count()
        c.stdout.close()
        run.finish(c)
        return max(total - used, 0) * cluster if used else None
    c = run.start(["fsstat", src], stderr=subprocess.DEVNULL)
    count = size = None
    for line in c.stdout:                   # the totals come first; the rest can be very long
        if m := re.match(rb"(?:Free Blocks|Free Sector Count \(FS Info\)): (\d+)", line):
            count = int(m[1])
            if b"Sector" in line:
                size = sector
        elif m := re.match(rb"Block Size: (\d+)", line):
            size = int(m[1])
        if count is not None and size or line.startswith(b"BLOCK GROUP INFORMATION"):
            break
    c.kill()
    c.stdout.close()
    c.wait()
    return count * size if count is not None and size else None


def answer_yes(fd, seen, child, over):
    """PhotoRec only resumes after a question on screen. Answer it, then keep its screen output moving.
    When a resumed scan ends it goes back to its start menu instead of exiting, so end it there."""
    buf = b""
    while True:
        try:
            b = os.read(fd, 65536)
        except OSError:
            return
        if not b:
            return
        buf = (buf + b)[-20000:]
        if not seen.is_set():
            if b"Continue previous session" in buf:
                seen.set()
                buf = b""
                os.write(fd, b"y")
        elif b"Start file recovery" in buf or re.search(rb"\[\s+Quit\s+\]", buf):
            over.set()
            child.kill()


def carve(run, src, work, free_only, on_progress, resume=None, on_checkpoint=None, crowded=lambda: False):
    """Yield (record, path of PhotoRec's copy or None). The caller must delete the copy; the same
    bytes can be read from the source later. Returns True if it finished, False if it was stopped.

    on_checkpoint(text, bytes read) is called once every file before that point has been yielded.
    crowded() says whether to hold PhotoRec back while the caller catches up."""
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        ses, screen = Path(tmp) / "photorec.ses", None
        if resume:
            ses.write_bytes(resume)
            screen, inner = pty.openpty()
            c = run.start(["photorec", "/d", f"{tmp}/rec", src], cwd=tmp, stdin=inner, stdout=inner, stderr=inner)
            os.close(inner)
            seen, over = threading.Event(), threading.Event()
            threading.Thread(target=answer_yes, args=(screen, seen, c, over), daemon=True).start()
            if not seen.wait(60) and not run.stopping:
                c.kill()
                c.wait()
                raise RuntimeError("PhotoRec couldn’t continue from where it stopped.")
        else:
            c = run.start(["photorec", "/d", f"{tmp}/rec", "/cmd", src,
                           f"partition_none,options,keep_corrupted_file_no,{'freespace' if free_only else 'wholespace'},search"],
                          cwd=tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        done, count, read, held = {}, 0, 0, False
        mark, waiting = ses.stat().st_mtime_ns if resume else 0, None   # waiting: (text, read, copies not yet logged)
        try:
            while True:
                ended = c.poll() is not None
                read = bytes_read(c.pid) or read
                if on_checkpoint and waiting is None and not ended:
                    try:
                        now = ses.stat().st_mtime_ns
                        if now != mark:
                            mark, text = now, ses.read_bytes()
                            if text.rstrip().count(b"\n") >= 2:
                                waiting = (text, read, {p.name for p in Path(tmp).glob("rec.*/*") if p.name != "report.xml"})
                    except OSError:
                        pass
                listed = set()
                for xml in sorted(Path(tmp).glob("rec.*/report.xml")):
                    with open(xml, "rb") as f:
                        f.seek(done.get(xml, 0))
                        new = f.read()
                    end = new.rfind(b"</fileobject>")
                    if end < 0:
                        continue
                    end += len(b"</fileobject>")
                    done[xml] = done.get(xml, 0) + end
                    for obj in re.findall(r"<fileobject>(.*?)</fileobject>", new[:end].decode("utf-8", "replace"), re.S):
                        rec = carved(obj)
                        listed.add(rec["raw"])
                        copy = next((p for d in Path(tmp).glob("rec.*") if (p := d / rec["raw"]).is_file()), None)
                        if rec["ext"] not in NOT_FILES and rec["runs"]:
                            count += 1
                            yield rec, copy
                        elif copy:
                            copy.unlink(missing_ok=True)
                if waiting:
                    left = {n for n in waiting[2] - listed if any((d / n).exists() for d in Path(tmp).glob("rec.*"))}
                    if left:
                        waiting = (*waiting[:2], left)
                    else:
                        on_checkpoint(*waiting[:2])
                        waiting = None
                if ended:
                    break
                if crowded() != held:
                    held = not held
                    c.send_signal(signal.SIGSTOP if held and not run.stopping else signal.SIGCONT)
                on_progress(read)
                time.sleep(0.4)
        finally:
            if c.poll() is None:            # the caller gave up
                c.kill()
                c.wait()
            if screen is not None:
                os.close(screen)
        if not ses.exists() and (over.is_set() if resume else not c.returncode):
            return True
        if run.stopping:                    # everything it had found is logged by now
            if on_checkpoint and ses.exists():
                on_checkpoint(ses.read_bytes(), read)
            return False
        raise RuntimeError("PhotoRec stopped early. The temporary folder may be full." if not c.returncode
                           else f"PhotoRec stopped early (code {c.returncode}).")


def carved(obj):
    raw = os.path.basename(re.search(r"<filename>(.*?)</filename>", obj, re.S)[1])
    for a, b in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&amp;", "&")):
        raw = raw.replace(a, b)
    stem, _, ext = raw.rpartition(".")
    title = re.match(r"[a-z]\d+_(.+)", stem)
    return {"raw": raw, "ext": ext.lower(), "title": title[1].strip() if title else "",
            "size": int(re.search(r"<filesize>(\d+)", obj)[1]),
            "runs": [(int(a), int(n)) for a, n in re.findall(r"img_offset='(\d+)' len='(\d+)'", obj)]}


# ---- ddrescue

def copy_disk(run, src, image, sector, direct, on_progress):
    """Copy a failing disk. Continues where it left off if the image and its map already exist."""
    cmd = ["ddrescue", "-b", str(sector), "-r1", "--mapfile-interval=5", *(["-d"] if direct else []),
           src, image, image + ".map"]
    c = run.start(cmd, stderr=subprocess.STDOUT)
    buf = b""
    while b := os.read(c.stdout.fileno(), 4096):
        buf = (buf + b)[-4000:]
        pct = re.findall(rb"pct rescued:\s+([\d.]+)%", buf)
        if pct:
            on_progress(float(pct[-1]) / 100)
    run.finish(c, 60)
    if c.returncode:
        last = [l for l in buf.decode("utf-8", "replace").splitlines() if l.strip()]
        raise RuntimeError("Copying failed: " + (last[-1] if last else f"code {c.returncode}"))
