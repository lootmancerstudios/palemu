# SPDX-License-Identifier: GPL-3.0-or-later
"""Wayland messages on a socket: framing, file descriptors, and flushing."""
import array
import os
import socket
from ..wlproto import HEADER
from ..wlproto import ProtocolError
from .common import MAX_FDS_PER_MSG, RECV_SIZE


class Stream:
    """One direction of a proxied connection: frames, filters and queues output.

    The handler returns None (forward unchanged) or a list of replacement messages
    (byte strings, or (bytes, fds) for ones carrying new fds; [] drops the message). Proxy-originated messages are
    added with inject(); those carrying fds wait until no partial message is
    buffered, so every fd stays ahead of (or with) the message that uses it.

    With count_fds ((obj, opcode) -> fds the message carries), fds are tracked per
    message: only those of messages already queued are sent, and a handler can
    take_fd() the fds of the message it drops.
    """

    def __init__(self, handler, post_feed=None, translate=None, count_fds=None):
        self.handler = handler
        self.post_feed = post_feed
        self.translate = translate   # applied when a message is appended for sending
        self.count_fds = count_fds
        self.inbuf = bytearray()
        self.out = bytearray()
        self.fds = []
        self.out_fds = 0             # leading fds that belong to messages in out (count_fds only)
        self.cur = None              # [index, count] of the handled message's fds still queued
        self.deferred = []
        self.feeding = False

    def feed(self, data, fds):
        self.fds.extend(fds)
        self.inbuf += data
        self.feeding = True
        try:
            self._process()
        finally:
            self.feeding = False
        self._drain_deferred()
        if self.post_feed:
            self.post_feed()

    def _process(self):
        buf = self.inbuf
        pos = 0
        while len(buf) - pos >= HEADER.size:
            obj, word = HEADER.unpack_from(buf, pos)
            size = word >> 16
            if size < HEADER.size or size % 4:
                raise ProtocolError("bad message size {}".format(size))
            if len(buf) - pos < size:
                break
            payload = bytes(buf[pos + HEADER.size:pos + size])
            n = self.count_fds(obj, word & 0xffff) if self.count_fds else 0
            # None when its fds didn't all arrive: it is then forwarded as is
            self.cur = [self.out_fds, n] if self.out_fds + n <= len(self.fds) else None
            repl = self.handler(obj, word & 0xffff, payload)
            left = self.cur[1] if self.cur else 0
            self.cur = None
            if repl is None:
                self._append(bytes(buf[pos:pos + size]), owned=left)
            elif repl:
                for i, m in enumerate(repl):
                    data, fds = m if isinstance(m, tuple) else (m, ())
                    self._append(data, fds, owned=left if i == 0 else 0)
            else:
                self._close_owned(left)
            pos += size
        if pos:
            del self.inbuf[:pos]

    def inject(self, data, fds=()):
        """Queue a proxy-originated message.

        While this stream is being processed, or behind anything already
        deferred, or (for fd-carrying messages) while a partial message is
        buffered, it waits: messages processed later in the same read may own
        fds that are already queued, and fds must stay in message order.
        """
        if self.feeding or self.deferred or (fds and self.inbuf):
            self.deferred.append((data, list(fds)))
            if not self.feeding:
                self._drain_deferred()
            return
        self._append(data, fds)

    def take_fd(self):
        """Next fd of the message being handled, now the caller's to close; None when
        fds aren't tracked (the message must then be forwarded unchanged)."""
        c = self.cur
        if not c or not c[1]:
            return None
        c[1] -= 1
        return self.fds.pop(c[0])

    def peek_fd(self):
        """A copy of the next fd of the message being handled, which keeps its own; None when
        fds aren't tracked."""
        c = self.cur
        return os.dup(self.fds[c[0]]) if c and c[1] else None

    def _close_owned(self, n):
        for _ in range(n):
            os.close(self.fds.pop(self.out_fds))

    def _append(self, data, fds=(), owned=0):
        """owned: fds of this message already queued (received with it)."""
        if self.translate is not None:
            data = self.translate(data)
            if data is None:
                for fd in fds:
                    os.close(fd)
                self._close_owned(owned)
                return
        if self.count_fds:
            self.out_fds += owned
            self.fds[self.out_fds:self.out_fds] = fds   # ahead of fds received for later messages
            self.out_fds += len(fds)
        else:
            self.fds.extend(fds)
        self.out += data

    def _drain_deferred(self):
        """Send deferred messages in order. Only a message carrying fds must wait
        for an empty inbuf (a partial message may own fds already queued)."""
        while self.deferred:
            data, fds = self.deferred[0]
            if fds and self.inbuf:
                break
            self.deferred.pop(0)
            self._append(data, fds)

    def pending(self):
        # fds alone cannot be sent: they ride on the bytes that follow them
        return bool(self.out)


def recv_with_fds(sock):
    fds = array.array("i")
    data, ancdata, flags, _ = sock.recvmsg(RECV_SIZE, socket.CMSG_SPACE(253 * fds.itemsize))
    for level, ctype, cdata in ancdata:
        if level == socket.SOL_SOCKET and ctype == socket.SCM_RIGHTS:
            usable = len(cdata) - (len(cdata) % fds.itemsize)
            fds.frombytes(cdata[:usable])
    if flags & socket.MSG_CTRUNC:
        for fd in fds:
            os.close(fd)
        raise ProtocolError("file descriptors truncated")
    return data, list(fds)


def flush(sock, stream):
    """Write as much queued output as possible. Returns True when drained."""
    while stream.out:
        ready = stream.fds[:stream.out_fds] if stream.count_fds else stream.fds
        fds = ready[:MAX_FDS_PER_MSG]
        # With more fds than one message may carry, send one byte per batch
        size = 1 if len(ready) > MAX_FDS_PER_MSG else RECV_SIZE
        anc = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds))] if fds else []
        # A view, not a copy; released before the bytearray is trimmed (it can't resize while viewed)
        with memoryview(stream.out) as view, view[:size] as chunk:
            try:
                n = sock.sendmsg([chunk], anc)
            except (BlockingIOError, InterruptedError):
                return False
        for fd in fds:
            os.close(fd)
        del stream.fds[:len(fds)]
        if stream.count_fds:
            stream.out_fds -= len(fds)
        del stream.out[:n]
    return True
