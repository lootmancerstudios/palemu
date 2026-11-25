# SPDX-License-Identifier: GPL-3.0-or-later
"""The FPS counter: how many frames a second Android's picture gets.

A frame is a commit that brings one of Android's layers a new buffer (surfaces.py marks the
attach). The count is taken a second at a time and shown in the overlay's pill when the device's
fps_counter setting is on.

(The frame rate itself can't be capped from here: Waydroid's HWC draws on its own clock and
waits for nothing the compositor sends back, so holding back presentation feedback or buffer
releases only builds a queue. A background device is slowed through its CPU share instead.)
"""
import time
from typing import Optional

FPS_WINDOW_S = 1.0


class FpsMixin:
    """Counts Android's frames."""

    def fps_init(self) -> None:
        self.fps_count = 0
        self.fps_since = time.monotonic()
        self.fps_shown = None       # the last second's frames, once counted

    def fps_frame(self) -> None:
        """A commit brought Android's picture a new buffer."""
        self.fps_count += 1
        self._fps_roll(time.monotonic())

    def fps_tick(self, now: float) -> bool:
        """A still picture counts down to 0 too (no commits come to roll it)."""
        return self._fps_roll(now)

    def _fps_roll(self, now: float) -> bool:
        if now - self.fps_since < FPS_WINDOW_S:
            return False
        shown = round(self.fps_count / (now - self.fps_since))
        self.fps_count, self.fps_since = 0, now
        if shown == self.fps_shown and not self.cfg.recording_since:
            return False
        self.fps_shown = shown
        if self.cfg.fps_counter or self.cfg.recording_since:
            self.overlay_changed()
            return True
        return False

    def fps_due(self) -> Optional[tuple]:
        """When the counter next rolls, or the recording's clock ticks, while either is shown."""
        return (self.fps_since + FPS_WINDOW_S,) if self.cfg.fps_counter or self.cfg.recording_since else None

    def rec_status(self) -> Optional[str]:
        """"● REC 1:23" while the session records the screen."""
        since = self.cfg.recording_since
        if not since:
            return None
        secs = max(0, int(time.time() - since))
        return "● REC {}:{:02d}".format(secs // 60, secs % 60)

    def fps_status(self) -> Optional[str]:
        if not self.cfg.fps_counter or self.fps_shown is None:
            return None
        return "{} fps".format(self.fps_shown)
