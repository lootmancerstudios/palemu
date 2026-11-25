# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's Location window: a map to put the device somewhere and send it walking, driving or
along a route, at a speed of the user's, with a joystick to steer it by hand.

Opened from the device window's toolbar, in the settings process (settings.py). The device's
session moves the location (session/location.py) and is told over the window's control socket
(location.py's lines); it writes what it is doing to location-state, which this window follows.

The map is libshumate's, with OpenStreetMap's tiles; without libshumate the window still works,
from a typed latitude and longitude. A search that isn't a latitude and longitude goes to
OpenStreetMap's Nominatim (when Enter is pressed, never as one types).
"""
import json
import math
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # noqa: E402

from .. import __version__, geo  # noqa: E402
from .. import location as loc  # noqa: E402
from .whereami import find_me  # noqa: E402

try:
    gi.require_version("Shumate", "1.0")
    from gi.repository import Shumate  # noqa: E402
except (ValueError, ImportError):
    Shumate = None

SEARCH_URL = "https://nominatim.openstreetmap.org/search"
SEARCH_EVERY_S = 1.0            # Nominatim's usage policy: a request a second at most
PRESETS = [("walk", "Walk"), ("jog", "Jog"), ("bike", "Bike"), ("drive", "Drive"), ("custom", "Custom")]
END_MODES = [("once", "Stop"), ("loop", "Start again"), ("bounce", "Back and forth")]
STICK_SEND_S = 0.05
STREET_ZOOM = 17
TOWN_ZOOM = 12
WORLD_ZOOM = 2.5
ROUTE_HINT = "Click the map and pick Add to route"
CLICK_SLOP_PX = 6               # the pointer moved further between press and release: a drag


def kmh(mps: float) -> str:
    return "{:.0f} km/h".format(mps * 3.6) if mps * 3.6 >= 10 else "{:.1f} km/h".format(mps * 3.6)


def search_places(query: str) -> list:
    """[(name, lat, lon)] for a search, from Nominatim. Raises OSError without the network."""
    url = SEARCH_URL + "?" + urllib.parse.urlencode({"q": query, "format": "jsonv2", "limit": 6})
    req = urllib.request.Request(url, headers={"User-Agent": "Palemu/{}".format(__version__)})
    with urllib.request.urlopen(req, timeout=15) as r:
        items = json.load(r)
    out = []
    for it in items if isinstance(items, list) else []:
        try:
            out.append((str(it.get("display_name", "")), float(it["lat"]), float(it["lon"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


class Joystick(Gtk.DrawingArea):
    """A stick to drag: where it leans, the location goes (location stick EAST NORTH)."""

    SIZE = 132

    def __init__(self, moved: Callable[[float, float], None]):
        super().__init__(content_width=self.SIZE, content_height=self.SIZE, halign=Gtk.Align.CENTER)
        self.moved = moved
        self.knob = (0.0, 0.0)
        self.start = (0.0, 0.0)
        self.set_draw_func(self._draw)
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._begin)
        drag.connect("drag-update", self._update)
        drag.connect("drag-end", lambda *_: self._set(0.0, 0.0))
        self.add_controller(drag)
        self.set_tooltip_text("Drag to walk that way")

    def _begin(self, _g, x: float, y: float) -> None:
        self.start = (x, y)
        self._lean(x, y)

    def _update(self, _g, dx: float, dy: float) -> None:
        self._lean(self.start[0] + dx, self.start[1] + dy)

    def _lean(self, x: float, y: float) -> None:
        r = self.SIZE / 2 - 14
        ex, ny = (x - self.SIZE / 2) / r, (self.SIZE / 2 - y) / r
        n = math.hypot(ex, ny)
        if n > 1:
            ex, ny = ex / n, ny / n
        self._set(ex, ny)

    def _set(self, east: float, north: float) -> None:
        self.knob = (east, north)
        self.queue_draw()
        self.moved(east, north)

    def _draw(self, _area, cr, w: int, h: int) -> None:
        fg = self.get_color()
        cx, cy, r = w / 2, h / 2, min(w, h) / 2 - 14
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.12)
        cr.arc(cx, cy, r + 10, 0, 2 * math.pi)
        cr.fill()
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.35)
        cr.set_line_width(1.5)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        cr.move_to(cx, cy - r - 8)          # north
        cr.line_to(cx - 5, cy - r + 2)
        cr.line_to(cx + 5, cy - r + 2)
        cr.close_path()
        cr.fill()
        kx, ky = cx + self.knob[0] * r, cy - self.knob[1] * r
        cr.set_source_rgba(0.21, 0.52, 0.89, 0.95)
        cr.arc(kx, ky, 16, 0, 2 * math.pi)
        cr.fill()


class LocationWindow(Adw.Window):
    def __init__(self, iid: str, name: str, app: Optional[Gtk.Application] = None):
        super().__init__(title="Location — {}".format(name), default_width=1000, default_height=680)
        if app:
            self.set_application(app)
        self.iid = iid
        self.state = self._read() or {}
        self.updating = False           # refresh() is setting the widgets: not the user
        self.follow = True
        self.route = []                 # points added on the map, before Start
        self.last_search = 0.0
        self.last_stick = 0.0
        self.pending_stick = None
        self.monitor = None
        self.places_monitor = None

        self.toasts = Adw.ToastOverlay()
        self.switch = Gtk.Switch(valign=Gtk.Align.CENTER, tooltip_text="Virtual location on or off")
        self.switch.connect("notify::active", self.on_switch)
        header = Adw.HeaderBar()
        header.pack_start(self.switch)
        # the panel beside the map, over it in a narrow window (a tiled one, often)
        split = Adw.OverlaySplitView(sidebar_position=Gtk.PackType.END, content=self._map_area(),
                                     sidebar=self._side_panel(), min_sidebar_width=320, max_sidebar_width=380)
        panel = Gtk.ToggleButton(icon_name="sidebar-show-right-symbolic", tooltip_text="Show the panel")
        panel.bind_property("active", split, "show-sidebar",
                            GObject.BindingFlags.SYNC_CREATE | GObject.BindingFlags.BIDIRECTIONAL)
        header.pack_end(panel)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        narrow.add_setter(split, "collapsed", True)
        self.add_breakpoint(narrow)
        self.toasts.set_child(split)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(header)
        self.set_content(view)
        self.set_size_request(360, 360)
        self._watch()
        self._places_rows()
        self.connect("close-request", lambda *_: self._unwatch() or False)
        self.refresh(center=True)

    # -- the map ------------------------------------------------------------------------------

    def _map_area(self) -> Gtk.Widget:
        if Shumate is None:
            return Adw.StatusPage(icon_name="mark-location-symbolic", title="No map",
                                  description="The map needs libshumate (setup.sh installs it). Meanwhile, "
                                              "type a latitude and longitude in the search box.",
                                  hexpand=True)
        self.simple = Shumate.SimpleMap(hexpand=True, vexpand=True)
        registry = Shumate.MapSourceRegistry.new_with_defaults()
        self.simple.set_map_source(registry.get_by_id(Shumate.MAP_SOURCE_OSM_MAPNIK))
        self.viewport = self.simple.get_viewport()
        self.map = self.simple.get_map()
        self.path = Shumate.PathLayer.new(self.viewport)
        self.path.set_stroke_color(self._rgba(0.21, 0.52, 0.89, 0.8))
        self.path.set_stroke_width(4)
        self.simple.add_overlay_layer(self.path)
        self.markers = Shumate.MarkerLayer.new(self.viewport)
        self.simple.add_overlay_layer(self.markers)
        self.marker = Shumate.Marker()
        self.marker.set_child(self._dot())
        self.marker.set_visible(False)
        self.markers.add_marker(self.marker)
        self.points = []                # the route's markers
        self.place_markers = []         # the saved places' markers
        self.pressed_at = None          # where the button went down: a drag is no click
        click = Gtk.GestureClick()
        click.connect("pressed", lambda _g, _n, x, y: setattr(self, "pressed_at", (x, y)))
        click.connect("released", self.on_map_click)
        self.map.add_controller(click)
        self.follow_btn = follow = Gtk.ToggleButton(icon_name="mark-location-symbolic", active=True,
                                                    halign=Gtk.Align.END, valign=Gtk.Align.END, margin_end=12,
                                                    margin_bottom=56, tooltip_text="Keep the device in view")
        follow.add_css_class("osd")
        follow.add_css_class("circular")
        follow.connect("toggled", lambda b: self._set_follow(b.get_active()))
        overlay = Gtk.Overlay(child=self.simple)
        overlay.add_overlay(follow)
        return overlay

    @staticmethod
    def _rgba(r: float, g: float, b: float, a: float) -> Gdk.RGBA:
        c = Gdk.RGBA()
        c.red, c.green, c.blue, c.alpha = r, g, b, a
        return c

    @staticmethod
    def _dot(small: bool = False) -> Gtk.Widget:
        size = 12 if small else 20
        area = Gtk.DrawingArea(content_width=size, content_height=size)

        def draw(_a, cr, w, h):
            cr.arc(w / 2, h / 2, w / 2 - 1, 0, 2 * math.pi)
            cr.set_source_rgba(1, 1, 1, 1)
            cr.fill_preserve()
            cr.arc(w / 2, h / 2, w / 2 - (2 if small else 4), 0, 2 * math.pi)
            cr.set_source_rgba(0.21, 0.52, 0.89, 1) if not small else cr.set_source_rgba(0.93, 0.42, 0.31, 1)
            cr.fill()
        area.set_draw_func(draw)
        return area

    def _set_follow(self, on: bool) -> None:
        self.follow = on
        if on:
            self.refresh(center=True)

    def on_map_click(self, gesture, n: int, x: float, y: float) -> None:
        """The menu for the place clicked; dragging the map round opens nothing."""
        down, self.pressed_at = self.pressed_at, None
        if n != 1 or down is None or math.hypot(x - down[0], y - down[1]) > CLICK_SLOP_PX:
            return
        lat, lon = self.viewport.widget_coords_to_location(self.map, x, y)
        point = (max(-90.0, min(90.0, lat)), geo.wrap_lon(lon))
        pop = Gtk.Popover(has_arrow=True)
        pop.set_parent(self.map)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        if "lat" in self.state:         # how far from the device, and how long at the speed set
            away = Gtk.Label(label=loc.estimate_text(
                geo.distance(self.state["lat"], self.state["lon"], *point),
                float(self.state.get("speed", geo.SPEEDS["walk"]))), margin_bottom=4)
            away.add_css_class("dim-label")
            away.add_css_class("caption")
            box.append(away)
        for text, cb in (("Jump here", lambda: self.jump(point)), ("Go here", lambda: self.go([point])),
                         ("Add to route", lambda: self.add_point(point)),
                         ("Save this place…", lambda: self.save_place(point))):
            b = Gtk.Button(label=text)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, cb=cb: (pop.popdown(), cb()))
            box.append(b)
        pop.set_child(box)
        pop.connect("closed", lambda p: GLib.idle_add(lambda: (p.unparent(), False)[1]))
        pop.popup()

    # -- the side panel -----------------------------------------------------------------------

    def _side_panel(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=12, margin_bottom=12,
                      margin_start=12, margin_end=12)

        self.search = Gtk.SearchEntry(placeholder_text="Search a place, or LAT, LON")
        self.search.connect("activate", self.on_search)
        self.results = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, visible=False)
        self.results.add_css_class("boxed-list")
        note = Gtk.Label(label="Searches go to OpenStreetMap", xalign=0, wrap=True)
        note.add_css_class("dim-label")
        note.add_css_class("caption")
        sbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for w in (self.search, note, self.results):
            sbox.append(w)
        box.append(sbox)

        where = Adw.PreferencesGroup(title="Where")
        self.findme_btn = Gtk.Button(child=Adw.ButtonContent(icon_name="find-location-symbolic",
                                                             label="Use my location"),
                                     valign=Gtk.Align.CENTER, tooltip_text="Put the device in your town")
        self.findme_btn.add_css_class("flat")
        self.findme_btn.connect("clicked", self.on_findme)
        where.set_header_suffix(self.findme_btn)
        self.pos_row = Adw.ActionRow(title="Position", subtitle="Not set", subtitle_selectable=True)
        self.star_btn = Gtk.Button(icon_name="non-starred-symbolic", valign=Gtk.Align.CENTER,
                                   tooltip_text="Save this place")
        self.star_btn.add_css_class("flat")
        self.star_btn.connect("clicked", lambda *_: self.save_place((self.state["lat"], self.state["lon"])))
        self.pos_row.add_suffix(self.star_btn)
        self.move_row = Adw.ActionRow(title="Moving", subtitle="Standing")
        self.stop_btn = Gtk.Button(icon_name="media-playback-stop-symbolic", valign=Gtk.Align.CENTER,
                                   tooltip_text="Stop here")
        self.stop_btn.add_css_class("flat")
        self.stop_btn.connect("clicked", lambda *_: self.send("stop"))
        self.move_row.add_suffix(self.stop_btn)
        where.add(self.pos_row)
        where.add(self.move_row)
        how_found = Gtk.Label(label="Use my location finds the town your internet connection is in "
                                    "(it asks ipinfo.io)", xalign=0, wrap=True, margin_top=6)
        how_found.add_css_class("dim-label")
        how_found.add_css_class("caption")
        where.add(how_found)
        box.append(where)

        saved = Adw.PreferencesGroup(title="Saved places")
        self.places_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.places_list.add_css_class("boxed-list")
        self.places_empty = Gtk.Label(label="Star a place to keep it: by Position, in a search result, or "
                                            "from the map's menu", xalign=0, wrap=True)
        self.places_empty.add_css_class("dim-label")
        self.places_empty.add_css_class("caption")
        pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for w in (saved, self.places_list, self.places_empty):
            pbox.append(w)
        box.append(pbox)

        how = Adw.PreferencesGroup(title="Movement")
        self.preset_row = Adw.ComboRow(title="Speed", model=Gtk.StringList.new([t for _k, t in PRESETS]))
        self.preset_row.connect("notify::selected", self.on_preset)
        self.custom_row = Adw.SpinRow.new_with_range(geo.MIN_SPEED * 3.6, geo.MAX_SPEED * 3.6, 1)
        self.custom_row.set_title("Custom speed")
        self.custom_row.set_subtitle("km/h")
        self.custom_row.set_digits(1)
        self.custom_row.connect("notify::value", self.on_custom)
        self.natural_row = Adw.SwitchRow(title="Natural movement",
                                         subtitle="Speed, heading and GPS wander a little, as a person's do")
        self.natural_row.connect("notify::active", self.on_natural)
        for row in (self.preset_row, self.custom_row, self.natural_row):
            how.add(row)
        box.append(how)

        self.route_group = route = Adw.PreferencesGroup(title="Route", description=ROUTE_HINT)
        self.end_row = Adw.ComboRow(title="At the end", model=Gtk.StringList.new([t for _k, t in END_MODES]))
        route.add(self.end_row)
        self.route_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.route_list.add_css_class("boxed-list")
        buttons = Gtk.Box(spacing=6, homogeneous=True, margin_top=6)
        self.start_btn = Gtk.Button(label="Start")
        self.start_btn.add_css_class("suggested-action")
        self.start_btn.connect("clicked", self.on_start)
        self.pause_btn = Gtk.Button(label="Pause")
        self.pause_btn.connect("clicked", self.on_pause)
        clear = Gtk.Button(label="Clear")
        clear.connect("clicked", lambda *_: self.clear_route())
        for b in (self.start_btn, self.pause_btn, clear):
            buttons.append(b)
        rbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        rbox.append(route)
        rbox.append(self.route_list)
        rbox.append(buttons)
        box.append(rbox)

        stick = Adw.PreferencesGroup(title="Joystick", description="Or a Walk control's keys in the game")
        stick.add(Joystick(self.on_stick))
        box.append(stick)
        return Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER)

    # -- following the session ----------------------------------------------------------------

    def _watch(self) -> None:
        f = Gio.File.new_for_path(loc.state_path(self.iid))
        try:
            self.monitor = f.monitor_file(Gio.FileMonitorFlags.WATCH_MOVES, None)
        except GLib.Error:
            return
        self.monitor.connect("changed", lambda *_: self.on_changed())
        try:                            # places saved from the command line or another device's window
            os.makedirs(os.path.dirname(loc.places_path()), exist_ok=True)
            self.places_monitor = Gio.File.new_for_path(loc.places_path()).monitor_file(
                Gio.FileMonitorFlags.WATCH_MOVES, None)
            self.places_monitor.connect("changed", lambda *_: self._places_rows())
        except (GLib.Error, OSError):
            pass

    def _unwatch(self) -> None:
        for mon in (self.monitor, self.places_monitor):
            if mon:
                mon.cancel()
        self.monitor = self.places_monitor = None

    def _read(self) -> Optional[dict]:
        """What the session says it is doing; with no session (the device stopped), where the
        device was left, so the map still opens there."""
        state = loc.read_state(self.iid)
        if state is None:
            saved = loc.load_saved(self.iid)
            if "lat" in saved:
                state = {k: saved[k] for k in ("lat", "lon", "preset", "speed", "natural") if k in saved}
                state["on"] = False
        return state

    def on_changed(self) -> None:
        state = self._read()
        if state is not None:
            self.state = state
            self.refresh()

    def refresh(self, center: bool = False) -> None:
        s = self.state
        on = bool(s.get("on"))
        self.updating = True
        try:
            self.switch.set_active(on)
            keys = [k for k, _t in PRESETS]
            preset = s.get("preset", "walk")
            self.preset_row.set_selected(keys.index(preset) if preset in keys else 0)
            self.custom_row.set_value(float(s.get("speed", geo.SPEEDS["walk"])) * 3.6)
            self.custom_row.set_visible(preset == "custom")
            self.natural_row.set_active(s.get("natural", True) is not False)
        finally:
            self.updating = False
        home = None if "lat" in s else loc.home_place()
        if "lat" in s:
            self.pos_row.set_subtitle("{:.6f}, {:.6f}".format(s["lat"], s["lon"])
                                      + ("" if on else " (off)"))
        else:                           # it has been nowhere: at the home place once switched on
            self.pos_row.set_subtitle("Not set · starts at {}".format(home["name"]) if home else "Not set")
        moving = on and s.get("moving")
        if not on:
            self.move_row.set_subtitle("Off")
        elif moving:
            text = "{} · heading {:.0f}°".format(kmh(float(s.get("now", 0))), float(s.get("heading", 0)))
            if s.get("paused"):
                text += " · paused"
            if "left" in s:             # the route's end, or this pass's when it goes round
                text += "\n{} left{}".format(loc.estimate_text(float(s["left"]), float(s.get("speed", 1.4))),
                                             "" if s.get("mode", "once") == "once" else " in this pass")
            self.move_row.set_subtitle(text)
        else:
            self.move_row.set_subtitle("Standing · ±{:g} m".format(s.get("accuracy", 0)))
        self.stop_btn.set_sensitive(bool(moving))
        self._route_summary()
        self.star_btn.set_sensitive("lat" in s)
        going = on and bool(s.get("route"))
        self.pause_btn.set_label("Resume" if s.get("paused") else "Pause")
        self.pause_btn.set_sensitive(going)
        self._map_update(center)

    def _map_update(self, center: bool) -> None:
        if Shumate is None:
            return
        s = self.state
        has = "lat" in s
        self.marker.set_visible(has)
        if has:
            self.marker.set_location(s["lat"], s["lon"])
            if center or (self.follow and s.get("moving")):
                if center and self.viewport.get_zoom_level() < 10:
                    self.viewport.set_zoom_level(STREET_ZOOM)
                self.map.center_on(s["lat"], s["lon"])
        elif center:                    # nowhere yet: look at the home place, where it would start
            home = loc.home_place()
            if home:
                if self.viewport.get_zoom_level() < 10:
                    self.viewport.set_zoom_level(TOWN_ZOOM)
                self.map.center_on(home["lat"], home["lon"])
            elif self.viewport.get_zoom_level() < WORLD_ZOOM:
                self.viewport.set_zoom_level(WORLD_ZOOM)      # the continents, not a speck of them
                self.map.center_on(25.0, 0.0)
        self.path.remove_all()
        line = [(s["lat"], s["lon"])] + [tuple(p) for p in s.get("route", [])] if has and s.get("route") \
            else list(self.route)
        for lat, lon in line:
            self.path.add_node(Shumate.Coordinate.new_full(lat, lon))
        for m in self.points:
            self.markers.remove_marker(m)
        self.points = []
        for lat, lon in self.route:
            m = Shumate.Marker()
            m.set_child(self._dot(small=True))
            m.set_location(lat, lon)
            self.markers.add_marker(m)
            self.points.append(m)

    # -- telling the session ------------------------------------------------------------------

    def send(self, *words: str) -> bool:
        if loc.send(self.iid, *words):
            return True
        self.toasts.add_toast(Adw.Toast(title="The device's window isn't open"))
        return False

    def jump(self, point: tuple) -> None:
        self.send("set", loc.point_text(*point))

    def go(self, points: list, mode: str = "once") -> None:
        words = ["go"] + [loc.point_text(*p) for p in points]
        if mode != "once":
            words.append(mode)
        self.send(*words)

    def on_switch(self, sw, _p) -> None:
        if self.updating:
            return
        if not sw.get_active():
            self.send("off")
        elif "lat" in self.state or loc.home_place():
            self.send("on")             # where it was last, else at the home place
        else:
            self.toasts.add_toast(Adw.Toast(title="Pick a place first: search, click the map, or make a "
                                                  "saved place the home"))
            self.updating = True
            sw.set_active(False)
            self.updating = False

    def on_preset(self, row, _p) -> None:
        if self.updating:
            return
        key = PRESETS[row.get_selected()][0]
        self.custom_row.set_visible(key == "custom")
        self.send("speed", "{:g}".format(self.custom_row.get_value() / 3.6) if key == "custom" else key)

    def on_custom(self, row, _p) -> None:
        if not self.updating and PRESETS[self.preset_row.get_selected()][0] == "custom":
            self.send("speed", "{:g}".format(round(row.get_value() / 3.6, 2)))

    def on_natural(self, row, _p) -> None:
        if not self.updating:
            self.send("natural", "1" if row.get_active() else "0")

    def on_stick(self, east: float, north: float) -> None:
        """Sent at most every STICK_SEND_S; letting go always is."""
        self.pending_stick = (east, north)
        now = time.monotonic()
        if (east, north) == (0.0, 0.0) or now - self.last_stick >= STICK_SEND_S:
            self._send_stick()
        elif not getattr(self, "_stick_timer", None):
            self._stick_timer = GLib.timeout_add(int(STICK_SEND_S * 1000), self._send_stick)

    def _send_stick(self) -> bool:
        self._stick_timer = None
        if self.pending_stick is not None:
            self.last_stick = time.monotonic()
            self.send("stick", "{:.2f}".format(self.pending_stick[0]), "{:.2f}".format(self.pending_stick[1]))
            self.pending_stick = None
        return False

    def on_findme(self, *_a) -> None:
        """Where the PC is (whereami.py), and the device there."""
        self.findme_btn.set_sensitive(False)
        self.findme_btn.get_child().set_label("Looking…")

        def ok(lat, lon, _acc, where):
            reset()
            self.jump((lat, lon))
            self.toasts.add_toast(Adw.Toast(title="Moved to {}: click the map for the exact spot".format(
                where or "where your internet connection is"), timeout=6))
            if Shumate is not None:
                self.follow_btn.set_active(True)
                self.viewport.set_zoom_level(TOWN_ZOOM)
                self.map.center_on(lat, lon)

        def failed(message):
            reset()
            self.toasts.add_toast(Adw.Toast(title=message, timeout=8))

        def reset():
            self.findme_btn.set_sensitive(True)
            self.findme_btn.get_child().set_label("Use my location")
        find_me(ok, failed)

    # -- the route ----------------------------------------------------------------------------

    def add_point(self, point: tuple) -> None:
        self.route.append(point)
        self._route_rows()
        self._map_update(False)

    def clear_route(self) -> None:
        self.route = []
        self._route_rows()
        if self.state.get("route"):
            self.send("stop")
        self._map_update(False)

    def _route_rows(self) -> None:
        self.route_list.remove_all()
        for n, (lat, lon) in enumerate(self.route):
            row = Adw.ActionRow(title="{}. {:.5f}, {:.5f}".format(n + 1, lat, lon))
            rm = Gtk.Button(icon_name="list-remove-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Remove")
            rm.add_css_class("flat")
            rm.connect("clicked", lambda _b, n=n: (self.route.pop(n), self._route_rows(), self._map_update(False)))
            row.add_suffix(rm)
            self.route_list.append(row)
        self.route_list.set_visible(bool(self.route))
        self._route_summary()

    def _route_summary(self) -> None:
        """Under "Route": how long the points picked are from where the device is, and how long
        that takes at the speed set."""
        if not self.route:
            self.route_group.set_description(ROUTE_HINT)
            return
        s = self.state
        start = [(s["lat"], s["lon"])] if "lat" in s else []
        metres = geo.path_length(start + list(self.route))
        speed = float(s.get("speed", geo.SPEEDS["walk"]))
        self.route_group.set_description("{} point{} · {}".format(
            len(self.route), "" if len(self.route) == 1 else "s", loc.estimate_text(metres, speed)))

    def on_start(self, *_a) -> None:
        if not self.route:
            self.toasts.add_toast(Adw.Toast(title="Click the map and pick Add to route"))
            return
        self.go(self.route, END_MODES[self.end_row.get_selected()][0])

    def on_pause(self, *_a) -> None:
        self.send("resume" if self.state.get("paused") else "pause")

    # -- saved places -------------------------------------------------------------------------

    def _place_buttons(self, row: Adw.ActionRow, point: tuple) -> None:
        for text, tip, cb in (("Jump", "Put the device there now", lambda: self.jump(point)),
                              ("Go", "Travel there at the speed set", lambda: self.go([point]))):
            b = Gtk.Button(label=text, valign=Gtk.Align.CENTER, tooltip_text=tip)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, cb=cb: cb())
            row.add_suffix(b)

    def save_place(self, point: tuple, suggested: str = "") -> None:
        """Ask for the place's name, and keep it (location.add_place)."""
        entry = Gtk.Entry(text=suggested[:loc.PLACE_NAME_MAX], activates_default=True,
                          placeholder_text="Home, the gym, a raid spot…")
        dlg = Adw.AlertDialog(heading="Save this place", body="{:.6f}, {:.6f}".format(*point),
                              extra_child=entry, default_response="save", close_response="cancel")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("save", "Save")
        dlg.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)

        def answered(_d, response):
            if response != "save":
                return
            try:
                place = loc.add_place(entry.get_text(), *point)
            except (ValueError, OSError) as e:
                self.toasts.add_toast(Adw.Toast(title="Not saved: {}".format(e)))
                return
            self.toasts.add_toast(Adw.Toast(title="Saved \u201c{}\u201d".format(place["name"])))
            self._places_rows()
        dlg.connect("response", answered)
        dlg.present(self)
        entry.grab_focus()

    def _place_menu(self, name: str, is_home: bool) -> Gtk.Widget:
        """A saved place's ⋮: make it the home (or no longer), forget it."""
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for text, tip, cb in (
                ("No longer the home" if is_home else "Make this the home",
                 "The home is where a device starts when it has been nowhere yet",
                 lambda: self.on_home(name, not is_home)),
                ("Forget this place", None, lambda: (loc.remove_place(name), self._places_rows()))):
            b = Gtk.Button(label=text, tooltip_text=tip)
            b.add_css_class("flat")
            b.get_child().set_xalign(0)
            # after the popover has closed: the rows are made again, this menu among them
            b.connect("clicked", lambda _b, cb=cb: (pop.popdown(), GLib.idle_add(lambda: (cb(), False)[1])))
            box.append(b)
        pop.set_child(box)
        menu = Gtk.MenuButton(icon_name="view-more-symbolic", popover=pop, valign=Gtk.Align.CENTER,
                              tooltip_text="More")
        menu.add_css_class("flat")
        return menu

    def on_home(self, name: str, on: bool) -> None:
        try:
            loc.set_home(name if on else None)
        except OSError as e:
            self.toasts.add_toast(Adw.Toast(title="Not saved: {}".format(e)))
        self._places_rows()
        self.refresh(center="lat" not in self.state)

    def _places_rows(self) -> None:
        places = loc.load_places()
        self.places_list.remove_all()
        for p in places:
            point = (p["lat"], p["lon"])
            is_home = bool(p.get("home"))
            row = Adw.ActionRow(title=GLib.markup_escape_text(p["name"]), title_lines=1,
                                tooltip_text="{}{}\n{:.6f}, {:.6f}".format(p["name"], " (home)" if is_home else "",
                                                                          *point))
            if is_home:
                row.add_prefix(Gtk.Image(icon_name="go-home-symbolic", tooltip_text="The home place"))
            self._place_buttons(row, point)
            row.add_suffix(self._place_menu(p["name"], is_home))
            if Shumate is not None:
                row.set_activatable(True)
                row.connect("activated", lambda _r, pt=point: self._look_at(pt))
            self.places_list.append(row)
        self.places_list.set_visible(bool(places))
        self.places_empty.set_visible(not places)
        if Shumate is None:
            return
        for m in self.place_markers:
            self.markers.remove_marker(m)
        self.place_markers = []
        for p in places:
            m = Shumate.Marker()
            m.set_child(Gtk.Image(icon_name="go-home-symbolic" if p.get("home") else "starred-symbolic",
                                  pixel_size=18, tooltip_text=p["name"], css_classes=["warning"]))
            m.set_location(p["lat"], p["lon"])
            self.markers.add_marker(m)
            self.place_markers.append(m)

    # -- searching ----------------------------------------------------------------------------

    def on_search(self, entry) -> None:
        text = entry.get_text().strip()
        if not text:
            return
        try:
            point = loc.parse_point(text)
        except ValueError:
            point = None
        if point:
            self._show_results([("{:.6f}, {:.6f}".format(*point), point[0], point[1])])
            return
        if time.monotonic() - self.last_search < SEARCH_EVERY_S:
            return
        self.last_search = time.monotonic()

        def work():
            try:
                found = search_places(text)
                GLib.idle_add(lambda: (self._show_results(found), False)[1])
            except (OSError, ValueError) as e:
                GLib.idle_add(lambda: (self.toasts.add_toast(Adw.Toast(title="Search failed: {}".format(e))),
                                       False)[1])
        threading.Thread(target=work, daemon=True, name="place-search").start()

    def _show_results(self, found: list) -> None:
        self.results.remove_all()
        if not found:
            self.toasts.add_toast(Adw.Toast(title="Nothing found"))
        for name, lat, lon in found:
            row = Adw.ActionRow(title=GLib.markup_escape_text(name), title_lines=2)
            self._place_buttons(row, (lat, lon))
            star = Gtk.Button(icon_name="non-starred-symbolic", valign=Gtk.Align.CENTER,
                              tooltip_text="Save this place")
            star.add_css_class("flat")
            star.connect("clicked", lambda _b, p=(lat, lon), n=name: self.save_place(p, n.split(",")[0]))
            row.add_suffix(star)
            if Shumate is not None:
                row.set_activatable(True)
                row.connect("activated", lambda _r, p=(lat, lon): self._look_at(p))
            self.results.append(row)
        self.results.set_visible(bool(found))
        if found:
            self._look_at(found[0][1:])

    def _look_at(self, point: tuple) -> None:
        if Shumate is None:
            return
        self.follow_btn.set_active(False)     # looking elsewhere: the device stays where it is
        if self.viewport.get_zoom_level() < 12:
            self.viewport.set_zoom_level(15)
        self.map.center_on(*point)

def open_window(iid: str, name: str, app: Optional[Gtk.Application] = None,
                closed: Optional[Callable] = None) -> LocationWindow:
    win = LocationWindow(iid, name, app)
    if closed:
        win.connect("close-request", lambda *_: closed() or False)
    win.present()
    return win
