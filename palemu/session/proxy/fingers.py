# SPDX-License-Identifier: GPL-3.0-or-later
"""Fingers of our own on Android's touchscreen.

The pinch zoom, the game controls and input sync touch Android with fingers no hand made: touch
events the proxy sends the HWC on its wl_touch. Each finger has a key its owner names it by
(("pinch", 0), ("ctl", 3)...) and a touch id the HWC sees.

The HWC keeps touch points in arrays indexed by id, MAX_TOUCHPOINTS (10) long, and drops any id
past them, so the ids are 0-9. A touchscreen's own fingers count up from 0: ours start at 8 and
take the free ids round from there, skipping any a real finger holds.
"""
import time
from typing import Optional

from .. import wlproto as P
from ..wlproto import msg
from .common import rotate

FINGER_IDS = (8, 9, 7, 6, 5, 4, 3, 2, 1, 0)     # the order ours are handed out in


def now_ms() -> int:
    return int(time.monotonic() * 1000) & 0xffffffff


class FingersMixin:
    """Puts our fingers down, moves and lifts them; one touch frame ends each batch."""

    def touch_device(self) -> Optional[int]:
        """The wl_touch our fingers go down on: the HWC's real one, or the one we gave it."""
        return self.touch or self.own_touch

    def finger_down(self, key, x: float, y: float, surface: Optional[int] = None) -> bool:
        """Put finger key down at (x, y) in the HWC's touch coordinates (Android's natural
        orientation), or move it there if it is down already. False if it can't go down: no
        touch device or window yet, or every id is taken."""
        if key in self.fingers:
            self.finger_move(key, x, y)
            return True
        touch = self.touch_device()
        if not touch or not self.window:
            return False
        taken = set(self.fingers.values()) | set(self.touches)
        tid = next((i for i in FINGER_IDS if i not in taken), None)
        if tid is None:
            return False
        self.fingers[key] = tid
        x, y = self._finger_clamp(x, y)
        self.to_client(msg(touch, P.WL_TOUCH_EV_DOWN, "uuoiff", self.last_serial, now_ms(),
                           surface or self.window.surface, tid, P.float_to_fixed(x), P.float_to_fixed(y)))
        self.fingers_moved = True
        self.capture_touch("down", "f{}".format(tid), x, y)
        return True

    def finger_move(self, key, x: float, y: float) -> None:
        tid, touch = self.fingers.get(key), self.touch_device()
        if tid is None or not touch:
            return
        x, y = self._finger_clamp(x, y)
        self.to_client(msg(touch, P.WL_TOUCH_EV_MOTION, "uiff", now_ms(), tid,
                           P.float_to_fixed(x), P.float_to_fixed(y)))
        self.fingers_moved = True
        self.capture_touch("move", "f{}".format(tid), x, y)

    def finger_up(self, key) -> None:
        tid, touch = self.fingers.pop(key, None), self.touch_device()
        if tid is None or not touch:
            return
        self.to_client(msg(touch, P.WL_TOUCH_EV_UP, "uui", self.last_serial, now_ms(), tid))
        self.fingers_moved = True
        self.capture_touch("up", "f{}".format(tid))

    def fingers_up(self, owner) -> None:
        """Lift every finger whose key is a tuple starting with owner."""
        for key in [k for k in self.fingers if isinstance(k, tuple) and k[0] == owner]:
            self.finger_up(key)

    def fingers_frame(self) -> bool:
        """End a batch of finger events with a touch frame. True if one was sent."""
        touch = self.touch_device()
        if not self.fingers_moved or not touch:
            self.fingers_moved = False
            return False
        self.fingers_moved = False
        self.to_client(msg(touch, P.WL_TOUCH_EV_FRAME))
        return True

    def fingers_lost(self) -> None:
        """The HWC let go of every touch (a cancel, its wl_touch released): forget ours, and tell the
        devices that follow, and a macro being recorded."""
        for tid in self.fingers.values():
            self.capture_touch("up", "f{}".format(tid))
        self.fingers = {}
        self.fingers_moved = False

    def _finger_clamp(self, x: float, y: float) -> tuple:
        if not self.res:
            return x, y
        nw, nh = self.natural_size()
        return min(max(x, 0.0), nw - 1.0), min(max(y, 0.0), nh - 1.0)

    # -- the screen as the user sees it ------------------------------------------------------

    def view_to_touch(self, fx: float, fy: float) -> tuple:
        """A point given as fractions (0-1) of Android's picture as it is shown, upright, in the
        HWC's touch coordinates: controls are placed on what the user sees."""
        vw, vh = self.view() or (0, 0)
        return self.view_px_to_touch(fx * vw, fy * vh)

    def view_px_to_touch(self, x: float, y: float) -> tuple:
        """A point in Android's pixels as the picture shows them (upright), in the HWC's touch
        coordinates (its natural orientation)."""
        if self.turn and self.res:
            vw, vh = self.view()
            x, y = rotate(x, y, vw, vh, (4 - self.turn) % 4)
        return x, y
