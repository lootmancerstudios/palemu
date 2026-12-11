# SPDX-License-Identifier: GPL-3.0-or-later
"""Voice typing: hold the device window's mic button, speak, and the words are typed into Android.

Speech becomes text on this PC, with Moonshine (moonshine-ai, MIT) run by transcribe.cpp
(handy-computer, MIT): both downloaded once, on request (pack.py), never shipped with Palemu.
config.py keeps the user's choices, engine.py loads the library, worker.py records and
transcribes in a process of its own.
"""
