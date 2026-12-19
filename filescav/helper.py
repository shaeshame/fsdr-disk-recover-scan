#!/usr/bin/python3
"""The only part that runs with admin rights.  pkexec /usr/bin/python3 -I helper.py /dev/DISK

It makes a read-only copy of one disk's device node, visible only to the scanner, then gives up
all admin rights for good and starts the scanner as the user who asked. It never reads or writes
the disk itself. Deliberately self-contained: it imports nothing from the rest of the app.
"""
import ctypes
import os
import pwd
import stat
import subprocess
import sys

BASE = "/run/filescav"
NODE = f"{BASE}/source"
PR_SET_NO_NEW_PRIVS = 38


def main():
    if os.geteuid() != 0 or "PKEXEC_UID" not in os.environ or len(sys.argv) != 2:
        sys.exit("helper: start this through pkexec with one device")
    user = pwd.getpwuid(int(os.environ["PKEXEC_UID"]))
    if user.pw_uid == 0:
        sys.exit("helper: refusing to run the scanner as root")
    device = os.path.realpath(sys.argv[1])
    st = os.stat(device)
    if not device.startswith("/dev/") or not stat.S_ISBLK(st.st_mode):
        sys.exit("helper: not a disk")

    # A private view of the filesystem: the node below exists only for this process tree.
    # "slave" means disks plugged in later still show up here, but nothing leaks out.
    os.makedirs(BASE, mode=0o755, exist_ok=True)
    os.unshare(os.CLONE_NEWNS)
    subprocess.run(["/usr/bin/mount", "--make-rslave", "/"], check=True)
    subprocess.run(["/usr/bin/mount", "-t", "tmpfs", "-o", "mode=0755,size=64k,nosuid,noexec",
                    "filescav", BASE], check=True)
    # Owned by root and group-readable only, so the scanner can't write to it or change that
    os.mknod(NODE, stat.S_IFBLK | 0o000, st.st_rdev)
    os.chown(NODE, 0, user.pw_gid)
    os.chmod(NODE, 0o040)

    os.initgroups(user.pw_name, user.pw_gid)
    os.setresgid(user.pw_gid, user.pw_gid, user.pw_gid)
    os.setresuid(user.pw_uid, user.pw_uid, user.pw_uid)
    if ctypes.CDLL(None, use_errno=True).prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        sys.exit("helper: could not lock out admin rights")
    if os.geteuid() == 0 or os.access(NODE, os.W_OK):
        sys.exit("helper: source is not read-only, stopping")

    package = os.path.dirname(os.path.realpath(__file__))
    os.chdir("/")
    os.execve("/usr/bin/python3", ["python3", "-P", "-m", "filescav.worker", NODE],
              {"PATH": "/usr/bin:/usr/sbin:/bin:/sbin", "HOME": user.pw_dir, "USER": user.pw_name,
               "LANG": "C.UTF-8", "PYTHONPATH": os.path.dirname(package)})


main()
