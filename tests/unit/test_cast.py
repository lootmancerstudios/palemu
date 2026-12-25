# SPDX-License-Identifier: GPL-3.0-or-later
"""Cast to TVs (daemon/cast.py): what the relay reads, passes on, asks and remembers."""
import errno
import socket
import struct
import unittest
from unittest import mock

from palemu.daemon import cast

TV = "192.168.86.30"
SERVICE = "_googlecast._tcp.local"


def name(n: str) -> bytes:
    return b"".join(bytes([len(p)]) + p.encode() for p in n.split(".")) + b"\0"


def record(owner: bytes, rtype: int, ttl: int, rdata: bytes) -> bytes:
    return owner + struct.pack("!HHIH", rtype, 0x8001, ttl, len(rdata)) + rdata


def chromecast_answer(addr: str = TV, ttl: int = 120, extra_a: str = None) -> bytes:
    """What a Google TV answers: PTR, then SRV, TXT and A, the instance's name compressed."""
    head = struct.pack("!6H", 0, 0x8400, 0, 1, 0, 3)
    svc = name(SERVICE)                                   # the PTR's owner, at offset 12
    inst_label = b"\x1fGoogle-TV-0123456789abcdef01234"
    ptr_rdata = inst_label + b"\xc0\x0c"                  # <instance>._googlecast._tcp.local
    ptr = record(svc, cast.T_PTR, ttl, ptr_rdata)
    inst_off = 12 + len(svc) + 10                         # where ptr_rdata starts
    inst_ptr = struct.pack("!H", 0xC000 | inst_off)
    host = name("abcd1234.local")
    srv = record(inst_ptr, cast.T_SRV, ttl, struct.pack("!HHH", 0, 0, 8009) + host)
    txt = record(inst_ptr, cast.T_TXT, ttl, b"\x07fn=Lounge")
    a = record(host, cast.T_A, ttl, socket.inet_aton(addr))
    out = head + ptr + srv + txt + a
    if extra_a:
        out = out[:10] + struct.pack("!H", 4) + out[12:] + record(name("router.local"), cast.T_A, ttl,
                                                                   socket.inet_aton(extra_a))
    return out


class MessageTest(unittest.TestCase):
    def test_a_google_tv_s_answer(self):
        msg = cast.parse(chromecast_answer())
        self.assertTrue(msg["response"])
        kinds = {(r[1], r[3]) for r in msg["records"]}
        self.assertIn((cast.T_PTR, "google-tv-0123456789abcdef01234." + SERVICE), kinds)
        self.assertIn((cast.T_SRV, "abcd1234.local"), kinds)
        self.assertIn((cast.T_A, TV), kinds)
        self.assertEqual(cast.cast_answer(msg, TV), (TV, False))

    def test_the_relay_s_question(self):
        msg = cast.parse(cast.query())
        self.assertFalse(msg["response"])
        self.assertEqual(msg["questions"], [(SERVICE, cast.T_PTR)])
        self.assertEqual(msg["records"], [])
        self.assertTrue(cast.asks_for_cast(msg))

    def test_damaged_packets_are_refused(self):
        for bad in (b"", b"\0" * 11, struct.pack("!6H", 0, 0, 1, 0, 0, 0) + b"\x05ab",
                    struct.pack("!6H", 0, 0, 1, 0, 0, 0) + b"\xc0\x0c"):          # a pointer to itself
            with self.assertRaises(ValueError):
                cast.parse(bad)

    def test_a_host_can_only_name_itself(self):
        """A host on the network can't have the firewall opened to another one (the router)."""
        msg = cast.parse(chromecast_answer(addr="192.168.86.1"))
        self.assertEqual(cast.cast_answer(msg, TV), (None, False))
        printer = struct.pack("!6H", 0, 0x8400, 0, 1, 0, 0) + record(name("_ipp._tcp.local"), cast.T_PTR, 120,
                                                                     name("printer._ipp._tcp.local"))
        self.assertIsNone(cast.cast_answer(cast.parse(printer), "192.168.86.9"))


class RelayTest(unittest.TestCase):
    def relay(self):
        seen = []
        r = cast.CastRelay("192.168.241.1", "192.168.241.0/24", seen.append, homes=lambda: ["192.168.86.46"],
                           clock=lambda: 1000.0)
        r.devices = {"192.168.241.11"}
        return r, seen

    def test_cast_answers_reach_the_devices_and_open_the_tv(self):
        r, seen = self.relay()
        out = r.handle(chromecast_answer(), TV, 1000.0)
        self.assertEqual(out, [("devices", chromecast_answer())])
        self.assertEqual(r.found(), (TV,))
        self.assertEqual(seen, [(TV,)])
        r.handle(chromecast_answer(), TV, 1001.0)                 # heard again: no change to tell
        self.assertEqual(len(seen), 1)

    def test_nothing_else_is_passed_on(self):
        r, _ = self.relay()
        printer = struct.pack("!6H", 0, 0x8400, 0, 1, 0, 0) + record(name("_ipp._tcp.local"), cast.T_PTR, 120,
                                                                     name("printer._ipp._tcp.local"))
        self.assertEqual(r.handle(printer, "192.168.86.9", 1000.0), [])
        self.assertEqual(r.handle(b"junk", TV, 1000.0), [])
        self.assertEqual(r.found(), ())

    def test_goodbye_and_expiry(self):
        r, seen = self.relay()
        r.handle(chromecast_answer(ttl=120), TV, 1000.0)
        r.handle(chromecast_answer(ttl=0), TV, 1001.0)            # the TV went off
        self.assertEqual(r.found(), ())
        r.handle(chromecast_answer(ttl=120), TV, 1002.0)
        r._expire(1002.0 + cast.TV_KEEP_MIN_S + 1)                # not heard for a while
        self.assertEqual(r.found(), ())
        self.assertEqual(seen[-1], ())

    def test_devices_only_make_it_ask_never_send_out(self):
        r, _ = self.relay()
        r.last_query = 900.0
        self.assertEqual(r.handle(cast.query(), "192.168.241.12", 1000.0), [])     # not allowed Cast
        self.assertFalse(r.ask_now.is_set())
        self.assertEqual(r.handle(cast.query(), "192.168.241.11", 1000.0), [])
        self.assertTrue(r.ask_now.is_set())
        r.ask_now.clear()
        r.last_query = 998.0                                       # asked a moment ago
        r.handle(cast.query(), "192.168.241.11", 1000.0)
        self.assertFalse(r.ask_now.is_set())
        # a device's own answer (its services) never counts as a TV
        r.handle(chromecast_answer(addr="192.168.241.11"), "192.168.241.11", 1000.0)
        self.assertEqual(r.found(), ())

    def test_what_goes_where(self):
        r, _ = self.relay()
        sock = mock.Mock()
        r.sock = sock
        sent = []
        sock.setsockopt.side_effect = lambda *a: sent.append(("if", socket.inet_ntoa(a[2]))) \
            if a[1] == socket.IP_MULTICAST_IF else None
        sock.sendto.side_effect = lambda data, to: sent.append(("send", data, to))
        sock.recvfrom.return_value = (chromecast_answer(), (TV, 5353))
        with mock.patch.object(cast.select, "select", return_value=([sock], [], [])):
            r.tick()
        self.assertEqual(sent, [("if", "192.168.86.46"), ("send", cast.query(), (cast.GROUP, cast.PORT)),
                                ("if", "192.168.241.1"), ("send", chromecast_answer(), (cast.GROUP, cast.PORT))])


class HomeAddressesTest(unittest.TestCase):
    def test_the_home_network_only(self):
        links = ('[{"ifname":"lo","flags":["LOOPBACK","UP"],"addr_info":[{"local":"127.0.0.1"}]},'
                 '{"ifname":"wlan0","flags":["BROADCAST","MULTICAST","UP"],"addr_info":[{"local":"192.168.86.46"}]},'
                 '{"ifname":"plm0","flags":["BROADCAST","MULTICAST","UP"],"addr_info":[{"local":"192.168.241.1"}]},'
                 '{"ifname":"tailscale0","flags":["MULTICAST","UP"],"addr_info":[{"local":"100.117.1.2"}]},'
                 '{"ifname":"docker0","flags":["BROADCAST","MULTICAST","UP"],"addr_info":[{"local":"172.17.0.1"}]}]')
        with mock.patch.object(cast.subprocess, "run", return_value=mock.Mock(stdout=links)):
            self.assertEqual(cast.home_addresses(), ["192.168.86.46"])



class LateNetworkTest(unittest.TestCase):
    def test_a_network_that_comes_later_is_heard_too(self):
        homes, joined = [], set()
        r = cast.CastRelay("192.168.241.1", "192.168.241.0/24", mock.Mock(), homes=lambda: list(homes),
                           clock=lambda: 1000.0)

        def setsockopt(_level, option, value):
            if option == socket.IP_ADD_MEMBERSHIP:
                addr = socket.inet_ntoa(value[4:])
                if addr in joined:
                    raise OSError(errno.EADDRINUSE, "Address already in use")
                joined.add(addr)
        r.sock = mock.Mock()
        r.sock.setsockopt.side_effect = setsockopt
        with mock.patch.object(cast.select, "select", return_value=([], [], [])), \
                mock.patch.object(cast.log, "warning") as warned:
            r.tick()
            homes.append("192.168.86.46")           # Wi-Fi is up now
            r.last_query = None
            r.tick()
            self.assertEqual(joined, {"192.168.241.1", "192.168.86.46"})
            r.last_query = None
            r.tick()                                # already heard: nothing to say
        warned.assert_not_called()

if __name__ == "__main__":
    unittest.main()
