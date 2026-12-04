# SPDX-License-Identifier: GPL-3.0-or-later
"""Ask before closing an instance window stops the instance.

Run by the instance session; prints its answer on stdout: "stop" or "cancel".
"""
import sys

import gi
from typing import Callable, Optional

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from .adwcompat import present_alone  # noqa: E402
from .widgets import run_prompt  # noqa: E402


def ask(o, answer: Callable[[str], None]) -> None:
    dlg = Adw.AlertDialog(heading="Stop “{}”?".format(o.name),
                          body="Android will shut down and its open apps will close.")
    dlg.add_response("cancel", "Cancel")
    dlg.add_response("stop", "Stop")
    dlg.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)
    dlg.set_default_response("stop")
    dlg.set_close_response("cancel")
    dlg.connect("response", lambda _d, resp: answer(resp))
    present_alone(dlg)          # no parent: shown as its own small window


def main(argv: Optional[list] = None) -> int:
    return run_prompt("palemu-confirm", argv, ask, "cancel")


if __name__ == "__main__":
    sys.exit(main())
