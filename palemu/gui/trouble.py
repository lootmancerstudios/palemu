# SPDX-License-Identifier: GPL-3.0-or-later
"""Say what went wrong with a device: it stopped by itself, or it didn't start.

Run by the device's session as it ends, or by a command from a desktop launcher
(client.open_trouble), in a unit of its own.
"""
import subprocess
import sys
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from ..client import run_unit  # noqa: E402
from ..instance import Instance  # noqa: E402
from . import reporting  # noqa: E402
from .adwcompat import present_alone  # noqa: E402
from .backend import cli_argv  # noqa: E402
from .widgets import run_prompt  # noqa: E402

AGAIN = " If it keeps happening, save a report and send it to us."
# why -> (heading, body); the error's own words, if any, come below
REASONS = {
    "crash": ("“{}” stopped unexpectedly", "Android ended by itself." + AGAIN),
    "loop": ("“{}” kept restarting", "Android restarted several times within a few minutes, so Palemu left it "
                                     "stopped." + AGAIN),
    "again": ("“{}” couldn't start again", "Android restarted, and Palemu couldn't bring it back up."),
    "start": ("“{}” didn't start", ""),
    "stuck": ("“{}” is stuck starting up", "Android has been starting for several minutes. Restarting it often "
                                           "helps." + AGAIN),
    "window": ("“{}” lost its window", "The window closed unexpectedly, so Palemu stopped the device." + AGAIN),
    "service": ("“{}” was stopped", "Palemu's background service restarted, and couldn't take the device back."),
    "command": ("“{}” has a problem", ""),
}
RESTARTS = ("stuck",)       # still running: stop it first
OPTIONS = [(("--id",), {"required": True}), (("--why",), {"choices": tuple(REASONS), "required": True}),
           (("--detail",), {"default": ""})]


def device_name(iid: str) -> str:
    try:
        return Instance.load(iid).name
    except (OSError, ValueError):
        return "#" + iid


def start_again(o) -> None:
    """In a unit of its own: this one ends with the dialog, and a start that fails shows a new one."""
    if o.why in RESTARTS:
        subprocess.run(cli_argv("stop", o.id), check=False)
    run_unit("again-" + o.id, "palemu start " + o.id, cli_argv("--from-menu", "start", o.id))


def ask(o, answer: Callable[[str], None]) -> None:
    heading, body = REASONS[o.why]
    detail = o.detail[:1].upper() + o.detail[1:]
    dlg = Adw.AlertDialog(heading=heading.format(device_name(o.id)), body="\n\n".join(filter(None, (body, detail))))
    dlg.add_response("close", "Close")
    dlg.add_response("report", "Save Report…")
    dlg.add_response("start", "Restart" if o.why in RESTARTS else "Start Again")
    dlg.set_response_appearance("start", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("start")
    dlg.set_close_response("close")

    def chosen(_d, what):
        if what == "report":
            return reporting.save(None, lambda: answer(what))
        if what == "start":
            start_again(o)
        answer(what)
    dlg.connect("response", chosen)
    present_alone(dlg)


def main(argv: Optional[list] = None) -> int:
    return run_prompt("palemu-trouble", argv, ask, "close", OPTIONS)


if __name__ == "__main__":
    sys.exit(main())
