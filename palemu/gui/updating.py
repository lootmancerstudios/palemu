# SPDX-License-Identifier: GPL-3.0-or-later
"""Updating Palemu from its windows: looking for a newer version without holding up the window,
asking first, and the terminal that installs it.

The main window's banner (updatebar.py) and a device's settings (dialogs.py) both go through
here. The look itself is updates.py's. Update opens a terminal running the new release's
installer, which asks for the password there and shows what it does; with no terminal Palemu
knows, the command is offered to copy instead.
"""
import subprocess
import threading
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from .. import updates  # noqa: E402


def look(force: bool, then: Callable[[Optional[str]], None], max_age: float = updates.CHECK_EVERY_S) -> None:
    """then(the newest Palemu known, or None) on the main loop, once updates.latest has answered:
    from its cache, or GitHub's when that is max_age old (or force)."""
    def run():
        found = updates.latest(force, max_age=max_age)
        GLib.idle_add(lambda: (then(found), GLib.SOURCE_REMOVE)[1])
    threading.Thread(target=run, daemon=True, name="update-check").start()


def confirm(parent: Gtk.Widget, version: str, running: int,
            started: Optional[Callable[[], None]] = None) -> None:
    """Ask before installing version; running: how many devices are, which it leaves alone; started() once
    its terminal is open."""
    body = "A terminal opens and installs it; it asks for your password there."
    if running:
        body += " {} running, and will use the new version once you restart {}.".format(
            "The device running now keeps" if running == 1 else "The {} devices running now keep".format(running),
            "it" if running == 1 else "them")
    dlg = Adw.AlertDialog(heading="Update to Palemu {}?".format(version), body=body)
    for rid, label in (("cancel", "Cancel"), ("notes", "What's New"), ("update", "Update")):
        dlg.add_response(rid, label)
    dlg.set_response_appearance("update", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("update")
    dlg.connect("response", lambda _d, answer: _answer(parent, answer, version, started))
    dlg.present(parent)


def _answer(parent: Gtk.Widget, answer: str, version: str, started: Optional[Callable[[], None]]) -> None:
    if answer == "notes":
        Gtk.UriLauncher.new(updates.notes_url(version)).launch(parent.get_root(), None, None, None)
    elif answer == "update":
        install(parent, version, started)


def install(parent: Gtk.Widget, version: str, started: Optional[Callable[[], None]] = None) -> None:
    """A terminal running version's installer, or the command to copy when there's no terminal;
    started() either way, as the command may be run from the copy."""
    command = updates.install_command(version)
    argv = updates.terminal_argv(command)
    if started:
        started()
    if argv:
        try:
            subprocess.Popen(argv, start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            pass
    dlg = Adw.AlertDialog(heading="Run this in a terminal",
                          body="Palemu couldn't open a terminal. This installs Palemu {}:\n\n{}".format(
                              version, command))
    dlg.add_response("close", "Close")
    dlg.add_response("copy", "Copy")
    dlg.set_response_appearance("copy", Adw.ResponseAppearance.SUGGESTED)
    dlg.connect("response", lambda _d, r: r == "copy" and parent.get_clipboard().set(command))
    dlg.present(parent)
