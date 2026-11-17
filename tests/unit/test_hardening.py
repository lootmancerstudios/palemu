"""Guards between Android (untrusted), the instance owner and root on the host."""
import os
import tempfile
import threading
import types
import unittest
from unittest import mock

from waydroid_manager.daemon import util
from waydroid_manager.instance import ADMIN_SETTINGS, validate_prop, validate_setting
from waydroid_manager.session import desktop, services

from waydroid_manager.daemon import main

from .test_daemon import manager, now


class AdminSettingsTest(unittest.TestCase):
    def test_only_root_turns_them_on(self):
        for key in ADMIN_SETTINGS:
            with self.assertRaises(ValueError):
                validate_setting(key, "true", trusted=False)
            self.assertEqual(validate_setting(key, "on", trusted=True), "true")

    def test_anyone_turns_them_off(self):
        for key in ADMIN_SETTINGS:
            self.assertEqual(validate_setting(key, "false", trusted=False), "false")

    def test_other_settings_are_untouched(self):
        self.assertEqual(validate_setting("zoom", "80", trusted=False), "80")


class SetConfigAdminTest(unittest.TestCase):
    def setUp(self):
        self.m = manager()
        self.m.load = mock.Mock(return_value=types.SimpleNamespace(id="1", owner_uid=1000))
        self.m.caller = mock.Mock(return_value=1000)
        self.m.check_android = mock.Mock()
        self.cur = mock.Mock(cfg={"properties": {}})
        for p in (mock.patch.object(main.Instance, "load", return_value=self.cur),
                  mock.patch.object(main.container, "android_of", return_value="13"),
                  mock.patch.object(main.GLib, "idle_add", side_effect=now)):
            p.start()
            self.addCleanup(p.stop)

    def test_owner_cannot_enable_root(self):
        done = threading.Event()
        err = mock.Mock(side_effect=lambda e: done.set())
        self.cur.set.side_effect = lambda k, v, trusted=True: validate_setting(k, v, trusted)
        self.m.SetConfig("1", {"root": "true"}, ":1.2", mock.Mock(), err)
        self.assertTrue(done.wait(5))
        self.assertIn("only be turned on by root", str(err.call_args[0][0]))
        self.cur.save.assert_not_called()


class ProtectedPropsTest(unittest.TestCase):
    def test_case_does_not_bypass(self):
        for k in ("RO.DEBUGGABLE", "Ro.Secure", "SERVICE.ADB.ROOT"):
            with self.assertRaises(ValueError):
                validate_prop(k, "1")


class BeneathTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.root = os.path.join(self.d.name, "rootfs")
        self.outside = os.path.join(self.d.name, "host-etc")
        os.makedirs(self.root)
        os.makedirs(self.outside)

    def test_makes_missing_directories(self):
        self.assertEqual(util.beneath(self.root, "vendor/lib64/egl"), os.path.join(self.root, "vendor/lib64/egl"))
        self.assertTrue(os.path.isdir(os.path.join(self.root, "vendor/lib64/egl")))

    def test_refuses_a_planted_symlink(self):
        os.symlink(self.outside, os.path.join(self.root, "vendor"))
        for rel in ("vendor", "vendor/lib/egl", "/vendor/lib64/egl"):
            with self.assertRaises(PermissionError):
                util.beneath(self.root, rel)
        self.assertEqual(os.listdir(self.outside), [])      # nothing made through the link

    def test_file_target(self):
        os.makedirs(os.path.join(self.root, "vendor"))
        path = util.beneath(self.root, "vendor/waydroid.prop", create_dir=False)
        self.assertEqual(path, os.path.join(self.root, "vendor/waydroid.prop"))
        self.assertFalse(os.path.exists(path))              # not made: bind_file creates it
        os.symlink(os.path.join(self.outside, "shadow"), path)
        with self.assertRaises(PermissionError):
            util.beneath(self.root, "vendor/waydroid.prop", create_dir=False)


class DesktopEntryTest(unittest.TestCase):
    LAUNCHER = ["android.intent.category.LAUNCHER"]

    def test_package_names(self):
        for ok in ("com.example.app", "org.a_b.C9"):
            self.assertTrue(desktop.valid_package(ok))
        for bad in ("x\nExec=sh -c id", "../../evil.app", "com.example/../x", "a", "com.ex ample",
                    "com.ex%ample", "", None, "1com.example"):
            self.assertFalse(desktop.valid_package(bad))

    def test_injected_package_gets_no_entry(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(desktop.paths, "user_applications_dir", return_value=d):
            app = {"packageName": "x.y\nExec=sh -c 'touch /tmp/pwned'", "name": "Evil",
                   "categories": self.LAUNCHER}
            desktop.write_app_entry("1", "One", app, d)
            self.assertEqual([f for f in os.listdir(d) if f.endswith(".desktop")], [])

    def test_name_cannot_add_keys(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(desktop.paths, "user_applications_dir", return_value=d):
            app = {"packageName": "org.example", "name": "Ex\nExec=evil\r\x1b", "categories": self.LAUNCHER}
            desktop.write_app_entry("1", "One\nX", app, d)
            with open(os.path.join(d, "waydroid-manager.1.org.example.desktop")) as f:
                lines = f.read().splitlines()
            self.assertEqual(sum(1 for line in lines if line.startswith("Exec=")), 1)
            self.assertFalse(any("\x1b" in line for line in lines))


class ClipboardTest(unittest.TestCase):
    def service(self, mode, focused):
        handlers = {}
        iface = types.SimpleNamespace(SERVICE_NAME="clipboard", INTERFACE="i",
                                      TRANSACTION_sendClipboardData=1, TRANSACTION_getClipboardData=2)
        tools = types.SimpleNamespace(interfaces=types.SimpleNamespace(IClipboard=iface))
        with mock.patch.object(services.stock, "tools", return_value=tools), \
                mock.patch.object(services.shutil, "which", return_value="/usr/bin/x"), \
                mock.patch.object(services, "BinderService",
                                  side_effect=lambda sm, n, i, h: handlers.setdefault("h", h)):
            svc = services.clipboard_service(None, mode=mode, focused=lambda: focused)
        return svc and handlers["h"]

    def read(self, handler):
        reply = mock.Mock()
        ran = types.SimpleNamespace(returncode=0, stdout=b"hunter2")
        with mock.patch.object(services.subprocess, "run", return_value=ran) as run:
            handler(2, None, reply)
        return reply.append_string16.call_args[0][0], run.called

    def test_focus_mode_hides_the_clipboard_in_the_background(self):
        self.assertEqual(self.read(self.service("focus", False)), ("", False))

    def test_focus_mode_shares_while_focused(self):
        self.assertEqual(self.read(self.service("focus", True)), ("hunter2", True))

    def test_always(self):
        self.assertEqual(self.read(self.service("always", False))[0], "hunter2")

    def test_off(self):
        self.assertIsNone(self.service("off", True))


if __name__ == "__main__":
    unittest.main()
