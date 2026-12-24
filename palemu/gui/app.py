# SPDX-License-Identifier: GPL-3.0-or-later
"""GTK4/libadwaita instance manager."""
import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
import dbus.mainloop.glib  # noqa: E402
from gi.repository import Adw, Gio, GLib  # noqa: E402

from .widgets import APP_ID  # noqa: E402


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None
        self.voice_windows = {}       # the Voice typing window, while open (voice.open_voice_window)
        self.restart_after = False    # set by the update banner: start again once closed, as installed now

    def do_activate(self) -> None:
        """One main window, with the app menu's actions, raised on each activation."""
        if self.win is None:
            from .window import MainWindow
            self.win = MainWindow(self)
            for name, cb in (("start-all", self.win.start_all), ("stop-all", self.win.stop_all),
                             ("update-images", self.win.update_images), ("about", self.about),
                             ("import", self.win.import_device), ("voice", self.voice),
                             ("check-computer", self.check_computer), ("report", self.report),
                             ("uninstall", self.win.uninstall)):
                a = Gio.SimpleAction.new(name, None)
                a.connect("activate", lambda _a, _p, cb=cb: cb())
                self.add_action(a)
            check = Gio.SimpleAction.new("check-updates", None)
            check.connect("activate", lambda *_: self.win.check_updates(force=True))
            self.add_action(check)
            from .. import updates
            auto = Gio.SimpleAction.new_stateful("update-checks", None, GLib.Variant.new_boolean(updates.checking()))
            auto.connect("change-state", self._update_checks)
            self.add_action(auto)
            self.set_accels_for_action("app.quit", ["<Ctrl>q"])
            q = Gio.SimpleAction.new("quit", None)
            q.connect("activate", lambda *_: self.quit())
            self.add_action(q)
        self.win.present()

    def _update_checks(self, action: Gio.SimpleAction, value: GLib.Variant) -> None:
        action.set_state(value)
        self.win.set_update_checks(value.get_boolean())

    def voice(self) -> None:
        from .voice import open_voice_window
        open_voice_window(self, self.voice_windows)

    def check_computer(self) -> None:
        from .check import CheckDialog
        CheckDialog(self.win.backend.run_cli, self.win.toast).present(self.win)

    def report(self) -> None:
        from .reporting import save
        save(self.win)

    def about(self) -> None:
        from .about import about_dialog
        about_dialog().present(self.win)


def main() -> int:
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    app = Application()
    rc = app.run(sys.argv[:1])
    if app.restart_after:
        restart()
    return rc


def restart(execv=os.execv) -> None:
    """Start this window again, the same way it was started, with the files installed now. run()
    has returned: the app has already let go of its name on the session bus."""
    execv(sys.executable, list(sys.orig_argv))


if __name__ == "__main__":
    sys.exit(main())
