# SPDX-License-Identifier: GPL-3.0-or-later
"""Commands run as root through pkexec (the questions before them are widgets.confirm)."""
from typing import Callable

from gi.repository import Gio, GLib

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
