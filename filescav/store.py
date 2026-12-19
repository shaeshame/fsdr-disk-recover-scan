"""A saved scan: a folder with meta.json (what and how far), found.jsonl (a log of every file found)
and photorec.ses (where the deep scan had got to). The log is only ever added to, so a crash can
lose the last moments but not what came before."""
import base64
import fcntl
import json
import os
import time

FILES = ("meta.json", "found.jsonl", "photorec.ses")


def default_home():
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "filescav", "scans")


def new_folder(parent):
    return os.path.join(parent, time.strftime("scan-%Y%m%d-%H%M%S"))


def read_meta(folder):
    try:
        with open(os.path.join(folder, "meta.json")) as f:
            meta = json.load(f)
        return meta if "source" in meta and "stage" in meta else None
    except (OSError, ValueError, TypeError):
        return None


def saved_scans(parent=None):
    """[(folder, meta)] newest first"""
    parent = parent or default_home()
    try:
        names = os.listdir(parent)
    except OSError:
        return []
    found = [(p, m) for n in names if (m := read_meta(p := os.path.join(parent, n)))]
    return sorted(found, key=lambda x: x[1].get("time", 0), reverse=True)


def delete(folder):
    """Remove a saved scan, touching only the files it consists of."""
    if read_meta(folder) is None:
        return
    for name in ("found.jsonl", "photorec.ses", "photorec.ses.new", "meta.json.new", "meta.json"):
        try:
            os.unlink(os.path.join(folder, name))
        except FileNotFoundError:
            pass
    try:
        os.rmdir(folder)
    except OSError:
        pass                                # something else is in there: leave it


class Store:
    def __init__(self, folder):
        self.folder, self.info = folder, {}
        os.makedirs(folder, mode=0o700, exist_ok=True)
        self.log = open(os.path.join(folder, "found.jsonl"), "a+b")
        os.fchmod(self.log.fileno(), 0o600)
        for _ in range(60):                 # a scanner that was just closed may still be finishing
            try:
                fcntl.flock(self.log, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.5)
        else:
            raise RuntimeError("This saved scan is still open somewhere else.")

    def load(self):
        """The files found so far, in order."""
        self.info = read_meta(self.folder) or {}
        self.log.seek(0)
        recs, good = [], 0
        for line in self.log:
            try:
                d = json.loads(line)
            except ValueError:
                break                       # torn by a crash
            good += len(line)
            if "u" in d:
                recs[d.pop("u")].update(d)
            else:
                if d.get("data"):
                    d["data"] = base64.b64decode(d["data"])
                recs.append(d)
        self.log.truncate(good)
        self.log.seek(0, os.SEEK_END)
        return recs

    def clear(self):
        self.log.truncate(0)
        try:
            os.unlink(os.path.join(self.folder, "photorec.ses"))
        except FileNotFoundError:
            pass

    def write(self, d):
        self.log.write(json.dumps(d, separators=(",", ":")).encode() + b"\n")

    def add(self, rec):
        self.write({**rec, "data": base64.b64encode(rec["data"]).decode()} if rec.get("data") else rec)

    def update(self, id, fields):
        self.write({"u": id, **fields})

    def sync(self):
        self.log.flush()
        os.fsync(self.log.fileno())

    def replace(self, name, data):
        path = os.path.join(self.folder, name)
        with open(path + ".new", "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + ".new", path)

    def meta(self, **kw):
        self.sync()
        self.info.update(kw, time=time.time())
        self.replace("meta.json", json.dumps(self.info).encode())

    def checkpoint(self, text):
        """Only call once every file the checkpoint has passed is in the log."""
        self.sync()
        self.replace("photorec.ses", text)

    def last_checkpoint(self):
        try:
            with open(os.path.join(self.folder, "photorec.ses"), "rb") as f:
                return f.read()
        except OSError:
            return None

    def close(self):
        self.log.close()
