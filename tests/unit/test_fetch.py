# SPDX-License-Identifier: GPL-3.0-or-later
"""Downloading a pinned file (fetch.py): resuming, progress, cancelling, the checksum."""
import hashlib
import io
import os
import tempfile
import threading
import unittest
from unittest import mock

from palemu import fetch
from palemu.daemon import util

BODY = b"0123456789"
SHA = hashlib.sha256(BODY).hexdigest()


class Response(io.BytesIO):
    def __init__(self, data: bytes, status: int, headers: dict):
        super().__init__(data)
        self.status, self.headers = status, headers


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dest = os.path.join(self.tmp.name, "a.zip")
        self.ranges = []

    def serve(self, *replies):
        replies = list(replies)

        def urlopen(req, timeout):
            self.ranges.append(req.get_header("Range"))
            return replies.pop(0)
        return mock.patch.object(fetch.urllib.request, "urlopen", urlopen)

    def test_resumes_after_an_early_close(self):
        with open(self.dest + ".0123456789abcdef.part", "wb") as f:
            f.write(b"another build's")       # never extended
        with self.serve(Response(BODY[:4], 200, {"Content-Length": "10"}),       # closed early, no error
                        Response(BODY[4:], 206, {"Content-Range": "bytes 4-9/10"})):
            self.assertEqual(fetch.download("https://x/a.zip", SHA, self.dest, "a"), self.dest)
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), BODY)
        self.assertEqual(self.ranges, [None, "bytes=4-"])
        self.assertEqual(os.listdir(self.tmp.name), ["a.zip"])

    def test_progress_counts_the_whole_file(self):
        seen = []
        with self.serve(Response(BODY[:4], 200, {"Content-Length": "10"}),
                        Response(BODY[4:], 206, {"Content-Range": "bytes 4-9/10"})):
            fetch.download("https://x/a.zip", SHA, self.dest, "a", progress=lambda done, total: seen.append((done, total)))
        self.assertEqual(seen, [(4, 10), (10, 10)])

    def test_cancel_keeps_the_part_to_resume(self):
        cancel = threading.Event()
        cancel.set()
        with self.serve(Response(BODY, 200, {"Content-Length": "10"})):
            with self.assertRaises(fetch.Cancelled):
                fetch.download("https://x/a.zip", SHA, self.dest, "a", cancel=cancel)
        self.assertFalse(os.path.exists(self.dest))
        with self.serve(Response(BODY, 200, {"Content-Length": "10"})):
            fetch.download("https://x/a.zip", SHA, self.dest, "a")
        self.assertEqual(self.ranges, [None, None])         # the part was empty: nothing to resume

    def test_a_wrong_file_is_refused(self):
        with self.serve(Response(b"not it", 200, {"Content-Length": "6"})):
            with self.assertRaises(fetch.FetchError):
                fetch.download("https://x/a.zip", SHA, self.dest, "a", attempts=1)
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_already_there_is_not_fetched(self):
        with open(self.dest, "wb") as f:
            f.write(BODY)
        with self.serve():
            fetch.download("https://x/a.zip", SHA, self.dest, "a")
        self.assertEqual(self.ranges, [])

    def test_the_daemon_gets_its_own_error(self):
        with self.serve(Response(b"not it", 200, {"Content-Length": "6"})):
            with self.assertRaises(util.CommandError):
                util.download("https://x/a.zip", SHA, self.dest, "a", attempts=1)

    def test_sourceforge_master_mirror(self):
        self.assertEqual(fetch.mirror("https://sourceforge.net/projects/waydroid/files/images/a/b.zip/download"),
                         "https://master.dl.sourceforge.net/project/waydroid/images/a/b.zip")
        self.assertEqual(fetch.mirror("https://github.com/x/y.zip"), "https://github.com/x/y.zip")


if __name__ == "__main__":
    unittest.main()
