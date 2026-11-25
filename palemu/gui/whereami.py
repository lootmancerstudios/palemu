# SPDX-License-Identifier: GPL-3.0-or-later
"""Where the PC is, for the Location window's "Use my location": the town its internet connection
comes from, as ipinfo.io sees it. A starting point (the map takes it from there), the same on
every desktop, and asked only when the button is pressed. Behind a VPN it is the VPN's end.
"""
import json
import threading
import urllib.request
from typing import Callable

from gi.repository import GLib

from .. import __version__

IP_URL = "https://ipinfo.io/json"
IP_ACCURACY_M = 10000.0             # a town


def parse_ipinfo(doc: dict) -> tuple:
    """(lat, lon, where) from ipinfo.io's answer; ValueError if it has no place."""
    lat, lon = (float(v) for v in str(doc.get("loc", "")).split(","))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("not a place")
    where = ", ".join(p for p in (doc.get("city"), doc.get("region"), doc.get("country")) if p)
    return lat, lon, where


def from_ip() -> tuple:
    """(lat, lon, accuracy m, where): blocks, raises OSError or ValueError."""
    req = urllib.request.Request(IP_URL, headers={"User-Agent": "Palemu/{}".format(__version__),
                                                  "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        lat, lon, where = parse_ipinfo(json.load(r))
    return lat, lon, IP_ACCURACY_M, where


def find_me(ok: Callable, failed: Callable) -> None:
    """One lookup, off the main loop: ok(lat, lon, accuracy_m, where) or failed(message) on it."""
    def work():
        try:
            found = from_ip()
            GLib.idle_add(lambda: (ok(*found), False)[1])
        except (OSError, ValueError) as e:
            message = "Couldn't tell where you are ({}): search for your town instead".format(e)
            GLib.idle_add(lambda: (failed(message), False)[1])
    threading.Thread(target=work, daemon=True, name="where-am-i").start()
