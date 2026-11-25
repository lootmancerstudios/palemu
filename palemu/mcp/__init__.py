# SPDX-License-Identifier: GPL-3.0-or-later
"""`palemu mcp`: a Model Context Protocol server, so an AI agent can see and use the devices.

protocol: JSON-RPC over stdio, MCP's handshake and tool calls. tools: what the agent may do, its
argument checks and who may be touched. device: the work, on the daemon, the windows' control
sockets and adb.
"""
