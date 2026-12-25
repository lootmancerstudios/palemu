# SPDX-License-Identifier: GPL-3.0-or-later
"""The game controls' overlay: a surface of ours on Android's picture (controls_draw.py).

While playing it shows where the controls are and takes no input, so clicks go through to the game.
The toolbar's controls button (or `palemu controls <id> edit`) turns it into an editor on the live
game: it dims the picture, takes the pointer and the keyboard, and a palette adds controls; they
are dragged into place, resized with the wheel and bound by pressing a key or a mouse button.
A macro control's wheel picks which of the app's macros it plays; a skill has a cross to drag onto
the hero, which every skill there goes with. Save writes the app's profile.
"""
import copy
import math
from typing import Optional

from ... import controlmap as cm
from ... import macrostore as ms
from .. import controls_draw as cd
from .. import wlproto as P
from ..wlproto import KEY_ESC, msg

# what a new control from the palette starts as
NEW = {
    "tap": dict(x=0.5, y=0.5),
    "stick": dict(x=0.18, y=0.72, r=0.12, keys=[cm.CODES[k] for k in ("KEY_W", "KEY_A", "KEY_S", "KEY_D")]),
    "aim": dict(x=0.62, y=0.45, r=0.25, key=cm.CODES["BTN_RIGHT"]),
    "fire": dict(x=0.86, y=0.62, key=cm.CODES["BTN_LEFT"]),
    "swipe": dict(x=0.5, y=0.62, x2=0.5, y2=0.38),
    "repeat": dict(x=0.5, y=0.5),
    "walk": dict(x=0.88, y=0.16, r=0.06, keys=[cm.CODES[k] for k in ("KEY_UP", "KEY_LEFT", "KEY_DOWN", "KEY_RIGHT")],
                 key=cm.CODES["KEY_LEFTSHIFT"]),
    "macro": dict(x=0.5, y=0.3, mode="toggle"),
    "skill": dict(x=0.78, y=0.8, r=0.1, x2=0.5, y2=0.5, reach=0.3),
    "cancel": dict(x=0.88, y=0.3),
    "move": dict(x=0.16, y=0.74, r=0.1, x2=0.5, y2=0.5, key=cm.CODES["BTN_RIGHT"]),
}
STICK_DIRS = ("up", "left", "down", "right")
WALK_SLOTS = STICK_DIRS + ("run",)
R_MIN, R_MAX = 0.03, 0.5
REACH_MIN, REACH_MAX = 0.05, 1.0
KEY_ENTER, KEY_BACKSPACE, KEY_DELETE = 28, 14, 111


class OverlayMixin:
    """Shows, places and edits the controls on the picture."""

    def overlay_init(self) -> None:
        self.ovl_hints = True        # show where the controls are while playing
        self.ctl_editing = False
        self.ovl_edit = []           # the controls being edited (a copy until saved)
        self.ovl_app = ""            # the app they are for, "" for every app: another may come up meanwhile
        self.ovl_sel = None          # index of the selected one
        self.ovl_drag = None         # (index, "start" | "end", dx, dy) while dragging
        self.ovl_hover = None        # the palette button under the pointer
        self.ovl_msg = ""
        self.ovl_stick_dir = 0       # which of a selected stick's keys the next press binds
        self.ovl_size = None         # the overlay's size on screen
        self.ovl_shown = False       # it has pixels
        self.ovl_input = None        # "all" | "none": its input region as last set

    # -- the surface --------------------------------------------------------------------------

    def overlay_create(self, f: dict) -> None:
        """The overlay's surface, made with the frame's (chrome._create_frame)."""
        self._frame_part(f, "overlay", self.window.surface)
        self._overlay_input(f, "none")
        self.voice_create(f)          # voice typing's pill, above the overlay (voice.py)

    def _overlay_input(self, f: dict, which: str) -> None:
        if self.ovl_input == which:
            return
        self.ovl_input = which
        if which == "all":
            self.to_server(msg(f["overlay"], P.WL_SURFACE_SET_INPUT_REGION, "o", 0))
            return
        region = self.new_id("region")
        self.to_server(msg(self.my_globals["wl_compositor"], P.WL_COMPOSITOR_CREATE_REGION, "n", region))
        self.to_server(msg(f["overlay"], P.WL_SURFACE_SET_INPUT_REGION, "o", region))
        self.to_server(msg(region, P.WL_REGION_DESTROY))

    def overlay_messages(self) -> list:
        """The overlay's position on the picture (with the toplevel's commit), redrawn when the
        picture's size on screen changed."""
        f = self.window.frame if self.window else None
        if not f or "overlay" not in f or not self.res:
            return []
        out = [msg(f["overlay_sub"], P.WL_SUBSURFACE_SET_POSITION, "ii", *self.content_offset())]
        out += self.voice_messages()
        size = self.content_size()
        if size != self.ovl_size:
            self.ovl_size = size
            self.ovl_shown = True        # draw (or clear) it at the new size
            self.overlay_changed()
        return out

    def overlay_changed(self) -> None:
        """Draw the overlay as things stand, or clear it when it has nothing to show."""
        f = self.window.frame if self.window else None
        if not f or "overlay" not in f or not self.ovl_size:
            return
        w, h = self.ovl_size
        status = " · ".join(s for s in (self.rec_status(), self.fps_status(), self.macro_status(),
                                        self.sync_status()) if s)
        if self.ctl_editing:
            controls = self.ovl_edit
        elif self.cfg.controls != "on" or self.cfg.ime or not self.ctl_profile:
            controls = None
        elif not self.ctl_on:
            controls, status = [], " · ".join(s for s in ("Controls off · F12", status) if s)
        else:
            controls = self.ctl_profile if self.ovl_hints else None
        if controls is None and status:
            controls = []
        self._overlay_input(f, "all" if self.ctl_editing else "none")
        if controls is None:
            if self.ovl_shown:
                self.ovl_shown = False
                self.to_server(msg(f["overlay"], P.WL_SURFACE_ATTACH, "oii", 0, 0, 0))
                self.to_server(msg(f["overlay"], P.WL_SURFACE_COMMIT))
            return
        pixels = cd.render_overlay(w, h, self._out_scale(), controls, self.ctl_editing, self.ovl_sel,
                                   self.ovl_hover, self.ovl_msg, status)
        self._attach(f["overlay"], *pixels, self._out_scale())
        self.ovl_shown = True

    # -- editing ------------------------------------------------------------------------------

    def overlay_edit(self, on: bool) -> None:
        if on == self.ctl_editing or not self.window:
            return
        if on:
            self.controls_release()
            self.ovl_edit = copy.deepcopy(self.ctl_profile)
            self.ovl_sel = self.ovl_drag = None
            app = self.ovl_app = self.cfg.app if cm.valid_name(self.cfg.app or "") else ""
            self.ovl_msg = "Controls for {}{}".format(
                app or "every app", " (new: starts from the default)" if app and self.ctl_name != app else "")
        self.ctl_editing = on
        if not on:
            self.ovl_edit, self.ovl_sel, self.ovl_drag, self.ovl_hover = [], None, None, None
        self.overlay_changed()

    def _overlay_save(self) -> None:
        name = self.ovl_app or cm.DEFAULT_PROFILE
        try:
            cm.save(name, self.ovl_edit)
        except (OSError, cm.ProfileError) as e:
            self.ovl_msg = "Couldn't save: {}".format(e)
            self.overlay_changed()
            return
        self.controls_load()         # of the app in front now
        self.ctl_on = True
        self.emit("controls saved " + name)
        self.overlay_edit(False)

    def _overlay_add(self, kind: str) -> None:
        if len(self.ovl_edit) >= cm.MAX_CONTROLS:
            self.ovl_msg = "That's as many controls as a profile holds"
            return
        c = cm.Control(kind, **{k: copy.copy(v) for k, v in NEW[kind].items()})
        if kind == "stick" and any(x.type == "stick" for x in self.ovl_edit):
            c.keys = [cm.CODES[k] for k in ("KEY_UP", "KEY_LEFT", "KEY_DOWN", "KEY_RIGHT")]
        if kind == "macro":         # the first of the app's macros no other control plays yet
            used = {x.macro for x in self.ovl_edit}
            macros = self._overlay_macros()
            c.macro = next((m.id for m in macros if m.id not in used), macros[0].id if macros else "")
        if kind in cm.HERO:         # the hero stands where the others have it
            other = next((x for x in self.ovl_edit if x.type in cm.HERO), None)
            if other:
                c.x2, c.y2 = other.x2, other.y2
            other = next((x for x in self.ovl_edit if x.type == kind == "skill"), None)
            if other:
                c.reach = other.reach
                c.x, c.y = max(0.05, other.x - 0.12), other.y
        self.ovl_edit.append(c)
        self._overlay_select(len(self.ovl_edit) - 1)

    def _overlay_select(self, i: Optional[int]) -> None:
        self.ovl_sel, self.ovl_stick_dir = i, 0
        if i is None:
            self.ovl_msg = ""
            return
        c = self.ovl_edit[i]
        if c.type == "stick":
            self.ovl_msg = "Stick: press keys for up, left, down, right · lean a pad stick to follow it · wheel resizes"
        elif c.type == "walk":
            self.ovl_msg = ("Walk moves the location: press keys for up, left, down, right, then run "
                            "· lean a pad stick to follow it")
        elif c.type == "macro":
            self.ovl_msg = self._overlay_macro_message(c)
        elif c.type == "skill":
            self.ovl_msg = self._overlay_skill_message(c)
        elif c.type == "move":
            how = "while it is held" if c.mode == "hold" else "press to start and stop"
            self.ovl_msg = ("Move{}: put it on the game's joystick and the cross on your hero · the hero walks "
                            "towards the pointer ({}) · T: hold/toggle · wheel resizes".format(
                                " on " + cm.label(c.key) if c.key is not None else "", how))
        elif c.type == "cancel":
            self.ovl_msg = ("Skill cancel{}: put it on the game's cancel button · while a skill is held, "
                            "its key calls the skill off".format(" on " + cm.label(c.key) if c.key is not None else ""))
        elif c.key is None:
            self.ovl_msg = "Press a key or mouse button for this {}".format(c.type)
        elif c.type == "aim":
            self.ovl_msg = "Aim on {} ({}): press another key or button to change · T: hold/toggle · wheel resizes".format(
                cm.label(c.key), c.mode)
        else:
            self.ovl_msg = "{} on {}: press another key or button to change".format(c.type.capitalize(), cm.label(c.key))

    @staticmethod
    def _overlay_skill_message(c) -> str:
        how = "cast when the key is let go" if c.mode == "hold" else "cast at once"
        key = "Skill on {} ({})".format(cm.label(c.key), how) if c.key is not None else "Skill: press a key for it"
        return (key + " · T: hold/quick · drag the cross onto your hero · wheel: the finger's reach, "
                "on the cross the pointer's")

    def _overlay_on_hero(self, c, x: float, y: float) -> bool:
        """Is (x, y) on a control's cross, where its hero stands?"""
        w, h = self.ovl_size
        return c.type in cm.HERO and math.hypot(x - c.x2 * w, y - c.y2 * h) <= cd.HANDLE_R + 4

    def _overlay_macros(self) -> list:
        """The macros a macro control here can play: this app's and those for any app, by name."""
        app = self.ovl_app or None
        return sorted((m for m in ms.list_all() if not m.error and m.events and m.app in (None, app)),
                      key=lambda m: (m.name.lower(), m.id))

    def _overlay_macro_message(self, c) -> str:
        macros = self._overlay_macros()
        if not macros:
            return "Macro: record a macro for this game first (the toolbar's record button)"
        name = next((m.name for m in macros if m.id == c.macro), None)
        what = "plays “{}”".format(name) if name else "has no macro yet"
        if c.key is None:
            return "Macro {}: press a key or mouse button for it · wheel picks the macro".format(what)
        how = "while held" if c.mode == "hold" else "press to start and stop"
        return "Macro on {} {} ({}) · wheel picks the macro · T: hold/toggle".format(cm.label(c.key), what, how)

    def _overlay_macro_next(self, c, step: int) -> None:
        """The wheel on a macro control: the next (or the one before) of the app's macros."""
        ids = [m.id for m in self._overlay_macros()]
        if ids:
            at = ids.index(c.macro) if c.macro in ids else (-1 if step > 0 else 0)
            c.macro = ids[(at + step) % len(ids)]
        self.ovl_msg = self._overlay_macro_message(c)

    def _overlay_bind(self, code: int) -> None:
        c = self.ovl_edit[self.ovl_sel]
        if c.type == "stick":
            c.keys[self.ovl_stick_dir] = code
            self.ovl_stick_dir = (self.ovl_stick_dir + 1) % 4
            self.ovl_msg = "Stick: {} is {} · next key binds {}".format(
                STICK_DIRS[(self.ovl_stick_dir - 1) % 4], cm.label(code), STICK_DIRS[self.ovl_stick_dir])
            return
        if c.type == "walk":
            slot = self.ovl_stick_dir
            if slot < 4:
                c.keys[slot] = code
            else:
                c.key = code
            self.ovl_stick_dir = (slot + 1) % len(WALK_SLOTS)
            self.ovl_msg = "Walk: {} is {} · next key binds {}".format(
                WALK_SLOTS[slot], cm.label(code), WALK_SLOTS[self.ovl_stick_dir])
            return
        c.key = code
        self._overlay_select(self.ovl_sel)

    def overlay_key(self, code: int, pressed: bool) -> bool:
        """Keys while editing: all of them are the editor's. True if it took the key."""
        if not self.ctl_editing:
            return False
        if not pressed:
            return True
        sel = self.ovl_sel
        if code == KEY_ESC:
            if sel is not None:
                self._overlay_select(None)
            else:
                self.overlay_edit(False)
                return True
        elif code == KEY_ENTER:
            self._overlay_save()
            return True
        elif code in (KEY_DELETE, KEY_BACKSPACE) and sel is not None:
            del self.ovl_edit[sel]
            self._overlay_select(None)
        elif sel is not None and code == cm.CODES["KEY_T"] \
                and self.ovl_edit[sel].type in ("aim", "macro", "skill", "move") \
                and self.ovl_edit[sel].key is not None and code != self.ovl_edit[sel].key:
            c = self.ovl_edit[sel]
            other = "quick" if c.type == "skill" else "toggle"
            c.mode = other if c.mode == "hold" else "hold"
            self._overlay_select(sel)
        elif sel is not None and code in cm.NAMES and code != cm.TOGGLE_KEY:
            self._overlay_bind(code)
        self.overlay_changed()
        return True

    def overlay_pointer(self, sid: int, op: int, r) -> bool:
        """The pointer on the overlay while editing. True if it was the overlay's."""
        f = self.window.frame if self.window else None
        if not self.ctl_editing or not f or sid != f.get("overlay") or not self.ovl_size:
            return False
        w, h = self.ovl_size
        if op == P.WL_POINTER_EV_MOTION:
            r.u()
            x, y = P.fixed_to_float(r.f()), P.fixed_to_float(r.f())
            self.ptr_pos = (x, y)
            if self.ovl_drag:
                i, part, dx, dy = self.ovl_drag
                c = self.ovl_edit[i]
                fx, fy = min(max((x - dx) / w, 0.0), 1.0), min(max((y - dy) / h, 0.0), 1.0)
                if part == "end":
                    for o in self.ovl_edit:     # the hero is one place: controls that share it go along
                        if o is not c and c.type in cm.HERO and o.type in cm.HERO and (o.x2, o.y2) == (c.x2, c.y2):
                            o.x2, o.y2 = fx, fy
                    c.x2, c.y2 = fx, fy
                else:
                    if c.type == "swipe":       # the end goes with it
                        c.x2 = min(max(c.x2 + fx - c.x, 0.0), 1.0)
                        c.y2 = min(max(c.y2 + fy - c.y, 0.0), 1.0)
                    c.x, c.y = fx, fy
                self.overlay_changed()
            else:
                hover = cd.hit_palette(x, y, w)
                if hover != self.ovl_hover:
                    self.ovl_hover = hover
                    self.overlay_changed()
        elif op == P.WL_POINTER_EV_BUTTON:
            r.u(), r.u()
            button, state = r.u(), r.u()
            self._overlay_button(button, state == 1, *self.ptr_pos)
            self.overlay_changed()
        elif op == P.WL_POINTER_EV_AXIS:
            r.u()
            if r.u() == P.WL_POINTER_AXIS_VERTICAL_SCROLL and self.ovl_sel is not None:
                c, v = self.ovl_edit[self.ovl_sel], P.fixed_to_float(r.f())
                if c.type == "skill" and self._overlay_on_hero(c, *self.ptr_pos):
                    c.reach = min(REACH_MAX, max(REACH_MIN, c.reach * math.exp(-v * 0.01)))
                elif c.type in ("stick", "aim", "walk", "skill", "move"):
                    c.r = min(R_MAX, max(R_MIN, c.r * math.exp(-v * 0.01)))
                elif c.type == "repeat":
                    c.rate = min(30.0, max(1.0, c.rate - math.copysign(1, v)))
                    self.ovl_msg = "Repeat: {:g} taps a second".format(c.rate)
                elif c.type == "macro":
                    self._overlay_macro_next(c, 1 if v > 0 else -1)
                self.overlay_changed()
        return True

    def _overlay_button(self, button: int, pressed: bool, x: float, y: float) -> None:
        w, h = self.ovl_size
        if button != P.BTN_LEFT:
            if pressed and self.ovl_sel is not None:
                self._overlay_bind(button)     # a mouse button binds the selected control
            return
        if not pressed:
            self.ovl_drag = None
            return
        action = cd.hit_palette(x, y, w)
        if action == "save":
            self._overlay_save()
        elif action == "leave":
            self.overlay_edit(False)
        elif action:
            self._overlay_add(action)
        else:
            hit = cd.control_at(self.ovl_edit, x, y, w, h)
            if self.ovl_sel is not None and self._overlay_on_hero(self.ovl_edit[self.ovl_sel], x, y):
                hit = (self.ovl_sel, "end")     # the cross is shared: the selected control keeps it
            if hit is None:
                self._overlay_select(None)
                return
            i, part = hit
            if i != self.ovl_sel:
                self._overlay_select(i)
            c = self.ovl_edit[i]
            px, py = (c.x2, c.y2) if part == "end" else (c.x, c.y)
            self.ovl_drag = (i, part, x - px * w, y - py * h)
