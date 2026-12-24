# SPDX-License-Identifier: GPL-3.0-or-later
"""Looking for a newer Palemu (updates.py) and `palemu update`."""
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from palemu import updates


def release(tag, draft=False, prerelease=True):
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease}


class VersionTest(unittest.TestCase):
    def test_versions_compare_as_numbers(self):
        self.assertEqual(updates.version_key("v0.7.10"), (0, 7, 10))
        self.assertGreater(updates.version_key("0.7.10"), updates.version_key("0.7.9"))
        for bad in ("", "v", "0.7.x", "latest", "1..2"):
            self.assertIsNone(updates.version_key(bad), bad)
        self.assertTrue(updates.is_newer("0.7.6", "0.7.5"))
        self.assertFalse(updates.is_newer("0.7.5", "0.7.5"))
        self.assertFalse(updates.is_newer(None, "0.7.5"))

    def test_the_newest_release_pre_releases_included_drafts_not(self):
        self.assertEqual(updates.newest([release("v0.7.4"), release("v0.7.10"), release("v0.7.9"),
                                         release("v0.8.0", draft=True), {"tag_name": "nightly"}, "junk"]),
                         "0.7.10")
        self.assertIsNone(updates.newest([]))


class CheckTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": d.name + "/cache", "XDG_CONFIG_HOME": d.name + "/config"})
        env.start()
        self.addCleanup(env.stop)
        self.asked = []

    def fetch(self, answer):
        def f():
            self.asked.append(answer)
            return answer
        return f

    def test_github_is_asked_once_a_day(self):
        self.assertEqual(updates.latest(now=1000, fetch=self.fetch("0.7.6")), "0.7.6")
        self.assertEqual(updates.latest(now=1000 + 3600, fetch=self.fetch("0.7.7")), "0.7.6")    # cached
        self.assertEqual(updates.latest(now=1000 + updates.CHECK_EVERY_S, fetch=self.fetch("0.7.7")), "0.7.7")
        self.assertEqual(self.asked, ["0.7.6", "0.7.7"])
        self.assertEqual(updates.latest(force=True, now=1000 + updates.CHECK_EVERY_S + 1,
                                        fetch=self.fetch("0.7.8")), "0.7.8")

    def test_a_page_opened_to_see_wants_a_fresher_answer(self):
        """The morning's answer predates a release made at noon: the About page asks again."""
        updates.latest(now=0, fetch=self.fetch("0.7.7"))
        later = updates.FRESH_S + 1
        self.assertEqual(updates.latest(now=later, fetch=self.fetch("0.7.8")), "0.7.7")      # the banner's day
        self.assertEqual(updates.latest(now=later, fetch=self.fetch("0.7.8"), max_age=updates.FRESH_S), "0.7.8")
        self.assertEqual(updates.latest(now=later + 60, fetch=self.fetch("0.7.9"), max_age=updates.FRESH_S), "0.7.8")
        self.assertEqual(self.asked, ["0.7.7", "0.7.8"])

    def test_offline_keeps_what_was_known_and_waits_a_day(self):
        updates.latest(now=0, fetch=self.fetch("0.7.6"))
        day = updates.CHECK_EVERY_S
        self.assertEqual(updates.latest(now=day, fetch=self.fetch(None)), "0.7.6")
        self.assertEqual(updates.latest(now=day + 60, fetch=self.fetch("0.7.9")), "0.7.6")      # not asked again yet
        self.assertEqual(len(self.asked), 2)

    def test_asked_and_offline_says_it_couldn_t_reach_github(self):
        """Not yesterday's answer, which would say "up to date" about a release made since."""
        updates.latest(now=0, fetch=self.fetch("0.7.6"))
        self.assertIsNone(updates.latest(force=True, now=60, fetch=self.fetch(None)))
        self.assertEqual(updates.latest(now=120, fetch=self.fetch("0.7.9")), "0.7.6")       # still kept

    def test_switched_off_it_asks_nothing_unless_told_to(self):
        updates.set_checking(False)
        self.assertFalse(updates.checking())
        self.assertIsNone(updates.latest(now=0, fetch=self.fetch("0.7.6")))
        self.assertEqual(self.asked, [])
        self.assertEqual(updates.latest(force=True, now=0, fetch=self.fetch("0.7.6")), "0.7.6")
        updates.set_checking(True)
        self.assertTrue(updates.checking())

    def test_known_reads_only_the_last_answer(self):
        self.assertIsNone(updates.known())
        with mock.patch.object(updates, "__version__", "0.7.5"):
            updates.latest(now=0, fetch=self.fetch("0.7.6"))
            self.assertEqual(updates.known(), "0.7.6")
            updates.latest(force=True, now=1, fetch=self.fetch("0.7.5"))
            self.assertIsNone(updates.known())

    def test_githubs_answer(self):
        body = json.dumps([release("v0.7.5"), release("v0.7.6")]).encode()
        opener = mock.MagicMock()
        opener.return_value.__enter__.return_value = io.BytesIO(body)
        self.assertEqual(updates._fetch(opener), "0.7.6")
        req = opener.call_args.args[0]
        self.assertEqual(req.full_url, updates.RELEASES_URL)
        self.assertTrue(req.get_header("User-agent").startswith("palemu/"))
        for broken in (b"not json", b'{"message": "rate limited"}'):
            opener.return_value.__enter__.return_value = io.BytesIO(broken)
            self.assertIsNone(updates._fetch(opener))
        self.assertIsNone(updates._fetch(mock.Mock(side_effect=OSError("offline"))))


class InstallTest(unittest.TestCase):
    def test_the_install_command_fetches_that_release_with_curl_or_wget(self):
        cmd = updates.install_command("0.7.6")
        url = "https://github.com/lootmancerstudios/palemu/releases/download/v0.7.6/install.sh"
        self.assertEqual(cmd, "{{ curl -sSfL {0} || wget -qO- {0}; }} | sh -s -- --update".format(url))

    def test_the_version_installed_is_read_from_the_files(self):
        """A window still running the version before an update sees the one installed under it."""
        with tempfile.TemporaryDirectory() as d:
            init = os.path.join(d, "__init__.py")
            with open(init, "w") as f:
                f.write('"""Palemu."""\nHOMEPAGE = "x"\n__version__ = "0.8.0"\n')
            self.assertEqual(updates.installed(init), "0.8.0")
            with open(init, "w") as f:
                f.write("half written")
            self.assertEqual(updates.installed(init), updates.__version__)
        self.assertEqual(updates.installed(os.path.join(d, "gone.py")), updates.__version__)
        self.assertEqual(updates.installed(), updates.__version__)     # these files, this version

    def test_a_terminal_that_stays_open_at_the_end(self):
        installed = {"gnome-terminal": "/usr/bin/gnome-terminal", "xterm": "/usr/bin/xterm"}
        argv = updates.terminal_argv("echo hi", which=installed.get)
        self.assertEqual(argv[:4], ["/usr/bin/gnome-terminal", "--", "sh", "-c"])
        self.assertTrue(argv[4].startswith("echo hi; ") and "read _" in argv[4])
        self.assertEqual(updates.terminal_argv("x", which={"konsole": "/k"}.get)[:2], ["/k", "-e"])
        self.assertIsNone(updates.terminal_argv("x", which=lambda name: None))


class CommandTest(unittest.TestCase):
    def run_cmd(self, newest, **opts):
        from palemu.cli import update
        o = mock.Mock(notify=None, check=False)
        for k, v in opts.items():
            setattr(o, k, v)
        with mock.patch.object(update.updates, "latest", return_value=newest), \
                mock.patch.object(update, "__version__", "0.7.5"), \
                mock.patch.object(update.updates, "__version__", "0.7.5"), \
                mock.patch.object(update, "_running", return_value=2), \
                mock.patch.object(update.os, "execvp") as execvp, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            update.cmd_update(o)
        return execvp, out.getvalue()

    def test_installs_a_newer_one(self):
        execvp, out = self.run_cmd("0.7.6")
        self.assertIn("The 2 devices running now keep running, and will use the new version once", out)
        execvp.assert_called_once_with("sh", ["sh", "-c", updates.install_command("0.7.6")])

    def test_check_only_or_nothing_newer(self):
        execvp, out = self.run_cmd("0.7.6", check=True)
        execvp.assert_not_called()
        self.assertIn("palemu update", out)
        execvp, out = self.run_cmd("0.7.5")
        execvp.assert_not_called()
        self.assertIn("is the newest", out)


if __name__ == "__main__":
    unittest.main()
