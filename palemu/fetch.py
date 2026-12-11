# SPDX-License-Identifier: GPL-3.0-or-later
"""Downloading a pinned file: resumed when interrupted, checked against its SHA-256 before use.

Only the standard library: the root daemon fetches Android's images with it, the user's own
processes the voice typing pack (voice/pack.py)."""
import glob
import hashlib
import http.client
import logging
import os
import threading
import urllib.request
from typing import Callable, Optional

log = logging.getLogger("palemu")

CHUNK = 1 << 20                 # bytes read and written at a time; also how often progress is told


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
    Callers serialize calls for the same dest (they share its part files)."""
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
            if attempt == attempts - 1:
                raise FetchError("cannot download {}: {}".format(what, e))
            log.info("download of %s interrupted (%s); resuming", what, e)
    if sha256_file(part) != sha256:
        os.unlink(part)
        raise FetchError("the downloaded {} does not match the expected checksum".format(what))
    os.replace(part, dest)
    return dest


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
