# SPDX-License-Identifier: GPL-3.0-or-later
"""The main window: stock Waydroid's device, the list of the others, and the batch actions.

What its buttons and menus do is in actions.py and uninstall.py; the rows are listrows.py's.
"""
import os

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .. import paths  # noqa: E402
from ..client import daemon_command  # noqa: E402
from ..session import desktop  # noqa: E402
from .actions import ActionsMixin  # noqa: E402
from .backend import Backend  # noqa: E402
from .listrows import ACTIVE, STATE_STYLE, InstanceRow  # noqa: E402
from .rootcmd import pkexec  # noqa: E402
from .uninstall import UNINSTALL_SCRIPT, UninstallMixin  # noqa: E402
from .updatebar import UpdateMixin  # noqa: E402
from .widgets import toast  # noqa: E402

# The instance list's rows scroll inside a card; plain lists would draw the view's colour over it,
# and a line under the last row, just above the card's edge
CSS = """.instances list { background: none; }
.instances list > row:last-child { border-bottom: none; }"""
DEFAULT_SIZE = (720, 560)
MAX_OPEN_HEIGHT = 800       # the window opens as tall as its list, up to this
MAX_WIDTH = 1200
NARROW = "max-width: 560sp"     # the rows leave out the disk use and the limits
TICK_S = 5
LIST_TIMEOUT_S = 30


class MainWindow(ActionsMixin, UninstallMixin, UpdateMixin, Adw.ApplicationWindow):
    """The device list, kept current from the daemon."""

    def __init__(self, app):
        super().__init__(application=app, title="Palemu")
        self.set_default_size(*DEFAULT_SIZE)
        self.rows = {}
        self.instances = []
        self.busy = set()
        self.narrow = False
        self.backend = Backend(self.refresh)
        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(self.get_display(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.toasts = Adw.ToastOverlay()
        self.stack = Gtk.Stack()
        self.stack.add_named(self._list_page(), "list")
        self.stack.add_named(self._error_page(), "error")
        self.toasts.set_child(self.stack)
        view = Adw.ToolbarView()
        view.add_top_bar(self._header())
        view.add_top_bar(self.update_banner())
        view.set_content(self.toasts)
        self.set_content(view)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(NARROW))
        narrow.connect("apply", lambda _b: self._set_narrow(True))
        narrow.connect("unapply", lambda _b: self._set_narrow(False))
        self.add_breakpoint(narrow)
        self.set_size_request(360, 300)         # what a window with a breakpoint has to say
        self.refresh()
        GLib.timeout_add_seconds(TICK_S, self._tick)
        self.connect("notify::suspended", lambda *_: self.is_suspended() or self.refresh())

    # -- layout -------------------------------------------------------------------------------

    def _header(self) -> Adw.HeaderBar:
        header = Adw.HeaderBar()
        menu = Gio.Menu()
        menu.append("Start all", "app.start-all")
        menu.append("Stop all", "app.stop-all")
        menu.append("Check for Android updates", "app.update-images")
        menu.append("Import a device…", "app.import")
        menu.append("Voice typing", "app.voice")
        help_ = Gio.Menu()
        help_.append("Check this computer", "app.check-computer")
        help_.append("Save a problem report…", "app.report")
        menu.append_section(None, help_)
        about = Gio.Menu()
        about.append("Check for Palemu updates", "app.check-updates")
        about.append("Notify me of new versions", "app.update-checks")
        about.append("About", "app.about")
        if os.path.exists(UNINSTALL_SCRIPT):
            about.append("Uninstall Palemu…", "app.uninstall")
        menu.append_section(None, about)
        header.pack_start(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Menu"))
        return header

    def _list_page(self) -> Gtk.Widget:
        # Like an Adw.PreferencesPage, but not capped at its 600 px: the list uses the window's width
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24, margin_top=24, margin_bottom=24,
                       margin_start=12, margin_end=12)
        # Default (stock Waydroid, #0) first, then the instances
        self.stock_group = Adw.PreferencesGroup(title="Default", visible=False)
        page.append(self.stock_group)
        self.group = Adw.PreferencesGroup(title="Instances", vexpand=True)
        new_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="list-add-symbolic", label="New Instance"),
                             valign=Gtk.Align.CENTER, css_classes=["flat"])
        new_btn.connect("clicked", lambda *_: self.new_instance())
        self.group.set_header_suffix(new_btn)
        page.append(self.group)
        self.group.add(self._table())
        # The state dots are text in the rows' subtitles, so markup needs their colours: read from hidden
        # labels with the style classes, which follow the theme
        self.dot_colors = {c: Gtk.Label(css_classes=[c], visible=False) for c in ("success", "warning", "accent")}
        for probe in self.dot_colors.values():
            page.append(probe)
        return Adw.Clamp(maximum_size=MAX_WIDTH, child=page)

    def _table(self) -> Gtk.Widget:
        """The instances: a header row that stays put, with the batch actions, and the rows
        scrolling below it. START keeps the card as short as its rows in a tall window."""
        table = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, css_classes=["card", "instances"],
                        overflow=Gtk.Overflow.HIDDEN, valign=Gtk.Align.START, vexpand=True)
        self.head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, visible=False)
        head_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        head_list.append(self._batch_row())
        self.head.append(head_list)
        self.head.append(Gtk.Separator())
        table.append(self.head)
        self.empty_row = Adw.ActionRow(title="No instances yet",
                                       subtitle="Create one to run another Android next to stock Waydroid")
        new_btn = Gtk.Button(label="New Instance", valign=Gtk.Align.CENTER, css_classes=["suggested-action"])
        new_btn.connect("clicked", lambda *_: self.new_instance())
        self.empty_row.add_suffix(new_btn)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, show_separators=True)
        self.list.append(self.empty_row)
        table.append(Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                        vexpand=True, child=self.list))
        return table

    def _batch_row(self) -> Adw.ActionRow:
        """Batch actions on the checked instances, its checkbox in line with the rows'."""
        self.batch_row = Adw.ActionRow(title="Select all")
        self.select_all = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        self.select_all.connect("toggled", self._toggle_all)
        self.batch_row.add_prefix(self.select_all)
        self.batch_row.set_activatable_widget(self.select_all)
        for attr, label, style, cb in (("batch_start", "Start", "suggested-action", self.start_selected),
                                       ("batch_stop", "Stop", None, self.stop_selected),
                                       ("batch_delete", "Delete", "destructive-action", self.delete_selected)):
            b = Gtk.Button(label=label, valign=Gtk.Align.CENTER, css_classes=[style] if style else [])
            b.connect("clicked", lambda _b, cb=cb: cb())
            self.batch_row.add_suffix(b)
            setattr(self, attr, b)
        return self.batch_row

    def _error_page(self) -> Adw.StatusPage:
        start = daemon_command("start")
        self.error_page = Adw.StatusPage(icon_name="dialog-error-symbolic", title="Daemon not available",
                                         description="Retry starts it (sudo {})".format(" ".join(start))
                                         if start else "Is Palemu installed?")
        retry = Gtk.Button(label="Retry", halign=Gtk.Align.CENTER, css_classes=["pill"])
        retry.connect("clicked", lambda *_: self.retry())
        self.error_page.set_child(retry)
        return self.error_page

    # -- data ---------------------------------------------------------------------------------

    def _tick(self) -> bool:
        # Changes of state arrive as signals: polling only keeps the figures current (the memory
        # of running instances, the disk use the daemon measures in the background) and retries
        # a List that failed
        if self.is_suspended():
            return True
        if self.stack.get_visible_child_name() == "error" or \
                any(i["state"] in ACTIVE or not i.get("disk_used") for i in self.instances):
            self.refresh()
        return True

    def refresh(self) -> None:
        self.backend.call("List", ok=self._got_list, fail=lambda m: self.stack.set_visible_child_name("error"),
                          timeout=LIST_TIMEOUT_S)

    def retry(self) -> None:
        """Reach the daemon, starting it (as root, through pkexec) if it is still down."""
        self.backend.call("List", ok=self._got_list, fail=lambda m: self._start_daemon(), timeout=LIST_TIMEOUT_S)

    def _start_daemon(self) -> None:
        # Under systemd, D-Bus activation already starts a stopped daemon: it is down because systemd
        # gave up on it. OpenRC's crashed one needs a restart. Other inits: D-Bus failed to start it.
        cmd = daemon_command("restart")
        if cmd is None:
            self.toast("D-Bus could not start the daemon: see " + paths.DAEMON_LOG)
            return
        if cmd[0] == "systemctl":
            cmd = ["sh", "-c", "systemctl reset-failed palemu; systemctl start palemu"]

        def done(status, out):
            if status is None:
                return
            if status != 0:
                self.toast("Could not start the daemon: " + (out.strip().splitlines() or
                                                             ["exit status {}".format(status)])[-1])
            self.refresh()
        error = pkexec(cmd, done)
        if error:
            self.toast("Could not start the daemon: " + error)

    def _got_list(self, items: list) -> None:
        self.stack.set_visible_child_name("list")
        self.instances = sorted(items, key=lambda i: int(i["index"]))
        if not getattr(self, "_launchers_cleaned", False):
            desktop.cleanup_launchers([i["id"] for i in self.instances])
            self._launchers_cleaned = True
        self._sync_rows()
        others = [i for i in self.instances if i["id"] != "0"]
        self.stock_group.set_visible(any(i["id"] == "0" for i in self.instances))
        self.empty_row.set_visible(not others)
        self.head.set_visible(bool(others))
        self.selection_changed()
        if not getattr(self, "_fitted", False):
            # Open as tall as the list (scrolling past MAX_OPEN_HEIGHT), not with empty space below it
            self._fitted = True
            width = self.get_width() or DEFAULT_SIZE[0]
            height = self.get_content().measure(Gtk.Orientation.VERTICAL, width)[1]
            self.set_default_size(width, min(height, MAX_OPEN_HEIGHT))

    def _sync_rows(self) -> None:
        """A row per instance: gone ones removed, new ones added, the rest updated."""
        ids = {i["id"] for i in self.instances}
        for iid in list(self.rows):
            if iid not in ids:
                (self.stock_group if iid == "0" else self.list).remove(self.rows.pop(iid))
        for info in self.instances:
            row = self.rows.get(info["id"])
            if row:
                row.update(info)
                continue
            row = self.rows[info["id"]] = InstanceRow(self, info)
            if info["id"] == "0":
                self.stock_group.add(row)
            else:
                # a new device takes the lowest free number, which may be before others; the empty row is first
                self.list.insert(row, 1 + sum(1 for i in self.instances if i["id"] != "0"
                                              and int(i["index"]) < int(info["index"])))

    def _set_narrow(self, on: bool) -> None:
        self.narrow = on
        for row in self.rows.values():
            row.update(row.info)

    def dot(self, state: str) -> str:
        """The state dot's markup."""
        cls = STATE_STYLE.get(state, "accent")
        if not cls:
            return "●"
        c = self.dot_colors[cls].get_color()
        # libadwaita's colours can fall outside sRGB (light theme's success has red < 0): clamp them
        rgb = (min(255, max(0, round(v * 255))) for v in (c.red, c.green, c.blue))
        return '<span foreground="#{:02x}{:02x}{:02x}">●</span>'.format(*rgb)

    def toast(self, msg: str, timeout: int = 4) -> None:
        toast(self.toasts, msg, timeout)

    def set_busy(self, iid: str, on: bool) -> None:
        (self.busy.add if on else self.busy.discard)(iid)
        row = self.rows.get(iid)
        if row:
            row.update(row.info)

    def _cli(self, iid: str, args: list, fail_msg: str, then=None, run=None) -> None:
        """Run a palemu command for the device, its row busy meanwhile; then(ok) after.
        run(done): something else to do instead of the command (backend.restart), done(ok, output)."""
        self.set_busy(iid, True)

        def done(ok, out):
            self.set_busy(iid, False)
            if not ok:
                self.toast(out.splitlines()[-1] if out else fail_msg)
            self.refresh()
            if then:
                then(ok)
        if run:
            run(done)
        else:
            self.backend.run_cli(args, done)

    # -- selection ----------------------------------------------------------------------------

    def selected(self) -> list:
        return [r.info for r in self.checkable() if r.check.get_active()]

    def checkable(self) -> list:
        return [r for r in self.rows.values() if r.check]

    def selection_changed(self) -> None:
        sel = self.selected()
        n = len(sel)
        self.batch_row.set_subtitle("{} selected".format(n) if n else "")
        self.batch_start.set_sensitive(any(i["state"] == "STOPPED" for i in sel))
        self.batch_stop.set_sensitive(any(i["state"] in ACTIVE for i in sel))
        self.batch_delete.set_sensitive(n > 0)
        all_on = bool(self.checkable()) and n == len(self.checkable())
        if self.select_all.get_active() != all_on:
            self.select_all.handler_block_by_func(self._toggle_all)
            self.select_all.set_active(all_on)
            self.select_all.handler_unblock_by_func(self._toggle_all)

    def _toggle_all(self, btn: Gtk.CheckButton) -> None:
        on = btn.get_active()  # read once: each row's toggle re-syncs this button mid-loop
        for row in self.checkable():
            row.check.set_active(on)
