# SPDX-License-Identifier: GPL-3.0-or-later
import io
import json
import os
import shutil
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
         "settings": {"cpus": "2", "gpu": "0000:01:00.0", "cpuset": "0-3", "agent": "on", "root": "true",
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
        for gone in ("gpu", "cpuset", "agent", "root"):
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


if __name__ == "__main__":
    unittest.main()
