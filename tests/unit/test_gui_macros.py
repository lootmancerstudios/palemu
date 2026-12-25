# SPDX-License-Identifier: GPL-3.0-or-later
"""The Macros window lists the macros and follows the proxy's macro-state."""
import json
import os
import tempfile
import unittest
from unittest import mock

from palemu import macrostore as ms

try:
    from palemu.gui import macros as gm
    from gi.repository import Adw, Gdk, Gtk
    # GTK 4.20 and newer start without a screen too: a widget made then crashes
    DISPLAY = Gtk.init_check() and Gdk.Display.get_default() is not None
except (ImportError, ValueError):
    gm, DISPLAY = None, False


@unittest.skipUnless(DISPLAY, "needs GTK 4, libadwaita and a display")
class MacrosWindowTest(unittest.TestCase):
    def setUp(self):
        Adw.init()
        self.run_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.run_dir.cleanup)
        env = mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.run_dir.name})
        env.start()
        self.addCleanup(env.stop)
        os.makedirs(os.path.join(self.run_dir.name, "palemu", "3"))
        self.addCleanup(lambda: [ms.delete(m.id) for m in ms.list_all()])

    def rows(self, win):
        return [(type(r).__name__, r.get_title() if isinstance(r, Adw.ActionRow) else r.get_text()) for r in win.rows]

    def test_empty_then_rows_then_naming_a_new_one(self):
        win = gm.MacrosWindow("3", "Rom #3")
        self.addCleanup(win.destroy)
        self.assertEqual(win.stack.get_visible_child_name(), "empty")
        self.assertEqual(win.record.get_label(), "Record")
        old = ms.Macro([(0, ["up", "p"])], name="Old one", created="2026-01-01T00:00:00")
        ms.save(old)
        win.on_changed()
        self.assertEqual(self.rows(win), [("ActionRow", "Old one")])
        # the proxy saved a recording: its row asks for a name
        new = ms.Macro([(0, ["up", "p"])], name="25 Nov 10:42", created="2026-11-25T10:42:00")
        ms.save(new)
        with open(os.path.join(self.run_dir.name, "palemu", "3", "macro-state"), "w") as f:
            json.dump({"recording": False, "playing": None, "saved": new.id, "app": None}, f)
        win.on_changed()
        self.assertEqual(self.rows(win), [("EntryRow", "25 Nov 10:42"), ("ActionRow", "Old one")])
        win.on_renamed(ms.load(new.id), "Daily rewards")
        self.assertEqual(ms.load(new.id).name, "Daily rewards")
        self.assertEqual(self.rows(win)[0], ("ActionRow", "Daily rewards"))

    def test_a_name_half_typed_stays_when_the_list_is_made_again(self):
        m = ms.Macro([(0, ["up", "p"])], name="25 Nov 10:42", created="1")
        ms.save(m)
        win = gm.MacrosWindow("3", "Rom #3")
        self.addCleanup(win.destroy)
        win.renaming = m.id
        win.refresh()
        win.rows[0].set_text("Daily rew")
        win.refresh()
        self.assertEqual(self.rows(win), [("EntryRow", "Daily rew")])
        win.on_renamed(m, "Daily rewards")
        win.renaming = m.id                 # named again later: from its name now
        win.refresh()
        self.assertEqual(self.rows(win), [("EntryRow", "Daily rewards")])

    def test_a_refused_change_is_told_in_the_dialog_which_stays(self):
        m = ms.Macro([(0, ["up", "p"])], name="A")
        ms.save(m)
        dlg = gm.EditDialog(m, mock.Mock())
        dlg.name.set_text("")
        with mock.patch.object(dlg, "close") as close:
            dlg._on_submit(None)
        close.assert_not_called()
        self.assertTrue(dlg.message.get_revealed())
        self.assertIn("a name is", dlg.message.get_title())

    def test_recording_shows_stop_and_the_playing_row_a_stop_button(self):
        m = ms.Macro([(0, ["up", "p"])], name="Loop", created="1")
        ms.save(m)
        with open(os.path.join(self.run_dir.name, "palemu", "3", "macro-state"), "w") as f:
            json.dump({"recording": True, "since": 0, "playing": None, "saved": None}, f)
        win = gm.MacrosWindow("3", "Rom #3")
        self.addCleanup(win.destroy)
        self.assertTrue(win.record.get_label().startswith("● Stop"))
        win.state = {"playing": m.id}
        win.refresh()
        stop = [c for c in _children(win.rows[0]) if isinstance(c, Gtk.Button)
                and c.get_icon_name() == "media-playback-stop-symbolic"]
        self.assertEqual(len(stop), 1)
        self.assertTrue(stop[0].has_css_class("destructive-action"))

    def test_describe(self):
        m = ms.Macro([(0, ["up", "p"]), (12300, ["up", "p"])], app="com.example.game", repeat=0, speed=2.0,
                     shortcut=ms.SHORTCUTS[2])
        self.assertEqual(gm.describe(m), "com.example.game · 12.3 s · until stopped · 2× speed · F3")


def _children(widget):
    out, child = [], widget.get_first_child()
    while child is not None:
        if hasattr(child, "get_icon_name"):
            out.append(child)
        out += _children(child)
        child = child.get_next_sibling()
    return out


if __name__ == "__main__":
    unittest.main()
