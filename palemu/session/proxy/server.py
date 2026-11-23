# SPDX-License-Identifier: GPL-3.0-or-later
"""The listening socket, a connection per HWC client, and the process's entry point."""
from . import common
import argparse
import collections
import gc
import os
import selectors
import signal
import socket
import sys
import threading
import time
from .. import gbm
from .. import wlschema
from ..wlproto import ProtocolError
from .common import (BACKOFF_MAX, BACKOFF_START, CLIP_MAX, FAIL_LIMIT, FAIL_WINDOW, HIDDEN, HIGH_WATER, RECENT, build_message, log_error, recent_lines)
from .ids import Translator
from .session import Session
from .wire import Stream, flush, recv_with_fds


class PipeReader:
    """Reads a pipe to EOF from the main loop, then calls done(data) and flushes the connection."""

    def __init__(self, conn, fd, done):
        self.conn, self.fd, self.done, self.data = conn, fd, done, b""
        os.set_blocking(fd, False)
        conn.proxy.sel.register(fd, selectors.EVENT_READ, self)

    def on_event(self, _fileobj, _mask):
        try:
            b = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            b = b""
        self.data += b
        if b and len(self.data) <= CLIP_MAX:
            return
        self.conn.proxy.sel.unregister(self.fd)
        os.close(self.fd)
        if not self.conn.closed:
            self.done(self.data)
            self.conn.pump()


class Connection:
    def __init__(self, proxy, client, upstream):
        self.proxy = proxy
        self.client = client
        self.upstream = upstream
        self.session = Session(proxy.cfg, proxy.emit)
        self.opened = time.monotonic()
        self.tr = Translator(wlschema.load(), lambda m: sys.stderr.write("proxy: " + m + "\n"))
        self.c2s = Stream(self.session.on_request, self.session.post_feed_c2s, translate=self.tr.request,
                          count_fds=self.tr.request_fds)
        self.s2c = Stream(self._event)
        self.session.c2s, self.session.s2c = self.c2s, self.s2c
        self.session.tr = self.tr
        self.session.watch = lambda fd, done: PipeReader(self, fd, done)
        self.closed = False

    def _event(self, obj, op, payload):
        """Translate to the HWC's id space first, then let the session decide."""
        try:
            t = self.tr.event(obj, op, payload)
        except Exception:  # noqa: BLE001
            log_error("error translating event {}.{}".format(obj, op))
            return []
        if t is HIDDEN:
            return []
        if t is None:
            RECENT.append(("<<", "untranslatable, dropped", obj, op, len(payload)))
            self.drops = getattr(self, "drops", 0) + 1
            if self.drops <= 20:
                sys.stderr.write("proxy: dropped untranslatable event on {}.{}\n".format(obj, op))
            return []
        cobj, cpayload = t
        res = self.session.on_event(cobj, op, cpayload)
        if res is None:
            return [build_message(cobj, op, cpayload)]
        return res

    def close(self):
        if self.closed:
            return
        self.closed = True
        if getattr(self.session, "protocol_error", False):
            self.proxy.connection_failed()
        else:
            self.proxy.connection_closed(time.monotonic() - self.opened)
        for s in (self.client, self.upstream):
            try:
                self.proxy.sel.unregister(s)
            except (KeyError, ValueError):
                pass
            s.close()
        for st in (self.c2s, self.s2c):
            for fd in st.fds:
                os.close(fd)
            st.fds.clear()
            for _data, fds in st.deferred:
                for fd in fds:
                    os.close(fd)
            st.deferred.clear()
        self.session.close()
        if self in self.proxy.conns:
            self.proxy.conns.remove(self)

    def update_interest(self):
        if self.closed:
            return
        for sock, inq, outq in ((self.client, self.c2s, self.s2c), (self.upstream, self.s2c, self.c2s)):
            ev = 0
            if len(inq.out) < HIGH_WATER:
                ev |= selectors.EVENT_READ
            if outq.pending():
                ev |= selectors.EVENT_WRITE
            self.proxy.sel.modify(sock, ev or selectors.EVENT_READ, self)

    def pump(self):
        try:
            flush(self.upstream, self.c2s)
            flush(self.client, self.s2c)
        except OSError:
            self.close()
            return
        self.update_interest()

    def on_event(self, sock, mask):
        if self.closed:         # both sockets were ready in one select, and the first closed them
            return
        src_is_client = sock is self.client
        if mask & selectors.EVENT_READ:
            stream = self.c2s if src_is_client else self.s2c
            try:
                data, fds = recv_with_fds(sock)
            except (BlockingIOError, InterruptedError):
                data, fds = None, []
            except (OSError, ProtocolError) as e:
                if not isinstance(e, (ConnectionResetError, BrokenPipeError)):
                    log_error("connection read error: {}".format(e))
                self.close()
                return
            if data is not None:
                if not data:
                    other = self.upstream if src_is_client else self.client
                    try:
                        flush(other, stream)
                    except OSError:
                        pass
                    self.close()
                    return
                try:
                    stream.feed(data, fds)
                except ProtocolError as e:
                    log_error("protocol error, closing connection: {}".format(e))
                    self.close()
                    return
        self.pump()


class Config:
    def __init__(self, inst_id, name, width=0, height=0, zoom="auto", frame=True, theme="dark",
                 close_action="stop", cpu_buffers=None):
        self.id = inst_id
        self.name = name
        self.width = int(width or 0)
        self.height = int(height or 0)
        self.zoom = zoom
        self.frame = frame
        self.theme = theme
        self.close_action = close_action
        self.rotation = 0          # Android's display rotation (Surface.ROTATION_*), from stdin
        # Android 11's mouse isn't orientation-aware: it takes positions in the turned frame
        self.logical_pointer = False
        # the compositor can't import Android's dmabufs: show them as shm ("shared", or the render
        # node of the GPU to copy them through; Session._dmabuf_request)
        self.cpu_buffers = cpu_buffers
        self.gpu = gbm.open_device(cpu_buffers) if cpu_buffers not in (None, "shared") else None
        # the compositor is a Weston of our own in an X11 window (kiosk: always "fullscreen"). The
        # X11 window manager's title bar moves and resizes it: we draw no title bar, keep the
        # toolbar, and the session takes fullscreen to X11
        self.nested = False
        self.x11_fullscreen = False   # nested: that window is fullscreen (stdin, from the session)
        self.clipboard = "focus"      # the instance's clipboard setting (instance.CLIPBOARD)
        self.wheel_zoom = "ctrl"      # what makes the wheel pinch in Android (instance.WHEEL_ZOOM)
        # Invisible resize edges of our own (the border round the window, the grips inside the
        # picture's edges), for desktops that leave resizing to windows with their own title bar,
        # as GNOME does. Hyprland resizes windows itself, and blurs what is behind transparent
        # surfaces: there the strips would show, and leave faint trails as the window moves.
        self.resize_edges = not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")


class Proxy:
    def __init__(self, listen, upstream, cfg, out=sys.stdout):
        self.listen_path = listen
        self.upstream_path = upstream
        self.cfg = cfg
        self.out = out
        self.sel = selectors.DefaultSelector()
        self.server = None
        self.conns = []
        # Connections the compositor ended with a protocol error. Android restarts its HWC within
        # seconds, and each new window maps and dies again: without a limit, that repeats forever
        # and the whole desktop flickers. After FAIL_LIMIT in FAIL_WINDOW s, new connections are
        # refused for a backoff that doubles up to BACKOFF_MAX, and the session tells the user.
        self.failures = collections.deque()
        self.refuse_until = 0.0
        self.backoff = BACKOFF_START

    def watch_rotation(self, fd):
        """Android's display rotation arrives on fd, a digit per line (session/main.py); nested,
        also "fullscreen 0|1" (Config.x11_fullscreen)."""
        os.set_blocking(fd, False)
        self.rot_fd, self.rot_buf = fd, b""
        self.sel.register(fd, selectors.EVENT_READ, self)

    def on_event(self, _fileobj, _mask):
        try:
            data = os.read(self.rot_fd, 4096)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self.sel.unregister(self.rot_fd)
            return
        *lines, self.rot_buf = (self.rot_buf + data).split(b"\n")
        changed = False
        for line in (l.strip() for l in lines):
            if line.startswith(b"size "):
                # the device's new size (portrait/landscape): the HWC's next connection, once
                # Android has restarted, gets a window of it
                try:
                    w, h = (int(v) for v in line.split()[1:3])
                except ValueError:
                    continue
                if 0 < w <= 16384 and 0 < h <= 16384:
                    self.cfg.width, self.cfg.height = w, h
                continue
            if line in (b"0", b"1", b"2", b"3") and int(line) != self.cfg.rotation:
                self.cfg.rotation, changed = int(line), True
            elif line in (b"fullscreen 0", b"fullscreen 1") and (line[-1:] == b"1") != self.cfg.x11_fullscreen:
                self.cfg.x11_fullscreen, changed = line[-1:] == b"1", True
        if not changed:
            return
        for c in self.conns:
            try:
                c.session.rotated()
            except Exception:  # noqa: BLE001
                log_error("error turning the window")
            c.pump()

    def emit(self, ev):
        try:
            self.out.write(ev + "\n")
            self.out.flush()
        except (OSError, ValueError):
            pass

    def bind(self):
        os.makedirs(os.path.dirname(self.listen_path), mode=0o700, exist_ok=True)
        try:
            os.unlink(self.listen_path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.listen_path)
        # Android processes run as various uids inside the container
        os.chmod(self.listen_path, 0o777)
        srv.listen(16)
        srv.setblocking(False)
        self.server = srv
        self.sel.register(srv, selectors.EVENT_READ, None)

    def accept(self):
        try:
            client, _ = self.server.accept()
        except (BlockingIOError, InterruptedError):
            return
        if time.monotonic() < self.refuse_until:
            client.close()          # backing off (connection_failed): no window to map and lose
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

    def connection_failed(self):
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

    def connection_closed(self, lived):
        """A connection ended cleanly after a while: a later failure starts a fresh backoff."""
        if lived > FAIL_WINDOW:
            self.backoff = BACKOFF_START

    def dump_state(self):
        lines = ["{} state dump".format(time.strftime("%Y-%m-%d %H:%M:%S"))]
        for i, c in enumerate(self.conns):
            se = c.session
            w = se.window
            lines.append("connection {}: zoom={} res={} rotation={} window={} fullscreen={} fill={} frame={} "
                         "geometry={}".format(i, se.zoom, se.res, self.cfg.rotation, bool(w), w and w.fullscreen,
                                              w and w.fill_size, bool(w and w.frame), w and se.geometry()))
            lines.append("  pings={pings} pongs={pongs} last_latency={last_latency:.3f}s "
                         "max_latency={max_latency:.3f}s outstanding={n}".format(n=len(se.pings), **se.ping_stats))
            lines.append("  clipboard answered={answered} late={late}".format(**se.clip_stats))
            lines.append("  c2s out={} deferred={} inbuf={} fds={} | s2c out={} deferred={} inbuf={} fds={}".format(
                len(c.c2s.out), len(c.c2s.deferred), len(c.c2s.inbuf), len(c.c2s.fds),
                len(c.s2c.out), len(c.s2c.deferred), len(c.s2c.inbuf), len(c.s2c.fds)))
            lines.append("  dropped events={} ids mapped={}".format(getattr(c, "drops", 0), len(c.tr.c2s)))
            lines.append("  objs={} copies={} offers={} clips={} surfaces={} mine={}".format(
                len(se.objs), len(se.copies), len(se.offers), len(se.clips), len(se.surfaces), len(se.mine)))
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

    def run(self):
        if self.server is None:
            self.bind()
        self.emit("ready")
        while True:
            due = [d[0] for c in self.conns
                   for d in (c.session.tip_due, c.session.follow_due, c.session.gesture_due) if d]
            for key, mask in self.sel.select(max(0.0, min(due) - time.monotonic()) if due else None):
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


def main(argv=None):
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
    p.add_argument("--nested", action="store_true", help="upstream is the session's Weston on X11 (Config.nested)")
    o = p.parse_args(argv)
    cfg = Config(o.id, o.name, o.width, o.height, o.zoom, True, o.theme, o.close_action, o.cpu_buffers)
    cfg.logical_pointer = o.logical_pointer
    cfg.nested = o.nested
    cfg.clipboard = o.clipboard
    cfg.wheel_zoom = o.wheel_zoom
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    os.makedirs(os.path.join(cache, "palemu"), exist_ok=True)
    common.LOG_PATH = os.path.join(cache, "palemu", "proxy-{}.log".format(o.id))

    def on_term(*_):
        sys.exit(0)
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    proxy = Proxy(o.listen, o.upstream, cfg)
    proxy.watch_rotation(sys.stdin.fileno())
    signal.signal(signal.SIGUSR1, lambda *_: proxy.dump_state())   # palemu log <id> --window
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
