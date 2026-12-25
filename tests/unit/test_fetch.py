# SPDX-License-Identifier: GPL-3.0-or-later
"""Downloading a pinned file (fetch.py): resuming, progress, cancelling, the checksum."""
import errno
import fcntl
import hashlib
import io
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest import mock

from palemu import fetch
from palemu.daemon import util

BODY = b"0123456789"
SHA = hashlib.sha256(BODY).hexdigest()


class Response(io.BytesIO):
    def __init__(self, data: bytes, status: int, headers: dict):
        super().__init__(data)
        self.status, self.headers = status, headers


class Downloads(unittest.TestCase):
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


class DownloadTest(Downloads):
    def test_resumes_after_an_early_close(self):
        with open(self.dest + ".0123456789abcdef.part", "wb") as f:
            f.write(b"another build's")       # never extended
        with self.serve(Response(BODY[:4], 200, {"Content-Length": "10"}),       # closed early, no error
                        Response(BODY[4:], 206, {"Content-Range": "bytes 4-9/10"})), \
                mock.patch.object(fetch, "RETRY_S", (0,)):
            self.assertEqual(fetch.download("https://x/a.zip", SHA, self.dest, "a"), self.dest)
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), BODY)
        self.assertEqual(self.ranges, [None, "bytes=4-"])
        self.assertEqual(os.listdir(self.tmp.name), ["a.zip"])

    def test_progress_counts_the_whole_file(self):
        seen = []
        with self.serve(Response(BODY[:4], 200, {"Content-Length": "10"}),
                        Response(BODY[4:], 206, {"Content-Range": "bytes 4-9/10"})), \
                mock.patch.object(fetch, "RETRY_S", (0,)):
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



class RetryTest(Downloads):
    """What a try that failed leads to: a wait, a fresh start, or giving up at once."""

    def setUp(self):
        super().setUp()
        self.part = "{}.{}.part".format(self.dest, SHA[:16])
        self.waits = []

    def fail(self, *codes):
        """urlopen that answers with these errors (an HTTP status or an exception), then the file."""
        left = list(codes)

        def urlopen(req, timeout):
            self.ranges.append(req.get_header("Range"))
            if not left:
                return Response(BODY, 200, {"Content-Length": "10"})
            e = left.pop(0)
            if isinstance(e, Exception):
                raise e
            raise urllib.error.HTTPError(req.full_url, e, "no", {}, io.BytesIO())
        return mock.patch.object(fetch.urllib.request, "urlopen", urlopen)

    def fetch(self, **kw):
        with mock.patch.object(fetch.time, "sleep", self.waits.append):
            return fetch.download("https://x/a.zip", SHA, self.dest, "a", **kw)

    def test_a_whole_but_wrong_part_is_dropped_and_fetched_again(self):
        for size in (len(BODY), len(BODY) + 5):
            with self.subTest(size=size):
                with open(self.part, "wb") as f:
                    f.write(b"\0" * size)
                self.ranges.clear()
                with self.fail(416):        # nothing is left to send after its end
                    self.fetch()
                self.assertEqual(self.ranges, ["bytes={}-".format(size), None])
                self.assertEqual(self.waits, [])
                os.unlink(self.dest)

    def test_waits_a_little_longer_each_time(self):
        with self.fail(OSError("no route to host"), OSError("no route to host"), 503):
            self.fetch()
        self.assertEqual(self.waits, [1, 2, 4])

    def test_what_a_wait_cannot_mend_is_told_at_once(self):
        for e in (404, OSError(errno.ENOSPC, "No space left on device")):
            with self.subTest(e=e), self.fail(e), self.assertRaises(fetch.FetchError):
                self.fetch()
        self.assertEqual(self.waits, [])

    def test_cancel_ends_the_wait(self):
        cancel = threading.Event()
        threading.Timer(0.1, cancel.set).start()
        t = time.monotonic()
        with self.fail(*[OSError("no route to host")] * 5), mock.patch.object(fetch, "RETRY_S", (30,)), \
                self.assertRaises(fetch.Cancelled):
            fetch.download("https://x/a.zip", SHA, self.dest, "a", cancel=cancel)
        self.assertLess(time.monotonic() - t, 10)


class AloneTest(Downloads):
    def test_a_second_process_waits_and_then_uses_the_first_ones_file(self):
        fd = os.open(self.dest + ".lock", os.O_RDWR | os.O_CREAT)     # held as another process holds it
        fcntl.flock(fd, fcntl.LOCK_EX)
        done = threading.Event()

        def second():
            fetch.download("https://x/a.zip", SHA, self.dest, "a")
            done.set()
        with self.serve():
            t = threading.Thread(target=second, daemon=True)
            t.start()
            self.assertFalse(done.wait(0.4))
            with open(self.dest, "wb") as f:
                f.write(BODY)
            os.unlink(self.dest + ".lock")
            os.close(fd)
            self.assertTrue(done.wait(5))
        self.assertEqual(self.ranges, [])
        self.assertEqual(os.listdir(self.tmp.name), ["a.zip"])

    def test_only_its_owner_can_open_the_lock(self):
        modes = []

        def urlopen(_req, timeout):
            modes.append(os.stat(self.dest + ".lock").st_mode & 0o777)
            return Response(BODY, 200, {"Content-Length": "10"})
        with mock.patch.object(fetch.urllib.request, "urlopen", urlopen):
            fetch.download("https://x/a.zip", SHA, self.dest, "a")
        self.assertEqual(modes, [0o600])

    def test_cancel_ends_the_wait_for_the_other_one(self):
        fd = os.open(self.dest + ".lock", os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        cancel = threading.Event()
        cancel.set()
        with self.serve(), self.assertRaises(fetch.Cancelled):
            fetch.download("https://x/a.zip", SHA, self.dest, "a", cancel=cancel)

if __name__ == "__main__":
    unittest.main()
