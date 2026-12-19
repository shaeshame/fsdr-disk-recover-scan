#!/usr/bin/env python3
"""Score Sleuth Kit and PhotoRec on the images from make_images.py.  usage: score.py IMAGEDIR WORKDIR"""
import hashlib, json, os, re, shutil, subprocess, sys
from collections import Counter
from pathlib import Path

ENV = {**os.environ, "TERM": "xterm"}
sha = lambda b: hashlib.sha256(b).hexdigest()


def sleuthkit(img):
    """[(path, bytes)] for every deleted regular file with content."""
    found = []
    out = subprocess.run(["fls", "-rdp", str(img)], capture_output=True).stdout.decode(errors="replace")
    for line in out.splitlines():
        m = re.match(r"\S+/r \* ([\d-]+)(?:\(realloc\))?:\t(.*)", line)
        if m:
            data = subprocess.run(["icat", "-r", str(img), m[1]], capture_output=True).stdout
            if data:
                found.append((m[2], data))
    return found


def photorec(img, work, space):
    shutil.rmtree(work, ignore_errors=True); work.mkdir(parents=True)
    subprocess.run(["photorec", "/log", "/logname", str(work / "log"), "/d", str(work / "rec"),
                    "/cmd", str(img), f"options,keep_corrupted_file_no,{space},search"],
                   cwd=work, env=ENV, stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
    return [(p.name, p.read_bytes()) for p in work.glob("rec.*/*")
            if p.name != "report.xml"]          # PhotoRec's own report


def score(found, lost):
    by_hash = {}
    for n, d in found:
        by_hash.setdefault(sha(d), []).append(n)
    exact = [n for n, m in lost.items() if m["sha256"] in by_hash]
    named = [n for n in exact if any(os.path.basename(f) == os.path.basename(n) for f in by_hash[lost[n]["sha256"]])]
    missed = Counter(n.rsplit(".", 1)[1] for n in lost if n not in exact)
    return f"{len(exact):2}/{len(lost)} exact, {len(named):2} with name, {len(found):3} files output, missed {dict(missed)}"


def main(imgs, work):
    for j in sorted(imgs.glob("*.json")):
        lost, img = json.loads(j.read_text())["lost"], j.with_suffix(".img").resolve()
        print(j.stem)
        print("  sleuthkit         ", score(sleuthkit(img), lost))
        for space in ("freespace", "wholespace"):
            print(f"  photorec {space:10}", score(photorec(img, work / j.stem / space, space), lost), flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
