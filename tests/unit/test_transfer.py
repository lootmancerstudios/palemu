# SPDX-License-Identifier: GPL-3.0-or-later
import gzip
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

from palemu import controlmap as cm
from palemu import macrostore as ms
from palemu.cli import transfer as cli
from palemu.daemon import transfer as tr


def manifest(**over):
    m = {"format": 1, "palemu": "0.3.0", "android": "13", "name": "Farm", "identity": "abc123",
         "settings": {"cpus": "2", "gpu": "0000:01:00.0", "cpuset": "0-3", "agent": "on", "cast": "on", "root": "true",
                      "close_action": "freeze", "zoom": "54"},
         "properties": {"ro.product.model": "Pixel 7"}}
    m.update(over)
    return json.dumps(m).encode()


def archive(members, mani=None, compress="gz") -> bytes:
    """A device file made by hand: members are (TarInfo, bytes or None)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz" if compress == "gz" else "w", format=tarfile.PAX_FORMAT) as tf:
        raw = mani or manifest()
        info = tarfile.TarInfo(tr.MANIFEST)
        info.size = len(raw)
        tf.addfile(info, io.BytesIO(raw))
        for info, data in members:
            tf.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


def entry(name, kind=tarfile.REGTYPE, data=b"", link="", mode=0o644):
    i = tarfile.TarInfo(name)
    i.type, i.mode, i.linkname = kind, mode, link
    i.uid, i.gid = os.getuid(), os.getgid()
    i.size = len(data) if kind == tarfile.REGTYPE else 0
    return i, (data if kind == tarfile.REGTYPE else None)


class TempDirs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def fd(self, data: bytes) -> int:
        path = os.path.join(self.tmp, "in-%d" % len(os.listdir(self.tmp)))
        with open(path, "wb") as f:
            f.write(data)
        fd = os.open(path, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        return fd

    def extract(self, data: bytes, extras=None):
        dest = os.path.join(self.tmp, "dest-%d" % len(os.listdir(self.tmp)))
        os.makedirs(os.path.join(dest, "data"))
        r = tr.Reader(self.fd(data))
        try:
            ex = tr.Extractor(os.path.join(dest, "data"), os.path.join(dest, "share", "wallpaper"), extras)
            for m in r.members():
                ex.member(r.tf, m)
            ex.finish()
        finally:
            r.close()
        return os.path.join(dest, "data"), json.loads(r.manifest_raw)


class RoundTripTest(TempDirs):
    def make_tree(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(src, "data", "com.example.game", "files"))
        with open(os.path.join(src, "data", "com.example.game", "files", "save.dat"), "wb") as f:
            f.write(b"progress" * 1000)
        os.chmod(os.path.join(src, "data", "com.example.game", "files", "save.dat"), 0o600)
        os.link(os.path.join(src, "data", "com.example.game", "files", "save.dat"), os.path.join(src, "hard"))
        os.symlink("/data/app/~~x/base.apk", os.path.join(src, "data", "com.example.game", "lib"))
        os.mkfifo(os.path.join(src, "pipe"))                     # live state: left out
        os.setxattr(os.path.join(src, "hard"), "user.tag", b"\x00\x01x")
        return src

    def test_a_device_survives_the_trip(self):
        # zstd itself where it is installed; gzip in any case
        for compressor in (True, False) if shutil.which("zstd") else (False,):
            with self.subTest(zstd=compressor), \
                    mock.patch.object(tr.shutil, "which", lambda name, c=compressor: "/usr/bin/zstd" if c else None):
                src = self.make_tree()
                out = os.path.join(self.tmp, "dev.palemu")
                wall = os.path.join(self.tmp, "wall.png")
                with open(wall, "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\n" + b"0" * 10)
                fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                tr.write_archive(fd, json.loads(manifest()), src, wall, None)
                os.close(fd)
                with open(out, "rb") as f:
                    data = f.read()
                self.assertTrue(data.startswith(tr.ZSTD_MAGIC if compressor else tr.GZIP_MAGIC))
                got, mani = self.extract(data)
                self.assertEqual(mani["name"], "Farm")
                save = os.path.join(got, "data", "com.example.game", "files", "save.dat")
                with open(save, "rb") as f:
                    self.assertEqual(f.read(), b"progress" * 1000)
                self.assertEqual(os.stat(save).st_mode & 0o777, 0o600)
                self.assertEqual(os.stat(save).st_ino, os.stat(os.path.join(got, "hard")).st_ino)
                self.assertEqual(os.readlink(os.path.join(got, "data", "com.example.game", "lib")),
                                 "/data/app/~~x/base.apk")
                self.assertFalse(os.path.lexists(os.path.join(got, "pipe")))
                self.assertEqual(os.getxattr(os.path.join(got, "hard"), "user.tag"), b"\x00\x01x")
                self.assertTrue(os.path.isfile(os.path.join(os.path.dirname(got), "share", "wallpaper")))
                shutil.rmtree(src)


class SwappedWhileReadTest(TempDirs):
    """The owner can change a stopped device's data while it is written out (export) or copied
    (clone): a directory swapped for a link half-way must never be followed out of the tree."""

    def secret(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "shadow"), "w") as f:
            f.write("root's secret")
        return outside

    def test_export_never_follows_a_directory_swapped_for_a_link(self):
        outside = self.secret()
        src = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(src, "a"))
        os.makedirs(os.path.join(src, "foo"))
        with open(os.path.join(src, "foo", "shadow"), "w") as f:
            f.write("mine")
        swapped = []

        def swap():                         # after the first entries: foo becomes a link
            if not swapped and os.path.isdir(os.path.join(src, "foo")):
                os.rename(os.path.join(src, "foo"), os.path.join(src, "old"))
                os.symlink(outside, os.path.join(src, "foo"))
                swapped.append(1)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            tr._add_tree(tf, src, "data", swap)
        self.assertTrue(swapped)
        buf.seek(0)
        with tarfile.open(fileobj=buf) as tf:
            for m in tf:
                if m.isreg():
                    self.assertNotIn(b"secret", tf.extractfile(m).read(), m.name)

    def test_clone_copy_never_follows_a_link_and_keeps_what_android_needs(self):
        from palemu.daemon import storage
        outside = self.secret()
        src, dst = os.path.join(self.tmp, "src"), os.path.join(self.tmp, "dst")
        os.makedirs(os.path.join(src, "app", "files"))
        os.makedirs(dst)
        save = os.path.join(src, "app", "files", "save.dat")
        with open(save, "wb") as f:
            f.write(b"progress" * 100)
        os.chmod(save, 0o4640)
        os.link(save, os.path.join(src, "hard"))
        os.setxattr(save, "user.tag", b"x")
        os.symlink(outside, os.path.join(src, "app", "out"))       # a link stays a link
        os.mkfifo(os.path.join(src, "pipe"))
        real_open = os.open

        def swapping_open(path, flags, *a, dir_fd=None, **kw):
            # just before "files" is opened, it becomes a link to outside
            if path == "files" and dir_fd is not None and not os.path.islink(os.path.join(src, "app", "files")):
                os.rename(os.path.join(src, "app", "files"), os.path.join(src, "app", "was"))
                os.symlink(outside, os.path.join(src, "app", "files"))
            return real_open(path, flags, *a, dir_fd=dir_fd, **kw)
        with mock.patch.object(storage.os, "open", swapping_open):
            storage.copy_tree(src, dst)
        for root, _dirs, files in os.walk(dst):
            for name in files:
                with open(os.path.join(root, name), "rb") as f:
                    self.assertNotIn(b"secret", f.read())
        self.assertEqual(os.readlink(os.path.join(dst, "app", "out")), outside)
        self.assertFalse(os.path.lexists(os.path.join(dst, "pipe")))
        dst2 = os.path.join(self.tmp, "dst2")
        os.makedirs(dst2)
        storage.copy_tree(src, dst2)
        copy = os.path.join(self.tmp, "dst2", "app", "was", "save.dat")
        with open(copy, "rb") as f:
            self.assertEqual(f.read(), b"progress" * 100)
        self.assertEqual(os.stat(copy).st_mode & 0o7777, 0o640)            # no setuid
        self.assertEqual(os.stat(copy).st_ino, os.stat(os.path.join(dst2, "hard")).st_ino)
        self.assertEqual(os.getxattr(copy, "user.tag"), b"x")


class RefusedTest(TempDirs):
    def refused(self, *members, mani=None, msg=""):
        with self.assertRaisesRegex(tr.TransferError, msg):
            self.extract(archive(list(members), mani))

    def test_bad_paths_and_kinds(self):
        self.refused(entry("data/../escape"), msg="not allowed")
        self.refused(entry("data//x"), msg="not allowed")
        self.refused(entry("etc/passwd"), msg="unexpected entry")
        self.refused(entry("data/dev", tarfile.CHRTYPE), msg="kind of file")
        self.refused(entry("data/fifo", tarfile.FIFOTYPE), msg="kind of file")

    def test_never_through_a_link_it_made(self):
        self.refused(entry("data/up", tarfile.SYMTYPE, link="/etc"), entry("data/up/cron.d/x", data=b"evil"),
                     msg="through a link")
        self.refused(entry("data/up", tarfile.SYMTYPE, link=".."), entry("data/up/x", data=b"evil"),
                     msg="through a link")
        self.refused(entry("data/h", tarfile.LNKTYPE, link="etc/shadow"), msg="hard link")
        self.refused(entry("data/a", data=b"1"), entry("data/a", data=b"2"), msg="twice")

    def test_a_directory_where_it_made_a_link_changes_nothing_outside(self):
        """A link, then a directory of the same name: the directory's mode must never reach what
        the link points at (a directory anywhere on the host)."""
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside, mode=0o755)
        os.chmod(outside, 0o755)
        self.refused(entry("data/x", tarfile.SYMTYPE, link=outside), entry("data/x", tarfile.DIRTYPE, mode=0o777),
                     msg="both a directory")
        self.assertEqual(os.stat(outside).st_mode & 0o777, 0o755)

    def test_the_device_s_own_directory_keeps_this_pc_s_mode(self):
        got, _ = self.extract(archive([entry("data", tarfile.DIRTYPE, mode=0o777), entry("data/a", data=b"1")]))
        self.assertEqual(os.stat(got).st_mode & 0o777, 0o755)      # as made, not the file's 0777

    def test_more_than_it_has_room_for(self):
        data = archive([entry("data/zeros", data=bytes(5 << 20))])      # compresses to almost nothing
        dest = os.path.join(self.tmp, "room")
        os.makedirs(dest)
        r = tr.Reader(self.fd(data))
        self.addCleanup(r.close)
        ex = tr.Extractor(dest, os.path.join(self.tmp, "wall"), None, max_bytes=1 << 20)
        with self.assertRaisesRegex(tr.TransferError, "room"):
            for m in r.members():
                ex.member(r.tf, m)
        with mock.patch.object(tr, "MAX_ENTRIES", 2):
            self.refused(entry("data/a"), entry("data/b"), entry("data/c"), msg="too many")

    def test_setuid_dropped(self):
        got, _ = self.extract(archive([entry("data/bin", data=b"x", mode=0o4755)]))
        self.assertEqual(os.stat(os.path.join(got, "bin")).st_mode & 0o7777, 0o755)

    def test_manifest_checks(self):
        with self.assertRaisesRegex(tr.TransferError, "newer Palemu"):
            tr.check_manifest(manifest(format=2), trusted=False)
        with self.assertRaisesRegex(tr.TransferError, "doesn't know"):
            tr.check_manifest(manifest(android="99"), trusted=False)
        with self.assertRaisesRegex(tr.TransferError, "not a Palemu"):
            tr.Reader(self.fd(b"plain text, not a device"))
        m = tr.check_manifest(manifest(), trusted=False)
        for gone in ("gpu", "cpuset", "agent", "root", "cast"):
            self.assertNotIn(gone, m["settings"])
        self.assertEqual(m["settings"]["close_action"], "freeze")
        self.assertEqual(m["properties"], {"ro.product.model": "Pixel 7"})


class ExportFileTest(TempDirs):
    """A save over an earlier one: the earlier file stays until the new one is complete."""

    def daemon(self, call):
        from palemu import client
        d = client.Daemon.__new__(client.Daemon)
        d.call = call
        return d

    def test_a_failed_save_keeps_the_earlier_file(self):
        from palemu.client import DaemonError
        path = os.path.join(self.tmp, "Phone.palemu")
        with open(path, "wb") as f:
            f.write(b"yesterday's phone")
        extras = os.path.join(self.tmp, "extras.tar")
        open(extras, "wb").close()

        def full_disk(*a, **kw):
            raise DaemonError("No space left on device")
        with self.assertRaises(DaemonError):
            self.daemon(full_disk).export_device("2", path, extras)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"yesterday's phone")
        self.assertEqual(sorted(os.listdir(self.tmp)), ["Phone.palemu", "extras.tar"])
        self.assertFalse(os.path.exists(path + ".part"))

        def saves(_name, _iid, f, _x, timeout):
            os.write(f.take(), b"today's phone")
            return 13
        self.assertEqual(self.daemon(saves).export_device("2", path, extras), 13)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"today's phone")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_a_running_device_is_stopped_only_when_asked(self):
        """The app asks itself and says --stop; without a terminal nobody is asked."""
        d = mock.Mock()
        d.get.return_value = {"name": "Farm", "state": "RUNNING"}
        o = mock.Mock(id="2", file=os.path.join(self.tmp, "x.palemu"), stop=False)
        with mock.patch.object(cli, "daemon", return_value=d), mock.patch.object(cli.sys.stdin, "isatty",
                                                                               return_value=False), \
                mock.patch.object(cli, "stop_session") as stop, self.assertRaises(SystemExit), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            cli.cmd_export(o)
        self.assertIn("--stop", err.getvalue())
        stop.assert_not_called()


class ExtrasTest(TempDirs):
    def test_only_the_device_s_apps_travel_and_merging_keeps_what_is_here(self):
        cm.save("com.example.game", [cm.Control("tap", 0.5, 0.5, key=57)])
        cm.save("com.other.app", [cm.Control("tap", 0.1, 0.1, key=57)])
        ms.save(ms.Macro([(0, ["up", "p"])], name="Daily", app="com.example.game"))
        ms.save(ms.Macro([(0, ["up", "p"])], name="Other", app="com.other.app"))
        self.addCleanup(lambda: [os.unlink(cm.profile_path(n)) for n in cm.names()])
        self.addCleanup(lambda: [ms.delete(m.id) for m in ms.list_all()])
        extras = os.path.join(self.tmp, "extras.tar")
        self.assertEqual(cli.build_extras(extras), 4)
        src = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(src, "data", "com.example.game"))
        out = os.path.join(self.tmp, "dev.palemu")
        fd = os.open(out, os.O_WRONLY | os.O_CREAT, 0o600)
        with open(extras, "rb") as x:
            tr.write_archive(fd, json.loads(manifest()), src, None, x.fileno())
        os.close(fd)
        back = os.path.join(self.tmp, "back.tar")
        with tarfile.open(back, "w") as tf:
            with open(out, "rb") as f:
                self.extract(f.read(), extras=tf)
        with tarfile.open(back) as tf:
            self.assertEqual(sorted(m.name.split("/")[1] for m in tf), ["controls", "macros"])
        # on the other PC: a profile only where there is none, the macro once
        os.unlink(cm.profile_path("com.example.game"))
        self.assertEqual(cli.merge_extras(back), (1, 0))                    # "Daily" is already here
        self.assertEqual(cli.merge_extras(back), (0, 0))
        self.assertEqual(len([m for m in ms.list_all() if m.name == "Daily"]), 1)



class CutShortTest(TempDirs):
    """A device file that isn't all there never becomes a device, wherever it was cut."""

    def tar(self, end=True):
        members = [entry("data/a", data=b"1" * 700), entry("data/b", data=b"2" * 700)]
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(archive(members)))) as tf:
            stop = tf.getmembers()[-1].offset       # right before the last file: an end like any other
        raw = gzip.decompress(archive(members))
        return raw if end else raw[:stop]

    def packed(self, raw):
        yield gzip.compress(raw)
        if shutil.which("zstd"):
            yield subprocess.run(["zstd", "-qc"], input=raw, stdout=subprocess.PIPE, check=True).stdout

    def test_cut_between_two_files(self):
        for data in self.packed(self.tar(end=False)):
            with self.assertRaisesRegex(tr.TransferError, "its end is missing"):
                self.extract(data)
        for data in self.packed(self.tar()):
            self.extract(data)

    def test_cut_inside_a_file(self):
        with self.assertRaisesRegex(tr.TransferError, "is damaged"):
            self.extract(gzip.compress(self.tar(end=False)[:-600]))

    @unittest.skipUnless(shutil.which("zstd"), "needs zstd")
    def test_damage_only_zstd_can_see(self):
        whole = subprocess.run(["zstd", "-qc"], input=self.tar(), stdout=subprocess.PIPE, check=True).stdout
        with self.assertRaisesRegex(tr.TransferError, "zstd can't read all of it"):
            self.extract(whole + b"not zstd's")


if __name__ == "__main__":
    unittest.main()
