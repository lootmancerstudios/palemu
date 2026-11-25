# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's virtual location, from outside its session: the Location window, `palemu location`
and `palemu mcp` send it `location ...` lines through the window's control socket
(windowcontrol.py) and read back what it is doing from location-state, a JSON file the session
writes beside that socket (session/location.py).

The lines:
    location on                         at the last place, if it had one
    location set LAT,LON                there now
    location go LAT,LON [LAT,LON ...] [loop|bounce]   travel there (through each point)
    location speed walk|jog|bike|drive|<m/s>
    location natural 0|1
    location stick EAST NORTH           a joystick, each -1 to 1 (0 0 lets go)
    location pause | resume | stop | off

What a device was set to (on, where, the speed, natural) is kept in
~/.config/palemu/location/<id>.json, and comes back when it starts again.
"""
import json
import math
import os
import re
from typing import Optional

from . import geo, paths, windowcontrol

STATE = "location-state"
MODES = ("loop", "bounce")
POINT_RE = re.compile(r"\s*(-?\d+(?:\.\d+)?)\s*[,\s]\s*(-?\d+(?:\.\d+)?)\s*")


def parse_point(text: str) -> tuple:
    """(lat, lon) from "LAT,LON" (or "LAT, LON", "LAT LON"); ValueError if it isn't a place."""
    m = POINT_RE.fullmatch(text)
    if not m:
        raise ValueError("a place is LATITUDE,LONGITUDE, e.g. 40.758,-73.9855")
    lat, lon = float(m.group(1)), float(m.group(2))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("latitude is -90 to 90, longitude -180 to 180")
    return lat, lon


def parse_speed(text: str) -> tuple:
    """(preset name or "custom", m/s) from a preset's name or metres a second."""
    text = text.strip().lower()
    if text in geo.SPEEDS:
        return text, geo.SPEEDS[text]
    try:
        mps = float(text)
    except ValueError:
        raise ValueError("a speed is walk, jog, bike, drive or metres a second") from None
    if not math.isfinite(mps) or not geo.MIN_SPEED <= mps <= geo.MAX_SPEED:
        raise ValueError("a speed is {:g} to {:g} m/s".format(geo.MIN_SPEED, geo.MAX_SPEED))
    return "custom", mps


def point_text(lat: float, lon: float) -> str:
    return "{:.7f},{:.7f}".format(lat, lon)


def send(iid: str, *words: str) -> bool:
    """One location line to the device's window; False if it isn't open."""
    return windowcontrol.send(iid, " ".join(("location",) + words))


def state_path(iid: str) -> str:
    return os.path.join(paths.user_runtime_dir(iid), STATE)


def read_state(iid: str) -> Optional[dict]:
    """What the device's session last wrote, or None (no window, or never on)."""
    try:
        with open(state_path(iid)) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def saved_path(iid: str) -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "palemu", "location", "{}.json".format(iid))


def load_saved(iid: str) -> dict:
    try:
        with open(saved_path(iid)) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def save(iid: str, d: dict) -> None:
    path = saved_path(iid)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, d)
    except OSError:
        pass


def write_json(path: str, d: dict) -> None:
    """Atomically, readable by the user alone."""
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(path + ".tmp", path)
