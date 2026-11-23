# SPDX-License-Identifier: GPL-3.0-or-later
"""The window's state as the compositor sets it: fullscreen, maximized or tiled, resized by the user.

The HWC hotplugs Android's display, a visible stall, on every configure with a size. So the
full-UI window's configures reach it without one, and the window's size becomes a zoom of the
same Android display instead. App windows (one per app) keep sizes, but only new ones.
"""
import struct
from typing import Optional

from .. import wlproto as P
from ..wlproto import msg

# maximized and the four tiled states: the compositor sets the window's size
FILL_STATES = {P.XDG_TOPLEVEL_STATE_MAXIMIZED, 5, 6, 7, 8}
FAR = 1 << 30               # an axis that doesn't limit the fit
SIZE_SLACK = 1              # px a configure may differ from our geometry by and still match it


class WindowStateMixin:
    """Configures and closes for the HWC's toplevels."""

    def _toplevel_event(self, tid: int, op: int, r, _payload: bytes) -> Optional[list]:
        w = self.window
        if not w or tid != w.toplevel:
            if op == P.XDG_TOPLEVEL_EV_CONFIGURE and tid in self.toplevels:
                return self._app_configure(self.toplevels[tid], tid, op, r)
            return None
        if op == P.XDG_TOPLEVEL_EV_CLOSE:
            self._close_requested()
            return []                     # the HWC would wipe all of Android's recent tasks
        if op != P.XDG_TOPLEVEL_EV_CONFIGURE:
            return None
        width, height, raw_states = r.i(), r.i(), r.a()
        states = set(struct.unpack("={}I".format(len(raw_states) // 4), raw_states))
        self._configure(width, height, states)
        w.raw_states = raw_states
        return [msg(tid, op, "iia", 0, 0, raw_states)]       # no size: no hotplug

    @staticmethod
    def _app_configure(t: dict, tid: int, op: int, r) -> list:
        """An app window's configure. The desktop sends one at each focus change; only a new size
        gets through, so resizing still works without a hotplug every time it gains focus."""
        width, height, raw_states = r.i(), r.i(), r.a()
        if (width, height) == t.get("size"):
            width = height = 0
        elif width > 1 and height > 1:
            t["size"] = (width, height)
        return [msg(tid, op, "iia", width, height, raw_states)]

    def _configure(self, width: int, height: int, states: set) -> None:
        """Follow a configure of the full-UI window into its zoom and sizes."""
        w = self.window
        if self.cfg.nested and P.XDG_TOPLEVEL_STATE_FULLSCREEN in states:
            # nested, Weston's output is our X11 window: its fullscreen is our maximized
            states = (states - {P.XDG_TOPLEVEL_STATE_FULLSCREEN}) | {P.XDG_TOPLEVEL_STATE_MAXIMIZED}
        was_fullscreen, was_filling, was_resizing = w.fullscreen, w.fill_size is not None, w.resizing
        w.fullscreen = P.XDG_TOPLEVEL_STATE_FULLSCREEN in states
        w.maximized = P.XDG_TOPLEVEL_STATE_MAXIMIZED in states
        w.resizing = P.XDG_TOPLEVEL_STATE_RESIZING in states
        filling = bool(states & FILL_STATES) and not w.fullscreen
        sized = width > 0 and height > 0
        if w.fullscreen or filling:
            changed = sized and self._take_size(width, height, w.fullscreen, was_fullscreen or was_filling)
        elif was_fullscreen or was_filling:
            changed = self._back_to_floating()
        else:
            changed = sized and bool(self.res) and self._user_resized(width, height)
        if not w.resizing:
            w.resize_axis = None
        if was_resizing and not w.resizing:
            self._report_zoom()           # saved once the drag ends
        if changed or was_fullscreen != w.fullscreen:
            w.pending_apply = True

    def _take_size(self, width: int, height: int, fullscreen: bool, was_set: bool) -> bool:
        """Fullscreen, maximized or tiled: the picture fits the size the compositor gives."""
        w = self.window
        if not was_set:
            w.saved_zoom = self.zoom       # restored when the window floats again
        if fullscreen:
            w.fs_size, w.fill_size = (width, height), None
        else:
            w.fill_size, w.fs_size = (width, height), None
        self.zoom = self.fit_zoom(width, height)
        return True

    def _back_to_floating(self) -> bool:
        w = self.window
        self.zoom = w.saved_zoom or self.zoom
        w.fs_size = w.fill_size = None
        return True

    def _user_resized(self, width: int, height: int) -> bool:
        """A floating window resized by the user: the zoom follows one side, as the picture keeps
        Android's aspect. True if the size differs from ours."""
        w = self.window
        _x, _y, gw, gh = self.geometry()
        if not w.resizing and abs(width - gw) <= SIZE_SLACK and abs(height - gh) <= SIZE_SLACK:
            return False
        # The first side to change leads, through the final configure: compositors can hold the side
        # not dragged while our aspect-keeping geometry changes both.
        axis = w.resize_axis
        if axis is None:
            axis = 0 if abs(width - gw) >= abs(height - gh) else 1
            if w.resizing and (width, height) != (gw, gh):
                w.resize_axis = axis
        self.zoom = self.fit_zoom(width, FAR) if axis == 0 else self.fit_zoom(FAR, height)
        return True
