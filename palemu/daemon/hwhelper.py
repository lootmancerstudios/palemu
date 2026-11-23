# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-instance IHardware binder service, run as a small helper process.

python3-gbinder never releases the GIL and its async add_service() is broken, so binder services
are registered with add_service_sync() in a process of their own: a stalled binder call can only
block this helper, never the daemon.

Android's requests are answered at once and reported to the daemon as lines on stdout:
"plm:suspend", "plm:reboot", "plm:upgrade" (libgbinder may print its own log lines there too;
those lack the prefix). The daemon's side is helpers.py.

  python3 -m palemu.daemon.hwhelper /var/lib/palemu/instances/<id>/instance.cfg
"""
import configparser
import signal
import sys
from typing import Optional

INTERFACE = "lineageos.waydroid.IHardware"
SERVICE_NAME = "waydroidhardware"

# IHardware's transactions
ENABLE_NFC, ENABLE_BLUETOOTH, SUSPEND, REBOOT, UPGRADE, UPGRADE2 = 1, 2, 3, 4, 5, 6
REPORTED = {SUSPEND: "suspend", REBOOT: "reboot", UPGRADE: "upgrade", UPGRADE2: "upgrade"}
NO_EXCEPTION = 0            # an AIDL reply's first word
UNKNOWN_TRANSACTION = -99999    # Android raises a RemoteException for it


def emit(word: str) -> None:
    try:
        sys.stdout.write("plm:" + word + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        sys.exit(0)             # the daemon is gone


def answer(reply, code: int) -> int:
    """Fill the reply to a transaction; returns its status."""
    if code in (ENABLE_NFC, ENABLE_BLUETOOTH):
        reply.append_int32(NO_EXCEPTION)
        reply.append_int32(0)   # false: there is neither
    elif code in REPORTED:
        emit(REPORTED[code])
        reply.append_int32(NO_EXCEPTION)
    else:
        return UNKNOWN_TRANSACTION
    return 0


def main(argv: Optional[list] = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    cfg = configparser.ConfigParser(interpolation=None)
    if not argv or not cfg.read(argv[0]):
        print("usage: hwhelper INSTANCE_CFG", file=sys.stderr)
        return 2
    w = cfg["waydroid"]

    from palemu.stock import load_gbinder
    gbinder = load_gbinder()        # first: our libgbinder must load before anything opens the system's
    from gi.repository import GLib
    from palemu.glibcompat import signal_add
    sm = gbinder.ServiceManager("/dev/" + w["binder"], w["service_manager_protocol"], w["binder_protocol"])

    def handler(_req, code, _flags):
        reply = obj.new_reply()
        return reply, answer(reply, code)

    def presence():
        # registered again whenever Android's service manager (re)appears
        if sm.is_present():
            status = sm.add_service_sync(SERVICE_NAME, obj)
            emit("registered" if status == 0 else "error {}".format(status))

    obj = sm.new_local_object(INTERFACE, handler)
    loop = GLib.MainLoop()
    sm.add_presence_handler(presence)
    presence()
    signal_add(signal.SIGTERM, loop.quit)
    signal_add(signal.SIGINT, loop.quit)
    loop.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
