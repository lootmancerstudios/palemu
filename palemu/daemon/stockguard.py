# SPDX-License-Identifier: GPL-3.0-or-later
"""Stock Waydroid alongside Palemu.

Device #0 runs on stock Waydroid's own data, bind-mounted in place. While it runs, stock's
container service is kept from starting: masked for this boot under systemd, or, elsewhere, its
D-Bus name held by us. Both are undone when #0 stops, and stock's service is started again if it
was running before.
"""
import os
import shutil
import signal
import time

import dbus
import dbus.service

from .. import paths, stockctl
from ..instance import Instance
from . import storage
from .util import bind_mount, guard_mount, run, umount_tree


STOCK_UNIT = "waydroid-container.service"
STOCK_WAS_ACTIVE = os.path.join(paths.RUN_DIR, "stock-was-active")  # release_stock starts it again
STOCK_BUS_NAME = "id.waydro.Container"
RUNIT_DIRS = ("/run/runit/service", "/var/service", "/etc/service", "/service")    # Artix, Void, others
_stock_name = []    # without systemd: our hold on STOCK_BUS_NAME while #0 runs (hold_stock)


def ensure_stock_stopped() -> None:
    if stockctl.container_state() != "STOPPED":
        raise RuntimeError("stock Waydroid is running; stop it first ('waydroid session stop')")


def _stock_service(action: str) -> bool:
    """Stop or start stock's container service through OpenRC or runit when one of them runs it
    (they'd respawn it after a plain SIGTERM); False when neither does."""
    if os.path.isfile("/etc/init.d/waydroid-container") and shutil.which("rc-service"):
        if action == "stop" and run(["rc-service", "waydroid-container", "status"], check=False).returncode:
            return False    # not started by OpenRC: D-Bus activated
        return run(["rc-service", "waydroid-container", action], check=False).returncode == 0
    for d in RUNIT_DIRS:
        sv = os.path.join(d, "waydroid-container")
        if os.path.isdir(sv) and shutil.which("sv"):
            return run(["sv", action, sv], check=False).returncode == 0
    return False


def hold_stock() -> None:
    """Without systemd nothing masks stock's container service: hold its bus name instead while
    #0 runs. Its service and its D-Bus activation both use do_not_queue, so neither can start
    stock Waydroid on #0's data then. Its idle service is stopped first, as the mask would."""
    if _stock_name:
        return
    bus = dbus.SystemBus()
    if bus.name_has_owner(STOCK_BUS_NAME):
        ensure_stock_stopped()    # its idle service may go, not a running container
        open(STOCK_WAS_ACTIVE, "w").close()
        if not _stock_service("stop"):
            daemon = dbus.Interface(bus.get_object("org.freedesktop.DBus", "/org/freedesktop/DBus"),
                                    "org.freedesktop.DBus")
            try:
                os.kill(int(daemon.GetConnectionUnixProcessID(STOCK_BUS_NAME)), signal.SIGTERM)
            except (dbus.exceptions.DBusException, ProcessLookupError):
                pass        # it just went
        deadline = time.monotonic() + 10
        while bus.name_has_owner(STOCK_BUS_NAME) and time.monotonic() < deadline:
            time.sleep(0.2)
    try:
        _stock_name.append(dbus.service.BusName(STOCK_BUS_NAME, bus, do_not_queue=True))
    except dbus.exceptions.NameExistsException:
        raise RuntimeError("stock Waydroid's container service didn't stop; stop it first") from None


def mount_stock_data(inst: Instance) -> None:
    """#0 runs on stock Waydroid's own data, bind-mounted in place (never copied or
    changed by us). Stock's container service is masked until #0 stops, so stock
    Waydroid can't boot the same data alongside it; the mask is --runtime, so a
    reboot clears it even if we never get to. Without systemd, hold_stock does that."""
    if not paths.systemd_booted():
        hold_stock()
    else:
        if run(["systemctl", "is-active", STOCK_UNIT], check=False).stdout.strip() == "active":
            open(STOCK_WAS_ACTIVE, "w").close()
        run(["systemctl", "mask", "--runtime", STOCK_UNIT])
        run(["systemctl", "stop", STOCK_UNIT], check=False)
    ensure_stock_stopped()  # also catches a start between start()'s check and the mask
    umount_tree(inst.data_dir)
    fd = storage.open_stock_data(inst.owner_uid)
    try:
        bind_mount("/proc/self/fd/{}".format(fd), inst.data_dir)
    finally:
        os.close(fd)
    guard_mount(inst.data_dir)


def release_stock() -> None:
    """Undo mount_stock_data's mask (only if it is ours) or hold_stock's hold, and start stock's
    service again if it was running before."""
    if not paths.systemd_booted():
        _stock_name.clear()     # the BusName going releases the name
    elif run(["systemctl", "is-enabled", STOCK_UNIT], check=False).stdout.strip() != "masked-runtime":
        return
    else:
        run(["systemctl", "unmask", "--runtime", STOCK_UNIT], check=False)
    try:
        os.remove(STOCK_WAS_ACTIVE)
    except FileNotFoundError:
        return
    if paths.systemd_booted():
        run(["systemctl", "start", STOCK_UNIT], check=False)
    elif not _stock_service("start"):
        # its own Exec, as D-Bus would; no --print-reply: doesn't wait for it to start
        run(["dbus-send", "--system", "--type=method_call", "--dest=org.freedesktop.DBus", "/",
             "org.freedesktop.DBus.StartServiceByName", "string:" + STOCK_BUS_NAME, "uint32:0"], check=False)
