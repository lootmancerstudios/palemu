# SPDX-License-Identifier: GPL-3.0-or-later
"""The create, settings and clone dialogs, and saving what they give."""
import os
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk  # noqa: E402

from .. import __version__, catalog, devices, sharedfolder, updates  # noqa: E402
from ..instance import ACTIVE  # noqa: E402
from ..schema import (ADMIN_SETTINGS, MAX_PER_USER, NEW_DEVICE, RESTART_SETTINGS, preset_of,  # noqa: E402
                      preset_values, setting_default)
from ..session import desktop  # noqa: E402
from . import updating  # noqa: E402
from .about import about_dialog  # noqa: E402
from .rootcmd import turn_on  # noqa: E402
from .rows import (ACTIONS, ANDROID, ARM, IDLE, MUTE, PRESETS, WHEEL_ZOOM, chosen, classify, combo, cpu_options,  # noqa: E402
                   gpu_options, memory_options, resolution_presets, select, spin, switch, toggles, with_current,
                   wrapping)
from .widgets import Dialog, flat_button  # noqa: E402

DEVICE_PROP = "prop:ro.product.waydroid."   # a custom device model's fields
COUNT = "count"             # in a create or clone dialog's values: how many to make (not a setting)
DEFAULT_PRESET = {"tablet": 1, "phone": 2}     # 1280x720 tablet / 720x1600 phone (schema.NEW_DEVICE)
# Settings that only make sense saved with each other
TOGETHER = (("width", "height", "dpi"), ("performance", "cpus", "memory"))


class InstanceDialog(Dialog):
    """A new device's settings, or an existing one's: a sidebar of sections, each its own short page.
    mode: 'create' (a fresh device) or 'edit'. count_running(then) adds an About page, for the
    settings a device's toolbar opens: then(how many devices run) is for its Update dialog."""

    def __init__(self, mode: str, on_submit: Callable, info: dict = None,
                 count_running: Callable[[Callable[[int], None]], None] = None):
        super().__init__()
        self.mode = mode
        self.on_submit = on_submit
        self.info = info or {}
        self.set_content_width(720)
        self.set_content_height(560)
        self.stack = Gtk.Stack(hexpand=True)
        self.nav_boxes = {}         # page name -> its sidebar entry's box
        self.nav = Gtk.ListBox(css_classes=["navigation-sidebar"])
        self._on(self.nav, "row-selected", lambda _l, row: row and self.stack.set_visible_child_name(row.get_name()))
        content = Gtk.Box()
        content.append(Gtk.ScrolledWindow(child=self.nav, hscrollbar_policy=Gtk.PolicyType.NEVER, width_request=180))
        content.append(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL))
        content.append(self.stack)
        self._frame("New Instance" if mode == "create" else
                    "#{} {} — Settings".format(self.info.get("id", ""), self.info.get("name", "")),
                    "Create" if mode == "create" else "Save", content)
        self._general_page()
        self._display_page()
        self._device_page()
        self._performance_page()
        self._graphics_page()
        self._system_page()
        self._android_changed()
        if mode == "edit":
            self._voice_page()
            self._properties_page()
        if count_running:
            self._about_page(count_running)
        self.nav.select_row(self.nav.get_row_at_index(0))
        self.opened = self.values() if self.editing else {}

    @property
    def editing(self) -> bool:
        """Settings of an existing device: when a change applies matters then."""
        return self.mode == "edit"

    def _next_start(self, text: str):
        return text if self.editing else None

    # -- pages --------------------------------------------------------------------------------

    def _page(self, name: str, title: str, icon: str) -> Adw.PreferencesPage:
        """A sidebar entry and its page."""
        page = Adw.PreferencesPage()
        self.stack.add_named(page, name)
        box = Gtk.Box(spacing=12, margin_start=6, margin_end=6)
        box.append(Gtk.Image(icon_name=icon))
        box.append(Gtk.Label(label=title, xalign=0))
        self.nav.append(Gtk.ListBoxRow(name=name, child=box))
        self.nav_boxes[name] = box
        return page

    def _group(self, page: Adw.PreferencesPage, **kw) -> Adw.PreferencesGroup:
        g = Adw.PreferencesGroup(**kw)
        page.add(g)
        return g

    def _general_page(self) -> None:
        page = self._page("general", "General", "preferences-other-symbolic")
        g = self._group(page)
        self.name_row = Adw.EntryRow(title="Name")
        self.name_row.set_text(self.info.get("name", ""))
        g.add(self.name_row)
        if not self.editing:
            g.set_description("A fresh Android device; it gets the next free number. "
                              "To copy an existing instance, use Clone.")
            self.android_row = combo("Android version", ANDROID, value=catalog.DEFAULT)
            self._on(self.android_row, "notify::selected", lambda *_: self._android_changed())
            g.add(self.android_row)
            self.count_row = count_row()
            g.add(self.count_row)
        else:
            g.add(Adw.ActionRow(title="Android version", subtitle=catalog.label(self.info["android"])
                                if self.info.get("android") in catalog.VERSIONS else "Stock Waydroid's own"))
            self.apps_row = switch("App shortcuts in the app grid", "Create launchers for this instance's apps",
                                   self.info.get("desktop_apps", "false") == "true")
            g.add(self.apps_row)
        g = self._group(page, title="Behavior")
        self.close_row = combo("When the window is closed", ACTIONS, value=self.info.get("close_action", "stop"))
        g.add(self.close_row)
        self.wheel_row = combo("Pinch zoom with the mouse wheel", WHEEL_ZOOM, value=self.info.get("wheel_zoom", "ctrl"))
        g.add(self.wheel_row)
        self.controls_row = switch("Game controls", "Keys and mouse buttons that touch the screen, set up from "
                                   "the window's toolbar; F12 switches them off while playing",
                                   self.info.get("controls", "on") == "on")
        g.add(self.controls_row)
        self.agent_row = switch("Let AI agents use this device",
                                "Through palemu mcp: its screen, taps and keys, apps, macros and controls, "
                                "while its window is open",
                                self.info.get("agent", "off") == "on")
        g.add(self.agent_row)
        self.eco_row = switch("Run slower in the background",
                              "While its window isn't the one in front, the device gets a smaller share of "
                              "the CPU; full speed again when you click it, and while a macro plays",
                              self.info.get("eco", "on") == "on")
        g.add(self.eco_row)
        self.fps_row = switch("Show frames per second", "A counter on the picture",
                              self.info.get("fps_counter", "off") == "on")
        g.add(self.fps_row)
        self.mute_row = combo("Sound", MUTE, "On the PC; Android's own volume is left alone",
                              value=self.info.get("mute", "off"))
        g.add(self.mute_row)
        self.idle_row = combo("When Android goes idle", IDLE, value=self.info.get("idle_action", "freeze"))
        g.add(self.idle_row)
        self._shared_group(page)
        self._cast_group(page)

    def _cast_group(self, page: Adw.PreferencesPage) -> None:
        """Cast to TVs (daemon/cast.py): the one way into the home network a device can be given."""
        g = self._group(page, title="TVs",
                        description="A device reaches the internet only, not your home network. Casting can "
                                    "be let through: it needs Google Play. Applies while the device runs.")
        self.cast_row = switch("Cast to TVs",
                               "Find the Chromecasts and Google TVs on your network. Apps can reach those, "
                               "only to cast, and nothing else on it",
                               self.info.get("cast", "off") == "on")
        g.add(self.cast_row)

    def _shared_group(self, page: Adw.PreferencesPage) -> None:
        """The shared folder (sharedfolder.py): on or off, and which folder."""
        setting = self.info.get("shared_folder", "on")
        home = os.path.expanduser("~")
        self.shared_default = sharedfolder.folder("on", home)
        self.shared_path = sharedfolder.folder(setting, home) or self.shared_default
        g = self._group(page, title="Shared folder",
                        description="A folder on this PC that Android shows in its storage as “{}”, to move "
                                    "files in and out. Applies while the device runs.".format(sharedfolder.NAME))
        self.shared_row = switch("Share a folder with this device", GLib.markup_escape_text(
            self.info.get("shared_status") or "Android's apps can read and change what is in it"), setting != "off")
        g.add(self.shared_row)
        self.shared_dir_row = Adw.ActionRow(title="Folder", subtitle=GLib.markup_escape_text(self.shared_path),
                                            subtitle_selectable=True)
        for icon, tip, handler in (("folder-open-symbolic", "Open the folder", self._shared_open),
                                   ("document-open-symbolic", "Choose another folder…", self._shared_choose),
                                   ("edit-undo-symbolic", "Back to the usual folder", self._shared_reset)):
            b = flat_button(icon, tip)
            self._on(b, "clicked", handler)
            self.shared_dir_row.add_suffix(b)
        g.add(self.shared_dir_row)
        self.shared_row.bind_property("active", self.shared_dir_row, "sensitive", GObject.BindingFlags.SYNC_CREATE)

    def _shared_set(self, path: str) -> None:
        why = sharedfolder.refused(path, os.path.expanduser("~"))
        if why:
            self.shared_dir_row.set_subtitle(GLib.markup_escape_text("{}: {}".format(self.shared_path, why)))
            return
        self.shared_path = path
        self.shared_dir_row.set_subtitle(GLib.markup_escape_text(path))

    def _shared_choose(self, *_) -> None:
        def picked(dialog, res):
            try:
                self._shared_set(dialog.select_folder_finish(res).get_path())
            except GLib.Error:
                pass
        Gtk.FileDialog(title="Folder to share with Android").select_folder(self.get_root(), None, picked)

    def _shared_reset(self, *_) -> None:
        self._shared_set(self.shared_default)

    def _shared_open(self, *_) -> None:
        try:
            os.makedirs(self.shared_path, exist_ok=True)
            Gtk.FileLauncher.new(Gio.File.new_for_path(self.shared_path)).launch(self.get_root(), None, None)
        except (OSError, GLib.Error):
            pass

    def _shared_value(self) -> str:
        if not self.shared_row.get_active():
            return "off"
        return "on" if self.shared_path == self.shared_default else self.shared_path

    def _display_page(self) -> None:
        page = self._page("display", "Display", "preferences-desktop-display-symbolic")
        g = self._group(page, description=self._next_start("Takes effect at the next start"))
        # a new device starts as setup's first one, a portrait phone; an existing one shows its own
        start = {} if self.editing else NEW_DEVICE
        cw = int(self.info.get("width") or start.get("width") or setting_default("width"))
        ch = int(self.info.get("height") or start.get("height") or setting_default("height"))
        cdpi = int(self.info.get("dpi") or start.get("dpi") or setting_default("dpi"))
        kind, idx = classify(cw, ch, cdpi)
        if kind == "display":       # Custom starts from the default size, not 0
            cw, ch = int(setting_default("width")), int(setting_default("height"))
        self.type_row = Adw.ActionRow(title="Device type")
        buttons, self._kind = toggles((("phone", "Phone"), ("tablet", "Tablet"), ("custom", "Custom"),
                                       ("display", "Match display")), kind, self._kind_changed, self._on)
        self.type_row.add_suffix(buttons)
        g.add(self.type_row)
        self.res_row = wrapping(Adw.ComboRow(title="Resolution"))
        g.add(self.res_row)
        self.width_row = spin("Width", 240, 7680, 2, cw)
        self.height_row = spin("Height", 240, 7680, 2, ch)
        self.dpi_row = spin("Density (DPI)", 80, 640, 10, cdpi)
        for r in (self.width_row, self.height_row, self.dpi_row):
            g.add(r)
        self._kind_changed(select=idx)

    def _device_page(self) -> None:
        page = self._page("device", "Device", "phone-symbolic")
        g = self._group(page, description="What apps see as this device" + (" (next start)" if self.editing else ""))
        self.dev_keys = list(devices.PRESETS)
        self.device_row = wrapping(Adw.ComboRow(title="Device model"))
        self.device_row.set_model(Gtk.StringList.new([devices.label(k) for k in self.dev_keys]))
        cur = self.info.get("device_model", "waydroid" if self.editing else NEW_DEVICE["device_model"])
        self.device_row.set_selected(self.dev_keys.index(cur) if cur in self.dev_keys else 0)
        g.add(self.device_row)
        self.custom_rows = {}
        for f in devices.FIELDS:
            r = Adw.EntryRow(title=f.capitalize())
            r.set_text(self.info.get(DEVICE_PROP + f, ""))
            g.add(r)
            self.custom_rows[f] = r
        self._on(self.device_row, "notify::selected", lambda *_: self._device_changed())
        self._device_changed()

    def _performance_page(self) -> None:
        page = self._page("performance", "Performance", "power-profile-performance-symbolic")
        g = self._group(page, description=self._next_start("Limits apply at the next start"))
        self.preset_row = combo("Preset", PRESETS, subtitle="Sized to this PC; changing a limit makes it custom",
                                value=self.info.get("performance", "custom"))
        g.add(self.preset_row)
        cur = self.info.get("cpus") or setting_default("cpus")
        self.cpu_opts = with_current(cpu_options(), cur, lambda v: "{} cores".format(v))
        self.cpu_row = combo("CPU", self.cpu_opts, value=cur)
        g.add(self.cpu_row)
        cur = self.info.get("memory") or setting_default("memory")
        self.mem_opts = with_current(memory_options(), cur, lambda v: v.replace("G", " GB").replace("M", " MB"))
        self.mem_row = combo("Memory", self.mem_opts, value=cur)
        g.add(self.mem_row)
        self._on(self.preset_row, "notify::selected", lambda *_: self._preset_chosen())
        for row in (self.cpu_row, self.mem_row):
            self._on(row, "notify::selected", lambda *_: self._limits_changed())

    def _preset_chosen(self) -> None:
        """A preset fills in its CPU and memory (added to the lists if this PC's sizes aren't there)."""
        v = preset_values(chosen(self.preset_row, PRESETS))
        if not v:
            return
        self._presetting = True
        try:
            for row, opts, key in ((self.cpu_row, self.cpu_opts, "cpus"), (self.mem_row, self.mem_opts, "memory")):
                if all(o[0] != v[key] for o in opts):
                    opts.append((v[key], v[key]))
                    row.get_model().append(v[key])
                select(row, opts, v[key])
        finally:
            self._presetting = False

    def _limits_changed(self) -> None:
        if getattr(self, "_presetting", False):
            return
        select(self.preset_row, PRESETS, preset_of(chosen(self.cpu_row, self.cpu_opts), chosen(self.mem_row, self.mem_opts)))

    def _graphics_page(self) -> None:
        page = self._page("graphics", "Graphics", "applications-graphics-symbolic")
        g = self._group(page, description=self._next_start("Restart the instance to apply"))
        self.gpu_opts = gpu_options(self.info.get("gpu", "auto"))
        self.gpu_row = combo("GPU", self.gpu_opts, subtitle="Automatic uses the GPU that shows your desktop "
                                                          "when it can; Software works on any PC but is slower.",
                             value=self.info.get("gpu", "auto"))
        g.add(self.gpu_row)

    def _system_page(self) -> None:
        page = self._page("system", "System", "emblem-system-symbolic")
        g = self._group(page, description=self._next_start("Restart the instance to apply"))
        self.writable_row = switch("Writable system", "Lets Android change its system files. Turning it on "
                                   "asks for your password",
                                   self.info.get("system_writable", "false") == "true")
        g.add(self.writable_row)
        self.root_row = switch("Root", "Installs Magisk; needs internet the first time. Turning it on asks "
                               "for your password",
                               self.info.get("root", "false") == "true")
        g.add(self.root_row)
        self.arm_row = combo("ARM translation", ARM, subtitle="Runs ARM-only apps; needs internet the first time",
                             value=self.info.get("arm_translation", "houdini"))
        g.add(self.arm_row)

    def _properties_page(self) -> None:
        page = self._page("properties", "Properties", "text-x-generic-symbolic")
        self.prop_group = self._group(page, title="Android properties",
                                      description="Overrides for vendor/waydroid.prop (next start)")
        add = flat_button("list-add-symbolic", "Add property")
        self._on(add, "clicked", lambda *_: self._add_prop_row("", ""))
        self.prop_group.set_header_suffix(add)
        self.prop_rows = []
        self.orig_props = {k[len("prop:"):]: v for k, v in self.info.items()
                           if k.startswith("prop:") and not k.startswith(DEVICE_PROP)}
        for k, v in sorted(self.orig_props.items()):
            self._add_prop_row(k, v)

    def _voice_page(self) -> None:
        """Voice typing: for every device, so only where it stands, and the way to its window."""
        from ..voice import config as voice_config, pack
        page = self._page("voice", "Voice typing", "audio-input-microphone-symbolic")
        g = self._group(page, description="Hold the mic button on the device window's toolbar and speak: "
                                          "what you said is typed into Android. Speech is turned into text "
                                          "on this PC, offline. The same for every device.")
        cfg = voice_config.load()
        ready = pack.installed(cfg["model"])
        row = Adw.ActionRow(title="Voice typing", subtitle=(
            "Not set up: a one-time download of about 320 MB" if not ready else
            "Off" if not cfg["on"] else "Ready · Moonshine " + cfg["model"].capitalize()))
        button = Gtk.Button(label="Open…" if ready else "Set up…", valign=Gtk.Align.CENTER,
                            css_classes=[] if ready else ["suggested-action"])
        self._on(button, "clicked", lambda *_: self._open_voice())
        row.add_suffix(button)
        g.add(row)
        from .voice import LOOK_ROWS
        looks = list(LOOK_ROWS)
        look = combo("Look", looks, subtitle="How the screen shows that it's listening", value=cfg["look"])
        self._on(look, "notify::selected", lambda r, _p: voice_config.save(look=chosen(r, looks)))
        g.add(look)

    def _open_voice(self) -> None:
        """The Voice typing window (voice.py), through the app's action: the settings process's
        takes the device id it came from, the main window's none."""
        app = Gio.Application.get_default()
        action = app.lookup_action("voice") if app else None
        if action is None:
            return
        typed = action.get_parameter_type()
        action.activate(GLib.Variant("s", self.info.get("id", "")) if typed else None)

    def _about_page(self, count_running: Callable[[Callable[[int], None]], None]) -> None:
        """Palemu's version, its About dialog, and updating it (updating.py, as the main window's
        banner does); a dot on the sidebar entry while a newer version is out."""
        page = self._page("about", "About", "help-about-symbolic")
        self.count_running = count_running
        self.newer = None
        self.update_dot = Gtk.Label(label="●", css_classes=["accent"], hexpand=True, halign=Gtk.Align.END,
                                    visible=False, tooltip_text="A new version is out")
        self.nav_boxes["about"].append(self.update_dot)
        g = self._group(page)
        row = Adw.ActionRow(title="Palemu", subtitle="Version " + __version__)
        more = Gtk.Button(label="About Palemu", valign=Gtk.Align.CENTER)
        self._on(more, "clicked", lambda *_: about_dialog().present(self))
        row.add_suffix(more)
        g.add(row)
        g = self._group(page, title="Updates")
        self.update_row = Adw.ActionRow()
        self.update_button = Gtk.Button(valign=Gtk.Align.CENTER)
        self._on(self.update_button, "clicked", lambda *_: self._update_clicked())
        self.update_row.add_suffix(self.update_button)
        g.add(self.update_row)
        notify = switch("Notify me of new versions", "Looks once a day", updates.checking())
        self._on(notify, "notify::active", lambda r, _p: self._set_checking(r.get_active()))
        g.add(notify)
        self._show_update(updates.known(), looked=False)
        if updates.checking():
            self._look(False)

    def _look(self, force: bool) -> None:
        self.update_row.set_title("Checking for updates…")
        self.update_row.set_subtitle("")
        self.update_button.set_sensitive(False)
        # opened to see: an answer from earlier today may predate a release made since
        updating.look(force, lambda latest: self._show_update(latest, looked=True, asked=force),
                      max_age=updates.FRESH_S)

    def _show_update(self, latest, looked: bool, asked: bool = False) -> None:
        """What the last look found: latest, the newest version known (None: nothing known). An
        update can have been installed since this process started, which goes on as the old one."""
        have = updates.installed()
        self.newer = latest if updates.is_newer(latest) and updates.is_newer(latest, have) else None
        self.update_dot.set_visible(bool(self.newer))
        self.update_button.set_sensitive(True)
        if self.newer:
            title, subtitle, button = "Palemu {} is out".format(self.newer), "", "Update…"
        elif updates.is_newer(have):
            title, button = "Palemu {} is installed".format(have), "Check Now"
            subtitle = "Close this window and open it again to use it here"
        elif latest and looked:
            title, subtitle, button = "Palemu is up to date", "", "Check Now"
        else:
            title, button = "Look for a newer Palemu", "Check Now"
            subtitle = "Couldn't reach GitHub" if asked else ""
        self.update_row.set_title(title)
        self.update_row.set_subtitle(subtitle)
        self.update_button.set_label(button)
        self.update_button.set_css_classes(["suggested-action"] if self.newer else [])

    def _update_clicked(self) -> None:
        if self.newer:
            version = self.newer
            self.count_running(lambda running: updating.confirm(self, version, running))
        else:
            self._look(True)

    def _set_checking(self, on: bool) -> None:
        updates.set_checking(on)
        if on:
            self._look(False)

    def _add_prop_row(self, key: str, value: str) -> None:
        box = Gtk.Box(spacing=6, margin_top=6, margin_bottom=6, margin_start=12, margin_end=6)
        k = Gtk.Entry(text=key, placeholder_text="ro.some.property", hexpand=True)
        v = Gtk.Entry(text=value, placeholder_text="value", hexpand=True)
        rm = flat_button("user-trash-symbolic", "Remove", valign=Gtk.Align.FILL)    # as tall as the entries
        row = Gtk.ListBoxRow(activatable=False, child=box)
        box.append(k)
        box.append(v)
        box.append(rm)
        entry = (row, k, v)
        self._on(rm, "clicked", lambda *_: (self.prop_group.remove(row), self.prop_rows.remove(entry)))
        self.prop_group.add(row)
        self.prop_rows.append(entry)

    # -- following the choices ----------------------------------------------------------------

    def _kind_changed(self, select: int = None) -> None:
        kind = self._kind()
        custom, display = kind == "custom", kind == "display"
        self.type_row.set_subtitle("Android takes your monitor's resolution, also when it changes"
                                   if display else "")
        self.res_row.set_visible(not (custom or display))
        for r in (self.width_row, self.height_row):
            r.set_visible(custom)
        self.dpi_row.set_visible(custom or display)
        if not (custom or display):
            self.presets = resolution_presets(kind)
            self.res_row.set_model(Gtk.StringList.new([p[0] for p in self.presets]))
            if select is None:
                select = DEFAULT_PRESET[kind]
            self.res_row.set_selected(min(select, len(self.presets) - 1))

    def _device_changed(self) -> None:
        custom = self.dev_keys[self.device_row.get_selected()] == "custom"
        for r in self.custom_rows.values():
            r.set_visible(custom)

    def android(self) -> str:
        return chosen(self.android_row, ANDROID) if not self.editing else self.info.get("android")

    def _android_changed(self) -> None:
        key = self.android()
        if catalog.get(key, "software", True) is False and chosen(self.gpu_row, self.gpu_opts) == "software":
            select(self.gpu_row, self.gpu_opts, "auto")     # it can't render in software
        if not self.editing:
            self.android_row.set_subtitle(catalog.about(key))

    # -- what it gives ------------------------------------------------------------------------

    def values(self) -> dict:
        """The settings as the daemon takes them; when editing, properties only where they changed."""
        v = {}
        name = self.name_row.get_text().strip()
        if name:
            v["name"] = name
        if not self.editing:
            v["android"] = self.android()
            v[COUNT] = str(int(self.count_row.get_value()))
        v["width"], v["height"], v["dpi"] = (str(x) for x in self._size())
        key = self.dev_keys[self.device_row.get_selected()]
        v["device_model"] = key
        if key == "custom":
            for f, r in self.custom_rows.items():
                v[DEVICE_PROP + f] = r.get_text().strip()
        v["cpus"] = chosen(self.cpu_row, self.cpu_opts)
        v["memory"] = chosen(self.mem_row, self.mem_opts)
        v["performance"] = chosen(self.preset_row, PRESETS)
        v["eco"] = "on" if self.eco_row.get_active() else "off"
        v["fps_counter"] = "on" if self.fps_row.get_active() else "off"
        v["mute"] = chosen(self.mute_row, MUTE)
        v["close_action"] = chosen(self.close_row, ACTIONS)
        v["wheel_zoom"] = chosen(self.wheel_row, WHEEL_ZOOM)
        v["controls"] = "on" if self.controls_row.get_active() else "off"
        v["agent"] = "on" if self.agent_row.get_active() else "off"
        v["cast"] = "on" if self.cast_row.get_active() else "off"
        v["idle_action"] = chosen(self.idle_row, IDLE)
        v["shared_folder"] = self._shared_value()
        v["system_writable"] = "true" if self.writable_row.get_active() else "false"
        v["root"] = "true" if self.root_row.get_active() else "false"
        v["arm_translation"] = chosen(self.arm_row, ARM)
        v["gpu"] = chosen(self.gpu_row, self.gpu_opts)
        if self.editing:
            v["desktop_apps"] = "true" if self.apps_row.get_active() else "false"
            v.update(self._changed_props())
        return v

    def _size(self) -> tuple:
        """(width, height, dpi): 0 x 0 matches the display."""
        if self._kind() == "custom":
            return int(self.width_row.get_value()), int(self.height_row.get_value()), int(self.dpi_row.get_value())
        if self._kind() == "display":
            return 0, 0, int(self.dpi_row.get_value())
        _, w, h, dpi = self.presets[self.res_row.get_selected()]
        return w, h, dpi

    def _changed_props(self) -> dict:
        """The properties added or changed, and "" for each removed."""
        v, seen = {}, set()
        for _, k, val in self.prop_rows:
            pk = k.get_text().strip()
            if pk:
                seen.add(pk)
                if self.orig_props.get(pk) != val.get_text():
                    v["prop:" + pk] = val.get_text()
        for pk in self.orig_props:
            if pk not in seen:
                v["prop:" + pk] = ""
        return v

    def changes(self) -> dict:
        """The settings changed in the dialog. The others may have changed elsewhere while it was
        open (the toolbar turned the device), and stay as they are now."""
        values = self.values()
        changed = {k for k, v in values.items() if self.opened.get(k) != v}
        for group in TOGETHER:
            if changed & set(group):
                changed |= set(group)
        return {k: v for k, v in values.items() if k in changed}

    def _on_submit(self, *_) -> None:
        if self.editing:
            self._hand_over(lambda: self.on_submit(self.info["id"], self.changes()))
        else:
            self._hand_over(lambda: self.on_submit(self.values()))


def count_row() -> Adw.SpinRow:
    """How many devices to make in one go."""
    return spin("How many", 1, MAX_PER_USER, 1, 1, subtitle="Several are named after the name: Name 1, Name 2, …")


class CloneDialog(Dialog):
    """Copy an instance (or stock Waydroid) with its apps, data and settings."""

    def __init__(self, source: dict, on_submit: Callable):
        super().__init__()
        self.source = source          # dict with id, name, state
        self.on_submit = on_submit
        self.set_content_width(460)
        page = Adw.PreferencesPage()
        self._frame("Clone “{}”".format(source["name"]), "Clone", page)
        what = "apps and data" if source["id"] == "0" else "apps, data and settings"
        g = Adw.PreferencesGroup(description="Creates a new instance (next free number) with a copy of the "
                                             "{} of “{}”.".format(what, GLib.markup_escape_text(source["name"])))
        page.add(g)
        self.name_row = Adw.EntryRow(title="Name")
        self.name_row.set_text("{} (copy)".format(source["name"]))
        g.add(self.name_row)
        self.reset_row = switch("New device, signed out",
                                "New Android ID and Google services ID, and no Google account: sign in to the "
                                "copy with another one. Off copies the sign-in, which Google may treat as a "
                                "stolen session", True)
        g.add(self.reset_row)
        self.count_row = count_row()
        g.add(self.count_row)
        if source.get("state") in ACTIVE:
            note = Adw.PreferencesGroup()
            row = Adw.ActionRow(title="“{}” is running".format(GLib.markup_escape_text(source["name"])),
                                subtitle="It will be stopped before copying.")
            row.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
            note.add(row)
            page.add(note)

    def _on_submit(self, *_) -> None:
        values = {"clone_from": self.source["id"], COUNT: str(int(self.count_row.get_value())),
                  "reset_ids": "true" if self.reset_row.get_active() else "false"}
        name = self.name_row.get_text().strip()
        if name:
            values["name"] = name
        self._hand_over(lambda: self.on_submit(self.source, values))


def split_admin(values: dict, before: Optional[dict] = None) -> tuple:
    """(what the daemon takes from the user, the settings to turn on as root: rootcmd.turn_on)."""
    admin = sorted(k for k in ADMIN_SETTINGS if values.get(k) == "true" and (before or {}).get(k) != "true")
    return {k: v for k, v in values.items() if k not in admin}, admin


def save_settings(backend, before: dict, values: dict, ok: Callable[[bool, str], None], fail: Callable) -> None:
    """SetConfig, then rename the app grid entry and turn on what only root may. ok(restart, refused):
    whether a changed setting needs a restart, and why root's weren't turned on ("": they were)."""
    iid = before["id"]
    values, admin = split_admin(values, before)

    def done(refused=""):
        changed = [k for k, v in values.items() if before.get(k, "") != v] + ([] if refused else admin)
        ok(any(k in RESTART_SETTINGS or k.startswith("prop:") for k in changed), refused)

    def saved(*_):
        if "name" in values and os.path.exists(desktop.launcher_path(iid)):
            desktop.write_launcher(iid, values["name"])
        if admin:
            turn_on([iid], admin, done)
        else:
            done()
    if values:
        # it waits for what the device is doing: a start that downloads Android, an app's install
        backend.call("SetConfig", iid, values, ok=saved, fail=fail)
    else:
        saved()


def restart_dialog(name: str, on_restart: Callable[[], None], on_later: Callable[[], None] = None) -> Adw.AlertDialog:
    """Asks to restart a running instance now, after saving settings that need it."""
    dlg = Adw.AlertDialog(heading="Restart “{}”?".format(name),
                          body="The new settings apply when the instance restarts.")
    dlg.add_response("later", "Restart Later")
    dlg.add_response("restart", "Restart Now")
    dlg.set_response_appearance("restart", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("restart")
    dlg.set_close_response("later")

    def respond(_d, resp):
        if resp == "restart":
            on_restart()
        elif on_later:
            on_later()
    dlg.connect("response", respond)
    return dlg
