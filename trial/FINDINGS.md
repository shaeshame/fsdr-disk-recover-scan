# Step 1: engine trial (2026-12-18)

Tested on 96 MB image files only. Recovered files were compared by checksum.
Versions: PhotoRec/TestDisk 7.2, Sleuth Kit 4.12.1, ddrescue 1.30.

## Files recovered exactly
- FAT, deleted: Sleuth Kit 11/11 with names; PhotoRec 9/11
- FAT, formatted: Sleuth Kit 21/21, 12 with names; PhotoRec 18/21
- NTFS, deleted: Sleuth Kit 11/11 without names; PhotoRec 9/11
- NTFS, formatted: Sleuth Kit 0/21; PhotoRec 18/21; old_mft.py prototype 21/21 with names, 9 with full path
- ext4, deleted: Sleuth Kit 0/11; PhotoRec 10/11
- ext4, formatted: Sleuth Kit 19/21 with names; PhotoRec 18/21

PhotoRec never keeps original names. Every file it missed here was a .txt.

## Controlling the engines
- PhotoRec: runs without a terminal. Do not enable `everything`: it added over 1,000 junk files.
  - Progress: its screen output is unusable in a pipe; use `rchar` in /proc/PID/io against the source size.
  - Cancel: SIGINT or SIGTERM stops it in about a second and leaves photorec.ses.
  - Resume: `/cmd ... resume` is rejected. Run `photorec IMAGE` in a pseudo-terminal and answer Y.
- ddrescue: simulated bad areas were isolated exactly, all good areas copied, and a second run continued from the map file.
- TestDisk: `/cmd IMAGE partition_gpt,analyze,search` found the partition after the table was wiped, and wrote nothing. Results are in testdisk.log.

## Not covered
- Fragmented files, large disks, real hardware faults, SSD trim.
- NTFS files deleted by Windows. These were deleted through Linux's ntfs3 driver, which removed the name.
- Formats made by Windows, or with different settings from the original format.
- old_mft.py assumes 4 KiB clusters and reads the whole image into memory.

## Re-run
    python3 make_images.py DIR && python3 score.py DIR WORK && python3 control.py DIR WORK2

## Resuming PhotoRec (2026-12-19)
- It saves photorec.ses every 5 minutes, and removes it only when a scan finishes.
- Its report.xml gives exact locations: all 73 copies matched the bytes at those locations.
- After a *resumed* scan it returns to its start menu instead of exiting. Pressing Enter there would start a new scan.
