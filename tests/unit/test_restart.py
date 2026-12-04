# SPDX-License-Identifier: GPL-3.0-or-later
"""Full restarts run stop/start in order, outside the instance session."""
import sys
import unittest
from unittest import mock

from palemu import client
from palemu.gui.backend import Backend

try:
    from palemu.gui import actions, window
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    actions = None


class RestartTest(unittest.TestCase):
    def test_start_waits_for_stop_and_failures_reach_the_caller(self):
        for stop_ok, start_ok in ((True, True), (False, True), (True, False)):
            with self.subTest(stop_ok=stop_ok, start_ok=start_ok):
                backend = Backend.__new__(Backend)
                backend.run_cli = mock.Mock()
                done = mock.Mock()
                backend.restart("0", done)
                self.assertEqual(backend.run_cli.call_args.args[0], ["stop", "0"])
                done.assert_not_called()
                backend.run_cli.call_args.args[1](stop_ok, "stop output")
                if stop_ok:
                    self.assertEqual(backend.run_cli.call_count, 2)
                    self.assertEqual(backend.run_cli.call_args.args[0], ["start", "0"])
                    done.assert_not_called()
                    backend.run_cli.call_args.args[1](start_ok, "start output")
                    done.assert_called_once_with(start_ok, "start output")
                else:
                    self.assertEqual(backend.run_cli.call_count, 1)
                    done.assert_called_once_with(False, "stop output")

    @unittest.skipIf(actions is None, "needs GTK 4 and libadwaita")
    def test_main_window_restart_keeps_the_row_busy_and_says_why_it_failed(self):
        w = mock.Mock(spec=["toast", "refresh", "backend", "busy", "set_busy"])
        w.busy = set()
        w.set_busy.side_effect = lambda iid, on: (w.busy.add if on else w.busy.discard)(iid)
        w._cli = window.MainWindow._cli.__get__(w)
        restart = actions.ActionsMixin.restart.__get__(w)
        restart({"id": "3", "name": "Rom #3"})
        restart({"id": "3", "name": "Rom #3"})          # under way already: not twice
        w.backend.restart.assert_called_once()
        w.backend.run_cli.assert_not_called()
        self.assertEqual(w.busy, {"3"})
        iid, done = w.backend.restart.call_args.args
        self.assertEqual(iid, "3")
        done(False, "")
        self.assertEqual(w.busy, set())
        w.toast.assert_called_once_with("Failed to restart Rom #3")
        w.refresh.assert_called_once_with()

    def test_settings_action_uses_existing_app_or_an_independent_unit(self):
        for restart in (False, True):
            for state in ("cold", "warm", "quitting", "unavailable"):
                with self.subTest(restart=restart, state=state), \
                        mock.patch.object(client.dbus, "SessionBus") as session_bus, \
                        mock.patch.object(client, "run_unit") as run_unit:
                    bus = session_bus.return_value
                    bus.name_has_owner.return_value = state != "cold"
                    if state == "unavailable":
                        session_bus.side_effect = client.dbus.DBusException("No session bus")
                    client.open_settings("1", restart=restart)
                    if state in ("warm", "quitting"):
                        self.assertEqual(bus.call_async.call_args.args[5],
                                         ("restart" if restart else "open", ["1"], {}))
                        run_unit.assert_not_called()
                        if state == "quitting":
                            bus.call_async.call_args.args[7](client.dbus.DBusException("App exited"))
                    if state != "warm":
                        run_unit.assert_called_once_with(
                            "settings-1", "palemu settings for 1",
                            [sys.executable, "-P", "-m", "palemu.gui.settings"]
                            + (["--restart"] if restart else []) + ["1"])


if __name__ == "__main__":
    unittest.main()
