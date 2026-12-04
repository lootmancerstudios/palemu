# SPDX-License-Identifier: GPL-3.0-or-later
"""Eco mode and the live window settings (the device's eco and fps_counter).

A device whose window has been without the keyboard focus for a moment gets a smaller share of
the CPU (the daemon's SetBackground; daemon/cpus.py): it keeps running, games keep ticking, but
the one being played gets the PC. It is back at full speed as its window gets the focus, and stays
there while a macro plays on it or it is in an input sync group, whose timing matters.
"""
import os

import dbus

from .. import syncgroup
from ..instance import Instance


class EcoMixin:
    """Tells the daemon when the device goes to the background; passes settings to the proxy."""

    def eco_init(self) -> None:
        self.eco_background = False     # what the daemon was last told
        self.macro_running = False      # the proxy's "macro running" lines

    def eco_macro(self, running: bool) -> None:
        self.macro_running = running
        self.eco_apply()

    def eco_apply(self) -> None:
        """Background or not, by the window's focus (window_focus), the setting, macros and sync."""
        try:
            on = Instance.load(self.iid).get("eco") == "on"
        except (OSError, ValueError):
            on = False
        members = syncgroup.read()
        synced = self.iid in members and len(members) > 1
        background = on and not self.focused and not self.macro_running and not synced
        if background != self.eco_background:
            self.eco_background = background
            self._async("SetBackground", self.iid, dbus.Boolean(background))

    def window_settings(self) -> None:
        """Settings the window follows while it runs: the FPS counter, eco."""
        try:
            inst = Instance.load(self.iid)
        except (OSError, ValueError):
            return
        line = "fps 1\n" if inst.get("fps_counter") == "on" else "fps 0\n"
        try:
            os.write(self.rotation_w, line.encode())
        except (OSError, AttributeError):
            pass
        self.eco_apply()
