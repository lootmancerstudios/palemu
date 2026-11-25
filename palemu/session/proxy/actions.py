# SPDX-License-Identifier: GPL-3.0-or-later
"""What the frame's buttons and keys do: Android keys, window states, and requests to the session."""
import time
from typing import Optional

from .. import wlproto as P
from ..wlproto import msg

# Android's evdev key codes for the toolbar's keys. The HWC forwards codes below 239 only.
KEYS = {"back": [158], "home": [172], "volume_up": [115], "volume_down": [114]}
APP_SWITCH = 580            # KEYCODE_APP_SWITCH: dropped by the HWC, written by the daemon instead
ZOOM_STEP = 1.3             # a zoom button's pinch
KEY_RELEASE_MS = 30         # between a synthetic key's press and its release
SESSION_ACTIONS = ("screenshot", "record", "install", "settings", "restart", "rotate", "location")   # the session does these


class ActionsMixin:
    """The toolbar's and title bar's buttons, and F11/Esc for fullscreen."""

    def do_action(self, action: str) -> None:
        w = self.window
        if action in KEYS:
            self.send_keys(KEYS[action])
        elif action == "recents":
            self.emit("action key {}".format(APP_SWITCH))
        elif action in SESSION_ACTIONS:
            # rotate: the session swaps the device's width and height and restarts Android
            self.emit("action " + action)
        elif action == "fullscreen":
            self.toggle_fullscreen()
        elif action == "controls":
            self.overlay_edit(not self.ctl_editing)
        elif action == "macros":
            self.emit("action macros")          # the device's Macros window (gui/macros.py)
        elif action == "sync":
            self.sync_toggle()
        elif action in ("zoom_in", "zoom_out"):
            self.pinch_by(ZOOM_STEP if action == "zoom_in" else 1 / ZOOM_STEP)
        elif action == "minimize" and w:
            self.to_server(msg(w.toplevel, P.XDG_TOPLEVEL_SET_MINIMIZED))
        elif action == "close":
            self._close_requested()

    def _close_requested(self) -> None:
        """The session decides (stop, freeze, or nothing); unless it stops, the window gets out of
        the way."""
        self.emit("close")
        if self.cfg.close_action != "stop" and self.window:
            self.to_server(msg(self.window.toplevel, P.XDG_TOPLEVEL_SET_MINIMIZED))

    def send_keys(self, codes: list, release_order: Optional[list] = None) -> None:
        """Key presses of our own on the HWC's wl_keyboard: all pressed, then released (in reverse
        unless release_order says otherwise)."""
        if not self.keyboard:
            return
        t = int(time.monotonic() * 1000) & 0xffffffff
        for code in codes:
            self.to_client(msg(self.keyboard, P.WL_KEYBOARD_EV_KEY, "uuuu", self.last_serial, t, code, 1))
        for code in release_order or list(reversed(codes)):
            self.to_client(msg(self.keyboard, P.WL_KEYBOARD_EV_KEY, "uuuu", self.last_serial,
                               t + KEY_RELEASE_MS, code, 0))

    def toggle_maximize(self) -> None:
        w = self.window
        if w:
            op = P.XDG_TOPLEVEL_UNSET_MAXIMIZED if w.maximized else P.XDG_TOPLEVEL_SET_MAXIMIZED
            self.to_server(msg(w.toplevel, op))

    def toggle_fullscreen(self, leave_only: bool = False) -> None:
        """Fullscreen on or off (only off with leave_only: Esc). Nested, it is the session's X11
        window that goes fullscreen."""
        w = self.window
        if not w:
            return
        if self.cfg.nested:
            if not leave_only or self.cfg.x11_fullscreen:
                self.emit("fullscreen")
            return
        if w.fullscreen:
            self.to_server(msg(w.toplevel, P.XDG_TOPLEVEL_UNSET_FULLSCREEN))
        elif not leave_only:
            self.to_server(msg(w.toplevel, P.XDG_TOPLEVEL_SET_FULLSCREEN, "o", 0))
