# SPDX-License-Identifier: GPL-3.0-or-later
"""`palemu update`: look for a newer Palemu, install it, or switch the daily look on or off."""
import os
import sys

from .. import __version__, updates
from ..client import Daemon, DaemonError
from ..instance import ACTIVE


def _running() -> int:
    try:
        return sum(1 for i in Daemon().list() if i.get("state") in ACTIVE + ("STARTING",))
    except DaemonError:
        return 0


def cmd_update(o) -> None:
    if o.notify:
        updates.set_checking(o.notify == "on")
        print("Palemu {} look for new versions by itself.".format("will" if o.notify == "on" else "won't"))
        return
    newest = updates.latest(force=True)
    if not newest:
        sys.exit("Couldn't reach GitHub to see which version is the newest. Try again later.")
    if not updates.is_newer(newest):
        print("Palemu {} is the newest version.".format(__version__))
        return
    print("Palemu {} is out (this is {}). What's new: {}".format(newest, __version__, updates.notes_url(newest)))
    if o.check:
        print("To install it: palemu update")
        return
    running = _running()
    if running:
        print("{} running, and will use the new version once you restart {}.".format(
            "The device running now keeps" if running == 1 else "The {} devices running now keep".format(running),
            "it" if running == 1 else "them"))
    print()
    os.execvp("sh", ["sh", "-c", updates.install_command(newest)])
