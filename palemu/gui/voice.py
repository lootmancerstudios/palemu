# SPDX-License-Identifier: GPL-3.0-or-later
"""The Voice typing window: download the speech model, choose a microphone, try it out.

Opened from the main window's menu, and from a device's mic button while voice typing isn't set
up (settings.py). The download runs on a thread of its own and can be cancelled; what was fetched
so far is kept, so the next try resumes it."""
import threading
from typing import Callable, Optional

from gi.repository import Adw, Gdk, GLib, Gtk

from .. import fetch
from ..voice import audio, config, pack
from ..voice.client import WorkerClient
from .rows import chosen, combo, select, switch
from .widgets import confirm, toast

MB = 1000 * 1000
LOOK_ROWS = (("capsule", "Capsule"), ("orb", "Orb"), ("glow", "Edge glow"))
PREVIEW_W, PREVIEW_H = 320, 200          # the look's preview: the bottom of a phone's picture
PREVIEW_STATE = {"kind": "listening", "extra": "Release to type · drag off or Esc to cancel",
                 "text": "count me in, rally at the north gate", "level": 0.65, "held": 4.0, "phase": 1.0,
                 "levels": tuple(abs(((i * 37) % 23) / 23 - 0.5) * 1.6 for i in range(28))}
# (model, title, subtitle)
MODEL_ROWS = (("medium", "Accurate", "Moonshine Medium · {} MB · English"),
              ("small", "Fast", "Moonshine Small · {} MB · English · for older PCs"))
ABOUT = ("Hold the mic button on a device window's toolbar and speak. When you let go, what you said is "
         "typed into the device. Speech is turned into text on this PC: nothing you say leaves it, and "
         "nothing is kept.")


def _model_size(name: str) -> int:
    return round(pack.MODELS[name][2] / MB)


class VoiceWindow(Adw.Window):
    def __init__(self, app: Optional[Gtk.Application] = None):
        super().__init__(title="Voice typing", default_width=480, default_height=620)
        if app:
            self.set_application(app)
        self.cancel = None
        self.tester = None
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.toasts = Adw.ToastOverlay(child=self.stack)
        view = Adw.ToolbarView(content=self.toasts)
        view.add_top_bar(Adw.HeaderBar())
        self.set_content(view)
        self.stack.add_named(self._page(self._setup_groups()), "setup")
        self.stack.add_named(self._page(self._progress_groups()), "progress")
        self.settings_box = None
        self.connect("close-request", lambda *_: self._closing() or False)
        self.show_page()

    def show_page(self) -> None:
        """Settings once a model is there, else the setup page."""
        cfg = config.load()
        if pack.installed(cfg["model"]) or any(pack.installed(n) for n in pack.MODELS):
            if not pack.installed(cfg["model"]):
                config.save(model=next(n for n in pack.MODELS if pack.installed(n)))
            if self.stack.get_child_by_name("settings"):
                self.stack.remove(self.stack.get_child_by_name("settings"))
            self.stack.add_named(self._page(self._settings_groups()), "settings")
            self.stack.set_visible_child_name("settings")
        else:
            self.stack.set_visible_child_name("setup")

    # -- pages ----------------------------------------------------------------------------------

    @staticmethod
    def _page(groups: list) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=18, margin_bottom=18,
                      margin_start=12, margin_end=12)
        for g in groups:
            box.append(g)
        return Gtk.ScrolledWindow(vexpand=True, child=Adw.Clamp(child=box))

    def _setup_groups(self) -> list:
        about = Gtk.Label(label=ABOUT, wrap=True, xalign=0, css_classes=["dim-label"])
        models = Adw.PreferencesGroup(title="Speech model", description="A one-time download, kept apart "
                                      "from Palemu so updates don't download it again.")
        self.setup_choice = {}
        first = None
        for name, title, sub in MODEL_ROWS:
            check = Gtk.CheckButton(group=first, active=name == pack.DEFAULT_MODEL)
            first = first or check
            row = Adw.ActionRow(title=title, subtitle=sub.format(_model_size(name)), activatable_widget=check)
            row.add_prefix(check)
            if name == pack.DEFAULT_MODEL:
                row.add_suffix(Gtk.Label(label="Recommended", css_classes=["dim-label"]))
            models.add(row)
            self.setup_choice[name] = check
        go = Gtk.Button(label="Download", halign=Gtk.Align.CENTER, css_classes=["suggested-action", "pill"])
        go.connect("clicked", lambda *_: self.download(next(n for n, c in self.setup_choice.items()
                                                            if c.get_active())))
        return [about, models, go]

    def _progress_groups(self) -> list:
        self.progress_title = Gtk.Label(css_classes=["title-4"], xalign=0)
        self.bar = Gtk.ProgressBar(show_text=True)
        stop = Gtk.Button(label="Cancel", halign=Gtk.Align.END)
        stop.connect("clicked", lambda *_: self.cancel and self.cancel.set())
        note = Gtk.Label(label="Checked against its checksum before it's used.", wrap=True, xalign=0,
                         css_classes=["dim-label"])
        return [self.progress_title, self.bar, note, stop]

    def _settings_groups(self) -> list:
        cfg = config.load()
        main = Adw.PreferencesGroup()
        on = switch("Voice typing", "Hold the mic button on a device's toolbar and speak", cfg["on"])
        on.connect("notify::active", lambda r, *_: config.save(on=r.get_active()))
        main.add(on)
        typing = Adw.PreferencesGroup()
        typing.add(self._mic_row(cfg))
        for key, title, sub in (("enter", "Press Enter after typing", "Sends a chat message straight away"),
                                ("sync", "Type on devices in input sync", "Devices following this one get "
                                 "the same text")):
            row = switch(title, sub, cfg[key])
            row.connect("notify::active", lambda r, *_, key=key: config.save(**{key: r.get_active()}))
            typing.add(row)
        return [main, self._look_group(cfg), typing, self._model_group(cfg), self._test_group(),
                self._remove_group()]

    def _look_group(self, cfg: dict) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="Look", description="How the screen shows that it's listening, "
                                     "on every device")
        row = combo("Look", list(LOOK_ROWS), value=cfg["look"])
        picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN, height_request=PREVIEW_H, margin_top=12)
        picture.set_paintable(look_preview(cfg["look"]))

        def picked(r, *_):
            look = chosen(r, list(LOOK_ROWS))
            config.save(look=look)
            picture.set_paintable(look_preview(look))
        row.connect("notify::selected", picked)
        group.add(row)
        group.add(picture)
        return group

    def _mic_row(self, cfg: dict) -> Adw.ComboRow:
        options = [(None, "Default")] + audio.microphones()
        if cfg["mic"] and cfg["mic"] not in [n for n, _ in options]:
            options.append((cfg["mic"], cfg["mic"]))         # unplugged now: still the choice
        row = combo("Microphone", options, value=cfg["mic"])
        row.connect("notify::selected", lambda r, *_: config.save(mic=chosen(r, options)))
        return row

    def _model_group(self, cfg: dict) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="Speech model")
        options = [(n, "{} — {} MB{}".format(t, _model_size(n), "" if pack.installed(n) else ", to download"))
                   for n, t, _s in MODEL_ROWS]
        row = combo("Model", options, value=cfg["model"])

        def picked(r, *_):
            name = chosen(r, options)
            if pack.installed(name):
                config.save(model=name)
            else:
                select(r, options, config.load()["model"])
                self.download(name)
        row.connect("notify::selected", picked)
        group.add(row)
        return group

    def _test_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup(title="Try it")
        self.test_row = Adw.ActionRow(title="Hold the button and say something", subtitle=" ")
        hold = Gtk.Button(icon_name="audio-input-microphone-symbolic", valign=Gtk.Align.CENTER,
                          tooltip_text="Hold and speak", css_classes=["circular"])
        press = Gtk.GestureClick()
        press.connect("pressed", lambda *_: self._test(True))
        press.connect("released", lambda *_: self._test(False))
        press.connect("cancel", lambda *_: self._test(False))
        hold.add_controller(press)
        self.test_row.add_suffix(hold)
        group.add(self.test_row)
        return group

    def _remove_group(self) -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        row = Adw.ActionRow(title="Remove the download",
                            subtitle="Frees {} MB. The mic button opens this window until you download "
                                     "a model again.".format(round(pack.used_bytes() / MB)))
        button = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Remove",
                            css_classes=["flat"])
        button.connect("clicked", lambda *_: confirm(self, "Remove voice typing's download?",
                                                    "You can download it again any time.", "Remove",
                                                    self._remove))
        row.add_suffix(button)
        group.add(row)
        return group

    # -- doing --------------------------------------------------------------------------------

    def download(self, name: str) -> None:
        if self.cancel:
            return
        self.cancel = threading.Event()
        self.progress_title.set_label("Downloading Moonshine {}".format(name.capitalize()))
        self.bar.set_fraction(0)
        self.bar.set_text("Starting…")
        self.stack.set_visible_child_name("progress")
        threading.Thread(target=self._fetch, args=(name, self.cancel), daemon=True, name="voice-download").start()

    def _fetch(self, name: str, cancel: threading.Event) -> None:
        def progress(done, total):
            GLib.idle_add(self._progress, done, total)
        try:
            pack.install(name, progress, cancel)
            GLib.idle_add(self._fetched, name, None)
        except fetch.Cancelled:
            GLib.idle_add(self._fetched, name, "")
        except (fetch.FetchError, OSError) as e:
            GLib.idle_add(self._fetched, name, str(e))

    def _progress(self, done: int, total: int) -> bool:
        if total:
            self.bar.set_fraction(min(done / total, 1))
            self.bar.set_text("{} of {} MB".format(round(done / MB), round(total / MB)))
        return False

    def _fetched(self, name: str, error: Optional[str]) -> bool:
        self.cancel = None
        if error is None:
            config.save(model=name, on=True)
            toast(self.toasts, "Voice typing is ready", 3)
        elif error:
            toast(self.toasts, "Couldn't download it: " + error)
        self.show_page()
        return False

    def _remove(self) -> None:
        self._stop_tester()
        pack.remove()
        self.show_page()

    def _test(self, pressed: bool) -> None:
        if pressed:
            self.tester = self.tester or WorkerClient(lambda m: GLib.idle_add(self._heard, m))
            self.test_row.set_subtitle("Listening…")
            self.tester.start()
        elif self.tester:
            self.tester.stop()

    def _heard(self, msg: dict) -> bool:
        if "partial" in msg:
            self.test_row.set_subtitle(msg["partial"] or "Listening…")
        elif "final" in msg:
            self.test_row.set_subtitle(msg["final"] or "Didn't catch that. Is the right microphone chosen?")
        elif "error" in msg:
            self.test_row.set_subtitle(str(msg["error"]))
        return False

    def _stop_tester(self) -> None:
        if self.tester:
            self.tester.close()
            self.tester = None

    def _closing(self) -> None:
        if self.cancel:
            self.cancel.set()
        self._stop_tester()


def look_preview(look: str) -> Gdk.Texture:
    """The look as it shows while listening, over a game-like background (session/voice_draw.py)."""
    import cairo
    from ..session import voice_draw as vd
    data, pw, ph, stride = vd.render(look, PREVIEW_W, PREVIEW_H, 2, PREVIEW_STATE)
    band = cairo.ImageSurface.create_for_data(bytearray(data), cairo.FORMAT_ARGB32, pw, ph, stride)
    out = cairo.ImageSurface(cairo.FORMAT_ARGB32, pw, ph)
    cr = cairo.Context(out)
    sky = cairo.LinearGradient(0, 0, 0, ph)
    sky.add_color_stop_rgb(0, 0.11, 0.23, 0.27)
    sky.add_color_stop_rgb(1, 0.04, 0.07, 0.09)
    cr.set_source(sky)
    cr.paint()
    cr.set_source_surface(band, 0, 0)
    cr.paint()
    out.flush()
    return Gdk.MemoryTexture.new(pw, ph, Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
                                 GLib.Bytes.new(bytes(out.get_data())), out.get_stride())


def open_voice_window(app: Gtk.Application, windows: dict, key=("voice", ""),
                      closed: Callable[[], None] = None) -> None:
    """The one Voice typing window of app: raised if open, else made and kept in windows[key]."""
    win = windows.get(key)
    if win:
        win.present()
        return
    win = VoiceWindow(app)
    windows[key] = win

    def gone(*_):
        windows.pop(key, None)
        if closed:
            closed()
        return False
    win.connect("close-request", gone)
    win.present()
