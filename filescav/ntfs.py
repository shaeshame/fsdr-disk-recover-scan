"""Read leftover NTFS file records after a quick format.

A quick format writes a new, small file table over the start of the old one. The rest of the old
table usually survives just past it, with names, folders and locations intact.
Limits: the old volume must have started at the same place with the same cluster size, and only
the first stretch of the old table is followed.
"""
import struct
from datetime import datetime, timedelta

CHUNK = 4 << 20
GAP = 64 << 20                              # stop after this much space with no records


def boot(read):
    """(cluster size, MFT position, record size) or None"""
    b = read(0, 512)
    if len(b) < 512 or b[3:7] != b"NTFS":
        return None
    sector, = struct.unpack_from("<H", b, 11)
    per = b[13] if b[13] < 128 else 1 << (256 - b[13])
    cluster = sector * per
    raw, = struct.unpack_from("<b", b, 64)
    record = raw * cluster if raw > 0 else 1 << -raw
    if sector not in (512, 1024, 2048, 4096) or not cluster or record not in (1024, 2048, 4096):
        return None
    return cluster, struct.unpack_from("<Q", b, 48)[0] * cluster, record


def fix(raw):
    """Undo the per-sector update marks. None if the record is torn."""
    r = bytearray(raw)
    at, count = struct.unpack_from("<HH", r, 4)
    if count != len(r) // 512 + 1 or at + count * 2 > len(r):
        return None
    for i in range(1, count):
        if r[i * 512 - 2:i * 512] != r[at:at + 2]:
            return None
        r[i * 512 - 2:i * 512] = r[at + 2 * i:at + 2 * i + 2]
    return bytes(r)


def runs(a, cluster):
    """[(position or None for a hole, length)]"""
    p, lcn, out = struct.unpack_from("<H", a, 32)[0], 0, []
    while p < len(a) and a[p]:
        n, o = a[p] & 15, a[p] >> 4
        if not n or p + 1 + n + o > len(a):
            return None
        count = int.from_bytes(a[p + 1:p + 1 + n], "little")
        if o:
            lcn += int.from_bytes(a[p + 1 + n:p + 1 + n + o], "little", signed=True)
        if lcn < 0 or not count:
            return None
        out.append((lcn * cluster if o else None, count * cluster))
        p += 1 + n + o
    return out


def parse(r, cluster, volume):
    """dict for one record, or None"""
    p, rec = struct.unpack_from("<H", r, 20)[0], {"name": None, "dir": bool(r[22] & 2), "note": ""}
    while p + 24 <= len(r):
        kind, size = struct.unpack_from("<II", r, p)
        if kind == 0xFFFFFFFF or size < 24 or p + size > len(r):
            break
        a = r[p:p + size]
        if kind == 0x10 and size >= 40:
            when = struct.unpack_from("<Q", a, struct.unpack_from("<H", a, 20)[0] + 8)[0]
            try:
                rec["modified"] = (datetime(1601, 1, 1) + timedelta(microseconds=when // 10)).isoformat(" ", "seconds")
            except OverflowError:
                pass
        elif kind == 0x30:
            v = a[struct.unpack_from("<H", a, 20)[0]:]
            if len(v) >= 66 and (rec["name"] is None or v[65] != 2):    # prefer the long name to the DOS one
                rec["parent"] = int.from_bytes(v[:6], "little")
                rec["name"] = v[66:66 + 2 * v[64]].decode("utf-16le", "replace")
        elif kind == 0x80 and a[9] == 0:
            flags, = struct.unpack_from("<H", a, 12)
            if flags & 0x4001:
                rec["note"] = "The file was stored compressed or encrypted, which isn’t supported."
            if a[8] == 0:
                n, at = struct.unpack_from("<IH", a, 16)
                rec["data"], rec["size"] = a[at:at + n], n
            elif struct.unpack_from("<Q", a, 16)[0] == 0 and size >= 64:
                found = runs(a, cluster)
                total, = struct.unpack_from("<Q", a, 48)
                if found and sum(n for _, n in found) >= total and all(
                        s is None or s + n <= volume for s, n in found):
                    rec["runs"], rec["size"] = found, total
        p += size
    return rec if rec["name"] else None


def old_files(read, volume, stopped=lambda: False):
    """Yield dicts (path, size, modified, note, and runs or data) for files from before the format."""
    info = boot(read)
    if not info:
        return
    cluster, start, size = info
    recs, pos, last = {}, start, start
    while pos < volume and pos - last < GAP and not stopped():
        block = read(pos, min(CHUNK, volume - pos))
        if not block:
            break
        for i in range(0, len(block) - size + 1, size):
            if block[i:i + 4] != b"FILE":
                continue
            last = pos + i
            r = fix(block[i:i + size])
            if r is None or len(r) < 48:
                continue
            number = struct.unpack_from("<I", r, 44)[0] if struct.unpack_from("<H", r, 4)[0] >= 48 else (pos + i - start) // size
            rec = parse(r, cluster, volume)
            if rec and number >= 24:
                recs.setdefault(number, rec)
        pos += len(block)

    def folder(n):
        parts, seen = [], set()
        while n != 5:
            if n not in recs or n in seen or not recs[n]["dir"]:
                parts.append("Unknown folder")
                break
            seen.add(n)
            parts.append(recs[n]["name"])
            n = recs[n]["parent"]
        return "/".join(p.replace("/", "_") for p in reversed(parts))
    for rec in recs.values():
        if not rec["dir"] and rec.get("size"):
            yield {"name": rec["name"], "folder": folder(rec["parent"]), "size": rec["size"],
                   "modified": rec.get("modified"), "note": rec["note"], "runs": rec.get("runs"), "data": rec.get("data")}
