# SPDX-License-Identifier: GPL-3.0-or-later
"""The microphone's sound for voice typing: what records it, and finding the speech in it.

Moonshine makes up words from silence (a held button with nothing said gave "You", or another
script entirely), so a clip with no frame loud enough to be speech is never transcribed, and the
quiet before and after the speech is cut off."""
import array
import json
import math
import shutil
import subprocess
import sys
from typing import Optional

RATE = 16000                    # samples a second: what the model takes
FRAME = RATE // 50              # 20 ms: the unit loudness is measured in
SPEECH_RMS = 0.012              # about -38 dBFS: a frame this loud is speech, not a quiet room
EDGE_RMS = 0.004                # about -48 dBFS: quieter frames at the ends are cut
PAD_FRAMES = 15                 # 300 ms kept either side of the speech, for soft first and last sounds


def recorder_command(mic: Optional[str]) -> Optional[list]:
    """What records 16 kHz mono 16-bit sound from mic (None: the default microphone) to stdout:
    parec, which PipeWire answers as well, else pw-record; None without either."""
    if shutil.which("parec"):
        return ["parec", "--format=s16le", "--rate={}".format(RATE), "--channels=1", "--raw",
                "--latency-msec=20", "--client-name=Palemu voice typing"] + (["--device=" + mic] if mic else [])
    if shutil.which("pw-record"):
        return ["pw-record", "--format", "s16", "--rate", str(RATE), "--channels", "1", "--raw"] + \
            (["--target", mic] if mic else []) + ["-"]
    return None


def microphones(run=subprocess.run) -> list:
    """[(source name, description)] of the sound server's inputs, its speakers' monitors left out."""
    try:
        out = run(["pactl", "-f", "json", "list", "sources"], capture_output=True, text=True, timeout=5,
                  check=False).stdout
        sources = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    mics = []
    for s in sources if isinstance(sources, list) else []:
        name = s.get("name") if isinstance(s, dict) else None
        if not isinstance(name, str) or name.endswith(".monitor") or \
                (s.get("properties") or {}).get("device.class") == "monitor":
            continue
        mics.append((name, str(s.get("description") or name)))
    return mics


LEVEL_FLOOR_DB = -55            # a quiet room: level 0
LEVEL_RANGE_DB = 40             # up to -15 dBFS, a close, loud voice: level 1


def level(raw: bytes) -> float:
    """How loud raw 16-bit sound is, 0..1 on a decibel scale: for the window's waveform."""
    pcm = array.array("h")
    pcm.frombytes(raw[:len(raw) - len(raw) % 2])
    if not pcm:
        return 0.0
    if sys.byteorder == "big":
        pcm.byteswap()
    rms = (sum(s * s for s in pcm) / len(pcm)) ** 0.5 / 32768
    db = 20 * math.log10(rms) if rms > 0 else LEVEL_FLOOR_DB
    return round(min(1.0, max(0.0, (db - LEVEL_FLOOR_DB) / LEVEL_RANGE_DB)), 2)


def to_float(raw: bytes) -> array.array:
    """16-bit little-endian samples as floats in -1..1."""
    pcm = array.array("h")
    pcm.frombytes(raw[:len(raw) - len(raw) % 2])
    if sys.byteorder == "big":
        pcm.byteswap()
    return array.array("f", (s / 32768.0 for s in pcm))


def speech(pcm: array.array) -> Optional[array.array]:
    """The part of pcm with speech in it, or None when nothing in it is loud enough."""
    levels = [_rms(pcm, i) for i in range(0, len(pcm), FRAME)]
    if not levels or max(levels) < SPEECH_RMS:
        return None
    loud = [i for i, level in enumerate(levels) if level >= EDGE_RMS]
    first = max(loud[0] - PAD_FRAMES, 0)
    last = min(loud[-1] + PAD_FRAMES + 1, len(levels))
    return pcm[first * FRAME:last * FRAME]


def _rms(pcm: array.array, start: int) -> float:
    frame = pcm[start:start + FRAME]
    return (sum(s * s for s in frame) / len(frame)) ** 0.5 if frame else 0.0
