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
import re
import shlex
import shutil
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

from . import __version__, files, paths

REPO = "lootmancerstudios/palemu"
RELEASES_URL = "https://api.github.com/repos/{}/releases?per_page=20".format(REPO)
INSTALLER_URL = "https://github.com/{}/releases/download/v{{version}}/install.sh".format(REPO)
NOTES_URL = "https://github.com/{}/releases/tag/v{{version}}".format(REPO)
CHECK_EVERY_S = 24 * 3600
# How old an answer may be when someone opens a page to see whether Palemu is up to date: the
# day-old answer the banner goes by would say "up to date" about a release made since
FRESH_S = 3600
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


def installed(path: Optional[str] = None) -> str:
    """The version installed now. An update replaces Palemu's files under a window that is still
    running the version before (__version__), so this reads it from the files; __version__ when
    they can't be read."""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "__init__.py")
    try:
        with open(path, encoding="utf-8") as f:
            found = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', f.read(), re.M)
    except (OSError, ValueError):
        found = None
    return found.group(1) if found and version_key(found.group(1)) else __version__


def update_finished_at() -> float:
    """When setup last finished an update (--update touches this file), or 0. An update puts the
    new files in place before setup is done with the rest."""
    try:
        return os.stat(os.path.join(paths.user_cache_dir(), "updated")).st_mtime
    except OSError:
        return 0.0


def is_newer(version: Optional[str], than: Optional[str] = None) -> bool:
    """Whether version is past than (this Palemu's own by default)."""
    a, b = version_key(version or ""), version_key(than or __version__)
    return bool(a and b and a > b)


# -- where the answer and the switch are kept ---------------------------------------------------

def _cache_path() -> str:
    return os.path.join(paths.user_cache_dir(), "update.json")


def _config_path() -> str:
    return os.path.join(paths.user_config_dir(), "updates.json")


def checking() -> bool:
    """Whether Palemu looks for new versions by itself (on unless switched off)."""
    return files.read_json(_config_path()).get("check", True) is not False


def set_checking(on: bool) -> None:
    files.write_json(_config_path(), {"check": bool(on)}, makedirs=True)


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


def latest(force: bool = False, now: Optional[float] = None, fetch: Callable = _fetch,
           max_age: float = CHECK_EVERY_S) -> Optional[str]:
    """The newest Palemu known: asked of GitHub when the last answer is max_age old (a day unless
    said otherwise) or force, else the last answer. None if checking is off (and not forced) or
    nothing is known, and when someone asked (force) and GitHub couldn't be reached: the last answer
    would say "up to date" about a release it can't know of."""
    if not force and not checking():
        return None
    now = time.time() if now is None else now
    cache = files.read_json(_cache_path())
    checked = cache.get("checked")
    if not force and isinstance(checked, (int, float)) and now - checked < max_age:
        return cache.get("latest")
    found = fetch()
    if found:
        cache = {"checked": now, "latest": found}
    else:
        cache["checked"] = now          # offline: try again tomorrow, keep what was known
    try:
        files.write_json(_cache_path(), cache, makedirs=True)
    except OSError:
        pass
    if force and not found:
        return None
    return cache.get("latest")


def available(force: bool = False) -> Optional[str]:
    """A newer version than this one, if there is one."""
    v = latest(force)
    return v if is_newer(v) else None


def known() -> Optional[str]:
    """A newer version from the last answer, without asking GitHub (for doctor and reports)."""
    v = files.read_json(_cache_path()).get("latest")
    return v if is_newer(v) else None


# -- installing it ------------------------------------------------------------------------------

def install_command(version: str) -> str:
    """The shell line that installs this version: its release's install.sh, with curl or wget.
    --update: setup leaves the devices alone (it doesn't create or start one to try Android)."""
    url = shlex.quote(INSTALLER_URL.format(version=version))
    return "{{ curl -sSfL {0} || wget -qO- {0}; }} | sh -s -- --update".format(url)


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
