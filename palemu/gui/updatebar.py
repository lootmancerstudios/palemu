# SPDX-License-Identifier: GPL-3.0-or-later
"""A newer Palemu: the main window's banner that says so, and its menu entries.

Looking and installing are updating.py's, which a device's settings share.
"""
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib  # noqa: E402

from .. import updates  # noqa: E402
from . import updating  # noqa: E402
from .listrows import ACTIVE  # noqa: E402

RECHECK_S = 6 * 3600        # a window left open looks again (updates.py asks GitHub once a day at most)


class UpdateMixin:
    """The main window's update banner and its menu entries."""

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
        """Look for a newer Palemu; force: asked from the menu, so say what was found either way."""
        updating.look(force, lambda latest: self._show_update(latest, force))

    def _show_update(self, latest: Optional[str], told: bool) -> None:
        version = latest if updates.is_newer(latest) else None
        self.newer = version
        if version:
            self.banner.set_title("Palemu {} is out".format(version))
        self.banner.set_revealed(bool(version))
        if told and not version:
            self.toast("Palemu is up to date" if latest else "Couldn't reach GitHub to check for updates")

    def set_update_checks(self, on: bool) -> None:
        updates.set_checking(on)
        if on:
            self.check_updates()
        else:
            self.banner.set_revealed(False)

    def update_now(self) -> None:
        if self.newer:
            updating.confirm(self, self.newer, sum(1 for i in self.instances if i["state"] in ACTIVE))
