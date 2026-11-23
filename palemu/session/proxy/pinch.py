# SPDX-License-Identifier: GPL-3.0-or-later
"""Pinch zoom for games, made of two touches of our own.

Games zoom on a two-finger pinch and ignore the mouse wheel. The wheel (with Ctrl, or alone: the
device's wheel_zoom setting) and the toolbar's zoom buttons pinch for the user: two fingers of our
own go down on the HWC's wl_touch and spread or close a little each frame, so the game sees a
pinch rather than a jump, and lift once the input stops.
"""
import math
import time
from dataclasses import dataclass
from typing import Optional

from .. import wlproto as P
from ..wlproto import msg
from .common import MOD_CONTROL, PINCH_IDLE_S, PINCH_IDS, PINCH_STEP_S

# How far apart the fingers may be, as fractions of the display's shorter side
SPREAD_MIN, SPREAD_MAX = 0.05, 0.42
# Where a new pinch starts: close together to zoom in, wide apart to zoom out (room to close)
START_IN, START_OUT = 0.12, 0.36
EASE = 0.35                 # the share of the remaining distance a step covers
MIN_STEP = 2.0              # px: a step never crawls slower than this
SETTLED = 0.5               # px: close enough to the target


@dataclass
class Pinch:
    """A pinch in progress, in the HWC's touch coordinates (Android's natural orientation)."""
    touch: int              # the wl_touch the fingers are on
    surface: int            # the surface they went down on
    cx: float               # the point they spread around
    cy: float
    spread: float           # each finger's distance from that point, now
    target: float           # ... and where it is heading
    size: tuple             # the display's size, which the fingers stay inside
    last_input: float = 0.0

    def fingers(self) -> list:
        nw, nh = self.size
        y = min(max(self.cy, 0.0), nh - 1.0)
        return [(min(max(self.cx + side * self.spread, 0.0), nw - 1.0), y) for side in (-1, 1)]


def now_ms() -> int:
    return int(time.monotonic() * 1000) & 0xffffffff


class PinchMixin:
    """Starts, steps and ends pinches; the main loop's tick() drives the steps."""

    def wheel_pinches(self) -> bool:
        mode = self.cfg.wheel_zoom
        return mode == "wheel" or (mode == "ctrl" and bool(self.mods & MOD_CONTROL))

    def natural_size(self) -> tuple:
        """Android's display in the HWC's touch coordinates, its natural orientation."""
        w, h = self.res
        return (h, w) if self.turn & 1 else (w, h)

    def pinch_by(self, factor: float, at: Optional[tuple] = None) -> None:
        """Pinch Android's display by factor (above 1 spreads the fingers: zoom in) around at,
        a (surface, x, y) in the HWC's coordinates, or the display's centre."""
        touch = self.touch or self.own_touch
        if not touch or not self.window or not self.res or factor == 1:
            return
        nw, nh = self.natural_size()
        span = min(nw, nh)
        lo, hi = span * SPREAD_MIN, span * SPREAD_MAX
        p = self.pinch
        if p and ((factor > 1 and p.target >= hi - SETTLED) or (factor < 1 and p.target <= lo + SETTLED)):
            self._pinch_lift()          # the fingers ran out of room: lift them and grip again
            p = None
        if p is None:
            p = self._pinch_start(touch, at, (nw, nh), span * (START_IN if factor > 1 else START_OUT))
        p.target = min(hi, max(lo, p.target * factor))
        p.last_input = time.monotonic()
        if not self.gesture_due:
            self.gesture_due = (p.last_input + PINCH_STEP_S,)

    def _pinch_start(self, touch: int, at, size: tuple, spread: float) -> Pinch:
        surface, cx, cy = at or (self.window.surface, size[0] / 2, size[1] / 2)
        p = self.pinch = Pinch(touch, surface, cx, cy, spread, spread, size)
        serial, t = self.last_serial, now_ms()
        for touch_id, (x, y) in zip(PINCH_IDS, p.fingers()):
            self.to_client(msg(touch, P.WL_TOUCH_EV_DOWN, "uuoiff", serial, t, surface, touch_id,
                               P.float_to_fixed(x), P.float_to_fixed(y)))
        self.to_client(msg(touch, P.WL_TOUCH_EV_FRAME))
        return p

    def _pinch_step(self, now: float) -> bool:
        """Move the fingers one frame's step towards their target, or lift them once the input
        has been still for PINCH_IDLE_S. True if messages were queued."""
        p = self.pinch
        if p is None:
            return False
        left = p.target - p.spread
        if abs(left) > SETTLED:
            step = left * EASE
            if abs(step) < MIN_STEP:
                step = math.copysign(min(MIN_STEP, abs(left)), left)
            p.spread += step
            t = now_ms()
            for touch_id, (x, y) in zip(PINCH_IDS, p.fingers()):
                self.to_client(msg(p.touch, P.WL_TOUCH_EV_MOTION, "uiff", t, touch_id,
                                   P.float_to_fixed(x), P.float_to_fixed(y)))
            self.to_client(msg(p.touch, P.WL_TOUCH_EV_FRAME))
        elif now - p.last_input >= PINCH_IDLE_S:
            self._pinch_lift()
            return True
        self.gesture_due = (now + PINCH_STEP_S,)
        return True

    def _pinch_lift(self) -> None:
        p, self.pinch, self.gesture_due = self.pinch, None, None
        if p is None:
            return
        t = now_ms()
        for touch_id in PINCH_IDS:
            self.to_client(msg(p.touch, P.WL_TOUCH_EV_UP, "uui", self.last_serial, t, touch_id))
        self.to_client(msg(p.touch, P.WL_TOUCH_EV_FRAME))
