# SPDX-License-Identifier: GPL-3.0-or-later
"""A device that stops by itself, or doesn't start, says so and why; the check's window."""
import contextlib
import io
import types
import unittest
from unittest import mock

from palemu import cli, client
from palemu.cli import common
from palemu.daemon import lifecycle, watcher
from palemu.session import main as session_main

from .test_daemon import manager

try:
    from gi.repository import Gdk, Gtk
    from palemu.gui import check, google, reporting, trouble
    DISPLAY = Gtk.init_check() and Gdk.Display.get_default() is not None
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    check = None
    DISPLAY = False


class DaemonTest(unittest.TestCase):
    def setUp(self):
        self.m = manager()
        self.m.sessions["1"] = {"session": {}, "uid": 1000}
        self.m.run_logged = mock.Mock()
        self.order = mock.Mock()
        self.m.InstanceFailed, self.m.StateChanged = self.order.failed, self.order.state
        p = mock.patch.object(watcher, "list_ids", return_value=["1"])
        p.start()
        self.addCleanup(p.stop)

    def stopped(self, reason):
        self.m.known["1"] = "RUNNING"
        with mock.patch.object(self.m, "_stop_reason", return_value=reason):
            self.m._on_observed("1", "STOPPED")

    def test_a_crash_is_told_before_the_stop_the_session_quits_on(self):
        self.stopped("")
        self.assertEqual(self.order.mock_calls, [mock.call.failed("1", "crash", ""), mock.call.state("1", "STOPPED")])

    def test_turned_off_inside_android_is_no_trouble(self):
        self.stopped("shutdown")
        self.assertEqual(self.order.mock_calls, [mock.call.state("1", "STOPPED")])

    def test_without_a_session_there_is_nobody_to_tell(self):
        self.m.sessions.clear()
        self.stopped("")
        self.order.failed.assert_not_called()

    def test_a_stop_we_are_making_is_no_trouble(self):
        self.m.transient["1"] = "STOPPING"
        self.stopped("")
        self.order.failed.assert_not_called()

    def test_a_restart_that_fails_says_how_before_the_stop(self):
        queued = []
        self.m.start_helper = self.m.stop_helper = self.m._close_key_fd = mock.Mock()
        self.m.hosts = self.m.images_in_use = mock.Mock()
        self.m.state = mock.Mock(return_value="STOPPED")
        with mock.patch.object(lifecycle.GLib, "idle_add", side_effect=lambda f, *a: queued.append((f, a))), \
                mock.patch.object(lifecycle, "Instance"), mock.patch.object(lifecycle, "container") as container:
            container.start.side_effect = RuntimeError("no space left")
            with self.assertRaises(RuntimeError):
                self.m._restart("1")
            queued = queued[1:]             # the STARTING
            with mock.patch("palemu.daemon.core.lxc_state", return_value="STOPPED", create=True):
                for f, a in queued:
                    f(*a)
        self.assertEqual(self.order.mock_calls[0], mock.call.failed("1", "again", "no space left"))
        self.assertEqual(self.order.mock_calls[1][0], "state")


class SessionTest(unittest.TestCase):
    def run_session(self, run, failure=None):
        session = mock.Mock(failure=failure)
        session.run.side_effect = run
        with mock.patch.object(session_main, "Session", return_value=session), \
                mock.patch.object(session_main.time, "sleep"), mock.patch.object(session_main.logging, "basicConfig"), \
                mock.patch.object(session_main, "open_trouble") as tell:
            return session_main.main("1"), tell

    def test_a_normal_end_says_nothing(self):
        code, tell = self.run_session(None)
        self.assertEqual(code, 0)
        tell.assert_not_called()

    def test_a_crash_is_told_once_the_session_has_ended(self):
        code, tell = self.run_session(None, ("crash", ""))
        self.assertEqual(code, 0)
        tell.assert_called_once_with("1", "crash", "")

    def test_a_failed_start_is_told_in_its_own_words(self):
        for error, words in ((RuntimeError("no Wayland socket"), "no Wayland socket"),
                             (OSError("disk on fire"), "OSError: disk on fire")):
            with self.subTest(error=error), self.assertLogs(session_main.log, "ERROR") as logs:
                code, tell = self.run_session(error)
                self.assertEqual(code, 1)
                tell.assert_called_once_with("1", "start", words)
                self.assertIn(words, logs.output[0])

    def test_only_our_own_device_and_only_when_not_stopping(self):
        s = session_main.Session.__new__(session_main.Session)
        s.iid, s.stopping, s.failure = "1", False, None
        s.on_failed("2", "crash", "")
        self.assertIsNone(s.failure)
        s.stopping = True
        s.on_failed("1", "crash", "")
        self.assertIsNone(s.failure)
        s.stopping = False
        with self.assertLogs(session_main.log, "ERROR"):
            s.on_failed("1", "loop", "")
        self.assertEqual(s.failure, ("loop", ""))


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, common, "from_menu", "")

    def die(self, **kw):
        with mock.patch.object(common, "open_trouble") as tell, contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit):
            common.die("no daemon", **kw)
        self.assertEqual(err.getvalue(), "error: no daemon\n")
        return tell

    def test_in_a_terminal_the_error_is_only_printed(self):
        self.die().assert_not_called()

    def test_from_a_launcher_a_dialog_says_it_too(self):
        common.from_menu = "3"
        self.die().assert_called_once_with("3", "command", "no daemon")
        self.die(told=True).assert_not_called()

    def test_the_launchers_option_reaches_the_command(self):
        with mock.patch.object(cli, "resolve_refs", side_effect=client.DaemonError("gone")), \
                mock.patch.object(common, "open_trouble") as tell, contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            cli.main(["--from-menu", "app", "launch", "3", "com.example"])
        tell.assert_called_once_with("3", "command", "gone")

    def test_a_failed_start_gives_the_reason(self):
        d = mock.Mock()
        d.get.return_value = {"state": "STOPPED"}
        with mock.patch.multiple(common, start_session=mock.DEFAULT, wait_state=mock.Mock(return_value="STOPPED")), \
                mock.patch("palemu.cli.checkup.why_not", return_value="no space left"), \
                contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            common.ensure_running(d, "3")
        self.assertEqual(err.getvalue(), "error: #3 didn't start: no space left (more: palemu log 3)\n")

    def test_the_dialog_gets_a_unit_of_its_own(self):
        with mock.patch.object(client, "run_unit") as run:
            client.open_trouble("3", "start", "-x $HOME " + "y" * 2000)
        name, _title, argv = run.call_args.args
        self.assertEqual(name, "trouble-3")
        self.assertIn("--id=3", argv)
        self.assertIn("--why=start", argv)
        self.assertTrue(argv[-1].startswith("--detail=-x HOME y"))      # systemd-run would fill $HOME in
        self.assertLessEqual(len(argv[-1]), len("--detail=") + client.DETAIL_MAX)


DOCTOR = """[--]   Palemu 0.7.19
  [ok]   cgroup v2
  [!!]   no erofs module: Android 16 and 17's images can't run
  [!!]   a warning
from the daemon
  [!!]   your firewall blocks devices' network (ufw). To let devices through, run: x

3 things to fix: the lines marked [!!] above."""


@unittest.skipIf(check is None, "needs GTK 4 and libadwaita")
class WindowsTest(unittest.TestCase):
    def test_doctors_lines(self):
        found = check.parse("  " + DOCTOR)
        self.assertEqual([k for k, _ in found], ["--", "ok", "!!", "!!", "!!"])
        self.assertEqual(found[3][1], "a warning\nfrom the daemon")
        self.assertTrue(found[4][1].startswith(check.FIREWALL))
        self.assertEqual(check.summary(found)[0], "3 things to fix")
        self.assertEqual(check.summary(found[:3])[0], "1 thing to fix")
        self.assertEqual(check.summary(found[:2])[0], "Everything Palemu needs is here")
        self.assertEqual(check.summary(check.parse("Traceback: oops"))[0], "The check didn't finish")

    def test_doctor_still_writes_the_firewall_line_the_window_looks_for(self):
        import inspect
        from palemu.cli import doctor
        self.assertIn('"' + check.FIREWALL, inspect.getsource(doctor))

    def choose(self, why, what):
        o = types.SimpleNamespace(id="3", why=why, detail="no space left")
        answers = []
        with mock.patch.object(trouble, "Adw") as adw, mock.patch.object(trouble, "present_alone"), \
                mock.patch.object(trouble, "run_unit") as run, mock.patch.object(trouble.subprocess, "run") as stop, \
                mock.patch.object(trouble.reporting, "save") as save, \
                mock.patch.object(trouble, "device_name", return_value="Farm"):
            trouble.ask(o, answers.append)
            shown = adw.AlertDialog.call_args.kwargs
            adw.AlertDialog.return_value.connect.call_args.args[1](None, what)
        return shown, answers, run, stop, save

    def test_every_reason_names_the_device_and_gives_the_error(self):
        for why in trouble.REASONS:
            with self.subTest(why=why):
                shown, *_ = self.choose(why, "close")
                self.assertIn("“Farm”", shown["heading"])
                self.assertTrue(shown["body"].endswith("No space left"))

    def test_start_again(self):
        _, answers, run, stop, _ = self.choose("crash", "start")
        self.assertEqual(run.call_args.args[2][-3:], ["--from-menu", "start", "3"])
        stop.assert_not_called()
        self.assertEqual(answers, ["start"])

    def test_a_stuck_device_is_stopped_first(self):
        _, _, run, stop, _ = self.choose("stuck", "start")
        self.assertEqual(stop.call_args.args[0][-2:], ["stop", "3"])
        run.assert_called_once()

    def test_the_dialogs_process_lasts_until_the_report_is_saved(self):
        _, answers, run, _, save = self.choose("crash", "report")
        self.assertEqual(answers, [])
        save.call_args.args[1]()
        self.assertEqual(answers, ["report"])
        run.assert_not_called()

    @unittest.skipUnless(DISPLAY, "needs a display")
    def test_the_windows_build(self):
        run = mock.Mock()
        dlg = check.CheckDialog(run, mock.Mock())
        run.call_args.args[1](False, DOCTOR)
        self.assertTrue(dlg.again.get_sensitive())
        run.call_args.args[1](False, "")
        self.assertIn("palemu-report.txt", reporting.saved("/home/x/palemu-report.txt").get_body())
        self.assertIn("{}", google.BODY)


if __name__ == "__main__":
    unittest.main()
