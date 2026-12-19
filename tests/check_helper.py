"""Test the admin helper on a throwaway loop device made from a trial image. Asks for your password.

usage: python3 -m tests.check_helper IMAGEDIR
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

images = Path(sys.argv[1]).resolve()
img = images / "ntfs-formatted.img"
lost = json.loads(img.with_suffix(".json").read_text())["lost"]
before = hashlib.sha256(img.read_bytes()).hexdigest()
out = subprocess.run(["udisksctl", "loop-setup", "-r", "-f", str(img), "--no-user-interaction"],
                     capture_output=True, text=True, check=True).stdout
dev = re.search(r"/dev/loop\d+", out).group()
print("test device", dev, flush=True)
helper = Path(__file__).resolve().parent.parent / "filescav" / "helper.py"
p = subprocess.Popen(["pkexec", "/usr/bin/python3", "-I", str(helper), dev], text=True,
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE)


def until(*names):
    items = []
    for line in p.stdout:
        m = json.loads(line)
        items += m.get("items", [])
        if m["event"] in names or m["event"] == "error":
            return m, items
    sys.exit(f"scanner ended, code {p.wait()} (126 or 127 means the password prompt was dismissed)")


def send(**kw):
    p.stdin.write(json.dumps(kw) + "\n")
    p.stdin.flush()


def recover(items, d):
    send(cmd="recover", ids=[i["id"] for i in items if not i["system"]], dest=d, keep=True)
    print(until("finished")[0])
    got = {hashlib.sha256(f.read_bytes()).hexdigest() for f in Path(d).rglob("*") if f.is_file()}
    print(f"{sum(m['sha256'] in got for m in lost.values())}/{len(lost)} exact;",
          "saved as you:", all(f.stat().st_uid == os.getuid() for f in Path(d).rglob("*")))


print(until("ready")[0], flush=True)
st = Path(f"/proc/{p.pid}/status").read_text()
print("scanner user ids", re.search(r"Uid:\s+(.*)", st)[1].split(), "| admin powers", re.search(r"CapEff:\s+(\S+)", st)[1],
      "| locked", re.search(r"NoNewPrivs:\s+(\d)", st)[1])
try:
    os.close(os.open(f"/proc/{p.pid}/root/run/filescav/source", os.O_WRONLY))
    print("PROBLEM: source can be written to")
except OSError as e:
    print("writing to the source is refused:", e.strerror)
print("hidden from other programs:", not os.path.exists("/run/filescav/source"))
send(cmd="scan", case="formatted")
end, items = until("scanned")
print(end)
with tempfile.TemporaryDirectory() as d:
    recover(items, d)
with tempfile.TemporaryDirectory() as d:                    # the failing-disk route: copy first, then scan the copy
    send(cmd="scan", case="failing", image=f"{d}/copy.img")
    end, items = until("scanned")
    print("via copy:", end, "| copy identical:", hashlib.sha256(Path(f"{d}/copy.img").read_bytes()).hexdigest() == before)
p.stdin.close()
print("exit", p.wait(30), "| image unchanged:", hashlib.sha256(img.read_bytes()).hexdigest() == before)
subprocess.run(["udisksctl", "unmount", "-b", dev, "--no-user-interaction"], capture_output=True)
