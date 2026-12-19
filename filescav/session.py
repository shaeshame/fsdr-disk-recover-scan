"""The window's side of a scan: starts the scanner and passes messages both ways."""
import json
import os
import subprocess
import sys
import threading

from gi.repository import GLib

HERE = os.path.dirname(os.path.realpath(__file__))


class Session:
    """Events arrive on the main thread as on_event(name, dict). Also sends "closed" if the scanner ends early."""

    def __init__(self, source, on_event):
        self.source, self.on_event, self.closing = source, on_event, False
        if source.is_image:
            cmd = [sys.executable, "-P", "-m", "filescav.worker", source.path]
        else:
            cmd = ["pkexec", "/usr/bin/python3", "-I", os.path.join(HERE, "helper.py"), source.path]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     env={**os.environ, "PYTHONPATH": os.path.dirname(HERE)})
        threading.Thread(target=self.listen, daemon=True).start()

    def listen(self):
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            GLib.idle_add(self.deliver, msg.pop("event"), msg)
        code = self.proc.wait()
        GLib.idle_add(self.deliver, "closed", {"code": code})

    def deliver(self, name, msg):
        if not self.closing:
            self.on_event(name, msg)
        return GLib.SOURCE_REMOVE

    def send(self, cmd, **kw):
        try:
            self.proc.stdin.write((json.dumps({"cmd": cmd, **kw}) + "\n").encode())
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            pass

    def close(self):
        """Closing its input makes the scanner stop its engines, clean up and exit."""
        self.closing = True
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
