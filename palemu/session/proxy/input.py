# SPDX-License-Identifier: GPL-3.0-or-later
import math
import time
from .. import wlproto as P
from ..wlproto import msg
from .common import (FOCUSED, MOD_CONTROL, PINCH_IDLE_S, PINCH_IDS, PINCH_STEP_S, POINTER_AXIS_EVENTS, TRACE,
                     WHEEL_PINCH_PER_UNIT, trace)


class InputMixin:
    """Keyboard, pointer and touch, and the pinch zoom made of our own touches."""

    KEY_ESC, KEY_F11 = 1, 87

    def _keyboard_event(self, kid, op, r):
        if op == P.WL_KEYBOARD_EV_ENTER:
            serial, sid, keys = r.u(), r.o(), r.a()
            self.last_serial, self.kbd_focus = serial, sid
            self.kbd_held = False
            self._focus(True)
            if self.cfg.nested and self.data_device and self.cfg.clipboard != "off":
                self._offer_x11_clipboard()
            if sid in self.mine:
                # Focus on one of our frame surfaces: the HWC has never heard of
                # it, so point the enter at its window, or hold keys back.
                w = self.window
                if w is None:
                    self.kbd_held = True
                    return []
                self.kbd_focus = w.surface
                return [msg(kid, op, "uoa", serial, w.surface, keys)]
        elif op == 2:                                     # leave
            serial, sid = r.u(), r.o()
            self.last_serial = serial
            self.kbd_focus = None
            self._focus(False)
            if getattr(self, "kbd_held", False):
                self.kbd_held = False
                return []
            if sid in self.mine:
                w = self.window
                return [msg(kid, op, "uo", serial, w.surface)] if w else []
        elif getattr(self, "kbd_held", False):
            return []                                     # no enter was forwarded
        elif op == 4:                                     # modifiers
            self.last_serial = r.u()
            depressed, latched = r.u(), r.u()
            self.mods = depressed | latched
        elif op == P.WL_KEYBOARD_EV_KEY:
            serial, _t, key, state = r.u(), r.u(), r.u(), r.u()
            self.last_serial = serial
            w = self.window
            swallowed = getattr(self, "swallowed_keys", set())
            if state == 0 and key in swallowed:
                swallowed.discard(key)
                return []
            if (state == 1 and w and getattr(self, "kbd_focus", None) == w.surface
                    and (key == self.KEY_F11 or (key == self.KEY_ESC and self.fullscreen))):
                swallowed.add(key)
                self.swallowed_keys = swallowed
                self.toggle_fullscreen(leave_only=(key == self.KEY_ESC))
                return []
        return None

    def _pointer_event(self, pid, op, r, payload):
        if op == P.WL_POINTER_EV_ENTER:
            serial, sid, x, y = r.u(), r.o(), r.f(), r.f()
            self.last_serial = serial
            if TRACE:
                trace("<<", sid, 0, "pointer enters", "{} at {:.0f},{:.0f}".format(
                    self.mine.get(sid) or ("android" if self.in_tree(sid) else "other"),
                    P.fixed_to_float(x), P.fixed_to_float(y)))
            if sid in self.mine:
                self.ptr_focus = ("mine", sid)
                self.enter_serial = serial
                self.ptr_pos = (P.fixed_to_float(x), P.fixed_to_float(y))
                self._frame_hover(sid, *self.ptr_pos, entered=True)
                self.ptr_group_dropped = True
                return []
            self.ptr_group_forwarded = True
            if self.in_tree(sid):
                self.ptr_focus = ("tree", sid)
                ux, uy = self.unscale_point(sid, x, y, pointer=True)
                self.ptr_android = (sid, P.fixed_to_float(ux), P.fixed_to_float(uy))
                return [msg(pid, op, "uoff", serial, sid, ux, uy)]
            self.ptr_focus = ("other", sid)
            return None
        if op == P.WL_POINTER_EV_LEAVE:
            serial, sid = r.u(), r.o()
            if sid in self.mine:
                self._frame_leave(sid)
                self.ptr_focus = None
                self.ptr_group_dropped = True
                return []
            self.ptr_focus = None
            self.ptr_group_forwarded = True
            return None
        focus = self.ptr_focus
        if op == P.WL_POINTER_EV_FRAME:
            fwd, drop = self.ptr_group_forwarded, self.ptr_group_dropped
            self.ptr_group_forwarded = self.ptr_group_dropped = False
            if drop and not fwd:
                return []
            return None
        if focus and focus[0] == "mine":
            if op == P.WL_POINTER_EV_MOTION:
                r.u()
                self.ptr_pos = (P.fixed_to_float(r.f()), P.fixed_to_float(r.f()))
                self._frame_hover(focus[1], *self.ptr_pos)
            elif op == P.WL_POINTER_EV_BUTTON:
                serial, _t, button, state = r.u(), r.u(), r.u(), r.u()
                self.last_serial = serial
                if button == P.BTN_LEFT:
                    self._frame_button(focus[1], *self.ptr_pos, pressed=state == 1, serial=serial)
            elif op == P.WL_POINTER_EV_AXIS:
                r.u()
                if r.u() == 0:   # vertical
                    self._scroll_toolbar(focus[1], P.fixed_to_float(r.f()))
            self.ptr_group_dropped = True
            return []
        if op in POINTER_AXIS_EVENTS and focus and focus[0] == "tree" and self.wheel_pinches():
            if op == P.WL_POINTER_EV_AXIS:
                r.u()
                if r.u() == 0:                                # vertical: down zooms out, as on a map
                    self.pinch_by(math.exp(-P.fixed_to_float(r.f()) * WHEEL_PINCH_PER_UNIT),
                                  at=self.ptr_android)
            self.ptr_group_dropped = True
            return []
        self.ptr_group_forwarded = True
        if op == P.WL_POINTER_EV_BUTTON:
            self.last_serial = r.u()
            return None
        if op == P.WL_POINTER_EV_MOTION and focus and focus[0] == "tree":
            t, x, y = r.u(), r.f(), r.f()
            ux, uy = self.unscale_point(focus[1], x, y, pointer=True)
            self.ptr_android = (focus[1], P.fixed_to_float(ux), P.fixed_to_float(uy))
            return [msg(pid, op, "uff", t, ux, uy)]
        return None

    # -- pinch zoom ---------------------------------------------------------------------------
    # Games zoom on a two-finger pinch and ignore the mouse wheel. The wheel (with Ctrl, or alone:
    # Config.wheel_zoom) and the toolbar's zoom buttons pinch for the user, with two fingers of our
    # own spread or closed a little each frame, so the game sees a pinch and not a jump.

    def wheel_pinches(self):
        mode = self.cfg.wheel_zoom
        return mode == "wheel" or (mode == "ctrl" and bool(self.mods & MOD_CONTROL))

    def natural_size(self):
        """Android's display in the HWC's touch coordinates (its natural orientation)."""
        w, h = self.res
        return (h, w) if self.turn & 1 else (w, h)

    def pinch_by(self, factor, at=None):
        """Pinch Android's display by factor (> 1 spreads the fingers: zoom in) around at
        ((surface, x, y) in the HWC's coordinates; the display's centre if None)."""
        touch = self.touch or self.own_touch
        if not touch or not self.window or not self.res or factor == 1:
            return
        nw, nh = self.natural_size()
        span = min(nw, nh)
        lo, hi = span * 0.05, span * 0.42
        g = self.pinch
        if g and ((factor > 1 and g["target"] >= hi - 0.5) or (factor < 1 and g["target"] <= lo + 0.5)):
            self._pinch_lift()                  # the fingers ran out of room: lift, grip again
            g = None
        if g is None:
            sid, cx, cy = at or (self.window.surface, nw / 2, nh / 2)
            d = span * (0.12 if factor > 1 else 0.36)     # zooming out needs room to close
            g = self.pinch = {"touch": touch, "sid": sid, "cx": cx, "cy": cy, "d": d, "target": d,
                              "size": (nw, nh)}
            serial, t = self.last_serial, self._now_ms()
            for i, (x, y) in zip(PINCH_IDS, self._fingers(g)):
                self.to_client(msg(touch, P.WL_TOUCH_EV_DOWN, "uuoiff", serial, t, sid, i,
                                   P.float_to_fixed(x), P.float_to_fixed(y)))
            self.to_client(msg(touch, P.WL_TOUCH_EV_FRAME))
        g["target"] = min(hi, max(lo, g["target"] * factor))
        g["last"] = time.monotonic()
        if not self.gesture_due:
            self.gesture_due = (g["last"] + PINCH_STEP_S,)

    @staticmethod
    def _now_ms():
        return int(time.monotonic() * 1000) & 0xffffffff

    @staticmethod
    def _fingers(g):
        nw, nh = g["size"]
        y = min(max(g["cy"], 0.0), nh - 1.0)
        return [(min(max(g["cx"] + s * g["d"], 0.0), nw - 1.0), y) for s in (-1, 1)]

    def _pinch_step(self, now):
        g = self.pinch
        if g is None:
            return False
        diff = g["target"] - g["d"]
        if abs(diff) > 0.5:
            step = diff * 0.35
            if abs(step) < 2:
                step = math.copysign(min(2.0, abs(diff)), diff)
            g["d"] += step
            t = self._now_ms()
            for i, (x, y) in zip(PINCH_IDS, self._fingers(g)):
                self.to_client(msg(g["touch"], P.WL_TOUCH_EV_MOTION, "uiff", t, i,
                                   P.float_to_fixed(x), P.float_to_fixed(y)))
            self.to_client(msg(g["touch"], P.WL_TOUCH_EV_FRAME))
        elif now - g["last"] >= PINCH_IDLE_S:
            self._pinch_lift()
            return True
        self.gesture_due = (now + PINCH_STEP_S,)
        return True

    def _pinch_lift(self):
        g, self.pinch, self.gesture_due = self.pinch, None, None
        if g is None:
            return
        t = self._now_ms()
        for i in PINCH_IDS:
            self.to_client(msg(g["touch"], P.WL_TOUCH_EV_UP, "uui", self.last_serial, t, i))
        self.to_client(msg(g["touch"], P.WL_TOUCH_EV_FRAME))

    def _touch_event(self, tid, op, r, payload):
        if op == P.WL_TOUCH_EV_DOWN:
            serial, t, sid, point, x, y = r.u(), r.u(), r.o(), r.i(), r.f(), r.f()
            self.last_serial = serial
            if sid in self.mine:
                self.touches[point] = ("mine", sid, P.fixed_to_float(x), P.fixed_to_float(y))
                self._frame_button(sid, P.fixed_to_float(x), P.fixed_to_float(y), pressed=True, serial=serial)
                self.touch_group[1] = True
                return []
            self.touches[point] = ("tree" if self.in_tree(sid) else "other", sid)
            self.touch_group[0] = True
            if self.in_tree(sid):
                ux, uy = self.unscale_point(sid, x, y)
                return [msg(tid, op, "uuoiff", serial, t, sid, point, ux, uy)]
            return None
        if op == P.WL_TOUCH_EV_UP:
            serial, t, point = r.u(), r.u(), r.i()
            info = self.touches.pop(point, None)
            if info and info[0] == "mine":
                self._frame_button(info[1], info[2], info[3], pressed=False, serial=serial)
                self.touch_group[1] = True
                return []
            self.touch_group[0] = True
            return None
        if op == P.WL_TOUCH_EV_MOTION:
            t, point, x, y = r.u(), r.i(), r.f(), r.f()
            info = self.touches.get(point)
            if info and info[0] == "mine":
                self.touch_group[1] = True
                return []
            self.touch_group[0] = True
            if info and info[0] == "tree":
                ux, uy = self.unscale_point(info[1], x, y)
                return [msg(tid, op, "uiff", t, point, ux, uy)]
            return None
        if op in (P.WL_TOUCH_EV_FRAME, P.WL_TOUCH_EV_CANCEL):
            fwd, drop = self.touch_group
            self.touch_group = [False, False]
            others = any(v[0] != "mine" for v in self.touches.values())
            if op == P.WL_TOUCH_EV_CANCEL:
                self.touches = {}       # every point is cancelled, ours and the HWC's
            if drop and not fwd and not others:
                return []
            return None
        return None

    def _focus(self, on):
        """Record this connection's keyboard focus; tell the session when the window's changes."""
        had = bool(FOCUSED)
        if on:
            FOCUSED.add(self)
        else:
            FOCUSED.discard(self)
        if bool(FOCUSED) != had:
            self.emit("focus 1" if FOCUSED else "focus 0")
