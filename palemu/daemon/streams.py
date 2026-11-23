# SPDX-License-Identifier: GPL-3.0-or-later
"""Streams into and out of a running Android: APK installs and screenshots.

Both go through lxc-attach, which chowns and chmods its stdio, so it never gets the caller's file
descriptor: the daemon pumps the data through pipes of its own, with a deadline, as a hung pm or
screencap would otherwise hold the instance's lock forever.
"""
import os
import selectors
import subprocess
import time
import zipfile
from typing import BinaryIO, Optional

from .. import paths
from ..instance import Instance
from .util import android_attach_env, log

XAPK_MAX = 8 << 30          # the APKs of one XAPK unpacked (its OBBs aren't installed)
PM_TIMEOUT = 900            # seconds a pm command may take, its APK's streaming included
SCREENCAP_TIMEOUT_S = 60
AFTER_EXIT_S = 5            # what pm leaves holding our pipes (system_server) gets this long
CHUNK = 1 << 20


def install_apk(inst: Instance, fd: int, filename: str) -> str:
    """Stream an APK into 'pm install -S' over stdin, or the APKs of an XAPK into one install session.

    Nothing is staged in the instance's data dir: its top level belongs to the
    user, so a root write there could be redirected through a planted symlink.
    """
    src = os.fdopen(fd, "rb", closefd=True)
    try:
        if filename.lower().endswith(".xapk"):
            out = _install_xapk(inst, src)
        else:
            out = _pm(inst, ["install", "-r", "-S", str(os.fstat(src.fileno()).st_size)], src)
    finally:
        src.close()
    log.info("%s: install %r: %s", inst.id, filename, out)
    return out


def _install_xapk(inst: Instance, src: BinaryIO) -> str:
    """An XAPK is a zip of the app's APKs (base and splits): each is streamed from it into
    one pm install session. OBB files some XAPKs carry are not copied."""
    try:
        z = zipfile.ZipFile(src)
    except zipfile.BadZipFile:
        raise RuntimeError("install failed: not an XAPK file")
    with z:
        apks = [i for i in z.infolist() if "/" not in i.filename and i.filename.lower().endswith(".apk")]
        if not apks:
            raise RuntimeError("install failed: no APKs in this XAPK")
        if sum(i.file_size for i in apks) > XAPK_MAX:      # sizes the zip claims: a bomb's are huge
            raise RuntimeError("install failed: this XAPK's APKs are over {} GB".format(XAPK_MAX >> 30))
        out = _pm(inst, ["install-create", "-r", "-S", str(sum(i.file_size for i in apks))])
        session = out[out.find("[") + 1:out.find("]")]
        if not session.isdigit():
            raise RuntimeError("install failed: " + out[-500:])
        try:
            for n, i in enumerate(apks):
                with z.open(i) as member:  # names are the zip's: never handed to pm
                    _pm(inst, ["install-write", "-S", str(i.file_size), session, "{}.apk".format(n), "-"],
                        member)
            return _pm(inst, ["install-commit", session])
        except BaseException:
            _pm(inst, ["install-abandon", session], check=False)
            raise


def _pump(p: subprocess.Popen, src: Optional[BinaryIO], sinks: dict, timeout: float) -> None:
    """Feed src (a file object, or None) into p's stdin and each of p's output pipes into its sink
    (a function taking bytes) until they close, then reap p. Past timeout, p is killed and our
    ends of the pipes are closed; AFTER_EXIT_S after p exits too.

    One thread and select: lxc-attach hands its pipes straight to the command in the container
    (there's no tty), so killing it closes none of them, and a read or write blocked on a hung pm
    or screencap would outlive any kill (and hold the instance lock)."""
    deadline = time.monotonic() + timeout
    sel = selectors.DefaultSelector()
    for f, sink in sinks.items():
        sel.register(f, selectors.EVENT_READ, sink)
    if src is not None:
        os.set_blocking(p.stdin.fileno(), False)
        sel.register(p.stdin, selectors.EVENT_WRITE)
    elif p.stdin:
        p.stdin.close()
    pending = b""
    try:
        while sel.get_map():
            if p.poll() is not None:
                deadline = min(deadline, time.monotonic() + AFTER_EXIT_S)
            left = deadline - time.monotonic()
            if left <= 0:
                p.kill()
                break
            for key, _ in sel.select(min(left, 1)):
                pending, still_open = _move(key, p, src, pending)
                if not still_open:
                    sel.unregister(key.fileobj)
                    key.fileobj.close()
    except BaseException:
        p.kill()                # a source or write error: don't leave lxc-attach behind
        raise
    finally:
        sel.close()
        _reap(p, sinks, deadline)


def _move(key, p: subprocess.Popen, src: Optional[BinaryIO], pending) -> tuple:
    """One ready pipe's turn: the next of src into p's stdin, or an output into its sink. Returns
    what of src is still to write, and whether the pipe stays open."""
    if key.fileobj is p.stdin:
        pending = pending or memoryview(src.read(CHUNK))
        try:
            if pending:
                return pending[os.write(key.fd, pending):], True
        except BlockingIOError:
            return pending, True
        except OSError:
            pass    # pm exited early; its output says why
        return pending, False
    data = os.read(key.fd, CHUNK)
    if data:
        key.data(data)
        return pending, True
    return pending, False


def _reap(p: subprocess.Popen, sinks: dict, deadline: float) -> None:
    for f in (p.stdin, *sinks):
        if f:
            f.close()
    try:
        p.wait(max(deadline - time.monotonic(), 0))
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


def _pm(inst: Instance, args: list, src: Optional[BinaryIO] = None, check: bool = True) -> str:
    """Run 'pm ARGS' in the instance, src (a file object) on its stdin; returns its output."""
    # lxc-attach chowns/chmods its stdio, so it must never get the caller's
    # file descriptor directly: feed the APK through a pipe instead.
    env = android_attach_env(inst.id)
    cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", inst.container, "--clear-env"]
    for k, v in env.items():
        cmd += ["--set-var", "{}={}".format(k, v)]
    cmd += ["--", "/system/bin/pm"] + args
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = [], []
    _pump(p, src, {p.stdout: out.append, p.stderr: err.append}, PM_TIMEOUT)
    out = b"".join(out + err).decode("utf-8", "replace").strip()
    if check and (p.returncode != 0 or "Success" not in out):
        raise RuntimeError("install failed: " + out[-500:])
    return out


def screenshot(inst: Instance, fd: int) -> int:
    """Write a PNG of the Android screen to fd (never handed to lxc-attach itself); returns its size."""
    out = os.fdopen(fd, "wb", closefd=True)
    try:
        cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", inst.container, "--clear-env",
               "--set-var", "PATH=/system/bin:/system/xbin:/vendor/bin", "--",
               "/system/bin/screencap", "-p"]
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        size = 0

        def write(chunk: bytes) -> None:
            nonlocal size
            out.write(chunk)
            size += len(chunk)
        _pump(p, None, {p.stdout: write}, SCREENCAP_TIMEOUT_S)   # a hung screencap (e.g. re-frozen) would block the read
        if p.returncode != 0 or size == 0:
            raise RuntimeError("screencap failed")
        return size
    finally:
        out.close()
