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

from ..client import SETTINGS_NAME as APP_ID  # noqa: E402
from .. import updates  # noqa: E402
from ..instance import ACTIVE  # noqa: E402
from .adwcompat import present_alone  # noqa: E402
from .backend import Backend  # noqa: E402
from .dialogs import InstanceDialog, restart_dialog, save_settings  # noqa: E402
from .location import LocationWindow  # noqa: E402
from .macros import MacrosWindow  # noqa: E402
from .voice import open_voice_window  # noqa: E402
from .widgets import APP_ID as MANAGER_ID  # noqa: E402

# What the device toolbar asks for (client.open_tool) is one of our D-Bus actions. Each but "open"
# is a command-line option too, for the first start; the first of them given wins
OPTIONS = (("restart", "Restart the instance"), ("macros", "Open the instance's macros"),
           ("location", "Open the instance's location"), ("voice", "Open voice typing"))
# The actions that open a window: its class (None: the device's settings dialog), and what to say
# when the device's info can't be had
WINDOWS = {"open": (None, "Could not open the settings"),
           "macros": (MacrosWindow, "Could not open the macros"),
           "location": (LocationWindow, "Could not open the location")}


class SettingsApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.actions = {name: (lambda iid, name=name: self.open_window(name, iid)) for name in WINDOWS}
        self.actions["restart"] = self.restart
        self.actions["voice"] = lambda _iid: self.open_voice()
        self.windows = {}       # (action, instance id) -> the window it opened; None while its info is on the way
        self.busy = 0           # saves, restarts and error messages under way
        self.restarting = set()
        for name, about in OPTIONS:
            self.add_main_option(name, 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE, about, None)

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        self.hold()             # runs on without a window, until quit_if_idle
        self.backend = Backend(self.quit_if_idle)       # called when an instance starts or stops
        for name, cb in self.actions.items():
            a = Gio.SimpleAction.new(name, GLib.VariantType.new("s"))
            a.connect("activate", lambda _a, iid, cb=cb: cb(iid.get_string()))
            self.add_action(a)

    def do_command_line(self, cmd) -> int:
        """`python -m palemu.gui.settings [--restart|--macros|--location|--voice] ID...`: open each
        device's settings (or its macros, its location; voice typing), or restart it."""
        opts = cmd.get_options_dict()
        action = self.actions[next((name for name, _about in OPTIONS if opts.contains(name)), "open")]
        for iid in cmd.get_arguments()[1:]:
            action(iid)
        return 0

    def open_window(self, action: str, iid: str) -> None:
        """The device's window for that action (WINDOWS): raised if open, else fetched and shown."""
        key = (action, iid)
        if key in self.windows:
            win = self.windows[key]
            if isinstance(win, Adw.Dialog):
                win.present(None)       # already open: raise it
            elif win:
                win.present()
            return
        self.windows[key] = None
        cls, failure = WINDOWS[action]

        def closed():
            self.windows.pop(key, None)
            # once it has gone: quit_if_idle may quit at once, too early for a close-request handler
            GLib.idle_add(lambda: (self.quit_if_idle(), False)[1])

        def got(info):
            self.windows[key] = self._settings(info, closed) if cls is None else self._tool(cls, iid, info, closed)

        def failed(msg):
            self.windows.pop(key, None)
            self.alert(failure, msg)
        self.backend.call("Get", iid, ok=got, fail=failed, timeout=30)

    def open_voice(self) -> None:
        """The Voice typing window (voice.py): one for every device, whichever asked."""
        open_voice_window(self, self.windows, closed=lambda: GLib.idle_add(lambda: (self.quit_if_idle(), False)[1]))

    def _settings(self, info: dict, closed: Callable[[], None]) -> InstanceDialog:
        dlg = InstanceDialog("edit", lambda _iid, values: self.save(info, values, dlg.answer), info=info,
                             count_running=self.count_running)
        dlg.connect("closed", lambda *_: closed())
        present_alone(dlg)
        return dlg

    def _tool(self, cls: type, iid: str, info: dict, closed: Callable[[], None]) -> Adw.Window:
        """The Macros window (macros.py) or the Location window (location.py), in this app."""
        win = cls(iid, info["name"], self)
        win.connect("close-request", lambda *_: closed() or False)
        win.present()
        return win

    def count_running(self, then: Callable[[int], None]) -> None:
        """then(how many devices run), for a settings window's Update dialog; then(0) if unknown."""
        self.backend.call("List", ok=lambda items: then(sum(1 for i in items if i["state"] in ACTIVE)),
                          fail=lambda _m: then(0), timeout=30)

    def quit_if_idle(self) -> None:
        """Quit once no window or message is open and no device runs: a running one's toolbar may want
        us again. After an update quit all the same: the next click starts the version installed."""
        if self.windows or self.busy:
            return
        if updates.is_newer(updates.installed()):
            self.quit()
            return

        def listed(items):
            if not (self.windows or self.busy or any(i["state"] in ACTIVE for i in items)):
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

    def save(self, before: dict, values: dict, answer: Callable[..., bool]) -> None:
        """Save what a settings dialog gives; answer: the dialog's (widgets.Dialog.answer)."""
        self.busy += 1

        def ok(restart, refused):
            answer()
            if refused:
                self.alert("Not turned on", refused, lambda: self.saved(before["id"], restart))
            else:
                self.saved(before["id"], restart)

        def fail(msg):
            if answer(msg):
                self.done()
            else:
                self.alert("Could not save the settings", msg, self.done)
        save_settings(self.backend, before, values, ok, fail)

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
