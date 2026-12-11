# SPDX-License-Identifier: GPL-3.0-or-later
"""The voice typing worker: records the microphone while asked to, and turns it into text.

A process of its own (python -m palemu.voice.worker), started by a device window's session the
first time its mic button is pressed: a crash in the native library can't take the window down,
and it goes away by itself after IDLE_S without use.

It talks in JSON lines. In: {"start": {"model": name, "mic": source or null}}, {"stop": true},
{"cancel": true}. Out: {"level": 0..1} several times a second and {"partial": text} now and
then while recording (the clip so far, transcribed again), then {"final": text} after stop ("" when nothing was said), {"cancelled":
true}, or {"error": message}. The sound is kept in memory only, and only until it's transcribed.
"""
import json
import logging
import os
import select
import subprocess
import sys
import threading
import time
from typing import Optional

from . import audio, pack
from .engine import Engine, EngineError

log = logging.getLogger("palemu.voice")

IDLE_S = 180                    # without a press for this long, the worker exits (the model's memory goes)
PREVIEW_S = 1.0                 # at most this often, the clip so far is transcribed for the pill
MAX_S = 60                      # sound kept per press: the model reads up to ~80 s at once
MAX_BYTES = MAX_S * audio.RATE * 2
READ = 1600                     # bytes read from the recorder at a time: 50 ms
LEVEL_EVERY_S = 1 / 15          # the voice's level, for the window's pill, at most this often


class Worker:
    def __init__(self, out=None, engine_factory=Engine):
        self.out = out or sys.stdout
        self.out_lock = threading.Lock()
        self.engine_factory = engine_factory
        self.engine = None
        self.engine_lock = threading.Lock()     # one transcription at a time
        self.recorder = None
        self.sound = bytearray()
        self.sound_lock = threading.Lock()
        self.reader = None
        self.previewer = None
        self.recording = threading.Event()

    # -- the commands --------------------------------------------------------------------------

    def handle(self, line: str) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if isinstance(msg.get("start"), dict):
            self.start(msg["start"].get("model"), msg["start"].get("mic"))
        elif msg.get("stop"):
            self.stop()
        elif msg.get("cancel"):
            self.cancel()

    def start(self, model: str, mic: Optional[str]) -> None:
        if self.recording.is_set():
            return
        try:
            self._load(model)
        except EngineError as e:
            self.emit(error=str(e))
            return
        cmd = audio.recorder_command(mic if isinstance(mic, str) else None)
        if cmd is None:
            self.emit(error="no recorder: install parec (pulseaudio-utils) or pw-record")
            return
        with self.sound_lock:
            self.sound = bytearray()
        try:
            self.recorder = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                             stderr=subprocess.DEVNULL)
        except OSError as e:
            self.emit(error="can't record: {}".format(e))
            return
        self.recording.set()
        self.reader = threading.Thread(target=self._read, args=(self.recorder,), daemon=True, name="voice-read")
        self.reader.start()
        self.previewer = threading.Thread(target=self._preview, daemon=True, name="voice-preview")
        self.previewer.start()

    def stop(self) -> None:
        if not self._end_recording():
            return
        pcm = audio.speech(audio.to_float(self._take()))
        if pcm is None:
            self.emit(final="")
            return
        try:
            with self.engine_lock:
                text = self.engine.transcribe(pcm)
        except EngineError as e:
            self.emit(error=str(e))
            return
        self.emit(final=text)

    def cancel(self) -> None:
        if self._end_recording():
            self._take()
            self.emit(cancelled=True)

    def close(self) -> None:
        self._end_recording()
        if self.engine:
            self.engine.close()

    # -- the work ------------------------------------------------------------------------------

    def _load(self, model: str) -> None:
        name = model if model in pack.MODELS else pack.DEFAULT_MODEL
        if not pack.installed(name):
            raise EngineError("voice typing isn't set up")
        path = pack.model_path(name)
        if self.engine and self.engine.model == path:
            return
        with self.engine_lock:
            if self.engine:
                self.engine.close()
                self.engine = None
            self.engine = self.engine_factory(pack.native_dir(), path)

    def _read(self, proc: subprocess.Popen) -> None:
        told = 0.0
        while True:
            chunk = proc.stdout.read1(READ) if hasattr(proc.stdout, "read1") else proc.stdout.read(READ)
            if not chunk:
                return
            with self.sound_lock:
                if len(self.sound) < MAX_BYTES:
                    self.sound += chunk[:MAX_BYTES - len(self.sound)]
            now = time.monotonic()
            if now - told >= LEVEL_EVERY_S and self.recording.is_set():
                told = now
                self.emit(level=audio.level(chunk))

    def _preview(self) -> None:
        """While recording, transcribe the clip so far for the pill, no more often than PREVIEW_S."""
        shown = ""
        while self.recording.wait(0) and not self._stopped_within(PREVIEW_S):
            with self.sound_lock:
                raw = bytes(self.sound)
            pcm = audio.speech(audio.to_float(raw))
            if pcm is None or not self.engine_lock.acquire(blocking=False):
                continue
            try:
                text = self.engine.transcribe(pcm)
            except EngineError:
                text = shown
            finally:
                self.engine_lock.release()
            if text != shown and self.recording.is_set():
                shown = text
                self.emit(partial=text)

    def _stopped_within(self, seconds: float) -> bool:
        """Wait up to seconds; True when recording ended meanwhile."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if not self.recording.is_set():
                return True
            time.sleep(0.05)
        return not self.recording.is_set()

    def _end_recording(self) -> bool:
        """Stop the recorder and collect the last of its sound; False when nothing was recording."""
        if not self.recording.is_set():
            return False
        self.recording.clear()
        proc, self.recorder = self.recorder, None
        if proc:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        if self.reader:
            self.reader.join(timeout=2)
        if proc and proc.stdout:
            proc.stdout.close()
        if self.previewer:
            self.previewer.join(timeout=5)
        return True

    def _take(self) -> bytes:
        with self.sound_lock:
            raw, self.sound = bytes(self.sound), bytearray()
        return raw

    def emit(self, **msg) -> None:
        with self.out_lock:
            try:
                self.out.write(json.dumps(msg) + "\n")
                self.out.flush()
            except (OSError, ValueError):
                pass


def main() -> int:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    worker = Worker()
    last, pending = time.monotonic(), b""
    try:
        while True:
            # read the descriptor itself: a buffered readline would leave a second line unseen by select
            ready, _, _ = select.select([0], [], [], 5)
            if ready:
                data = os.read(0, 4096)
                if not data:
                    return 0                    # the session went away
                pending += data
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    worker.handle(line.decode("utf-8", "replace"))
                last = time.monotonic()
            elif not worker.recording.is_set() and time.monotonic() - last > IDLE_S:
                return 0
    finally:
        worker.close()


if __name__ == "__main__":
    sys.exit(main())
