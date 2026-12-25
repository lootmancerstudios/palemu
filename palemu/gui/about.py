# SPDX-License-Identifier: GPL-3.0-or-later
"""The About dialog: what Palemu is, what's new, who it stands on, and details for a problem report.

The release notes come from CHANGELOG.md and the modification notice from NOTICE, both installed
next to the package; the troubleshooting details (`palemu report`) are gathered while the dialog is
open, so a user can copy or save them for a report.
"""
import html
import os
import re
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from .. import HOMEPAGE, ISSUES, __version__, paths, report  # noqa: E402
from .backend import run_cli  # noqa: E402

TAGLINE = "Several Android devices on your desktop, side by side"
DETAILS = ("Palemu runs Android devices on Linux with Waydroid, each in a window of its own, with its own "
           "Google account, apps and data. Devices start from Android 13 to 17 with Google Play, draw on "
           "your GPU (NVIDIA too), and run ARM-only apps and games.")
BUILT_ON = [
    "Waydroid https://waydro.id",
    "waydroid-manager https://github.com/felipeoes/waydroid-manager",
    "libgbinder https://github.com/mer-hybris/libgbinder",
]
IMAGES = [
    "Waydroid's LineageOS builds https://waydro.id",
    "WayDroid-ATV builds https://github.com/WayDroid-ATV",
    "Minhmc2077's Android 15 builds https://huggingface.co/datasets/Minhmc2077/My_Binary_Build",
]
WHEN_SWITCHED_ON = [
    "Magisk (Root) https://github.com/topjohnwu/Magisk",
    "Houdini (ARM apps) https://github.com/supremegamers/vendor_intel_proprietary_houdini",
    "libndk_translation (ARM apps) https://github.com/supremegamers/vendor_google_proprietary_ndk_translation-prebuilt",
    "MindTheGapps (Google Play) https://github.com/s1204IT/MindTheGappsBuilder",
    "waydroid-nvidia (NVIDIA rendering) https://github.com/quinovax/waydroid-nvidia",
]


def _shipped(name: str) -> Optional[str]:
    """A file installed next to the package (CHANGELOG.md, NOTICE), or None."""
    try:
        with open(os.path.join(os.path.dirname(paths.PKG_DIR), name)) as f:
            return f.read()
    except OSError:
        return None


def release_notes(changelog: str, version: str) -> str:
    """The version's section of CHANGELOG.md in the markup the About dialog takes: paragraphs and
    bulleted lists, with **bold** headings as paragraphs and `code` as <code>."""
    m = re.search(r"^## {}\s*$(.*?)(?=^## |\Z)".format(re.escape(version)), changelog, re.M | re.S)
    if not m:
        return ""
    out, items = [], []

    def inline(text: str) -> str:
        text = html.escape(text.strip(), quote=False)
        return re.sub(r"`([^`]+)`", r"<code>\1</code>", text).replace("**", "")

    def close_list() -> None:
        if items:
            out.append("<ul>" + "".join("<li>{}</li>".format(i) for i in items) + "</ul>")
            items.clear()
    for line in m.group(1).splitlines():
        if line.startswith("- "):
            items.append(inline(line[2:]))
        elif line.startswith("  ") and items:           # a bullet's wrapped line
            items[-1] += " " + inline(line)
        elif line.strip():
            close_list()
            out.append("<p>{}</p>".format(inline(line)))
        else:
            close_list()
    close_list()
    return "".join(out)


def about_dialog() -> Adw.AboutDialog:
    dlg = Adw.AboutDialog(application_name="Palemu", application_icon="palemu", version=__version__,
                          developer_name=TAGLINE, comments=DETAILS, license_type=Gtk.License.GPL_3_0)
    if HOMEPAGE:
        dlg.set_website(HOMEPAGE)
    if ISSUES:
        dlg.set_issue_url(ISSUES)
    notes = release_notes(_shipped("CHANGELOG.md") or "", __version__)
    if notes:
        dlg.set_release_notes_version(__version__)
        dlg.set_release_notes(notes)
    dlg.add_credit_section("Built on", BUILT_ON)
    dlg.add_credit_section("Android images", IMAGES)
    dlg.add_acknowledgement_section("Inside Android, when switched on", WHEN_SWITCHED_ON)
    notice = _shipped("NOTICE")
    if notice:
        dlg.add_legal_section("Changes", None, Gtk.License.CUSTOM, notice.strip())
    if os.path.isfile(paths.GBINDER_LIB):
        dlg.add_legal_section("libgbinder", None, Gtk.License.BSD_3, None)
    dlg.set_debug_info_filename(report.REPORT_FILE)
    # in a process of its own: it checks the computer and asks the daemon, which would hold up the
    # window. The page is there once it is done; its Save button writes the file to send
    run_cli(["report", "--stdout"], lambda _ok, out: dlg.set_debug_info(out))
    return dlg
