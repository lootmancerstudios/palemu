# SPDX-License-Identifier: GPL-3.0-or-later
"""daemon/clipboard.py: the PC's text, as Android has it, set as Android's own copy."""
import struct
import subprocess
import threading
import unittest
from unittest import mock

from palemu.daemon import clipboard

# Android 13's reply to getPrimaryClip while the PC's clipboard held "palemutest"
HOST_CLIP_13 = """Result: Parcel(
  0x00000000: 00000000 00000001 00000001 0000000e '................'
  0x00000010: 74736f68 696c6320 616f6270 00006472 'host clipboard..'
  0x00000020: 00000001 0000000a 00650074 00740078 '........t.e.x.t.'
  0x00000030: 0070002f 0061006c 006e0069 00000000 '/.p.l.a.i.n.....'
  0x00000040: ffffffff 00000000 00000000 00000000 '................'
  0x00000050: 00000001 00000000 00000000 00000001 '................'
  0x00000060: 00000001 0000000a 656c6170 6574756d '........palemute'
  0x00000070: 00007473 ffffffff 00000000 00000000 'st..............'
  0x00000080: 00000000 00000000                   '........        ')
"""
SET_OK = "Result: Parcel(00000000    '....')\n"


class ParcelTest(unittest.TestCase):
    def test_words_of_a_dump(self):
        words = clipboard.parcel_words(HOST_CLIP_13)
        self.assertEqual(len(words), 34)
        self.assertEqual(words[:4], [0, 1, 1, 14])
        self.assertEqual(words[-1], 0)

    def test_words_of_one_line(self):
        self.assertEqual(clipboard.parcel_words("Result: Parcel(00000000 00000001   '........')"), [0, 1])

    def test_the_text_column_is_never_read(self):
        """Copied text could hold quotes or anything that looks like hex."""
        line = "  0x00000000: 00000000 00000001 '00000002 0000' 'x'\n"
        self.assertEqual(clipboard.parcel_words(line), [0, 1])

    def test_the_pcs_clip_is_taken_as_it_is(self):
        clip = clipboard.host_clip(clipboard.parcel_words(HOST_CLIP_13))
        self.assertEqual(clip[:4], struct.pack("<i", 1))            # the typed object's marker
        self.assertIn(b"palemutest", clip)
        self.assertEqual(len(clip), 33 * 4)

    def test_androids_own_copy_is_left_alone(self):
        words = clipboard.parcel_words(HOST_CLIP_13.replace("74736f68 696c6320 616f6270 00006472", "61746164 00000000 00000000 00000000"))
        self.assertIsNone(clipboard.host_clip(words))

    def test_no_clip_an_exception_or_too_much(self):
        self.assertIsNone(clipboard.host_clip([0, 0]))
        self.assertIsNone(clipboard.host_clip([0xffffffff, 0, 0]))
        words = clipboard.parcel_words(HOST_CLIP_13)
        self.assertIsNone(clipboard.host_clip(words + [0] * clipboard.MAX_WORDS))

    def test_the_clip_back_as_arguments(self):
        self.assertEqual(clipboard.as_ints(struct.pack("<iI", 1, 0xffffffff)), "i32 1 i32 -1")

    def test_each_versions_arguments(self):
        self.assertEqual(clipboard.call_args(clipboard.CALLS["11"]), "s16 com.android.shell i32 0")
        self.assertEqual(clipboard.call_args(clipboard.CALLS["13"]), "s16 com.android.shell s16 '' i32 0")
        self.assertEqual(clipboard.call_args(clipboard.Calls(get=4, tag=True, device=True)),
                         "s16 com.android.shell s16 '' i32 0 i32 0")


class AnnounceTest(unittest.TestCase):
    def setUp(self):
        self.inst = mock.Mock(id="1")
        self.scripts = []
        self.replies = [HOST_CLIP_13, SET_OK]

        def shell(iid, script):
            self.scripts.append(script)
            return self.replies.pop(0)
        for name, value in (("shell", shell), ("lxc_state", lambda iid: "RUNNING"),
                            ("android_of", lambda inst: "13")):
            patcher = mock.patch.object(clipboard, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_pcs_text_set_as_androids_copy(self):
        self.assertTrue(clipboard.announce(self.inst))
        get, set_ = self.scripts
        self.assertEqual(get, "service call clipboard 4 s16 com.android.shell s16 '' i32 0\n")
        self.assertTrue(set_.startswith("service call clipboard 1 i32 1 i32 1 i32 14 "))
        self.assertTrue(set_.endswith(" s16 com.android.shell s16 '' i32 0\n"))

    def test_nothing_from_the_pc(self):
        self.replies = ["Result: Parcel(00000000 00000000   '........')\n"]
        self.assertFalse(clipboard.announce(self.inst))
        self.assertEqual(len(self.scripts), 1)

    def test_refused(self):
        self.replies = [HOST_CLIP_13, "Result: Parcel(ffffffb5 00000000 '........')\n"]
        self.assertFalse(clipboard.announce(self.inst))

    def test_not_running_or_an_unknown_android(self):
        with mock.patch.object(clipboard, "lxc_state", lambda iid: "FROZEN"):
            self.assertFalse(clipboard.announce(self.inst))
        with mock.patch.object(clipboard, "android_of", lambda inst: "10"):
            self.assertFalse(clipboard.announce(self.inst))
        self.assertEqual(self.scripts, [])


class ShellTest(unittest.TestCase):
    def test_as_androids_shell_user_with_the_script_on_stdin(self):
        with mock.patch.object(clipboard, "android_attach_env", lambda iid: {"PATH": "/system/bin"}), \
                mock.patch.object(clipboard.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, "out", "")) as run:
            self.assertEqual(clipboard.shell("1", "service call clipboard 1 i32 7\n"), "out")
        argv, kw = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv[argv.index("-u") + 1], "2000")
        self.assertEqual(argv[argv.index("-g") + 1], "2000")
        self.assertEqual(argv[-1], "/system/bin/sh")
        self.assertFalse(any("i32" in a for a in argv))         # the text never on a command line
        self.assertEqual(kw["input"], "service call clipboard 1 i32 7\n")

    def test_a_failure_gives_nothing(self):
        with mock.patch.object(clipboard, "android_attach_env", lambda iid: {}), \
                mock.patch.object(clipboard.subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 1)):
            self.assertEqual(clipboard.shell("1", "x\n"), "")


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
