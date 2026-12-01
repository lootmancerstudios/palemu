# SPDX-License-Identifier: GPL-3.0-or-later
"""The PC's text, as Android has it, set as Android's own copy: daemon/cliphelper.py makes the
binder calls, daemon/clipboard.py runs it as Android's shell user."""
import struct
import subprocess
import threading
import unittest
from unittest import mock

from palemu.daemon import clipboard, cliphelper

# Android 13's getPrimaryClip reply while the PC's clipboard held "palemutest", as `service call`
# showed it: its exception word, then the ClipData as a typed object
REPLY_13 = [int(w, 16) for w in """
    00000000 00000001 00000001 0000000e 74736f68 696c6320 616f6270 00006472
    00000001 0000000a 00650074 00740078 0070002f 0061006c 006e0069 00000000
    ffffffff 00000000 00000000 00000000 00000001 00000000 00000000 00000001
    00000001 0000000a 656c6170 6574756d 00007473 ffffffff 00000000 00000000
    00000000 00000000""".split()]
CLIP_13 = struct.pack("<%dI" % (len(REPLY_13) - 1), *REPLY_13[1:])


def string8(s: str) -> bytes:
    data = struct.pack("<i", len(s)) + s.encode() + b"\0"
    return data + b"\0" * (-len(data) % 4)


def string16(s: str) -> bytes:
    data = struct.pack("<i", len(s)) + s.encode("utf-16-le") + b"\0\0"
    return data + b"\0" * (-len(data) % 4)


class Writer:
    def __init__(self):
        self.items = []

    def append_string16(self, s):
        self.items.append(("s16", s))

    def append_int32(self, v):
        self.items.append(("i32", v))

    def append_bytes(self, data, size):     # gbinder's: the data and its length
        assert size == len(data)
        self.items.append(("bytes", data))


class Request:
    def __init__(self):
        self.writer = Writer()

    def init_writer(self):
        return self.writer


class Reader:
    def __init__(self, data: bytes):
        self.data, self.at = data, 0

    def bytes_remaining(self):
        return len(self.data) - self.at

    def _read(self, fmt):
        if self.bytes_remaining() < 4:
            return False, 0
        v = struct.unpack_from(fmt, self.data, self.at)[0]
        self.at += 4
        return True, v

    def read_int32(self):
        return self._read("<i")

    def read_uint32(self):
        return self._read("<I")


class Reply:
    def __init__(self, data: bytes):
        self.data = data

    def init_reader(self):
        return Reader(self.data)


class Client:
    """Android's clipboard service: replies by transaction code; remembers what it was sent."""

    def __init__(self, replies: dict):
        self.replies, self.sent = replies, []

    def new_request(self):
        return Request()

    def transact_sync_reply(self, code, request):
        self.sent.append((code, request.writer.items))
        return Reply(self.replies[code]), 0


NO_EXCEPTION = struct.pack("<i", 0)
CALLS_13 = cliphelper.CALLS["13"]


class HostClipTest(unittest.TestCase):
    def test_waydroids_clip_of_the_pcs_text(self):
        self.assertTrue(cliphelper.host_clip(CLIP_13))

    def test_utf16_label(self):
        """Android 11's TextUtils writes the label as UTF-16."""
        self.assertTrue(cliphelper.host_clip(struct.pack("<ii", 1, 1) + string16("host clipboard") + b"\0" * 8))

    def test_androids_own_copy(self):
        self.assertFalse(cliphelper.host_clip(struct.pack("<ii", 1, 1) + string8("data") + b"\0" * 8))

    def test_only_the_label_counts(self):
        """A copy whose text holds the words is Android's own all the same."""
        own = struct.pack("<ii", 1, 1) + string8("data") + string8("see host clipboard")
        self.assertFalse(cliphelper.host_clip(own))

    def test_no_clip_or_too_much(self):
        self.assertFalse(cliphelper.host_clip(struct.pack("<i", 0)))
        self.assertFalse(cliphelper.host_clip(CLIP_13 + b"\0" * cliphelper.MAX_BYTES))

    def test_each_versions_caller(self):
        for key, items in (("11", [("s16", "com.android.shell"), ("i32", 0)]),
                           ("13", [("s16", "com.android.shell"), ("s16", ""), ("i32", 0)]),
                           ("16", [("s16", "com.android.shell"), ("s16", ""), ("i32", 0), ("i32", 0)]),
                           ("17", [("s16", "com.android.shell"), ("s16", ""), ("i32", 0), ("i32", 0)])):
            w = Writer()
            cliphelper.caller(w, cliphelper.CALLS[key])
            self.assertEqual(w.items, items, key)


class HelperTest(unittest.TestCase):
    def test_the_pcs_clip_set_as_androids_copy(self):
        client = Client({4: NO_EXCEPTION + CLIP_13, 1: NO_EXCEPTION})
        self.assertEqual(cliphelper.announce(client, CALLS_13), cliphelper.ANNOUNCED)
        (get, get_args), (set_, set_args) = client.sent
        self.assertEqual((get, set_), (4, 1))
        self.assertEqual(set_args[0], ("bytes", CLIP_13))           # the clip as it came
        self.assertEqual(set_args[1:], get_args)                    # the same caller

    def test_androids_own_copy_is_left_alone(self):
        own = struct.pack("<ii", 1, 1) + string8("data") + b"\0" * 8
        client = Client({4: NO_EXCEPTION + own})
        self.assertEqual(cliphelper.announce(client, CALLS_13), cliphelper.NOTHING)
        self.assertEqual([code for code, _ in client.sent], [4])

    def test_no_clip_or_an_exception(self):
        for reply in (NO_EXCEPTION + struct.pack("<i", 0), struct.pack("<i", -1)):
            self.assertEqual(cliphelper.announce(Client({4: reply}), CALLS_13), cliphelper.NOTHING)

    def test_refused(self):
        client = Client({4: NO_EXCEPTION + CLIP_13, 1: struct.pack("<i", -9)})
        self.assertEqual(cliphelper.announce(client, CALLS_13), cliphelper.FAILED)

    def test_bad_arguments(self):
        self.assertEqual(cliphelper.main([]), cliphelper.FAILED)
        self.assertEqual(cliphelper.main(["binderfs/plm1-binder", "aidl3", "aidl3"]), cliphelper.FAILED)
        self.assertEqual(cliphelper.main(["binderfs/plm1-binder", "aidl3", "aidl3", "14"]),
                         cliphelper.FAILED)     # no host clipboard


class AnnounceTest(unittest.TestCase):
    def setUp(self):
        self.inst = mock.Mock(id="1", cfg={"waydroid": {"service_manager_protocol": "aidl3",
                                                        "binder_protocol": "aidl3"}})
        self.inst.binder.return_value = "binderfs/plm1-binder"
        for name, value in (("lxc_state", lambda iid: "RUNNING"), ("android_of", lambda inst: "13")):
            patcher = mock.patch.object(clipboard, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_helper(self, code=cliphelper.ANNOUNCED, **kw):
        with mock.patch.object(clipboard.subprocess, "run", return_value=subprocess.CompletedProcess([], code),
                               **kw) as run:
            return clipboard.announce(self.inst), run

    def test_as_androids_shell_user_with_nothing_of_the_text_on_its_command_line(self):
        ok, run = self.run_helper()
        self.assertTrue(ok)
        argv, kw = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv[-5:], ["palemu.daemon.cliphelper", "binderfs/plm1-binder", "aidl3", "aidl3", "13"])
        self.assertEqual((kw["user"], kw["group"], kw["extra_groups"]), (2000, 2000, []))
        self.assertEqual((kw["stdout"], kw["stderr"]), (subprocess.DEVNULL, subprocess.DEVNULL))

    def test_nothing_or_refused(self):
        self.assertFalse(self.run_helper(cliphelper.NOTHING)[0])
        with self.assertLogs("palemu", "WARNING"):
            self.assertFalse(self.run_helper(cliphelper.FAILED)[0])

    def test_a_helper_that_crashed(self):
        with self.assertLogs("palemu", "WARNING") as logs:
            self.assertFalse(self.run_helper(1)[0])
        self.assertIn("exited 1", logs.output[0])

    def test_a_helper_that_hangs(self):
        with self.assertLogs("palemu", "WARNING") as logs:
            ok, _ = self.run_helper(side_effect=subprocess.TimeoutExpired("x", 1))
        self.assertFalse(ok)
        self.assertIn("TimeoutExpired", logs.output[0])

    def test_not_running_or_an_android_without_the_pcs_clipboard(self):
        with mock.patch.object(clipboard, "lxc_state", lambda iid: "FROZEN"):
            self.assertFalse(self.run_helper()[0])
        with mock.patch.object(clipboard, "android_of", lambda inst: "14"):
            ok, run = self.run_helper()
        self.assertFalse(ok)
        run.assert_not_called()


class AnnouncerTest(unittest.TestCase):
    def test_one_asked_for_meanwhile_runs_right_after(self):
        runs, entered, release = [], threading.Event(), threading.Event()

        def slow(inst):
            runs.append(inst.id)
            if len(runs) == 1:
                entered.set()
                release.wait(5)
            return True
        a, inst = clipboard.Announcer(), mock.Mock(id="1")
        with mock.patch.object(clipboard, "announce", slow):
            t = threading.Thread(target=a.announce, args=(inst,))
            t.start()
            self.assertTrue(entered.wait(5))
            self.assertFalse(a.announce(inst))          # busy: noted, and run after
            self.assertFalse(a.announce(inst))          # noted once
            release.set()
            t.join(5)
        self.assertEqual(runs, ["1", "1"])
        self.assertEqual((a.busy, a.again), (set(), set()))


if __name__ == "__main__":
    unittest.main()
