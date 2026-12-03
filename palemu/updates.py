# SPDX-License-Identifier: GPL-3.0-or-later
"""Is there a newer Palemu, and the command that installs it.

At most once a day the app (and `palemu update --check`) asks GitHub for the list of Palemu's
releases: one request with no account and nothing about the PC but its address and Palemu's
version. The answer is kept in ~/.cache/palemu/update.json, so the next day's look starts from it,
and a PC that is offline just keeps the last answer. Checking can be switched off
(~/.config/palemu/updates.json: `palemu update --notify off`, or the app's menu).

Every release is published as a pre-release for now, so the list is read rather than GitHub's
"latest release", which leaves those out. Installing goes through the release's own install.sh:
it checks the archive against the checksum it carries and runs setup, which asks for the
password and shows what it changes, the same as a first install.
"""
import json
import os
import shlex
import shutil
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from . import __version__

REPO = "lootmancerstudios/palemu"
RELEASES_URL = "https://api.github.com/repos/{}/releases?per_page=20".format(REPO)
INSTALLER_URL = "https://github.com/{}/releases/download/v{{version}}/install.sh".format(REPO)
NOTES_URL = "https://github.com/{}/releases/tag/v{{version}}".format(REPO)
CHECK_EVERY_S = 24 * 3600
TIMEOUT_S = 10
MAX_ANSWER = 1 << 20                # bytes: a page of releases is a few dozen KB

# Terminals the Update button can open, most likely first, and how each runs a command
TERMINALS = (
    ("xdg-terminal-exec", []),
    ("kgx", ["--"]),
    ("gnome-terminal", ["--"]),
    ("ptyxis", ["--"]),
    ("konsole", ["-e"]),
    ("xfce4-terminal", ["-x"]),
    ("kitty", []),
    ("foot", []),
    ("alacritty", ["-e"]),
    ("wezterm", ["start", "--"]),
    ("x-terminal-emulator", ["-e"]),
    ("xterm", ["-e"]),
)


def version_key(v: str) -> Optional[tuple]:
    """'v0.7.5' or '0.7.5' -> (0, 7, 5); None for anything that isn't numbers and dots."""
    parts = v.strip().lstrip("v").split(".")
    if not parts or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def newest(releases: list) -> Optional[str]:
    """The highest version among GitHub's releases (drafts aside), or None."""
    best = None
    for r in releases:
        if not isinstance(r, dict) or r.get("draft"):
            continue
        key = version_key(str(r.get("tag_name", "")))
        if key and (best is None or key > best):
            best = key
    return ".".join(map(str, best)) if best else None


def is_newer(version: Optional[str], than: Optional[str] = None) -> bool:
    """Whether version is past than (this Palemu's own by default)."""
    a, b = version_key(version or ""), version_key(than or __version__)
    return bool(a and b and a > b)


# -- where the answer and the switch are kept ---------------------------------------------------

def _cache_path() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "palemu", "update.json")


def _config_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "palemu", "updates.json")


def _read(path: str) -> dict:
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def checking() -> bool:
    """Whether Palemu looks for new versions by itself (on unless switched off)."""
    return _read(_config_path()).get("check", True) is not False


def set_checking(on: bool) -> None:
    _write(_config_path(), {"check": bool(on)})


# -- the check ----------------------------------------------------------------------------------

def _fetch(opener: Callable = urllib.request.urlopen) -> Optional[str]:
    """The newest version on GitHub, or None when GitHub can't be reached or answers oddly."""
    req = urllib.request.Request(RELEASES_URL, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "palemu/" + __version__})
    try:
        with opener(req, timeout=TIMEOUT_S) as r:
            data = json.loads(r.read(MAX_ANSWER))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return newest(data) if isinstance(data, list) else None


def latest(force: bool = False, now: Optional[float] = None, fetch: Callable = _fetch) -> Optional[str]:
    """The newest Palemu known: asked of GitHub when the last answer is a day old (or force),
    else the last answer. None if checking is off (and not forced) or nothing is known."""
    if not force and not checking():
        return None
    now = time.time() if now is None else now
    cache = _read(_cache_path())
    checked = cache.get("checked")
    if not force and isinstance(checked, (int, float)) and now - checked < CHECK_EVERY_S:
        return cache.get("latest")
    found = fetch()
    if found:
        cache = {"checked": now, "latest": found}
    else:
        cache["checked"] = now          # offline: try again tomorrow, keep what was known
    try:
        _write(_cache_path(), cache)
    except OSError:
        pass
    return cache.get("latest")


def available(force: bool = False) -> Optional[str]:
    """A newer version than this one, if there is one."""
    v = latest(force)
    return v if is_newer(v) else None


def known() -> Optional[str]:
    """A newer version from the last answer, without asking GitHub (for doctor and reports)."""
    v = _read(_cache_path()).get("latest")
    return v if is_newer(v) else None


# -- installing it ------------------------------------------------------------------------------

def install_command(version: str) -> str:
    """The shell line that installs this version: its release's install.sh, with curl or wget."""
    url = shlex.quote(INSTALLER_URL.format(version=version))
    return "{{ curl -sSfL {0} || wget -qO- {0}; }} | sh".format(url)


def notes_url(version: str) -> str:
    return NOTES_URL.format(version=version)


def terminal_argv(command: str, which: Callable = shutil.which) -> Optional[list]:
    """A terminal window running command, kept open at the end so its last words can be read;
    None if no known terminal is installed."""
    script = "{}; echo; printf 'Press Enter to close this window. '; read _".format(command)
    for name, args in TERMINALS:
        path = which(name)
        if path:
            return [path] + args + ["sh", "-c", script]
    return None
