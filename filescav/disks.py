"""Which disks exist, and which physical disk a folder or device really lives on."""
import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass, field

from .model import human

SYS = "/sys/dev/block"
# filesystems that don't sit on a local disk, so can't be the disk being recovered
NOT_ON_DISK = {"tmpfs", "ramfs", "nfs", "nfs4", "cifs", "smb3", "fuse.sshfs", "fuse.rclone", "9p", "virtiofs"}


@dataclass
class Source:
    path: str
    title: str
    size: int
    fs: str = ""
    mounts: list = field(default_factory=list)
    is_disk: bool = False           # a whole disk that has partitions
    is_image: bool = False
    serial: str = ""
    uuid: str = ""                  # partition identity, which survives a new /dev name
    avoid: int | None = None        # for a copy of a disk: the original, which mustn't be written to

    @property
    def details(self):
        bits = [human(self.size), self.fs, self.path]
        if self.mounts:
            bits.append("in use at " + ", ".join(self.mounts))
        return " · ".join(b for b in bits if b)


def list_disks():
    """[(disk title, [Source, ...])]"""
    out = subprocess.run(["lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,SIZE,MODEL,SERIAL,FSTYPE,LABEL,MOUNTPOINTS,PARTUUID"],
                         capture_output=True, text=True, check=True).stdout
    groups = []
    for d in json.loads(out)["blockdevices"]:
        if (d["type"] not in ("disk", "loop") or d["fstype"] == "squashfs" or not d["size"]
                or d["name"].startswith(("zram", "ram"))):
            continue
        model = (d["model"] or ("Image device" if d["type"] == "loop" else "Disk")).strip()
        rows = []

        def add(n, depth=0):
            kids = n.get("children") or []
            mounts = [m for m in n["mountpoints"] if m]
            if n["size"] >= 2 ** 20:
                title = "Whole disk" if not depth else n["label"] or f"Partition {n['name']}"
                rows.append(Source(n["path"], title, n["size"], n["fstype"] or "", mounts,
                                   is_disk=not depth and bool(kids), serial=d["serial"] or "",
                                   uuid=n["partuuid"] or ""))
            for k in kids:
                add(k, depth + 1)
        add(d)
        groups.append((f"{model} ({human(d['size'])})", rows))
    return groups


def image_source(path):
    return Source(path, os.path.basename(path), os.path.getsize(path), is_image=True)


def same_source(saved):
    """Find the disk or image a saved scan came from, or None."""
    if saved["is_image"]:
        try:
            s = image_source(saved["path"])
        except OSError:
            return None
        return s if s.size == saved["size"] else None
    known = bool(saved["uuid"] or saved["serial"])
    for _, rows in list_disks():
        for s in rows:
            if s.size == saved["size"] and (s.uuid, s.serial) == (saved["uuid"], saved["serial"]) and (
                    known or s.path == saved["path"]):
                return s
    return None


def physical(devno):
    """Physical disks under a block device number, looking through partitions, LVM, LUKS and RAID."""
    link = f"{SYS}/{os.major(devno)}:{os.minor(devno)}"
    if not os.path.exists(link):
        return set()
    path = os.path.realpath(link)
    if os.path.exists(f"{path}/partition"):
        path = os.path.dirname(path)
    slaves = os.listdir(f"{path}/slaves") if os.path.isdir(f"{path}/slaves") else []
    if not slaves:
        return {os.path.basename(path)}
    found = set()
    for s in slaves:
        with open(f"{path}/slaves/{s}/dev") as f:
            major, minor = f.read().strip().split(":")
        found |= physical(os.makedev(int(major), int(minor)))
    return found


def disks_of_folder(path):
    """Physical disks a folder is stored on. Empty when not on a local disk; None when unclear."""
    devno = os.stat(path).st_dev
    if os.path.exists(f"{SYS}/{os.major(devno)}:{os.minor(devno)}"):
        return physical(devno)
    out = subprocess.run(["findmnt", "-J", "-v", "-o", "SOURCE,FSTYPE", "-T", path],
                         capture_output=True, text=True).stdout
    try:
        fs = json.loads(out)["filesystems"][0]
    except (ValueError, KeyError, IndexError):
        return None
    if fs["fstype"] in NOT_ON_DISK:
        return set()
    if fs["fstype"] == "btrfs":             # may span several disks; list them all
        found = set()
        out = subprocess.run(["lsblk", "-J", "-o", "PATH,UUID"], capture_output=True, text=True).stdout
        flat = []

        def walk(nodes):
            for n in nodes:
                flat.append(n)
                walk(n.get("children") or [])
        walk(json.loads(out)["blockdevices"])
        uuid = next((n["uuid"] for n in flat if n["path"] == fs["source"]), None)
        if not uuid:
            return None
        for n in flat:
            if n["uuid"] == uuid:
                found |= physical(os.stat(n["path"]).st_rdev)
        return found
    try:
        st = os.stat(fs["source"])
        return physical(st.st_rdev) or None if stat.S_ISBLK(st.st_mode) else None
    except OSError:
        return None


def destination_problem(path, needed, source_dev=None):
    """Why files can't be saved in this folder, or None. source_dev: device number being recovered."""
    if not path:
        return "Choose a folder first"
    if not os.path.isdir(path):
        return "That folder doesn’t exist"
    if source_dev is not None:
        disks = disks_of_folder(path)
        source = physical(source_dev)
        if disks is None or not source:
            return "Can’t tell which disk that folder is on, so it isn’t safe to use"
        if disks & source:
            return "That folder is on the disk you’re recovering from. Saving there could destroy lost files"
    if not os.access(path, os.W_OK | os.X_OK):
        return "You can’t save files in that folder"
    free = shutil.disk_usage(path).free
    if free < needed:
        return f"Not enough space: {human(free)} free, {human(needed)} needed"
    return None


def device_number(path):
    """Device number for a block device, None for an ordinary file."""
    st = os.stat(path)
    return st.st_rdev if stat.S_ISBLK(st.st_mode) else None
