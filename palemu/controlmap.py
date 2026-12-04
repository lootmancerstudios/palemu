# SPDX-License-Identifier: GPL-3.0-or-later
"""Game controls profiles: which keys, mouse buttons and pad buttons touch where.

A profile belongs to an Android app (its package name) and is the user's own file,
~/.config/palemu/controls/<package>.json; default.json is used for apps without one. Positions are
fractions (0-1) of Android's picture as the user sees it, upright, so one profile fits every
device, size and orientation; sizes (a stick's or an aim area's radius) are fractions of the
picture's shorter side.

    {"version": 1, "controls": [
        {"type": "tap", "key": "KEY_SPACE", "x": 0.85, "y": 0.75},
        {"type": "stick", "keys": ["KEY_W", "KEY_A", "KEY_S", "KEY_D"], "x": 0.15, "y": 0.7, "r": 0.12},
        {"type": "aim", "key": "BTN_RIGHT", "mode": "hold", "x": 0.6, "y": 0.45, "r": 0.25, "sens": 1.0},
        {"type": "fire", "key": "BTN_LEFT", "x": 0.88, "y": 0.6},
        {"type": "swipe", "key": "KEY_E", "x": 0.5, "y": 0.8, "x2": 0.5, "y2": 0.4, "ms": 120},
        {"type": "repeat", "key": "KEY_F", "x": 0.7, "y": 0.8, "rate": 10},
        {"type": "walk", "keys": ["KEY_UP", "KEY_LEFT", "KEY_DOWN", "KEY_RIGHT"], "run": "KEY_LEFTSHIFT",
         "x": 0.9, "y": 0.15, "r": 0.06},
        {"type": "macro", "key": "KEY_G", "macro": "3f9a1c07be42", "mode": "toggle", "x": 0.5, "y": 0.3},
        {"type": "skill", "key": "KEY_Q", "mode": "hold", "x": 0.78, "y": 0.84, "r": 0.1,
         "x2": 0.5, "y2": 0.45, "reach": 0.3},
        {"type": "cancel", "key": "KEY_C", "x": 0.9, "y": 0.25},
        {"type": "move", "key": "BTN_RIGHT", "mode": "hold", "x": 0.15, "y": 0.75, "r": 0.1,
         "x2": 0.5, "y2": 0.45}]}

A stick or an aim area also follows a gamepad's stick: "axis": "ABS_LEFT_STICK" or
"ABS_RIGHT_STICK". Without one, a profile's first stick follows the left stick and its aim area the
right one; a skill on a pad button is aimed with the right one. Pad buttons bind like keys
(BTN_SOUTH is A, and so on; the triggers are BTN_TL2 and BTN_TR2, the D-pad BTN_DPAD_*).

Tap: a finger is down while the key is. Stick: four keys (up, left, down, right) move a finger
round its centre. Aim: the mouse looks round (the pointer is held still) by dragging a finger, while
the key is held ("hold") or from one press to the next ("toggle"). Fire: a tap while aiming. Swipe:
one drag from (x, y) to (x2, y2). Repeat: taps over and over while the key is held. Walk: four
keys (and a pad stick, by "axis") move the device's virtual location (location.py), north up, at
twice the speed while the "run" key is held; it touches nothing, and is drawn where it is placed.
Macro: the key plays a recorded macro (macrostore.py, by its id): from one press to the next
("toggle"), or over and over while it is held ("hold"). It touches nothing itself either.
Skill: a finger goes down on a skill button at (x, y) and is dragged up to r from it, the way the
mouse pointer lies from the hero at (x2, y2): as far as the button lets it when the pointer is
"reach" (a share of the shorter side) or more from the hero. The finger follows the pointer while
the key is held and lifts with it, which casts ("hold"), or lifts at once ("quick"). Cancel: while
a skill is held, its key drags the skill's finger to (x, y), the game's cancel button, and lifts it
there; with no skill held the key is Android's. Move: a finger on the game's joystick at (x, y),
pushed all the way (r) the way the pointer lies from the hero at (x2, y2), so the hero walks
towards the pointer: while the key is held ("hold") or from one press to the next ("toggle"). With
the pointer on the hero the joystick is let go to its centre.
"""
import json
import os
import re
from dataclasses import dataclass, field
from typing import Optional

PROFILE_VERSION = 1
DEFAULT_PROFILE = "default"
TYPES = ("tap", "stick", "aim", "fire", "swipe", "repeat", "walk", "macro", "skill", "cancel", "move")
KEYED = ("stick", "walk")              # four keys: up, left, down, right
AIM_MODES = ("hold", "toggle")
SKILL_MODES = ("hold", "quick")
FOLLOWS = ("stick", "aim", "walk", "skill")     # may name the pad stick they follow ("axis")
HERO = ("skill", "move")            # go by where the hero stands: (x2, y2)
MACRO_ID_RE = re.compile(r"[0-9a-f]{12}")   # macrostore's ids (it imports this module)
MAX_CONTROLS = 64
PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+")

# evdev codes by name (linux/input-event-codes.h): what the keyboard, the mouse and pads send
_LETTERS = {"Q": 16, "W": 17, "E": 18, "R": 19, "T": 20, "Y": 21, "U": 22, "I": 23, "O": 24, "P": 25,
            "A": 30, "S": 31, "D": 32, "F": 33, "G": 34, "H": 35, "J": 36, "K": 37, "L": 38,
            "Z": 44, "X": 45, "C": 46, "V": 47, "B": 48, "N": 49, "M": 50}
CODES = {"KEY_" + k: v for k, v in _LETTERS.items()}
CODES.update({"KEY_{}".format(n): 1 + n for n in range(1, 10)})
CODES.update({"KEY_F{}".format(n): 58 + n for n in range(1, 11)})
CODES.update({
    "KEY_0": 11, "KEY_ESC": 1, "KEY_MINUS": 12, "KEY_EQUAL": 13, "KEY_BACKSPACE": 14, "KEY_TAB": 15,
    "KEY_LEFTBRACE": 26, "KEY_RIGHTBRACE": 27, "KEY_ENTER": 28, "KEY_LEFTCTRL": 29, "KEY_SEMICOLON": 39,
    "KEY_APOSTROPHE": 40, "KEY_GRAVE": 41, "KEY_LEFTSHIFT": 42, "KEY_BACKSLASH": 43, "KEY_COMMA": 51,
    "KEY_DOT": 52, "KEY_SLASH": 53, "KEY_RIGHTSHIFT": 54, "KEY_LEFTALT": 56, "KEY_SPACE": 57,
    "KEY_CAPSLOCK": 58, "KEY_F11": 87, "KEY_F12": 88, "KEY_RIGHTCTRL": 97, "KEY_RIGHTALT": 100,
    "KEY_HOME": 102, "KEY_UP": 103, "KEY_PAGEUP": 104, "KEY_LEFT": 105, "KEY_RIGHT": 106,
    "KEY_END": 107, "KEY_DOWN": 108, "KEY_PAGEDOWN": 109, "KEY_INSERT": 110, "KEY_DELETE": 111,
    "BTN_LEFT": 0x110, "BTN_RIGHT": 0x111, "BTN_MIDDLE": 0x112, "BTN_SIDE": 0x113, "BTN_EXTRA": 0x114,
    # pads (gamepad.py)
    "BTN_SOUTH": 0x130, "BTN_EAST": 0x131, "BTN_NORTH": 0x133, "BTN_WEST": 0x134,
    "BTN_TL": 0x136, "BTN_TR": 0x137, "BTN_TL2": 0x138, "BTN_TR2": 0x139, "BTN_SELECT": 0x13a,
    "BTN_START": 0x13b, "BTN_MODE": 0x13c, "BTN_THUMBL": 0x13d, "BTN_THUMBR": 0x13e,
    "BTN_DPAD_UP": 0x220, "BTN_DPAD_DOWN": 0x221, "BTN_DPAD_LEFT": 0x222, "BTN_DPAD_RIGHT": 0x223,
    # a pad's sticks, as the axes a stick or aim control can follow
    "ABS_LEFT_STICK": 0x10000, "ABS_RIGHT_STICK": 0x10003,
})
NAMES = {v: k for k, v in CODES.items()}
MOUSE_BUTTONS = frozenset(range(0x110, 0x118))
PAD_BUTTONS = frozenset(v for v in CODES.values() if 0x130 <= v < 0x10000)
AXES = (CODES["ABS_LEFT_STICK"], CODES["ABS_RIGHT_STICK"])
TOGGLE_KEY = CODES["KEY_F12"]       # switches the controls off and on (for typing)

# Short labels drawn on the picture
_LABELS = {"KEY_SPACE": "Space", "KEY_ENTER": "Enter", "KEY_TAB": "Tab", "KEY_ESC": "Esc",
           "KEY_LEFTSHIFT": "Shift", "KEY_RIGHTSHIFT": "RShift", "KEY_LEFTCTRL": "Ctrl",
           "KEY_RIGHTCTRL": "RCtrl", "KEY_LEFTALT": "Alt", "KEY_RIGHTALT": "AltGr",
           "KEY_CAPSLOCK": "Caps", "KEY_BACKSPACE": "Bksp", "KEY_GRAVE": "`", "KEY_MINUS": "-",
           "KEY_EQUAL": "=", "KEY_LEFTBRACE": "[", "KEY_RIGHTBRACE": "]", "KEY_SEMICOLON": ";",
           "KEY_APOSTROPHE": "'", "KEY_BACKSLASH": "\\", "KEY_COMMA": ",", "KEY_DOT": ".",
           "KEY_SLASH": "/", "KEY_UP": "↑", "KEY_DOWN": "↓", "KEY_LEFT": "←", "KEY_RIGHT": "→",
           "KEY_PAGEUP": "PgUp", "KEY_PAGEDOWN": "PgDn", "KEY_DELETE": "Del", "KEY_INSERT": "Ins",
           "BTN_LEFT": "LMB", "BTN_RIGHT": "RMB", "BTN_MIDDLE": "MMB", "BTN_SIDE": "M4",
           "BTN_EXTRA": "M5", "BTN_SOUTH": "A", "BTN_EAST": "B", "BTN_NORTH": "Y", "BTN_WEST": "X",
           "BTN_TL": "LB", "BTN_TR": "RB", "BTN_TL2": "LT", "BTN_TR2": "RT", "BTN_SELECT": "Back",
           "BTN_START": "Start", "BTN_MODE": "Guide", "BTN_THUMBL": "LS", "BTN_THUMBR": "RS",
           "BTN_DPAD_UP": "D↑", "BTN_DPAD_DOWN": "D↓", "BTN_DPAD_LEFT": "D←", "BTN_DPAD_RIGHT": "D→",
           "ABS_LEFT_STICK": "L stick", "ABS_RIGHT_STICK": "R stick"}


def label(code: Optional[int]) -> str:
    """A key's short name, as the hints on the picture show it."""
    if code is None:
        return "?"
    name = NAMES.get(code)
    if name is None:
        return "#{}".format(code)
    return _LABELS.get(name) or name.split("_", 1)[1]


@dataclass
class Control:
    type: str
    x: float
    y: float
    key: Optional[int] = None           # all but stick; walk: its run key
    keys: list = field(default_factory=list)    # stick, walk: up, left, down, right (None for unbound)
    r: float = 0.1                      # stick, aim, walk, skill, move: radius, as a share of the shorter side
    mode: str = "hold"                  # aim, macro, move: hold | toggle; skill: hold | quick
    sens: float = 1.0                   # aim: mouse sensitivity
    x2: float = 0.5                     # swipe: where it ends; HERO: where the hero stands
    y2: float = 0.5
    ms: int = 120                       # swipe: how long it takes
    rate: float = 10.0                  # repeat: taps a second
    axis: Optional[int] = None          # FOLLOWS: the pad stick it follows (AXES); None: the usual one
    reach: float = 0.3                  # skill: how far from the hero the pointer is at the finger's full reach
    macro: str = ""                     # macro: the id of the macro it plays ("" until one is picked)

    def bound(self) -> list:
        """Every input code the control answers to."""
        return [k for k in ([self.key] + list(self.keys)) if k is not None]

    def to_json(self) -> dict:
        d = {"type": self.type, "x": round(self.x, 4), "y": round(self.y, 4)}
        if self.type in KEYED:
            d["keys"] = [NAMES.get(k) if k is not None else None for k in self.keys]
            d["r"] = round(self.r, 4)
            if self.type == "walk":
                d["run"] = NAMES.get(self.key) if self.key is not None else None
        else:
            d["key"] = NAMES.get(self.key) if self.key is not None else None
        if self.type in FOLLOWS and self.axis is not None:
            d["axis"] = NAMES[self.axis]
        if self.type == "aim":
            d.update(mode=self.mode, r=round(self.r, 4), sens=self.sens)
        elif self.type == "swipe":
            d.update(x2=round(self.x2, 4), y2=round(self.y2, 4), ms=self.ms)
        elif self.type == "repeat":
            d["rate"] = self.rate
        elif self.type == "macro":
            d.update(macro=self.macro or None, mode=self.mode)
        elif self.type == "skill":
            d.update(mode=self.mode, r=round(self.r, 4), x2=round(self.x2, 4), y2=round(self.y2, 4),
                     reach=round(self.reach, 4))
        elif self.type == "move":
            d.update(mode=self.mode, r=round(self.r, 4), x2=round(self.x2, 4), y2=round(self.y2, 4))
        return d


class ProfileError(ValueError):
    pass


def _fraction(d: dict, k: str, default: float = 0.5) -> float:
    v = d.get(k, default)
    if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 <= v <= 1:
        raise ProfileError("{} must be a number from 0 to 1".format(k))
    return float(v)


def _code(v) -> Optional[int]:
    if v is None:
        return None
    if not isinstance(v, str) or v not in CODES:
        raise ProfileError("unknown key {!r}".format(v))
    return CODES[v]


def control_from_json(d: dict) -> Control:
    if not isinstance(d, dict) or d.get("type") not in TYPES:
        raise ProfileError("a control needs a type: " + ", ".join(TYPES))
    c = Control(d["type"], _fraction(d, "x"), _fraction(d, "y"))
    if c.type in KEYED:
        keys = d.get("keys", [])
        if not isinstance(keys, list) or len(keys) != 4:
            raise ProfileError("a {} needs four keys: up, left, down, right".format(c.type))
        c.keys = [_code(k) for k in keys]
        c.r = _fraction(d, "r", 0.12 if c.type == "stick" else 0.06)
        if c.type == "walk":
            c.key = _code(d.get("run"))
    else:
        c.key = _code(d.get("key"))
    if c.type in FOLLOWS and d.get("axis") is not None:
        c.axis = _code(d["axis"])
        if c.axis not in AXES:
            raise ProfileError("axis is ABS_LEFT_STICK or ABS_RIGHT_STICK")
    if c.type == "aim":
        c.mode = d.get("mode", "hold")
        if c.mode not in AIM_MODES:
            raise ProfileError("aim mode is hold or toggle")
        c.r = _fraction(d, "r", 0.25)
        sens = d.get("sens", 1.0)
        if not isinstance(sens, (int, float)) or not 0.05 <= sens <= 20:
            raise ProfileError("sens must be from 0.05 to 20")
        c.sens = float(sens)
    elif c.type == "swipe":
        c.x2, c.y2 = _fraction(d, "x2"), _fraction(d, "y2")
        ms = d.get("ms", 120)
        if not isinstance(ms, int) or not 16 <= ms <= 5000:
            raise ProfileError("ms must be a whole number from 16 to 5000")
        c.ms = ms
    elif c.type == "repeat":
        rate = d.get("rate", 10)
        if not isinstance(rate, (int, float)) or not 1 <= rate <= 30:
            raise ProfileError("rate must be from 1 to 30 taps a second")
        c.rate = float(rate)
    elif c.type == "macro":
        c.mode = d.get("mode", "toggle")
        if c.mode not in AIM_MODES:
            raise ProfileError("macro mode is hold or toggle")
        macro = d.get("macro") or ""
        if not isinstance(macro, str) or (macro and not MACRO_ID_RE.fullmatch(macro)):
            raise ProfileError("macro is a macro's id (see `palemu macros list`)")
        c.macro = macro
    elif c.type == "skill":
        c.mode = d.get("mode", "hold")
        if c.mode not in SKILL_MODES:
            raise ProfileError("skill mode is hold or quick")
        c.r = _fraction(d, "r", 0.1)
        c.x2, c.y2 = _fraction(d, "x2"), _fraction(d, "y2")
        c.reach = _fraction(d, "reach", 0.3)
        if c.reach < 0.02:
            raise ProfileError("reach must be from 0.02 to 1")
    elif c.type == "move":
        c.mode = d.get("mode", "hold")
        if c.mode not in AIM_MODES:
            raise ProfileError("move mode is hold or toggle")
        c.r = _fraction(d, "r", 0.1)
        c.x2, c.y2 = _fraction(d, "x2"), _fraction(d, "y2")
    return c


def parse(text: str) -> list:
    """The controls in a profile's JSON text."""
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise ProfileError("not JSON: {}".format(e)) from None
    if not isinstance(doc, dict) or doc.get("version") != PROFILE_VERSION:
        raise ProfileError("not a version {} controls profile".format(PROFILE_VERSION))
    items = doc.get("controls", [])
    if not isinstance(items, list) or len(items) > MAX_CONTROLS:
        raise ProfileError("controls must be a list of at most {}".format(MAX_CONTROLS))
    return [control_from_json(d) for d in items]


def dumps(controls: list) -> str:
    return json.dumps({"version": PROFILE_VERSION, "controls": [c.to_json() for c in controls]}, indent=2) + "\n"


# -- the user's files -------------------------------------------------------------------------

def profiles_dir() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "palemu", "controls")


def valid_package(name) -> bool:
    """An Android package name (com.example.game). Names may come from the guest, which may be
    compromised: anything else could break out of a file name or a desktop entry's Exec= line."""
    return isinstance(name, str) and 0 < len(name) <= 255 and bool(PACKAGE_RE.fullmatch(name))


def valid_name(name: str) -> bool:
    """A package name (com.example.game) or "default": nothing that could leave the directory."""
    return name == DEFAULT_PROFILE or valid_package(name)


def profile_path(name: str) -> str:
    if not valid_name(name):
        raise ProfileError("not a package name: {!r}".format(name))
    return os.path.join(profiles_dir(), name + ".json")


def load(name: str) -> Optional[list]:
    """A profile's controls, or None if it has none. A broken file raises ProfileError."""
    try:
        with open(profile_path(name), encoding="utf-8") as f:
            return parse(f.read(1 << 20))
    except FileNotFoundError:
        return None


def load_for(app: str) -> tuple:
    """(profile name, controls) for an app: its own profile, else the default one, else none."""
    for name in ([app] if app and valid_name(app) else []) + [DEFAULT_PROFILE]:
        try:
            controls = load(name)
        except (ProfileError, OSError):
            controls = None
        if controls is not None:
            return name, controls
    return (app if app and valid_name(app) else DEFAULT_PROFILE), []


def save(name: str, controls: list) -> str:
    """Write a profile, atomically. Returns its path."""
    path = profile_path(name)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(dumps(controls))
    os.replace(tmp, path)
    return path


def names() -> list:
    """The profiles there are."""
    try:
        files = os.listdir(profiles_dir())
    except OSError:
        return []
    return sorted(f[:-5] for f in files if f.endswith(".json") and valid_name(f[:-5]))
