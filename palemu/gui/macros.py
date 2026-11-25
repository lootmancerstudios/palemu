# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's Macros window: its macros listed, recorded, played, renamed, changed and deleted.

Opened from the device window's toolbar, in the settings process (settings.py). Recording and
playing happen in the device's window proxy (session/proxy/macros.py), told over its control
socket; the proxy writes what is recording or playing to macro-state in the device's runtime
directory, and this window follows that file and the macros folder, so a recording that has just
stopped shows up at once, ready to be named, and changes from `palemu macros` show too.
"""
import json
import os
import time
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .. import controlmap as cm  # noqa: E402
from .. import macrostore as ms  # noqa: E402
from .. import paths, windowcontrol  # noqa: E402

STATE_FILE = "macro-state"      # proxy/macros.py
SHORTCUT_NAMES = ["None"] + ["F{}".format(n) for n in range(1, 11)]
REPEAT_MODES = ["Once", "Several times", "Until stopped"]


def describe(m: ms.Macro) -> str:
    """A row's subtitle: the game, how long, how it plays."""
    parts = [m.app or "any app", "{:.1f} s".format(m.length_ms() / 1000)]
    if m.repeat == 0:
        parts.append("until stopped")
    elif m.repeat > 1:
        parts.append("× {}".format(m.repeat))
    if m.speed != 1:
        parts.append("{:g}× speed".format(m.speed))
    if m.shortcut:
        parts.append(cm.label(m.shortcut))
    return " · ".join(parts)


def read_state(iid: str) -> dict:
    try:
        with open(os.path.join(paths.user_runtime_dir(iid), STATE_FILE)) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


class MacrosWindow(Adw.Window):
    """The list, with Record / Stop in the header bar."""

    def __init__(self, iid: str, name: str, app: Optional[Gtk.Application] = None):
        super().__init__(title="Macros — {}".format(name), default_width=480, default_height=560)
        if app:
            self.set_application(app)
        self.iid = iid
        self.state = read_state(iid)
        self.seen_saved = self.state.get("saved")    # named already, or from before this window
        self.renaming = None
        self.timer = None
        self.rows = []
        self.record = Gtk.Button()
        self.record.add_css_class("suggested-action")
        self.record.connect("clicked", self.on_record)
        header = Adw.HeaderBar()
        header.pack_start(self.record)
        folder = self._button("folder-open-symbolic", "Open the macros folder", lambda *_: open_folder(self))
        header.pack_end(folder)
        self.list = Adw.PreferencesGroup()
        self.empty = Adw.StatusPage(icon_name="media-record-symbolic", title="No macros yet",
                                    description="Press Record, play the game, then Stop.")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=12, margin_bottom=12,
                      margin_start=12, margin_end=12)
        box.append(self.list)
        scroller = Gtk.ScrolledWindow(vexpand=True, child=Adw.Clamp(child=box))
        self.stack = Gtk.Stack()
        self.stack.add_named(scroller, "list")
        self.stack.add_named(self.empty, "empty")
        self.toasts = Adw.ToastOverlay(child=self.stack)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(header)
        self.set_content(view)
        self.monitors = []
        self._watch()
        self.connect("close-request", lambda *_: self._unwatch() or False)
        self.refresh()

    # -- following the proxy and the folder ---------------------------------------------------

    def _watch(self) -> None:
        os.makedirs(ms.macros_dir(), mode=0o700, exist_ok=True)
        for path, folder in ((os.path.join(paths.user_runtime_dir(self.iid), STATE_FILE), False),
                             (ms.macros_dir(), True)):
            f = Gio.File.new_for_path(path)
            try:
                mon = f.monitor_directory(Gio.FileMonitorFlags.WATCH_MOVES, None) if folder \
                    else f.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, None)
            except GLib.Error:
                continue
            mon.connect("changed", lambda *_: self.on_changed())
            self.monitors.append(mon)

    def _unwatch(self) -> None:
        for mon in self.monitors:
            mon.cancel()
        self.monitors = []
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None

    def on_changed(self) -> None:
        self.state = read_state(self.iid)
        saved = self.state.get("saved")
        if saved and saved != self.seen_saved:
            self.seen_saved = saved
            self.renaming = saved                     # just recorded: name it
        self.refresh()

    # -- drawing ------------------------------------------------------------------------------

    def refresh(self) -> None:
        recording = bool(self.state.get("recording"))
        self._record_button(recording)
        playing, app = self.state.get("playing"), self.state.get("app")
        # the game in front first; list_all is newest first, and the sort keeps that within each
        macros = sorted(ms.list_all(), key=lambda m: m.app != app)
        self._clear()
        for m in macros:
            self.list.add(self._rename_row(m) if m.id == self.renaming else self._row(m, m.id == playing))
        self.stack.set_visible_child_name("list" if macros else "empty")

    def _clear(self) -> None:
        for row in self.rows:
            self.list.remove(row)
        self.rows = []

    def _record_button(self, recording: bool) -> None:
        if recording:
            since = self.state.get("since") or time.time()
            secs = int(time.time() - since)
            self.record.set_label("● Stop  {}:{:02d}".format(secs // 60, secs % 60))
            self.record.remove_css_class("suggested-action")
            self.record.add_css_class("destructive-action")
            if not self.timer:
                self.timer = GLib.timeout_add_seconds(1, self._tick)
        else:
            self.record.set_label("Record")
            self.record.remove_css_class("destructive-action")
            self.record.add_css_class("suggested-action")

    def _tick(self) -> bool:
        if not self.state.get("recording"):
            self.timer = None
            return False
        self._record_button(True)
        return True

    def _row(self, m: ms.Macro, playing: bool) -> Adw.ActionRow:
        if m.error:
            return self._broken_row(m)
        row = Adw.ActionRow(title=GLib.markup_escape_text(m.name), subtitle=GLib.markup_escape_text(describe(m)))
        play = self._button("media-playback-stop-symbolic" if playing else "media-playback-start-symbolic",
                            "Stop" if playing else "Play", lambda *_: self.on_play(m, playing))
        if playing:
            play.add_css_class("destructive-action")
        for b in (play, self._button("document-edit-symbolic", "Edit", lambda *_: self.on_edit(m)),
                  self._button("user-trash-symbolic", "Delete", lambda *_: self.on_delete(m))):
            row.add_suffix(b)
        self.rows.append(row)
        return row

    def _broken_row(self, m: ms.Macro) -> Adw.ActionRow:
        """A file that can't be read (most likely mid-edit): what's wrong, and the way to fix it."""
        row = Adw.ActionRow(title="Can't read this macro", subtitle=GLib.markup_escape_text(m.error))
        row.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
        row.add_css_class("error")
        for b in (self._button("text-editor-symbolic", "Fix it in a text editor", lambda *_: open_in_editor(m.id, self)),
                  self._button("user-trash-symbolic", "Delete", lambda *_: self.on_delete(m))):
            row.add_suffix(b)
        self.rows.append(row)
        return row

    def _rename_row(self, m: ms.Macro) -> Adw.EntryRow:
        row = Adw.EntryRow(title="Name this macro", text=m.name, show_apply_button=True)
        row.connect("apply", lambda r: self.on_renamed(m, r.get_text()))
        row.connect("entry-activated", lambda r: self.on_renamed(m, r.get_text()))
        self.rows.append(row)
        GLib.idle_add(lambda: (row.grab_focus(), row.select_region(0, -1), False)[2])
        return row

    @staticmethod
    def _button(icon: str, tip: str, cb: Callable) -> Gtk.Button:
        b = Gtk.Button(icon_name=icon, tooltip_text=tip, valign=Gtk.Align.CENTER)
        b.add_css_class("flat")
        b.connect("clicked", cb)
        return b

    # -- doing --------------------------------------------------------------------------------

    def _send(self, line: str) -> bool:
        if windowcontrol.send(self.iid, line):
            return True
        self.toasts.add_toast(Adw.Toast(title="Start the device to record or play macros"))
        return False

    def on_record(self, _b) -> None:
        self._send("macro stop" if self.state.get("recording") else "macro record")

    def on_play(self, m: ms.Macro, playing: bool) -> None:
        self._send("macro stop" if playing else "macro play " + m.id)

    def on_renamed(self, m: ms.Macro, text: str) -> None:
        self.renaming = None
        if ms.valid_name(text) and text != m.name:
            try:
                ms.update(m.id, name=text.strip())
            except (OSError, ms.MacroError) as e:
                self.toasts.add_toast(Adw.Toast(title=str(e)))
        self.refresh()

    def on_delete(self, m: ms.Macro) -> None:
        name = "this macro" if m.error else "“{}”".format(m.name)
        dlg = Adw.AlertDialog(heading="Delete {}?".format(name), body="It can't be brought back.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("delete", "Delete")
        dlg.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.connect("response", lambda _d, r: r == "delete" and (ms.delete(m.id), self.refresh()))
        dlg.present(self)

    def on_edit(self, m: ms.Macro) -> None:
        EditDialog(m, self.refresh, self.toasts).present(self)


class EditDialog(Adw.Dialog):
    """A macro's name and how it plays."""

    def __init__(self, m: ms.Macro, done: Callable, toasts: Adw.ToastOverlay):
        super().__init__(title="Edit macro", content_width=420)
        self.m, self.done, self.toasts = m, done, toasts
        self.name = Adw.EntryRow(title="Name", text=m.name)
        self.shortcut = Adw.ComboRow(title="Shortcut", subtitle="Plays and stops it in the device's window",
                                     model=Gtk.StringList.new(SHORTCUT_NAMES))
        self.shortcut.set_selected(ms.SHORTCUTS.index(m.shortcut) + 1 if m.shortcut in ms.SHORTCUTS else 0)
        self.mode = Adw.ComboRow(title="Play", model=Gtk.StringList.new(REPEAT_MODES))
        self.mode.set_selected(2 if m.repeat == 0 else 1 if m.repeat > 1 else 0)
        self.times = Adw.SpinRow.new_with_range(2, ms.MAX_REPEAT, 1)
        self.times.set_title("Times")
        self.times.set_value(max(2, m.repeat))
        self.pause = Adw.SpinRow.new_with_range(0, ms.MAX_PAUSE_MS / 1000, 0.5)
        self.pause.set_title("Pause between runs (s)")
        self.pause.set_digits(1)
        self.pause.set_value(m.pause_ms / 1000)
        self.speed = Adw.SpinRow.new_with_range(ms.SPEEDS[0], ms.SPEEDS[1], 0.25)
        self.speed.set_title("Speed")
        self.speed.set_digits(2)
        self.speed.set_value(m.speed)
        self.mode.connect("notify::selected", lambda *_: self._follow_mode())
        group = Adw.PreferencesGroup()
        for row in (self.name, self.shortcut, self.mode, self.times, self.pause, self.speed):
            group.add(row)
        steps = Adw.ActionRow(title="Steps", subtitle="{} · {:.1f} s · exact timings in a text editor".format(
            len(m.events), m.length_ms() / 1000), activatable=True)
        steps.add_suffix(Gtk.Image(icon_name="text-editor-symbolic"))
        steps.connect("activated", lambda *_: (open_in_editor(m.id, self), self.close()))
        steps_group = Adw.PreferencesGroup()
        steps_group.add(steps)
        self._follow_mode()
        save = Gtk.Button(label="Save")
        save.add_css_class("suggested-action")
        save.connect("clicked", self.on_save)
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        header.pack_start(cancel)
        header.pack_end(save)
        page = Adw.PreferencesPage()
        page.add(group)
        page.add(steps_group)
        view = Adw.ToolbarView(content=page)
        view.add_top_bar(header)
        self.set_child(view)

    def _follow_mode(self) -> None:
        mode = self.mode.get_selected()
        self.times.set_visible(mode == 1)
        self.pause.set_visible(mode != 0)

    def on_save(self, _b) -> None:
        mode = self.mode.get_selected()
        sel = self.shortcut.get_selected()
        try:
            ms.update(self.m.id, name=self.name.get_text().strip(),
                      shortcut=ms.SHORTCUTS[sel - 1] if sel > 0 else None,
                      repeat=0 if mode == 2 else int(self.times.get_value()) if mode == 1 else 1,
                      pause_ms=int(self.pause.get_value() * 1000), speed=round(self.speed.get_value(), 2))
        except (OSError, ms.MacroError) as e:
            self.toasts.add_toast(Adw.Toast(title=str(e)))
            return
        self.close()
        self.done()


def open_in_editor(mid: str, parent: Optional[Gtk.Widget] = None) -> None:
    """A macro's file in the desktop's text editor, whatever its extension says to the desktop."""
    f = Gio.File.new_for_path(ms.path_for(mid))
    app = Gio.AppInfo.get_default_for_type("text/plain", False)
    try:
        if app and app.launch([f], None):
            return
    except GLib.Error:
        pass
    Gtk.FileLauncher.new(f).launch(parent.get_root() if parent else None, None, None, None)


def open_folder(parent: Optional[Gtk.Widget] = None) -> None:
    os.makedirs(ms.macros_dir(), mode=0o700, exist_ok=True)
    Gtk.FileLauncher.new(Gio.File.new_for_path(ms.macros_dir())).launch(
        parent.get_root() if parent else None, None, None, None)


def open_window(iid: str, name: str, app: Optional[Gtk.Application] = None,
                closed: Optional[Callable] = None) -> MacrosWindow:
    win = MacrosWindow(iid, name, app)
    if closed:
        win.connect("close-request", lambda *_: closed() or False)
    win.present()
    return win

