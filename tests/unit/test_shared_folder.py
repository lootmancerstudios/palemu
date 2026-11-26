# SPDX-License-Identifier: GPL-3.0-or-later
"""The shared folder: which folders may be shared, where the daemon thinks one is, and the helper
that mounts it (its checks; the mount itself needs root and a running device)."""
import os
import tempfile
import unittest
from unittest import mock

from palemu import schema, sharedfolder
from palemu.cli import doctor
from palemu.daemon import sharemount, sharing, transfer

try:
    from palemu.gui import dialogs
    from gi.repository import Gtk
    DISPLAY = Gtk.init_check()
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
        patches = [mock.patch.object(sharing, "_mounts", lambda pid: self.mounts),
                   mock.patch.object(sharing, "_helper", self.helper),
                   mock.patch.object(sharing, "provider_uid", lambda d: 10141),
                   mock.patch.object(sharing, "attach", mock.Mock(return_value=mock.Mock(returncode=0))),
                   mock.patch.object(sharing.time, "monotonic", lambda: self.clock[0])]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.home = os.path.expanduser("~")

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
        self.assertEqual(sharing.attach.call_args.args[1][-1], "/storage/emulated/0/PC")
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

    def test_scans_are_not_run_back_to_back(self):
        self.s.apply(Inst())
        sharing.attach.reset_mock()
        self.assertFalse(self.s.scan("1"))             # it was scanned when it was put in
        self.clock[0] += sharing.SCAN_EVERY_S + 1
        self.assertTrue(self.s.scan("1"))
        self.assertEqual(sharing.attach.call_count, 1)

    def test_a_stopped_device_is_forgotten(self):
        self.s.apply(Inst())
        self.s.forget("1")
        self.assertEqual((self.s.done, self.s.pids, self.s.why), ({}, {}, {}))

    def test_a_device_whose_owner_is_gone_shares_nothing(self):
        self.assertIsNone(sharing.Shares.wanted(Inst(uid=2 ** 31 - 7)))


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
        with self.assertRaises(OSError):                                     # the last part is never followed
            os.open(os.path.join(self.home, "all"), os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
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
