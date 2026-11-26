# SPDX-License-Identifier: GPL-3.0-or-later
"""The shared folder: a folder of the user's on the PC that their devices show in Android's
storage, to move files in and out.

Each device's shared_folder setting (schema.py) says which: "on" is Palemu in the home folder of
the device's owner, the same for every device, so it also carries files from one device to
another; "off" is none; anything else is a folder's full path. In Android it is the folder PC in
the internal storage.

The daemon puts it there (daemon/sharing.py); this is what both sides agree on.
"""
import os
from typing import Optional

NAME = "PC"                         # the folder's name in Android's internal storage
DEFAULT_DIR = "Palemu"              # in the owner's home folder
VIEW = "/storage/emulated/0/" + NAME     # where Android's apps find it
OWN_DIRS = ("/var/lib/palemu", "/run/palemu")


def folder(setting: str, home: str) -> Optional[str]:
    """The PC folder a setting stands for (home: the owner's home folder), or None for none."""
    setting = (setting or "on").strip()
    if setting == "off":
        return None
    return os.path.join(home, DEFAULT_DIR) if setting == "on" else os.path.normpath(setting)


def is_default(setting: str) -> bool:
    return (setting or "on").strip() == "on"


def refused(path: str, home: str) -> Optional[str]:
    """Why a folder may not be shared, or None if it may: Android's apps can read and change
    everything in it, so not the whole disk, not the home folder or what is above it, nothing
    hidden (settings and keys live there), and nothing of Palemu's own."""
    if not os.path.isabs(path):
        return "a shared folder is a full path"
    path, home = os.path.normpath(path), os.path.normpath(home)
    if path == "/" or home == path or home.startswith(path.rstrip("/") + "/"):
        return "the home folder, and what is above it, can't be shared: pick a folder inside it"
    if any(part.startswith(".") for part in path.split("/")):
        return "a hidden folder can't be shared"
    if any(path == own or path.startswith(own + "/") for own in OWN_DIRS):
        return "Palemu's own folders can't be shared"
    return None
