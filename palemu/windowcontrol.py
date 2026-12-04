# SPDX-License-Identifier: GPL-3.0-or-later
"""Lines to a running device window's proxy, through its control socket (session/proxy/server.py).

The socket is the user's alone (0600) and sits beside the one Android's HWC connects to, which is
the only one bound into Android: the command line, the Macros window and other windows' proxies
reach the window this way, Android never does.
"""
import os
import socket

from . import files, paths

SOCKET = "control"
# Files a device window's proxy keeps beside its socket, for the Macros window, the command line
# and AI agents to read: what macros do now (proxy/macros.py), the app in front (Proxy.write_window_state)
MACRO_STATE = "macro-state"
WINDOW_STATE = "window-state"


def control_path(iid: str) -> str:
    return os.path.join(paths.user_runtime_dir(iid), SOCKET)


def state_path(iid: str, name: str) -> str:
    """One of the window's state files (MACRO_STATE, WINDOW_STATE)."""
    return os.path.join(paths.user_runtime_dir(iid), name)


def read_state(iid: str, name: str) -> dict:
    """What the window last wrote there; {} when it isn't open or wrote nothing yet."""
    return files.read_json(state_path(iid, name))


def send(iid: str, line: str) -> bool:
    """One line to device iid's window; False if it isn't open."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        s.sendto(line.encode() + b"\n", control_path(iid))
        return True
    except OSError:
        return False
    finally:
        s.close()
