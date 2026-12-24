# SPDX-License-Identifier: GPL-3.0-or-later
"""The daemon restarts Android after a reboot only on a fresh reason read safely from its data."""
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from palemu import paths
from palemu.daemon import watcher

from .test_daemon import manager


def prop(name: bytes, value: bytes) -> bytes:
    """One entry of Android's PersistentProperties protobuf: field 1 holding name (1) and value (2)."""
    entry = b"\x0a" + bytes([len(name)]) + name + b"\x12" + bytes([len(value)]) + value
    return b"\x0a" + bytes([len(entry)]) + entry


def props(reason: bytes) -> bytes:
    return (prop(b"persist.sys.timezone", b"Europe/Berlin")
            + prop(b"persist.sys.boot.reason", reason)
            + prop(b"persist.sys.locale", b"en-US"))


class RebootedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        p = mock.patch.object(paths, "INSTANCES_DIR", os.path.join(self.root, "instances"))
        p.start()
        self.addCleanup(p.stop)
        inst = os.path.join(self.root, "instances", "1")
        self.prop_dir = os.path.join(inst, "data", "property")
        os.makedirs(self.prop_dir)
        with open(os.path.join(inst, "instance.cfg"), "w") as f:
            f.write("[instance]\nindex = 1\n")
        self.file = os.path.join(self.prop_dir, "persistent_properties")
        self.outside = os.path.join(self.root, "outside")
        os.makedirs(self.outside)
        self.m = manager()
        self.m.sessions["1"] = {}

    def write(self, path, data, age=0.0):
        with open(path, "wb") as f:
            f.write(data)
        if age:
            t = time.time() - age
            os.utime(path, (t, t))

    def reason_within(self, seconds=5.0):
        """_stop_reason run on a thread of its own: a blocking open must fail the test, not hang it."""
        result = []
        t = threading.Thread(target=lambda: result.append(self.m._stop_reason("1")), daemon=True)
        t.start()
        t.join(seconds)
        self.assertFalse(t.is_alive(), "_stop_reason blocked")
        return result[0]

    def test_fresh_reboot_reason_is_a_reboot(self):
        self.write(self.file, props(b"reboot,userrequested"))
        self.assertEqual(self.m._stop_reason("1"), "reboot")

    def test_stale_reboot_reason_is_not_a_reboot(self):
        # the reason from the reboot before this boot: an instance that dies early would restart forever
        self.write(self.file, props(b"reboot,userrequested"), age=watcher.STOP_REASON_FRESH_S + 30)
        self.assertEqual(self.m._stop_reason("1"), "")

    def test_reboot_reason_dated_in_the_future_is_not_a_reboot(self):
        # Android may set any time on its files: one in the future would stay fresh for good
        self.write(self.file, props(b"reboot,userrequested"), age=-3600)
        self.assertEqual(self.m._stop_reason("1"), "")

    def test_shutdown_reason_is_not_a_reboot(self):
        self.write(self.file, props(b"shutdown,userrequested"))
        self.assertEqual(self.m._stop_reason("1"), "shutdown")

    def test_reboot_in_another_property_is_not_a_reboot(self):
        self.write(self.file, prop(b"persist.sys.boot.other", b"reboot") + prop(b"persist.sys.locale", b"reboot"))
        self.assertEqual(self.m._stop_reason("1"), "")

    def test_missing_file_is_not_a_reboot(self):
        self.assertEqual(self.m._stop_reason("1"), "")

    def test_without_a_session_it_is_not_a_reboot(self):
        self.write(self.file, props(b"reboot,userrequested"))
        del self.m.sessions["1"]
        self.assertEqual(self.m._stop_reason("1"), "")

    def test_symlinked_file_is_not_followed(self):
        target = os.path.join(self.outside, "persistent_properties")
        self.write(target, props(b"reboot,userrequested"))
        os.symlink(target, self.file)
        self.assertEqual(self.m._stop_reason("1"), "")

    def test_symlinked_directory_is_not_followed(self):
        self.write(os.path.join(self.outside, "persistent_properties"), props(b"reboot,userrequested"))
        os.rmdir(self.prop_dir)
        os.symlink(self.outside, self.prop_dir)
        self.assertEqual(self.m._stop_reason("1"), "")

    def test_fifo_without_a_writer_does_not_block(self):
        os.mkfifo(self.file)
        # a blocking open waits for a writer: let it go once the test is over
        self.addCleanup(self.release_fifo)
        self.assertEqual(self.reason_within(), "")

    def release_fifo(self):
        try:
            os.close(os.open(self.file, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass     # no reader left waiting

    def test_fifo_holding_a_reboot_reason_is_not_read(self):
        os.mkfifo(self.file)
        r = os.open(self.file, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, r)
        w = os.open(self.file, os.O_WRONLY)
        self.addCleanup(os.close, w)
        os.write(w, props(b"reboot,userrequested"))
        self.assertEqual(self.reason_within(), "")

    def test_reason_past_the_read_limit_is_not_seen(self):
        self.write(self.file, b"\0" * watcher.PERSISTENT_PROPS_MAX + props(b"reboot,userrequested"))
        self.assertEqual(self.m._stop_reason("1"), "")


class RebootAllowedTest(unittest.TestCase):
    def setUp(self):
        self.m = manager()
        self.clock = 1000.0
        for p in (mock.patch.object(watcher.time, "monotonic", lambda: self.clock),
                  mock.patch.object(watcher, "log")):
            p.start()
            self.addCleanup(p.stop)

    def reboots(self, iid, n, every):
        allowed = []
        for _ in range(n):
            allowed.append(self.m._reboot_allowed(iid))
            self.clock += every
        return allowed

    def test_reboots_spread_past_the_window_are_all_allowed(self):
        every = watcher.REBOOT_WINDOW / (watcher.REBOOT_LIMIT - 1) + 1
        self.assertEqual(self.reboots("1", 3 * watcher.REBOOT_LIMIT, every), [True] * (3 * watcher.REBOOT_LIMIT))

    def test_loop_is_counted_within_the_window_only(self):
        self.assertEqual(self.reboots("1", watcher.REBOOT_LIMIT, 1), [True] * watcher.REBOOT_LIMIT)
        self.clock += watcher.REBOOT_WINDOW - watcher.REBOOT_LIMIT - 1
        self.assertFalse(self.m._reboot_allowed("1"))

    def test_loop_on_one_instance_leaves_others_alone(self):
        self.reboots("1", watcher.REBOOT_LIMIT, 1)
        self.assertTrue(self.m._reboot_allowed("2"))
        self.assertFalse(self.m._reboot_allowed("1"))

    def test_count_starts_over_after_a_loop_was_stopped(self):
        # the instance stays stopped; when its owner starts it again it gets the full allowance
        self.reboots("1", watcher.REBOOT_LIMIT + 1, 1)
        self.assertEqual(self.reboots("1", watcher.REBOOT_LIMIT, 1), [True] * watcher.REBOOT_LIMIT)


if __name__ == "__main__":
    unittest.main()
