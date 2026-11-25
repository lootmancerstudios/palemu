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

Saved places (the window's stars) are the user's, for every device: ~/.config/palemu/places.json,
a list of {"name", "lat", "lon"}. Where a place is asked for, a saved one's name does too
(resolve); only numbers ever go to a session. One of them can be the home ("home": true): where a
device that has never been anywhere starts when its location is switched on.
"""
import json
import math
import os
import re
from typing import Optional

from . import geo, paths, windowcontrol

STATE = "location-state"
MAX_PLACES = 200
PLACE_NAME_MAX = 60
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


def distance_text(metres: float) -> str:
    if metres < 1000:
        return "{:.0f} m".format(metres)
    return "{:.1f} km".format(metres / 1000) if metres < 100000 else "{:.0f} km".format(metres / 1000)


def duration_text(seconds: float) -> str:
    """"45 s", "3 min 20 s", "1 h 5 min": as much as matters."""
    s = int(round(seconds))
    if s < 60:
        return "{} s".format(s)
    if s < 600:
        return "{} min {} s".format(s // 60, s % 60) if s % 60 else "{} min".format(s // 60)
    m = int(round(s / 60))
    if m < 60:
        return "{} min".format(m)
    return "{} h {} min".format(m // 60, m % 60) if m % 60 else "{} h".format(m // 60)


def estimate_text(metres: float, mps: float) -> str:
    """"1.2 km, about 14 min": how far, and how long at that speed."""
    return "{}, about {}".format(distance_text(metres), duration_text(metres / max(mps, 0.01)))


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


# -- saved places -----------------------------------------------------------------------------

def places_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "palemu", "places.json")


def clean_name(name: str) -> str:
    """A place's name as kept: one line, trimmed; ValueError if nothing is left or it is a place
    itself (LAT,LON would hide it)."""
    name = " ".join(str(name).split())[:PLACE_NAME_MAX].strip()
    if not name:
        raise ValueError("a place needs a name")
    if POINT_RE.fullmatch(name):
        raise ValueError("a name can't be a latitude and longitude")
    return name


def load_places() -> list:
    """[{"name", "lat", "lon"}], in the order they were saved, the home one with "home": True; what
    can't be read is left out."""
    try:
        with open(places_path()) as f:
            items = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for it in items if isinstance(items, list) else []:
        try:
            lat, lon = parse_point("{},{}".format(float(it["lat"]), float(it["lon"])))
            place = {"name": clean_name(it["name"]), "lat": lat, "lon": lon}
        except (KeyError, TypeError, ValueError):
            continue
        if it.get("home") is True and not any(p.get("home") for p in out):
            place["home"] = True
        out.append(place)
    return out[:MAX_PLACES]


def save_places(places: list) -> None:
    path = places_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_json(path, places)


def add_place(name: str, lat: float, lon: float) -> dict:
    """Save a place; one of the same name (whatever its case) is replaced. ValueError for a bad
    name or place, or when there are too many."""
    name = clean_name(name)
    lat, lon = parse_point("{},{}".format(float(lat), float(lon)))
    before = load_places()
    places = [p for p in before if p["name"].lower() != name.lower()]
    if len(places) >= MAX_PLACES:
        raise ValueError("that's as many places as can be saved ({})".format(MAX_PLACES))
    place = {"name": name, "lat": round(lat, 7), "lon": round(lon, 7)}
    if any(p.get("home") for p in before if p["name"].lower() == name.lower()):
        place["home"] = True            # the home, moved
    save_places(places + [place])
    return place


def remove_place(name: str) -> bool:
    places = load_places()
    kept = [p for p in places if p["name"].lower() != " ".join(name.split()).lower()]
    if len(kept) == len(places):
        return False
    save_places(kept)
    return True


def home_place() -> Optional[dict]:
    return next((p for p in load_places() if p.get("home")), None)


def set_home(name: Optional[str]) -> bool:
    """Make the saved place of that name the home (None: no place is); False if there is none."""
    want = None if name is None else " ".join(str(name).split()).lower()
    places = load_places()
    if want is not None and not any(p["name"].lower() == want for p in places):
        return False
    for p in places:
        p.pop("home", None)
        if p["name"].lower() == want:
            p["home"] = True
    save_places(places)
    return True


def find_place(name: str) -> Optional[dict]:
    want = " ".join(str(name).split()).lower()
    return next((p for p in load_places() if p["name"].lower() == want), None)


def resolve(text: str) -> tuple:
    """(lat, lon) from LAT,LON or a saved place's name; ValueError if it is neither."""
    try:
        return parse_point(text)
    except ValueError:
        place = find_place(text)
        if place is None:
            raise ValueError("{!r} is neither LATITUDE,LONGITUDE nor a saved place".format(text)) from None
        return place["lat"], place["lon"]
