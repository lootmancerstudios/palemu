# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/web-install.sh, the one-line installer: it runs a release's setup only if the download
is the file the script was made for."""
import functools
import hashlib
import http.server
import io
import os
import pathlib
import subprocess
import tarfile
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SETUP = '#!/bin/sh\necho "setup ran with: $*"\nif read -r line; then echo "typed: $line"; else echo "nothing to read"; fi\n'


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class WebInstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = pathlib.Path(tmp.name)
        (self.t / "www").mkdir()
        (self.t / "home").mkdir()
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as tar:
            info = tarfile.TarInfo("palemu-9.9.9/scripts/setup.sh")
            info.size = len(SETUP)
            tar.addfile(info, io.BytesIO(SETUP.encode()))
        self.archive = data.getvalue()
        (self.t / "www" / "palemu-9.9.9.tar.gz").write_bytes(self.archive)
        handler = functools.partial(Quiet, directory=str(self.t / "www"))
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def install(self, *args, sha=None, script=None):
        text = (ROOT / "scripts" / "web-install.sh").read_text() if script is None else script
        text = text.replace("@VERSION@", "9.9.9").replace("@SHA256@", sha or hashlib.sha256(self.archive).hexdigest())
        env = {"PATH": os.environ["PATH"], "HOME": str(self.t / "home"),
               "PALEMU_BASE": "http://127.0.0.1:{}".format(self.server.server_address[1])}
        # as "wget -qO- .../install.sh | sh -s -- ARGS": the script comes in on stdin, and there is no terminal
        r = subprocess.run(["sh", "-s", "--"] + list(args), input=text, env=env, capture_output=True, text=True,
                           timeout=60, start_new_session=True)
        return r.returncode, r.stdout + r.stderr

    def test_setup_runs_with_the_options_given(self):
        code, out = self.install("--check")
        self.assertEqual(code, 0, out)
        self.assertIn("setup ran with: --check", out)
        self.assertIn("nothing to read", out)       # never the rest of this script as its answers

    def test_a_download_that_is_another_file_is_not_run(self):
        code, out = self.install("--yes", sha="0" * 64)
        self.assertEqual(code, 1)
        self.assertIn("isn't the file it should be", out)
        self.assertNotIn("setup ran", out)

    def test_a_download_that_fails(self):
        (self.t / "www" / "palemu-9.9.9.tar.gz").unlink()
        code, out = self.install("--yes")
        self.assertEqual(code, 1)
        self.assertIn("couldn't download", out)

    def test_no_keyboard_and_no_yes_asks_for_one(self):
        code, out = self.install()
        self.assertEqual(code, 1)
        self.assertIn("Add --yes", out)
        self.assertNotIn("setup ran", out)

    def test_a_script_cut_short_runs_nothing(self):
        text = (ROOT / "scripts" / "web-install.sh").read_text()
        cut = text[:text.rindex('main "$@"')]
        code, out = self.install("--yes", script=cut)
        self.assertNotIn("setup ran", out)
        self.assertNotIn("Fetching", out)

    def test_the_release_fills_in_version_and_checksum(self):
        """make-release.sh's own sed line, run on the installer: nothing is left to fill in."""
        text = (ROOT / "scripts" / "make-release.sh").read_text()
        line = next(l for l in text.splitlines() if "scripts/web-install.sh > dist/install.sh" in l)
        sed = line.split(" scripts/web-install.sh")[0]
        out = subprocess.run(["sh", "-c", 'VERSION=9.8.7 SUM={}; {} "$0"'.format("a" * 64, sed),
                              str(ROOT / "scripts" / "web-install.sh")],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn('VERSION="9.8.7"\n', out)
        self.assertIn('SHA256="{}"\n'.format("a" * 64), out)
        self.assertNotIn("@", "".join(l for l in out.splitlines() if l.startswith(("VERSION=", "SHA256="))))


if __name__ == "__main__":
    unittest.main()
