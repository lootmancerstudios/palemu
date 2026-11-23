# SPDX-License-Identifier: GPL-3.0-or-later
"""Object ids between the HWC's id space and the compositor's.

The HWC's connection carries objects of ours too (MY_ID_BASE and up), which the compositor must
see as ordinary client objects. So the HWC's ids and ours share one space, "client space", and
every message is renumbered into the compositor's on its way, following the protocol's schema to
find the ids among its arguments.
"""
import struct
import sys
from typing import Callable, Optional

from .. import wlproto as P
from ..wlproto import HEADER, Reader
from .common import HIDDEN, SERVER_ID_START, TRACE
from .wire import OPCODE_MASK

WORD = 4                    # bytes in every fixed-size argument
FIXED_SIZE = ("int", "uint", "fixed", "object", "new_id")
COUNTED = ("string", "array")   # a length word, then the bytes padded to a word


def u32(p: bytes, off: int) -> int:
    return struct.unpack_from("=I", p, off)[0]


def padded(n: int) -> int:
    return (n + 3) & ~3


class Translator:
    """Maps object ids between client space and the compositor's.

    libwayland-server only accepts new client ids that extend its map contiguously, so every
    object gets a compositor id allocated here, in the order messages are actually sent.
    Server-created ids (SERVER_ID_START and up) are the same in both spaces. Globals whose
    protocol is unknown are hidden from the HWC, so every message it can send is translatable.
    """

    def __init__(self, schema: dict, log: Optional[Callable[[str], None]] = None):
        self.schema = schema
        self.c2s = {1: 1}
        self.s2c = {1: 1}
        self.iface = {1: "wl_display"}    # client-space id -> interface
        self.top = 2                      # next never-used compositor id
        self.free: list = []              # compositor ids released by delete_id
        self.hidden: set = set()          # hidden global names
        self.dead: set = set()            # client ids destroyed, until the compositor's delete_id
        self.log = log or (lambda m: None)

    def _alloc(self) -> int:
        if self.free:
            return self.free.pop()
        i = self.top
        self.top += 1
        return i

    def _bind_new(self, cid: int, iface: str) -> int:
        sid = self._alloc()
        self.c2s[cid] = sid
        self.s2c[sid] = cid
        self.iface[cid] = iface
        return sid

    @staticmethod
    def _skip(p: bytes, off: int, kind: str) -> int:
        """The offset past an argument."""
        if kind in FIXED_SIZE:
            return off + WORD
        if kind in COUNTED:
            return off + WORD + padded(u32(p, off))
        return off                        # fd: out of band

    def request_fds(self, obj: int, op: int) -> int:
        """How many fds a client request carries (they travel out of band)."""
        iface = self.schema.get(self.iface.get(obj))
        if iface is None or op >= len(iface.requests):
            return 0
        return sum(1 for a in iface.requests[op] if a.type == "fd")

    # -- requests: client space to the compositor's -------------------------------------------

    def request(self, data: bytes) -> Optional[bytes]:
        """Client-space request -> compositor-space bytes, or None to drop."""
        obj, word = HEADER.unpack_from(data)
        op = word & OPCODE_MASK
        sobj = self.c2s.get(obj)
        iface = self.schema.get(self.iface.get(obj))
        if sobj is None or iface is None or op >= len(iface.requests):
            self.log("dropping request {}.{} on unknown object {}".format(self.iface.get(obj), op, obj))
            return None
        if obj in self.dead:
            # destroyed already (the compositor's delete_id is on its way): forwarded, this would
            # name a dead object, a fatal protocol error for the whole connection
            self.log("dropping {}.{} on destroyed object {}".format(iface.name, iface.request_names[op], obj))
            return None
        p = bytearray(data)
        struct.pack_into("=I", p, 0, sobj)
        new_ids = self._request_args(iface, op, p)
        if new_ids is None:
            return None
        # New ids are mapped only now every argument is translated: a dropped request mustn't take
        # a compositor id, or the next one skips it ("invalid new id") or names a phantom object
        for off, cid, name in new_ids:
            struct.pack_into("=I", p, off, self._bind_new(cid, name))
        if op in iface.destructors and obj < SERVER_ID_START:
            self.dead.add(obj)            # until delete_id frees the id
        if TRACE:
            self._trace_request(iface, op, sobj, bytes(p))
        return bytes(p)

    def _request_args(self, iface, op: int, p: bytearray) -> Optional[list]:
        """Renumber a request's object arguments in place. Returns its new ids as (offset, client
        id, interface), or None if it names an object the compositor doesn't know."""
        new_ids = []
        off = HEADER.size
        try:
            for arg in iface.requests[op]:
                if arg.type == "object":
                    cid = u32(p, off)
                    if cid:
                        sid = self.c2s.get(cid)
                        if sid is None or cid in self.dead:
                            self.log("dropping {}.{}: {} object argument {}".format(
                                iface.name, op, "destroyed" if sid is not None else "unknown", cid))
                            return None
                        struct.pack_into("=I", p, off, sid)
                elif arg.type == "new_id" and arg.interface is None:
                    # wl_registry.bind: string interface, uint version, new id
                    n = u32(p, off)
                    name = bytes(p[off + WORD:off + WORD + n - 1]).decode("utf-8", "replace")
                    off += WORD + padded(n) + WORD
                    new_ids.append((off, u32(p, off), name))
                elif arg.type == "new_id":
                    new_ids.append((off, u32(p, off), arg.interface))
                off = self._skip(p, off, arg.type)
        except struct.error:
            return None
        return new_ids

    def _trace_request(self, iface, op: int, sobj: int, p: bytes) -> None:
        """PALEMU_PROXY_TRACE: a request as the compositor gets it, with its object arguments."""
        objs, off = [], HEADER.size
        try:
            for i, arg in enumerate(iface.requests[op]):
                if arg.type in ("object", "new_id") and arg.interface is not None:
                    objs.append("{}{}:{}={}".format("+" if arg.type == "new_id" else "", i, arg.interface,
                                                    u32(p, off)))
                off = self._skip(p, off, arg.type)
        except struct.error:
            pass
        sys.stderr.write("c2s {}@{}.{} {}\n".format(iface.name, sobj, iface.request_names[op], " ".join(objs)))

    # -- events: the compositor's space to client space ---------------------------------------

    def event(self, obj: int, op: int, payload: bytes):
        """Compositor-space event -> (client obj, client payload), HIDDEN, or None to drop."""
        cobj = obj if obj >= SERVER_ID_START else self.s2c.get(obj)
        iface = self.schema.get(self.iface.get(cobj)) if cobj is not None else None
        if iface is None or op >= len(iface.events):
            return None
        if iface.name == "wl_display" and op == P.WL_DISPLAY_EV_DELETE_ID:
            return self._delete_id(cobj, payload)
        if iface.name == "wl_registry" and self._hides_global(op, payload):
            return HIDDEN
        p = bytearray(payload)
        if not self._event_args(iface, op, p):
            return None
        return cobj, bytes(p)

    def _delete_id(self, cobj: int, payload: bytes) -> Optional[tuple]:
        """The compositor is done with an id: free it, and tell the HWC in its own numbers."""
        p = bytearray(payload)
        sid = u32(p, 0)
        cid = self.s2c.pop(sid, None)
        if TRACE:
            sys.stderr.write("s2c delete_id {} (client {})\n".format(sid, cid))
        if cid is None:
            return None
        self.dead.discard(cid)
        self.c2s.pop(cid, None)
        self.iface.pop(cid, None)
        self.free.append(sid)
        struct.pack_into("=I", p, 0, cid)
        return cobj, bytes(p)

    def _hides_global(self, op: int, payload: bytes) -> bool:
        """The HWC must never bind what we can't translate: such globals, and their removal, are
        kept from it."""
        r = Reader(payload)
        if op == P.WL_REGISTRY_EV_GLOBAL:
            name, interface = r.u(), r.s()
            if interface not in self.schema:
                self.hidden.add(name)
                return True
        elif op == P.WL_REGISTRY_EV_GLOBAL_REMOVE:
            return r.u() in self.hidden
        return False

    def _event_args(self, iface, op: int, p: bytearray) -> bool:
        """Renumber an event's object arguments in place; False if it names an object the HWC
        doesn't know (already gone on its side)."""
        off = 0
        try:
            for arg in iface.events[op]:
                if arg.type == "object":
                    sid = u32(p, off)
                    if sid and sid < SERVER_ID_START:
                        cid = self.s2c.get(sid)
                        if cid is None:
                            return False
                        struct.pack_into("=I", p, off, cid)
                elif arg.type == "new_id":
                    # server-created objects keep their id in both spaces
                    sid = u32(p, off)
                    self.c2s[sid] = sid
                    self.s2c[sid] = sid
                    self.iface[sid] = arg.interface
                off = self._skip(p, off, arg.type)
        except struct.error:
            return False
        return True
