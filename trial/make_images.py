#!/usr/bin/env python3
"""Build small test images with known deleted / reformatted files. Never touches real disks.

usage: make_images.py OUTDIR
"""
import hashlib, io, json, os, random, re, subprocess, sys, time, zipfile
from pathlib import Path
from PIL import Image

SIZE = 96 * 1024 * 1024
MKFS = {
    "fat": ["mkfs.vfat", "-F", "32", "-n", "TRIAL"],
    "ntfs": ["mkfs.ntfs", "-F", "-Q", "-q", "-L", "TRIAL"],
    "ext4": ["mkfs.ext4", "-F", "-q", "-L", "TRIAL", "-E",
             f"nodiscard,root_owner={os.getuid()}:{os.getgid()}"],
}


def run(*cmd):
    return subprocess.run(cmd, check=True, text=True, capture_output=True).stdout


def samples(seed):
    """name -> bytes. Noise content so every file is unique and realistically sized."""
    rnd = random.Random(seed)
    files = {}
    for i in range(6):
        w, h = rnd.randint(300, 900), rnd.randint(300, 700)
        im = Image.frombytes("RGB", (w // 8, h // 8), rnd.randbytes((w // 8) * (h // 8) * 3)).resize((w, h))
        for ext, fmt in (("jpg", "JPEG"), ("png", "PNG")):
            b = io.BytesIO(); im.save(b, fmt)
            files[f"Photos/Holiday {i}/img_{i}.{ext}"] = b.getvalue()
    for i in range(3):
        b = io.BytesIO(); im.save(b, "PDF", title=f"report {seed} {i}")
        files[f"Documents/report {i}.pdf"] = b.getvalue()
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr("data.bin", rnd.randbytes(rnd.randint(50_000, 900_000)))
        files[f"Documents/archive {i}.zip"] = b.getvalue()
        files[f"Documents/notes {i}.txt"] = "".join(
            f"line {n} note {rnd.random()}\n" for n in range(900)).encode()
    return files


class Mounted:
    """Mount an image file through udisks (no root needed)."""
    def __init__(self, img): self.img = str(img)

    def __enter__(self):
        out = run("udisksctl", "loop-setup", "-f", self.img, "--no-user-interaction")
        self.dev = re.search(r"/dev/loop\d+", out).group()
        for attempt in range(20):           # the desktop may automount it first
            time.sleep(0.3)
            target = subprocess.run(["findmnt", "-no", "TARGET", self.dev], text=True,
                                    capture_output=True).stdout.strip()
            if target:
                return Path(target.splitlines()[0])
            if attempt == 4:
                subprocess.run(["udisksctl", "mount", "-b", self.dev, "--no-user-interaction"],
                               capture_output=True)
        raise RuntimeError(f"could not mount {self.dev}")

    def __exit__(self, *exc):
        os.sync()
        run("udisksctl", "unmount", "-b", self.dev, "--no-user-interaction")
        for _ in range(20):                 # autoclear detaches the loop device
            if self.img not in run("losetup", "-l"):
                return
            time.sleep(0.3)
        raise RuntimeError(f"{self.dev} still attached")


def write(root, files):
    for name, data in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def manifest(files):
    return {n: {"size": len(d), "sha256": hashlib.sha256(d).hexdigest()} for n, d in files.items()}


def main(out):
    out.mkdir(parents=True, exist_ok=True)
    for fs, mkfs in MKFS.items():
        files = samples(fs)
        for case in ("deleted", "formatted"):
            img = out / f"{fs}-{case}.img"
            img.unlink(missing_ok=True)
            with open(img, "wb") as f:
                f.truncate(SIZE)
            run(*mkfs, str(img))
            with Mounted(img) as root:
                write(root, files)
            lost = files
            if case == "deleted":           # separate mount, so data really is on disk first
                lost = {n: d for i, (n, d) in enumerate(files.items()) if i % 2 == 0}
                with Mounted(img) as root:
                    fstype = run("findmnt", "-no", "FSTYPE", str(root)).strip()
                    for n in lost:
                        (root / n).unlink()
            else:
                run(*mkfs, str(img))
            (out / f"{img.stem}.json").write_text(json.dumps(
                {"fs": fs, "case": case, "driver": fstype, "lost": manifest(lost)}, indent=1))
            print(img.name, "driver", fstype, "lost files:", len(lost), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
