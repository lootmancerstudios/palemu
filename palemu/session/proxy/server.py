# SPDX-License-Identifier: GPL-3.0-or-later
"""The proxy's process: its settings, the listening socket, the main loop, and the entry point.

The session starts one proxy per device (`python -m palemu.session.proxy`). Android's HWC connects
to the socket it listens on as if it were the compositor; each connection is passed on to the real
one (connection.py). The session writes to the proxy's stdin as things change (control lines, see
Proxy.on_event) and reads one event per line from its stdout ("ready", "error <s>", "focus 0|1",
"install <path>" and the like). The user's own programs (the command line, the device manager, other
devices' proxies) reach it on a datagram socket beside the one the HWC connects to: "control",
which only the user can write to and Android never sees (only the HWC's socket is bound into it).
"""
import argparse
import collections
import re
import gc
import os
import selectors
import signal
import socket
import sys
import threading
import time
from typing import Optional

from . import common
from .. import gbm
from ... import files, paths, syncgroup
from ...controlmap import valid_package
from ...windowcontrol import WINDOW_STATE
from .common import BACKOFF_MAX, BACKOFF_START, FAIL_LIMIT, FAIL_WINDOW, log_error, recent_lines
from .connection import Connection, status_lines
from .gamepad import Gamepads

LISTEN_BACKLOG = 16
CONTROL_READ = 4096
MAX_SIDE = 16384            # px: a "size" line past this is a mistake, not a display
ROTATIONS = (b"0", b"1", b"2", b"3")     # Surface.ROTATION_*
CONTROL_SOCKET = "control"  # beside the HWC's socket (ControlSocket)
DATAGRAM_MAX = 65536
LOCATION_RE = re.compile(rb"location( [a-z0-9.,+-]+)+")   # location.py's lines: words and numbers
LOCATION_LINE_MAX = 8000
TYPE_RE = re.compile(rb"type [A-Za-z0-9+/]+=* [01]")      # palemu type's line: base64 text, then Enter or not
VOICE_LINE_MAX = 4000             # bytes: a voice line is one pipe write (PIPE_BUF), whole or not at all


class Config:
    """One device's window settings, shared by all its connections."""

    def __init__(self, inst_id: str, name: str, width: int = 0, height: int = 0, zoom: str = "auto",
                 frame: bool = True, theme: str = "dark", close_action: str = "stop",
                 cpu_buffers: Optional[str] = None):
        self.id = inst_id
        self.name = name
        self.width = int(width or 0)
        self.height = int(height or 0)
        self.zoom = zoom
        self.frame = frame
        self.theme = theme
        self.close_action = close_action
        self.rotation = 0             # Android's display rotation (Surface.ROTATION_*), from stdin
        # Android 11's mouse isn't orientation-aware: it takes positions in the turned frame
        self.logical_pointer = False
        # the compositor can't import Android's dmabufs: show them as shm ("shared", or the render
        # node of the GPU to copy them through; buffers.py)
        self.cpu_buffers = cpu_buffers
        self.gpu = gbm.open_device(cpu_buffers) if cpu_buffers not in (None, "shared") else None
        # the compositor is a Weston of our own in an X11 window (kiosk: always "fullscreen"). The
        # X11 window manager's title bar moves and resizes it: we draw no title bar, keep the
        # toolbar, and the session takes fullscreen to X11
        self.nested = False
        self.x11_fullscreen = False   # nested: that window is fullscreen (stdin, from the session)
        self.clipboard = "focus"      # the instance's clipboard setting (instance.CLIPBOARD)
        self.wheel_zoom = "ctrl"      # what makes the wheel pinch in Android (instance.WHEEL_ZOOM)
        self.controls = "on"          # game controls from the keyboard and mouse (controls.py)
        self.app = ""                 # the package of the app in front, from Android (control lines)
        self.ime = False              # Android's on-screen keyboard is up: someone is typing
        self.sync_members = []        # the input sync group's device ids (syncgroup.py)
        self.sync_send = None         # sends a line to the group's other windows (Proxy.sync_send)
        self.fps_counter = False      # frames a second on the picture (fpscount.py)
        self.recording_since = 0      # the session is recording the screen since then (epoch s)
        # Invisible resize edges of our own (the border round the window, the grips inside the
        # picture's edges), for desktops that leave resizing to windows with their own title bar,
        # as GNOME does. Hyprland resizes windows itself, and blurs what is behind transparent
        # surfaces: there the strips would show, and leave faint trails as the window moves.
        self.resize_edges = not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        # Android 11 draws its picture on the toplevel surface, which can't move: it is centred by
        # moving the window geometry around it, and its title bar sits above it (geometry.area_origin).
        # Hyprland puts the surface at the window's top-left whatever the geometry's origin, and
        # shows nothing above it: there the picture stays at the top-left, on black, with no title
        # bar (Hyprland has none of ours on its windows anyway)
        self.centre_by_geometry = not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")


class ControlSocket:
    """The user's datagram socket into the proxy: each datagram holds whole control lines."""

    def __init__(self, proxy, path: str):
        self.proxy, self.path = proxy, path
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        old = os.umask(0o177)                 # created 0600: no moment where others could write
        try:
            self.sock.bind(path)
        finally:
            os.umask(old)
        self.sock.setblocking(False)

    def on_event(self, _fileobj, _mask) -> None:
        while True:
            try:
                data = self.sock.recv(DATAGRAM_MAX)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            self.proxy.control_lines(data.split(b"\n"), user=True)


class Proxy:
    """Accepts the HWC's connections and runs them all from one select loop."""

    def __init__(self, listen: str, upstream: str, cfg: Config, out=sys.stdout):
        self.listen_path = listen
        self.upstream_path = upstream
        self.cfg = cfg
        self.out = out
        self.out_lock = threading.Lock()    # a clipboard reader thread emits too (Clip.on_text)
        self.sel = selectors.DefaultSelector()
        self.server = None
        self.conns: list = []
        # Connections the compositor ended with a protocol error. Android restarts its HWC within
        # seconds, and each new window maps and dies again: without a limit, that repeats forever
        # and the whole desktop flickers. After FAIL_LIMIT in FAIL_WINDOW s, new connections are
        # refused for a backoff that doubles up to BACKOFF_MAX, and the session tells the user.
        self.failures = collections.deque()
        self.refuse_until = 0.0
        self.backoff = BACKOFF_START
        self.pads = Gamepads(self.sel, self._pad_input)
        cfg.sync_members = syncgroup.read()
        cfg.sync_send = self.sync_send
        self.sync_sock = None

    def emit(self, ev: str) -> None:
        try:
            with self.out_lock:
                self.out.write(ev + "\n")
                self.out.flush()
        except (OSError, ValueError):
            pass

    # -- control lines from the session -------------------------------------------------------

    def watch_control(self, fd: int) -> None:
        os.set_blocking(fd, False)
        self.control_fd, self.control_buf = fd, b""
        self.sel.register(fd, selectors.EVENT_READ, self)

    def on_event(self, _fileobj, _mask) -> None:
        """Control lines: Android's display rotation, a digit (session/main.py); "size W H", the
        device's size after a turn; nested, "fullscreen 0|1" (Config.x11_fullscreen)."""
        try:
            data = os.read(self.control_fd, CONTROL_READ)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self.sel.unregister(self.control_fd)
            return
        *lines, self.control_buf = (self.control_buf + data).split(b"\n")
        self.control_lines(lines, user=False)

    def listen_control(self) -> None:
        """Open the user's control socket (ControlSocket) beside the HWC's."""
        path = os.path.join(os.path.dirname(self.listen_path), CONTROL_SOCKET)
        self.control_socket = ControlSocket(self, path)
        self.sel.register(self.control_socket.sock, selectors.EVENT_READ, self.control_socket)

    def control_lines(self, lines: list, user: bool) -> None:
        """Lines from the session's pipe (user=False: it also carries what Android's rotation
        loop prints) or the user's control socket (user=True)."""
        changed = False
        for line in lines:
            line = line.strip()
            if not line:
                continue
            if self._session_line(line, user):
                continue
            changed = self._control_line(line) or changed
        if changed:
            self._turned()

    def _session_line(self, line: bytes, user: bool) -> bool:
        """A line for the windows' sessions rather than the proxy's settings: the app in front,
        the on-screen keyboard, the game controls. True if it was one."""
        words = line.split()
        cmd = words[0]
        if cmd == b"app" and len(words) == 2:
            app = words[1].decode("ascii", "replace")
            if valid_package(app) and app != self.cfg.app:
                self.cfg.app = app
                self._each_session("app_changed")
                self.write_window_state()
            return True
        if line in (b"ime 0", b"ime 1"):
            self.cfg.ime = line == b"ime 1"
            self._each_session("ime_changed")
            self.write_window_state()
            return True
        if cmd == b"rec" and len(words) == 2 and words[1].isdigit():
            # the session's screen recording: since when (0: none), for the window's pill
            self.cfg.recording_since = int(words[1])
            self._each_session("overlay_changed")
            return True
        if cmd == b"record" and user and len(words) == 1:
            self.emit("action record")      # palemu record <id>: the session starts or stops it
            return True
        if line in (b"fps 0", b"fps 1"):
            # the device's fps_counter setting, from the session as it changes
            self.cfg.fps_counter = line == b"fps 1"
            self._each_session("overlay_changed")
            return True
        if cmd == b"agent" and user and len(words) >= 2:
            # an AI agent's touches and keys, from `palemu mcp` (mcp/device.py): replayed like
            # the leader's in input sync
            self._each_session("agent_input", [w.decode("ascii", "replace") for w in words[1:]])
            return True
        if cmd == b"controls" and len(words) == 2 and user:
            self._each_session("controls_command", words[1].decode("ascii", "replace"))
            return True
        if cmd == b"macro" and user and len(words) >= 2:
            self._each_session("macro_command", [w.decode("ascii", "replace") for w in words[1:]])
            return True
        if cmd == b"location" and user and len(words) >= 2 and len(line) <= LOCATION_LINE_MAX \
                and LOCATION_RE.fullmatch(line):
            # the virtual location (location.py): the session moves it
            self.emit(line.decode("ascii"))
            return True
        if cmd == b"sync" and user:
            self._sync_line([w.decode("ascii", "replace") for w in words[1:]])
            return True
        if cmd == b"voice" and not user and len(line) <= VOICE_LINE_MAX:
            # voice typing (session/voice.py): its words while speaking, then the text to type
            self._each_session("voice_line", words[1:])
            return True
        if cmd == b"type" and user and len(line) <= VOICE_LINE_MAX and TYPE_RE.fullmatch(line):
            # palemu type <id> TEXT, or a device it follows in input sync: the session types it,
            # as voice typing types
            self.emit("action type " + " ".join(w.decode("ascii") for w in words[1:]))
            return True
        return cmd in (b"app", b"controls", b"sync", b"macro", b"agent", b"rec", b"record", b"location", b"voice",
                       b"type")

    def write_window_state(self) -> None:
        """The app in front and Android's keyboard, for `palemu mcp`: window-state beside the
        control socket, written atomically and only into a live proxy's own directory."""
        folder = os.path.dirname(self.listen_path)
        if not folder or not os.path.isdir(folder):
            return
        state = {"app": self.cfg.app or None, "ime": self.cfg.ime}
        try:
            files.write_json(os.path.join(folder, WINDOW_STATE), state, 0o600)
        except OSError:
            pass

    # -- input sync (sync.py) -----------------------------------------------------------------

    def _sync_line(self, words: list) -> None:
        cfg = self.cfg
        if words == ["reload"]:
            cfg.sync_members = syncgroup.read()
            self._each_session("sync_changed")
            self.emit("sync changed")       # the session's eco mode leaves a group's devices alone
        elif len(words) >= 2 and words[0] != cfg.id and words[0] in cfg.sync_members and cfg.id in cfg.sync_members:
            self._each_session("sync_apply", words[1:])

    def sync_send(self, line: str) -> None:
        """A line from this window, the leader, to the group's other windows."""
        if self.sync_sock is None:
            self.sync_sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.sync_sock.setblocking(False)
        data = line.encode() + b"\n"
        for iid in self.cfg.sync_members:
            if iid != self.cfg.id:
                try:
                    self.sync_sock.sendto(data, syncgroup.control_path(iid))
                except OSError:
                    pass             # that device isn't running, or is too busy: it misses this one

    def _each_session(self, method: str, *args) -> None:
        for c in self.conns:
            try:
                getattr(c.session, method)(*args)
            except Exception:  # noqa: BLE001  one window's trouble mustn't stop the rest
                log_error("error in " + method)
            c.pump()

    def _control_line(self, line: bytes) -> bool:
        """Take in one control line. True if the open windows must follow it."""
        cfg = self.cfg
        if line.startswith(b"size "):
            # the device's new size (portrait/landscape): the HWC's next connection, once Android
            # has restarted, gets a window of it
            try:
                w, h = (int(v) for v in line.split()[1:3])
            except ValueError:
                return False
            if 0 < w <= MAX_SIDE and 0 < h <= MAX_SIDE:
                cfg.width, cfg.height = w, h
            return False
        if line in ROTATIONS and int(line) != cfg.rotation:
            cfg.rotation = int(line)
            return True
        if line in (b"fullscreen 0", b"fullscreen 1") and (line[-1:] == b"1") != cfg.x11_fullscreen:
            cfg.x11_fullscreen = line[-1:] == b"1"
            return True
        return False

    def _turned(self) -> None:
        for c in self.conns:
            try:
                c.session.rotated()
            except Exception:  # noqa: BLE001
                log_error("error turning the window")
            c.pump()

    # -- connections --------------------------------------------------------------------------

    def bind(self) -> None:
        os.makedirs(os.path.dirname(self.listen_path), mode=0o700, exist_ok=True)
        try:
            os.unlink(self.listen_path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.listen_path)
        os.chmod(self.listen_path, 0o777)     # Android processes run as various uids in the container
        srv.listen(LISTEN_BACKLOG)
        srv.setblocking(False)
        self.server = srv
        self.sel.register(srv, selectors.EVENT_READ, None)

    def accept(self) -> None:
        try:
            client, _ = self.server.accept()
        except (BlockingIOError, InterruptedError):
            return
        if time.monotonic() < self.refuse_until:
            client.close()                # backing off (connection_failed): no window to map and lose
            return
        up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            up.connect(self.upstream_path)
        except OSError:
            client.close()
            up.close()
            return
        client.setblocking(False)
        up.setblocking(False)
        conn = Connection(self, client, up)
        self.conns.append(conn)
        self.sel.register(client, selectors.EVENT_READ, conn)
        self.sel.register(up, selectors.EVENT_READ, conn)

    def connection_failed(self) -> None:
        """A connection ended in a protocol error: back off once they come too often."""
        now = time.monotonic()
        self.failures.append(now)
        while self.failures and now - self.failures[0] > FAIL_WINDOW:
            self.failures.popleft()
        if len(self.failures) >= FAIL_LIMIT:
            self.failures.clear()
            self.refuse_until = now + self.backoff
            self.emit("error {}".format(int(self.backoff)))
            self.backoff = min(self.backoff * 2, BACKOFF_MAX)

    def connection_closed(self, lived: float) -> None:
        """A connection ended cleanly after a while: a later failure starts a fresh backoff."""
        if lived > FAIL_WINDOW:
            self.backoff = BACKOFF_START

    # -- the loop -----------------------------------------------------------------------------

    def run(self) -> None:
        if self.server is None:
            self.bind()
        self.write_window_state()
        self.emit("ready")
        while True:
            for key, mask in self.sel.select(self._timeout()):
                if key.data is None:
                    self.accept()
                    continue
                try:
                    key.data.on_event(key.fileobj, mask)
                except Exception:  # noqa: BLE001  fail open like the handlers: a dead proxy leaves Android windowless
                    log_error("error handling an event")
            for c in list(self.conns):
                try:
                    if c.session.tick():
                        c.pump()
                except Exception:  # noqa: BLE001  same: a tooltip or a resize mustn't end the window
                    log_error("error in a delayed action")
            self._pads_follow_focus()

    def _pads_follow_focus(self) -> None:
        """Pads are open while one of this device's windows has focus (gamepad.py)."""
        try:
            self.pads.set_active(self.cfg.controls == "on" and any(c.session in common.FOCUSED for c in self.conns))
            self.pads.tick(time.monotonic())
        except Exception:  # noqa: BLE001
            log_error("error with the gamepads")

    def _pad_input(self, kind: str, code: int, value) -> None:
        for c in self.conns:
            if c.session in common.FOCUSED:
                try:
                    c.session.pad_input(kind, code, value)
                except Exception:  # noqa: BLE001
                    log_error("error handling a gamepad")
                c.pump()

    def _timeout(self) -> Optional[float]:
        """Until the sessions' next delayed action (a tooltip, following the display, a pinch step)."""
        due = [d[0] for c in self.conns
               for d in (c.session.tip_due, c.session.follow_due, c.session.gesture_due,
                         c.session.controls_due, c.session.macro_due, c.session.copy_due, c.session.voice_due,
                         c.session.fps_due()) if d]
        if self.pads.scan_due:
            due.append(self.pads.scan_due[0])
        return max(0.0, min(due) - time.monotonic()) if due else None

    def dump_state(self) -> None:
        """SIGUSR1 (`palemu log <id> --window`): the proxy's state, into its log."""
        lines = ["{} state dump".format(time.strftime("%Y-%m-%d %H:%M:%S"))]
        for i, c in enumerate(self.conns):
            lines.extend(status_lines(i, c, self.cfg.rotation))
        # Small Python numbers next to a large RSS: the memory is native (Mesa, cairo), not ours
        types = collections.Counter(type(o).__name__ for o in gc.get_objects())
        lines.append("errors={} threads={} python blocks={} objects={} top={}".format(
            common.errors_seen, threading.active_count(), sys.getallocatedblocks(), sum(types.values()),
            ", ".join("{} {}".format(n, k) for k, n in types.most_common(8))))
        lines.append("recent messages (oldest first):")
        lines.extend(recent_lines())
        if common.LOG_PATH:
            try:
                with open(common.LOG_PATH, "a") as f:
                    f.write("\n".join(lines) + "\n\n")
            except OSError:
                pass


# -- entry point ------------------------------------------------------------------------------

def parse_args(argv: Optional[list]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--listen", required=True)
    p.add_argument("--upstream", required=True)
    p.add_argument("--id", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--width", type=int, default=0)
    p.add_argument("--height", type=int, default=0)
    p.add_argument("--zoom", default="auto")
    p.add_argument("--theme", default="dark", choices=("dark", "light"))
    p.add_argument("--close-action", default="stop", choices=("stop", "freeze", "none"))
    p.add_argument("--cpu-buffers", help='"shared" or a render node (Config)')
    p.add_argument("--logical-pointer", action="store_true", help="Android 11: pointer positions stay turned")
    p.add_argument("--clipboard", default="focus", choices=("focus", "always", "off"))
    p.add_argument("--wheel-zoom", default="ctrl", choices=("ctrl", "wheel", "off"))
    p.add_argument("--controls", default="on", choices=("on", "off"))
    p.add_argument("--nested", action="store_true", help="upstream is the session's Weston on X11 (Config.nested)")
    return p.parse_args(argv)


def config_from(o: argparse.Namespace) -> Config:
    cfg = Config(o.id, o.name, o.width, o.height, o.zoom, True, o.theme, o.close_action, o.cpu_buffers)
    cfg.logical_pointer = o.logical_pointer
    cfg.nested = o.nested
    cfg.clipboard = o.clipboard
    cfg.wheel_zoom = o.wheel_zoom
    cfg.controls = o.controls
    return cfg


def log_path(inst_id: str) -> str:
    os.makedirs(paths.user_cache_dir(), exist_ok=True)
    return paths.window_log_path(inst_id)


def main(argv: Optional[list] = None) -> None:
    o = parse_args(argv)
    cfg = config_from(o)
    common.LOG_PATH = log_path(o.id)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    proxy = Proxy(o.listen, o.upstream, cfg)
    proxy.watch_control(sys.stdin.fileno())
    try:
        proxy.listen_control()
    except OSError as e:
        sys.stderr.write("proxy: no control socket: {}\n".format(e))
    signal.signal(signal.SIGUSR1, lambda *_: proxy.dump_state())
    try:
        proxy.run()
    except KeyboardInterrupt:
        pass
    except SystemExit:
        raise
    except BaseException:
        log_error("proxy crashed", always=True)
        raise


if __name__ == "__main__":
    main()
