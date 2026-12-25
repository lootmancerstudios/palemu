# SPDX-License-Identifier: GPL-3.0-or-later
"""Form rows for the settings dialogs, and the choices they offer."""
import os
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gtk, Pango  # noqa: E402

from .. import catalog, gpu  # noqa: E402
from ..schema import host_memory_bytes  # noqa: E402

# Display presets: (width, height, dpi)
TABLET = [(960, 540, 160), (1280, 720, 240), (1600, 900, 240), (1920, 1080, 280), (2560, 1440, 360)]
PHONE = [(540, 960, 240), (720, 1280, 320), (720, 1600, 320), (900, 1600, 320), (1080, 1920, 440), (1440, 2560, 560)]
# Choices: [(value, label)]
ACTIONS = [("stop", "Stop the instance"), ("freeze", "Freeze (pause)"), ("none", "Keep running")]
WHEEL_ZOOM = [("ctrl", "Ctrl + wheel"), ("wheel", "Wheel alone"), ("off", "Off")]
PRESETS = [("low", "Low"), ("balanced", "Balanced"), ("high", "High"), ("custom", "Custom")]
IDLE = [("freeze", "Freeze (pause)"), ("none", "Keep running"), ("stop", "Stop the instance")]
MUTE = [("off", "Always plays"), ("background", "Silent in the background"), ("on", "Always silent")]
ARM = [("houdini", "Houdini"), ("libndk", "libndk"), ("none", "Off")]
ANDROID = [(k, catalog.label(k)) for k in catalog.shown()]
CPU_CHOICES = (1, 2, 3, 4, 6, 8)
MEMORY_CHOICES = [("1G", 1), ("1536M", 1.5), ("2G", 2), ("3G", 3), ("4G", 4), ("6G", 6), ("8G", 8), ("12G", 12),
                  ("16G", 16)]
LABEL_CHARS = 22            # where a combo's options wrap
LEAST_CHARS = 10            # and the width one that wraps keeps in a narrow window


def gpu_options(current: str) -> list:
    """Automatic, Software, then the host's GPUs ("GPU 0: NVIDIA GeForce RTX 5060 Ti"). A picked
    GPU that's gone stays listed, so saving doesn't switch it."""
    opts = [("auto", "Automatic"), ("software", "Software")] + [(g.pci, g.label) for g in gpu.gpus()]
    if current not in dict(opts):
        opts.append((current, "Missing GPU ({})".format(current)))
    return opts


def cpu_options() -> list:
    n = os.cpu_count() or 2
    return [(str(c), "{} core{}".format(c, "s" if c > 1 else "")) for c in CPU_CHOICES if c <= n]


def memory_options() -> list:
    """The memory limits the host has room for."""
    total = host_memory_bytes()
    return [(v, "{:g} GB".format(gb)) for v, gb in MEMORY_CHOICES if gb * 1024 ** 3 <= total]


def resolution_presets(kind: str) -> list:
    """[(label, width, height, dpi)] for 'phone' or 'tablet'. Windows are zoomed to fit
    the screen, so every preset is usable on any monitor."""
    presets = TABLET if kind == "tablet" else PHONE
    return [("{} × {} · {} dpi".format(w, h, d), w, h, d) for w, h, d in presets]


def classify(width: int, height: int, dpi: int) -> tuple:
    """Which form factor/preset index an existing size belongs to."""
    if not (width and height):
        return "display", 0
    for kind in ("tablet", "phone"):
        for i, (_, w, h, d) in enumerate(resolution_presets(kind)):
            if (w, h, d) == (width, height, dpi):
                return kind, i
    return "custom", 0


def with_current(options: list, value: str, fmt: Callable[[str], str]) -> list:
    """Keep an existing non-preset value selectable."""
    if value and value not in dict(options):
        return options + [(value, fmt(value))]
    return options


# -- rows -------------------------------------------------------------------------------------

def wrapping(row: Adw.ComboRow) -> Adw.ComboRow:
    """Long options wrap onto more lines, between words, instead of ending in "…". Short ones
    don't: beside a long subtitle the row would leave the value a few letters' width."""
    def bind(_f, item):
        label, text = item.get_child(), item.get_item().get_string()
        label.set_label(text)
        label.set_wrap(len(text) > LABEL_CHARS)
        label.set_width_chars(LEAST_CHARS if len(text) > LABEL_CHARS else -1)
    f = Gtk.SignalListItemFactory()
    f.connect("setup", lambda _f, item: item.set_child(
        Gtk.Label(wrap_mode=Pango.WrapMode.WORD, max_width_chars=LABEL_CHARS, xalign=0)))
    f.connect("bind", bind)
    row.set_factory(f)
    return row


def combo(title: str, options: list, subtitle: str = None, value: str = None) -> Adw.ComboRow:
    """A row choosing among [(value, label)], showing value if given."""
    row = wrapping(Adw.ComboRow(title=title))
    if subtitle:
        row.set_subtitle(subtitle)
    row.set_model(Gtk.StringList.new([label for _, label in options]))
    if value is not None:
        select(row, options, value)
    return row


def select(row: Adw.ComboRow, options: list, value: str) -> bool:
    for i, (v, _) in enumerate(options):
        if v == value:
            row.set_selected(i)
            return True
    return False


def chosen(row: Adw.ComboRow, options: list) -> str:
    return options[row.get_selected()][0]


def toggles(options: list, active: str, changed: Callable[[], None], on: Callable) -> tuple:
    """Toggle buttons for [(name, label)], returned with a function giving the active name. They are an
    Adw.ToggleGroup on libadwaita 1.7+, and linked GTK toggle buttons before that (Ubuntu 24.04 has 1.5).
    on(obj, signal, handler) connects their handlers (widgets.Dialog._on)."""
    if hasattr(Adw, "ToggleGroup"):
        group = Adw.ToggleGroup(valign=Gtk.Align.CENTER)
        for name, label in options:
            group.add(Adw.Toggle(name=name, label=label))
        group.set_active_name(active)
        on(group, "notify::active-name", lambda *_: changed())
        return group, group.get_active_name
    box = Gtk.Box(valign=Gtk.Align.CENTER, css_classes=["linked"])
    buttons = {}
    for name, label in options:
        buttons[name] = Gtk.ToggleButton(label=label, group=next(iter(buttons.values()), None))
        box.append(buttons[name])
    buttons[active].set_active(True)
    for b in buttons.values():
        on(b, "toggled", lambda b: b.get_active() and changed())
    return box, lambda: next(name for name, b in buttons.items() if b.get_active())


def spin(title: str, lo: float, hi: float, step: float, value: float, digits: int = 0,
         subtitle: str = None) -> Adw.SpinRow:
    adj = Gtk.Adjustment(lower=lo, upper=hi, step_increment=step, page_increment=step * 10, value=value)
    row = Adw.SpinRow(title=title, adjustment=adj, digits=digits)
    if subtitle:
        row.set_subtitle(subtitle)
    return row


def switch(title: str, subtitle: str, on: bool) -> Adw.SwitchRow:
    row = Adw.SwitchRow(title=title, subtitle=subtitle)
    row.set_active(on)
    return row
