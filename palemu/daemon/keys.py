# SPDX-License-Identifier: GPL-3.0-or-later
"""Keys pressed in Android straight through its keyboard input FIFO.

The hwcomposer drops key codes >= 239 (KEYCODE_APP_SWITCH is 580), so the toolbar's Recents and
the like bypass Wayland: an input_event pair written to the FIFO Android's keyboard reads.
"""
import contextlib
import os
import stat
import struct
import time

from .errors import Error
from .util import container_pid, open_in_container

KEYBOARD_FIFO = "dev/input/wl_keyboard_events"
INPUT_EVENT = struct.Struct("=qqHHi")    # struct input_event: seconds, microseconds, type, code, value
EV_KEY = 1
PRESS, RELEASE = 1, 0


class KeysMixin:
    """One writer per running instance, kept open so Android never sees the FIFO end."""

    def send_key(self, iid: str, code: int) -> None:
        """Press and release an evdev key in the instance."""
        for attempt in (0, 1):
            # a worker's _close_key_fd mustn't free the fd number while we write to it
            with self.key_lock:
                fd = self.key_fds.get(iid)
                if fd is None:
                    fd = self.key_fds[iid] = _open_keyboard(iid)
                try:
                    now = time.time()
                    sec, usec = int(now), int((now % 1) * 1e6)
                    os.write(fd, INPUT_EVENT.pack(sec, usec, EV_KEY, code, PRESS))
                    os.write(fd, INPUT_EVENT.pack(sec, usec + 1, EV_KEY, code, RELEASE))
                    return
                except OSError:
                    # the instance restarted: its FIFO is new, so open it again, once
                    with contextlib.suppress(OSError):
                        os.close(self.key_fds.pop(iid))
                    if attempt:
                        raise

    def _close_key_fd(self, iid: str) -> None:
        with self.key_lock:
            fd = self.key_fds.pop(iid, None)
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)


def _open_keyboard(iid: str) -> int:
    pid = container_pid(iid)
    if not pid:
        raise Error("instance #{} is not running".format(iid), "NotRunning")
    # Android's /dev is writable from inside: don't follow its links to the host, and a tty
    # planted there mustn't become our controlling terminal
    fd = open_in_container(pid, KEYBOARD_FIFO, os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY)
    if not stat.S_ISFIFO(os.fstat(fd).st_mode):
        os.close(fd)
        raise Error("instance #{}: keyboard input is not a FIFO".format(iid))
    return fd
