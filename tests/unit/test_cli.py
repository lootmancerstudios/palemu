# SPDX-License-Identifier: GPL-3.0-or-later
"""Full UI startup restores Android's bars after an individual app was launched."""
import argparse
import contextlib
import io
import os
import select
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import dbus

from palemu import cli, client
from palemu.cli import common, inside, running


class FullUITest(unittest.TestCase):
    def test_start_and_show_restore_full_ui_unless_background(self):
        for command, background in ((running.cmd_start, False), (running.cmd_show, False), (running.cmd_start, True)):
            for state in ("STOPPED", "RUNNING", "FROZEN"):
                with self.subTest(command=command.__name__, background=background, state=state), \
                        mock.patch.object(running, "daemon") as daemon, \
                        mock.patch.object(common, "start_session"), \
                        mock.patch.object(common, "wait_state", return_value="RUNNING"), \
                        mock.patch.object(common, "platform_service") as platform, \
                        mock.patch.object(common, "statusbar_service", return_value=None):
                    daemon.return_value.get.return_value = {"state": state, "ip": "192.168.241.11"}
                    command(argparse.Namespace(id="1", background=background, wait=False, timeout=180))
                    if background:
                        platform.assert_not_called()
                    else:
                        platform.assert_called_once_with("1", timeout=180 if state == "STOPPED" else 60)
                        platform.return_value.setprop.assert_called_once_with("waydroid.active_apps", "Waydroid")
                        platform.return_value.settingsPutString.assert_called_once_with(2, "policy_control", "null*")


class FilesTest(unittest.TestCase):
    """A file that can't be read or written is an error message, not a traceback."""

    def fails(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as end:
            o = cli.parser().parse_args(list(argv))
            o.fn(o)
        self.assertEqual(end.exception.code, 1)
        return err.getvalue()

    def test_imports_and_exports(self):
        from palemu import macrostore as ms
        m = ms.Macro([(0, ["up", "p"])], name="A")
        ms.save(m)
        self.addCleanup(ms.delete, m.id)
        with tempfile.TemporaryDirectory() as d:
            binary = os.path.join(d, "x")
            with open(binary, "wb") as f:
                f.write(b"\xff\xfe\x00")
            self.assertIn("isn't a text file", self.fails("macros", "import", binary))
            self.assertIn("isn't a text file", self.fails("controls", "import", binary, "com.x.y"))
            self.assertIn("can't read", self.fails("macros", "import", os.path.join(d, "none")))
            self.assertIn("can't write", self.fails("macros", "export", "A", os.path.join(d, "no", "file")))


class AttachTest(unittest.TestCase):
    """`palemu logcat` into a pipe: a command of ours stands in for lxc-attach."""

    def start(self, code, **kw):
        me = "import sys; from palemu.cli.inside import _attach; sys.exit(_attach([sys.executable, '-c', sys.argv[1]]))"
        p = subprocess.Popen([sys.executable, "-c", me, code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             cwd=os.path.dirname(os.path.dirname(client.__file__)), **kw)

        def end():
            p.kill()
            p.wait()
            for f in (p.stdin, p.stdout, p.stderr):
                if f:
                    f.close()
        self.addCleanup(end)
        return p

    def test_a_log_that_never_ends_comes_as_it_is_written(self):
        p = self.start("import time; print('first', flush=True); time.sleep(60)", stdin=subprocess.PIPE)
        self.assertTrue(select.select([p.stdout], [], [], 20)[0], "nothing came")
        self.assertEqual(p.stdout.readline(), b"first\n")

    def test_it_ends_when_nobody_reads_on(self):
        p = self.start("import time\nwhile True: print('x' * 999, flush=True); time.sleep(0.01)",
                       stdin=subprocess.DEVNULL)
        self.assertTrue(select.select([p.stdout], [], [], 20)[0], "nothing came")
        p.stdout.close()
        self.assertEqual(p.wait(30), 141)

    def test_input_output_errors_and_the_exit_code_pass(self):
        p = self.start("import sys; print(sys.stdin.read().upper()); print('oops', file=sys.stderr); sys.exit(5)",
                       stdin=subprocess.PIPE)
        out, err = p.communicate(b"hello", 30)
        self.assertEqual((out, err, p.returncode), (b"HELLO\n", b"oops\n", 5))


class DaemonGoneTest(unittest.TestCase):
    def error(self, name, text="raw words"):
        return dbus.DBusException(text, name="org.freedesktop.DBus.Error." + name)

    def daemon(self, *answers):
        """A Daemon whose List gives answers in turn."""
        bus = mock.Mock()
        with mock.patch.object(client.dbus, "Interface") as interface:
            d = client.Daemon(bus)
        interface.return_value.List.side_effect = answers
        return d, bus, interface

    def test_a_call_finds_the_daemon_that_was_started_since(self):
        d, bus, interface = self.daemon(self.error("ServiceUnknown"), "fine")
        with mock.patch.object(client.dbus, "Interface", interface):
            self.assertEqual(d.call("List"), "fine")
        self.assertEqual(bus.get_object.call_count, 2)

    def test_a_call_the_daemon_may_have_had_isnt_sent_twice(self):
        d, bus, _ = self.daemon(self.error("NoReply"), "fine")
        with self.assertRaisesRegex(client.DaemonError, "didn't answer"):
            d.call("List")
        self.assertEqual(bus.get_object.call_count, 1)

    def test_the_words_of_d_bus_are_never_shown(self):
        for name in ("NoReply", "Timeout", "Disconnected", "ServiceUnknown", "NameHasNoOwner"):
            with self.subTest(name=name):
                self.assertNotIn("raw", client.error_text(self.error(name)))
        self.assertEqual(client.error_text(self.error("Failed", "Traceback\n  x\nno space left\n")), "no space left")


if __name__ == "__main__":
    unittest.main()
