# SPDX-License-Identifier: GPL-3.0-or-later
"""Wayland messages on a socket: framing, file descriptors, and flushing.

Wayland sends fds beside the bytes, not inside the messages that use them, so the proxy must keep
each fd in step with its message as messages are dropped, replaced or added. Stream does that for
one direction of a connection; recv_with_fds and flush move bytes and fds on and off the socket.
"""
import array
import os
import socket
from dataclasses import dataclass
from typing import Callable, Optional

from ..wlproto import HEADER, ProtocolError
from .common import MAX_FDS_PER_MSG, RECV_SIZE

OPCODE_MASK = 0xffff        # a header's second word: size << 16 | opcode
SIZE_SHIFT = 16
SCM_MAX_FD = 253            # the kernel's limit on fds in one sendmsg/recvmsg

# (obj, opcode, payload) -> None to forward, or replacement messages (see Stream)
Handler = Callable[[int, int, bytes], Optional[list]]


@dataclass
class FdsInHand:
    """The fds of the message being handled that are still queued in Stream.fds."""
    first: int              # index of the first of them
    left: int               # how many


class Stream:
    """One direction of a proxied connection: frames, filters and queues output.

    The handler returns None (forward unchanged) or a list of replacement messages (byte strings,
    or (bytes, fds) for ones carrying new fds; [] drops the message). Proxy-originated messages
    are added with inject(); those carrying fds wait until no partial message is buffered, so
    every fd stays ahead of (or with) the message that uses it.

    With count_fds ((obj, opcode) -> fds the message carries), fds are tracked per message: only
    those of messages already queued are sent, and a handler can take_fd() the fds of the
    message it drops.
    """

    def __init__(self, handler: Handler, post_feed: Optional[Callable[[], None]] = None,
                 translate: Optional[Callable[[bytes], Optional[bytes]]] = None,
                 count_fds: Optional[Callable[[int, int], int]] = None):
        self.handler = handler
        self.post_feed = post_feed
        self.translate = translate        # applied when a message is appended for sending
        self.count_fds = count_fds
        self.inbuf = bytearray()
        self.out = bytearray()
        self.fds: list = []
        self.out_fds = 0                  # leading fds that belong to messages in out (count_fds only)
        self.cur: Optional[FdsInHand] = None
        self.deferred: list = []          # (data, fds) waiting for inject's turn
        self.feeding = False

    # -- in -----------------------------------------------------------------------------------

    def feed(self, data: bytes, fds: list) -> None:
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

    def _process(self) -> None:
        """Handle every whole message in inbuf; a partial one waits for the next read."""
        buf = self.inbuf
        pos = 0
        while len(buf) - pos >= HEADER.size:
            obj, word = HEADER.unpack_from(buf, pos)
            size = word >> SIZE_SHIFT
            if size < HEADER.size or size % 4:
                raise ProtocolError("bad message size {}".format(size))
            if len(buf) - pos < size:
                break
            self._handle(obj, word & OPCODE_MASK, bytes(buf[pos:pos + size]))
            pos += size
        if pos:
            del self.inbuf[:pos]

    def _handle(self, obj: int, op: int, message: bytes) -> None:
        n = self.count_fds(obj, op) if self.count_fds else 0
        # None when its fds didn't all arrive: it is then forwarded as is
        self.cur = FdsInHand(self.out_fds, n) if self.out_fds + n <= len(self.fds) else None
        repl = self.handler(obj, op, message[HEADER.size:])
        left = self.cur.left if self.cur else 0
        self.cur = None
        if repl is None:
            self._append(message, owned=left)
        elif repl:
            for i, m in enumerate(repl):
                data, fds = m if isinstance(m, tuple) else (m, ())
                self._append(data, fds, owned=left if i == 0 else 0)   # received fds go with the first
        else:
            self._close_owned(left)

    def take_fd(self) -> Optional[int]:
        """Next fd of the message being handled, now the caller's to close; None when fds aren't
        tracked (the message must then be forwarded unchanged)."""
        c = self.cur
        if not c or not c.left:
            return None
        c.left -= 1
        return self.fds.pop(c.first)

    def peek_fd(self) -> Optional[int]:
        """A copy of the next fd of the message being handled, which keeps its own; None when fds
        aren't tracked."""
        c = self.cur
        return os.dup(self.fds[c.first]) if c and c.left else None

    # -- out ----------------------------------------------------------------------------------

    def inject(self, data: bytes, fds=()) -> None:
        """Queue a proxy-originated message.

        While this stream is being processed, or behind anything already deferred, or (for
        fd-carrying messages) while a partial message is buffered, it waits: messages processed
        later in the same read may own fds that are already queued, and fds must stay in message
        order.
        """
        if self.feeding or self.deferred or (fds and self.inbuf):
            self.deferred.append((data, list(fds)))
            if not self.feeding:
                self._drain_deferred()
            return
        self._append(data, fds)

    def _close_owned(self, n: int) -> None:
        for _ in range(n):
            os.close(self.fds.pop(self.out_fds))

    def _append(self, data: bytes, fds=(), owned: int = 0) -> None:
        """owned: fds of this message already queued (received with it)."""
        if self.translate is not None:
            data = self.translate(data)
            if data is None:              # the translator dropped it: so go its fds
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

    def _drain_deferred(self) -> None:
        """Send deferred messages in order. Only a message carrying fds must wait for an empty
        inbuf (a partial message may own fds already queued)."""
        while self.deferred:
            data, fds = self.deferred[0]
            if fds and self.inbuf:
                break
            self.deferred.pop(0)
            self._append(data, fds)

    def pending(self) -> bool:
        return bool(self.out)             # fds alone can't be sent: they ride on the bytes after them


def recv_with_fds(sock: socket.socket) -> tuple:
    """One read: (bytes, fds). Truncated fds would leave messages without theirs: that ends the
    connection rather than send them on wrong."""
    fds = array.array("i")
    data, ancdata, flags, _ = sock.recvmsg(RECV_SIZE, socket.CMSG_SPACE(SCM_MAX_FD * fds.itemsize))
    for level, ctype, cdata in ancdata:
        if level == socket.SOL_SOCKET and ctype == socket.SCM_RIGHTS:
            usable = len(cdata) - (len(cdata) % fds.itemsize)
            fds.frombytes(cdata[:usable])
    if flags & socket.MSG_CTRUNC:
        for fd in fds:
            os.close(fd)
        raise ProtocolError("file descriptors truncated")
    return data, list(fds)


def flush(sock: socket.socket, stream: Stream) -> bool:
    """Write as much queued output as possible. True when drained."""
    while stream.out:
        ready = stream.fds[:stream.out_fds] if stream.count_fds else stream.fds
        fds = ready[:MAX_FDS_PER_MSG]
        # with more fds than one message may carry, one byte goes with each batch
        size = 1 if len(ready) > MAX_FDS_PER_MSG else RECV_SIZE
        anc = [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds))] if fds else []
        # a view, not a copy; released before the bytearray is trimmed (it can't resize while viewed)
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
