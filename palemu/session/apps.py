# SPDX-License-Identifier: GPL-3.0-or-later
"""Android's apps in the desktop's app menu (the desktop_apps setting), while the device runs.

The entries follow Android's packages (installs, removals, updates) and the device's name; with the
setting off, the session removes any left from when it was on.
"""
import logging
import os

from gi.repository import GLib

from ..instance import Instance
from . import desktop

log = logging.getLogger("palemu.session")

SETTLE_S = 2                # a Play Store update changes dozens of packages in a row
PLATFORM_TIMEOUT_S = 10


class AppEntriesMixin:
    """Keeps the device's app entries in step with Android."""

    def on_package(self, mode, pkg: str, uid: int) -> None:
        if Instance.load(self.iid).getbool("desktop_apps"):
            GLib.idle_add(self.queue_app_sync)

    def on_config(self, iid) -> None:
        """App entries follow their setting and the instance's name while it runs."""
        if str(iid) != self.iid or not getattr(self, "unlocked", False):
            return
        inst = Instance.load(self.iid)
        if (inst.getbool("desktop_apps"), inst.name) != getattr(self, "apps_state", None):
            self.queue_app_sync()

    def queue_app_sync(self) -> bool:
        # One sync once things settle: each sync blocks this loop while it asks Android
        if not getattr(self, "_apps_timer", None):
            self._apps_timer = GLib.timeout_add_seconds(SETTLE_S, self.sync_app_entries)
        return False

    def sync_app_entries(self) -> bool:
        self._apps_timer = None
        inst = Instance.load(self.iid)
        self.apps_state = (inst.getbool("desktop_apps"), inst.name)
        try:
            keep = set()
            if self.apps_state[0]:
                from ..client import platform_service
                apps = platform_service(self.iid, timeout=PLATFORM_TIMEOUT_S).getAppsInfo() or []
                icons = os.path.join(inst.data_dir, "icons")
                for app in apps:
                    desktop.write_app_entry(self.iid, inst.name, app, icons)
                    keep.add("palemu.{}.{}.desktop".format(self.iid, app["packageName"]))
            for p in desktop.app_entries(self.iid):
                if os.path.basename(p) not in keep:
                    os.unlink(p)
        except Exception as e:  # noqa: BLE001
            log.warning("desktop entries: %s", e)
        return False
