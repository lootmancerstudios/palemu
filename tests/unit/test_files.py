# SPDX-License-Identifier: GPL-3.0-or-later
"""Writing a file whole, and the small JSON files read back; the user's folders and file names."""
import os
import stat
import tempfile
import unittest
from unittest import mock

from palemu import files, paths


class WriteTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name

    def test_text_or_bytes_with_its_mode_and_nothing_left_beside_it(self):
        p = os.path.join(self.dir, "a")
        files.write_atomic(p, "one", 0o600)
        files.write_atomic(p, b"two")
        with open(p, "rb") as f:
            self.assertEqual(f.read(), b"two")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o644)
        files.write_atomic(p, "three", 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertEqual(os.listdir(self.dir), ["a"])

    def test_a_failed_write_leaves_the_old_file(self):
        p = os.path.join(self.dir, "a")
        files.write_atomic(p, "old")
        with mock.patch.object(files.os, "replace", side_effect=OSError("full")), self.assertRaises(OSError):
            files.write_atomic(p, "new")
        with open(p) as f:
            self.assertEqual(f.read(), "old")
        self.assertEqual(os.listdir(self.dir), ["a"])

    def test_never_through_a_link_at_the_temporary_name(self):
        target = os.path.join(self.dir, "elsewhere")
        os.symlink(target, os.path.join(self.dir, "a.tmp"))
        with self.assertRaises(OSError):
            files.write_atomic(os.path.join(self.dir, "a"), "x")
        self.assertFalse(os.path.exists(target))

    def test_json_round_trip_and_what_isnt_an_object(self):
        p = os.path.join(self.dir, "sub", "s.json")
        files.write_json(p, {"a": 1}, makedirs=True)
        self.assertEqual(files.read_json(p), {"a": 1})
        files.write_atomic(p, "[1]")
        self.assertEqual(files.read_json(p), {})
        files.write_atomic(p, "{not json")
        self.assertEqual(files.read_json(p), {})
        self.assertEqual(files.read_json(os.path.join(self.dir, "missing")), {})


class PathsTest(unittest.TestCase):
    def test_the_users_folders_follow_xdg_or_home(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/c", "XDG_DATA_HOME": "/d"}):
            self.assertEqual(paths.user_config_dir(), "/c/palemu")
            self.assertEqual(paths.user_data_dir(), "/d/palemu")
            self.assertEqual(paths.user_applications_dir(), "/d/applications")
        with mock.patch.dict(os.environ, {"HOME": "/h"}, clear=True):
            self.assertEqual(paths.user_config_dir(), "/h/.config/palemu")
            self.assertEqual(paths.user_cache_dir(), "/h/.cache/palemu")

    def test_a_safe_file_name(self):
        self.assertEqual(paths.safe_name("Rom #3: main/alt", "device"), "Rom _3_ main_alt")
        self.assertEqual(paths.safe_name(" ../.. ", "device"), "_")           # no way out of the folder
        self.assertEqual(paths.safe_name(" .. ", "device"), "device")

    def test_a_module_run_finds_this_copy(self):
        with mock.patch.dict(os.environ, {"PYTHONPATH": "/x"}):
            self.assertEqual(paths.module_env()["PYTHONPATH"],
                             os.path.dirname(paths.PKG_DIR) + os.pathsep + "/x")


if __name__ == "__main__":
    unittest.main()
