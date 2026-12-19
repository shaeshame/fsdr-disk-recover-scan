#!/usr/bin/env python3
"""Prototype: list and read files from leftover NTFS file records after a quick format.
usage: old_mft.py IMAGE   (assumes 4 KiB clusters and an NTFS volume starting at byte 0)"""
import struct, sys

CL = 4096


def records(b):
    start = struct.unpack_from("<Q", b, 48)[0] * CL   # MFT location, from the boot sector
    for pos in range(0, len(b) - 1023, 1024):
        if b[pos:pos + 4] != b"FILE":
            continue
        r = bytearray(b[pos:pos + 1024])
        uo, uc = struct.unpack_from("<HH", r, 4)
        if uo + uc * 2 > 1024 or uc != 3:
            continue
        for i in range(1, uc):              # undo the per-sector update sequence
            r[i * 512 - 2:i * 512] = r[uo + 2 * i:uo + 2 * i + 2]
        # older-style headers have no record number, so fall back to the position
        yield (struct.unpack_from("<I", r, 44)[0] if uo >= 48 else (pos - start) // 1024), bytes(r)


def runs(a):
    p, lcn = struct.unpack_from("<H", a, 32)[0], 0
    while p < len(a) and a[p]:
        n, o = a[p] & 15, a[p] >> 4
        count = int.from_bytes(a[p + 1:p + 1 + n], "little")
        if o:
            lcn += int.from_bytes(a[p + 1 + n:p + 1 + n + o], "little", signed=True)
        yield (lcn if o else None), count
        p += 1 + n + o


def files(b):
    """[(path, bytes)]"""
    info = {}
    for num, r in records(b):
        p, name, parent, data = struct.unpack_from("<H", r, 20)[0], None, None, None
        isdir = r[22] & 2
        while p + 8 <= 1024:
            kind, size = struct.unpack_from("<II", r, p)
            if kind == 0xFFFFFFFF or size < 24 or p + size > 1024:
                break
            a = r[p:p + size]
            if kind == 0x30:
                v = a[struct.unpack_from("<H", a, 20)[0]:]
                if name is None or v[65] != 2:   # prefer the long name to the DOS one
                    parent = int.from_bytes(v[:6], "little")
                    name = v[66:66 + 2 * v[64]].decode("utf-16le", "replace")
            elif kind == 0x80 and a[9] == 0:
                if a[8] == 0:
                    ln, off = struct.unpack_from("<IH", a, 16)
                    data = a[off:off + ln]
                else:
                    ln = struct.unpack_from("<Q", a, 48)[0]
                    data = b"".join(bytes(c * CL) if l is None else b[l * CL:(l + c) * CL]
                                    for l, c in runs(a))[:ln]
            p += size
        if name and (num not in info or not info[num][3]):
            info[num] = (name, parent, data, isdir)

    def path(n, depth=0):
        if n == 5 or depth > 40: return ""
        if n not in info: return "(unknown folder)/"
        return path(info[n][1], depth + 1) + info[n][0] + "/"
    return [(path(n)[:-1], i[2]) for n, i in info.items() if not i[3] and n >= 24 and i[2]]


if __name__ == "__main__":
    for p, d in files(open(sys.argv[1], "rb").read()):
        print(len(d), p)
