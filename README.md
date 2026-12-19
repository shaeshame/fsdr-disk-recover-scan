# FileScav

Finds deleted and lost files on a disk and shows them in a list, so you choose what to recover and where to
save it. For Linux; a Python/GTK window over PhotoRec, The Sleuth Kit and its own search for old NTFS records.

Status: tested on made-up disk images only, **not yet on a real disk**. It opens the source disk read-only.
Save recovered files to a different disk.

## Needs

Python 3 with PyGObject, GTK 4 and libadwaita; `photorec`, `sleuthkit`; `pkexec` for reading whole disks.

## Run

    python3 -m filescav

## Known weakness

To read a disk, `filescav/helper.py` runs as admin. Run from a folder you can write to, another program
of yours could change that file first. Installing it where only an admin can write fixes this; a package is
not made yet.

## Tests

    python3 -m unittest tests.test_model
    python3 trial/make_images.py DIR    # needs Pillow; makes test images
    FILESCAV_IMAGES=DIR python3 -m unittest tests.test_worker -v

See [trial/FINDINGS.md](trial/FINDINGS.md) for how the recovery tools compared.
