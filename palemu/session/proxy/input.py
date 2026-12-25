# SPDX-License-Identifier: GPL-3.0-or-later
"""Keyboard, pointer and touch input, on its way from the compositor to the HWC.

Input on Android's surfaces goes on to the HWC, its positions mapped from the zoomed, turned
picture to Android's pixels. Input on our frame is handled here and never reaches the HWC, which
knows nothing of our surfaces and would abort on their ids.

Handlers return None to pass an event on unchanged, [] to drop it, or the messages to send instead.
"""
import math
import time
from typing import Optional

from .. import wlproto as P
from ..wlproto import KEY_ESC, fixed_to_float, msg
from .common import FOCUSED, MOD_CONTROL, MOD_LOCKS, POINTER_AXIS_EVENTS, TRACE, WHEEL_PINCH_PER_UNIT, trace

KEY_F11 = 87                              # evdev code
CTRL_KEYS = (29, 97)                      # left, right
# Ctrl+X, C, V -> Android's own Cut, Copy and Paste keys (evdev codes; clipboard_key)
CLIPBOARD_KEYS = {45: 137, 46: 133, 47: 135}
# Apps where Ctrl+C and the like are the app's own: terminals (Ctrl+C stops a program)
OWN_CTRL_KEYS = ("com.termux", "org.connectbot")
LEFT_FINGER = ("left",)                   # the finger the left button puts down (fingers.py)


class InputMixin:
    """Routes each input event to Android, to our frame, or nowhere."""

    # -- keyboard -----------------------------------------------------------------------------

    def _keyboard_event(self, kid: int, op: int, r, _payload: bytes) -> Optional[list]:
        if op == P.WL_KEYBOARD_EV_ENTER:
            return self._keyboard_enter(kid, op, r)
        if op == P.WL_KEYBOARD_EV_LEAVE:
            return self._keyboard_leave(kid, op, r)
        if self.kbd_held:
            return []                     # the HWC was never told it has focus
        if op == P.WL_KEYBOARD_EV_MODIFIERS:
            self.last_serial = r.u()
            depressed, latched = r.u(), r.u()
            self.mods = depressed | latched
        elif op == P.WL_KEYBOARD_EV_KEY:
            return self._key(kid, r)
        return None

    def _keyboard_enter(self, kid: int, op: int, r) -> Optional[list]:
        serial, sid, keys = r.u(), r.o(), r.a()
        self.last_serial, self.kbd_focus = serial, sid
        self.kbd_held = False
        self.sync_let_go()                # before the focus: this window leads from here on
        self._focus(True)
        if self.cfg.nested and self.data_device and self.cfg.clipboard != "off":
            self._offer_x11_clipboard()
        if sid not in self.mine:
            return None
        # focus on one of our frame's surfaces, which the HWC has never heard of: point the enter at
        # its window, or hold keys back until there is one
        w = self.window
        if w is None:
            self.kbd_held = True
            return []
        self.kbd_focus = w.surface
        return [msg(kid, op, "uoa", serial, w.surface, keys)]

    def _keyboard_leave(self, kid: int, op: int, r) -> Optional[list]:
        serial, sid = r.u(), r.o()
        self.last_serial = serial
        self.kbd_focus = None
        self.ctrl_down.clear()
        # keys held now will never be seen released. While this window still has the focus: what it
        # lets go of reaches input sync's followers only as long as it leads them
        self.controls_release()
        self.sync_lift()
        self._focus(False)
        if self.kbd_held:
            self.kbd_held = False
            return []
        if sid in self.mine:
            w = self.window
            return [msg(kid, op, "uo", serial, w.surface)] if w else []
        return None

    def _key(self, kid: int, r) -> Optional[list]:
        """F11 toggles fullscreen and Esc leaves it; both stay out of Android, releases included."""
        serial, _time, key, state = r.u(), r.u(), r.u(), r.u()
        self.last_serial = serial
        if state == 1:
            self.swallowed_keys.discard(key)    # its last release went to another window
        if state == 0 and key in self.swallowed_keys:
            self.swallowed_keys.discard(key)
            return []
        if self.voice_key(key, state):    # Esc while the mic button is held cancels voice typing
            if state == 1:
                self.swallowed_keys.add(key)
            return []
        w = self.window
        # Esc stops a macro, or is the controls editor's, before it leaves fullscreen
        esc_taken = self.ctl_editing or (self.mac_play and not self.mac_rec)
        ours = key == KEY_F11 or (key == KEY_ESC and self.fullscreen and not esc_taken)
        if state == 1 and w and self.kbd_focus == w.surface and key == KEY_ESC and self.ctl_aim:
            self.swallowed_keys.add(key)  # Esc lets go of the pointer before anything else
            self.controls_release()
            return []
        if state == 1 and w and self.kbd_focus == w.surface and ours:
            self.swallowed_keys.add(key)
            self.toggle_fullscreen(leave_only=(key == KEY_ESC))
            return []
        if self.overlay_key(key, state == 1) or self.macro_key(key, state == 1) or self.controls_key(key, state == 1):
            return []
        given = self.clipboard_key(kid, key) if state == 1 else None
        if given:
            self.swallowed_keys.add(key)
            return given
        if key in CTRL_KEYS:
            (self.ctrl_down.add if state == 1 else self.ctrl_down.discard)(key)
        self.capture_key(key, state == 1)
        return None

    def clipboard_key(self, kid: int, key: int) -> Optional[list]:
        """Ctrl+X, C or V while Android's on-screen keyboard is up: the messages giving it as
        Android's Cut, Copy or Paste key instead, or None. Android takes Ctrl+V as paste only if
        the app leaves the key alone, and Unity games take every key their text box doesn't use.
        The box itself handles the Paste key, before the game sees it, but only with no modifier
        held: Ctrl is let go for it, and pressed again since the user still holds it."""
        code = CLIPBOARD_KEYS.get(key)
        if not code or self.mods & ~MOD_LOCKS != MOD_CONTROL or not self.cfg.ime or self.cfg.app in OWN_CTRL_KEYS:
            return None
        held = sorted(self.ctrl_down)
        given = [(k, 0) for k in held] + [(code, 1), (code, 0)] + [(k, 1) for k in held]
        for k, state in given:
            # for a macro being recorded, but not input sync's followers: their clipboards are
            # their own, and without focus don't follow the PC's: they would paste some older text
            self.macro_record("key {} {}".format(k, state))
        t = int(time.monotonic() * 1000) & 0xffffffff
        return [msg(kid, P.WL_KEYBOARD_EV_KEY, "uuuu", self.last_serial, t, k, state) for k, state in given]

    def _focus(self, on: bool) -> None:
        """Record this connection's keyboard focus, and tell the session when the window's
        changes: it shares the host's clipboard with Android only while the window has it."""
        had = bool(FOCUSED)
        if on:
            FOCUSED.add(self)
        else:
            FOCUSED.discard(self)
        if bool(FOCUSED) != had:
            self.emit("focus 1" if FOCUSED else "focus 0")

    # -- pointer ------------------------------------------------------------------------------
    # A pointer event group ends with a frame event. A group whose every event was ours is dropped
    # whole, frame included: the HWC would otherwise get a frame for nothing.

    def _pointer_event(self, pid: int, op: int, r, _payload: bytes) -> Optional[list]:
        if op == P.WL_POINTER_EV_ENTER:
            return self._pointer_enter(pid, op, r)
        if op == P.WL_POINTER_EV_LEAVE:
            return self._pointer_leave(r)
        if op == P.WL_POINTER_EV_FRAME:
            forwarded, dropped = self.ptr_group_forwarded, self.ptr_group_dropped
            self.ptr_group_forwarded = self.ptr_group_dropped = False
            self.fingers_frame()          # the left button's finger, if it went down or moved
            return [] if dropped and not forwarded else None
        focus = self.ptr_focus
        if focus and focus[0] == "mine":
            self._pointer_on_frame(focus[1], op, r)
            self.ptr_group_dropped = True
            return []
        if op in POINTER_AXIS_EVENTS and focus and focus[0] == "tree" and self.wheel_pinches():
            if op == P.WL_POINTER_EV_AXIS:
                self._wheel_pinch(r)
            self.ptr_group_dropped = True
            return []
        if op == P.WL_POINTER_EV_BUTTON and focus and focus[0] == "tree":
            self.last_serial, _t, button, state = r.u(), r.u(), r.u(), r.u()
            if self.controls_key(button, state == 1):
                self.ptr_group_dropped = True     # a mouse button bound to a control
                return []
            if button == P.BTN_LEFT and self._left_finger(state == 1, focus[1]):
                self.ptr_group_dropped = True
                return []
            if button == P.BTN_LEFT and self.ptr_android:
                # followers get the leader's left button as a touch
                self.sync_ptr = state == 1
                self.capture_touch("down" if self.sync_ptr else "up", "p", *self.ptr_android[1:])
        elif op == P.WL_POINTER_EV_BUTTON:
            self.last_serial = r.u()
        elif op == P.WL_POINTER_EV_MOTION and focus and focus[0] == "tree":
            t, x, y = r.u(), r.f(), r.f()
            ux, uy = self.unscale_point(focus[1], x, y, pointer=True)
            last, self.ptr_android = self.ptr_android, (focus[1], fixed_to_float(ux), fixed_to_float(uy))
            self.ptr_view = self.view_point(focus[1], fixed_to_float(x), fixed_to_float(y))
            self.controls_pointer_at()
            if self.ctl_aim:
                # aiming with the pointer free (no pointer lock here): its moves turn the look
                if last and last[0] == focus[1] and not self.ctl_lock:
                    z = self.zoom or 1.0
                    self.controls_pointer_motion((fixed_to_float(x) - self.ptr_raw[0]) / z,
                                                 (fixed_to_float(y) - self.ptr_raw[1]) / z)
                self.ptr_raw = (fixed_to_float(x), fixed_to_float(y))
                self.ptr_group_dropped = True
                return []
            self.ptr_raw = (fixed_to_float(x), fixed_to_float(y))
            if LEFT_FINGER in self.fingers:
                # the left button is a finger: it moves, and Android sees no mouse meanwhile
                self.finger_move(LEFT_FINGER, *self._touch_point(focus[1]))
                self.ptr_group_dropped = True
                return []
            self.ptr_group_forwarded = True
            if self.sync_ptr:
                self.capture_touch("move", "p", *self.ptr_android[1:])
            return [msg(pid, op, "uff", t, ux, uy)]
        self.ptr_group_forwarded = True
        return None

    def _pointer_enter(self, pid: int, op: int, r) -> Optional[list]:
        serial, sid, x, y = r.u(), r.o(), r.f(), r.f()
        self.last_serial = serial
        if TRACE:
            where = self.mine.get(sid) or ("android" if self.in_tree(sid) else "other")
            trace("<<", sid, 0, "pointer enters",
                  "{} at {:.0f},{:.0f}".format(where, fixed_to_float(x), fixed_to_float(y)))
        if sid in self.mine:
            self.ptr_focus = ("mine", sid)
            self.enter_serial = serial
            self.ptr_pos = (fixed_to_float(x), fixed_to_float(y))
            self._frame_hover(sid, *self.ptr_pos, entered=True)
            self.ptr_group_dropped = True
            return []
        self.ptr_group_forwarded = True
        if not self.in_tree(sid):
            self.ptr_focus = ("other", sid)
            return None
        self.ptr_focus = ("tree", sid)
        ux, uy = self.unscale_point(sid, x, y, pointer=True)
        self.ptr_android = (sid, fixed_to_float(ux), fixed_to_float(uy))
        self.ptr_raw = (fixed_to_float(x), fixed_to_float(y))
        self.ptr_view = self.view_point(sid, *self.ptr_raw)
        return [msg(pid, op, "uoff", serial, sid, ux, uy)]

    def _pointer_leave(self, r) -> Optional[list]:
        _serial, sid = r.u(), r.o()
        self.ptr_focus = None
        if LEFT_FINGER in self.fingers:
            # dragged off Android with the button down: its release will never come here
            self.finger_up(LEFT_FINGER)
            self.fingers_frame()
        if sid in self.mine:
            self._frame_leave(sid)
            self.ptr_group_dropped = True
            return []
        self.ptr_group_forwarded = True
        return None

    def _left_finger(self, pressed: bool, sid: int) -> bool:
        """The left button on Android is a finger: a click taps, holding presses long and a drag
        swipes, as on a phone. Waydroid's own mouse-as-touch only relabels a mouse event, which
        still says a mouse button is held; older WebViews (Android 13's browser and every app's
        web pages) take that drag for selecting text instead of scrolling. False when there is no
        finger to use (no touch device yet, or a release whose press wasn't one): the button
        reaches the HWC as a mouse button then."""
        if not pressed:
            if LEFT_FINGER not in self.fingers:
                return False
            self.finger_up(LEFT_FINGER)
            return True
        return self.finger_down(LEFT_FINGER, *self._touch_point(sid), surface=sid)

    def _touch_point(self, sid: int) -> tuple:
        """Where the pointer is, in the HWC's touch coordinates on surface sid."""
        x, y = self.unscale_point(sid, P.float_to_fixed(self.ptr_raw[0]), P.float_to_fixed(self.ptr_raw[1]))
        return fixed_to_float(x), fixed_to_float(y)

    def _pointer_on_frame(self, sid: int, op: int, r) -> None:
        if self.overlay_pointer(sid, op, r):
            return
        if op == P.WL_POINTER_EV_MOTION:
            r.u()
            self.ptr_pos = (fixed_to_float(r.f()), fixed_to_float(r.f()))
            self._frame_hover(sid, *self.ptr_pos)
        elif op == P.WL_POINTER_EV_BUTTON:
            serial, _time, button, state = r.u(), r.u(), r.u(), r.u()
            self.last_serial = serial
            if button == P.BTN_LEFT:
                self._frame_button(sid, *self.ptr_pos, pressed=state == 1, serial=serial)
        elif op == P.WL_POINTER_EV_AXIS:
            r.u()
            if r.u() == P.WL_POINTER_AXIS_VERTICAL_SCROLL:
                self._scroll_toolbar(sid, fixed_to_float(r.f()))

    def _wheel_pinch(self, r) -> None:
        """The wheel over Android pinches it: down zooms out, as on a map."""
        r.u()
        if r.u() == P.WL_POINTER_AXIS_VERTICAL_SCROLL:
            self.pinch_by(math.exp(-fixed_to_float(r.f()) * WHEEL_PINCH_PER_UNIT), at=self.ptr_android)

    # -- touch --------------------------------------------------------------------------------
    # As with the pointer, a touch frame whose events were all ours is dropped, unless other
    # touches are still down on Android.

    def _touch_event(self, tid: int, op: int, r, _payload: bytes) -> Optional[list]:
        if op == P.WL_TOUCH_EV_DOWN:
            return self._touch_down(tid, op, r)
        if op == P.WL_TOUCH_EV_UP:
            return self._touch_up(r)
        if op == P.WL_TOUCH_EV_MOTION:
            return self._touch_motion(tid, op, r)
        if op in (P.WL_TOUCH_EV_FRAME, P.WL_TOUCH_EV_CANCEL):
            forwarded, dropped = self.touch_group
            self.touch_group = [False, False]
            on_android = bool(self.fingers) or any(v[0] != "mine" for v in self.touches.values())
            if op == P.WL_TOUCH_EV_CANCEL:
                # every touch is cancelled, ours and the HWC's: followers and a recording see them end
                for point, touch in self.touches.items():
                    if touch[0] == "tree":
                        self.capture_touch("up", "t{}".format(point))
                self.touches = {}
                self.pinch = self.gesture_due = None
                self.fingers_lost()
            return [] if dropped and not forwarded and not on_android else None
        return None

    def _touch_down(self, tid: int, op: int, r) -> Optional[list]:
        serial, t, sid, point, x, y = r.u(), r.u(), r.o(), r.i(), r.f(), r.f()
        self.last_serial = serial
        if sid in self.mine:
            # a tap on the frame is a click there
            self.touches[point] = ("mine", sid, fixed_to_float(x), fixed_to_float(y))
            self._frame_button(sid, fixed_to_float(x), fixed_to_float(y), pressed=True, serial=serial)
            self.touch_group[1] = True
            return []
        on_android = self.in_tree(sid)
        self.touches[point] = ("tree" if on_android else "other", sid)
        self.touch_group[0] = True
        if not on_android:
            return None
        ux, uy = self.unscale_point(sid, x, y)
        self.capture_touch("down", "t{}".format(point), fixed_to_float(ux), fixed_to_float(uy))
        return [msg(tid, op, "uuoiff", serial, t, sid, point, ux, uy)]

    def _touch_up(self, r) -> Optional[list]:
        serial, _time, point = r.u(), r.u(), r.i()
        touch = self.touches.pop(point, None)
        if touch and touch[0] == "mine":
            self._frame_button(touch[1], touch[2], touch[3], pressed=False, serial=serial)
            self.touch_group[1] = True
            return []
        self.touch_group[0] = True
        if touch and touch[0] == "tree":
            self.capture_touch("up", "t{}".format(point))
        return None

    def _touch_motion(self, tid: int, op: int, r) -> Optional[list]:
        t, point, x, y = r.u(), r.i(), r.f(), r.f()
        touch = self.touches.get(point)
        if touch and touch[0] == "mine":
            self.touches[point] = touch[:2] + (fixed_to_float(x), fixed_to_float(y))   # where it is let go
            self.touch_group[1] = True
            return []
        self.touch_group[0] = True
        if touch and touch[0] == "tree":
            ux, uy = self.unscale_point(touch[1], x, y)
            self.capture_touch("move", "t{}".format(point), fixed_to_float(ux), fixed_to_float(uy))
            return [msg(tid, op, "uiff", t, point, ux, uy)]
        return None
