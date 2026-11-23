# SPDX-License-Identifier: GPL-3.0-or-later
"""Stock Waydroid's own runtime, which shares its data with instance #0.

Only one of them may run at a time: callers stop stock Waydroid before #0
starts or is cloned.
"""
import os
import subprocess
import time

CGROUP = "/sys/fs/cgroup/lxc.payload.waydroid"


def container_state() -> str:
    """Stock container state read from its cgroup.

    Deliberately does not ask the stock container service: stock Waydroid
    1.6.x leaks a pipe and an epoll fd per status query (run_core never closes
    its selector), so polling 'waydroid status' eventually exhausts its fds.
    """
    try:
        with open(os.path.join(CGROUP, "cgroup.events")) as f:
            for line in f:
                if line.startswith("frozen "):
                    return "FROZEN" if line.split()[1] == "1" else "RUNNING"
        return "RUNNING"
    except OSError:
        return "STOPPED"


def session_running() -> bool:
    try:
        import dbus
        return bool(dbus.SessionBus().name_has_owner("id.waydro.Session"))
    except Exception:  # noqa: BLE001
        return False


def status() -> dict:
    return {"session": "RUNNING" if session_running() else "STOPPED", "container": container_state()}


def state() -> str:
    """RUNNING, FROZEN or STOPPED."""
    return container_state()


def stop(timeout: float = 60) -> None:
    """`waydroid session stop`, then wait for stock's container to stop."""
    try:
        subprocess.run(["waydroid", "session", "stop"], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        pass  # a hung stock session; #0's start refuses while stock's container still runs
    _wait(lambda: container_state() == "STOPPED", 30)


def _wait(cond, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(1)
    return False
