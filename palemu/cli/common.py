# SPDX-License-Identifier: GPL-3.0-or-later
"""What the commands share: errors, the daemon, waiting for a device, and its full window."""
import sys
import time
from typing import NoReturn

from ..client import (Daemon, DaemonError, daemon_command, open_trouble, platform_service, session_active,
                      start_session, statusbar_service)
from ..instance import ACTIVE
from ..schema import SETTINGS

FIREWALL_HINT = "To let devices through, run: sudo palemu firewall allow"
START_TIMEOUT_S = 120
BOOT_TIMEOUT_S = 180
SETTINGS_SECURE, SETTINGS_SYSTEM, SETTINGS_GLOBAL = 0, 1, 2     # Android's settings tables

from_menu = ""              # the device a desktop launcher started this command for (--from-menu)


def die(msg, code: int = 1, told: bool = False) -> NoReturn:
    """Print the error and exit. Started from a desktop launcher nobody sees that, so a dialog says
    it as well, unless told: the device's session shows its own."""
    print("error: " + str(msg), file=sys.stderr)
    if from_menu and not told:
        open_trouble(from_menu, "command", str(msg))
    sys.exit(code)


def write_file(path: str, text: str) -> None:
    """What a command exports, into the file it was given."""
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        die("can't write {}: {}".format(path, e.strerror))
    print("Saved to " + path)


def read_file(path: str, limit: int) -> str:
    """The text file a command imports."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read(limit)
    except OSError as e:
        die("can't read {}: {}".format(path, e.strerror))
    except UnicodeDecodeError:
        die("{} isn't a text file".format(path))


def daemon() -> Daemon:
    try:
        return Daemon()
    except DaemonError as e:
        cmd = daemon_command("start")
        die("{}\nIs it installed and running?{}".format(e, " (sudo {})".format(" ".join(cmd)) if cmd else ""))


def print_table(rows: list) -> None:
    """Rows of strings in aligned columns; the first row is the header."""
    widths = [max(len(r[c]) for r in rows) for c in range(len(rows[0]))]
    for r in rows:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())


def settings_from_args(o) -> dict:
    """The device settings given as options (add_settings names each after its setting), and
    --prop KEY=VALUE as "prop:KEY"."""
    s = {}
    for key in SETTINGS:
        v = getattr(o, key, None)
        if v is not None:
            s[key] = str(v)
    for kv in getattr(o, "prop", None) or []:
        if "=" not in kv:
            die("--prop expects KEY=VALUE")
        k, v = kv.split("=", 1)
        s["prop:" + k] = v
    return s


def stop_stock() -> None:
    """#0 runs on stock Waydroid's data: stock Waydroid itself must not run alongside it."""
    from .. import stockctl
    if stockctl.status()["session"] == "RUNNING" or stockctl.container_state() != "STOPPED":
        print("Stopping stock Waydroid (waydroid session stop)...")
        stockctl.stop()


# -- running devices --------------------------------------------------------------------------

def wait_state(d: Daemon, iid: str, wanted, timeout: float = START_TIMEOUT_S) -> str:
    """Wait for the device to reach a wanted state; returns the last one seen."""
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            last = d.get(iid)["state"]
        except DaemonError:
            last = "?"
        if last in wanted:
            return last
        if not session_active(iid) and last == "STOPPED" and "STOPPED" not in wanted:
            # the session exited (e.g. failed to start)
            time.sleep(1)
            if not session_active(iid):
                return last
        time.sleep(0.5)
    return last


def ensure_running(d: Daemon, iid: str, background: bool = False) -> bool:
    """Start the device if it is stopped (thaw it if frozen); True if it was started."""
    info = d.get(iid)
    if info["state"] == "FROZEN":
        d.unfreeze(iid)
        return False
    if info["state"] == "RUNNING":
        return False
    if info["state"] not in ("STOPPED",):
        die("instance #{} is {}".format(iid, info["state"]))
    if iid == "0":
        stop_stock()
    start_session(iid, background=background)
    st = wait_state(d, iid, ACTIVE)
    if st not in ACTIVE:
        from .checkup import why_not
        why = why_not(iid) or "state {}".format(st)
        die("#{} didn't start: {} (more: palemu log {})".format(iid, why, iid), told=True)
    return True


def wait_booted(d: Daemon, iid: str, timeout: float = BOOT_TIMEOUT_S) -> None:
    """Wait until Android has booted (sys.boot_completed)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if d.get(iid)["state"] not in ACTIVE:
            time.sleep(1)
            continue
        try:
            p = platform_service(iid, timeout=max(1, int(deadline - time.time())))
            if p.getprop("sys.boot_completed", "") == "1":
                print("#{} has booted.".format(iid))
                return
        except DaemonError:
            pass
        time.sleep(1)
    die("timed out waiting for #{} to boot".format(iid))


def show_full_ui(iid: str, timeout: float = 60) -> None:
    """Android's full window, with its bars, as after a single app of its own was shown."""
    try:
        p = platform_service(iid, timeout=timeout)
    except DaemonError:
        die("Android in #{0} is not responding (it may be booting or shutting down); try again, "
            "or restart it with: palemu stop {0} && palemu start {0}".format(iid))
    p.setprop("waydroid.active_apps", "Waydroid")
    p.settingsPutString(SETTINGS_GLOBAL, "policy_control", "null*")
    sb = statusbar_service(iid)
    if sb:  # refresh display contents, as stock does
        sb.expand()
        # Right after boot SystemUI is still animating and can drop the first collapse, leaving
        # the shade down over whatever opens: collapse again once it has settled
        for wait in (0.5, 1.0, 1.5):
            time.sleep(wait)
            sb.collapse()
