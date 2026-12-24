# SPDX-License-Identifier: GPL-3.0-or-later
"""Saving the problem report (`palemu report`) from a window, and showing where it went."""
import os
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, Gtk  # noqa: E402

from .. import ISSUES, report  # noqa: E402
from .adwcompat import present_alone  # noqa: E402
from .backend import run_cli  # noqa: E402


def save(parent: Optional[Gtk.Widget], closed: Callable[[], None] = lambda: None) -> None:
    """Write the report (some seconds: it checks the computer), then say where it is. Without a
    parent the dialogs are windows of their own; closed() once the last one is gone."""
    waiting = Adw.AlertDialog(heading="Saving a Report…", body="Palemu is checking this computer.")
    waiting.set_extra_child(Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner(spinning=True))
    waiting.set_can_close(False)
    show(waiting, parent)

    def done(ok, out):
        dlg = saved(os.path.join(os.path.expanduser("~"), report.REPORT_FILE)) if ok else failed(out)
        dlg.connect("response", lambda _d, answer: show_in_folder(closed) if answer == "folder" else closed())
        show(dlg, parent)
        waiting.force_close()
    run_cli(["report"], done)


def show(dlg: Adw.AlertDialog, parent: Optional[Gtk.Widget]) -> None:
    if parent:
        dlg.present(parent)
    else:
        present_alone(dlg)


def saved(path: str) -> Adw.AlertDialog:
    dlg = Adw.AlertDialog(heading="Report Saved", body="It is {} in your home folder. {}\n\nLook through it, then "
                          "attach it to a new issue at {}".format(os.path.basename(path), report.HOLDS, ISSUES))
    dlg.add_response("close", "Close")
    dlg.add_response("folder", "Show File")
    dlg.set_response_appearance("folder", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("folder")
    dlg.set_close_response("close")
    return dlg


def failed(out: str) -> Adw.AlertDialog:
    dlg = Adw.AlertDialog(heading="Could Not Save the Report", body=out.splitlines()[-1] if out else "")
    dlg.add_response("close", "Close")
    return dlg


def show_in_folder(then: Callable[[], None]) -> None:
    path = os.path.join(os.path.expanduser("~"), report.REPORT_FILE)
    Gtk.FileLauncher.new(Gio.File.new_for_path(path)).open_containing_folder(
        None, None, lambda *_: then())
