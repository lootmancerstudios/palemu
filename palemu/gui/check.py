# SPDX-License-Identifier: GPL-3.0-or-later
"""Check This Computer: what `palemu doctor` finds, in a window, with what needs fixing first."""
import re
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from . import reporting  # noqa: E402
from .backend import cli_argv  # noqa: E402
from .rootcmd import pkexec  # noqa: E402
from .widgets import notice  # noqa: E402

LINE_RE = re.compile(r"^  \[(ok|!!|--)\]\s+(.*)$")
ICONS = {"!!": ("dialog-warning-symbolic", "warning"), "--": ("dialog-information-symbolic", "dim-label"),
         "ok": ("object-select-symbolic", "success")}
FIREWALL = "your firewall blocks"       # how doctor's line about it starts


def parse(text: str) -> list:
    """[(kind, text)] of doctor's lines: kind "!!", "--" or "ok". A line without a mark continues
    the one above; the summary, after an empty line, is left out."""
    found = []
    for line in text.split("\n\n")[0].splitlines():
        m = LINE_RE.match(line)
        if m:
            found.append(m.groups())
        elif found and line.strip():
            found[-1] = (found[-1][0], found[-1][1] + "\n" + line.strip())
    return found


def summary(found: list) -> tuple:
    """(heading, icon) for the top of the page."""
    n = sum(kind == "!!" for kind, _ in found)
    if not found:
        return "The check didn't finish", "dialog-error-symbolic"
    if not n:
        return "Everything Palemu needs is here", "object-select-symbolic"
    return "{} to fix".format("1 thing" if n == 1 else "{} things".format(n)), "dialog-warning-symbolic"


class CheckDialog(Adw.Dialog):
    """Runs the check when it opens. run: backend.run_cli."""

    def __init__(self, run: Callable):
        super().__init__(title="Check This Computer", content_width=560, content_height=620)
        self.run_cli = run
        self.again = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Check again")
        self.again.connect("clicked", lambda *_: self.check())
        report = Gtk.Button(label="Save Report…")
        report.connect("clicked", lambda *_: reporting.save(self))
        header = Adw.HeaderBar()
        header.pack_start(self.again)
        header.pack_end(report)
        self.view = Adw.ToolbarView()
        self.view.add_top_bar(header)
        self.set_child(self.view)
        self.check()

    def check(self) -> None:
        self.again.set_sensitive(False)
        self.view.set_content(Adw.StatusPage(title="Checking…", child=Gtk.Spinner(spinning=True)))
        self.run_cli(["doctor"], lambda _ok, out: self.show(out))

    def show(self, out: str) -> None:
        self.again.set_sensitive(True)
        found = parse("  " + out)       # run_cli strips the output
        page = Adw.PreferencesPage()
        title, icon = summary(found)
        top = Adw.PreferencesGroup()
        top.add(Gtk.Image(icon_name=icon, pixel_size=48, margin_bottom=12))
        top.add(Gtk.Label(label=title, css_classes=["title-2"]))
        page.add(top)
        for kind, heading in (("!!", "To fix"), ("--", "Good to know"), ("ok", "In order")):
            lines = [text for k, text in found if k == kind]
            if lines:
                group = Adw.PreferencesGroup(title=heading)
                for text in lines:
                    group.add(self.row(kind, text))
                page.add(group)
        if not found:
            top.add(Gtk.Label(label=out[-600:], wrap=True, selectable=True, margin_top=12))
        self.view.set_content(page)

    def row(self, kind: str, text: str) -> Adw.ActionRow:
        row = Adw.ActionRow(title=GLib.markup_escape_text(text[:1].upper() + text[1:]), title_lines=0)
        icon, style = ICONS[kind]
        row.add_prefix(Gtk.Image(icon_name=icon, css_classes=[style]))
        if kind == "!!" and text.startswith(FIREWALL):
            allow = Gtk.Button(label="Allow…", valign=Gtk.Align.CENTER, css_classes=["suggested-action"],
                               tooltip_text="Add rules that let Palemu's devices through while they run")
            allow.connect("clicked", lambda *_: self.allow())
            row.add_suffix(allow)
        return row

    def allow(self) -> None:
        def failed(why):            # not a toast: those are the main window's, behind this dialog
            notice(self, "Could not open your firewall", why)

        def done(status, out):
            if status is None:
                return              # the password prompt was cancelled
            if status:
                failed((out.strip().splitlines() or ["no reason given"])[-1])
            self.check()
        error = pkexec(cli_argv("firewall", "allow"), done)
        if error:
            failed(error)
