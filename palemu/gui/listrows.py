# SPDX-License-Identifier: GPL-3.0-or-later
"""The main window's rows: one per device, with its controls and its ⋮ menu."""
import os
import weakref
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from ..instance import ACTIVE, BUSY  # noqa: E402
from ..session import desktop  # noqa: E402
from .widgets import flat_button  # noqa: E402

# The state dot's colour, as a style class (other states: accent; None: the text's own colour)
STATE_STYLE = {"RUNNING": "success", "FROZEN": "warning", "STOPPED": None}
STATE_LABEL = {"RUNNING": "Running", "FROZEN": "Paused", "STOPPED": "Stopped", "STARTING": "Starting…",
               "STOPPING": "Stopping…", "CLONING": "Cloning…", "DELETING": "Deleting…",
               "EXPORTING": "Exporting…", "IMPORTING": "Importing…"}


def gigabytes(n) -> str:
    try:
        return "{:.1f} GB".format(int(n) / 1024 ** 3)
    except (TypeError, ValueError):
        return ""


def describe(info: dict, dot: str = "●", limits: bool = True) -> str:
    """A row's subtitle as markup, "#1 · Android 13 · ● Running · 2 CPU, 4 GB"; dot: the dot's markup;
    limits: with the CPU and memory."""
    esc = GLib.markup_escape_text
    parts = []
    if info.get("index"):
        parts.append(esc("#" + info["index"]))
    if info.get("android"):
        parts.append(esc("Android " + info["android"]))
    parts.append(dot + "\u00a0" + esc(STATE_LABEL.get(info["state"], info["state"].title())))
    lim = []
    if limits and info.get("cpus"):
        lim.append("{} CPU".format(info["cpus"]))
    if limits and info.get("memory"):
        lim.append(info["memory"].replace("G", " GB"))
    if lim:
        parts.append(esc(", ".join(lim)))
    return " · ".join(parts)


class InstanceRow(Adw.ActionRow):
    """A device's row: start or show, stop, restart, its disk use and a ⋮ menu built on demand;
    the state dot is in the subtitle. #0 (stock Waydroid) can't be deleted, so it has no
    checkbox for the batch actions."""

    def __init__(self, win, info: dict):
        super().__init__(subtitle_lines=2)
        self.win = win
        self.info = info
        # Handlers on our own widgets reach the row through this: holding it would be a cycle
        # through GTK that Python's gc can't see, and a deleted instance's row would never be freed.
        # (Dialogs disconnect theirs on close instead, see widgets.Dialog._on; a row has no close.)
        me = weakref.proxy(self)
        self.check = None
        if info["id"] != "0":  # for batch actions; clicking the row toggles it too
            self.check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            self.check.connect("toggled", lambda *_: win.selection_changed())
            self.add_prefix(self.check)
            self.set_activatable_widget(self.check)
        # Adw.Spinner needs libadwaita 1.6; Ubuntu 24.04 has 1.5
        self.spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner(spinning=True)
        self.spinner.set_valign(Gtk.Align.CENTER)
        self.spinner.set_visible(False)
        self.add_suffix(self.spinner)
        self.play = flat_button("media-playback-start-symbolic", "Start", lambda: win.start_or_show(me.info))
        self.add_suffix(self.play)
        self.stop = flat_button("media-playback-stop-symbolic", "Stop", lambda: win.stop(me.info))
        self.add_suffix(self.stop)
        self.restart = flat_button("system-reboot-symbolic", "Restart", lambda: win.restart(me.info))
        self.add_suffix(self.restart)
        self._disk_figure()
        self.more = Gtk.MenuButton(icon_name="view-more-symbolic", valign=Gtk.Align.CENTER, tooltip_text="More")
        self.more.add_css_class("flat")
        # Rebuilt every time it opens so labels reflect the current state
        self.more.set_create_popup_func(lambda btn: btn.set_menu_model(me.menu()))
        self.add_suffix(self.more)
        self.actions = Gio.SimpleActionGroup()
        self.insert_action_group("row", self.actions)
        self.add_action("settings", lambda: win.edit(me.info["id"]))
        self.add_action("clone", lambda: win.clone(me.info))
        self.add_action("export", lambda: win.export_device(me.info))
        self.add_action("install", lambda: win.install_apk(me.info["id"]))
        self.add_action("launcher", lambda: win.toggle_launcher(me.info))
        self.add_action("google", lambda: win.google(me.info))
        self.add_action("delete", lambda: win.delete(me.info))
        self.update(info)

    def _disk_figure(self) -> None:
        """Disk space used, next to ⋮ so it lines up across rows; filled in by update() once the
        daemon has measured it."""
        self.disk = Gtk.Box(spacing=4, valign=Gtk.Align.CENTER, visible=False, css_classes=["dim-label"],
                            tooltip_text="Disk space used by this instance")
        self.disk.append(Gtk.Image(icon_name="drive-harddisk-symbolic"))
        self.disk_label = Gtk.Label(width_chars=6, xalign=1)
        self.disk.append(self.disk_label)
        self.add_suffix(self.disk)

    def add_action(self, name: str, cb: Callable[[], None]) -> None:
        a = Gio.SimpleAction.new(name, None)
        a.connect("activate", lambda *_: cb())
        self.actions.add_action(a)

    def menu(self) -> Gio.Menu:
        m = Gio.Menu()
        m.append("Settings…", "row.settings")
        m.append("Clone…", "row.clone")
        m.append("Install APK…", "row.install")
        has = os.path.exists(desktop.launcher_path(self.info["id"]))
        m.append("Remove from app grid" if has else "Add to app grid", "row.launcher")
        if self.info["id"] == "0":
            return m
        m.append("Export to a file…", "row.export")
        m.append("Google registration…", "row.google")
        danger = Gio.Menu()
        danger.append("Delete…", "row.delete")
        m.append_section(None, danger)
        return m

    def update(self, info: dict) -> None:
        self.info = info
        st = info["state"]
        self.set_title(GLib.markup_escape_text(info["name"]))
        # a narrow window has room for the buttons, the name and the state
        self.set_subtitle(describe(info, self.win.dot(st), limits=not self.win.narrow))
        self.disk_label.set_label(gigabytes(info.get("disk_used")))
        self.disk.set_visible(bool(self.disk_label.get_label()) and not self.win.narrow)
        busy = st in BUSY or info["id"] in self.win.busy
        self.spinner.set_visible(busy)
        self.play.set_visible(not busy)
        self.stop.set_visible(st in ACTIVE and not busy)
        self.restart.set_visible(st in ACTIVE and not busy)
        if st in ACTIVE:
            self.play.set_icon_name("view-reveal-symbolic")
            self.play.set_tooltip_text("Show window")
        else:
            self.play.set_icon_name("media-playback-start-symbolic")
            self.play.set_tooltip_text("Start")
