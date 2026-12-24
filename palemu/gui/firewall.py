# SPDX-License-Identifier: GPL-3.0-or-later
"""Offer to let devices through the host's own firewall, which drops their network.

Run by the instance session; prints its answer on stdout: "allow", "later" or "never".
"""
import sys

import gi
from typing import Callable, Optional

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw  # noqa: E402

from .adwcompat import present_alone  # noqa: E402
from .widgets import run_prompt  # noqa: E402

OPTIONS = [(("--blocked",), {"default": "", "help": "the blocking tables, as GetInfo's firewall"})]


def ask(o, answer: Callable[[str], None]) -> None:
    dlg = Adw.AlertDialog(
        heading="“{}” has no internet".format(o.name),
        body="Your firewall drops the network traffic of Palemu's devices ({}). Palemu can add "
             "rules that let them through while devices run; your firewall's own configuration "
             "stays as it is. You can also do this later: Check this computer, in Palemu's "
             "menu.".format(o.blocked.replace("\n", "; ")))
    dlg.add_response("never", "Don't Ask Again")
    dlg.add_response("later", "Not Now")
    dlg.add_response("allow", "Allow…")
    dlg.set_response_appearance("allow", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("allow")
    dlg.set_close_response("later")
    dlg.connect("response", lambda _d, resp: answer(resp))
    present_alone(dlg)          # no parent: shown as its own small window


def main(argv: Optional[list] = None) -> int:
    return run_prompt("palemu-firewall", argv, ask, "later", OPTIONS)


if __name__ == "__main__":
    sys.exit(main())
