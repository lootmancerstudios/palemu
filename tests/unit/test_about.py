# SPDX-License-Identifier: GPL-3.0-or-later
"""The About dialog's What's new page comes from CHANGELOG.md."""
import os
import unittest

try:
    from palemu.gui import about
except (ImportError, ValueError):     # no GTK 4 / libadwaita typelibs (CI)
    about = None

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@unittest.skipIf(about is None, "needs GTK 4 and libadwaita")
class ReleaseNotesTest(unittest.TestCase):
    CHANGELOG = ("# Changelog\n\n## 1.1\n\n**New**\n- One `thing`, and a line\n  that wraps\n- Two <b>\n\n"
                 "Plain text.\n\n## 1.0\n\n- Old\n")

    def test_the_version_section_in_dialog_markup(self):
        self.assertEqual(about.release_notes(self.CHANGELOG, "1.1"),
                         "<p>New</p><ul><li>One <code>thing</code>, and a line that wraps</li>"
                         "<li>Two &lt;b&gt;</li></ul><p>Plain text.</p>")

    def test_only_that_version(self):
        self.assertEqual(about.release_notes(self.CHANGELOG, "1.0"), "<ul><li>Old</li></ul>")
        self.assertEqual(about.release_notes(self.CHANGELOG, "2.0"), "")

    def test_the_current_version_has_notes(self):
        from palemu import __version__
        with open(os.path.join(ROOT, "CHANGELOG.md")) as f:
            self.assertTrue(about.release_notes(f.read(), __version__))


if __name__ == "__main__":
    unittest.main()
