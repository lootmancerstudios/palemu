# SPDX-License-Identifier: GPL-3.0-or-later
"""A newer Palemu: the main window's banner that says so, and its menu entries.

Looking and installing are updating.py's, which a device's settings share. An update replaces
Palemu's files under this window, which goes on running the version before: once the new one is
installed, the banner offers to restart the window into it.
"""
import time
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib  # noqa: E402

from .. import updates  # noqa: E402
from . import updating  # noqa: E402
from .listrows import ACTIVE  # noqa: E402

RECHECK_S = 6 * 3600        # a window left open looks again (updates.py asks GitHub once a day at most)
WATCH_S = 3                 # while an update runs in its terminal: is the new version installed yet
WATCH_FOR_S = 3600          # how long to keep watching for it


class UpdateMixin:
    """The main window's update banner and its menu entries."""

    def update_banner(self) -> Adw.Banner:
        self.banner = Adw.Banner(button_label="Update…", revealed=False)
        self.banner.connect("button-clicked", lambda *_: self.update_now())
        self.newer: Optional[str] = None
        self.installed: Optional[str] = None     # a newer Palemu installed since this window opened
        self._watching = 0
        # updated from a terminal (palemu update) while the window was in the background
        # (while an update from this window runs, its watch decides, once setup is done)
        self.connect("notify::is-active",
                     lambda *_: self.is_active() and not self._watching and self._installed_since())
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
        if not self._watching and self._installed_since():
            if told:
                self.toast("Palemu {} is installed: restart Palemu to use it".format(self.installed))
            return
        if told and not latest:
            # asked, and GitHub didn't answer: what the bar shows stays as it was
            self.toast("Couldn't reach GitHub to check for updates")
            return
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
        elif not self.installed:
            self.banner.set_revealed(False)

    def update_now(self) -> None:
        if self.installed:
            self.restart_palemu()
        elif self.newer:
            updating.confirm(self, self.newer, sum(1 for i in self.instances if i["state"] in ACTIVE),
                             started=self._watch_install)

    def _installed_since(self, finished_after: float = 0.0) -> bool:
        """Whether a newer Palemu has been installed under this window; if so the banner says so,
        and offers to restart into it. finished_after: only once setup has also finished an update
        since then (its files are in place before it is done)."""
        have = updates.installed()
        if not updates.is_newer(have):
            return False
        if finished_after and updates.update_finished_at() < finished_after:
            return False
        if have != self.installed:
            self.installed = have
            self.newer = None
            self.banner.set_title("Palemu {} is installed".format(have))
            self.banner.set_button_label("Restart Palemu")
        self.banner.set_revealed(True)
        return True

    def _watch_install(self) -> None:
        """The update runs in its terminal: look every few seconds whether it has installed."""
        if self._watching:
            GLib.source_remove(self._watching)
        until = time.monotonic() + WATCH_FOR_S
        since = time.time()

        def look() -> bool:
            if self._installed_since(finished_after=since) or time.monotonic() > until:
                self._watching = 0
                return GLib.SOURCE_REMOVE
            return GLib.SOURCE_CONTINUE
        self._watching = GLib.timeout_add_seconds(WATCH_S, look)

    def restart_palemu(self) -> None:
        """Close the window and open it again, running the version installed now."""
        app = self.get_application()
        app.restart_after = True
        app.quit()
