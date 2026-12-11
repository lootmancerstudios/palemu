# SPDX-License-Identifier: GPL-3.0-or-later
"""The toolbar's settings app forgets a settings window once it's closed, however it closes; the
settings window keeps a device that matches the display as one."""
import unittest
from unittest import mock

try:
    from gi.repository import Gdk, Gtk
    from palemu.gui import adwcompat, dialogs, settings
    # GTK 4.20 and newer start without a screen too: a widget made then crashes
    DISPLAY = Gtk.init_check() and Gdk.Display.get_default() is not None
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    settings = None
    DISPLAY = False


@unittest.skipIf(settings is None, "needs GTK 4 and libadwaita")
class PresentAloneTest(unittest.TestCase):
    def present(self, minor):
        dlg = mock.Mock()
        with mock.patch.object(adwcompat.Adw, "get_major_version", return_value=1), \
                mock.patch.object(adwcompat.Adw, "get_minor_version", return_value=minor):
            adwcompat.present_alone(dlg)
        dlg.present.assert_called_once_with(None)
        return dlg

    def test_window_destroy_emits_closed_before_libadwaita_1_7(self):
        dlg = self.present(5)
        signal, on_destroy = dlg.get_root.return_value.connect.call_args.args
        self.assertEqual(signal, "destroy")
        dlg.emit.assert_not_called()
        on_destroy(None)
        dlg.emit.assert_called_once_with("closed")

    def test_libadwaita_1_7_emits_closed_itself(self):
        dlg = self.present(7)
        dlg.get_root.return_value.connect.assert_not_called()


@unittest.skipIf(settings is None, "needs GTK 4 and libadwaita")
class ToastTest(unittest.TestCase):
    def test_a_name_with_markup_characters_shows_as_written(self):
        from palemu.gui import widgets
        overlay = mock.Mock()
        widgets.toast(overlay, "Saved \u201cTom & Jerry's <place>\u201d", 8)
        t = overlay.add_toast.call_args.args[0]
        self.assertEqual(t.get_title(), "Saved \u201cTom &amp; Jerry&apos;s &lt;place&gt;\u201d")
        self.assertEqual(t.get_timeout(), 8)


@unittest.skipIf(settings is None, "needs GTK 4 and libadwaita")
class SettingsAppWindowsTest(unittest.TestCase):
    """One window per device and action: fetched once, raised after, forgotten once closed."""

    def setUp(self):
        self.app = settings.SettingsApp()
        self.app.backend = mock.Mock()

    def test_the_toolbar_actions_are_all_there(self):
        self.assertEqual(set(self.app.actions), {"open", "restart", "macros", "location", "voice"})

    def test_command_line_option_picks_the_action(self):
        for given, action in (((), "open"), (("macros",), "macros"), (("location", "restart"), "restart")):
            with self.subTest(given=given):
                cmd = mock.Mock()
                cmd.get_options_dict.return_value.contains.side_effect = lambda name: name in given
                cmd.get_arguments.return_value = ["palemu-settings", "3", "5"]
                handlers = {name: mock.Mock() for name in self.app.actions}
                with mock.patch.dict(self.app.actions, handlers):
                    self.assertEqual(self.app.do_command_line(cmd), 0)
                self.assertEqual(handlers[action].call_args_list, [mock.call("3"), mock.call("5")])

    def test_opened_once_raised_after_and_forgotten_when_closed(self):
        win = mock.Mock()
        cls = mock.Mock(return_value=win)
        with mock.patch.dict(settings.WINDOWS, {"macros": (cls, "Could not open the macros")}), \
                mock.patch.object(settings.GLib, "idle_add") as idle_add:
            self.app.open_window("macros", "3")
            self.app.open_window("macros", "3")             # its info still on the way: nothing more
            self.assertEqual(self.app.backend.call.call_count, 1)
            self.assertEqual(self.app.backend.call.call_args.args, ("Get", "3"))
            self.app.backend.call.call_args.kwargs["ok"]({"id": "3", "name": "Rom #3"})
            cls.assert_called_once_with("3", "Rom #3", self.app)
            self.app.open_window("macros", "3")
            self.assertEqual(win.present.call_count, 2)     # shown, then raised
            self.app.quit_if_idle()
            self.assertEqual(self.app.backend.call.call_count, 1)  # a window is open: no List
            signal, on_close = win.connect.call_args.args
            self.assertEqual(signal, "close-request")
            self.assertFalse(on_close(win))                 # the window closes
            self.assertEqual(self.app.windows, {})
            idle_add.assert_called_once()

    def test_a_device_that_cant_be_had_says_so_and_is_forgotten(self):
        with mock.patch.object(self.app, "alert") as alert:
            self.app.open_window("location", "4")
            self.app.backend.call.call_args.kwargs["fail"]("no such instance")
        alert.assert_called_once_with("Could not open the location", "no such instance")
        self.assertEqual(self.app.windows, {})


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class MatchDisplayTest(unittest.TestCase):
    INFO = {"id": "3", "name": "T", "android": "13", "width": "0", "height": "0", "dpi": "320", "state": "STOPPED"}

    def test_saved_as_0x0_with_its_dpi(self):
        d = dialogs.InstanceDialog("edit", lambda *a: None, info=dict(self.INFO))
        self.assertEqual(d._kind(), "display")
        v = d.values()
        self.assertEqual((v["width"], v["height"], v["dpi"]), ("0", "0", "320"))
        self.assertEqual(d.width_row.get_value(), 1280)     # Custom starts from the default size

    def test_cast_to_tvs_is_off_until_switched_on(self):
        d = dialogs.InstanceDialog("edit", lambda *a: None, info=dict(self.INFO))
        self.assertEqual(d.values()["cast"], "off")
        d.cast_row.set_active(True)
        self.assertEqual(d.values()["cast"], "on")
        on = dialogs.InstanceDialog("edit", lambda *a: None, info=dict(self.INFO, cast="on"))
        self.assertTrue(on.cast_row.get_active())


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class AboutPageTest(unittest.TestCase):
    """The settings a device's toolbar opens end in an About page that updates Palemu."""
    INFO = MatchDisplayTest.INFO

    def dialog(self, known=None, **kw):
        with mock.patch.object(dialogs.updates, "checking", return_value=False), \
                mock.patch.object(dialogs.updates, "known", return_value=known):
            return dialogs.InstanceDialog("edit", lambda *a: None, info=dict(self.INFO), **kw)

    def test_only_with_a_count_of_running_devices(self):
        self.assertNotIn("about", self.dialog().nav_boxes)
        self.assertIn("about", self.dialog(count_running=lambda then: then(0)).nav_boxes)

    def test_a_newer_version_marks_the_page_and_asks_before_installing(self):
        d = self.dialog(known="99.0", count_running=lambda then: then(2))
        self.assertTrue(d.update_dot.get_visible())
        self.assertEqual(d.update_row.get_title(), "Palemu 99.0 is out")
        with mock.patch.object(dialogs.updating, "confirm") as confirm:
            d._update_clicked()
        confirm.assert_called_once_with(d, "99.0", 2)

    def test_opening_it_asks_for_an_answer_from_the_last_hour(self):
        """Not the day-old one the banner goes by, which may predate a release made since."""
        with mock.patch.object(dialogs.updates, "checking", return_value=True), \
                mock.patch.object(dialogs.updates, "known", return_value=None), \
                mock.patch.object(dialogs.updating, "look") as look:
            dialogs.InstanceDialog("edit", lambda *a: None, info=dict(self.INFO), count_running=lambda then: then(0))
        self.assertFalse(look.call_args.args[0])
        self.assertEqual(look.call_args.kwargs["max_age"], dialogs.updates.FRESH_S)

    def test_up_to_date_and_check_now(self):
        d = self.dialog(count_running=lambda then: then(0))
        d._show_update(dialogs.__version__, looked=True)
        self.assertFalse(d.update_dot.get_visible())
        self.assertEqual(d.update_row.get_title(), "Palemu is up to date")
        with mock.patch.object(dialogs.updating, "look") as look:
            d._update_clicked()
        self.assertTrue(look.call_args.args[0])           # asked: GitHub, not the day's answer
        d._show_update(None, looked=True, asked=True)
        self.assertEqual(d.update_row.get_subtitle(), "Couldn't reach GitHub")


if __name__ == "__main__":
    unittest.main()
