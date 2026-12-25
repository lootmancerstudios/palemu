# SPDX-License-Identifier: GPL-3.0-or-later
"""What the main window's buttons and menus do to devices, one at a time or the checked ones."""
import os

from gi.repository import Adw, Gio, GLib, Gtk

from .. import paths
from ..schema import numbered_names
from ..session import desktop
from .dialogs import COUNT, CloneDialog, InstanceDialog, restart_dialog, save_settings, split_admin
from .listrows import ACTIVE
from .pickapk import apk_dialog
from .rootcmd import turn_on
from .widgets import confirm, notice

LONG_TOAST_S = 8
ACCEPTED_MS = 3000          # the daemon refuses a new device's settings at once: from here on it's at work
SHOWN_NAMES = 5             # names a batch delete's question lists


def unasked(_error: str = "") -> bool:
    """A dialog's answer() where there is no dialog: errors are the window's to tell."""
    return False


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
        if iid not in self.busy:        # not while one is under way
            self._cli(iid, None, "Failed to restart " + info["name"], run=lambda done: self.backend.restart(iid, done))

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
        dlg = InstanceDialog("create", lambda values: self._create(values, dlg.answer))
        dlg.present(self)

    def _create(self, values: dict, answer=unasked) -> None:
        name = values.get("name") or "new instance"

        def started(n, count):
            self.toast("Creating {}… (the first device of an Android version downloads it)".format(
                "“{}”".format(name) if count == 1 else "{} of {}".format(n, count)), timeout=LONG_TOAST_S)

        def made(ids, count, last_name):
            self.toast("Created #{} “{}”".format(ids[0], last_name) if count == 1
                       else "Created {} devices".format(len(ids)))
        self._create_each(values, started, made, answer)

    def _create_each(self, values: dict, started, made, answer=unasked) -> None:
        """Create (or clone) as many devices as the dialog asked for, one after another: the
        daemon makes one at a time. started(n, count) before each, made(ids, count, the last one's
        name) at the end; a failure ends it, saying how many there are. answer: the dialog's, which
        shows what is refused and goes once the first device is made, or on its way (ACCEPTED_MS)."""
        values, admin = split_admin(values)
        count = int(values.pop(COUNT, 1))
        try:
            names = numbered_names(values.get("name"), count, [i["name"] for i in self.instances])
        except ValueError as e:
            if not answer(str(e)):
                self.toast(str(e))
            return
        ids, refused = [], []

        def ended(say):
            """say() how it went, once the devices there are have what only root may turn on."""
            def told(why=""):
                say()
                if why:
                    notice(self, "Not turned on", why)
                self.refresh()
            if admin and ids:
                turn_on(ids, admin, told)
            else:
                told()

        def failed(message):
            if not ids and answer(message):
                refused.append(message)
                self.refresh()
                return
            ended(lambda: self.toast("{} ({} of {} made)".format(message, len(ids), count) if count > 1 else message))

        def step(last_name=None):
            if len(ids) == count:
                ended(lambda: made(ids, count, last_name))
                return
            one = dict(values)
            if names[len(ids)] is not None:
                one["name"] = names[len(ids)]
            started(len(ids) + 1, count)

            def ok(iid):
                name = one.get("name") or "Instance {}".format(iid)
                desktop.write_launcher(iid, name)
                ids.append(str(iid))
                answer()
                step(name)
            self.backend.call("Create", one, ok=ok, fail=failed)
        step()
        GLib.timeout_add(ACCEPTED_MS, lambda: (refused or answer(), False)[1])

    def clone(self, info: dict) -> None:
        dlg = CloneDialog(info, lambda source, values: self._clone(source, values, dlg.answer))
        dlg.present(self)

    def _clone(self, source: dict, values: dict, answer=unasked) -> None:
        def do_clone(ok=True):
            if not ok:              # _cli has said why
                answer("Could not stop “{}”".format(source["name"]))
                return
            def started(n, count):
                self.toast("Copying “{}”…{}".format(source["name"], "" if count == 1 else " {} of {}".format(n, count)),
                           timeout=10)

            def made(ids, count, last_name):
                msg = ("Cloned into #{} “{}”".format(ids[0], last_name) if count == 1
                       else "Cloned into {} devices".format(len(ids)))
                if values.get("reset_ids") == "true":
                    msg += " — new device identity on first start"
                self.toast(msg, timeout=6)
            self._create_each(values, started, made, answer)

        if source["state"] in ACTIVE or source["id"] == "0":  # 'stop 0' also stops stock Waydroid itself
            self._cli(source["id"], ["stop", source["id"]], "Could not stop " + source["name"], then=do_clone)
        else:
            do_clone()

    def edit(self, iid: str) -> None:
        def got(info):
            dlg = InstanceDialog("edit", lambda iid, values: self._save(iid, values, info, dlg.answer), info=info)
            dlg.present(self)
        self.backend.call("Get", iid, ok=got, fail=self.toast, timeout=30)

    def _save(self, iid: str, values: dict, before: dict, answer=unasked) -> None:
        def ok(restart, refused):
            answer()
            self.refresh()
            if refused:
                notice(self, "Not turned on", refused, on_close=lambda: saved(restart))
            else:
                saved(restart)

        def saved(restart):
            info = next((i for i in self.instances if i["id"] == iid), {})
            if restart and info.get("state") in ACTIVE:
                restart_dialog(info["name"], lambda: self.restart(info)).present(self)
            else:
                self.toast("Saved")
        save_settings(self.backend, before, values, ok, lambda m: answer(m) or self.toast(m))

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

    # -- a device as a file (palemu export / import) -----------------------------------------

    def export_device(self, info: dict) -> None:
        def picked(dialog, res):
            try:
                path = dialog.save_finish(res).get_path()
            except GLib.Error:
                return
            if not path.endswith(".palemu"):
                path += ".palemu"
            if info["state"] == "STOPPED":
                self._export_now(info, path, [])
                return
            ask = Adw.AlertDialog(heading="Stop “{}” to export it?".format(info["name"]),
                                  body="A device is saved while it is stopped.")
            ask.add_response("cancel", "Cancel")
            ask.add_response("stop", "Stop and Export")
            ask.set_response_appearance("stop", Adw.ResponseAppearance.SUGGESTED)
            ask.set_default_response("stop")
            ask.connect("response", lambda _d, r: r == "stop" and self._export_now(info, path, ["--stop"]))
            ask.present(self)
        Gtk.FileDialog(title="Export “{}”".format(info["name"]),
                       initial_name=paths.safe_name(info["name"], "device") + ".palemu").save(self, None, picked)

    def _export_now(self, info: dict, path: str, extra: list) -> None:
        self.toast("Exporting “{}”… (a few minutes)".format(info["name"]), timeout=LONG_TOAST_S)

        def then(ok):
            if ok:
                self.toast("Saved to {}. It holds the device's sign-ins: keep it private".format(path),
                           timeout=LONG_TOAST_S)
        self._cli(info["id"], ["export", info["id"], path] + extra, "Export failed", then=then)

    def import_device(self) -> None:
        def picked(dialog, res):
            try:
                path = dialog.open_finish(res).get_path()
            except GLib.Error:
                return
            ask = Adw.AlertDialog(
                heading="Import “{}”".format(os.path.basename(path)),
                body="As a copy: a new phone with the same apps, data, controls and macros. Sign in to Google "
                     "once; safe to use beside the device it came from.\n\nAs a restore: the same phone, still "
                     "signed in. Don't use it while the original runs anywhere.")
            for rid, label in (("cancel", "Cancel"), ("restore", "Restore"), ("copy", "Copy")):
                ask.add_response(rid, label)
            ask.set_response_appearance("copy", Adw.ResponseAppearance.SUGGESTED)
            ask.set_default_response("copy")
            ask.connect("response", lambda _d, r: r in ("copy", "restore") and self._import_now(path, r))
            ask.present(self)
        f = Gtk.FileFilter()
        f.set_name("Palemu devices")
        f.add_pattern("*.palemu")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(f)
        Gtk.FileDialog(title="Import a device", filters=filters).open(self, None, picked)

    def _import_now(self, path: str, mode: str) -> None:
        self.toast("Importing {}… (a few minutes)".format(os.path.basename(path)), timeout=LONG_TOAST_S)

        def done(ok, out):
            lines = [ln for ln in (out or "").splitlines() if ln.strip()]
            said = next((ln for ln in lines if ln.startswith("Imported as")), lines[-1] if lines else "")
            self.toast(said or ("Imported" if ok else "Import failed"), timeout=LONG_TOAST_S)
            self.refresh()
        self.backend.run_cli(["import", path, "--" + mode], done)

    def toggle_launcher(self, info: dict) -> None:
        if os.path.exists(desktop.launcher_path(info["id"])):
            desktop.remove_launcher(info["id"])
            self.toast("Removed “{}” from the app grid".format(info["name"]))
        else:
            desktop.write_launcher(info["id"], info["name"])
            self.toast("Added “{}” to the app grid".format(info["name"]))

    def google(self, info: dict) -> None:
        from . import google
        self.backend.call("GetGsfId", info["id"], ok=lambda gid: google.show(self, info["name"], gid),
                          fail=self.toast, timeout=120)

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
