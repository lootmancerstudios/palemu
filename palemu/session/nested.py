# SPDX-License-Identifier: GPL-3.0-or-later
"""A device on an X11 desktop: its window is a Weston of our own.

With no Wayland compositor to talk to, the session starts Weston in an X11 window (kiosk shell,
drawing in software) and the proxy connects to that. Closing the window ends Weston, then the
proxy, which stops the device (window.py).
"""
import logging
import os
import re
import shutil
import subprocess
import time
from typing import Optional

from gi.repository import GLib

from .. import paths
from . import x11
from .frame import TOOLBAR_W, title_text

log = logging.getLogger("palemu.session")

SCREEN_SHARE = 0.9          # of the X screen a device window takes at most
FALLBACK_SIZE = (1280, 720)
START_TIMEOUT_S = 10
WINDOW_TIMEOUT_S = 3
POLL_S = 0.1


def nested_size(width: int, height: int) -> tuple:
    """Size of the Weston window a device opens in on X11: the device's, shrunk to fit 90% of
    the X screen (the proxy fits Android into whatever size it gets). A device matching the
    display (0) gets that 90%, which Android then takes as its size.
    shortcut: on X11 it doesn't follow later screen changes (Weston's output is this window)."""
    try:
        out = subprocess.run(["xdpyinfo"], capture_output=True, text=True, timeout=3).stdout
        sw, sh = (int(v) for v in re.search(r"dimensions:\s+(\d+)x(\d+)", out).groups())
    except (OSError, subprocess.TimeoutExpired, AttributeError):
        return (width, height) if width and height else FALLBACK_SIZE
    if not (width and height):
        return int(SCREEN_SHARE * sw), int(SCREEN_SHARE * sh)
    f = min(1.0, SCREEN_SHARE * sw / width, SCREEN_SHARE * sh / height)
    return int(width * f), int(height * f)


def weston_argv(socket_name: str, width: int, height: int, log_path: str) -> list:
    # pixman: a remote X server (VNC, ThinLinc) has no GL to give Weston's GL renderer.
    # shortcut: always pixman; try --renderer=gl on a local Xorg with DRI3 if it's too slow.
    return ["weston", "--backend=x11", "--renderer=pixman", "--shell=kiosk", "--idle-time=0",
            "--socket=" + socket_name, "--width={}".format(width), "--height={}".format(height),
            "--log=" + log_path]


class NestedMixin:
    """Starts Weston on X11 and keeps its window's title and fullscreen in step."""

    def start_nested(self) -> str:
        """Start Weston in an X11 window for the device; returns its Wayland socket."""
        if not shutil.which("weston"):
            raise RuntimeError("this is an X11 desktop: install weston to run devices on it")
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        if not xdg:
            raise RuntimeError("XDG_RUNTIME_DIR is not set; start the session from your desktop session")
        name = "palemu-{}-weston".format(self.iid)
        sock = os.path.join(xdg, name)
        for stale in (sock, sock + ".lock"):     # of a Weston that died with us: only our unit uses it
            if os.path.exists(stale):
                os.unlink(stale)
        os.makedirs(paths.user_cache_dir(), exist_ok=True)
        log_path = os.path.join(paths.user_cache_dir(), "weston-{}.log".format(self.iid))
        w, h = int(self.inst.get("width")), int(self.inst.get("height"))
        size = nested_size(w + TOOLBAR_W, h) if w and h else nested_size(0, 0)
        try:
            self.x11 = x11.Display()
            known = self.x11.weston_windows()
        except OSError as e:
            log.warning("X11: %s", e)
            self.x11 = known = None
        self.weston = subprocess.Popen(weston_argv(name, *size, log_path), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + START_TIMEOUT_S
        while time.time() < deadline and self.weston.poll() is None:
            if os.path.exists(sock):
                log.info("X11 desktop: device window is Weston on %s", sock)
                self.xwin = self._weston_window(known)
                return sock
            time.sleep(POLL_S)
        raise RuntimeError("Weston didn't start on the X11 desktop; see {}".format(log_path))

    def _weston_window(self, known: Optional[set]) -> Optional[int]:
        """Our Weston's X11 window, named after the device (Weston calls them all "Weston
        Compositor"): a new one our Weston made, or, when X11 can't tell whose it is (no
        X-Resource), the only new one. None if it can't be told apart."""
        deadline = time.time() + WINDOW_TIMEOUT_S
        while self.x11 and time.time() < deadline:
            new = self.x11.weston_windows() - known
            pids = {w: self.x11.window_pid(w) for w in new}
            mine = [w for w, pid in pids.items() if pid == self.weston.pid]
            if not mine and len(new) == 1 and None in pids.values():
                mine = list(new)
            if mine:
                win = mine[0]
                self.x11.set_title(win, title_text(self.inst.name, self.iid))
                return win
            time.sleep(POLL_S)
        return None

    def toggle_x11_fullscreen(self) -> None:
        """The proxy's fullscreen request, nested: Weston's output is our X11 window, so it is
        the window that goes fullscreen."""
        xwin = getattr(self, "xwin", None)
        log.info("fullscreen: X11 window %s", xwin)
        if not xwin:
            return
        was = self.x11.is_fullscreen(xwin)
        self.x11.toggle_fullscreen(xwin)
        deadline = time.monotonic() + 2           # the window manager takes its time
        GLib.timeout_add(100, self.report_fullscreen, was, deadline)

    def report_fullscreen(self, was: bool, deadline: float) -> bool:
        """Once the X11 window's fullscreen changed (or not, by the deadline), tell the proxy (it then
        drops or brings back its toolbar), on the pipe that carries Android's rotation (WatchRotation).
        shortcut: read after our own toggles only; one the window manager makes itself (its own
        shortcut) keeps the toolbar until the next toggle; watch PropertyNotify if that matters."""
        now = self.x11.is_fullscreen(self.xwin)
        if now == was and time.monotonic() < deadline:
            return True
        try:
            os.write(self.rotation_w, "fullscreen {}\n".format(int(now)).encode())
        except OSError:
            pass
        return False
