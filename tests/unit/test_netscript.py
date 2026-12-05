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


if __name__ == "__main__":
    unittest.main()
