# SPDX-License-Identifier: GPL-3.0-or-later
"""Downloading a pinned file: resumed when interrupted, checked against its SHA-256 before use.

Only the standard library: the root daemon fetches Android's images with it, the user's own
processes the voice typing pack (voice/pack.py)."""
import contextlib
import errno
import fcntl
import glob
import hashlib
import http.client
import logging
import os
import threading
import time
import urllib.request
from typing import Callable, Iterator, Optional

log = logging.getLogger("palemu")

CHUNK = 1 << 20                 # bytes read and written at a time; also how often progress is told
RETRY_S = (1, 2, 4, 8)          # waits between attempts: a network just back from suspend takes a moment
LOCK_POLL_S = 0.2


class FetchError(RuntimeError):
    pass


class Cancelled(FetchError):
    """The caller's cancel event was set: the part file stays, so the next try resumes."""


def download(url: str, sha256: str, dest: str, what: str, attempts: int = 5,
             progress: Optional[Callable[[int, int], None]] = None,
             cancel: Optional[threading.Event] = None) -> str:
    """Fetch url to dest unless dest already has the expected sha256; returns dest. An
    interrupted download resumes (also on the next call) from a part file named by the hash:
    one of another build is dropped, never extended. progress(done, total) is called as bytes
    arrive (total 0 when the server doesn't say); cancel stops it between chunks.
    One download of dest at a time, also across processes (they share its part files)."""
    with _alone(dest, cancel):
        return _download(url, sha256, dest, what, attempts, progress, cancel)


def _download(url: str, sha256: str, dest: str, what: str, attempts: int,
              progress: Optional[Callable[[int, int], None]], cancel: Optional[threading.Event]) -> str:
    if os.path.isfile(dest) and sha256_file(dest) == sha256:
        return dest
    log.info("downloading %s", what)
    part = "{}.{}.part".format(dest, sha256[:16])
    for old in glob.glob(glob.escape(dest) + ".*.part"):
        if old != part:
            os.unlink(old)
    if os.path.isfile(part) and sha256_file(part) == sha256:
        attempts = 0          # finished before (a range past the end would fail)
    for attempt in range(attempts):
        try:
            _fetch_part(url, part, progress, cancel)
            break
        except Cancelled:
            raise
        except (OSError, http.client.HTTPException) as e:   # IncompleteRead: a chunked transfer cut short
            code = getattr(e, "code", None)
            if code == 416 and os.path.exists(part):
                os.unlink(part)     # it has all the bytes, or more, and they are wrong: start over
            if attempt == attempts - 1 or code in (401, 403, 404, 410) or e.args[:1] == (errno.ENOSPC,):
                raise FetchError("cannot download {}: {}".format(what, e))
            log.info("download of %s interrupted (%s); resuming", what, e)
            if code != 416:
                _pause(RETRY_S[min(attempt, len(RETRY_S) - 1)], cancel)
    if sha256_file(part) != sha256:
        os.unlink(part)
        raise FetchError("the downloaded {} does not match the expected checksum".format(what))
    os.replace(part, dest)
    return dest


@contextlib.contextmanager
def _alone(dest: str, cancel: Optional[threading.Event]) -> Iterator[None]:
    """Wait for any other download of dest to end. The lock is a file beside it, gone again
    afterwards, that only its owner can open: anyone who can read a file can lock it, and keep
    the daemon waiting. It goes with its process; a filesystem without locks does without."""
    path = dest + ".lock"
    while True:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                ours = os.path.exists(path) and os.path.samestat(os.fstat(fd), os.stat(path))
            except BlockingIOError:
                ours = False
            except OSError:
                ours = True
            if ours:            # else held, or removed by the one that held it: again, on a new one
                try:
                    yield
                finally:
                    with contextlib.suppress(OSError):
                        os.unlink(path)
                return
        finally:
            os.close(fd)
        _pause(LOCK_POLL_S, cancel)


def _pause(seconds: float, cancel: Optional[threading.Event]) -> None:
    if cancel is None:
        time.sleep(seconds)
    elif cancel.wait(seconds):
        raise Cancelled("cancelled")


def _fetch_part(url: str, part: str, progress: Optional[Callable[[int, int], None]],
                cancel: Optional[threading.Event]) -> None:
    """Add the rest of url to part (all of it when the server can't resume)."""
    have = os.path.getsize(part) if os.path.exists(part) else 0
    req = urllib.request.Request(mirror(url), headers={"Range": "bytes={}-".format(have)} if have else {})
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "ab" if r.status == 206 else "wb") as f:
        size = r.headers.get("Content-Range", "").rpartition("/")[2] if r.status == 206 \
            else r.headers.get("Content-Length") or ""
        total = int(size) if size.isdigit() else 0
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled("cancelled")
            chunk = r.read(CHUNK)
            if not chunk:
                break
            f.write(chunk)
            if progress:
                progress(f.tell(), total)
        # a server closing the connection early ends the copy as if it were complete
        if total and f.tell() < total:
            raise OSError("the connection closed at {} of {} bytes".format(f.tell(), total))


def mirror(url: str) -> str:
    """SourceForge's automatic mirrors can crawl at ~100 KB/s: use its master server."""
    prefix = "https://sourceforge.net/projects/"
    if url.startswith(prefix) and "/files/" in url:
        project, _, path = url[len(prefix):].partition("/files/")
        return "https://master.dl.sourceforge.net/project/{}/{}".format(project, path.rsplit("/download", 1)[0])
    return url


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()
