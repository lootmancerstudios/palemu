# SPDX-License-Identifier: GPL-3.0-or-later
"""Gamepads on the game controls (gamepad.py reads them).

A pad's buttons are keys to the controls: bound in a profile, each drives its control. Its sticks
drive sticks and aim areas: a stick's finger sits as far from the centre as the pad's stick is
pushed, and the right stick turns an aim area's look at a speed that grows with how far it leans,
the way a console shooter's does. A skill on a pad button is dragged the way the right stick
leans. While editing, a pressed pad button binds the selected control and a stick pushed well over
makes it follow that stick.
"""
import math
import time

from ... import controlmap as cm
from .common import FRAME_STEP_S

LEFT, RIGHT = cm.AXES
LOOK_SPEED = 900.0          # shown px a second the look turns at full tilt (sens 1)
BIND_TILT = 0.6             # how far a stick leans to bind it while editing


class PadMixin:
    """Pad buttons and sticks on the controls."""

    def pad_init(self) -> None:
        self.pad_look = None         # (aim index, x, y): the right stick leaning
        self.pad_look_t = 0.0        # when the look last turned
        self.pad_sticks = {}         # stick code -> (x, y), as it leans now

    def pad_input(self, kind: str, code: int, value) -> None:
        if kind == "button":
            if self.ctl_editing:
                if value and self.ovl_sel is not None:
                    self._overlay_bind(code)
                    self.overlay_changed()
            else:
                self.controls_key(code, value)
        elif kind == "stick":
            self.pad_sticks[code] = value
            if self.ctl_editing:
                self._pad_bind_axis(code, value)
            else:
                self._pad_stick(code, value)

    def pad_axis(self, i: int, c) -> int:
        """The pad stick control i follows: its own, else the first stick the left and aim the right."""
        if c.axis is not None:
            return c.axis
        if c.type in ("aim", "skill"):
            return RIGHT
        if c.type == "walk":        # the left stick, unless a stick of the game's has it
            taken = any(o.type == "stick" and o.axis is None for o in self.ctl_profile)
            return None if taken else LEFT
        first = next((j for j, o in enumerate(self.ctl_profile) if o.type == "stick" and o.axis is None), None)
        return LEFT if i == first else None

    def _pad_stick(self, code: int, pos: tuple) -> None:
        x, y = pos
        live = self.controls_live()
        if self.ctl_skills:
            self._controls_soon(time.monotonic())
        for i, c in enumerate(self.ctl_profile):
            if c.type not in ("stick", "aim", "walk") or self.pad_axis(i, c) != code:
                continue
            if c.type == "walk":
                # the pad's y grows downward; north is up
                self.ctl_walk_pad = (x, -y) if live and (x or y) else None
                self.walk_update()
            elif c.type == "stick":
                key = ("pad", i)
                if live and (x or y):
                    reach = c.r * self._short_side()
                    if key not in self.fingers:
                        self.finger_down(key, *self._ctl_point(c.x, c.y))
                    self.finger_move(key, *self._ctl_point(c.x, c.y, x * reach, y * reach))
                else:
                    self.finger_up(key)
            elif live and (x or y):
                if not self.ctl_aim:
                    self._aim(i, c, lock=False)
                    if self.ctl_aim:
                        self.ctl_aim["pad"] = True
                        self.pad_look_t = time.monotonic()
                self.pad_look = (i, x, y)
                self._controls_soon(time.monotonic())
            else:
                self.pad_look = None
                if self.ctl_aim and self.ctl_aim.get("pad"):
                    self._aim_stop()
        self.fingers_frame()

    def pad_step(self, now: float) -> list:
        """Turn the look by the right stick's lean since the last step; the next step's time."""
        if not self.pad_look or not self.ctl_aim:
            return []
        _i, x, y = self.pad_look
        dt, self.pad_look_t = min(0.1, now - self.pad_look_t), now
        # sens is applied by the motion itself
        self.controls_pointer_motion(x * LOOK_SPEED * dt, y * LOOK_SPEED * dt)
        return [now + FRAME_STEP_S]

    def _pad_bind_axis(self, code: int, pos: tuple) -> None:
        if self.ovl_sel is None or math.hypot(*pos) < BIND_TILT:
            return
        c = self.ovl_edit[self.ovl_sel]
        if c.type in cm.FOLLOWS and c.axis != code:
            c.axis = code
            self.ovl_msg = "{} follows the {}".format(c.type.capitalize(), cm.label(code))
            self.overlay_changed()
