# SPDX-License-Identifier: GPL-3.0-or-later
"""data/palemu-net.sh: devices reach the internet, never the home network, and a refresh never
leaves a moment without the rules."""
import os
import subprocess
import tempfile
import threading
import unittest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "..", "data", "palemu-net.sh")
PRIVATE = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "224.0.0.0/4")


def net(*args, env=None, path=None):
    e = {"PATH": path or os.environ["PATH"], "PLM_ADDR": "10.77.0.1", "PLM_NETWORK": "10.77.0.0/24"}
    e.update(env or {})
    return subprocess.run(["sh", SCRIPT] + list(args), env=e, capture_output=True, text=True, timeout=30)


class RulesTest(unittest.TestCase):
    def test_iptables_rejects_private_addresses_before_letting_the_rest_out(self):
        lines = net("rules", "iptables").stdout.splitlines()
        out = lines.index("-A PLM-FORWARD -i plm0 -j ACCEPT")
        for n in PRIVATE:
            self.assertLess(lines.index("-A PLM-FORWARD -i plm0 -d {} -j REJECT".format(n)), out)
        # between devices is decided first, by isolation
        self.assertLess(lines.index("-A PLM-FORWARD -i plm0 -o plm0 -j DROP"), out)
        self.assertIn("-A PLM-INPUT -d 10.77.0.1 -p udp --dport 53 -j ACCEPT", lines)
        self.assertIn("-A PLM-INPUT -p udp --dport 67 -j ACCEPT", lines)     # DHCP asks by broadcast
        self.assertEqual(lines.count("COMMIT"), 2)

    def test_nft_too(self):
        text = net("rules", "nft").stdout
        rule = next(line for line in text.splitlines() if "reject" in line)
        self.assertIn("iifname plm0 ip daddr {", rule)
        for n in PRIVATE:
            self.assertIn(n, rule)
        self.assertLess(text.index("reject"), text.index("forward iifname plm0 accept"))
        self.assertIn("ip daddr 10.77.0.1 udp dport 53 accept", text)


class CastRulesTest(unittest.TestCase):
    """Devices with Cast to TVs on reach the TVs found, on Cast's ports; nothing else of the home
    network, and the others nothing of it."""
    CAST = {"PLM_CAST_DEVICES": "10.77.0.11", "PLM_CAST_TVS": "192.168.86.30 192.168.86.31"}

    def test_iptables(self):
        lines = net("rules", "iptables", env=self.CAST).stdout.splitlines()
        first_reject = min(i for i, line in enumerate(lines) if "-j REJECT" in line)
        for tv in ("192.168.86.30", "192.168.86.31"):
            tcp = "-A PLM-FORWARD -i plm0 -s 10.77.0.11 -d {} -p tcp -m multiport --dports 8008,8009,8443 " \
                  "-j ACCEPT".format(tv)
            self.assertLess(lines.index(tcp), first_reject)
            self.assertLess(lines.index("-A PLM-FORWARD -i plm0 -s 10.77.0.11 -d {} -p udp -j ACCEPT".format(tv)),
                            first_reject)
        self.assertIn("-A PLM-INPUT -s 10.77.0.11 -d 224.0.0.251 -p udp --dport 5353 -j ACCEPT", lines)
        self.assertEqual(sum("ACCEPT" in line and "-s 10.77.0." in line for line in lines), 5)

    def test_nft(self):
        text = net("rules", "nft", env=self.CAST).stdout
        self.assertIn("forward iifname plm0 ip saddr { 10.77.0.11 } ip daddr { 192.168.86.30, 192.168.86.31 } "
                      "tcp dport { 8008, 8009, 8443 } accept", text)
        self.assertLess(text.index("meta l4proto udp accept"), text.index("reject"))
        self.assertIn("input iifname plm0 ip saddr { 10.77.0.11 } ip daddr 224.0.0.251 udp dport 5353 accept", text)

    def test_nothing_without_it(self):
        for backend in ("iptables", "nft"):
            out = net("rules", backend, env={"PLM_CAST_TVS": "192.168.86.30"}).stdout
            self.assertNotIn("192.168.86.30", out)
            self.assertNotIn("5353", out)


class RefreshTest(unittest.TestCase):
    """A device start refreshes the rules a reload of the host's firewall may have dropped."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(subprocess.run, ["rm", "-rf", self.tmp])
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.log = os.path.join(self.tmp, "log")
        self.fake("iptables", 'echo "iptables $*" >> "$LOG"\n'
                              'case " $* " in *" -C "*|*" -D "*) exit 1 ;; *" -V "*) echo "iptables v1.8 (legacy)" ;; esac')
        self.fake("firewall-cmd", "exit 1")
        self.run_dir = os.path.join(self.tmp, "run")
        os.makedirs(self.run_dir)
        open(os.path.join(self.run_dir, "network_up"), "w").close()

    def fake(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, 0o755)

    def refresh(self):
        # the bridge must exist for a refresh: lo stands in for it
        return net("refresh", path=self.bin + ":/usr/bin:/bin",
                   env={"LOG": self.log, "PLM_VARRUN": self.run_dir, "PLM_BRIDGE": "lo", "PLM_USE_NFT": "false"})

    def test_chains_are_replaced_in_one_step(self):
        self.fake("iptables-restore", 'echo "restore $*" >> "$LOG"; cat >> "$LOG"')
        r = self.refresh()
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.log) as f:
            log = f.read()
        self.assertIn("restore -w --noflush", log)
        self.assertIn("-A PLM-FORWARD -i lo -d 192.168.0.0/16 -j REJECT", log)
        for gap in (" -F PLM-", " -X PLM-", " -D INPUT -i lo -j PLM-INPUT"):
            self.assertNotIn(gap, log)                  # never emptied or unhooked first

    def test_a_refresh_that_fails_says_so(self):
        self.fake("iptables-restore", "cat > /dev/null; exit 1")
        r = self.refresh()
        self.assertEqual(r.returncode, 1)
        self.assertIn("couldn't put palemu's firewall rules back", r.stderr)


class EnsureUpTest(unittest.TestCase):
    def test_a_device_doesn_t_start_without_its_rules(self):
        from unittest import mock
        from palemu.daemon import network
        from palemu.daemon.util import CommandError
        n = network.Network.__new__(network.Network)
        n.cfg, n.lock, n.blockers = mock.Mock(), threading.Lock(), []
        n.cfg.env.return_value = {}
        failed = CommandError("sh /usr/lib/palemu/palemu-net.sh refresh failed (1)")
        with mock.patch.object(n, "is_up", return_value=True), mock.patch.object(n, "write_hosts"), \
                mock.patch.object(n, "_dnsmasq_reload"), mock.patch.object(n, "sync_firewall") as sync, \
                mock.patch.object(network, "run", side_effect=failed):
            with self.assertRaises(CommandError):
                n.ensure_up([])
        sync.assert_not_called()


class SetCastTest(unittest.TestCase):
    def network(self):
        from unittest import mock
        from palemu.daemon import network
        n = network.Network.__new__(network.Network)
        n.cfg, n.lock, n.cast = mock.Mock(), threading.Lock(), ((), ())
        n.cfg.env.return_value = {"PLM_BRIDGE": "plm0"}
        return network, n

    def test_the_rules_follow_only_a_change(self):
        from unittest import mock
        network, n = self.network()
        with mock.patch.object(n, "is_up", return_value=True), mock.patch.object(network, "run") as run:
            self.assertTrue(n.set_cast(["10.77.0.12", "10.77.0.11"], ["192.168.86.30"]))
            self.assertFalse(n.set_cast(["10.77.0.11", "10.77.0.12"], ["192.168.86.30"]))     # the same
        run.assert_called_once()
        env = run.call_args.kwargs["env"]
        self.assertEqual((env["PLM_CAST_DEVICES"], env["PLM_CAST_TVS"]), ("10.77.0.11 10.77.0.12", "192.168.86.30"))
        with self.assertRaises(ValueError):
            n.set_cast(["10.77.0.11; rm -rf /"], [])                # addresses only, into the script

    def test_a_failed_refresh_is_tried_again(self):
        from unittest import mock
        from palemu.daemon.util import CommandError
        network, n = self.network()
        with mock.patch.object(n, "is_up", return_value=True), \
                mock.patch.object(network, "run", side_effect=CommandError("refresh failed")):
            with self.assertRaises(CommandError):
                n.set_cast(["10.77.0.11"], ["192.168.86.30"])
        self.assertEqual(n.cast, ((), ()))


if __name__ == "__main__":
    unittest.main()
