"""Found files, folders, filters and sorting. No widgets in here, so it can be tested alone."""
from dataclasses import dataclass
from datetime import datetime

from gi.repository import GObject

KINDS = {
    "Pictures": "jpg jpeg png gif bmp tif tiff webp heic raw cr2 nef svg",
    "Documents": "pdf txt doc docx odt rtf xls xlsx ods csv ppt pptx odp md html",
    "Archives": "zip 7z rar gz tar xz bz2 iso",
    "Video": "mp4 mov avi mkv wmv mpg webm m4v",
    "Audio": "mp3 wav flac ogg m4a aac wma",
}
KIND_OF = {ext: kind for kind, exts in KINDS.items() for ext in exts.split()}
NO_NAME = "Files without names"
# the last three replace the others once a file has been saved
STATUSES = ("Good", "Unknown", "Poor", "Recovered", "Incomplete", "Failed")


class Item(GObject.Object):
    """One recoverable file."""

    def __init__(self, name, folder, size, modified=None, status="Unknown", reason="",
                 engines=(), system=False, named=True, id=None):
        super().__init__()
        self.ticked, self.node = False, None
        self.set(name, folder, size, modified, status, reason, engines, system, named, id)

    def set(self, name, folder, size, modified=None, status="Unknown", reason="",
            engines=(), system=False, named=True, id=None):
        self.name, self.size, self.status, self.reason = name, size, status, reason
        self.engines, self.system, self.named, self.id = tuple(engines), system, named, id
        self.modified = datetime.fromisoformat(modified) if modified else None
        self.ext = name.rpartition(".")[2].lower() if "." in name else ""
        self.kind = KIND_OF.get(self.ext, "Other")
        self.folder = folder if named else f"{NO_NAME}/{self.kind}"


class Folder(GObject.Object):
    def __init__(self, name, parent=None):
        super().__init__()
        self.name, self.parent = name, parent
        self.children, self.items = {}, {}    # items: a dict used as an ordered set
        self.total = self.ticked = 0        # ordinary files, in here and below
        self.system_total = self.system_ticked = 0

    def all_items(self):
        yield from self.items
        for child in self.children.values():
            yield from child.all_items()

    def child(self, name):
        if name not in self.children:
            self.children[name] = Folder(name, self)
        return self.children[name]

    @property
    def state(self):
        """"none", "some" or "all" of the files below are ticked"""
        if not self.ticked and not self.system_ticked:
            return "none"
        # hidden system files shouldn't stop a folder from counting as fully ticked
        full = self.ticked == self.total if self.total else self.system_ticked == self.system_total
        return "all" if full else "some"


@dataclass
class Filter:
    text: str = ""
    kind: str | None = None
    status: str | None = None
    min_size: int = 0
    since: datetime | None = None
    hide_system: bool = True

    def accepts(self, i):
        return not (
            (self.hide_system and i.system)
            or (self.kind and i.kind != self.kind)
            or (self.status and i.status != self.status)
            or i.size < self.min_size
            or (self.since and (i.modified is None or i.modified < self.since))
            or (self.text and self.text not in i.name.lower() and self.text not in i.folder.lower()))


SORT_KEYS = {
    "name": lambda i: i.name.lower(),
    "kind": lambda i: (i.kind, i.ext),
    "folder": lambda i: i.folder.lower(),
    "status": lambda i: STATUSES.index(i.status),
    "size": lambda i: i.size,
    "modified": lambda i: i.modified or datetime.min,
    "engines": lambda i: i.engines,
}


class Results:
    """All found files, with ticks and running totals."""

    def __init__(self, title, items):
        self.items = {}                     # a dict used as an ordered set
        self.root = Folder(title)
        self.ticked_count = self.ticked_size = 0
        for i in items:
            self.add(i)

    def add(self, i):
        self.items[i] = None
        node = self.root
        for part in filter(None, i.folder.split("/")):
            node = node.child(part)
        i.node = node
        node.items[i] = None
        self.count(i, 1)

    def remove(self, i):
        self.tick([i], False)
        self.count(i, -1)
        del self.items[i], i.node.items[i]
        i.node = None

    def count(self, i, step):
        node = i.node
        while node:
            if i.system:
                node.system_total += step
            else:
                node.total += step
            node = node.parent

    def tick(self, items, on=True):
        for i in items:
            if i.ticked == on:
                continue
            i.ticked = on
            step = 1 if on else -1
            self.ticked_count += step
            self.ticked_size += step * i.size
            node = i.node
            while node:
                if i.system:
                    node.system_ticked += step
                else:
                    node.ticked += step
                node = node.parent

    def shown(self, flt, folder=None, sort="name", descending=False):
        pool = self.items if folder in (None, self.root) else folder.all_items()
        return sorted(filter(flt.accepts, pool), key=SORT_KEYS[sort], reverse=descending)


def human(n):
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "bytes" or n >= 100 else f"{n:.1f} {unit}"
        n /= 1000
