# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings windows and full restarts from the instance toolbar, in one background process.

The first click starts it, in a unit of its own (client.open_settings). Later clicks reach it over
D-Bus, so their window opens at once instead of after a new GTK process's ~0.3 s start. It quits
once no instance is running and none of its windows is open.
"""
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
import dbus.mainloop.glib  # noqa: E402
from typing import Callable, Optional
from gi.repository import Adw, Gio, GLib  # noqa: E402

from ..instance import ACTIVE  # noqa: E402
from .adwcompat import present_alone  # noqa: E402
from .backend import Backend  # noqa: E402
from .confirm import APP_ID as MANAGER_ID  # noqa: E402
from .dialogs import InstanceDialog, restart_dialog, save_settings  # noqa: E402
from .location import open_window as open_location  # noqa: E402
from .macros import open_window as open_macros  # noqa: E402

APP_ID = "com.palemu.Palemu.Settings"     # client.SETTINGS_NAME


class SettingsApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.windows = {}       # instance id -> its InstanceDialog; None while its info is on the way
        self.macro_windows = {}  # instance id -> its MacrosWindow; None while its info is on the way
        self.location_windows = {}  # instance id -> its LocationWindow; the same
        self.busy = 0           # saves, restarts and error messages under way
        self.restarting = set()
        self.add_main_option("restart", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Restart the instance", None)
        self.add_main_option("macros", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Open the instance's macros", None)
        self.add_main_option("location", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Open the instance's location", None)

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self.hold()             # runs on without a window, until quit_if_idle
        self.backend = Backend(self.quit_if_idle)       # called when an instance starts or stops
        for name, cb in (("open", self.open), ("restart", self.restart), ("macros", self.macros),
                         ("location", self.location)):
            a = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            a.connect("activate", lambda _a, iid, cb=cb: cb(iid.get_string()))
            self.add_action(a)

    def do_command_line(self, cmd) -> int:
        """`python -m palemu.gui.settings [--restart] ID...`: open each device's settings, or restart it."""
        opts = cmd.get_options_dict()
        action = (self.restart if opts.contains("restart") else self.macros if opts.contains("macros")
                  else self.location if opts.contains("location") else self.open)
        for iid in cmd.get_arguments()[1:]:
            action(iid)
        return 0

    def open(self, iid: str) -> None:
        """The device's settings window: raised if open, else fetched and shown."""
        if iid in self.windows:
            if self.windows[iid]:
                self.windows[iid].present(None)         # already open: raise it
            return
        self.windows[iid] = None

        def failed(msg):
            self.windows.pop(iid, None)
            self.alert("Could not open the settings", msg)
        self.backend.call("Get", iid, ok=self.show, fail=failed, timeout=30)

    def show(self, info: dict) -> None:
        iid = info["id"]
        dlg = InstanceDialog("edit", lambda _iid, values: self.save(info, values), info=info,
                             count_running=self.count_running)
        self.windows[iid] = dlg
        dlg.connect("closed", lambda *_: (self.windows.pop(iid, None), self.quit_if_idle()))
        present_alone(dlg)

    def count_running(self, then: Callable[[int], None]) -> None:
        """then(how many devices run), for a settings window's Update dialog; then(0) if unknown."""
        self.backend.call("List", ok=lambda items: then(sum(1 for i in items if i["state"] in ACTIVE)),
                          fail=lambda _m: then(0), timeout=30)

    def macros(self, iid: str) -> None:
        """The device's Macros window (macros.py): raised if open, else shown."""
        self._tool(iid, self.macro_windows, open_macros, "Could not open the macros")

    def location(self, iid: str) -> None:
        """The device's Location window (location.py): raised if open, else shown."""
        self._tool(iid, self.location_windows, open_location, "Could not open the location")

    def _tool(self, iid: str, windows: dict, opener: Callable, failure: str) -> None:
        if iid in windows:
            if windows[iid]:
                windows[iid].present()
            return
        windows[iid] = None

        def got(info):
            def closed():
                windows.pop(iid, None)
                GLib.idle_add(lambda: (self.quit_if_idle(), False)[1])
            windows[iid] = opener(iid, info["name"], self, closed)

        def failed(msg):
            windows.pop(iid, None)
            self.alert(failure, msg)
        self.backend.call("Get", iid, ok=got, fail=failed, timeout=30)

    def quit_if_idle(self) -> None:
        """Quit once no window or message is open and no device runs: a running one's toolbar may want us again."""
        if self.windows or self.macro_windows or self.location_windows or self.busy:
            return

        def listed(items):
            if not (self.windows or self.macro_windows or self.location_windows or self.busy
                    or any(i["state"] in ACTIVE for i in items)):
                self.quit()
        self.backend.call("List", ok=listed, fail=lambda _m: self.quit(), timeout=30)

    def done(self) -> None:
        """A save, restart or error message is over."""
        self.busy -= 1
        self.quit_if_idle()

    def alert(self, heading: str, msg: str, then: Callable[[], None] = None) -> None:
        self.busy += 1
        lines = (msg or "").strip().splitlines()       # the CLI's error is its last line
        dlg = Adw.AlertDialog(heading=heading, body=lines[-1] if lines else "")
        dlg.add_response("close", "Close")
        dlg.connect("response", lambda *_: (then and then(), self.done()))
        present_alone(dlg)

    def save(self, before: dict, values: dict) -> None:
        self.busy += 1
        save_settings(self.backend, before, values, lambda restart: self.saved(before["id"], restart),
                      lambda m: self.alert("Could not save the settings", m, self.done))

    def saved(self, iid: str, needs_restart: bool) -> None:
        """Saved: offer a restart if a changed setting needs one and the device runs."""
        def got(info):          # its state now, and its new name
            if info["state"] in ACTIVE:
                present_alone(restart_dialog(info["name"], lambda: (self.restart(iid), self.done()), self.done))
            else:
                self.done()
        if needs_restart:
            self.backend.call("Get", iid, ok=got, fail=lambda _m: self.done(), timeout=30)
        else:
            self.done()

    def restart(self, iid: str) -> None:
        if iid in self.restarting:
            return
        self.restarting.add(iid)
        self.busy += 1

        def done(ok, out):
            self.restarting.discard(iid)
            if not ok:
                self.alert("Could not restart #{}".format(iid), out)
            self.done()

        def got(info):
            if info["state"] not in ACTIVE:
                return done(False, "The instance is no longer running.")
            self.backend.restart(iid, done)
        self.backend.call("Get", iid, ok=got, fail=lambda msg: done(False, msg), timeout=30)


def main(argv: Optional[list] = None) -> int:
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    # Its windows have no application of their own: the prgname is their app id, which gives them
    # the manager's icon in the dock
    GLib.set_prgname(MANAGER_ID)
    return SettingsApp().run(sys.argv[:1] + (sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
