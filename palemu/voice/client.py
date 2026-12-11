# SPDX-License-Identifier: GPL-3.0-or-later
"""Talking to the voice typing worker (worker.py) from a device window's session or the GUI.

The worker is started on the first press and started again after it has gone away (idle, or a
crash). Its messages come to on_message on a thread of this module's: callers hand them on to
their own main loop."""
import json
import logging
import subprocess
import threading
from typing import Callable, Optional

from .. import paths
from . import config

log = logging.getLogger("palemu.voice")


class WorkerClient:
    def __init__(self, on_message: Callable[[dict], None], popen=subprocess.Popen):
        self.on_message = on_message
        self.popen = popen
        self.proc = None
        self.lock = threading.Lock()

    def start(self, cfg: Optional[dict] = None) -> None:
        """Begin recording, with the user's choices (config.load() unless given)."""
        cfg = cfg or config.load()
        self._send({"start": {"model": cfg["model"], "mic": cfg["mic"]}})

    def stop(self) -> None:
        self._send({"stop": True}, start=False)

    def cancel(self) -> None:
        self._send({"cancel": True}, start=False)

    def close(self) -> None:
        with self.lock:
            proc, self.proc = self.proc, None
        if proc:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _send(self, msg: dict, start: bool = True) -> None:
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                if not start:
                    return              # nothing to stop: the worker went away meanwhile
                if not self._spawn():
                    return
            try:
                self.proc.stdin.write((json.dumps(msg) + "\n").encode())
                self.proc.stdin.flush()
            except OSError as e:
                log.warning("voice typing worker: %s", e)
                self.proc = None
                self.on_message({"error": "voice typing stopped unexpectedly"})

    def _spawn(self) -> bool:
        try:
            self.proc = self.popen(paths.python_module("palemu.voice.worker"), env=paths.module_env(),
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL,       # the library's load chatter; errors come as JSON
                                   start_new_session=True)
        except OSError as e:
            self.on_message({"error": "can't start voice typing: {}".format(e)})
            return False
        threading.Thread(target=self._read, args=(self.proc,), daemon=True, name="voice-client").start()
        return True

    def _read(self, proc) -> None:
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                self.on_message(msg)
