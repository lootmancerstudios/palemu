# SPDX-License-Identifier: GPL-3.0-or-later
"""Macros: what was done on a device, recorded to be done again.

A macro is the touches and keys that reached Android (session/proxy/sync.py captures them), each
at its time from the start, with a name and how to play it. Each is a plain text file of the
user's, ~/.config/palemu/macros/<id>.macro, made to be read and changed in any text editor for
exact timings (the Macros window opens it in one):

    name      Daily rewards
    app       com.example.game
    repeat    1            # how many times; 0 = until stopped
    pause     1.0          # seconds between runs
    speed     1.0          # 0.5 to 8
    shortcut  F1           # F1 to F10, or none

    0.000   down  p  50.00%  80.00%
    0.090   up    p
    +0.300  key   A  down
    +0.080  key   A  up
    2.000   tap   25%  40%
    3.000   swipe 50% 80%  50% 20%  0.3

Steps start with their time in seconds from the start, or from the step before with a "+".
Positions are percentages of the picture as shown, from its top-left, so a macro plays on any
device. A finger is any short name (p for the mouse, f8 and the like for the game controls, t0 for
a touchscreen): down, move and up follow one finger. tap, swipe and press are shorthands, written
out into the steps above when the file is read.
"""
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Optional

from . import controlmap as cm
from . import files

EXT = ".macro"
MAX_EVENTS = 20000
MAX_MS = 30 * 60 * 1000                 # half an hour
MAX_NAME = 80
SHORTCUTS = tuple(cm.CODES["KEY_F{}".format(n)] for n in range(1, 11))   # F1-F10
SPEEDS = (0.5, 8.0)
MAX_REPEAT = 9999
MAX_PAUSE_MS = 10 * 60 * 1000
ID_RE = cm.MACRO_ID_RE              # a macro's id; controlmap checks a control's with it
FINGER_RE = re.compile(r"[a-z][a-z0-9]{0,7}")
READ_MAX = 4 << 20
TAP_HOLD_S = 0.05                       # a tap's finger, and a press's key, stay down this long
SWIPE_S = 0.25
SWIPE_STEP_MS = 16                      # a swipe moves once per frame
SHORTHAND_FINGER = "h"
CREATED_FORMAT = "%Y-%m-%d %H:%M:%S"
SETTING_RE = re.compile(r"(?P<start>\s*(?P<key>[A-Za-z]\w*))(?P<gap>\s*)(?P<rest>.*)")     # "repeat  3   # a note"


@dataclass
class Macro:
    events: list = field(default_factory=list)   # [(ms, [words])]: words as capture_* writes them
    id: str = ""
    name: str = ""
    app: Optional[str] = None
    created: str = ""
    shortcut: Optional[int] = None
    repeat: int = 1                              # 0: until stopped
    pause_ms: int = 1000
    speed: float = 1.0
    error: str = ""                              # a file that can't be read: why (the rest is empty)

    def length_ms(self) -> int:
        return self.events[-1][0] if self.events else 0


class MacroError(ValueError):
    pass


def new_id() -> str:
    return secrets.token_hex(6)


def default_name(t: Optional[float] = None) -> str:
    """A new macro's name: when it was made."""
    return time.strftime("%d %b %H:%M", time.localtime(t))


def valid_name(name) -> bool:
    return isinstance(name, str) and 0 < len(name.strip()) <= MAX_NAME and name.isprintable()


# -- keys by name ----------------------------------------------------------------------------

def key_name(code: int) -> str:
    """A key as the file writes it: A, SPACE, F3; a key without a name by its number."""
    name = cm.NAMES.get(code)
    return name[4:] if name and name.startswith("KEY_") else name or str(code)


def key_code(word: str) -> Optional[int]:
    w = word.upper()
    code = cm.CODES.get(w) or cm.CODES.get("KEY_" + w)
    if code is None and word.isdigit():
        code = int(word)
    return code if code is not None and 0 < code < 0x300 else None


# -- reading ---------------------------------------------------------------------------------

def _seconds(word: str, what: str, lo: float, hi: float) -> float:
    try:
        v = float(word)
    except ValueError:
        raise MacroError("{} must be a number of seconds, not {!r}".format(what, word)) from None
    if not lo <= v <= hi:
        raise MacroError("{} must be from {:g} to {:g}".format(what, lo, hi))
    return v


def _percent(word: str) -> str:
    """A position: a percentage of the picture, as the fraction the steps hold."""
    try:
        v = float(word[:-1] if word.endswith("%") else word)
    except ValueError:
        raise MacroError("a position is a percentage like 42.5%, not {!r}".format(word)) from None
    if not 0 <= v <= 100:
        raise MacroError("a position is from 0% to 100%, not {!r}".format(word))
    return "{:.5f}".format(v / 100)


def _finger(word: str) -> str:
    if not FINGER_RE.fullmatch(word):
        raise MacroError("a finger's name is a letter and up to 7 more letters or digits, not {!r}".format(word))
    return word


def _header(m: Macro, key: str, value: str) -> None:
    if key == "name":
        if not valid_name(value):
            raise MacroError("a name is 1 to {} printable characters".format(MAX_NAME))
        m.name = value.strip()
        return
    value = value.split("#", 1)[0].strip()
    if key == "app":
        m.app = None if value in ("", "any") else value
        if m.app and not cm.valid_name(m.app):
            raise MacroError("app is a package name like com.example.game, or any")
    elif key == "created":
        m.created = value
    elif key == "repeat":
        if not value.isdigit() or int(value) > MAX_REPEAT:
            raise MacroError("repeat is a whole number from 0 (until stopped) to {}".format(MAX_REPEAT))
        m.repeat = int(value)
    elif key == "pause":
        m.pause_ms = int(round(_seconds(value, "pause", 0, MAX_PAUSE_MS / 1000) * 1000))
    elif key == "speed":
        m.speed = _seconds(value, "speed", *SPEEDS)
    elif key == "shortcut":
        code = None if value.lower() == "none" else key_code(value)
        if value.lower() != "none" and code not in SHORTCUTS:
            raise MacroError("shortcut is F1 to F10, or none")
        m.shortcut = code
    else:
        raise MacroError("unknown setting {!r} (name, app, created, repeat, pause, speed, shortcut)".format(key))


def _step(t: int, op: str, args: list) -> list:
    """The events one step line stands for: [(ms, words)]."""
    def want(n_min, n_max, usage):
        if not n_min <= len(args) <= n_max:
            raise MacroError("{} takes: {}".format(op, usage))
    if op in ("down", "move"):
        want(3, 3, "<finger> <x>% <y>%")
        return [(t, [op, _finger(args[0]), _percent(args[1]), _percent(args[2])])]
    if op == "up":
        want(1, 1, "<finger>")
        return [(t, ["up", _finger(args[0])])]
    if op == "key":
        want(2, 2, "<key> down|up")
        code = key_code(args[0])
        if code is None or args[1] not in ("down", "up"):
            raise MacroError("key takes a key name (A, SPACE, F3...) and down or up")
        return [(t, ["key", str(code), "1" if args[1] == "down" else "0"])]
    if op == "press":
        want(1, 2, "<key> [seconds held]")
        code = key_code(args[0])
        if code is None:
            raise MacroError("unknown key {!r}".format(args[0]))
        hold = int(_seconds(args[1], "a press", 0, 60) * 1000) if len(args) > 1 else int(TAP_HOLD_S * 1000)
        return [(t, ["key", str(code), "1"]), (t + hold, ["key", str(code), "0"])]
    if op == "tap":
        want(2, 3, "<x>% <y>% [seconds held]")
        hold = int(_seconds(args[2], "a tap", 0, 60) * 1000) if len(args) > 2 else int(TAP_HOLD_S * 1000)
        return [(t, ["down", SHORTHAND_FINGER, _percent(args[0]), _percent(args[1])]),
                (t + hold, ["up", SHORTHAND_FINGER])]
    if op == "swipe":
        want(4, 5, "<x1>% <y1>% <x2>% <y2>% [seconds]")
        x1, y1, x2, y2 = (float(_percent(a)) for a in args[:4])
        span = int(_seconds(args[4], "a swipe", 0.016, 60) * 1000) if len(args) > 4 else int(SWIPE_S * 1000)
        out = [(t, ["down", SHORTHAND_FINGER, "{:.5f}".format(x1), "{:.5f}".format(y1)])]
        for ms in range(SWIPE_STEP_MS, span + SWIPE_STEP_MS, SWIPE_STEP_MS):
            k = min(1.0, ms / span)
            out.append((t + min(ms, span), ["move", SHORTHAND_FINGER, "{:.5f}".format(x1 + (x2 - x1) * k),
                                            "{:.5f}".format(y1 + (y2 - y1) * k)]))
        return out + [(t + span, ["up", SHORTHAND_FINGER])]
    raise MacroError("unknown step {!r} (down, move, up, key, tap, swipe, press)".format(op))


def parse(text: str, mid: str = "") -> Macro:
    """A macro from its file's text. MacroError says what is wrong, and on which line."""
    m = Macro(id=mid)
    events, last = [], 0
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            first, _, rest = line.partition(" ")
            if not (first[0].isdigit() or first[0] in "+."):
                if events:
                    raise MacroError("settings go before the steps")
                _header(m, first.lower(), rest.strip())
                continue
            words = line.split("#", 1)[0].split()
            rel = words[0].startswith("+")
            t = int(round(_seconds(words[0].lstrip("+"), "a step's time", 0, MAX_MS / 1000) * 1000))
            t = last + t if rel else t
            if t < last:
                raise MacroError("its time comes before the step above's")
            last = t
            if len(words) < 2:
                raise MacroError("a step is a time and what to do")
            events += _step(t, words[1].lower(), words[2:])
            if len(events) > MAX_EVENTS or last > MAX_MS:
                raise MacroError("a macro holds at most {} steps and half an hour".format(MAX_EVENTS))
        except MacroError as e:
            raise MacroError("line {}: {}".format(n, e)) from None
    if not m.name:
        m.name = default_name()
    m.events = sorted(events, key=lambda e: e[0])        # shorthands can reach past later steps
    return m


# -- writing ---------------------------------------------------------------------------------

HEADER = """\
# Palemu macro. Change it in any text editor and save: it plays as written next time.
# Lines starting with # are notes. Each step is a time in seconds from the start (or from the
# step before, with a +) and what to do; positions are % of the screen as you see it, from its
# top-left corner:
#   down <finger> <x>% <y>%      move <finger> <x>% <y>%      up <finger>
#   key <key> down|up            press <key> [seconds held]
#   tap <x>% <y>% [seconds held] swipe <x1>% <y1>% <x2>% <y2>% [seconds]
"""


def _pct(fraction: str) -> str:
    return "{:.3f}%".format(float(fraction) * 100)


def dumps(m: Macro) -> str:
    lines = [HEADER,
             "name      {}".format(m.name),
             "app       {}".format(m.app or "any"),
             "created   {}".format(m.created or time.strftime(CREATED_FORMAT)),
             "repeat    {:<12} # how many times; 0 = until stopped".format(m.repeat),
             "pause     {:<12g} # seconds between runs".format(m.pause_ms / 1000),
             "speed     {:<12g} # 0.5 to 8".format(m.speed),
             "shortcut  {:<12} # F1 to F10, or none".format(key_name(m.shortcut) if m.shortcut else "none"),
             ""]
    for t, w in m.events:
        when = "{:.3f}".format(t / 1000)
        if w[0] in ("down", "move"):
            lines.append("{:<9} {:<5} {:<4} {:>9} {:>9}".format(when, w[0], w[1], _pct(w[2]), _pct(w[3])))
        elif w[0] == "up":
            lines.append("{:<9} up    {}".format(when, w[1]))
        else:
            lines.append("{:<9} key   {:<4} {}".format(when, key_name(int(w[1])), "down" if w[2] == "1" else "up"))
    return "\n".join(lines) + "\n"


def _settings(m: Macro) -> dict:
    """The settings lines' values, as dumps() writes them."""
    return {"name": m.name, "app": m.app or "any", "created": m.created, "repeat": str(m.repeat),
            "pause": "{:g}".format(m.pause_ms / 1000), "speed": "{:g}".format(m.speed),
            "shortcut": key_name(m.shortcut) if m.shortcut else "none"}


def edited(text: str, m: Macro) -> str:
    """text, a macro's file that can be read, with its settings as m has them. Only the lines of
    those that differ change: the user's notes and how they wrote the steps stay."""
    old, new = _settings(parse(text)), _settings(m)
    changed = {k: v for k, v in new.items() if v != old[k]}
    lines, after, step, written = text.splitlines(), None, None, set()
    for n, line in enumerate(lines):
        found = SETTING_RE.fullmatch(line)
        if not found:
            if step is None and line.strip() and not line.lstrip().startswith("#"):
                step = n
            continue
        after = n + 1
        key = found["key"].lower()
        if key not in changed:
            continue
        written.add(key)
        value, note = found["rest"], ""
        if key != "name" and "#" in value:          # a name may hold a #
            note = value[value.index("#"):]
            value = value[:-len(note)]
        # as wide as before, so the notes stay in line
        lines[n] = (found["start"] + (found["gap"] or " ") + changed[key].ljust(len(value) - 1) + " " + note).rstrip()
    for key in [k for k in changed if k not in written]:    # without a line yet: after the other settings
        at = after if after is not None else step if step is not None else len(lines)
        lines.insert(at, "{:<9} {}".format(key, changed[key]))
        after = at + 1
    return "\n".join(lines) + "\n"


# -- the user's files -------------------------------------------------------------------------

def macros_dir() -> str:
    return os.path.join(os.path.dirname(cm.profiles_dir()), "macros")


def path_for(mid: str) -> str:
    if not isinstance(mid, str) or not ID_RE.fullmatch(mid):
        raise MacroError("not a macro id: {!r}".format(mid))
    return os.path.join(macros_dir(), mid + EXT)


def read(mid: str) -> Macro:
    """A macro's file, read; one that can't be is a Macro with its error and no steps."""
    path = path_for(mid)
    try:
        with open(path, encoding="utf-8") as f:
            m = parse(f.read(READ_MAX), mid)
    except (OSError, UnicodeDecodeError, MacroError) as e:
        m = Macro(id=mid, name=mid, error=str(e))
    if not m.created:
        try:
            m.created = time.strftime(CREATED_FORMAT, time.localtime(os.stat(path).st_mtime))
        except OSError:
            pass
    return m


def load(mid: str) -> Optional[Macro]:
    """A macro that can be played, or None."""
    m = read(mid)
    return None if m.error else m


def list_all() -> list:
    """Every macro, broken ones too, newest first."""
    try:
        entries = os.listdir(macros_dir())
    except OSError:
        return []
    out = [read(f[:-len(EXT)]) for f in entries if f.endswith(EXT) and ID_RE.fullmatch(f[:-len(EXT)])]
    return sorted(out, key=lambda m: m.created, reverse=True)


def file_text(mid: str) -> str:
    """A macro's file as the user wrote it."""
    with open(path_for(mid), encoding="utf-8") as f:
        return f.read(READ_MAX)


def save(m: Macro, text: Optional[str] = None) -> str:
    """Write a macro (given an id if it has none), atomically; its shortcut leaves any other.
    text: the file it was read from, whose steps and notes stay as they are written."""
    if not m.id:
        m.id = new_id()
    if not valid_name(m.name):
        raise MacroError("a name is 1 to {} printable characters".format(MAX_NAME))
    if not m.created:
        m.created = time.strftime(CREATED_FORMAT)
    path = path_for(m.id)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if m.shortcut:
        for other in list_all():
            if other.id != m.id and other.shortcut == m.shortcut:
                other.shortcut = None
                _write(path_for(other.id), other, file_text(other.id))
    _write(path, m, text)
    return path


def _write(path: str, m: Macro, text: Optional[str] = None) -> None:
    files.write_atomic(path, (dumps(m) if text is None else edited(text, m)).encode("utf-8"), 0o600)


def update(mid: str, **changes) -> Macro:
    """Change a macro's name or how it plays (keys of Macro), keeping the rest of its file."""
    m = load(mid)
    if m is None:
        raise MacroError("no macro {} that can be read".format(mid))
    for k, v in changes.items():
        if k not in ("name", "shortcut", "repeat", "pause_ms", "speed"):
            raise MacroError("can't change " + k)
        setattr(m, k, v)
    if m.shortcut is not None and m.shortcut not in SHORTCUTS:
        raise MacroError("a shortcut is one of F1 to F10")
    if not (0 <= m.repeat <= MAX_REPEAT and 0 <= m.pause_ms <= MAX_PAUSE_MS and SPEEDS[0] <= m.speed <= SPEEDS[1]):
        raise MacroError("repeat, pause or speed out of range")
    save(m, file_text(mid))
    return m


def delete(mid: str) -> bool:
    try:
        os.unlink(path_for(mid))
        return True
    except FileNotFoundError:
        return False


def find(ref: str) -> Optional[Macro]:
    """A macro by id, or by name if just one has it."""
    if ID_RE.fullmatch(ref or ""):
        return load(ref)
    named = [m for m in list_all() if m.name == ref and not m.error]
    return named[0] if len(named) == 1 else None


def dir_stamp() -> float:
    """When the macros folder last changed: shortcuts are read again after it does."""
    try:
        return os.stat(macros_dir()).st_mtime
    except OSError:
        return 0.0
