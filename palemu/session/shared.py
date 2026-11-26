# SPDX-License-Identifier: GPL-3.0-or-later
"""The shared folder, from the session's side (sharedfolder.py; the daemon mounts it,
daemon/sharing.py).

A file put in the folder on the PC is in Android's storage at once, but Android's apps list files
from an index, and Android's storage goes on using the size it first saw of a file that has since
changed. So the session watches the folder and the folders in it and, a moment after something in
them changes, asks the daemon to have the folder scanned (ScanShared): a picture dropped in shows
in the gallery by itself, and a file saved again on the PC is read whole.
"""
import logging
import os

from gi.repository import Gio, GLib

from .. import sharedfolder
from ..instance import Instance

log = logging.getLogger("palemu.session")

SETTLE_S = 2                # after the last change: a copy is many changes
WATCH_MAX = 512             # folders watched (each takes one of the user's inotify watches)


class SharedMixin:
    def shared_init(self) -> None:
        self.shared_dir = None          # the folder shared
        self.shared_monitors = {}       # it and the folders in it -> the monitor of each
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
        except OSError as e:
            log.warning("shared folder %s: %s", want, e)
        self._shared_add(want)

    def _shared_add(self, folder: str) -> None:
        """Watch a folder and the folders in it, links not followed. No more than WATCH_MAX:
        what is in the ones left out is scanned with the next change elsewhere."""
        todo = [folder]
        while todo:
            path = todo.pop()
            if path in self.shared_monitors:
                continue
            if len(self.shared_monitors) >= WATCH_MAX:
                log.warning("shared folder: over %d folders, the rest aren't watched", WATCH_MAX)
                return
            try:
                monitor = Gio.File.new_for_path(path).monitor_directory(Gio.FileMonitorFlags.NONE, None)
                monitor.connect("changed", self._shared_changed)
                self.shared_monitors[path] = monitor
                with os.scandir(path) as entries:
                    todo += [e.path for e in entries if e.is_dir(follow_symlinks=False)]
            except (OSError, GLib.Error) as e:
                log.warning("shared folder %s: %s", path, e)

    def _shared_changed(self, _monitor=None, changed=None, _other=None, event=None) -> None:
        path = changed.get_path() if changed else None
        if path and event == Gio.FileMonitorEvent.CREATED and os.path.isdir(path) and not os.path.islink(path):
            self._shared_add(path)      # made, or moved in with all it holds
        elif path and event == Gio.FileMonitorEvent.DELETED and path != self.shared_dir:
            for gone in [p for p in self.shared_monitors if p == path or p.startswith(path + "/")]:
                self.shared_monitors.pop(gone).cancel()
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
        for monitor in self.shared_monitors.values():
            monitor.cancel()
        self.shared_monitors = {}
        self.shared_dir = None
