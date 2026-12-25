# SPDX-License-Identifier: GPL-3.0-or-later
"""Game controls: keys and mouse buttons that touch Android (controlmap.py's profiles).

Mobile games are played with fingers. A profile places controls on the picture; the keys bound
to them are kept from Android and move fingers of our own instead (fingers.py): a tap held while
its key is, a stick pushed round by four keys, an area the mouse looks round with (the pointer
held still, its motion dragging a finger), a swipe, a tap repeated, a skill button dragged the
way the pointer lies from the hero. A macro control's key plays a recorded macro (macros.py)
instead of moving a finger. Keys no control uses reach Android as before, and F12 switches the
controls off and on, for typing; they also stand aside while Android's on-screen keyboard is up.

The profile follows the app in front (the "app" control line); the overlay (overlay.py) shows
where each control is and edits them.
"""
import math
import time

from ... import controlmap as cm
from .. import wlproto as P
from ..wlproto import msg
from .common import FRAME_STEP_S

STICK_EASE = 0.5            # the share of the way to its target a stick finger moves each step
STICK_MIN_STEP = 4.0        # px
TAP_DOWN_S = 0.035          # how long a repeated tap's finger stays down
SKILL_SEEN_S = 0.05         # how long a skill's finger stays where it was dragged before it lifts
MOVE_REST = 0.04            # of the shorter side: the pointer this near the hero walks it nowhere
LOCK_PERSISTENT = 2         # zwp_pointer_constraints_v1.lifetime
POINTER_CONSTRAINTS_LOCK = 1
RELATIVE_POINTER_GET = 1
DESTROY = 0


class ControlsMixin:
    """Loads the app's profile and turns the input bound in it into fingers."""

    # -- state --------------------------------------------------------------------------------

    def controls_init(self) -> None:
        self.ctl_on = True           # F12: the user's switch
        self.ctl_name = cm.DEFAULT_PROFILE
        self.ctl_profile = []        # [Control]
        self.ctl_bound = {}          # input code -> [index of a control it drives]
        self.ctl_down = set()        # codes whose press we kept from Android: their release too
        self.ctl_sticks = {}         # index -> {"dirs": set of 0-3, "off": [dx, dy]} (view px)
        self.ctl_aim = None          # {"i": index, "off": [dx, dy]} while aiming
        self.ctl_swipes = {}         # index -> start time
        self.ctl_repeats = {}        # index -> [next time, finger down?]
        self.ctl_skills = {}         # index -> a skill's or a move's finger while it is down (_skill)
        self.ctl_walk = {}           # index -> {"dirs": set of 0-3, "run": bool}: walk keys held
        self.ctl_walk_pad = None     # (east, north) of a pad stick on a walk control
        self.ctl_walk_sent = (0.0, 0.0, False)   # the last `walk` told to the session
        self.ctl_macro = None        # the id of the macro a held macro control is playing
        self.ctl_lock = None         # our zwp_locked_pointer_v1 while aiming
        self.ctl_relative = None     # our zwp_relative_pointer_v1
        self.controls_due = None     # (monotonic time,) of the next step
        self.pad_init()
        self.controls_load()

    def controls_load(self) -> None:
        self.ctl_name, self.ctl_profile = cm.load_for(self.cfg.app)
        self._controls_index()

    def _controls_index(self) -> None:
        self.ctl_bound = {}
        for i, c in enumerate(self.ctl_profile):
            for code in c.bound():
                self.ctl_bound.setdefault(code, []).append(i)

    def controls_live(self) -> bool:
        """Do bound keys drive fingers right now?"""
        return (self.cfg.controls == "on" and self.ctl_on and not self.cfg.ime and bool(self.ctl_profile)
                and self.window is not None and not getattr(self, "ctl_editing", False))

    # -- from the proxy's control lines -------------------------------------------------------

    def app_changed(self) -> None:
        """Another app came to the front: its profile takes over."""
        self.controls_release()
        self.controls_load()
        self.overlay_changed()

    def ime_changed(self) -> None:
        if self.cfg.ime:
            self.controls_release()
        self.overlay_changed()

    def controls_command(self, word: str) -> None:
        """`palemu controls on|off|toggle|edit|reload|hints <id>`."""
        if word in ("on", "off", "toggle"):
            self.ctl_on = not self.ctl_on if word == "toggle" else word == "on"
            self.controls_release()
            self.overlay_changed()
        elif word == "reload":
            self.controls_release()
            self.controls_load()
            self.overlay_changed()
        elif word == "edit":
            self.overlay_edit(True)
        elif word == "hints":
            self.ovl_hints = not self.ovl_hints
            self.overlay_changed()

    # -- input --------------------------------------------------------------------------------

    def controls_key(self, code: int, pressed: bool) -> bool:
        """A key or button for Android: True if the controls took it (it never reaches Android)."""
        if code == cm.TOGGLE_KEY and self.cfg.controls == "on" and self.ctl_profile:
            if pressed:
                self.controls_command("toggle")
            return True
        if not pressed and code in self.ctl_down:
            self.ctl_down.discard(code)
            self._controls_input(code, False)
            return True
        if not pressed or not self.controls_live():
            return False
        if self._controls_input(code, True):
            self.ctl_down.add(code)
            return True
        return False

    def _controls_input(self, code: int, pressed: bool) -> bool:
        took = False
        now = time.monotonic()
        for i in self.ctl_bound.get(code, ()):
            c = self.ctl_profile[i]
            if c.type == "tap" or (c.type == "fire" and (self.ctl_aim or not pressed)):
                if pressed:
                    took = self.finger_down(("ctl", i), *self._ctl_point(c.x, c.y)) or took
                else:
                    self.finger_up(("ctl", i))
            elif c.type == "stick":
                self._stick_key(i, c, c.keys.index(code), pressed)
                took = True
            elif c.type == "aim":
                if c.mode == "hold":
                    self._aim(i, c) if pressed else self._aim_stop()
                elif pressed:
                    self._aim_stop() if self.ctl_aim else self._aim(i, c)
                took = True
            elif c.type == "swipe" and pressed:
                if self.finger_down(("ctl", i), *self._ctl_point(c.x, c.y)):
                    self.ctl_swipes[i] = now
                    self._controls_soon(now)
                took = True
            elif c.type == "repeat":
                if pressed:
                    self.ctl_repeats[i] = [now, False]
                    self._controls_soon(now)
                else:
                    self.ctl_repeats.pop(i, None)
                    self.finger_up(("ctl", i))
                took = True
            elif c.type == "walk":
                st = self.ctl_walk.setdefault(i, {"dirs": set(), "run": False})
                if code in c.keys:
                    d = c.keys.index(code)
                    st["dirs"].add(d) if pressed else st["dirs"].discard(d)
                if code == c.key:
                    st["run"] = pressed
                self.walk_update()
                took = True
            elif c.type == "macro":
                self._macro_control(c, pressed)
                took = True
            elif c.type == "skill":
                if pressed:
                    self._skill(i, c, code, now)
                elif c.mode == "hold":
                    self._skill_cast(i, now)
                took = True
            elif c.type == "cancel" and pressed and self._skill_cancel(c, now):
                took = True
            elif c.type == "move":
                if c.mode == "hold":
                    self._move(i, c, now) if pressed else self._move_stop(i)
                elif pressed:
                    self._move_stop(i) if i in self.ctl_skills else self._move(i, c, now)
                took = True
        self.fingers_frame()
        return took or not pressed

    def controls_pointer_motion(self, dx: float, dy: float) -> bool:
        """Mouse motion (unlocked: from wl_pointer.motion) while aiming drags the aim finger.
        True if the controls took it."""
        if not self.ctl_aim:
            return False
        c, aim = self.ctl_profile[self.ctl_aim["i"]], self.ctl_aim
        aim["off"][0] += dx * c.sens
        aim["off"][1] += dy * c.sens
        limit = c.r * self._short_side()
        if math.hypot(*aim["off"]) > limit:
            # the finger reached the area's edge: lift it and put it down again in the middle, as
            # a thumb does, so the look can go on turning
            self.finger_up(("aim",))
            self.fingers_frame()
            aim["off"] = [dx * c.sens, dy * c.sens]
            self.finger_down(("aim",), *self._ctl_point(c.x, c.y))
        self.finger_move(("aim",), *self._ctl_point(c.x, c.y, *aim["off"]))
        self.fingers_frame()
        return True

    def controls_relative_event(self, payload: bytes) -> None:
        """zwp_relative_pointer_v1.relative_motion, on our own object."""
        r = P.Reader(payload)
        r.u(), r.u()
        dx, dy = P.fixed_to_float(r.f()), P.fixed_to_float(r.f())
        if self.ctl_lock:
            self.controls_pointer_motion(dx, dy)

    def controls_release(self) -> None:
        """Lift every finger the controls hold and stop aiming: focus went, the profile changed,
        the controls were switched off."""
        self._aim_stop()
        self.pad_look = None
        self.fingers_up("ctl")
        self.fingers_up("pad")
        self.ctl_sticks, self.ctl_swipes, self.ctl_repeats, self.ctl_skills = {}, {}, {}, {}
        self.ctl_walk, self.ctl_walk_pad = {}, None
        self.walk_update()
        self._macro_control_let_go()
        self.ctl_down = set()
        self.controls_due = None
        self.fingers_frame()

    # -- the kinds of control -----------------------------------------------------------------

    def _macro_control(self, c, pressed: bool) -> None:
        """A macro control's key: it plays the macro and the next press stops it (toggle), or the
        macro plays over and over while the key is held (hold). One with no macro, or whose macro
        is gone, does nothing."""
        if c.mode == "hold":
            if not pressed:
                self._macro_control_let_go(c.macro)
            elif c.macro and self.macro_play(c.macro, repeat=0):
                self.ctl_macro = c.macro
        elif pressed and c.macro:
            if self.mac_play and self.mac_play["id"] == c.macro:
                self.macro_stop()
            else:
                self.macro_play(c.macro)

    def _macro_control_let_go(self, mid=None) -> None:
        """Stop the macro a held macro control plays (that one's only, given mid)."""
        held = self.ctl_macro
        if not held or mid not in (None, held):
            return
        self.ctl_macro = None
        if self.mac_play and self.mac_play["id"] == held:
            self.macro_stop()

    def _skill(self, i: int, c, code: int, now: float) -> None:
        """A skill's key went down: a finger on its button, dragged a step later (a game reads
        touches once a frame, and a finger that lands and moves in one is a tap somewhere else).
        A quick one lifts by itself once the game has seen where it was dragged."""
        if i in self.ctl_skills or not self.finger_down(("ctl", i), *self._ctl_point(c.x, c.y)):
            return
        st = self.ctl_skills[i] = {"pad": code in cm.PAD_BUTTONS, "at": now + FRAME_STEP_S, "off": (0.0, 0.0),
                                   "lift": None, "to": None}
        if c.mode == "quick":
            st["lift"] = st["at"] + SKILL_SEEN_S
        self._controls_soon(st["at"])

    def _skill_cast(self, i: int, now: float) -> None:
        """A held skill's key came up: its finger lifts where it is, which casts. Not before the
        game has seen it dragged, however short the key was down."""
        st = self.ctl_skills.get(i)
        if st and st["lift"] is None:
            st["lift"] = max(now, st["at"] + SKILL_SEEN_S)
            self._controls_soon(now)

    def _skill_cancel(self, c, now: float) -> bool:
        """The cancel control's key: every skill held goes to the game's cancel button and lifts
        there. False if no skill is held: the key is Android's then."""
        held = [i for i, st in self.ctl_skills.items()
                if st["to"] is None and self.ctl_profile[i].type == "skill"]
        for i in held:
            st = self.ctl_skills[i]
            st["to"] = (c.x, c.y)
            st["at"] = max(st["at"], now)
            st["lift"] = st["at"] + SKILL_SEEN_S
            self._controls_soon(now)
        return bool(held)

    def _skill_offset(self, i: int, c, st: dict) -> tuple:
        """How far from its button a skill's finger belongs (shown px): the way the pointer lies
        from the hero, or the way the pad's stick leans."""
        short = self._short_side()
        most = c.r * short
        if st["pad"]:
            x, y = self.pad_sticks.get(self.pad_axis(i, c), (0.0, 0.0))
            return x * most, y * most
        if not self.ptr_view:
            return 0.0, 0.0
        vw, vh = self.view() or (1, 1)
        dx, dy = self.ptr_view[0] - c.x2 * vw, self.ptr_view[1] - c.y2 * vh
        n = math.hypot(dx, dy)
        if n < 1:
            return 0.0, 0.0
        if c.type == "move":        # the joystick all the way over, or let go
            k = most / n if n >= MOVE_REST * short else 0.0
        else:
            k = min(1.0, n / (c.reach * short)) * most / n
        return dx * k, dy * k

    def _move(self, i: int, c, now: float) -> None:
        """A move control's key: a finger on the game's joystick, pushed towards the pointer from
        the next step on (as a skill's is dragged) until _move_stop lifts it."""
        if i in self.ctl_skills or not self.finger_down(("ctl", i), *self._ctl_point(c.x, c.y)):
            return
        st = self.ctl_skills[i] = {"pad": False, "at": now + FRAME_STEP_S, "off": (0.0, 0.0), "lift": None, "to": None}
        self._controls_soon(st["at"])

    def _move_stop(self, i: int) -> None:
        if self.ctl_skills.pop(i, None):
            self.finger_up(("ctl", i))

    def controls_pointer_at(self) -> None:
        """The pointer moved over the picture: held skills and moves follow it."""
        if self.ctl_skills:
            self._controls_soon(time.monotonic())

    def _stick_key(self, i: int, c, direction: int, pressed: bool) -> None:
        st = self.ctl_sticks.get(i)
        if pressed:
            if st is None:
                if not self.finger_down(("ctl", i), *self._ctl_point(c.x, c.y)):
                    return
                st = self.ctl_sticks[i] = {"dirs": set(), "off": [0.0, 0.0]}
            st["dirs"].add(direction)
        elif st:
            st["dirs"].discard(direction)
        if st is not None and not st["dirs"]:
            del self.ctl_sticks[i]
            self.finger_up(("ctl", i))
        self._controls_soon(time.monotonic())

    def _stick_target(self, c, dirs: set) -> tuple:
        # keys: up, left, down, right
        dx = (3 in dirs) - (1 in dirs)
        dy = (2 in dirs) - (0 in dirs)
        n = math.hypot(dx, dy)
        if not n:
            return 0.0, 0.0
        reach = c.r * self._short_side()
        return dx / n * reach, dy / n * reach

    def walk_update(self) -> None:
        """Tell the session where the walk controls point (`walk EAST NORTH RUN`, north up), when
        that changes: its virtual location moves (session/location.py)."""
        east = north = 0.0
        run = False
        for st in self.ctl_walk.values():
            east += (3 in st["dirs"]) - (1 in st["dirs"])
            north += (0 in st["dirs"]) - (2 in st["dirs"])
            run = run or st["run"]
        n = math.hypot(east, north)
        if n:
            east, north = east / n, north / n
        elif self.ctl_walk_pad:
            east, north = self.ctl_walk_pad
        now = (round(east, 2), round(north, 2), run)
        if now != self.ctl_walk_sent:
            self.ctl_walk_sent = now
            self.emit("walk {:g} {:g} {}".format(now[0], now[1], int(run)))

    def _aim(self, i: int, c, lock: bool = True) -> None:
        if self.ctl_aim:
            return
        if not self.finger_down(("aim",), *self._ctl_point(c.x, c.y)):
            return
        self.ctl_aim = {"i": i, "off": [0.0, 0.0]}
        if lock:                      # a pad's stick turns the look: the pointer may roam
            self._pointer_lock()

    def _aim_stop(self) -> None:
        if not self.ctl_aim:
            return
        self.ctl_aim = None
        self.finger_up(("aim",))
        # fire buttons still down lift with the aim
        for i, c in enumerate(self.ctl_profile):
            if c.type == "fire":
                self.finger_up(("ctl", i))
        self._pointer_unlock()

    def controls_step(self, now: float) -> bool:
        """One step of what moves on its own: sticks easing to where their keys push them,
        swipes, repeated taps. True if messages were queued."""
        due = []
        for i, st in self.ctl_sticks.items():
            c = self.ctl_profile[i]
            tx, ty = self._stick_target(c, st["dirs"])
            ox, oy = st["off"]
            left = math.hypot(tx - ox, ty - oy)
            if left > 0.5:
                step = max(left * STICK_EASE, min(STICK_MIN_STEP, left))
                st["off"] = [ox + (tx - ox) * step / left, oy + (ty - oy) * step / left]
                self.finger_move(("ctl", i), *self._ctl_point(c.x, c.y, *st["off"]))
                due.append(now + FRAME_STEP_S)
        for i, start in list(self.ctl_swipes.items()):
            c = self.ctl_profile[i]
            t = (now - start) * 1000 / c.ms
            if t >= 1:
                self.finger_move(("ctl", i), *self._ctl_point(c.x2, c.y2))
                self.fingers_frame()
                self.finger_up(("ctl", i))
                del self.ctl_swipes[i]
                continue
            self.finger_move(("ctl", i), *self._ctl_point(c.x + (c.x2 - c.x) * t, c.y + (c.y2 - c.y) * t))
            due.append(now + FRAME_STEP_S)
        for i, rep in self.ctl_repeats.items():
            c = self.ctl_profile[i]
            if now >= rep[0]:
                if rep[1]:
                    self.finger_up(("ctl", i))
                    rep[0] = now + max(FRAME_STEP_S, 1 / c.rate - TAP_DOWN_S)
                elif self.finger_down(("ctl", i), *self._ctl_point(c.x, c.y)):
                    rep[0] = now + TAP_DOWN_S
                rep[1] = not rep[1]
            due.append(rep[0])
        for i, st in list(self.ctl_skills.items()):
            c = self.ctl_profile[i]
            if now < st["at"]:
                due.append(st["at"])
                continue
            if st["to"]:
                self.finger_move(("ctl", i), *self._ctl_point(*st["to"]))
            else:
                off = self._skill_offset(i, c, st)
                if off != st["off"]:
                    st["off"] = off
                    self.finger_move(("ctl", i), *self._ctl_point(c.x, c.y, *off))
            if st["lift"] is not None and now >= st["lift"]:
                self.fingers_frame()
                self.finger_up(("ctl", i))
                del self.ctl_skills[i]
            elif st["lift"] is not None:
                due.append(st["lift"])
        due += self.pad_step(now)
        self.controls_due = (min(due),) if due else None
        return self.fingers_frame()

    def _controls_soon(self, when: float) -> None:
        """Have the next step no later than when."""
        if not self.controls_due or self.controls_due[0] > when:
            self.controls_due = (when,)

    # -- where ---------------------------------------------------------------------------------

    def _short_side(self) -> float:
        vw, vh = self.view() or (1, 1)
        return float(min(vw, vh))

    def _ctl_point(self, fx: float, fy: float, dx: float = 0.0, dy: float = 0.0) -> tuple:
        """A control's point (fractions of the picture as shown) moved by (dx, dy) shown pixels, in
        the HWC's touch coordinates."""
        vw, vh = self.view() or (1, 1)
        return self.view_px_to_touch(fx * vw + dx, fy * vh + dy)

    # -- holding the pointer still while aiming -----------------------------------------------

    def _pointer_lock(self) -> None:
        if not self.pointer:
            return
        rel_mgr = self._bind("zwp_relative_pointer_manager_v1", 1)
        if rel_mgr and not self.ctl_relative:
            self.ctl_relative = self.new_id("relative_pointer")
            self.to_server(msg(rel_mgr, RELATIVE_POINTER_GET, "no", self.ctl_relative, self.pointer))
        constraints = self._bind("zwp_pointer_constraints_v1", 1)
        focus = self.ptr_focus[1] if self.ptr_focus and self.ptr_focus[0] == "tree" else None
        if constraints and rel_mgr and focus and not self.ctl_lock:
            self.ctl_lock = self.new_id("locked_pointer")
            self.to_server(msg(constraints, POINTER_CONSTRAINTS_LOCK, "nooou", self.ctl_lock, focus,
                               self.pointer, 0, LOCK_PERSISTENT))

    def pointer_gone(self) -> None:
        """The HWC's wl_pointer was replaced: what we had made for it goes, and is made for the new
        one when needed."""
        self._pointer_unlock()
        for attr in ("ctl_relative", "cursor_dev"):
            oid = getattr(self, attr)
            if oid is not None:
                self.to_server(msg(oid, DESTROY))
                setattr(self, attr, None)

    def _pointer_unlock(self) -> None:
        if self.ctl_lock:
            self.to_server(msg(self.ctl_lock, DESTROY))
            self.mine[self.ctl_lock] = "locked_pointer (destroyed)"
            self.ctl_lock = None
