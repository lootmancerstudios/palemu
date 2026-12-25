# SPDX-License-Identifier: GPL-3.0-or-later
"""Small pieces the GUI's windows share."""
import argparse
import sys
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk, Pango  # noqa: E402

# The manager's app id (app.py). The session's small dialogs use it too, so they get its icon
APP_ID = "com.palemu.Palemu"
TOAST_CHARS = 50            # a toast's own title is one line, cut off at about this
TOAST_WRAP_CHARS = 30
READ_CHARS_S = 15           # how fast a longer one is read
SLOW_MS = 2000              # a dialog's answer takes longer than this: it says so


def toast(overlay: Adw.ToastOverlay, text: str, timeout: int = 0) -> Adw.Toast:
    """Show text in a toast. A toast's title is markup, so text is escaped: a place's name or an
    error with & or < in it shows as written. A long one wraps, and stays long enough to be read.
    timeout: seconds, 0 for libadwaita's own."""
    t = Adw.Toast(title=GLib.markup_escape_text(text))
    if len(text) > TOAST_CHARS:
        # as wide as a narrow window has room for: a toast is as high as its text at that width
        t.set_custom_title(Gtk.Label(label=text, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, xalign=0,
                                     max_width_chars=TOAST_WRAP_CHARS, css_classes=["heading"]))
        timeout = max(timeout, len(text) // READ_CHARS_S)
    if timeout:
        t.set_timeout(timeout)
    overlay.add_toast(t)
    return t


def flat_button(icon: str, tooltip: str, on_click: Optional[Callable[[], None]] = None, **props) -> Gtk.Button:
    """An icon button without a frame, centred in its row; on_click() when it's clicked. Leave
    on_click out to connect it some other way (Dialog._on). props: more of the button's properties."""
    kw = {"icon_name": icon, "tooltip_text": tooltip, "valign": Gtk.Align.CENTER}
    kw.update(props)
    b = Gtk.Button(**kw)
    b.add_css_class("flat")
    if on_click:
        b.connect("clicked", lambda *_: on_click())
    return b


def confirm(parent: Gtk.Widget, heading: str, body: str, verb: str, on_yes: Callable[[], None],
            extra: Gtk.Widget = None) -> None:
    """Ask before something that can't be undone; Cancel is the default."""
    dlg = Adw.AlertDialog(heading=heading, body=body)
    if extra:
        dlg.set_extra_child(extra)
    dlg.add_response("cancel", "Cancel")
    dlg.add_response("yes", verb)
    dlg.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE)
    dlg.set_default_response("cancel")
    dlg.connect("response", lambda _d, resp: resp == "yes" and on_yes())
    dlg.present(parent)


def notice(parent: Gtk.Widget, heading: str, body: str, on_close: Callable[[], None] = None) -> None:
    dlg = Adw.AlertDialog(heading=heading, body=body)
    dlg.add_response("close", "Close")
    if on_close:
        dlg.connect("response", lambda *_: on_close())
    dlg.present(parent)


class Dialog(Adw.Dialog):
    """A dialog with Cancel and a submit button, whose signal handlers go when it closes. It stays
    until what was filled in is taken (_hand_over, answer): what is refused can be put right."""

    waiting = gone = False      # for an answer; closed

    def _on(self, obj, signal, handler) -> None:
        """obj.connect, undone when the dialog closes. Handlers on our widgets hold self: a cycle
        through GTK that Python's gc can't see, so a closed dialog (megabytes of widgets) would
        never be freed. A weak self (listrows.InstanceRow) isn't enough here: handlers hold other
        widgets of the dialog too (a property's remove button, its row)."""
        self.__dict__.setdefault("_handlers", []).append((obj, obj.connect(signal, handler)))

    def _disconnect(self) -> bool:
        for obj, handler in self.__dict__.pop("_handlers", []):
            obj.disconnect(handler)
        return False

    def _frame(self, title: str, submit_label: str, content: Gtk.Widget) -> None:
        """Cancel and the submit button (which calls self._on_submit) above content."""
        self.set_title(title)
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(False)
        header.set_show_start_title_buttons(False)
        self.cancel = Gtk.Button(label="Cancel")
        self._on(self.cancel, "clicked", lambda *_: self.close())
        header.pack_start(self.cancel)
        self.submit = Gtk.Button(label=submit_label)
        # added, not css_classes=: that would drop the text-button class GTK gives a label's padding
        self.submit.add_css_class("suggested-action")
        self._on(self.submit, "clicked", self._on_submit)
        header.pack_end(self.submit)
        view.add_top_bar(header)
        self.message = Adw.Banner(use_markup=False)
        view.add_top_bar(self.message)
        self.form = content
        view.set_content(content)
        self.set_child(view)
        self.connect("closed", Dialog._closed)

    def _closed(self) -> None:
        self.gone = True
        GLib.idle_add(self._disconnect)

    def _say(self, text: str) -> None:
        """A line above what is filled in; "" takes it away."""
        if text:
            self.message.set_title(text)
        self.message.set_revealed(bool(text))

    def _wait(self, on: bool) -> None:
        self.waiting = on
        self.form.set_sensitive(not on)
        self.submit.set_sensitive(not on)
        self.cancel.set_label("Close" if on else "Cancel")

    def _hand_over(self, send: Callable[[], None]) -> None:
        """send() passes on what was filled in; the dialog waits for its answer()."""
        self._say("")
        self._wait(True)

        def slow():
            if self.waiting and not self.gone:
                self._say("Still at work. You can close this window: it goes on without it")
            return False
        GLib.timeout_add(SLOW_MS, slow)
        send()

    def answer(self, error: str = "") -> bool:
        """What became of it: closes the dialog, or shows the error over what was filled in. False
        if the dialog is closed already, and the error still has to be told."""
        if self.gone:
            return False
        self._wait(False)
        if error:
            self._say(error)
        else:
            self.gone = True
            self.close()
        return True


def run_prompt(prog: str, argv: Optional[list], ask: Callable, default: str, options=(),
               manager_icon: bool = True) -> int:
    """main() of one of the device session's small dialog programs (confirm.py, firewall.py,
    pickapk.py; session/prompts.py runs them). Takes --name and the program's own options (pairs of
    add_argument's args and keywords), then ask(options, answer) shows the dialog, which calls
    answer(text) once. Prints that text on stdout, or default if the program ends without one.

    It runs as the manager's app (NON_UNIQUE, so it never talks to a running manager).
    manager_icon: also take the manager's prgname. A dialog shown without a parent has no
    application, and the prgname is its app id, which gives it the manager's icon in the dock."""
    p = argparse.ArgumentParser(prog=prog)
    p.add_argument("--name", default="this instance")
    for args, kw in options:
        p.add_argument(*args, **kw)
    o = p.parse_args(argv)
    answer = [default]
    if manager_icon:
        GLib.set_prgname(APP_ID)
    app = Adw.Application(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)

    def activate(app):
        app.hold()

        def answered(text):
            answer[0] = text
            app.quit()
        ask(o, answered)

    app.connect("activate", activate)
    app.run(sys.argv[:1])
    print(answer[0], flush=True)
    return 0

