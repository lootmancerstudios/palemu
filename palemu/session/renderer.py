# SPDX-License-Identifier: GPL-3.0-or-later
"""The NVIDIA renderer (gpu mode nvidia): the host side of Android's Venus driver.

Android's apps draw through Venus to a virgl render server on the host, which runs as the user on
NVIDIA's proprietary driver. The session runs it in a process group of its own, restarts it when it
dies, and gives up when it keeps dying.
"""
import collections
import logging
import os
import resource
import signal
import subprocess
import time

from gi.repository import GLib

from .. import paths

log = logging.getLogger("palemu.session")

RENDERER_RESTARTS = 5       # starts within RENDERER_WINDOW seconds before it is given up
RENDERER_WINDOW = 60
START_TIMEOUT_S = 10
POLL_S = 0.05
NOFILE_WANTED = 65536       # a socket per Android client


class RendererMixin:
    """Starts, restarts and stops the renderer."""

    def start_renderer(self, host: str) -> str:
        """Run the renderer Android's Venus driver talks to: as us, in its own process group,
        restarted when it dies. Returns its socket's directory."""
        self.renderer_dir = os.path.join(paths.user_runtime_dir(self.iid), "venus")
        os.makedirs(self.renderer_dir, exist_ok=True)
        os.chmod(self.renderer_dir, 0o755)          # Android's apps connect too, as other uids
        self.renderer_host = host
        self.renderer_starts = collections.deque(maxlen=RENDERER_RESTARTS)
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)   # inherited by the renderer
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, min(NOFILE_WANTED, hard)), hard))
        self.spawn_renderer()
        return self.renderer_dir

    def _renderer_log(self) -> str:
        return os.path.join(paths.user_cache_dir(), "renderer-{}.log".format(self.iid))

    def spawn_renderer(self) -> None:
        sock = os.path.join(self.renderer_dir, "venus.sock")
        if os.path.lexists(sock):
            os.unlink(sock)
        host = self.renderer_host
        # CPU-readable buffers (screen captures: the task snapshot of every activity switch) come
        # from system memory: SurfaceFlinger rendering into NVIDIA's own LINEAR memory ends in
        # Xid 69 and Android's display restarts
        env = dict(os.environ, RENDER_SERVER_EXEC_PATH=host + "/bin/virgl_render_server",
                   LD_LIBRARY_PATH=host + "/lib", WAYDROID_NVIDIA_CPU_LINEAR="0")
        if getattr(self, "copied", ""):
            # The proxy copies each frame through the GPU (cpu_buffers), so apps can draw into
            # NVIDIA's own block-linear buffers. The renderer's pick for a desktop on another GPU,
            # LINEAR, is one NVIDIA can't render into: every app's EGL surface fails.
            env.setdefault("WAYDROID_NVIDIA_PRESENT", "block-linear")
        os.makedirs(paths.user_cache_dir(), exist_ok=True)
        log_path = self._renderer_log()
        with open(log_path, "ab") as out:
            self.renderer = subprocess.Popen(
                [host + "/bin/virgl_test_server", "--no-virgl", "--venus", "--multi-clients", "--socket-path", sock],
                env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, start_new_session=True)
        self.renderer_starts.append(time.monotonic())
        GLib.child_watch_add(GLib.PRIORITY_DEFAULT, self.renderer.pid, self.renderer_exited)
        deadline = time.monotonic() + START_TIMEOUT_S
        while not os.path.exists(sock):           # Android connects as it boots
            if self.renderer.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError("the NVIDIA renderer didn't start; see " + log_path)
            time.sleep(POLL_S)

    def renderer_exited(self, pid: int, status: int) -> None:
        if self.stopping or pid != self.renderer.pid:
            return
        starts = self.renderer_starts
        if len(starts) == starts.maxlen and time.monotonic() - starts[0] < RENDERER_WINDOW:
            log.error("the NVIDIA renderer keeps exiting; see %s", self._renderer_log())
            return
        log.warning("the NVIDIA renderer exited (status %s); restarting it", status)
        try:
            self.spawn_renderer()
        except (OSError, RuntimeError) as e:
            log.error("%s", e)

    def stop_renderer(self) -> None:
        if getattr(self, "renderer", None):
            try:
                os.killpg(self.renderer.pid, signal.SIGTERM)   # its per-client render servers too
            except ProcessLookupError:
                pass
