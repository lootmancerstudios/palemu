# SPDX-License-Identifier: GPL-3.0-or-later
"""The shared folder: which folders may be shared, where the daemon thinks one is, the helper
that mounts it (its checks; the mount itself needs root and a running device), and what has
Android read a file changed on the PC as it is now."""
import os
import subprocess
import tempfile
import threading
import unittest
import zipfile
from unittest import mock

from palemu import paths, schema, sharedfolder
from palemu.cli import doctor
from palemu.daemon import sharemount, sharing, transfer

try:
    from gi.repository import Gio
    from palemu.session import shared
except (ImportError, ValueError):     # no GLib typelibs
    shared = None

try:
    from palemu.gui import dialogs
    from gi.repository import Gdk, Gtk
    # GTK 4.20 and newer start without a screen too: a widget made then crashes
    DISPLAY = Gtk.init_check() and Gdk.Display.get_default() is not None
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    DISPLAY = False

HOME = "/home/ana"
STORAGE_UP = """\
1049 1001 0:35 /@/var/lib/palemu/instances/1/data /data rw,nosuid shared:869 master:1 - btrfs /dev/nvme0n1p2 rw
2701 953 0:96 / /mnt/user/0/emulated rw,nosuid,nodev,noexec,noatime shared:880 - fuse /dev/fuse rw,user_id=0
2766 953 0:35 /@/var/lib/palemu/instances/1/data/media /mnt/pass_through/0/emulated rw shared:869 - btrfs /dev/x rw
"""
SHARED = STORAGE_UP + """\
120 2766 0:35 /@home/ana/Palemu /mnt/pass_through/0/emulated/0/PC rw,nosuid,nodev,noexec,idmapped shared:178 - btrfs /dev/x rw
121 1049 0:35 /@home/ana/Palemu /data/media/0/PC rw,nosuid,nodev,noexec,idmapped shared:178 - btrfs /dev/x rw
"""


class FolderTest(unittest.TestCase):
    def test_what_a_setting_stands_for(self):
        self.assertEqual(sharedfolder.folder("on", HOME), HOME + "/Palemu")
        self.assertEqual(sharedfolder.folder("", HOME), HOME + "/Palemu")           # unset: the default
        self.assertIsNone(sharedfolder.folder("off", HOME))
        self.assertEqual(sharedfolder.folder("/data/share/", HOME), "/data/share")
        self.assertTrue(sharedfolder.is_default("on"))
        self.assertFalse(sharedfolder.is_default("/data/share"))

    def test_folders_that_may_not_be_shared(self):
        for path in ("/", "/home", HOME, HOME + "/", HOME + "/.ssh", HOME + "/.config/palemu", "/mnt/.hidden/x",
                     "/var/lib/palemu", "/var/lib/palemu/instances/1/data", "/run/palemu/x", "relative/path"):
            with self.subTest(path=path):
                self.assertIsNotNone(sharedfolder.refused(path, HOME))
        for path in (HOME + "/Palemu", HOME + "/Documents/Android files", "/mnt/disk/share", "/home/anabel",
                     "/var/lib/palemu-other"):
            with self.subTest(path=path):
                self.assertIsNone(sharedfolder.refused(path, HOME))

    def test_the_setting(self):
        self.assertEqual(schema.setting_default("shared_folder"), "on")
        for given, kept in (("on", "on"), ("OFF", "off"), (" /mnt/a/../b/ ", "/mnt/b"),
                            ("/home/ana/My files", "/home/ana/My files")):
            self.assertEqual(schema.validate_setting("shared_folder", given), kept)
        for bad in ("yes", "relative", "~/Palemu", "/x\ny", "/" + "x" * 1100):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                schema.validate_setting("shared_folder", bad)
        self.assertNotIn("shared_folder", schema.RESTART_SETTINGS)      # it applies while the device runs
        self.assertIn("shared_folder", transfer.NOT_CARRIED)           # a path on the PC it came from

    def test_the_kernel_check(self):
        self.assertTrue(doctor.kernel_shares("6.8.0-45-generic"))
        self.assertTrue(doctor.kernel_shares("5.19.0"))
        self.assertFalse(doctor.kernel_shares("5.15.0-100-generic"))


class ProviderTest(unittest.TestCase):
    def data(self, text):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        if text is not None:
            os.mkdir(os.path.join(d.name, "system"))
            with open(os.path.join(d.name, "system", "packages.list"), "w") as f:
                f.write(text)
        return d.name

    def test_the_media_provider_s_user_id(self):
        aosp = ("com.android.providers.media 10062 0 /data/user/0/com.android.providers.media media:privapp 2001 0 1024\n"
                "com.android.providers.media.module 10141 0 /data/user/0/x media:privapp 1065,3007 0 33 1 @system\n")
        self.assertEqual(sharing.provider_uid(self.data(aosp)), 10141)       # not the older provider's
        google = "com.google.android.providers.media.module 10077 0 /data/user/0/x default 1065 0 34\n"
        self.assertEqual(sharing.provider_uid(self.data(google)), 10077)

    def test_none_before_android_has_booted_or_when_it_makes_no_sense(self):
        self.assertIsNone(sharing.provider_uid(self.data(None)))
        self.assertIsNone(sharing.provider_uid(self.data("")))
        for line in ("com.android.providers.media.module 0 0 /x", "com.android.providers.media.module 1000 0 /x",
                     "com.android.providers.media.module ten 0 /x", "com.evil.providers.media.module 10141 0 /x"):
            with self.subTest(line=line):
                self.assertIsNone(sharing.provider_uid(self.data(line + "\n")))

    def test_a_fifo_in_place_of_the_list_does_not_block(self):
        d = self.data(None)
        os.mkdir(os.path.join(d, "system"))
        os.mkfifo(os.path.join(d, "system", "packages.list"))      # Android writes this folder
        result = []
        t = threading.Thread(target=lambda: result.append(sharing.provider_uid(d)), daemon=True)
        t.start()
        t.join(5)
        if t.is_alive():                                             # let it go before failing
            os.close(os.open(os.path.join(d, "system", "packages.list"), os.O_WRONLY | os.O_NONBLOCK))
        self.assertFalse(t.is_alive(), "provider_uid blocked on a FIFO")
        self.assertEqual(result, [None])

    def test_a_link_in_place_of_the_list_is_not_followed(self):
        d = self.data(None)
        os.mkdir(os.path.join(d, "system"))
        target = os.path.join(d, "elsewhere")
        with open(target, "w") as f:
            f.write("com.android.providers.media.module 10141 0 /x\n")
        os.symlink(target, os.path.join(d, "system", "packages.list"))
        self.assertIsNone(sharing.provider_uid(d))


class Inst:
    def __init__(self, setting="on", iid="1", uid=None):
        self.id, self.owner_uid, self.data_dir, self.setting = iid, os.getuid() if uid is None else uid, "/x", setting

    def get(self, key):
        return self.setting


class SharesTest(unittest.TestCase):
    def setUp(self):
        self.s = sharing.Shares()
        self.s.pids["1"] = os.getpid()                 # a process that exists
        self.mounts = STORAGE_UP
        self.helper = mock.Mock(return_value="")
        self.clock = [1000.0]
        self.state, self.rows = "", ""                 # what the device answers: see answer
        self.timer = mock.Mock()                       # the next look after a refresh
        patches = [mock.patch.object(sharing, "_mounts", lambda pid: self.mounts),
                   mock.patch.object(sharing, "_helper", self.helper),
                   mock.patch.object(sharing, "provider_uid", lambda d: 10141),
                   mock.patch.object(sharing, "attach", mock.Mock(side_effect=self.answer)),
                   mock.patch.object(sharing.time, "monotonic", lambda: self.clock[0]),
                   mock.patch.object(sharing.time, "sleep", lambda s: self.clock.__setitem__(0, self.clock[0] + s)),
                   mock.patch.object(sharing.threading, "Timer", self.timer)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.home = os.path.expanduser("~")

    def answer(self, iid, argv, **kw):
        """The device's answer to a command: the folder's sizes, the index's rows, or nothing."""
        out = self.state if argv[-1] == sharing.STATE else self.rows if "query" in argv else ""
        return mock.Mock(returncode=0, stdout=out, stderr="")

    def ran(self, word):
        """The commands run in the device that have this word in them."""
        return [c.args[1] for c in sharing.attach.call_args_list if any(word in a for a in c.args[1])]

    def test_where_things_are_from_the_device_s_mounts(self):
        self.assertEqual(sharing.storage_state(""), (False, False))
        self.assertEqual(sharing.storage_state(STORAGE_UP), (True, False))
        self.assertEqual(sharing.storage_state(SHARED), (True, True))
        no_fuse = "\n".join(line for line in SHARED.splitlines() if " fuse " not in line)
        self.assertEqual(sharing.storage_state(no_fuse), (False, True))     # Android is setting storage up again

    def test_nothing_until_android_s_storage_is_up(self):
        self.mounts = ""
        self.assertFalse(self.s.due(Inst()))

    def test_it_is_put_in_scanned_and_then_left_alone(self):
        inst = Inst()
        self.assertTrue(self.s.due(inst))
        self.s.apply(inst)
        want = os.path.join(self.home, "Palemu")
        self.helper.assert_called_once_with("add", os.getpid(), inst.owner_uid, 10141, want, "create")
        self.assertEqual(self.ran("scan_file")[0][-1], "/storage/emulated/0/PC")
        self.mounts = SHARED
        self.assertFalse(self.s.due(inst))
        self.assertEqual(self.s.status("1"), "")

    def test_it_is_put_back_when_android_drops_it(self):
        inst = Inst()
        self.s.apply(inst)
        self.mounts = STORAGE_UP                       # the media provider restarted
        self.assertTrue(self.s.due(inst))

    def test_another_folder_is_moved_to_and_only_the_usual_one_is_made(self):
        self.s.apply(Inst())
        self.mounts = SHARED
        other = Inst("/mnt/disk/share")
        self.assertTrue(self.s.due(other))
        self.s.apply(other)
        self.assertEqual(self.helper.call_args.args, ("add", os.getpid(), other.owner_uid, 10141, "/mnt/disk/share"))

    def test_off_takes_it_out_once(self):
        self.s.apply(Inst())
        self.mounts = SHARED
        off = Inst("off")
        self.assertTrue(self.s.due(off))
        self.s.apply(off)
        self.assertEqual(self.helper.call_args.args, ("remove", os.getpid()))
        self.mounts = STORAGE_UP
        self.assertFalse(self.s.due(off))
        self.assertFalse(self.s.scan("1"))             # nothing to scan

    def test_off_from_the_start_tidies_up_once(self):
        off = Inst("off")
        self.assertTrue(self.s.due(off))               # the folder a start before may have left
        self.s.apply(off)
        self.helper.assert_called_once_with("remove", os.getpid())
        self.assertFalse(self.s.due(off))

    def test_a_failure_says_why_and_waits_before_the_next_try(self):
        self.helper.return_value = "this folder's filesystem can't be shared with Android"
        inst = Inst()
        with self.assertLogs(sharing.log, "WARNING"):
            self.s.apply(inst)
        self.assertIn("filesystem", self.s.status("1"))
        self.assertFalse(self.s.due(inst))
        self.clock[0] += sharing.RETRY_S + 1
        self.assertTrue(self.s.due(inst))
        self.helper.return_value = ""
        self.s.apply(inst)
        self.assertEqual(self.s.status("1"), "")

    def test_a_folder_that_fails_takes_the_one_before_it_out(self):
        self.s.apply(Inst())
        self.mounts = SHARED
        self.helper.reset_mock()
        self.helper.side_effect = lambda *a: "a hidden folder can't be shared" if a[0] == "add" else ""
        bad = Inst("/home/ana/.config")
        with self.assertLogs(sharing.log, "WARNING"):
            self.s.apply(bad)
        self.assertEqual([c.args[0] for c in self.helper.call_args_list], ["add", "remove"])
        self.assertFalse(self.s.scan("1"))             # nothing is shared now
        self.mounts = STORAGE_UP
        self.assertFalse(self.s.due(bad))              # the same folder waits
        self.assertTrue(self.s.due(Inst()))            # another one doesn't

    def test_scans_are_not_run_back_to_back_but_the_last_change_is_scanned(self):
        self.s.apply(Inst())
        sharing.attach.reset_mock()
        start = self.clock[0]
        self.assertTrue(self.s.scan("1"))              # it was scanned when it was put in: this one waits its turn
        self.assertEqual(self.clock[0] - start, sharing.SCAN_EVERY_S)
        self.assertEqual(len(self.ran("scan_file")), 1)
        self.s.waiting.add("1")                        # while one waits, another has nothing to add
        self.assertFalse(self.s.scan("1"))
        self.assertEqual(len(self.ran("scan_file")), 1)

    def test_a_scan_android_refuses_at_first_is_tried_again(self):
        self.s.apply(Inst())
        sharing.attach.reset_mock()
        refusals = [1]                                  # the media provider isn't up yet, once

        def answer(iid, argv, **kw):
            if "scan_file" in argv and refusals:
                refusals.pop()
                return mock.Mock(returncode=1, stdout="", stderr="Unknown authority media")
            return self.answer(iid, argv, **kw)
        sharing.attach.side_effect = answer
        self.clock[0] += sharing.SCAN_EVERY_S + 1
        start = self.clock[0]
        with self.assertNoLogs("palemu", "WARNING"):
            self.assertTrue(self.s.scan("1"))
        self.assertEqual(len(self.ran("scan_file")), 2)
        self.assertEqual(self.clock[0] - start, sharing.SCAN_RETRY_S)

    def test_a_scan_android_keeps_refusing_is_reported_once(self):
        self.s.apply(Inst())
        sharing.attach.reset_mock()
        sharing.attach.side_effect = lambda iid, argv, **kw: mock.Mock(returncode=1, stdout="", stderr="no media")
        self.clock[0] += sharing.SCAN_EVERY_S + 1
        with self.assertLogs("palemu", "WARNING") as logs:
            self.assertFalse(self.s.scan("1"))
        self.assertEqual(len(self.ran("scan_file")), sharing.SCAN_TRIES)
        self.assertEqual(len(logs.output), 1)

    def test_a_scan_that_waited_for_a_folder_since_taken_out_does_nothing(self):
        self.s.apply(Inst())
        sharing.attach.reset_mock()
        with mock.patch.object(sharing.time, "sleep", lambda s: self.s.done.update({"1": (os.getpid(), None)})):
            self.assertFalse(self.s.scan("1"))
        sharing.attach.assert_not_called()

    def test_a_file_changed_on_the_pc_is_opened_so_its_size_is_seen_anew(self):
        self.s.apply(Inst())
        sharing.attach.reset_mock()
        self.state = "uncached\n20 100 ./notes.txt\n7 100 ./sub/it's.txt\n5 100 ./same.txt\n9 100 ./new.txt\n//\n" \
                     "10 100 ./notes.txt\n30 100 ./sub/it's.txt\n5 100 ./same.txt\n3 100 ./gone.txt\n"
        self.rows = "Row: 0 _id=55, _data=/storage/emulated/0/PC/notes.txt\n" \
                    "Row: 1 _id=56, _data=/storage/emulated/0/PC/same.txt\n" \
                    "Row: 2 _id=57, _data=/storage/emulated/0/PC/sub/it's.txt\n"
        self.clock[0] += sharing.SCAN_EVERY_S + 1
        self.assertTrue(self.s.scan("1"))
        (opened,) = self.ran("content write")
        self.assertEqual(opened[:3], ["/system/bin/sh", "-c", sharing.OPENS])
        self.assertEqual(opened[3:], ["sh", "55", "/mnt/pass_through/0/emulated/0/PC/notes.txt",
                                      "57", "/mnt/pass_through/0/emulated/0/PC/sub/it's.txt"])
        self.assertIn("_data LIKE '/storage/emulated/0/PC/%'", self.ran("query")[0])
        self.assertEqual(self.s.refreshing, {})

    def test_without_the_overlay_a_file_saved_again_at_the_same_size_is_opened_too(self):
        self.s.apply(Inst())
        self.state = "5 200 ./a.txt\n5 100 ./b.txt\n//\n5 100 ./a.txt\n5 100 ./b.txt\n"       # Android 11
        self.rows = ("Row: 0 _id=7, _data=/storage/emulated/0/PC/a.txt\n"
                     "Row: 1 _id=8, _data=/storage/emulated/0/PC/b.txt\n")
        self.s.refresh("1")
        self.assertEqual(self.ran("content write")[0][3:], ["sh", "7", "/mnt/pass_through/0/emulated/0/PC/a.txt"])

    def test_nothing_is_opened_when_every_size_is_right_or_the_file_is_not_indexed(self):
        self.s.apply(Inst())
        self.state = "5 100 ./same.txt\n//\n5 100 ./same.txt\n"
        self.s.refresh("1")
        self.assertEqual(self.ran("query"), [])
        self.timer.assert_not_called()                 # and there is nothing to look at again
        self.state = "5 100 ./unknown.bin\n//\n4 100 ./unknown.bin\n"
        self.s.refresh("1")
        self.assertEqual(len(self.ran("query")), 1)
        self.assertEqual(self.ran("content write"), [])
        self.timer.assert_called_once()                # it may be in the index by the next look

    def test_only_so_many_files_are_opened_in_one_go(self):
        self.s.apply(Inst())
        many = range(sharing.REFRESH_MAX + 50)
        self.state = "//\n".join("".join("{} 9 ./{}\n".format(size, i) for i in many) for size in (2, 1))
        self.rows = "".join("Row: {0} _id={0}, _data=/storage/emulated/0/PC/{0}\n".format(i) for i in many)
        self.assertEqual(self.s._refresh("1"), len(many))
        self.assertEqual(len(self.ran("content write")[0]), 4 + 2 * sharing.REFRESH_MAX)      # an id and a path each

    def test_a_change_during_a_refresh_has_it_go_round_once_more(self):
        self.s.apply(Inst())
        rounds = []

        def one(iid):
            rounds.append(iid)
            if len(rounds) == 1:
                self.s.refresh("1")                    # asked again while it runs: it doesn't run twice at once
        with mock.patch.object(self.s, "_refresh", one):
            self.s.refresh("1")
        self.assertEqual(rounds, ["1", "1"])

    def test_after_a_refresh_the_folder_is_looked_at_again_until_every_size_is_right(self):
        self.s.apply(Inst())
        self.state = "20 100 ./held open.txt\n//\n10 100 ./held open.txt\n"
        self.rows = "Row: 0 _id=55, _data=/storage/emulated/0/PC/held open.txt\n"
        self.s.refresh("1")
        self.timer.assert_called_once_with(sharing.AGAIN_S[0], self.s.refresh, ("1", 1))
        self.assertIs(self.s.again["1"], self.timer.return_value)
        self.s.refresh("1", 1)                         # the app still has it open: later, and later still
        self.assertEqual(self.timer.call_args.args, (sharing.AGAIN_S[1], self.s.refresh, ("1", 2)))
        self.s.refresh("1", 99)
        self.assertEqual(self.timer.call_args.args, (sharing.AGAIN_S[-1], self.s.refresh, ("1", 100)))
        self.s.refresh("1")                            # a change in the folder: from the first again
        self.assertEqual(self.timer.call_args.args[0], sharing.AGAIN_S[0])
        self.assertEqual(self.timer.return_value.cancel.call_count, 3)       # each time, the look before is called off
        self.state = "20 100 ./held open.txt\n//\n20 100 ./held open.txt\n"
        self.timer.reset_mock()
        self.s.refresh("1", 1)                         # the app closed it and the last refresh took
        self.timer.assert_not_called()
        self.assertEqual(self.s.again, {})

    def test_a_stopped_device_is_not_looked_at_again(self):
        self.s.apply(Inst())
        self.state = "20 100 ./a\n//\n10 100 ./a\n"
        self.s.refresh("1")
        self.s.forget("1")
        self.timer.return_value.cancel.assert_called_once_with()
        sharing.attach.reset_mock()
        self.s.refresh("1", 1)                         # a look that was already on its way
        sharing.attach.assert_not_called()
        self.assertEqual(self.s.again, {})

    def test_a_device_that_does_not_answer_is_only_logged(self):
        self.s.apply(Inst())
        self.clock[0] += sharing.SCAN_EVERY_S + 1
        sharing.attach.side_effect = sharing.CommandError("lxc-attach timed out")
        with self.assertLogs(sharing.log, "WARNING"):
            self.assertFalse(self.s.scan("1"))
            self.s.refresh("1")
        self.assertEqual(self.s.refreshing, {})

    def test_a_stopped_device_is_forgotten(self):
        self.s.apply(Inst())
        self.s.forget("1")
        self.assertEqual((self.s.done, self.s.pids, self.s.why), ({}, {}, {}))

    def test_a_device_whose_owner_is_gone_shares_nothing(self):
        self.assertIsNone(sharing.Shares.wanted(Inst(uid=2 ** 31 - 7)))


class ChangedFilesTest(unittest.TestCase):
    """What the device's answers say: which files have a wrong size, and their ids in the index."""

    def test_the_files_whose_size_android_has_wrong(self):
        self.assertEqual(sharing.stale(""), [])
        self.assertEqual(sharing.stale("//\n"), [])
        self.assertEqual(sharing.stale("3 100 ./a\n//\n3 100 ./a\n"), [])
        self.assertEqual(sharing.stale("3 100 ./b c\n4 100 ./a/d\n//\n30 100 ./b c\n40 100 ./a/d\n"), ["a/d", "b c"])
        self.assertEqual(sharing.stale("//\n3 100 ./only android sees it\n"), [])      # deleted meanwhile
        self.assertEqual(sharing.stale("3 100 ./a\nnoise\n x\n3 ./old style\n//\nstat: no\n4 100 ./a\n"), ["a"])

    def test_where_files_are_cached_one_changed_at_the_same_size_counts_too(self):
        same_size = "5 200 ./a\n7 100 ./b\n//\n5 100 ./a\n7 100 ./b\n"         # a was saved again, as long as before
        self.assertEqual(sharing.stale(same_size), ["a"])                 # Android 11: its old content is cached
        self.assertEqual(sharing.stale("uncached\n" + same_size), [])     # 13 and later: what is read is right
        self.assertEqual(sharing.stale("uncached\n6 200 ./a\n//\n5 100 ./a\n"), ["a"])

    def test_both_sides_of_the_folder_are_asked_and_the_overlay_only_says_how_to_compare(self):
        """STATE itself, run here with Android's paths moved into a temporary folder: what it
        prints is what stale() reads."""
        with tempfile.TemporaryDirectory() as d:
            lower, view = os.path.join(d, "lower"), os.path.join(d, "view")
            for side, size in ((lower, 5), (view, 3)):            # Android's storage has the old size
                os.makedirs(os.path.join(side, "sub"))
                with open(os.path.join(side, "sub", "a b"), "w") as f:
                    f.write("x" * size)
            script = (sharing.STATE.replace(sharing.LOWER, lower)
                      .replace(sharing.FUSE + "/0/" + sharedfolder.NAME, view)
                      .replace("/" + sharing.OVERLAY, os.path.join(d, "overlay.apk")))
            run = lambda: subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True).stdout
            self.assertEqual(sharing.stale(run()), ["sub/a b"])
            self.assertNotIn("uncached", run())
            open(os.path.join(d, "overlay.apk"), "w").close()     # the overlay: files aren't cached
            self.assertTrue(run().startswith("uncached\n"))


class OpensTest(unittest.TestCase):
    """OPENS itself, run here with a stand-in for Android's `content`: what it does to a file's
    path while the file is being opened, and what is at the path afterwards."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.folder = os.path.join(self.dir.name, "PC")
        os.mkdir(self.folder)
        self.meanwhile = os.path.join(self.dir.name, "meanwhile")       # id -> what happens during its open
        os.mkdir(self.meanwhile)
        self.content = os.path.join(self.dir.name, "content")
        with open(self.content, "w") as f:
            f.write('#!/bin/sh\nid=${3##*/}\necho "$id" >> "%s/opened"\np=$(cat "%s/$id.path")\n. "%s/$id"\n'
                    'exit 0\n' % (self.dir.name, self.meanwhile, self.meanwhile))
        os.chmod(self.content, 0o755)
        self.args = []

    def file(self, fid, name, meanwhile="", text="as it was", there=True):
        path = os.path.join(self.folder, name)
        if there:
            with open(path, "w") as f:
                f.write(text)
        with open(os.path.join(self.meanwhile, str(fid)), "w") as f:
            f.write(meanwhile + "\n")                  # a line of shell, the file's path in $p
        with open(os.path.join(self.meanwhile, str(fid) + ".path"), "w") as f:
            f.write(path)
        self.args += [str(fid), path]
        return path

    def run_opens(self):
        script = sharing.OPENS.replace("/system/bin/content", self.content)
        r = subprocess.run(["/bin/sh", "-c", script, "sh"] + self.args, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        try:
            with open(os.path.join(self.dir.name, "opened")) as f:
                return sorted(f.read().split())
        except FileNotFoundError:
            return []

    @staticmethod
    def read(path):
        with open(path) as f:
            return f.read()

    def test_a_file_that_stays_is_opened_and_left_as_it_is(self):
        paths_ = [self.file(i, "f%d.txt" % i) for i in range(1, 7)]      # more than are opened at a time
        self.assertEqual(self.run_opens(), ["1", "2", "3", "4", "5", "6"])
        self.assertEqual([self.read(p) for p in paths_], ["as it was"] * 6)

    def test_a_file_gone_before_the_look_isn_t_opened(self):
        path = self.file(1, "gone.txt", there=False)
        self.assertEqual(self.run_opens(), [])
        self.assertFalse(os.path.exists(path))

    def test_the_file_the_open_made_in_place_of_one_deleted_meanwhile_is_removed(self):
        made = 'rm "$p"; (umask 077; : > "$p"; chmod 700 "$p")'
        path = self.file(1, "download.part", made)
        kept = self.file(2, "kept.txt")
        self.assertEqual(self.run_opens(), ["1", "2"])
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.read(kept), "as it was")

    def test_a_file_deleted_meanwhile_that_the_open_didn_t_make_again_stays_gone(self):
        path = self.file(1, "a.txt", 'rm "$p"')
        self.run_opens()
        self.assertFalse(os.path.exists(path))

    def test_a_file_saved_again_meanwhile_under_the_same_name_is_kept(self):
        path = self.file(1, "notes.txt", 'echo new > "$p.tmp"; chmod 700 "$p.tmp"; mv "$p.tmp" "$p"')
        self.run_opens()
        self.assertEqual(self.read(path), "new\n")

    def test_an_empty_file_the_pc_made_meanwhile_under_the_same_name_is_kept(self):
        path = self.file(1, "log.txt", 'rm "$p"; (umask 022; : > "$p")')
        self.run_opens()
        self.assertEqual(self.read(path), "")

    def test_a_file_emptied_meanwhile_is_the_same_file_and_is_kept(self):
        path = self.file(1, "run.sh", ': > "$p"; chmod 700 "$p"')
        self.run_opens()
        self.assertEqual(self.read(path), "")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o700)

    def test_names_with_spaces_and_quotes(self):
        made = 'rm "$p"; (umask 077; : > "$p"; chmod 700 "$p")'
        gone = self.file(1, "it's a $HOME *.part", made)
        kept = self.file(2, "it's a $HOME *.txt")
        self.run_opens()
        self.assertFalse(os.path.exists(gone))
        self.assertEqual(self.read(kept), "as it was")

    def test_ids_from_the_index(self):
        rows = ("Row: 0 _id=1000000055, _data=/storage/emulated/0/PC/a, b=c.txt\n"
                "No result found.\nRow: 1 _id=x, _data=/storage/emulated/0/PC/bad\n"
                "Row: 2 _id=7, _data=/storage/emulated/0/PC/sub/d\n")
        self.assertEqual(sharing.row_ids(rows), {"/storage/emulated/0/PC/a, b=c.txt": "1000000055",
                                                 "/storage/emulated/0/PC/sub/d": "7"})


class OverlayTest(unittest.TestCase):
    """The overlay that has Android 13 and later serve the folder uncached."""
    SOURCES = os.path.join(os.path.dirname(paths.PKG_DIR), "scripts", "overlay")

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.inst = os.path.join(d.name, "7")
        os.makedirs(os.path.join(self.inst, "overlay", "vendor"))
        self.apk = os.path.join(self.inst, "overlay", "vendor", "overlay", "PalemuSharedFolder.apk")

    def test_the_built_one_names_the_folder_and_the_media_provider(self):
        with zipfile.ZipFile(paths.SHARED_OVERLAY) as apk:
            manifest, resources = apk.read("AndroidManifest.xml"), apk.read("resources.arsc")
        self.assertIn((sharedfolder.NAME + "/").encode(), resources)
        self.assertIn(b"config_supported_uncached_relative_paths", resources)
        self.assertIn("com.android.providers.media.module".encode("utf-16-le"), manifest)
        self.assertIn("MediaProviderConfig".encode("utf-16-le"), manifest)
        self.assertIn("com.android.providers.media.module", sharing.PROVIDERS)

    def test_its_sources_say_the_same(self):
        with open(os.path.join(self.SOURCES, "res", "values", "config.xml")) as f:
            self.assertIn("<item>{}/</item>".format(sharedfolder.NAME), f.read())
        with open(os.path.join(self.SOURCES, "AndroidManifest.xml")) as f:
            manifest = f.read()
        self.assertIn('android:targetPackage="com.android.providers.media.module"', manifest)
        self.assertIn('android:isStatic="true"', manifest)

    def test_it_goes_into_a_device_s_vendor_from_android_13(self):
        for sdk in (33, 34, 37):
            with self.subTest(sdk=sdk):
                self.assertTrue(sharing.overlay_sync(self.inst, sdk))
                with open(self.apk, "rb") as f, open(paths.SHARED_OVERLAY, "rb") as built:
                    self.assertEqual(f.read(), built.read())
        self.assertEqual(os.stat(self.apk).st_mode & 0o777, 0o644)
        self.assertEqual(os.stat(os.path.dirname(self.apk)).st_mode & 0o777, 0o755)
        with mock.patch.object(sharing, "write_atomic") as write:         # the same one isn't written again
            self.assertTrue(sharing.overlay_sync(self.inst, 33))
        write.assert_not_called()

    def test_an_older_build_of_it_is_replaced(self):
        os.mkdir(os.path.dirname(self.apk))
        with open(self.apk, "wb") as f:
            f.write(b"an earlier build")
        self.assertTrue(sharing.overlay_sync(self.inst, 33))
        self.assertGreater(os.path.getsize(self.apk), 1000)

    def test_not_before_android_13_and_one_left_there_goes(self):
        self.assertFalse(sharing.overlay_sync(self.inst, 30))
        self.assertFalse(os.path.exists(self.apk))
        sharing.overlay_sync(self.inst, 33)
        for sdk in (30, 0):                            # 0: the image's version couldn't be read
            sharing.overlay_sync(self.inst, 33)
            self.assertFalse(sharing.overlay_sync(self.inst, sdk))
            self.assertFalse(os.path.exists(self.apk))

    def test_a_missing_one_is_logged_and_the_start_goes_on(self):
        with mock.patch.object(sharing.paths, "SHARED_OVERLAY", "/nonexistent/overlay.apk"), \
                self.assertLogs(sharing.log, "WARNING"):
            self.assertFalse(sharing.overlay_sync(self.inst, 33))


@unittest.skipUnless(shared, "needs GLib's typelibs")
class WatchTest(unittest.TestCase):
    """The session's watch on the folder and the folders in it."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.top = os.path.realpath(d.name)
        for sub in ("a/b", "c"):
            os.makedirs(os.path.join(self.top, sub))
        os.symlink(self.top, os.path.join(self.top, "link"))
        self.w = shared.SharedMixin()
        self.w.shared_init()
        self.w.shared_dir = self.top
        self.addCleanup(self.w.shared_cleanup)

    def path(self, *parts):
        return os.path.join(self.top, *parts)

    def event(self, path, kind):
        self.w._shared_changed(None, Gio.File.new_for_path(path), None, kind)

    def test_the_folders_in_it_are_watched_too_and_links_are_not_followed(self):
        self.w._shared_add(self.top)
        self.assertEqual(sorted(self.w.shared_monitors), [self.top, self.path("a"), self.path("a/b"), self.path("c")])

    def test_a_folder_made_or_moved_in_is_watched_with_what_it_holds(self):
        self.w._shared_add(self.top)
        os.makedirs(self.path("new/deep"))
        self.event(self.path("new"), Gio.FileMonitorEvent.CREATED)
        self.assertIn(self.path("new/deep"), self.w.shared_monitors)
        self.assertTrue(self.w.shared_timer)           # and a scan is on its way
        with open(self.path("file.txt"), "w"):
            pass
        before = len(self.w.shared_monitors)
        self.event(self.path("file.txt"), Gio.FileMonitorEvent.CREATED)
        self.assertEqual(len(self.w.shared_monitors), before)

    def test_a_folder_that_went_is_let_go_of_with_those_in_it(self):
        self.w._shared_add(self.top)
        self.event(self.path("a"), Gio.FileMonitorEvent.DELETED)
        self.assertEqual(sorted(self.w.shared_monitors), [self.top, self.path("c")])
        self.event(self.top, Gio.FileMonitorEvent.DELETED)
        self.assertIn(self.top, self.w.shared_monitors)

    def test_no_more_than_so_many(self):
        with mock.patch.object(shared, "WATCH_MAX", 2), self.assertLogs(shared.log, "WARNING"):
            self.w._shared_add(self.top)
        self.assertEqual(len(self.w.shared_monitors), 2)

    def test_stopping_lets_go_of_all(self):
        self.w._shared_add(self.top)
        self.w._shared_changed()
        self.w.shared_cleanup()
        self.assertEqual((self.w.shared_monitors, self.w.shared_timer, self.w.shared_dir), ({}, None, None))


class SetConfigTest(unittest.TestCase):
    """A folder that may never be shared is refused when it is set, not when the device runs."""

    def save(self, value):
        from palemu.daemon import main
        from tests.unit.test_daemon import manager
        m = manager()
        m.check_android = mock.Mock()
        kept = {"shared_folder": "on"}
        cur = mock.Mock(cfg={"properties": {}, "instance": {}}, owner_uid=os.getuid())
        cur.get.side_effect = lambda k: kept.get(k, "")
        cur.getbool.return_value = False
        cur.set.side_effect = lambda k, v, trusted=True: kept.__setitem__(k, schema.validate_setting(k, v))
        with mock.patch.object(main.Instance, "load", return_value=cur), \
                mock.patch.object(main.rootfs, "android_of", return_value="13"):
            m._save_config("1", {"shared_folder": value}, os.getuid())
        return cur

    def test_refused_folders_are_not_saved(self):
        from palemu.daemon.errors import Error
        home = os.path.expanduser("~")
        for bad in (home, os.path.join(home, ".config"), "/", "/var/lib/palemu/instances"):
            with self.subTest(bad=bad), self.assertRaises(Error):
                self.save(bad)

    def test_the_rest_are(self):
        for good in ("on", "off", os.path.join(os.path.expanduser("~"), "Documents", "Android"), "/mnt/disk/share"):
            with self.subTest(good=good):
                self.save(good).save.assert_called_once()


class HelperTest(unittest.TestCase):
    """sharemount's checks on the folder, as far as they go without root."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.realpath(self.tmp.name)
        user = mock.Mock(pw_dir=self.home, pw_name="ana", pw_gid=os.getgid())
        p = mock.patch.object(sharemount.pwd, "getpwuid", return_value=user)
        p.start()
        self.addCleanup(p.stop)

    def opened(self, path):
        fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.addCleanup(os.close, fd)
        return fd

    def test_a_folder_of_the_owner_s_in_their_home_passes(self):
        share = os.path.join(self.home, "Palemu")
        os.mkdir(share)
        self.assertEqual(sharemount.checked(self.opened(share), os.getuid()).st_uid, os.getuid())

    def test_someone_else_s_folder_does_not(self):
        share = os.path.join(self.home, "Palemu")
        os.mkdir(share)
        with self.assertRaisesRegex(sharemount.ShareError, "isn't a folder of yours"):
            sharemount.checked(self.opened(share), os.getuid() + 1)

    def test_the_real_path_is_what_is_judged(self):
        hidden = os.path.join(self.home, ".secrets")
        os.mkdir(hidden)
        os.symlink(self.home, os.path.join(self.home, "all"))                # a link to the home folder
        with self.assertRaisesRegex(sharemount.ShareError, "hidden"):
            sharemount.checked(self.opened(hidden), os.getuid())
        through = os.path.join(self.home, "all", ".secrets")                 # a link earlier in the path
        with self.assertRaisesRegex(sharemount.ShareError, "hidden"):
            sharemount.checked(self.opened(through), os.getuid())
        with self.assertRaisesRegex(sharemount.ShareError, "home folder"):
            sharemount.checked(self.opened(self.home), os.getuid())

    def test_usage_and_a_stopped_device(self):
        with mock.patch.object(sharemount.sys, "stderr"):
            self.assertEqual(sharemount.main([]), 2)
            self.assertEqual(sharemount.main(["add", "1"]), 2)
            self.assertEqual(sharemount.main(["remove", "999999999"]), 1)    # no such process


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class DialogTest(unittest.TestCase):
    INFO = {"id": "3", "name": "T", "android": "13", "width": "720", "height": "1280", "dpi": "320", "state": "STOPPED"}

    def dialog(self, **info):
        return dialogs.InstanceDialog("edit", lambda *a: None, info={**self.INFO, **info})

    def test_on_off_and_another_folder(self):
        d = self.dialog()
        self.assertEqual(d.values()["shared_folder"], "on")
        self.assertEqual(d.shared_dir_row.get_subtitle(), os.path.expanduser("~/Palemu"))
        d.shared_row.set_active(False)
        self.assertEqual(d.values()["shared_folder"], "off")
        self.assertFalse(d.shared_dir_row.get_sensitive())
        d = self.dialog(shared_folder="/mnt/disk/share")
        self.assertEqual(d.values()["shared_folder"], "/mnt/disk/share")
        d._shared_reset()
        self.assertEqual(d.values()["shared_folder"], "on")

    def test_a_folder_that_may_not_be_shared_is_not_taken(self):
        d = self.dialog()
        d._shared_set(os.path.expanduser("~/.ssh"))
        self.assertEqual(d.values()["shared_folder"], "on")
        self.assertIn("hidden", d.shared_dir_row.get_subtitle())

    def test_why_it_is_not_shared_is_shown(self):
        d = self.dialog(shared_status="this folder's filesystem can't be shared with Android")
        self.assertIn("filesystem", d.shared_row.get_subtitle())
        self.assertEqual(dialogs.InstanceDialog("create", lambda *a: None).values()["shared_folder"], "on")


if __name__ == "__main__":
    unittest.main()
