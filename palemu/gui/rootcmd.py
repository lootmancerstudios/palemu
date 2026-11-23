# SPDX-License-Identifier: GPL-3.0-or-later
"""Commands run as root through pkexec, and confirmations before destructive ones."""
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

PKEXEC_CANCELLED = (126, 127)   # authentication dismissed or failed


def pkexec(argv: list, done: Callable[[int, str], None]) -> str:
    """Run argv as root; done(status, output) once it ends, with status None when the user
    cancelled the password prompt. Returns an error message if it couldn't be run, else ""."""
    try:
        proc = Gio.Subprocess.new(["pkexec"] + argv, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)
    except GLib.Error as e:
        return e.message

    def finished(p, res):
        try:
            _ok, out, _err = p.communicate_utf8_finish(res)
        except GLib.Error as e:
            out = e.message
        status = p.get_exit_status() if p.get_if_exited() else -1
        done(None if status in PKEXEC_CANCELLED else status, out or "")
    proc.communicate_utf8_async(None, None, finished)
    return ""


def confirm(parent: Gtk.Widget, heading: str, body: str, verb: str, on_yes: Callable[[], None],
            extra: Gtk.Widget = None) -> None:
    """Ask before something that can't be undone; Cancel is the default."""
    dlg = Adw.AlertDialog(heading=heading, body=body)
    if extra:
        dlg.set_extra_child(extra)
    dlg.add_response("cancel", "Cancel")
    dlg.add_response("yes", verb)
    dlg.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE)
    dlg.set_default_response("cancel")
    dlg.connect("response", lambda _d, resp: resp == "yes" and on_yes())
    dlg.present(parent)


def notice(parent: Gtk.Widget, heading: str, body: str, on_close: Callable[[], None] = None) -> None:
    dlg = Adw.AlertDialog(heading=heading, body=body)
    dlg.add_response("close", "Close")
    if on_close:
        dlg.connect("response", lambda *_: on_close())
    dlg.present(parent)
