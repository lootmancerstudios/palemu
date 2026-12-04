# SPDX-License-Identifier: GPL-3.0-or-later
"""Pick an APK for the instance window's Install APK button.

Run by the instance session; prints the chosen path on stdout, nothing if cancelled.
"""
import sys

import gi
from typing import Callable, Optional

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

from .widgets import run_prompt  # noqa: E402


def apk_dialog(title: str) -> Gtk.FileDialog:
    """File dialog showing only .apk and .xapk files (also used by the manager's Install APK…)."""
    f = Gtk.FileFilter()
    f.set_name("Android packages")
    f.add_pattern("*.apk")
    f.add_pattern("*.xapk")
    filters = Gio.ListStore.new(Gtk.FileFilter)
    filters.append(f)
    return Gtk.FileDialog(title=title, filters=filters)


def ask(o, answer: Callable[[str], None]) -> None:
    def picked(dialog, res):
        try:
            path = dialog.open_finish(res).get_path() or ""
        except GLib.Error:
            path = ""                  # cancelled
        answer(path)
    apk_dialog("Install APK in “{}”".format(o.name)).open(None, None, picked)


def main(argv: Optional[list] = None) -> int:
    return run_prompt("palemu-pickapk", argv, ask, "", manager_icon=False)


if __name__ == "__main__":
    sys.exit(main())
