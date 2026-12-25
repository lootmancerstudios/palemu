# SPDX-License-Identifier: GPL-3.0-or-later
"""Cast to TVs: the Chromecasts and Google TVs on the home network, for the devices allowed them.

Devices sit on a network of their own behind the PC (network.py), where the TVs' announcements
(mDNS, multicast on the home network only) never arrive, and the firewall lets them reach no
private address (palemu-net.sh). For the devices with the "cast" setting on, this relay:

- asks the home network for Cast devices itself (_googlecast._tcp.local), now and then and when
  such a device asks; nothing the devices send ever goes out;
- passes the answers that are about Cast, unchanged, on to the devices' network, where their apps
  find the TVs;
- notes each TV's address, as the TV gives it for itself (never an address one host announces for
  another), so the firewall lets those devices reach only those TVs, only on Cast's ports.

The mDNS reading is the little the relay needs (RFC 6762, RFC 1035 names with compression).
"""
import errno
import ipaddress
import json
import select
import socket
import struct
import subprocess
import threading
import time
from typing import Callable, Iterable, Optional

from .util import log

SERVICE = "_googlecast._tcp.local"
GROUP, PORT = "224.0.0.251", 5353
T_A, T_PTR, T_TXT, T_SRV = 1, 12, 16, 33
QR = 0x8000                         # a response
QUERY_EVERY_S = 60                  # the relay's own question to the home network
ASKED_EVERY_S = 5                   # at most this often again when a device asks
TV_KEEP_MIN_S = 600                 # a TV stays this long at least after it was last heard
PACKET_MAX = 9000
# Interfaces that aren't the home network (as palemu-net.sh's other_forwarders): never asked
NOT_HOME = ("lo", "plm", "docker", "br-", "virbr", "lxcbr", "lxdbr", "incusbr", "waydroid", "podman", "cni",
            "flannel", "tailscale", "wg", "tun", "zt", "veth")


# -- mDNS messages ----------------------------------------------------------------------------

def _name(data: bytes, off: int) -> tuple:
    """(the name at off in lower case, the offset after it), following compression pointers."""
    labels, end, jumps = [], None, 0
    while True:
        if off >= len(data):
            raise ValueError("name runs past the packet")
        n = data[off]
        if n & 0xC0 == 0xC0:
            if off + 1 >= len(data):
                raise ValueError("pointer runs past the packet")
            if end is None:
                end = off + 2
            jumps += 1
            if jumps > 64:
                raise ValueError("pointer loop")
            off = ((n & 0x3F) << 8) | data[off + 1]
            continue
        if n & 0xC0:
            raise ValueError("unknown label kind")
        if n == 0:
            return ".".join(labels).lower(), (end if end is not None else off + 1)
        if off + 1 + n > len(data):
            raise ValueError("label runs past the packet")
        labels.append(data[off + 1:off + 1 + n].decode("utf-8", "replace"))
        off += 1 + n


def parse(data: bytes) -> dict:
    """{"response", "questions": [(name, type)], "records": [(name, type, ttl, value)]}: value is
    an A record's address, a PTR's name or an SRV's target, else None. ValueError if damaged."""
    if len(data) < 12:
        raise ValueError("too short")
    _id, flags, qd, an, ns, ar = struct.unpack("!6H", data[:12])
    off, questions, records = 12, [], []
    for _ in range(qd):
        name, off = _name(data, off)
        if off + 4 > len(data):
            raise ValueError("question runs past the packet")
        qtype, _qclass = struct.unpack("!HH", data[off:off + 4])
        questions.append((name, qtype))
        off += 4
    for _ in range(an + ns + ar):
        name, off = _name(data, off)
        if off + 10 > len(data):
            raise ValueError("record runs past the packet")
        rtype, _rclass, ttl, rdlen = struct.unpack("!HHIH", data[off:off + 10])
        off += 10
        if off + rdlen > len(data):
            raise ValueError("record data runs past the packet")
        value = None
        if rtype == T_A and rdlen == 4:
            value = socket.inet_ntoa(data[off:off + 4])
        elif rtype == T_PTR:
            value = _name(data, off)[0]
        elif rtype == T_SRV and rdlen > 6:
            value = _name(data, off + 6)[0]
        records.append((name, rtype, ttl, value))
        off += rdlen
    return {"response": bool(flags & QR), "questions": questions, "records": records}


def query() -> bytes:
    """The relay's one question: which Cast devices are there (PTR, answered by multicast)."""
    qname = b"".join(bytes([len(label)]) + label.encode() for label in SERVICE.split(".")) + b"\0"
    return struct.pack("!6H", 0, 0, 1, 0, 0, 0) + qname + struct.pack("!HH", T_PTR, 1)


def _cast_name(name: str) -> bool:
    return name == SERVICE or name.endswith("." + SERVICE)


def asks_for_cast(msg: dict) -> bool:
    return not msg["response"] and any(_cast_name(n) for n, _t in msg["questions"])


def cast_answer(msg: dict, src: str) -> Optional[tuple]:
    """For an answer about Cast: (src's address if it names itself, or None, whether it says
    goodbye). None if the answer isn't about Cast. Only the answering host's own address counts:
    a host can't name another one (the router, say) as a TV for the firewall to open."""
    if not msg["response"]:
        return None
    cast = [r for r in msg["records"] if _cast_name(r[0]) or (r[1] == T_PTR and r[3] and _cast_name(r[3]))]
    if not cast:
        return None
    targets = {r[3] for r in cast if r[1] == T_SRV and r[3]}
    addrs = [(r[3], r[2]) for r in msg["records"] if r[1] == T_A and (r[0] in targets or not targets)]
    goodbye = all(r[2] == 0 for r in cast)
    if addrs and not any(a == src for a, _ttl in addrs):
        return (None, goodbye)
    return (src, goodbye)


# -- the home network's interfaces ------------------------------------------------------------

def home_addresses(bridge_net: Optional[ipaddress.IPv4Network] = None) -> list:
    """The PC's IPv4 addresses on the home network: interfaces up, with multicast, not the devices'
    bridge, containers' bridges or VPNs."""
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show", "up"], capture_output=True, text=True,
                             timeout=10, check=False).stdout
        links = json.loads(out or "[]")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return []
    found = []
    for link in links:
        name = link.get("ifname", "")
        if name.startswith(NOT_HOME) or "MULTICAST" not in link.get("flags", []):
            continue
        for a in link.get("addr_info", []):
            addr = a.get("local")
            try:
                ip = ipaddress.IPv4Address(addr)
            except ValueError:
                continue
            if bridge_net is None or ip not in bridge_net:
                found.append(str(ip))
    return found


# -- the relay --------------------------------------------------------------------------------

class CastRelay:
    """Runs in a thread of its own while any device has Cast on. on_tvs(tuple of addresses) is
    called from that thread whenever the TVs found change."""

    def __init__(self, bridge_addr: str, bridge_net: str, on_tvs: Callable[[tuple], None],
                 homes: Callable[[], list] = None, clock: Callable[[], float] = time.monotonic):
        self.bridge_addr = bridge_addr
        self.bridge_net = ipaddress.IPv4Network(bridge_net, strict=False)
        self.on_tvs = on_tvs
        self.homes = homes or (lambda: home_addresses(self.bridge_net))
        self.clock = clock
        self.devices = set()
        self.tvs = {}                   # address -> when it is forgotten (clock)
        self.last_query = None
        self.ask_now = threading.Event()
        self.stop_now = threading.Event()
        self.sock = None
        self.thread = None

    # what the daemon calls

    def start(self, devices: Iterable[str]) -> None:
        self.devices = set(devices)
        self.sock = self._socket()
        self.thread = threading.Thread(target=self._run, daemon=True, name="cast-relay")
        self.thread.start()

    def set_devices(self, devices: Iterable[str]) -> None:
        new = set(devices) - self.devices
        self.devices = set(devices)
        if new:
            self.ask_now.set()          # a device just allowed: find the TVs for it now

    def stop(self) -> None:
        self.stop_now.set()
        if self.thread:
            self.thread.join(timeout=5)
        if self.sock:
            self.sock.close()

    def found(self) -> tuple:
        return tuple(sorted(self.tvs))

    # the work

    def _socket(self) -> socket.socket:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)    # beside avahi, if it runs
        s.bind(("", PORT))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)     # as mDNS requires
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
        self._listen(s, self.homes())
        return s

    def _listen(self, sock: socket.socket, homes: list) -> None:
        """Hear the devices' network and the home networks. Asked again before each question: a
        network can come later (Wi-Fi after the start, a dock)."""
        for addr in [self.bridge_addr] + homes:
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                socket.inet_aton(GROUP) + socket.inet_aton(addr))
            except OSError as e:
                if e.errno != errno.EADDRINUSE:         # that one is heard already
                    log.warning("cast: can't listen on %s: %s", addr, e)

    def _run(self) -> None:
        while not self.stop_now.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - one bad packet or a vanished interface must not end it
                log.exception("cast relay")
                time.sleep(1)

    def tick(self, wait: float = 1.0) -> None:
        now = self.clock()
        if self.ask_now.is_set() or self.last_query is None or now - self.last_query >= QUERY_EVERY_S:
            self.ask_now.clear()
            self.last_query = now
            homes = self.homes()
            self._listen(self.sock, homes)
            for addr in homes:
                self._send(addr, query())
        self._expire(now)
        ready, _, _ = select.select([self.sock], [], [], wait)
        if ready:
            data, (src, _port) = self.sock.recvfrom(PACKET_MAX)
            for side, payload in self.handle(data, src, now):
                if side == "devices":
                    self._send(self.bridge_addr, payload)

    def handle(self, data: bytes, src: str, now: float) -> list:
        """What one packet leads to: [("devices", packet)] to pass on to the devices' network."""
        try:
            msg = parse(data)
            ip = ipaddress.IPv4Address(src)
        except ValueError:
            return []
        if ip in self.bridge_net:
            # a device asking: only one allowed Cast, and only to ask the home network again soon
            if src in self.devices and asks_for_cast(msg) and \
                    (self.last_query is None or now - self.last_query >= ASKED_EVERY_S):
                self.ask_now.set()
            return []
        answer = cast_answer(msg, src)
        if answer is None:
            return []
        tv, goodbye = answer
        if tv is not None:
            ttl = max((r[2] for r in msg["records"] if _cast_name(r[0])), default=0)
            changed = (tv in self.tvs) == goodbye
            if goodbye:
                self.tvs.pop(tv, None)
            else:
                self.tvs[tv] = now + max(2 * ttl, TV_KEEP_MIN_S)
            if changed:
                self.on_tvs(self.found())
        return [("devices", data)]

    def _expire(self, now: float) -> None:
        gone = [tv for tv, until in self.tvs.items() if until <= now]
        for tv in gone:
            del self.tvs[tv]
        if gone:
            self.on_tvs(self.found())

    def _send(self, addr: str, payload: bytes) -> None:
        try:
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(addr))
            self.sock.sendto(payload, (GROUP, PORT))
        except OSError as e:
            log.debug("cast: can't send on %s: %s", addr, e)
