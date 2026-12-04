# SPDX-License-Identifier: GPL-3.0-or-later
"""Uninstalling Palemu from the main window's menu, through the uninstaller install.sh left."""
import os

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from .. import paths  # noqa: E402
from .listrows import ACTIVE  # noqa: E402
from .rootcmd import pkexec  # noqa: E402
from .widgets import confirm, notice  # noqa: E402

# install.sh puts the uninstaller next to the package (PREFIX/lib/palemu/)
UNINSTALL_SCRIPT = os.path.join(os.path.dirname(paths.PKG_DIR), "uninstall.sh")
SHOWN_LINES = 8             # of a failed uninstall's output


class UninstallMixin:
    """Asks, runs the uninstaller as root, and says how it went."""

    def uninstall(self) -> None:
        running = [i for i in self.instances if i.get("state") in ACTIVE]
        body = ("Removes the program, its background service and the instances' app grid entries. "
                "Your normal Waydroid is not touched.\n\nYou will be asked for an administrator password.")
        if running:
            body += " Running instances will be stopped."
        purge = Gtk.CheckButton(label="Also delete all instances and their Android data")
        confirm(self, "Uninstall Palemu?", body, "Uninstall", lambda: self._uninstall_now(purge.get_active()),
                extra=purge)

    def _uninstall_now(self, purge: bool) -> None:
        def done(status, out):
            if status is None:
                self.toast("Uninstall cancelled")
            elif status == 0:
                notice(self, "Palemu was uninstalled",
                       "Instances and their data were deleted." if purge else
                       "Your instances were kept in /var/lib/palemu. Reinstall to use them again.",
                       on_close=lambda: self.get_application().quit())
            else:
                lines = out.strip().splitlines()
                notice(self, "Uninstall failed", "\n".join(lines[-SHOWN_LINES:]) or "exit status {}".format(status))
        error = pkexec([UNINSTALL_SCRIPT] + (["--purge"] if purge else []), done)
        if error:
            self.toast("Could not run the uninstaller: " + error)
        else:
            self.toast("Uninstalling…")
