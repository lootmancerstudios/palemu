# SPDX-License-Identifier: GPL-3.0-or-later
"""Macros: what was done on a device, recorded to be done again.

A macro is the touches and keys that reached Android (session/proxy/sync.py captures them), each
at its time from the start. An app has up to ten, played with F1 to F10 in its window; they are the
user's files, ~/.config/palemu/macros/<package>.json (default.json for other apps):

    {"version": 1, "macros": {"1": {"events": [[0, "down", "f8", 0.5, 0.8], [90, "up", "f8"],
                                               [400, "key", 30, 1], [480, "key", 30, 0]]}}}

Positions are fractions of the picture as shown, as in the controls' profiles, so a macro plays on
any device.
"""
import json
import os
import re
from dataclasses import dataclass, field
from typing import Optional

from . import controlmap as cm

VERSION = 1
SLOTS = tuple(range(1, 11))             # F1-F10
MAX_EVENTS = 20000
MAX_MS = 30 * 60 * 1000                 # half an hour
LOOP_GAP_MS = 1000                      # the pause between runs of a looping macro
SLOT_RE = re.compile(r"[a-z][a-z0-9]{0,7}")


@dataclass
class Macro:
    events: list = field(default_factory=list)   # [(ms, [words])]: words as capture_* writes them

    def length_ms(self) -> int:
        return self.events[-1][0] if self.events else 0


class MacroError(ValueError):
    pass


def slot_key(slot: int) -> int:
    return cm.CODES["KEY_F{}".format(slot)]


def key_slot(code: int) -> Optional[int]:
    return next((s for s in SLOTS if slot_key(s) == code), None)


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


def parse(text: str) -> dict:
    """slot -> Macro, from a file's JSON."""
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise MacroError("not JSON: {}".format(e)) from None
    if not isinstance(doc, dict) or doc.get("version") != VERSION or not isinstance(doc.get("macros", {}), dict):
        raise MacroError("not a version {} macros file".format(VERSION))
    out = {}
    for k, m in doc.get("macros", {}).items():
        if not k.isdigit() or int(k) not in SLOTS or not isinstance(m, dict):
            raise MacroError("macros are numbered 1 to 10")
        events = m.get("events", [])
        if not isinstance(events, list) or len(events) > MAX_EVENTS:
            raise MacroError("a macro holds at most {} events".format(MAX_EVENTS))
        parsed = [_event(e) for e in events]
        if any(b[0] < a[0] for a, b in zip(parsed, parsed[1:])):
            raise MacroError("events must be in time order")
        out[int(k)] = Macro(parsed)
    return out


def dumps(macros: dict) -> str:
    return json.dumps({"version": VERSION, "macros": {
        str(k): {"events": [_json_event(ms, w) for ms, w in m.events]} for k, m in sorted(macros.items())}},
        separators=(",", ":")) + "\n"


def macros_dir() -> str:
    return os.path.join(os.path.dirname(cm.profiles_dir()), "macros")


def path_for(name: str) -> str:
    if not cm.valid_name(name):
        raise MacroError("not a package name: {!r}".format(name))
    return os.path.join(macros_dir(), name + ".json")


def load(name: str) -> dict:
    """An app's macros (none if it has none, or its file is broken)."""
    try:
        with open(path_for(name), encoding="utf-8") as f:
            return parse(f.read(8 << 20))
    except (OSError, MacroError):
        return {}


def save(name: str, macros: dict) -> str:
    path = path_for(name)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if not macros:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        return path
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(dumps(macros))
    os.replace(tmp, path)
    return path


def names() -> list:
    try:
        files = os.listdir(macros_dir())
    except OSError:
        return []
    return sorted(f[:-5] for f in files if f.endswith(".json") and cm.valid_name(f[:-5]))
