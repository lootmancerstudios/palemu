# SPDX-License-Identifier: GPL-3.0-or-later
"""MCP over stdio: one JSON-RPC 2.0 message a line in, one a line out.

Only what a tool server needs: initialize, ping, tools/list and tools/call. A tool that fails
answers with isError and a message, as the protocol asks, rather than a JSON-RPC error, so the
agent reads why and can try something else.
"""
import json
import sys
from typing import Callable, Optional

from .. import __version__

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS = -32700, -32600, -32601, -32602
MAX_LINE = 8 << 20


class ToolError(Exception):
    """A tool that can't do what was asked: the message goes to the agent."""


class Server:
    """Answers requests with tools: name -> (description, input schema, handler(args) -> content)."""

    def __init__(self, tools: dict, instructions: str = ""):
        self.tools = tools
        self.instructions = instructions

    def handle(self, msg) -> Optional[dict]:
        """The answer to one message, or None for a notification."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            return _error(msg.get("id") if isinstance(msg, dict) else None, INVALID_REQUEST, "not a JSON-RPC request")
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        if "id" not in msg:
            return None                         # notifications/initialized and the like
        if method == "initialize":
            asked = params.get("protocolVersion") if isinstance(params, dict) else None
            return _result(mid, {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "palemu", "version": __version__},
                "instructions": self.instructions})
        if method == "ping":
            return _result(mid, {})
        if method == "tools/list":
            return _result(mid, {"tools": [
                {"name": name, "description": desc, "inputSchema": schema}
                for name, (desc, schema, _fn) in self.tools.items()]})
        if method == "tools/call":
            if not isinstance(params, dict) or params.get("name") not in self.tools:
                return _error(mid, INVALID_PARAMS, "unknown tool {!r}".format(params.get("name")
                                                                            if isinstance(params, dict) else None))
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return _error(mid, INVALID_PARAMS, "arguments must be an object")
            return _result(mid, self.call(params["name"], args))
        return _error(mid, METHOD_NOT_FOUND, "no method " + method)

    def call(self, name: str, args: dict) -> dict:
        try:
            content = self.tools[name][2](args)
        except ToolError as e:
            return {"content": [text(str(e))], "isError": True}
        except Exception as e:  # noqa: BLE001  the agent hears of any failure, the server goes on
            return {"content": [text("{} failed: {}".format(name, e))], "isError": True}
        return {"content": content if isinstance(content, list) else [content]}

    def serve(self, inp=None, out=None, on_message: Callable = None) -> None:
        inp, out = inp or sys.stdin, out or sys.stdout
        for line in inp:
            if not line.strip():
                continue
            if len(line) > MAX_LINE:
                answer = _error(None, INVALID_REQUEST, "message too large")
            else:
                try:
                    msg = json.loads(line)
                except ValueError:
                    answer = _error(None, PARSE_ERROR, "not JSON")
                else:
                    answer = self.handle(msg)
            if answer is not None:
                out.write(json.dumps(answer, separators=(",", ":")) + "\n")
                out.flush()


def text(s: str) -> dict:
    return {"type": "text", "text": s}


def image(png_base64: str) -> dict:
    return {"type": "image", "data": png_base64, "mimeType": "image/png"}


def _result(mid, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}
