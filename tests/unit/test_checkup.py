# SPDX-License-Identifier: GPL-3.0-or-later
"""palemu selftest (does Android draw?), palemu report (one file to send) and doctor's last line."""
import contextlib
import io
import os
import tempfile
import types
import unittest
from unittest import mock

import cairo

from palemu import gpu, report
from palemu.cli import checkup, doctor


def png(draw) -> bytes:
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 320, 640)
    draw(cairo.Context(surface))
    out = io.BytesIO()
    surface.write_to_png(out)
    return out.getvalue()


def blank(c):
    c.set_source_rgb(0, 0, 0)
    c.paint()


def launcher(c):
    c.set_source_rgb(0.1, 0.2, 0.5)
    c.paint()
    for n in range(12):
        c.set_source_rgb(n / 12, 1 - n / 12, (n * 5 % 12) / 12)
        c.rectangle(20 + 70 * (n % 4), 60 + 150 * (n // 4), 50, 50)
        c.fill()


class FakeDaemon:
    def __init__(self, state="STOPPED"):
        self.state, self.stopped = state, []

    def get(self, iid):
        return {"state": self.state}

    def list(self):
        return [{"id": "0", "index": 0}, {"id": "2", "index": 2}, {"id": "1", "index": 1}]

    def unfreeze(self, iid):
        self.state = "RUNNING"

    def stop(self, iid):
        self.stopped.append(iid)


class PictureTest(unittest.TestCase):
    def test_a_blank_screen_has_one_colour(self):
        self.assertEqual(checkup.shades(png(blank)), 1)

    def test_a_drawn_screen_has_many(self):
        self.assertGreaterEqual(checkup.shades(png(launcher)), checkup.MIN_SHADES)


class SelfTestBase(unittest.TestCase):
    def setUp(self):
        self.d = FakeDaemon()
        self.pictures = [png(launcher)]
        self.booted = True
        self.sessions = []

        def start(iid, background=False):
            self.sessions.append((iid, background))
            self.d.state = "RUNNING"
        for target, name, value in (
                (checkup, "start_session", start),
                (checkup, "wait_state", lambda d, iid, wanted: d.state),
                (checkup, "booted", lambda d, iid, timeout: self.booted),
                (checkup, "picture", lambda d, iid: self.pictures.pop(0) if len(self.pictures) > 1 else self.pictures[0]),
                (checkup, "why_not", lambda iid: "rendering on NVIDIA needs Linux 6.19 or newer"),
                (checkup.time, "sleep", lambda s: None),
                (checkup, "PICTURE_S", 0.2)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-1"})
        env.start()
        self.addCleanup(env.stop)

    def run_it(self, window=True):
        return checkup.selftest(self.d, "1", window, 300, say=lambda text: None)


class SelfTestTest(SelfTestBase):
    def test_android_that_draws(self):
        self.assertEqual(self.run_it(), (checkup.WORKS, "Android started and drew its screen.", True))
        self.assertEqual(self.sessions, [("1", False)])

    def test_without_its_window(self):
        self.run_it(window=False)
        self.assertEqual(self.sessions, [("1", True)])

    def test_a_running_device_is_not_started_again(self):
        self.d.state = "RUNNING"
        self.assertEqual(self.run_it(), (checkup.WORKS, "Android started and drew its screen.", False))
        self.assertEqual(self.sessions, [])

    def test_a_first_screen_that_comes_late(self):
        self.pictures = [png(blank), b"", png(launcher)]
        self.assertEqual(self.run_it()[0], checkup.WORKS)

    def test_a_screen_that_stays_blank(self):
        self.pictures = [png(blank)]
        code, text, _ = self.run_it()
        self.assertEqual(code, checkup.FAILED)
        self.assertIn("its screen stayed blank", text)

    def test_no_picture_at_all(self):
        self.pictures = [b""]
        code, text, _ = self.run_it()
        self.assertEqual(code, checkup.FAILED)
        self.assertIn("gave no picture", text)

    def test_a_start_that_fails_says_why(self):
        with mock.patch.object(checkup, "wait_state", lambda d, iid, wanted: "STOPPED"):
            code, text, started = self.run_it()
        self.assertEqual((code, started), (checkup.FAILED, True))
        self.assertEqual(text, "Android didn't start. rendering on NVIDIA needs Linux 6.19 or newer")

    def test_android_that_never_finishes_starting(self):
        self.booted = False
        code, text, _ = self.run_it()
        self.assertEqual(code, checkup.FAILED)
        self.assertIn("didn't finish starting up within 5 minutes", text)

    def test_nowhere_to_show_it(self):
        with mock.patch.dict(os.environ, clear=True):
            code, text, started = self.run_it()
        self.assertEqual((code, started), (checkup.NOT_TRIED, False))
        self.assertEqual(self.sessions, [])


class ReasonTest(unittest.TestCase):
    LOG = """Started palemu session for 1.
ERROR an older start's trouble
Stopped palemu session for 1.
Started palemu session for 1.
ERROR the GPU at 0000:99:00.0 isn't there anymore: pick another in Graphics
palemu-session-1.service: Main process exited, code=exited, status=1/FAILURE
palemu-session-1.service: Failed with result 'exit-code'.""".splitlines()

    def test_the_sessions_own_error_of_this_start(self):
        self.assertEqual(checkup.reason(self.LOG), "the GPU at 0000:99:00.0 isn't there anymore: pick another in Graphics")

    def test_a_complaint_without_an_error_line(self):
        self.assertEqual(checkup.reason(["Started palemu session for 1.", "INFO starting", "rendering needs Linux 6.19",
                                         "palemu-session-1.service: Failed with result 'exit-code'."]),
                         "rendering needs Linux 6.19")

    def test_nothing_said(self):
        self.assertEqual(checkup.reason(["Started palemu session for 1.", "INFO starting",
                                         "palemu-session-1.service: Failed with result 'exit-code'."]), "")


class SelfTestCommandTest(SelfTestBase):
    def command(self, **args):
        o = types.SimpleNamespace(id=None, background=True, keep=False, timeout=300)
        vars(o).update(args)
        out = io.StringIO()
        with mock.patch.object(checkup, "daemon", lambda: self.d), mock.patch.object(checkup, "stop_session") as stop, \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as done:
            checkup.cmd_selftest(o)
        return done.exception.code, out.getvalue(), stop

    def test_the_first_device_and_stopped_again(self):
        code, out, stop = self.command()
        self.assertEqual(code, 0)
        self.assertEqual(self.sessions, [("1", True)])       # not stock Waydroid's #0
        stop.assert_called_once_with("1")
        self.assertEqual(self.d.stopped, ["1"])

    def test_kept_running_when_it_works(self):
        code, out, stop = self.command(keep=True)
        self.assertEqual(code, 0)
        stop.assert_not_called()

    def test_stopped_when_it_does_not_work_even_if_kept(self):
        self.pictures = [png(blank)]
        code, out, stop = self.command(keep=True)
        self.assertEqual(code, 1)
        self.assertIn("palemu report", out)
        stop.assert_called_once_with("1")

    def test_a_device_that_was_running_is_left_running(self):
        self.d.state = "RUNNING"
        code, out, stop = self.command()
        self.assertEqual(code, 0)
        stop.assert_not_called()

    def test_no_device_yet(self):
        self.d.list = lambda: [{"id": "0", "index": 0}]
        code, out, stop = self.command()
        self.assertEqual(code, checkup.NOT_TRIED)
        self.assertIn("palemu create", out)


class ReportTest(unittest.TestCase):
    def test_names_are_taken_out(self):
        with mock.patch.object(report.os.path, "expanduser", lambda p: "/home/dana"), \
                mock.patch.object(report.getpass, "getuser", lambda: "dana"), \
                mock.patch.object(report.socket, "gethostname", lambda: "danas-laptop"):
            self.assertEqual(report.scrub("/home/dana/Palemu on danas-laptop, by dana"), "~/Palemu on host, by user")

    def test_a_name_inside_another_word_stays(self):
        with mock.patch.object(report.os.path, "expanduser", lambda p: "/home/ubuntu"), \
                mock.patch.object(report.getpass, "getuser", lambda: "ubuntu"), \
                mock.patch.object(report.socket, "gethostname", lambda: "vmtest"):
            self.assertEqual(report.scrub("libdrm2 2.4.125-1ubuntu0.1 for ubuntu in /home/ubuntu/Palemu"),
                             "libdrm2 2.4.125-1ubuntu0.1 for user in ~/Palemu")

    def test_the_file(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(report, "details", lambda names=True: "Palemu 9.9\n" + ("named\n" if names else "")), \
                mock.patch.object(report, "system", lambda: "Ubuntu 24.04\n"), \
                mock.patch.object(report, "host_check", lambda: "  [ok]   all\n\nEverything Palemu needs is here.\n"), \
                mock.patch.object(report, "logs", lambda: [("Daemon log", "INFO ready\n")]):
            path = report.write(tmp)
            with open(path) as f:
                text = f.read()
        self.assertEqual(os.path.basename(path), "palemu-report.txt")
        for part in ("What this file holds", "== Versions and devices\nPalemu 9.9", "== System\nUbuntu 24.04",
                     "Everything Palemu needs is here.", "== Daemon log\nINFO ready"):
            self.assertIn(part, text)
        self.assertNotIn("named", text)             # devices go by their numbers

    def test_without_a_daemon(self):
        with mock.patch("palemu.client.Daemon", side_effect=RuntimeError("not running")):
            self.assertIn("Daemon: not reachable (not running)", report.details())


class KernelUpdatedTest(unittest.TestCase):
    def test_modules_of_another_kernel_only(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(doctor.modules_replaced("7.3.9-2", d))         # everything built in
            os.makedirs(os.path.join(d, "7.4.0-1"))
            open(os.path.join(d, "7.4.0-1", "modules.dep"), "w").close()
            self.assertTrue(doctor.modules_replaced("7.3.9-2", d))
            self.assertFalse(doctor.modules_replaced("7.4.0-1", d))
            self.assertFalse(doctor.modules_replaced("7.3.9-2", d + "/none"))

    def test_a_dns_server_on_every_address_is_told_from_one_on_its_own(self):
        head = "  sl  local_address rem_address   st\n"
        for local, state, taken in (("00000000:0035", "0A", True), ("3500007F:0035", "0A", False),
                                    ("00000000:0050", "0A", False), ("00000000:0035", "01", False)):
            with tempfile.TemporaryDirectory() as d:
                with open(os.path.join(d, "tcp"), "w") as f:
                    f.write(head + "   0: {} 00000000:0000 {} 0 0\n".format(local, state))
                self.assertEqual(doctor.dns_on_every_address(d), taken, (local, state))
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "tcp6"), "w") as f:
                f.write(head + "   0: {}:0035 {}:0000 0A 0 0\n".format("0" * 32, "0" * 32))
            self.assertTrue(doctor.dns_on_every_address(d))
            self.assertFalse(doctor.dns_on_every_address(d + "/none"))

    def test_a_device_with_damaged_settings_is_named(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(doctor.paths, "INSTANCES_DIR", d):
            for iid, text in (("1", "[instance]\nindex = 1\nowner_uid = 1000\n"), ("2", "")):
                os.mkdir(os.path.join(d, iid))
                with open(os.path.join(d, iid, "instance.cfg"), "w") as f:
                    f.write(text)
            self.assertEqual(doctor.damaged_devices(), ["2"])

    def test_the_doctor_says_to_restart_and_nothing_else(self):
        r, out = doctor.Report(), io.StringIO()
        with mock.patch.object(doctor, "modules_replaced", return_value=True), mock.patch("sys.stdout", out):
            doctor._kernel(r)
        self.assertFalse(r.ok)
        self.assertIn("Restart the computer", out.getvalue())
        self.assertNotIn("module:", out.getvalue())


class DoctorTest(unittest.TestCase):
    def graphics(self, vkms, nvidia_desktop, node):
        r, out = doctor.Report(), io.StringIO()
        with mock.patch.multiple(gpu, vkms_supported=lambda: vkms, nvidia_display=lambda: nvidia_desktop,
                                 host_gpu=lambda: node, gpus=lambda: []), \
                mock.patch.object(doctor, "modules_replaced", return_value=False), contextlib.redirect_stdout(out):
            doctor._graphics(r)
        return r, out.getvalue()

    def test_an_old_kernel_is_no_fault_where_a_gpu_is_used(self):
        """Ubuntu 24.04's 6.8 with an AMD or Intel card: nothing is missing."""
        r, out = self.graphics(False, False, "/dev/dri/renderD128")
        self.assertTrue(r.ok)
        self.assertIn("[--]   Linux before 6.19", out)
        self.assertNotIn("[!!]", out)

    def test_nor_without_a_gpu(self):
        r, out = self.graphics(False, False, None)
        self.assertTrue(r.ok)
        self.assertIn("11, 13 and 16 draw on the CPU", out)

    def test_it_is_one_on_nvidia(self):
        with mock.patch.object(doctor.os.path, "exists", lambda p: True), \
                mock.patch.object(doctor, "find_library", lambda name: name):
            r, out = self.graphics(False, True, None)
        self.assertFalse(r.ok)
        self.assertIn("[!!]   no vkms module with configfs", out)

    def test_the_last_line(self):
        r = doctor.Report()
        with contextlib.redirect_stdout(io.StringIO()):
            r.check(True, "fine", "")
            self.assertEqual(r.summary(), "Everything Palemu needs is here.")
            r.check(False, "", "broken")
            self.assertEqual(r.summary(), "1 thing to fix: the line marked [!!] above.")
            r.check(False, "", "broken too")
            r.note("worth knowing")
        self.assertEqual(r.summary(), "2 things to fix: the lines marked [!!] above.")
        self.assertFalse(r.ok)


if __name__ == "__main__":
    unittest.main()
