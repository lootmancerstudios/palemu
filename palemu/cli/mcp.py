# SPDX-License-Identifier: GPL-3.0-or-later
"""`palemu mcp`: the MCP server (palemu/mcp), for an AI agent's client to run."""
import sys

from .common import daemon, die


def cmd_mcp(o) -> None:
    from ..mcp.device import Devices
    from ..mcp.protocol import Server
    from ..mcp.tools import INSTRUCTIONS, build
    allowed = None
    if o.devices:
        d = daemon()
        try:
            allowed = {d.resolve(r.strip()) for r in o.devices.split(",") if r.strip()}
        except Exception as e:  # noqa: BLE001
            die(e)
    # stdout carries the protocol alone: anything else printing there (the start and boot
    # helpers' progress lines) goes to stderr, the client's log
    protocol_out, sys.stdout = sys.stdout, sys.stderr
    Server(build(Devices(allowed), read_only=o.read_only), INSTRUCTIONS).serve(out=protocol_out)
