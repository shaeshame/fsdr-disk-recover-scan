import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from .app import FileScav  # noqa: E402

sys.exit(FileScav().run(sys.argv))
