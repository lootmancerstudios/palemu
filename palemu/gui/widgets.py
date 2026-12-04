# SPDX-License-Identifier: GPL-3.0-or-later
"""Small pieces the GUI's windows share."""
import gi

gi.require_version("Adw", "1")
from gi.repository import Adw, GLib  # noqa: E402


def toast(overlay: Adw.ToastOverlay, text: str, timeout: int = 0) -> None:
    """Show text in a toast. A toast's title is markup, so text is escaped: a place's name or an
    error with & or < in it shows as written. timeout: seconds, 0 for libadwaita's own."""
    t = Adw.Toast(title=GLib.markup_escape_text(text))
    if timeout:
        t.set_timeout(timeout)
    overlay.add_toast(t)
