# SPDX-License-Identifier: GPL-3.0-or-later
"""The GUI's shared pieces: flat icon buttons, the question before deleting, and the runner of the
session's small dialog programs, whose stdout the session reads."""
import contextlib
import io
import unittest
from unittest import mock

try:
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk
    from palemu.gui import confirm, firewall, pickapk, widgets
    # GTK 4.20 and newer start without a screen too: a widget made then crashes
    DISPLAY = Gtk.init_check() and Gdk.Display.get_default() is not None
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    widgets, DISPLAY = None, False


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class FlatButtonTest(unittest.TestCase):
    def test_flat_centred_and_calls_back_without_arguments(self):
        clicked = []
        b = widgets.flat_button("user-trash-symbolic", "Delete", lambda: clicked.append(1))
        self.assertEqual((b.get_icon_name(), b.get_tooltip_text()), ("user-trash-symbolic", "Delete"))
        self.assertTrue(b.has_css_class("flat"))
        self.assertEqual(b.get_valign(), Gtk.Align.CENTER)
        b.emit("clicked")
        self.assertEqual(clicked, [1])

    def test_a_property_given_wins(self):
        b = widgets.flat_button("list-add-symbolic", "Add", valign=Gtk.Align.FILL)
        self.assertEqual(b.get_valign(), Gtk.Align.FILL)
        b.emit("clicked")               # nothing connected: nothing happens


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class ConfirmTest(unittest.TestCase):
    def test_cancel_is_the_default_and_only_the_verb_acts(self):
        made = []
        yes = mock.Mock()
        with mock.patch.object(Adw.AlertDialog, "present", lambda dlg, _parent: made.append(dlg)):
            widgets.confirm(None, "Delete “x”?", "It can't be brought back.", "Delete", yes)
        dlg = made[0]
        self.assertEqual(dlg.get_default_response(), "cancel")
        self.assertEqual(dlg.get_response_label("yes"), "Delete")
        self.assertEqual(dlg.get_response_appearance("yes"), Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.emit("response", "cancel")
        yes.assert_not_called()
        dlg.emit("response", "yes")
        yes.assert_called_once_with()


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class RunPromptTest(unittest.TestCase):
    def run_program(self, module, argv, answer):
        """module.main(argv), its dialog answering at once; answer None: the app ends unanswered."""
        seen = {}

        class App(Adw.Application):     # the program's app, to end it unanswered
            def __init__(self, **kw):
                super().__init__(**kw)
                seen["app"] = self

        def ask(o, done):
            seen["o"] = o
            GLib.idle_add(lambda: (done(answer) if answer is not None else seen["app"].quit(), False)[1])
        out = io.StringIO()
        with mock.patch.object(module, "ask", ask), mock.patch.object(widgets.Adw, "Application", App), \
                contextlib.redirect_stdout(out):
            code = module.main(argv)
        self.assertEqual(seen["app"].get_flags(), Gio.ApplicationFlags.NON_UNIQUE)
        self.assertEqual(seen["app"].get_application_id(), widgets.APP_ID)
        return code, out.getvalue(), seen["o"]

    def test_each_program_prints_its_answer(self):
        code, out, o = self.run_program(confirm, ["--name", "Rom #3"], "stop")
        self.assertEqual((code, out, o.name), (0, "stop\n", "Rom #3"))
        code, out, o = self.run_program(firewall, ["--blocked", "inet filter"], "allow")
        self.assertEqual((code, out, o.name, o.blocked), (0, "allow\n", "this instance", "inet filter"))
        self.assertEqual(self.run_program(pickapk, [], "/tmp/game.apk")[1], "/tmp/game.apk\n")

    def test_no_answer_prints_the_default(self):
        for module, default in ((confirm, "cancel"), (firewall, "later"), (pickapk, "")):
            with self.subTest(module.__name__):
                self.assertEqual(self.run_program(module, [], None)[1], default + "\n")


if __name__ == "__main__":
    unittest.main()
