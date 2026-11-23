# SPDX-License-Identifier: GPL-3.0-or-later
"""What the main window's buttons and menus do to devices, one at a time or the checked ones."""
import os

from gi.repository import GLib

from ..session import desktop
from .dialogs import CloneDialog, InstanceDialog, restart_dialog, save_settings
from .listrows import ACTIVE
from .pickapk import apk_dialog
from .rootcmd import confirm

LONG_TOAST_S = 8
SHOWN_NAMES = 5             # names a batch delete's question lists


def plural(n: int, word: str) -> str:
    return "{} {}{}".format(n, word, "s" if n > 1 else "")


class ActionsMixin:
    """Start, stop, restart, create, clone, edit, delete, install; and the batch actions."""

    # -- running ------------------------------------------------------------------------------

    def start_or_show(self, info: dict) -> None:
        self._cli(info["id"], ["start", info["id"]], "Failed to start " + info["name"])

    def stop(self, info: dict) -> None:
        self._cli(info["id"], ["stop", info["id"]], "Failed to stop " + info["name"])

    def restart(self, info: dict) -> None:
        iid = info["id"]
        if iid in self.busy:
            return
        self.set_busy(iid, True)

        def done(ok, out):
            self.set_busy(iid, False)
            if not ok:
                self.toast(out.splitlines()[-1] if out else "Failed to restart " + info["name"])
            self.refresh()
        self.backend.restart(iid, done)

    def start_all(self) -> None:
        for i in self.instances:
            # not #0: starting it closes a plain Waydroid session the user may have open
            if i["state"] == "STOPPED" and i["id"] != "0":
                self.start_or_show(i)

    def stop_all(self) -> None:
        for i in self.instances:
            if i["state"] in ACTIVE:
                self.stop(i)

    # -- making, changing, removing -----------------------------------------------------------

    def new_instance(self) -> None:
        InstanceDialog("create", self._create).present(self)

    def _create(self, values: dict) -> None:
        name = values.get("name") or "new instance"
        self.toast("Creating “{}”… (the first device of an Android version downloads it)".format(name),
                   timeout=LONG_TOAST_S)

        def ok(iid):
            info_name = values.get("name") or "Instance {}".format(iid)
            desktop.write_launcher(iid, info_name)
            self.toast("Created #{} “{}”".format(iid, info_name))
            self.refresh()
        self.backend.call("Create", values, ok=ok, fail=self.toast)

    def clone(self, info: dict) -> None:
        CloneDialog(info, self._clone).present(self)

    def _clone(self, source: dict, values: dict) -> None:
        def do_clone(ok=True):
            if not ok:
                return
            self.toast("Copying “{}”…".format(source["name"]), timeout=10)

            def done(iid):
                name = values.get("name") or "Instance {}".format(iid)
                desktop.write_launcher(iid, name)
                msg = "Cloned into #{} “{}”".format(iid, name)
                if values.get("reset_ids") == "true":
                    msg += " — new device identity on first start"
                self.toast(msg, timeout=6)
                self.refresh()
            self.backend.call("Create", values, ok=done, fail=self.toast)

        if source["state"] in ACTIVE or source["id"] == "0":  # 'stop 0' also stops stock Waydroid itself
            self._cli(source["id"], ["stop", source["id"]], "Could not stop " + source["name"], then=do_clone)
        else:
            do_clone()

    def edit(self, iid: str) -> None:
        def got(info):
            InstanceDialog("edit", lambda iid, values: self._save(iid, values, info), info=info).present(self)
        self.backend.call("Get", iid, ok=got, fail=self.toast, timeout=30)

    def _save(self, iid: str, values: dict, before: dict) -> None:
        def ok(restart):
            info = next((i for i in self.instances if i["id"] == iid), {})
            self.refresh()
            if restart and info.get("state") in ACTIVE:
                restart_dialog(info["name"], lambda: self.restart(info)).present(self)
            else:
                self.toast("Saved")
        save_settings(self.backend, before, values, ok, self.toast)

    def delete(self, info: dict) -> None:
        confirm(self, "Delete “{}”?".format(info["name"]),
                "The instance and all of its Android data (apps, accounts, files) will be permanently removed.",
                "Delete", lambda: self._delete_now(info))

    def _delete_now(self, info: dict) -> None:
        iid = info["id"]
        self.set_busy(iid, True)

        def ok(*_):
            desktop.remove_launcher(iid)
            self.busy.discard(iid)
            self.toast("Deleted “{}”".format(info["name"]))
            self.refresh()

        def fail(msg):
            self.set_busy(iid, False)
            self.toast(msg)
        self.backend.run_cli(["stop", iid], lambda *_: self.backend.call("Delete", iid, ok=ok, fail=fail))

    # -- apps, launchers, images --------------------------------------------------------------

    def install_apk(self, iid: str) -> None:
        def picked(dialog, res):
            try:
                gfile = dialog.open_finish(res)
            except GLib.Error:
                return
            path = gfile.get_path()
            name = os.path.basename(path)
            self.toast("Installing {}…".format(name), timeout=LONG_TOAST_S)

            def then(ok):
                if ok:
                    self.toast("Installed {}".format(name))
            self._cli(iid, ["app", "install", iid, path], "Install failed", then=then)
        apk_dialog("Install APK").open(self, None, picked)

    def toggle_launcher(self, info: dict) -> None:
        if os.path.exists(desktop.launcher_path(info["id"])):
            desktop.remove_launcher(info["id"])
            self.toast("Removed “{}” from the app grid".format(info["name"]))
        else:
            desktop.write_launcher(info["id"], info["name"])
            self.toast("Added “{}” to the app grid".format(info["name"]))

    def update_images(self) -> None:
        self.toast("Looking for newer Android builds…")

        def ok(done):
            self.toast("Updated Android {}; devices switch at their next start".format(done.replace(",", ", "))
                       if done else "Every Android version is up to date")
        self.backend.call("UpdateImages", ok=ok, fail=self.toast)

    # -- the checked devices ------------------------------------------------------------------

    def start_selected(self) -> None:
        todo = [i for i in self.selected() if i["state"] == "STOPPED"]
        for info in todo:
            self.start_or_show(info)
        if todo:
            self.toast("Starting {}…".format(plural(len(todo), "instance")))

    def stop_selected(self) -> None:
        for info in self.selected():
            if info["state"] in ACTIVE:
                self.stop(info)

    def delete_selected(self) -> None:
        sel = self.selected()
        if not sel:
            return
        names = ", ".join("“{}”".format(i["name"]) for i in sel[:SHOWN_NAMES]) + ("…" if len(sel) > SHOWN_NAMES else "")

        def delete_all():
            for info in sel:
                self._delete_now(info)
        confirm(self, "Delete {}?".format(plural(len(sel), "instance")),
                "{} and all their Android data will be permanently removed.".format(names), "Delete", delete_all)
