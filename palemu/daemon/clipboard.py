# SPDX-License-Identifier: GPL-3.0-or-later
"""Text copied on the PC, made Android's own copy, so every app can paste it.

Waydroid's Android hands the PC's text to an app that asks for the clipboard (getPrimaryClip and
hasPrimaryClip ask its clipboard HAL, which the window answers: session/proxy/clipboard.py). But it
never stores that text as Android's clip, so apps are never told the clipboard changed, and the
clip's description and hasClipboardText stay empty. Web pages (Chromium, WebView: Google's sign-in)
go by those: they offer no Paste for text copied on the PC, or paste what they copied themselves.

When the PC's text reaches Android (the window's "clipboard" event, through the session),
announce() runs cliphelper.py as Android's shell user: it reads Android's "host clipboard" clip over
binder and sets it as Android's clip, a copy like any other. The text goes from one binder call
into the next inside that helper: never on a command line, in a file or in the log. Waydroid then
sends the copy to the PC, where the window recognises its own text and keeps it in Android.

Android 13 and later show their "copied" preview for it, as for any copy: SystemUI reads the clip
back through Waydroid's getPrimaryClip, which makes a new one of the PC's text, so no flag set on
ours could hide it.
"""
import os
import subprocess
import threading

from .. import paths
from ..instance import Instance
from .cliphelper import ANNOUNCED, CALLS, FAILED, NOTHING
from .rootfs import android_of
from .util import log, lxc_state

AID_SHELL = 2000            # Android's shell user: may read the clipboard without a window in front
TIMEOUT_S = 10


def announce(inst: Instance) -> bool:
    """Make the PC's text, as Android has it now, Android's own copy. False when there is none,
    the device isn't running, or its Android isn't one whose calls we know."""
    key = android_of(inst) or ""
    if key not in CALLS or lxc_state(inst.id) != "RUNNING":
        return False
    w = inst.cfg["waydroid"]
    args = [inst.binder(), w["service_manager_protocol"], w["binder_protocol"], key]
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": os.path.dirname(paths.PKG_DIR)}
    try:
        r = subprocess.run(paths.python_module("palemu.daemon.cliphelper") + args,
                           user=AID_SHELL, group=AID_SHELL, extra_groups=[], env=env, cwd="/",
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("%s: announcing the PC's clipboard: %s", inst.id, type(e).__name__)
        return False
    if r.returncode == FAILED:
        log.warning("%s: Android refused the PC's clipboard as its own copy", inst.id)
    elif r.returncode not in (ANNOUNCED, NOTHING):
        log.warning("%s: announcing the PC's clipboard: helper exited %d", inst.id, r.returncode)
    return r.returncode == ANNOUNCED


class Announcer:
    """One announcement at a time for a device; one asked for meanwhile runs right after."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.busy: set = set()      # devices being announced to
        self.again: set = set()     # and those asked for again meanwhile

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
