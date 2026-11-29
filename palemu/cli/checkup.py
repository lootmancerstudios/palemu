# SPDX-License-Identifier: GPL-3.0-or-later
"""`palemu selftest`: start a device and see that Android draws its screen. `palemu report`: one
file with what a problem report needs.

The self-test answers what installing can't: whether Android runs on this computer's graphics. It
starts the device, waits for Android, takes a picture of its screen from inside Android and looks
whether anything was drawn (a screen of one colour is a renderer that drew nothing).
"""
import io
import os
import subprocess
import sys
import time

from .. import paths, report
from ..client import DaemonError, start_session, stop_session
from .common import ACTIVE, daemon, platform_service, stop_stock, wait_state

WORKS, FAILED, NOT_TRIED = 0, 1, 2      # exit codes
BOOT_S = 300                # a first start fetches and prepares more than a later one
PICTURE_S = 45              # Android has booted: its first screen may take a moment more
MIN_SHADES = 6              # distinct colours a drawn screen has at the very least


def shades(png: bytes) -> int:
    """How many distinct colours (coarsely) a PNG has: 1 is a blank screen."""
    import cairo
    surface = cairo.ImageSurface.create_from_png(io.BytesIO(png))
    data, stride = bytes(surface.get_data()), surface.get_stride()
    w, h = surface.get_width(), surface.get_height()
    seen = set()
    for y in range(0, h, max(1, h // 64)):
        row = y * stride
        for x in range(0, w, max(1, w // 64)):
            px = data[row + 4 * x:row + 4 * x + 3]
            seen.add((px[0] >> 4, px[1] >> 4, px[2] >> 4))
    return len(seen)


def picture(d, iid: str) -> bytes:
    """A PNG of the device's screen as Android drew it, or b""."""
    import dbus
    fd = os.memfd_create("palemu-selftest", os.MFD_CLOEXEC)
    try:
        d.call("Screenshot", iid, dbus.types.UnixFd(fd), timeout=30)
        os.lseek(fd, 0, os.SEEK_SET)
        png = b""
        while chunk := os.read(fd, 1 << 20):
            png += chunk
    except DaemonError:
        return b""
    finally:
        os.close(fd)
    return png if png.startswith(b"\x89PNG") else b""


def reason(lines: list) -> str:
    """What a session's last start said went wrong: its own ERROR line, else its last complaint;
    never systemd's "Failed with result", which says nothing."""
    for n in range(len(lines) - 1, -1, -1):         # this start only
        if "Started palemu session" in lines[n]:
            lines = lines[n + 1:]
            break
    own = [line.strip() for line in lines if ".service:" not in line and line.strip()]
    for line in reversed(own):
        if line.startswith("ERROR "):
            return line[len("ERROR "):]
    for line in reversed(own):
        low = line.lower()
        if "error" in low or "failed" in low or "needs" in low or "can't" in low:
            return line
    return ""


def why_not(iid: str) -> str:
    """The last thing the device's session said went wrong, for a start that failed."""
    if paths.systemd_booted():
        r = subprocess.run(["journalctl", "--user", "-u", "palemu-session-{}".format(iid), "-n", "40", "--no-pager",
                            "-o", "cat"], capture_output=True, text=True, errors="replace")
        lines = r.stdout.splitlines()
    else:
        try:
            with open(os.path.join(paths.user_cache_dir(), "session-{}.log".format(iid)), errors="replace") as f:
                lines = f.readlines()[-40:]
        except OSError:
            lines = []
    return report.scrub(reason(lines))[:300]


def booted(d, iid: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if d.get(iid)["state"] not in ACTIVE:
            return False        # it stopped again
        try:
            if platform_service(iid, timeout=5).getprop("sys.boot_completed", "") == "1":
                return True
        except DaemonError:
            pass
        time.sleep(1)
    return False


def selftest(d, iid: str, window: bool, timeout: float, say=print) -> tuple:
    """(exit code, what to tell the user, whether this started the device)."""
    info = d.get(iid)
    started = False
    if info["state"] not in ACTIVE:
        if info["state"] != "STOPPED":
            return NOT_TRIED, "device #{} is {}: try again in a moment".format(iid, info["state"].lower()), False
        if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
            return NOT_TRIED, "no desktop session here to start Android in (run this from your desktop)", False
        say("Starting Android: a first start takes a minute or two...")
        if iid == "0":
            stop_stock()
        start_session(iid, background=not window)
        started = True
        if wait_state(d, iid, ACTIVE) not in ACTIVE:
            return FAILED, "Android didn't start. " + (why_not(iid) or "See: palemu log {}".format(iid)), started
    elif info["state"] == "FROZEN":
        d.unfreeze(iid)
    if not booted(d, iid, timeout):
        return FAILED, ("Android started but didn't finish starting up within {} minutes. ".format(int(timeout // 60))
                        + why_not(iid)).strip(), started
    deadline = time.time() + PICTURE_S
    best = 0
    while time.time() < deadline:
        png = picture(d, iid)
        if png:
            try:
                best = max(best, shades(png))
            except Exception:  # noqa: BLE001  a picture that can't be read counts as none
                pass
            if best >= MIN_SHADES:
                return WORKS, "Android started and drew its screen.", started
        time.sleep(3)
    if best:
        return FAILED, "Android started, but its screen stayed blank: the graphics driver drew nothing.", started
    return FAILED, "Android started, but gave no picture of its screen.", started


def cmd_selftest(o) -> None:
    d = daemon()
    iid = o.id
    if not iid:
        ids = sorted((i for i in d.list() if i["id"] != "0"), key=lambda i: int(i["index"]))
        if not ids:
            print("There is no device yet: make one with  palemu create --name \"Account 1\"")
            sys.exit(NOT_TRIED)
        iid = ids[0]["id"]
    try:
        code, text, started = selftest(d, iid, not o.background, o.timeout)
    except DaemonError as e:
        code, text, started = FAILED, str(e), False
    print(text)
    if code == FAILED:
        print("To get help, send the file this makes:  palemu report")
    if started and (code != WORKS or not o.keep):
        stop_session(iid)
        try:
            d.stop(iid)
        except DaemonError:
            pass
    sys.exit(code)


def cmd_report(o) -> None:
    if o.stdout:
        sys.stdout.write(report.build())
        return
    path = report.write()
    print("Wrote {}".format(path))
    print(report.HOLDS)
    print("Look through it if you like, then send that file.")
