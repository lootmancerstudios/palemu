# SPDX-License-Identifier: GPL-3.0-or-later
"""Help for a device Google hasn't certified: its number, and the page to register it on."""
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from ..client import UNCERTIFIED_URL  # noqa: E402

BODY = ("If Google says “{}” isn't Play Protect certified, or the Play Store won't sign in, register this number "
        "on Google's page, signed in with the account the device uses. It can take a few minutes to count; "
        "then restart the device.")
NONE_YET = ("“{}” has no Google number yet. Start it, wait a minute or two after Android is up, and open this "
            "again.")


def show(parent: Gtk.Widget, name: str, gsf_id: str) -> None:
    if not gsf_id:
        dlg = Adw.AlertDialog(heading="Google Registration", body=NONE_YET.format(name))
        dlg.add_response("close", "Close")
        return dlg.present(parent)
    dlg = Adw.AlertDialog(heading="Google Registration", body=BODY.format(name))
    dlg.set_extra_child(Gtk.Label(label=gsf_id, selectable=True, css_classes=["title-3", "numeric"]))
    dlg.add_response("close", "Close")
    dlg.add_response("open", "Copy and Open Page")
    dlg.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)
    dlg.set_default_response("open")
    dlg.set_close_response("close")

    def chosen(_d, what):
        if what == "open":
            parent.get_clipboard().set(gsf_id)
            Gtk.UriLauncher.new(UNCERTIFIED_URL).launch(parent.get_root(), None, None, None)
    dlg.connect("response", chosen)
    dlg.present(parent)
