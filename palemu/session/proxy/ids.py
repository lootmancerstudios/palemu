# SPDX-License-Identifier: GPL-3.0-or-later
"""Object ids between the HWC's id space and the compositor's."""
import struct
import sys
from .. import wlproto as P
from ..wlproto import HEADER
from ..wlproto import Reader
from .common import HIDDEN, SERVER_ID_START, TRACE


class Translator:
    """Maps object ids between the HWC's id space ("client space", which also
    holds the proxy's own objects at MY_ID_BASE+) and the compositor's.

    libwayland-server only accepts new client ids that extend its map
    contiguously, so every object gets a compositor id allocated here, in the
    order messages are actually sent. Server-created ids (>= 0xff000000) are
    the same in both spaces. Globals whose protocol is unknown are hidden from
    the HWC, so every message it can send is translatable.
    """

    def __init__(self, schema, log=None):
        self.schema = schema
        self.c2s = {1: 1}
        self.s2c = {1: 1}
        self.iface = {1: "wl_display"}       # client-space id -> interface
        self.top = 2                          # next never-used compositor id
        self.free = []                        # compositor ids released by delete_id
        self.hidden = set()                   # hidden global names
        self.dead = set()                     # client ids destroyed, until the compositor's delete_id
        self.log = log or (lambda m: None)

    def _alloc(self):
        if self.free:
            return self.free.pop()
        i = self.top
        self.top += 1
        return i

    def _bind_new(self, cid, iface):
        sid = self._alloc()
        self.c2s[cid] = sid
        self.s2c[sid] = cid
        self.iface[cid] = iface
        return sid

    @staticmethod
    def _skip(p, off, kind):
        if kind in ("int", "uint", "fixed", "object", "new_id"):
            return off + 4
        if kind in ("string", "array"):
            (n,) = struct.unpack_from("=I", p, off)
            return off + 4 + ((n + 3) & ~3)
        return off            # fd: out of band

    def request_fds(self, obj, op):
        """How many fds a client request carries (they travel out of band)."""
        iface = self.schema.get(self.iface.get(obj))
        if iface is None or op >= len(iface.requests):
            return 0
        return sum(1 for a in iface.requests[op] if a.type == "fd")

    def request(self, data):
        """Client-space request -> compositor-space bytes, or None to drop."""
        obj, word = HEADER.unpack_from(data)
        op = word & 0xffff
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
        off = 8
        # New ids are mapped only once every argument translated: a dropped request mustn't take a
        # compositor id, or the next one skips it ("invalid new id") or names a phantom object
        binds = []
        try:
            for arg in iface.requests[op]:
                t = arg.type
                if t == "object":
                    (cid,) = struct.unpack_from("=I", p, off)
                    if cid:
                        sid = self.c2s.get(cid)
                        if sid is None or cid in self.dead:
                            self.log("dropping {}.{}: {} object argument {}".format(
                                iface.name, op, "destroyed" if sid is not None else "unknown", cid))
                            return None
                        struct.pack_into("=I", p, off, sid)
                elif t == "new_id":
                    if arg.interface is None:          # wl_registry.bind: string iface, uint version, new id
                        (n,) = struct.unpack_from("=I", p, off)
                        name = bytes(p[off + 4:off + 4 + n - 1]).decode("utf-8", "replace")
                        off += 4 + ((n + 3) & ~3) + 4
                        (cid,) = struct.unpack_from("=I", p, off)
                        binds.append((off, cid, name))
                    else:
                        (cid,) = struct.unpack_from("=I", p, off)
                        binds.append((off, cid, arg.interface))
                off = self._skip(p, off, t)
        except struct.error:
            return None
        for off, cid, name in binds:
            struct.pack_into("=I", p, off, self._bind_new(cid, name))
        if op in iface.destructors and obj < SERVER_ID_START:
            self.dead.add(obj)                  # until delete_id frees the id
        if TRACE:
            self._trace_request(iface, op, sobj, bytes(p))
        return bytes(p)

    def _trace_request(self, iface, op, sobj, p):
        """PALEMU_PROXY_TRACE: a request as the compositor gets it, with its object arguments."""
        objs, off = [], 8
        try:
            for i, arg in enumerate(iface.requests[op]):
                if arg.type in ("object", "new_id") and arg.interface is not None:
                    (v,) = struct.unpack_from("=I", p, off)
                    objs.append("{}{}:{}={}".format("+" if arg.type == "new_id" else "", i, arg.interface, v))
                off = self._skip(p, off, arg.type)
        except struct.error:
            pass
        sys.stderr.write("c2s {}@{}.{} {}\n".format(iface.name, sobj, iface.request_names[op], " ".join(objs)))

    def event(self, obj, op, payload):
        """Compositor-space event -> (client obj, client payload), or None to drop."""
        cobj = obj if obj >= SERVER_ID_START else self.s2c.get(obj)
        iface = self.schema.get(self.iface.get(cobj)) if cobj is not None else None
        if iface is None or op >= len(iface.events):
            return None
        p = bytearray(payload)
        if iface.name == "wl_display" and op == P.WL_DISPLAY_EV_DELETE_ID:
            (sid,) = struct.unpack_from("=I", p, 0)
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
        if iface.name == "wl_registry":
            r = Reader(payload)
            if op == P.WL_REGISTRY_EV_GLOBAL:
                name, gi = r.u(), r.s()
                if gi not in self.schema:
                    self.hidden.add(name)      # the HWC must never bind what we cannot translate
                    return HIDDEN
            elif op == P.WL_REGISTRY_EV_GLOBAL_REMOVE and r.u() in self.hidden:
                return HIDDEN
        off = 0
        try:
            for arg in iface.events[op]:
                t = arg.type
                if t == "object":
                    (sid,) = struct.unpack_from("=I", p, off)
                    if sid and sid < SERVER_ID_START:
                        cid = self.s2c.get(sid)
                        if cid is None:
                            return None
                        struct.pack_into("=I", p, off, cid)
                elif t == "new_id":
                    (sid,) = struct.unpack_from("=I", p, off)
                    # server-created objects keep their id in both spaces
                    self.c2s[sid] = sid
                    self.s2c[sid] = sid
                    self.iface[sid] = arg.interface
                off = self._skip(p, off, t)
        except struct.error:
            return None
        return cobj, bytes(p)


# -- protocol state ---------------------------------------------------------------
