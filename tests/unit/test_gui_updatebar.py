# SPDX-License-Identifier: GPL-3.0-or-later
"""The main window's update banner: a newer Palemu out, then installed under the window, which
offers to restart into it."""
import sys
import time
import unittest
from unittest import mock

try:
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gtk
    from palemu.gui import app as guiapp, updatebar
    # GTK 4.20 and newer start without a screen too: a widget made then crashes
    DISPLAY = Gtk.init_check() and Gdk.Display.get_default() is not None
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    updatebar = None
    DISPLAY = False


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class UpdateBannerTest(unittest.TestCase):
    def window(self):
        class Win(updatebar.UpdateMixin, Adw.ApplicationWindow):
            instances = [{"state": "RUNNING"}]
            toasted = None

            def toast(self, text):
                self.toasted = text
        w = Win()
        w.update_banner()
        return w

    def installed(self, version):
        return mock.patch.object(updatebar.updates, "installed", return_value=version)

    def test_a_newer_one_out_asks_and_then_watches_for_it(self):
        w = self.window()
        with self.installed(updatebar.updates.__version__):
            w._show_update("99.0", told=False)
        self.assertTrue(w.banner.get_revealed())
        self.assertEqual(w.banner.get_title(), "Palemu 99.0 is out")
        with mock.patch.object(updatebar.updating, "confirm") as confirm:
            w.update_now()
        confirm.assert_called_once_with(w, "99.0", 1, started=w._watch_install)

    def test_once_installed_it_offers_to_restart_instead(self):
        """Not 'is out' still: this window runs the version before, which isn't the one installed."""
        w = self.window()
        with self.installed("99.0"):
            w._show_update("99.0", told=True)
        self.assertTrue(w.banner.get_revealed())
        self.assertEqual(w.banner.get_title(), "Palemu 99.0 is installed")
        self.assertEqual(w.banner.get_button_label(), "Restart Palemu")
        self.assertIn("restart Palemu", w.toasted)
        app = mock.Mock()
        w.get_application = lambda: app
        with mock.patch.object(updatebar.updating, "confirm") as confirm:
            w.update_now()
        confirm.assert_not_called()
        self.assertTrue(app.restart_after)
        app.quit.assert_called_once_with()

    def test_asked_while_offline_leaves_the_bar_as_it_was(self):
        w = self.window()
        with self.installed(updatebar.updates.__version__):
            w._show_update("99.0", told=False)
            w._show_update(None, told=True)                 # ⋮ → Check, and GitHub didn't answer
        self.assertTrue(w.banner.get_revealed())
        self.assertIn("Couldn't reach GitHub", w.toasted)

    def test_watching_stops_once_it_is_installed(self):
        w = self.window()
        with mock.patch.object(updatebar.GLib, "timeout_add_seconds", return_value=7) as timeout:
            w._watch_install()
        look = timeout.call_args.args[1]
        done = mock.patch.object(updatebar.updates, "update_finished_at", return_value=time.time() + 60)
        with self.installed(updatebar.updates.__version__), done:
            self.assertTrue(look())                     # not yet: look again
        # the new files are in, but setup is still at work: not yet either
        with self.installed("99.0"), mock.patch.object(updatebar.updates, "update_finished_at", return_value=0.0):
            self.assertTrue(look())
            w.notify("is-active")                       # nor when the window comes to the front
        self.assertNotEqual(w.banner.get_title(), "Palemu 99.0 is installed")
        with self.installed("99.0"), done:
            self.assertFalse(look())
        self.assertEqual(w.banner.get_title(), "Palemu 99.0 is installed")


@unittest.skipIf(updatebar is None, "needs GTK 4 and libadwaita")
class RestartTest(unittest.TestCase):
    def test_it_starts_again_the_way_it_was_started(self):
        execv = mock.Mock()
        guiapp.restart(execv=execv)
        execv.assert_called_once_with(sys.executable, list(sys.orig_argv))


if __name__ == "__main__":
    unittest.main()
