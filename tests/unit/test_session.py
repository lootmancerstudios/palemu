# SPDX-License-Identifier: GPL-3.0-or-later
"""Session startup and toolbar action delegation."""
import os
import tempfile
import time
import unittest
from unittest import mock

from palemu.instance import Instance
from palemu.session import main, nested, window


class ProxyStartupTest(unittest.TestCase):
    def test_restart_delegates_to_the_independent_settings_app(self):
        session = main.Session.__new__(main.Session)
        session.iid = "1"
        asked = []
        session._ask = lambda attr, module, on_answer, args, on_error=None: asked.append((args, on_answer))
        with mock.patch.object(window, "open_settings") as settings:
            session.handle_proxy_event("action restart")
            (args, answer), = asked
            self.assertEqual(args, ("--what", "restart"))
            answer("cancel")
            settings.assert_not_called()
            answer("restart")
            settings.assert_called_once_with("1", restart=True)

    def test_turning_asks_before_android_restarts(self):
        session = main.Session.__new__(main.Session)
        session.iid, session._async = "1", mock.Mock()
        inst = Instance.new("1", 1, 1000, "", {}, {})
        inst.cfg["instance"].update(width="720", height="1600")
        with mock.patch.object(window.Instance, "load", return_value=inst), \
                mock.patch.object(session, "confirm_restart") as ask:
            session.rotate()
            session._async.assert_not_called()
            what, do = ask.call_args.args
            self.assertEqual(what, "turn")
            do()
        self.assertEqual(dict(session._async.call_args.args[2]), {"width": "1600", "height": "720"})

    def test_eco_follows_the_sync_group(self):
        session = main.Session.__new__(main.Session)
        with mock.patch.object(session, "eco_apply") as eco:
            session.handle_proxy_event("sync changed")
        eco.assert_called_once_with()

    def test_stock_pointer_mode_follows_its_images(self):
        session = main.Session.__new__(main.Session)
        session.iid = "0"
        session.inst = Instance.new("0", 0, 1000, "", {}, {})   # config defaults to Android 13
        session.daemon = mock.Mock()
        for android in ("11", "13"):
            with self.subTest(android=android), tempfile.TemporaryDirectory() as runtime, \
                    tempfile.TemporaryFile() as stdout, \
                    mock.patch.object(main.paths, "user_runtime_dir", return_value=runtime), \
                    mock.patch.object(window, "color_scheme", return_value="dark"), \
                    mock.patch.object(main.GLib, "io_add_watch"), \
                    mock.patch.object(window.subprocess, "Popen") as popen:
                stdout.write(b"ready\n")
                stdout.seek(0)
                popen.return_value.stdout = stdout
                session.daemon.get.return_value = {"android": android}
                try:
                    session.start_proxy("/wayland-0")
                    self.assertEqual("--logical-pointer" in popen.call_args.args[0], android == "11")
                finally:
                    os.close(session.rotation_w)


class NestedWestonTest(unittest.TestCase):
    """On an X11 desktop the device's window is a Weston of its own."""

    def session(self):
        session = main.Session.__new__(main.Session)
        session.iid = "3"
        session.inst = Instance.new("3", 3, 1000, "", {}, {})
        return session

    def test_size_fits_the_x_screen(self):
        out = mock.Mock(stdout="screen #0:\n  dimensions:    1389x824 pixels (367x218 millimeters)\n")
        with mock.patch.object(nested.subprocess, "run", return_value=out):
            self.assertEqual(nested.nested_size(720, 1280), (417, 741))
            self.assertEqual(nested.nested_size(400, 300), (400, 300))   # never enlarged
            self.assertEqual(nested.nested_size(0, 0), (1250, 741))      # matching the display: 90% of it
        with mock.patch.object(nested.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(nested.nested_size(720, 1280), (720, 1280))
            self.assertEqual(nested.nested_size(0, 0), (1280, 720))

    def test_starts_weston_and_returns_its_socket(self):
        session = self.session()
        with tempfile.TemporaryDirectory() as xdg, tempfile.TemporaryDirectory() as cache, \
                mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": xdg}), \
                mock.patch.object(nested.shutil, "which", return_value="/usr/bin/weston"), \
                mock.patch.object(main.paths, "user_cache_dir", return_value=cache), \
                mock.patch.object(nested, "nested_size", return_value=(400, 700)), \
                mock.patch.object(nested.x11, "Display") as display, \
                mock.patch.object(nested.subprocess, "Popen") as popen:
            # another device's, one starting with ours, ours
            display.return_value.weston_windows.side_effect = [{0x10}, {0x10, 0x18, 0x20}]
            display.return_value.window_pid.side_effect = {0x18: 99, 0x20: popen.return_value.pid}.get
            sock = os.path.join(xdg, "palemu-3-weston")
            open(sock + ".lock", "w").close()                   # left by a Weston that died
            popen.return_value.poll.side_effect = lambda: open(sock, "w").close()
            self.assertEqual(session.start_nested(), sock)
            argv = popen.call_args.args[0]
            self.assertIn("--socket=palemu-3-weston", argv)
            self.assertIn("--backend=x11", argv)
            self.assertIn("--width=400", argv)
            self.assertFalse(os.path.exists(sock + ".lock"))
            self.assertEqual(session.xwin, 0x20)
            display.return_value.set_title.assert_called_once_with(0x20, session.inst.name + " · #3")

    def test_fullscreen_reported_once_the_window_manager_made_it(self):
        session = self.session()
        r, session.rotation_w = os.pipe()
        session.x11, session.xwin = mock.Mock(), 0x20
        session.x11.is_fullscreen.side_effect = [False, True]
        far = time.monotonic() + 60
        self.assertTrue(session.report_fullscreen(False, far))           # not yet: polled again
        self.assertFalse(session.report_fullscreen(False, far))
        self.assertEqual(os.read(r, 100), b"fullscreen 1\n")
        os.close(r)
        os.close(session.rotation_w)

    def test_frames_go_through_shared_memory_under_weston(self):
        session = self.session()
        gpus = [window.gpu.Gpu("0000:21:00.0", "GPU 0", "nvidia", "/dev/dri/renderD129")]
        with mock.patch.object(window.gpu, "gpus", return_value=gpus), \
                mock.patch.object(window.gpu, "host_gpu", return_value=None):
            render = {"mode": "nvidia", "cpu_buffers": ""}
            self.assertEqual(session.cpu_buffers(render), "")              # a Wayland desktop
            session.weston = mock.Mock()
            self.assertEqual(session.cpu_buffers(render), "/dev/dri/renderD129")
            self.assertEqual(session.cpu_buffers({"mode": "vkms", "cpu_buffers": "shared"}), "shared")
            self.assertEqual(session.cpu_buffers({"mode": "software", "cpu_buffers": ""}), "")

    def test_without_weston_says_what_to_install(self):
        with mock.patch.object(nested.shutil, "which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "install weston"):
                self.session().start_nested()


class AppEntrySyncTest(unittest.TestCase):
    def test_package_changes_are_synced_once(self):
        session = main.Session.__new__(main.Session)
        session.iid = "1"
        with mock.patch.object(main.GLib, "timeout_add_seconds", return_value=7) as timer:
            for _ in range(30):              # a Play Store update of 30 apps
                session.queue_app_sync()
            timer.assert_called_once_with(2, session.sync_app_entries)

    def test_entries_go_when_the_setting_is_off(self):
        session = main.Session.__new__(main.Session)
        session.iid = "1"
        inst = Instance.new("1", 1, 1000, "", {}, {})
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(main.Instance, "load", return_value=inst), \
                mock.patch.object(main.desktop.paths, "user_applications_dir", return_value=d):
            main.desktop.write_launcher("1", "One")
            stale = os.path.join(d, "palemu.1.org.example.desktop")
            open(stale, "w").close()
            session.sync_app_entries()
            self.assertFalse(os.path.exists(stale))
            self.assertTrue(os.path.exists(main.desktop.launcher_path("1")))
            self.assertEqual(session.apps_state, (False, inst.name))


class ShutdownTest(unittest.TestCase):
    def session(self):
        session = main.Session.__new__(main.Session)
        session.iid = "1"
        session.stopping = False
        session.daemon = mock.Mock()
        session.loop = mock.Mock()
        return session

    def test_a_second_signal_keeps_the_handler_and_stops_once(self):
        session = self.session()
        self.assertTrue(session.on_signal())
        self.assertTrue(session.on_signal())
        session.daemon.stop.assert_called_once_with("1")

    def test_a_proxy_that_dies_stops_the_windowless_instance(self):
        session = self.session()
        session.proxy = mock.Mock()
        session.proxy_fd = os.open(os.devnull, os.O_RDONLY)
        try:
            with self.assertLogs(main.log, "WARNING"):
                self.assertFalse(session.on_proxy(session.proxy_fd, None))
        finally:
            os.close(session.proxy_fd)
        session.daemon.stop.assert_called_once_with("1")
        self.assertEqual(session.failure, ("window", ""))

    def test_a_proxy_ended_by_our_stop_stops_nothing_more(self):
        session = self.session()
        session.stopping = True
        session.proxy = mock.Mock()
        session.proxy_fd = os.open(os.devnull, os.O_RDONLY)
        try:
            with self.assertLogs(main.log, "WARNING"):
                self.assertFalse(session.on_proxy(session.proxy_fd, None))
        finally:
            os.close(session.proxy_fd)
        session.daemon.stop.assert_not_called()


    def test_a_signal_ends_the_session_whatever_the_stop_says(self):
        session = self.session()
        session.daemon.stop.side_effect = ValueError("odd answer")
        with self.assertLogs(main.log, "WARNING"):
            self.assertTrue(session.on_signal())
        session.loop.quit.assert_called_once_with()

    def test_a_recording_is_finished_while_android_still_runs(self):
        session = self.session()
        calls = mock.Mock()
        session.stop_recording, session.daemon = calls.recording, calls.daemon
        session.rec = {"video": None}
        session.on_signal()
        self.assertEqual([c[0] for c in calls.method_calls], ["recording", "daemon.stop"])


class ProxyEventTest(unittest.TestCase):
    """One event that fails is told, and the ones after it are still heard."""

    def heard(self, *events):
        session = main.Session.__new__(main.Session)
        session.iid, session.stopping, session.proxy_buf = "1", False, b""
        session.proxy_fd, w = os.pipe()
        self.addCleanup(os.close, session.proxy_fd)
        os.write(w, "".join(e + "\n" for e in events).encode())
        os.close(w)
        session.window_focus = self.focus = mock.Mock(side_effect=OSError("no sound server"))
        session.screenshot = mock.Mock(side_effect=PermissionError(13, "Permission denied", "/home/u/Pictures"))
        session.open_macros_app = self.macros = mock.Mock()
        with mock.patch.object(window, "notify") as notify, self.assertLogs(main.log, "ERROR") as logs:
            self.assertIs(session.on_proxy(session.proxy_fd, None), True)       # GLib keeps the watch
        self.assertIn("Traceback", logs.output[0])
        return notify

    def test_a_button_that_fails_is_told_and_the_next_one_works(self):
        notify = self.heard("action screenshot", "action macros")
        self.macros.assert_called_once_with()
        summary, body, _icon = notify.call_args.args
        self.assertEqual(summary, "Screenshot failed")
        self.assertIn("Permission denied", body)

    def test_what_the_user_didn_t_do_is_only_logged(self):
        notify = self.heard("focus 1", "action macros")
        self.macros.assert_called_once_with()
        notify.assert_not_called()


class BootWatchTest(unittest.TestCase):
    def make(self):
        from unittest import mock
        s = main.Session.__new__(main.Session)
        s.iid, s.started, s.boot_restarts = "1", True, 0
        s.proxy = mock.Mock()
        s.proxy.poll.return_value = None
        s.calls = []
        s._async = lambda m, *a, **k: s.calls.append(m)
        s.arm_boot_watch = lambda: s.calls.append("armed")
        return s

    def test_stalled_boot_restarts_once_then_tells_the_user(self):
        from unittest import mock
        s = self.make()
        with mock.patch.object(main, "open_trouble") as tell:
            s.boot_stalled()
            self.assertEqual(s.calls, ["Restart", "armed"])
            s.proxy.send_signal.assert_called_with(main.signal.SIGUSR1)
            tell.assert_not_called()
            s.boot_stalled()
            self.assertEqual(s.calls, ["Restart", "armed"])     # no second restart
            tell.assert_called_once_with("1", "stuck")

    def test_no_action_once_android_is_up(self):
        s = self.make()
        s.unlocked = True
        s.boot_stalled()
        self.assertEqual(s.calls, [])
        s.proxy.send_signal.assert_not_called()


class RotateTest(unittest.TestCase):
    def test_rotate_swaps_the_size_and_restarts(self):
        import os
        from unittest import mock
        s = main.Session.__new__(main.Session)
        s.iid = "1"
        r, s.rotation_w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, s.rotation_w)
        calls = []

        def fake_async(method, *args, ok=None, timeout=120):
            calls.append((method, args))
            if ok:
                ok()
        s._async = fake_async
        s.confirm_restart = lambda what, do: do()       # asked, and answered yes
        inst = mock.Mock(name="LZ")
        inst.get.side_effect = {"width": "720", "height": "1600"}.get
        with mock.patch.object(main.Instance, "load", return_value=inst):
            s.rotate()
        self.assertEqual(calls[0][0], "SetConfig")
        self.assertEqual(dict(calls[0][1][1]), {"width": "1600", "height": "720"})
        self.assertEqual(calls[1], ("Restart", ("1",)))
        self.assertEqual(os.read(r, 100), b"size 1600 720\n")


class FocusTest(unittest.TestCase):
    """Eco mode and the sound follow the window's focus on one wait."""

    def make(self):
        from unittest import mock
        s = main.Session.__new__(main.Session)
        s.applied, self.timers = [], {}

        def add(ms, cb):
            self.timers[len(self.timers) + 1] = (ms, cb)
            return len(self.timers)
        s.eco_apply = lambda: s.applied.append(("eco", s.focused))
        s.sound_apply = lambda: s.applied.append(("sound", s.focused))
        for p in (mock.patch.object(window.GLib, "timeout_add", add),
                  mock.patch.object(window.GLib, "source_remove", lambda src: self.timers.pop(src))):
            p.start()
            self.addCleanup(p.stop)
        return s

    def test_both_at_once_when_it_comes_after_the_wait_when_it_goes(self):
        s = self.make()
        s.handle_proxy_event("focus 1")
        self.assertEqual(s.applied, [("eco", True), ("sound", True)])
        self.assertEqual(self.timers, {})
        s.applied.clear()
        s.handle_proxy_event("focus 0")
        self.assertEqual(s.applied, [])                         # not before the focus has settled
        self.assertEqual([ms for ms, _ in self.timers.values()], [window.FOCUS_SETTLE_MS])
        self.timers.popitem()[1][1]()
        self.assertEqual(s.applied, [("eco", False), ("sound", False)])

    def test_coming_back_within_the_wait_cancels_it(self):
        s = self.make()
        s.handle_proxy_event("focus 0")
        s.handle_proxy_event("focus 1")
        self.assertEqual(self.timers, {})
        self.assertEqual(s.applied, [("eco", True), ("sound", True)])


if __name__ == "__main__":
    unittest.main()
