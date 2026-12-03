# SPDX-License-Identifier: GPL-3.0-or-later
"""A newer Palemu: the banner that says so, and its Update button.

The look itself is updates.py's, in a thread so the window never waits on the network. Update
opens a terminal running the new release's installer, which asks for the password there and shows
what it does; with no terminal Palemu knows, the command is offered to copy instead.
"""
import subprocess
import threading
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from .. import updates  # noqa: E402
from .listrows import ACTIVE  # noqa: E402

RECHECK_S = 6 * 3600        # a window left open looks again (updates.py asks GitHub once a day at most)


class UpdateMixin:
    """The main window's update banner, its menu entries, and installing."""

    def update_banner(self) -> Adw.Banner:
        self.banner = Adw.Banner(button_label="Update…", revealed=False)
        self.banner.connect("button-clicked", lambda *_: self.update_now())
        self.newer: Optional[str] = None
        GLib.timeout_add_seconds(2, self._look_once)
        GLib.timeout_add_seconds(RECHECK_S, self._look_again)
        return self.banner

    def _look_once(self) -> bool:
        self.check_updates()
        return GLib.SOURCE_REMOVE

    def _look_again(self) -> bool:
        self.check_updates()
        return GLib.SOURCE_CONTINUE

    def check_updates(self, force: bool = False) -> None:
        """Look for a newer Palemu without holding up the window; force: asked from the menu,
        so say what was found either way."""
        def look():
            v = updates.available(force)
            GLib.idle_add(self._show_update, v, force)
        threading.Thread(target=look, daemon=True, name="update-check").start()

    def _show_update(self, version: Optional[str], told: bool) -> bool:
        self.newer = version
        if version:
            self.banner.set_title("Palemu {} is out".format(version))
        self.banner.set_revealed(bool(version))
        if told and not version:
            self.toast("Palemu is up to date")
        return GLib.SOURCE_REMOVE

    def set_update_checks(self, on: bool) -> None:
        updates.set_checking(on)
        if on:
            self.check_updates()
        else:
            self.banner.set_revealed(False)

    def update_now(self) -> None:
        version = self.newer
        if not version:
            return
        running = sum(1 for i in self.instances if i["state"] in ACTIVE)
        body = "A terminal opens and installs it; it asks for your password there."
        if running:
            body += " {} running now will stop while Palemu restarts.".format(
                "The device" if running == 1 else "The {} devices".format(running))
        dlg = Adw.AlertDialog(heading="Update to Palemu {}?".format(version), body=body)
        for rid, label in (("cancel", "Cancel"), ("notes", "What's New"), ("update", "Update")):
            dlg.add_response(rid, label)
        dlg.set_response_appearance("update", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("update")
        dlg.connect("response", lambda _d, r: self._update_answer(r, version))
        dlg.present(self)

    def _update_answer(self, answer: str, version: str) -> None:
        if answer == "notes":
            Gtk.UriLauncher.new(updates.notes_url(version)).launch(self, None, None, None)
        elif answer == "update":
            self._run_installer(version)

    def _run_installer(self, version: str) -> None:
        command = updates.install_command(version)
        argv = updates.terminal_argv(command)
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
        dlg.connect("response", lambda _d, r: r == "copy" and self.get_clipboard().set(command))
        dlg.present(self)
