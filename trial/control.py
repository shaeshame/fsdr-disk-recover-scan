#!/usr/bin/env python3
"""Can a GUI follow and stop the engines?  usage: control.py IMAGEDIR WORKDIR"""
import os, re, shutil, signal, subprocess, sys, time, hashlib
from pathlib import Path

imgs, work = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
shutil.rmtree(work, ignore_errors=True); work.mkdir(parents=True)
ENV = {**os.environ, "TERM": "xterm"}

# --- PhotoRec: progress, stop, resume, on a mostly empty 12 GB sparse image
big = work / "big.img"
shutil.copy(imgs / "fat-formatted.img", big); os.truncate(big, 12 << 30)
for sig in (signal.SIGINT, signal.SIGTERM):
    d = work / sig.name; d.mkdir()
    p = subprocess.Popen(["photorec", "/log", "/d", str(d / "rec"), "/cmd", str(big),
                          "partition_none,options,keep_corrupted_file_no,wholespace,search"],
                         cwd=d, env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    os.set_blocking(p.stdout.fileno(), False)
    buf, t0, sent = b"", time.time(), None
    while p.poll() is None and time.time() - t0 < 60:
        buf += p.stdout.read() or b""
        if sent is None and time.time() - t0 > 2.5:
            p.send_signal(sig); sent = time.time()
        time.sleep(0.05)
    took = time.time() - (sent or t0)
    if p.poll() is None: p.kill(); p.wait()
    buf += p.stdout.read() or b""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", " ", buf.decode(errors="replace"))
    hits = re.findall(r"Pass \d[^\r\n]{0,80}", text)
    print(f"photorec {sig.name}: sent={sent is not None} exit={p.returncode} after {took:.1f}s, "
          f"progress updates={len(hits)}")
    print("   samples:", [h.strip() for h in hits[:1] + hits[-2:]])
    print("   files:", len(list(d.glob('rec.*/*'))), " session file:", (d / "photorec.ses").exists())
    if (d / "photorec.ses").exists(): print("   ses:", (d / "photorec.ses").read_text()[:300].replace("\n", " | "))
big.unlink()

# --- ddrescue: simulated bad areas via --test-mode, then interrupt-free resume
src = imgs / "fat-formatted.img"; size = src.stat().st_size
bad = [(20 << 20, 64 << 10), (50 << 20, 4096)]
lines, pos = ["0x0 ? 1"], 0
for start, n in bad:
    lines += [f"{pos:#x} {start-pos:#x} +", f"{start:#x} {n:#x} -"]; pos = start + n
lines.append(f"{pos:#x} {size-pos:#x} +")
(work / "bad.map").write_text("\n".join(lines) + "\n")
out, mp = work / "copy.img", work / "copy.map"
cmd = ["ddrescue", f"--test-mode={work/'bad.map'}", "-r1", "--mapfile-interval=1", str(src), str(out), str(mp)]
r = subprocess.run(cmd + ["--size=40Mi"], capture_output=True, text=True)
print("ddrescue part 1 exit", r.returncode)
r = subprocess.run(cmd, capture_output=True, text=True)
print("ddrescue resumed exit", r.returncode, r.stderr[-200:])
print(re.sub(r"\x1b\[A", "", r.stdout)[-700:])
print(mp.read_text())
a, b = src.read_bytes(), out.read_bytes()
good = all(a[s:e] == b[s:e] for s, e in [(0, bad[0][0]), (sum(bad[0]), bad[1][0]), (sum(bad[1]), size)])
print("good areas identical:", good)
