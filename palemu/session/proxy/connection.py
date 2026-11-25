# SPDX-License-Identifier: GPL-3.0-or-later
"""One HWC client's connection: its two sockets, the streams between them, and its Session.

Requests go client socket -> c2s Stream (Session, then Translator) -> compositor socket. Events go
the other way, translated to the HWC's ids before the Session sees them.
"""
import os
import selectors
import sys
import time
from typing import Callable

from .. import wlschema
from ..wlproto import ProtocolError
from .common import CLIP_MAX, HIDDEN, HIGH_WATER, RECENT, build_message, log_error
from .ids import Translator
from .session import Session
from .wire import Stream, flush, recv_with_fds

READ_SIZE = 65536
DROP_LOG_LIMIT = 20         # untranslatable events logged per connection; past that, only counted


class PipeReader:
    """Reads a pipe to EOF from the main loop, then calls done(data) and flushes the connection.
    The session's clipboard and file-drop reads (Session.watch) come through here."""

    def __init__(self, conn: "Connection", fd: int, done: Callable[[bytes], None]):
        self.conn, self.fd, self.done, self.data = conn, fd, done, b""
        os.set_blocking(fd, False)
        conn.proxy.sel.register(fd, selectors.EVENT_READ, self)

    def on_event(self, _fileobj, _mask) -> None:
        try:
            b = os.read(self.fd, READ_SIZE)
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
    """Moves one HWC client's messages both ways until either side hangs up."""

    def __init__(self, proxy, client, upstream):
        self.proxy = proxy
        self.client = client
        self.upstream = upstream
        self.session = Session(proxy.cfg, proxy.emit)
        self.opened = time.monotonic()
        self.drops = 0                    # untranslatable events dropped
        self.tr = Translator(wlschema.load(), lambda m: sys.stderr.write("proxy: " + m + "\n"))
        self.c2s = Stream(self.session.on_request, self.session.post_feed_c2s, translate=self.tr.request,
                          count_fds=self.tr.request_fds)
        self.s2c = Stream(self._event)
        self.session.c2s, self.session.s2c = self.c2s, self.s2c
        self.session.tr = self.tr
        self.session.watch = lambda fd, done: PipeReader(self, fd, done)
        self.closed = False

    def _event(self, obj: int, op: int, payload: bytes) -> list:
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
            self.drops += 1
            if self.drops <= DROP_LOG_LIMIT:
                sys.stderr.write("proxy: dropped untranslatable event on {}.{}\n".format(obj, op))
            return []
        cobj, cpayload = t
        res = self.session.on_event(cobj, op, cpayload)
        return [build_message(cobj, op, cpayload)] if res is None else res

    # -- the sockets --------------------------------------------------------------------------

    def on_event(self, sock, mask: int) -> None:
        if self.closed:                   # both sockets were ready in one select, and the first closed them
            return
        if mask & selectors.EVENT_READ and not self._read(sock):
            return
        self.pump()

    def _read(self, sock) -> bool:
        """Read what the socket has into its stream. False once the connection is closed."""
        from_client = sock is self.client
        stream = self.c2s if from_client else self.s2c
        try:
            data, fds = recv_with_fds(sock)
        except (BlockingIOError, InterruptedError):
            return True
        except (OSError, ProtocolError) as e:
            if not isinstance(e, (ConnectionResetError, BrokenPipeError)):
                log_error("connection read error: {}".format(e))
            self.close()
            return False
        if not data:
            # hung up: what it sent before still goes on
            try:
                flush(self.upstream if from_client else self.client, stream)
            except OSError:
                pass
            self.close()
            return False
        try:
            stream.feed(data, fds)
        except ProtocolError as e:
            log_error("protocol error, closing connection: {}".format(e))
            self.close()
            return False
        return True

    def pump(self) -> None:
        try:
            flush(self.upstream, self.c2s)
            flush(self.client, self.s2c)
        except OSError:
            self.close()
            return
        self.update_interest()

    def update_interest(self) -> None:
        """Read while the other side keeps up (HIGH_WATER), write while anything waits."""
        if self.closed:
            return
        for sock, inq, outq in ((self.client, self.c2s, self.s2c), (self.upstream, self.s2c, self.c2s)):
            ev = 0
            if len(inq.out) < HIGH_WATER:
                ev |= selectors.EVENT_READ
            if outq.pending():
                ev |= selectors.EVENT_WRITE
            self.proxy.sel.modify(sock, ev or selectors.EVENT_READ, self)

    def close(self) -> None:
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
            _close_fds(st)
        self.session.close()
        if self in self.proxy.conns:
            self.proxy.conns.remove(self)


def _close_fds(st: Stream) -> None:
    """Close the fds a stream still holds, queued or deferred."""
    for fd in st.fds:
        os.close(fd)
    st.fds.clear()
    for _data, fds in st.deferred:
        for fd in fds:
            os.close(fd)
    st.deferred.clear()


def status_lines(i: int, c: Connection, rotation: int) -> list:
    """The state dump's lines for one connection (Proxy.dump_state)."""
    se, w = c.session, c.session.window
    return [
        "connection {}: zoom={} res={} rotation={} window={} fullscreen={} fill={} frame={} geometry={}".format(
            i, se.zoom, se.res, rotation, bool(w), w and w.fullscreen, w and w.fill_size, bool(w and w.frame),
            w and se.geometry()),
        "  pings={pings} pongs={pongs} last_latency={last_latency:.3f}s "
        "max_latency={max_latency:.3f}s outstanding={n}".format(n=len(se.pings), **se.ping_stats),
        "  clipboard answered={answered} late={late}".format(**se.clip_stats),
        "  c2s out={} deferred={} inbuf={} fds={} | s2c out={} deferred={} inbuf={} fds={}".format(
            len(c.c2s.out), len(c.c2s.deferred), len(c.c2s.inbuf), len(c.c2s.fds),
            len(c.s2c.out), len(c.s2c.deferred), len(c.s2c.inbuf), len(c.s2c.fds)),
        "  dropped events={} ids mapped={}".format(c.drops, len(c.tr.c2s)),
        "  objs={} copies={} offers={} clips={} surfaces={} mine={}".format(
            len(se.objs), len(se.copies), len(se.offers), len(se.clips), len(se.surfaces), len(se.mine)),
    ] + _surface_lines(se)


def _surface_lines(se) -> list:
    """The window's surfaces as the HWC asked for them and as we show them: where a layer is
    out of place, this says which and by how much."""
    w = se.window
    if not w:
        return []
    out = ["  content offset={} size={} area origin={} own viewport={}".format(
        se.content_offset(), se.content_size(), se.area_origin(), w.own_vp)]
    for sid in [w.surface] + list(getattr(se.surfaces.get(w.surface), "children", [])):
        s = se.surfaces.get(sid)
        if not s:
            continue
        shown_dest = se.scaled_dest(sid, *s.req_dest) if s.req_dest else None
        shown_pos = se.scaled_pos(*se.turned_pos(s)) if s.req_pos is not None else None
        out.append("  surface {}{}: viewport={} src={} dest={} -> {} pos={} -> {} dirty={}".format(
            sid, " (toplevel)" if sid == w.surface else "", s.viewport,
            s.req_src and tuple(round(v / 256, 1) for v in s.req_src), s.req_dest, shown_dest,
            s.req_pos, shown_pos, s.dirty))
    return out
