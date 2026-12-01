# SPDX-License-Identifier: GPL-3.0-or-later
"""Text copied on the PC, made Android's own copy, so every app can paste it.

Waydroid's Android hands the PC's text to an app that asks for the clipboard (getPrimaryClip and
hasPrimaryClip ask its clipboard HAL, which the window answers: session/proxy/clipboard.py). But it
never stores that text as Android's clip, so apps are never told the clipboard changed, and the
clip's description and hasClipboardText stay empty. Web pages (Chromium, WebView: Google's sign-in)
go by those: they offer no Paste for text copied on the PC, or paste what they copied themselves.

When the PC's text reaches Android (the window's "clipboard" event, through the session),
announce() reads Android's "host clipboard" clip, as Android's shell user, and sets it as Android's
clip: a copy like any other. The text stays in Android and the daemon's memory: it comes out of one
`service call` and goes into the next through a shell's standard input, never on a command line on
the PC, and never in the log. Waydroid then sends the copy to the PC, where the window recognises
its own text and keeps it in Android.

Android 13 and later show their "copied" preview for it, as for any copy: SystemUI reads the clip
back through Waydroid's getPrimaryClip, which makes a new one of the PC's text, so no flag set on
ours could hide it.
"""
import collections
import re
import struct
import subprocess
import threading
from typing import Optional

from .. import paths
from ..instance import Instance
from .rootfs import android_of
from .util import android_attach_env, log, lxc_state

AID_SHELL = 2000            # Android's shell user: may read the clipboard without focus
PACKAGE = "com.android.shell"
TIMEOUT_S = 10
MAX_WORDS = 16384           # a clip parcel of up to 64 KiB is announced; a larger one isn't

# IClipboard's transaction codes and arguments, from each version's framework.jar
# (IClipboard$Stub's TRANSACTION_* and the methods' prototypes); setPrimaryClip is 1 everywhere.
# Only the Androids whose clipboard Waydroid links to the PC's: 14 and 15's images have no such
# link (their ClipboardService never asks the PC), so there is no "host clipboard" clip to take.
Calls = collections.namedtuple("Calls", "get tag device")
CALLS = {
    "11": Calls(get=3, tag=False, device=False),    # (pkg, user)
    "13": Calls(get=4, tag=True, device=False),     # (pkg, attributionTag, user)
    "16": Calls(get=4, tag=True, device=True),      # (pkg, attributionTag, user, deviceId)
}
SET = 1

LABEL = "host clipboard"    # the clip Waydroid's getPrimaryClip makes of the PC's text


def parcel_words(output: str) -> list:
    """The 32-bit words of a `service call` reply: "Result: Parcel(0000 0001 '..')" or its
    multi-line dump. The ASCII column is never read: copied text could look like anything."""
    words = []
    for line in output.splitlines():
        m = (re.match(r"\s*0x[0-9a-f]+:((?:\s+[0-9a-f]{8})+)", line)
             or re.match(r"Result: Parcel\(((?:\s*[0-9a-f]{8})+)", line))
        if m:
            words += [int(w, 16) for w in m.group(1).split()]
    return words


def host_clip(words: list) -> Optional[bytes]:
    """getPrimaryClip's reply as the ClipData to set (its non-null marker and the parcelable), if it
    is the PC's text (Waydroid's "host clipboard" clip), and not too large."""
    if len(words) < 3 or words[0] != 0 or words[1] != 1 or len(words) > MAX_WORDS:
        return None                 # an exception, no clip, or too much
    clip = struct.pack("<%dI" % (len(words) - 1), *words[1:])
    if LABEL.encode() not in clip and LABEL.encode("utf-16-le") not in clip:
        return None                 # Android's own copy: nothing to announce
    return clip


def call_args(calls: Calls) -> str:
    """The caller's arguments after the clip: package, attribution tag, user, device."""
    args = "s16 " + PACKAGE
    if calls.tag:
        args += " s16 ''"
    args += " i32 0"
    if calls.device:
        args += " i32 0"
    return args


def as_ints(clip: bytes) -> str:
    return " ".join("i32 %d" % v for v in struct.unpack("<%di" % (len(clip) // 4), clip))


def shell(iid: str, script: str) -> str:
    """script run by Android's sh as its shell user; its output, or "" if it failed. Neither the
    script nor what it prints is logged: they hold what the user copied."""
    cmd = ["lxc-attach", "-P", paths.LXC_PATH, "-n", paths.container_name(iid), "--clear-env",
           "-u", str(AID_SHELL), "-g", str(AID_SHELL)]
    for k, v in android_attach_env(iid).items():
        cmd += ["--set-var", "{}={}".format(k, v)]
    cmd += ["--", "/system/bin/sh"]
    try:
        r = subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("%s: announcing the PC's clipboard: %s", iid, type(e).__name__)
        return ""
    return r.stdout if r.returncode == 0 else ""


def set_ok(output: str) -> bool:
    """setPrimaryClip returns nothing: a reply of one word, 0, is no exception."""
    return parcel_words(output)[:1] == [0]


class Announcer:
    """One announcement at a time for a device; one asked for meanwhile runs right after."""

    def __init__(self):
        self.lock = threading.Lock()
        self.busy, self.again = set(), set()

    def announce(self, inst: Instance) -> bool:
        with self.lock:
            if inst.id in self.busy:
                self.again.add(inst.id)
                return False
            self.busy.add(inst.id)
        try:
            done = False
            while True:
                done = announce(inst) or done
                with self.lock:
                    if inst.id not in self.again:
                        self.busy.discard(inst.id)
                        return done
                    self.again.discard(inst.id)
        except BaseException:
            with self.lock:
                self.busy.discard(inst.id)
                self.again.discard(inst.id)
            raise


def announce(inst: Instance) -> bool:
    """Make the PC's text, as Android has it now, Android's own copy. False when there is none,
    the device isn't running, or its Android isn't one whose calls we know."""
    calls = CALLS.get(android_of(inst) or "")
    if calls is None or lxc_state(inst.id) != "RUNNING":
        return False
    args = call_args(calls)
    clip = host_clip(parcel_words(shell(inst.id, "service call clipboard {} {}\n".format(calls.get, args))))
    if clip is None:
        return False
    if set_ok(shell(inst.id, "service call clipboard {} {} {}\n".format(SET, as_ints(clip), args))):
        return True
    log.warning("%s: Android refused the PC's clipboard as its own copy", inst.id)
    return False
