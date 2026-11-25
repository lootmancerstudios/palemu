# SPDX-License-Identifier: GPL-3.0-or-later
"""Macros: what was done on a device, recorded to be done again.

A macro is the touches and keys that reached Android (session/proxy/sync.py captures them), each
at its time from the start, with a name and how to play it. Each is a file of the user's,
~/.config/palemu/macros/<id>.json:

    {"version": 1, "name": "25 Nov 10:42", "app": "com.example.game", "created": "2026-11-25T10:42:07",
     "shortcut": "KEY_F3", "repeat": 1, "pause_ms": 1000, "speed": 1.0,
     "events": [[0, "down", "f8", 0.5, 0.8], [90, "up", "f8"], [400, "key", 30, 1], [480, "key", 30, 0]]}

repeat 0 plays it until stopped. Positions are fractions of the picture as shown, as in the controls'
profiles, so a macro plays on any device. The device's Macros window (gui/macros.py) and
`palemu macros` list and change them; a window's proxy records and plays them.
"""
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Optional

from . import controlmap as cm

VERSION = 1
MAX_EVENTS = 20000
MAX_MS = 30 * 60 * 1000                 # half an hour
MAX_NAME = 80
SHORTCUTS = tuple(cm.CODES["KEY_F{}".format(n)] for n in range(1, 11))   # F1-F10
SPEEDS = (0.5, 3.0)
MAX_REPEAT = 9999
MAX_PAUSE_MS = 10 * 60 * 1000
ID_RE = re.compile(r"[0-9a-f]{12}")
SLOT_RE = re.compile(r"[a-z][a-z0-9]{0,7}")
READ_MAX = 8 << 20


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


# -- events -----------------------------------------------------------------------------------

def _event(e) -> tuple:
    if not isinstance(e, list) or len(e) < 2 or not isinstance(e[0], int) or not 0 <= e[0] <= MAX_MS:
        raise MacroError("an event is [ms, op, ...]")
    op, rest = e[1], e[2:]
    if op in ("down", "move") and len(rest) == 3 and isinstance(rest[0], str) and SLOT_RE.fullmatch(rest[0]) \
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1 for v in rest[1:]):
        return e[0], [op, rest[0], "{:.5f}".format(rest[1]), "{:.5f}".format(rest[2])]
    if op == "up" and len(rest) == 1 and isinstance(rest[0], str) and SLOT_RE.fullmatch(rest[0]):
        return e[0], [op, rest[0]]
    if op == "key" and len(rest) == 2 and isinstance(rest[0], int) and 0 < rest[0] < 0x300 and rest[1] in (0, 1):
        return e[0], [op, str(rest[0]), str(rest[1])]
    raise MacroError("unknown event {!r}".format(e[:2]))


def _json_event(ms: int, words: list) -> list:
    op = words[0]
    if op in ("down", "move"):
        return [ms, op, words[1], float(words[2]), float(words[3])]
    if op == "up":
        return [ms, op, words[1]]
    return [ms, op, int(words[1]), int(words[2])]


# -- one macro's file -------------------------------------------------------------------------

def _number(doc: dict, key: str, kind, lo, hi, default):
    v = doc.get(key, default)
    if not isinstance(v, kind) or isinstance(v, bool) or not lo <= v <= hi:
        raise MacroError("{} must be from {} to {}".format(key, lo, hi))
    return v


def parse(text: str, mid: str = "", events: bool = True) -> Macro:
    """A macro from its file's JSON; with events=False, all but its events (for lists)."""
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise MacroError("not JSON: {}".format(e)) from None
    if not isinstance(doc, dict) or doc.get("version") != VERSION:
        raise MacroError("not a version {} macro".format(VERSION))
    m = Macro(id=mid)
    m.name = doc.get("name") if valid_name(doc.get("name")) else default_name()
    app = doc.get("app")
    m.app = app if isinstance(app, str) and cm.valid_name(app) else None
    m.created = doc.get("created") if isinstance(doc.get("created"), str) else ""
    sc = doc.get("shortcut")
    m.shortcut = cm.CODES.get(sc) if isinstance(sc, str) and cm.CODES.get(sc) in SHORTCUTS else None
    m.repeat = _number(doc, "repeat", int, 0, MAX_REPEAT, 1)
    m.pause_ms = _number(doc, "pause_ms", int, 0, MAX_PAUSE_MS, 1000)
    m.speed = float(_number(doc, "speed", (int, float), *SPEEDS, 1.0))
    raw = doc.get("events", [])
    if not isinstance(raw, list) or len(raw) > MAX_EVENTS:
        raise MacroError("a macro holds at most {} events".format(MAX_EVENTS))
    if events:
        m.events = [_event(e) for e in raw]
        if any(b[0] < a[0] for a, b in zip(m.events, m.events[1:])):
            raise MacroError("events must be in time order")
    else:
        m.events = [(raw[-1][0], ["end"])] if raw and isinstance(raw[-1], list) and raw[-1] \
            and isinstance(raw[-1][0], int) else []
    return m


def dumps(m: Macro) -> str:
    return json.dumps({
        "version": VERSION, "name": m.name, "app": m.app, "created": m.created,
        "shortcut": cm.NAMES.get(m.shortcut) if m.shortcut else None, "repeat": m.repeat,
        "pause_ms": m.pause_ms, "speed": m.speed,
        "events": [_json_event(t, w) for t, w in m.events]}, separators=(",", ":")) + "\n"


# -- the user's files -------------------------------------------------------------------------

def macros_dir() -> str:
    return os.path.join(os.path.dirname(cm.profiles_dir()), "macros")


def path_for(mid: str) -> str:
    if not isinstance(mid, str) or not ID_RE.fullmatch(mid):
        raise MacroError("not a macro id: {!r}".format(mid))
    return os.path.join(macros_dir(), mid + ".json")


def load(mid: str, events: bool = True) -> Optional[Macro]:
    """A macro, or None if there is none by that id or its file is broken."""
    try:
        with open(path_for(mid), encoding="utf-8") as f:
            return parse(f.read(READ_MAX), mid, events)
    except (OSError, MacroError):
        return None


def list_all() -> list:
    """Every macro, newest first, without their events (each one's length is kept)."""
    try:
        files = os.listdir(macros_dir())
    except OSError:
        return []
    out = [m for m in (load(f[:-5], events=False) for f in files
                       if f.endswith(".json") and ID_RE.fullmatch(f[:-5])) if m]
    return sorted(out, key=lambda m: m.created, reverse=True)


def save(m: Macro) -> str:
    """Write a macro (given an id if it has none), atomically; its shortcut leaves any other."""
    if not m.id:
        m.id = new_id()
    if not valid_name(m.name):
        raise MacroError("a name is 1 to {} printable characters".format(MAX_NAME))
    path = path_for(m.id)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if m.shortcut:
        for other in list_all():
            if other.id != m.id and other.shortcut == m.shortcut:
                full = load(other.id)
                if full:
                    full.shortcut = None
                    _write(path_for(full.id), full)
    _write(path, m)
    return path


def _write(path: str, m: Macro) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(dumps(m))
    os.replace(tmp, path)


def update(mid: str, **changes) -> Macro:
    """Change a macro's name or how it plays (keys of Macro), keeping its events."""
    m = load(mid)
    if m is None:
        raise MacroError("no macro " + mid)
    for k, v in changes.items():
        if k not in ("name", "shortcut", "repeat", "pause_ms", "speed"):
            raise MacroError("can't change " + k)
        setattr(m, k, v)
    if m.shortcut is not None and m.shortcut not in SHORTCUTS:
        raise MacroError("a shortcut is one of F1 to F10")
    if not (0 <= m.repeat <= MAX_REPEAT and 0 <= m.pause_ms <= MAX_PAUSE_MS and SPEEDS[0] <= m.speed <= SPEEDS[1]):
        raise MacroError("repeat, pause or speed out of range")
    save(m)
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
    named = [m for m in list_all() if m.name == ref]
    return load(named[0].id) if len(named) == 1 else None


def dir_stamp() -> float:
    """When the macros folder last changed: shortcuts are read again after it does."""
    try:
        return os.stat(macros_dir()).st_mtime
    except OSError:
        return 0.0
