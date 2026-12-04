# SPDX-License-Identifier: GPL-3.0-or-later
"""What the daemon does as root on paths a user controls (stock Waydroid's data in their home)
and on an instance's own directories when it goes."""
import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

from palemu import paths
from palemu.daemon import storage, util
from palemu.instance import Instance


def open_fds() -> set:
    return set(os.listdir("/proc/self/fd"))


class OpenStockDataTest(unittest.TestCase):
    """open_stock_data walks <home>/.local/share/waydroid/data one step at a time, never through a
    symlink, and takes the directory only if it is the user's (or Android's system uid's)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.home = os.path.join(self.tmp, "home")
        self.data = os.path.join(self.home, storage.STOCK_DATA)
        os.makedirs(self.data)
        self.uid = os.getuid()
        for p in (mock.patch.object(storage.pwd, "getpwuid",
                                    lambda uid: types.SimpleNamespace(pw_dir=self.home)),
                  # a uid nobody here has: what the test runs as never passes as Android's
                  mock.patch.object(storage, "AID_SYSTEM", -1)):
            p.start()
            self.addCleanup(p.stop)

    def open(self, uid=None):
        fd = storage.open_stock_data(self.uid if uid is None else uid)
        self.addCleanup(os.close, fd)
        return fd

    def refused(self, uid=None):
        before = open_fds()
        with self.assertRaises(OSError):
            self.open(uid)
        self.assertEqual(open_fds(), before, "an fd was left open")

    def elsewhere(self):
        """A directory outside the user's tree, otherwise acceptable (same owner)."""
        d = os.path.join(self.tmp, "elsewhere")
        os.makedirs(os.path.join(d, "share", "waydroid", "data"), exist_ok=True)
        return d

    def test_users_own_data_opens(self):
        fd = self.open()
        self.assertTrue(os.path.samestat(os.fstat(fd), os.stat(self.data)))

    def test_owned_by_androids_system_uid_opens(self):
        # Android's init chowns /data to its system uid at every boot
        with mock.patch.object(storage, "AID_SYSTEM", self.uid):
            fd = self.open(uid=self.uid + 1)
        self.assertTrue(os.path.samestat(os.fstat(fd), os.stat(self.data)))

    def test_home_itself_may_be_a_symlink(self):
        # the home comes from the passwd database, not from the user (e.g. /home -> /var/home)
        real = self.home
        self.home = os.path.join(self.tmp, "linked-home")
        os.symlink(real, self.home)
        fd = self.open()
        self.assertTrue(os.path.samestat(os.fstat(fd), os.stat(self.data)))

    def test_symlinked_data_dir_is_refused(self):
        shutil.rmtree(self.data)
        os.symlink(os.path.join(self.elsewhere(), "share", "waydroid", "data"), self.data)
        self.refused()

    def test_symlink_at_each_parent_is_refused(self):
        parts = storage.STOCK_DATA.split("/")
        for i in range(len(parts) - 1):
            with self.subTest(component=parts[i]):
                self.home = os.path.join(self.tmp, "home-" + parts[i])
                os.makedirs(os.path.join(self.home, storage.STOCK_DATA))
                link = os.path.join(self.home, *parts[:i + 1])
                target = os.path.join(self.tmp, "elsewhere-" + parts[i])
                os.makedirs(os.path.join(target, *parts[i + 1:]), exist_ok=True)
                shutil.rmtree(link)
                os.symlink(target, link)
                self.refused()

    def test_relative_symlink_up_and_out_is_refused(self):
        shutil.rmtree(self.data)
        os.makedirs(os.path.join(self.tmp, "root-data"))
        os.symlink("../../../../root-data", self.data)
        self.assertTrue(os.path.isdir(self.data))       # it does lead somewhere
        self.refused()

    def test_another_users_directory_is_refused(self):
        self.refused(uid=self.uid + 1)

    def test_owner_is_read_from_the_opened_directory(self):
        # simulate root owning what was opened: the check is on the fd, after the walk
        fstat = os.fstat

        def root_owned(fd):
            st = fstat(fd)
            return types.SimpleNamespace(st_uid=0, st_mode=st.st_mode, st_ino=st.st_ino, st_dev=st.st_dev)
        with mock.patch.object(storage.os, "fstat", root_owned), \
                mock.patch.object(storage.os, "stat", side_effect=AssertionError("stat by path")):
            self.refused()

    def test_missing_data_is_an_error(self):
        shutil.rmtree(self.data)
        self.refused()

    def test_a_file_in_place_of_the_data_dir_is_refused(self):
        shutil.rmtree(self.data)
        open(self.data, "w").close()
        self.refused()


class DeleteInstanceFilesTest(unittest.TestCase):
    """delete_instance_files unmounts what is under an instance, then removes only its own
    directories, never crossing into another filesystem."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        for p in (mock.patch.object(paths, "INSTANCES_DIR", os.path.join(self.tmp, "instances")),
                  mock.patch.object(paths, "LXC_PATH", os.path.join(self.tmp, "lxc")),
                  mock.patch.object(paths, "RUN_DIR", os.path.join(self.tmp, "run"))):
            p.start()
            self.addCleanup(p.stop)
        self.calls = []

    def make(self, iid):
        inst = Instance(iid)
        for d in (inst.lxc_dir, inst.data_dir, paths.staging_dir(iid)):
            os.makedirs(d)
            open(os.path.join(d, "f"), "w").close()
        return inst

    def fake_run(self, cmd, **kw):
        self.calls.append(("run", cmd))
        self.assertEqual(cmd[:3], ["rm", "-rf", "--one-file-system"])
        self.assertEqual(len(cmd), 4)
        target = os.path.realpath(cmd[3])
        self.assertTrue(target.startswith(self.tmp + os.sep), target)
        shutil.rmtree(target)

    def fake_umount_tree(self, path):
        self.calls.append(("umount_tree", path))

    def delete(self, inst, umount_tree=None):
        with mock.patch.object(storage, "run", side_effect=self.fake_run), \
                mock.patch.object(storage, "umount_tree", side_effect=umount_tree or self.fake_umount_tree):
            storage.delete_instance_files(inst)

    def test_unmounts_before_removing(self):
        inst = self.make("3")
        self.delete(inst)
        kinds = [c[0] for c in self.calls]
        self.assertEqual(kinds, ["umount_tree"] * 2 + ["run"] * 3)
        self.assertEqual({c[1] for c in self.calls[:2]}, {inst.dir, paths.staging_dir("3")})

    def test_removes_only_that_instances_directories(self):
        other = self.make("12")
        inst = self.make("1")
        self.delete(inst)
        self.assertEqual(sorted(c[1][3] for c in self.calls if c[0] == "run"),
                         sorted([inst.lxc_dir, inst.dir, paths.staging_dir("1")]))
        for d in (inst.lxc_dir, inst.dir, paths.staging_dir("1")):
            self.assertFalse(os.path.lexists(d), d)
        for d in (other.lxc_dir, other.data_dir, paths.staging_dir("12")):
            self.assertTrue(os.path.isfile(os.path.join(d, "f")), d)
        # the shared parents stay
        for d in (paths.INSTANCES_DIR, paths.LXC_PATH, os.path.dirname(paths.staging_dir("1"))):
            self.assertTrue(os.path.isdir(d), d)

    def test_missing_directories_are_skipped(self):
        inst = Instance("7")
        os.makedirs(inst.dir)
        self.delete(inst)
        self.assertEqual([c[1][3] for c in self.calls if c[0] == "run"], [inst.dir])

    def test_nothing_is_removed_when_unmounting_fails(self):
        inst = self.make("4")

        def broken(path):
            self.calls.append(("umount_tree", path))
            raise OSError("cannot read mountinfo")
        with self.assertRaises(OSError):
            self.delete(inst, broken)
        self.assertEqual([c[0] for c in self.calls], ["umount_tree"])
        self.assertTrue(os.path.isfile(os.path.join(inst.data_dir, "f")))

    def test_a_mount_that_stays_busy_is_lazily_detached_and_rm_stays_on_its_filesystem(self):
        # umount_tree itself: umount fails every time, so it detaches lazily, and rm, which runs
        # anyway, is told not to cross into whatever is still mounted
        inst = self.make("5")
        mp = os.path.join(inst.data_dir, "media")
        mounted = {mp}

        def umount(path, lazy=False):
            self.calls.append(("umount", path, lazy))
            if not lazy:
                raise OSError(16, "busy")
            mounted.discard(path)

        def mounts_under(path):
            path = os.path.realpath(path)
            return [m for m in mounted if m == path or m.startswith(path + "/")]
        with mock.patch.object(util, "umount", umount), mock.patch.object(util, "mounts_under", mounts_under), \
                mock.patch.object(storage, "run", side_effect=self.fake_run):
            storage.delete_instance_files(inst)
        self.assertEqual([c for c in self.calls if c[0] == "umount"],
                         [("umount", mp, False)] * 3 + [("umount", mp, True)])
        self.assertEqual(self.calls[-3:], [("run", ["rm", "-rf", "--one-file-system", p])
                                           for p in (inst.lxc_dir, inst.dir, paths.staging_dir("5"))])


if __name__ == "__main__":
    unittest.main()
