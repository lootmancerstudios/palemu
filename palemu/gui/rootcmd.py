# SPDX-License-Identifier: GPL-3.0-or-later
"""Commands run as root through pkexec (the questions before them are widgets.confirm)."""
import shlex
import shutil
from typing import Callable

from gi.repository import Gio, GLib

from ..cli.inside import root_only

PKEXEC_CANCELLED = 126          # the password prompt was closed
PKEXEC_REFUSED = 127            # not allowed, nothing to ask with, or the command couldn't be run
SYSTEM_PATH = "/usr/local/bin:/usr/bin"
NO_PROMPT = ("your desktop has nothing that asks for a password (a polkit agent): start one, or use "
             "the command line with sudo")
SETTING_NAMES = {"root": "Root", "system_writable": "Writable system"}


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
        out = refusal(out or "") if status == PKEXEC_REFUSED else out or ""
        done(None if status == PKEXEC_CANCELLED else status, out)
    proc.communicate_utf8_async(None, None, finished)
    return ""


def refusal(out: str) -> str:
    """Why pkexec itself didn't run a command, for the user."""
    if "authentication agent" in out:
        return NO_PROMPT
    if "Not authorized" in out:
        return "you weren't allowed to: the password was wrong, or your account may not do this"
    return out


def turn_on(iids: list, settings: list, done: Callable[[str], None]) -> None:
    """Turn on settings only root may (schema.ADMIN_SETTINGS) for devices, asking for the password
    once; done("") when they are on, else done(what to tell the user)."""
    what = " and ".join(SETTING_NAMES.get(s, s) for s in settings)

    def ended(status, out):
        if status == 0:
            return done("")
        lines = out.strip().splitlines()
        why = "the password prompt was closed" if status is None else \
            lines[-1].removeprefix("error: ") if lines else "exit status {}".format(status)
        done("{} {} not turned on: {}. Everything else was saved.".format(
            what, "was" if len(settings) == 1 else "were", why.rstrip(".")))
    palemu = shutil.which("palemu", path=SYSTEM_PATH)
    if not palemu or not root_only(palemu):     # what runs as root is never a copy the user's programs can change
        return ended(-1, "that takes an installed Palemu")
    commands = [[palemu, "config", iid, "set"] + [w for s in settings for w in (s, "true")] for iid in iids]
    argv = commands[0] if len(commands) == 1 else ["sh", "-c", " && ".join(shlex.join(c) for c in commands)]
    error = pkexec(argv, ended)
    if error:
        ended(-1, error)
