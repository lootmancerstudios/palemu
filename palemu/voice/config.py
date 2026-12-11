# SPDX-License-Identifier: GPL-3.0-or-later
"""The user's voice typing choices, in ~/.config/palemu/voice.json.

Read whenever the mic button is pressed, so a change applies to every device window at once,
with nothing to tell them."""
import os
from typing import Optional

from .. import files, paths
from . import pack

DEFAULTS = {
    "on": True,                 # the mic button types; off, it opens the Voice typing window
    "model": pack.DEFAULT_MODEL,
    "mic": None,                # a source's name (pactl list sources), or None for the default
    "enter": False,             # press Enter after typing (sends a chat message straight away)
    "sync": False,              # type on the devices following this one in input sync too
    "look": "capsule",          # the pill while held: capsule, orb or glow (session/voice_draw.py)
}
LOOKS = ("capsule", "orb", "glow")
MIC_MAX = 256                   # characters in a source's name, far beyond any real one


def path() -> str:
    return os.path.join(paths.user_config_dir(), "voice.json")


def load() -> dict:
    """The choices, each checked: a missing or odd value is its default."""
    saved = files.read_json(path())
    cfg = dict(DEFAULTS)
    for key in ("on", "enter", "sync"):
        if isinstance(saved.get(key), bool):
            cfg[key] = saved[key]
    if saved.get("model") in pack.MODELS:
        cfg["model"] = saved["model"]
    if saved.get("look") in LOOKS:
        cfg["look"] = saved["look"]
    cfg["mic"] = _mic(saved.get("mic"))
    return cfg


def save(**changes) -> dict:
    """Change some choices and keep them; returns them all."""
    cfg = load()
    for key, value in changes.items():
        if key not in DEFAULTS:
            raise KeyError(key)
        cfg[key] = value
    files.write_json(path(), cfg, makedirs=True)
    return load()


def _mic(value) -> Optional[str]:
    if isinstance(value, str) and 0 < len(value) <= MIC_MAX and value.isprintable():
        return value
    return None
