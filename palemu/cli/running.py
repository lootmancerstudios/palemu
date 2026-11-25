# SPDX-License-Identifier: GPL-3.0-or-later
"""Commands on running devices: start, show, stop, wait, status, the firewall, the session."""
import os
import sys

from ..client import DaemonError, stop_session
from .common import (ACTIVE, FIREWALL_HINT, daemon, die, ensure_running, show_full_ui, stop_stock,
                     wait_booted)

SHOW_TIMEOUT_S = 60         # for a running Android to answer
BOOTING_TIMEOUT_S = 180     # for one just started (10-20 s, a first boot a few minutes)


def cmd_start(o) -> None:
    d = daemon()
    info = d.get(o.id)
    if info["state"] in ACTIVE:
        if o.background:
            print("#{} is already running.".format(o.id))
            return
        if info["state"] == "FROZEN":
            d.unfreeze(o.id)
        show_full_ui(o.id)
        return
    print("Starting #{}...".format(o.id))
    ensure_running(d, o.id, background=o.background)
    if not o.background:
        show_full_ui(o.id, timeout=o.timeout)
    print("#{} is running (IP {}).".format(o.id, info["ip"]))
    blocked = d.info()
    if blocked.get("firewall") and blocked.get("firewall_consent") == "ask":
        print("Your firewall blocks devices' network ({}).\n{}".format(blocked["firewall"].replace("\n", "; "),
                                                                    FIREWALL_HINT))
    if o.wait:
        wait_booted(d, o.id, o.timeout)


def cmd_show(o) -> None:
    d = daemon()
    started = ensure_running(d, o.id)
    # already running may still mean booting (10-20 s): wait for it, as a hung one still errors
    show_full_ui(o.id, timeout=BOOTING_TIMEOUT_S if started else SHOW_TIMEOUT_S)


def cmd_stop(o) -> None:
    d = daemon()
    ids = [i["id"] for i in d.list() if i["state"] != "STOPPED"] if o.all else o.ids
    if not ids:
        if not o.all:
            die("give an instance id or --all")
        return
    for iid in ids:
        try:
            was_running = d.get(iid)["state"] != "STOPPED"
        except DaemonError as e:
            die(e)
        if iid == "0":
            stop_stock()
        had_session = stop_session(iid)
        try:
            if was_running:
                d.stop(iid)
        except DaemonError as e:
            die(e)
        print("Stopped #{}.".format(iid) if was_running or had_session else "#{} wasn't running.".format(iid))


def cmd_wait(o) -> None:
    wait_booted(daemon(), o.id, o.timeout)


def cmd_status(o) -> None:
    d = daemon()
    if not o.id:
        for k, v in d.info().items():
            print("{:14} {}".format(k, v))
        return
    info = d.get(o.id)
    for k in sorted(info):
        print("{:26} {}".format(k, info[k]))


def cmd_firewall(o) -> None:
    d = daemon()
    if o.answer:
        if os.geteuid() != 0:
            die("changing your firewall needs root: sudo palemu firewall " + o.answer)
        try:
            d.set_host_firewall(o.answer)
        except DaemonError as e:
            die(e)
    info = d.info()
    consent = info.get("firewall_consent", "ask")
    print("Adding rules for devices to your firewall: " +
          {"allow": "allowed", "deny": "denied", "ask": "not decided yet"}[consent])
    if info.get("firewall"):
        print("Your firewall blocks devices' network:\n  " + info["firewall"].replace("\n", "\n  "))
        if consent != "allow":
            print(FIREWALL_HINT)
    else:
        print("Nothing in your firewall blocks devices' network (checked whenever devices start).")


def cmd_session(o) -> None:
    from ..session.main import main
    sys.exit(main(o.id, background=o.background))


def cmd_gui(o) -> None:
    from ..gui.app import main
    sys.exit(main())
