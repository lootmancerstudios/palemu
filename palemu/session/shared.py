# SPDX-License-Identifier: GPL-3.0-or-later
"""The shared folder, from the session's side (sharedfolder.py; the daemon mounts it,
daemon/sharing.py).

A file put in the folder on the PC is in Android's storage at once, but Android's apps list files
from an index. So the session watches the folder and, a moment after something in it changes, asks
the daemon to have it indexed (ScanShared): a picture dropped in shows in the gallery by itself.
Only the folder itself is watched, not the folders in it: a change deeper down is indexed with the
next change at the top, or the next start.
"""
import logging
import os

from gi.repository import Gio, GLib

from .. import sharedfolder
from ..instance import Instance

log = logging.getLogger("palemu.session")

SETTLE_S = 2                # after the last change: a copy is many changes


class SharedMixin:
    def shared_init(self) -> None:
        self.shared_dir = None          # the folder watched
        self.shared_monitor = None
        self.shared_timer = None

    def shared_watch(self) -> None:
        """Watch the folder the device's setting names now (Android is up, or the setting changed)."""
        try:
            setting = Instance.load(self.iid).get("shared_folder")
        except (FileNotFoundError, ValueError):
            return
        want = sharedfolder.folder(setting, os.path.expanduser("~"))
        if want == self.shared_dir:
            return
        self.shared_cleanup()
        self.shared_dir = want
        if not want:
            return
        try:
            if sharedfolder.is_default(setting):
                os.makedirs(want, exist_ok=True)
            self.shared_monitor = Gio.File.new_for_path(want).monitor_directory(Gio.FileMonitorFlags.NONE, None)
            self.shared_monitor.connect("changed", self._shared_changed)
        except (OSError, GLib.Error) as e:
            log.warning("shared folder %s: %s", want, e)

    def _shared_changed(self, *_) -> None:
        if self.shared_timer:
            GLib.source_remove(self.shared_timer)
        self.shared_timer = GLib.timeout_add_seconds(SETTLE_S, self._shared_scan)

    def _shared_scan(self) -> bool:
        self.shared_timer = None
        if getattr(self, "unlocked", False):
            self._async("ScanShared", self.iid)
        return False

    def shared_cleanup(self) -> None:
        if self.shared_timer:
            GLib.source_remove(self.shared_timer)
            self.shared_timer = None
        if self.shared_monitor:
            self.shared_monitor.cancel()
            self.shared_monitor = None
        self.shared_dir = None
