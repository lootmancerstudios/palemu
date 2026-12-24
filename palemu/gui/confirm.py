# SPDX-License-Identifier: GPL-3.0-or-later
"""Ask before something in a device's window closes its apps: closing the window, and the
toolbar's Restart and Portrait / landscape.

Run by the device's session; prints its answer on stdout: what was asked about, or "cancel".
"""
import sys

import gi
from typing import Callable, Optional

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from .adwcompat import present_alone  # noqa: E402
from .widgets import run_prompt  # noqa: E402


# what -> (heading, body, its button)
QUESTIONS = {
    "stop": ("Stop “{}”?", "Android will shut down and its open apps will close.", "Stop"),
    "restart": ("Restart “{}”?", "Android will start again and its open apps will close.", "Restart"),
    "turn": ("Turn “{}”?", "Switching between portrait and landscape restarts Android: its open apps will "
                           "close.", "Turn and Restart"),
}
OPTIONS = [(("--what",), {"default": "stop", "choices": tuple(QUESTIONS)})]


def ask(o, answer: Callable[[str], None]) -> None:
    heading, body, button = QUESTIONS[o.what]
    dlg = Adw.AlertDialog(heading=heading.format(o.name), body=body)
    dlg.add_response("cancel", "Cancel")
    dlg.add_response(o.what, button)
    dlg.set_response_appearance(o.what, Adw.ResponseAppearance.DESTRUCTIVE)
    dlg.set_default_response(o.what)
    dlg.set_close_response("cancel")
    dlg.connect("response", lambda _d, resp: answer(resp))
    present_alone(dlg)          # no parent: shown as its own small window


def main(argv: Optional[list] = None) -> int:
    return run_prompt("palemu-confirm", argv, ask, "cancel", OPTIONS)


if __name__ == "__main__":
    sys.exit(main())
