# SPDX-License-Identifier: GPL-3.0-or-later
"""Input sync: devices whose windows do what the one in front does.

The group is a file of the user's, $XDG_RUNTIME_DIR/palemu/sync: the member devices' ids on one
line. It lives in the runtime directory, so it is gone at logout. Whoever changes it (the command
line, a window's toolbar) tells each running window, old members and new, to read it again: a
"sync reload" line on its control socket.
"""
import os
import socket
from typing import Iterable

from . import paths

GROUP_FILE = "sync"
MAX_MEMBERS = 32


def group_path() -> str:
    return os.path.join(os.path.dirname(paths.user_runtime_dir("x")), GROUP_FILE)


def control_path(iid: str) -> str:
    """A running device window's control socket (session/proxy/server.py)."""
    return os.path.join(paths.user_runtime_dir(iid), "control")


def valid_id(iid: str) -> bool:
    return iid.isdigit() and len(iid) <= 6


def read() -> list:
    """The group's members, in order; none when there is no group."""
    try:
        with open(group_path(), encoding="ascii") as f:
            ids = f.read(4096).split()
    except (OSError, UnicodeDecodeError):
        return []
    out = []
    for iid in ids:
        if valid_id(iid) and iid not in out:
            out.append(iid)
    return out[:MAX_MEMBERS]


def write(ids: Iterable[str]) -> list:
    """Make the group ids (none: no group), and tell every window concerned. One member alone is
    a group waiting for others: nothing is copied until a second joins."""
    before = read()
    ids = [i for i in dict.fromkeys(ids) if valid_id(i)][:MAX_MEMBERS]
    path = group_path()
    if not ids:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        ids = []
    else:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(" ".join(ids) + "\n")
        os.replace(tmp, path)
    notify(set(before) | set(ids), b"sync reload\n")
    return ids


def notify(ids: Iterable[str], data: bytes) -> None:
    """A datagram to each running window among ids; windows that aren't open are skipped."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    s.setblocking(False)
    try:
        for iid in ids:
            try:
                s.sendto(data, control_path(iid))
            except OSError:
                pass                 # not running, or too busy to take it: it reads the file at start
    finally:
        s.close()
