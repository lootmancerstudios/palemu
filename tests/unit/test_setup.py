# SPDX-License-Identifier: GPL-3.0-or-later
"""scripts/setup.sh on a pretend Ubuntu 24.04 (and 25.10 and 26.04).

The script itself runs, in a sandbox (bwrap) where the system's name, its GPU and its kernel are
stand-ins, and every command that would change something only writes down what it was asked. What
setup may never do to a computer is checked here: remove a package, update what is installed, or
bring in a kernel or a graphics driver that wasn't asked for.
"""
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SETUP = ROOT / "scripts" / "setup.sh"

GA = "6.8.0-151-generic"                # Ubuntu 24.04's first kernel line
HWE = "7.0.0-44.44~24.04.1"             # and its newer one
DESKTOP = """python3 python3-dbus python3-gi python3-gi-cairo python3-cairo libepoxy0 libgbm1
    gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-rsvg-2.0 gir1.2-pango-1.0 iproute2 iptables openssl pkexec
    dnsmasq-base linux-image-generic linux-modules-extra-""" + GA
CANDIDATES = {"linux-image-generic-hwe-24.04": HWE,
              "linux-modules-nvidia-580-generic-hwe-24.04": HWE,
              "linux-modules-nvidia-580-open-generic-hwe-24.04": HWE,
              "linux-modules-nvidia-470-generic-hwe-24.04": "6.11.0-29.29~24.04.1+3",
              "linux-modules-extra-" + GA: "6.8.0-151.151"}
SIM = """NOTE: This is only a simulation!
Inst libglibutil (1.0.80 mrcyjanek:noble [amd64])
Inst libgbinder (1.1.45 mrcyjanek:noble [amd64])
Inst waydroid (1.6.3 mrcyjanek:noble [all])
Conf waydroid (1.6.3 mrcyjanek:noble [all])
"""
SIM_KERNEL = """Inst linux-modules-7.0.0-44-generic (7.0.0-44.44~24.04.1 Ubuntu:24.04/noble-updates [amd64])
Inst linux-image-7.0.0-44-generic (7.0.0-44.44~24.04.1 Ubuntu:24.04/noble-updates [amd64])
Inst linux-modules-nvidia-580-7.0.0-44-generic (7.0.0-44.44~24.04.1 Ubuntu:24.04/noble-updates [amd64])
Inst linux-generic-hwe-24.04 (7.0.0-44.44~24.04.1 Ubuntu:24.04/noble-updates [amd64])
"""

STAND_INS = {
    # what runs as root: written down, and only the stand-ins below ever run
    "sudo": r'''[ "$1" = true ] || [ "$1" = -n ] && exit 0    # asking for, and keeping, the password
[ "$1" != env ] || { shift; while [ "${1#*=}" != "$1" ]; do shift; done; }
echo "$*" >> "$T/log"
case "$1" in
    tee) cat >> "$T/written" ;;
    apt-get) shift; exec apt-get "$@" ;;
    modprobe) [ -f "$T/modules-extra" ] || exit 1
              printf 'nodev\tbinder\n' >> /proc/filesystems ;;
esac
exit 0''',
    "apt-get": r'''sim=0
for a in "$@"; do [ "$a" = -s ] && sim=1; done
case " $* " in
    *" update "*) [ ! -f "$T/fail.update" ] || exit 100; exit 0 ;;
    *" linux-generic-hwe-"*) kind=kernel ;;
    *" linux-modules-extra-"*) kind=extra ;;
    *) kind=main ;;
esac
if [ "$sim" = 1 ]; then cat "$T/sim.$kind" 2>/dev/null; exit 0; fi
[ ! -f "$T/fail.$kind" ] || exit 100
[ "$kind" != extra ] || : > "$T/modules-extra"
[ "$kind" != main ] || : > "$T/lxc-net"      # Ubuntu's lxc switches its bridge on
exit 0''',
    "apt-cache": r'''v="$(awk -v p="$2" '$1 == p {print $2}' "$T/candidates")"
case "$1" in
    policy) printf '%s:\n  Installed: (none)\n  Candidate: %s\n' "$2" "${v:-(none)}" ;;
    show) [ -n "$v" ] ;;
esac''',
    "dpkg-query": r'''case "$2" in
    '-f=${Status}') grep -qxF -- "$3" "$T/installed" && printf 'install ok installed' ;;
    *) while read -r p; do
           # shellcheck disable=SC2254
           case "$p" in $3) echo "$p install ok installed" ;; esac
       done < "$T/installed" ;;
esac''',
    "dpkg": "exit 0",
    "df": r'''free="$(cat "$T/free-kb" 2>/dev/null || echo 500000000)"
[ "$2" != /boot ] || free="$(cat "$T/boot-kb")"
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 1 1 %s 1%% %s\n' "$free" "$2"''',
    "uname": r'''if [ "$1" = -m ]; then echo x86_64; else cat "$T/kernel"; fi''',
    "modinfo": r'''[ -f "$T/modinfo-binder" ]''',
    "systemctl": r'''case "$1 $2" in
    "is-enabled waydroid-container") echo enabled ;;
    "is-enabled lxc-net") [ -f "$T/lxc-net" ] && echo enabled || echo not-found ;;
esac''',
    "curl": r'''echo key > "$4"''',
    "gpg": r'''if [ -f "$T/gpg-keys" ]; then cat "$T/gpg-keys"; else
    echo "pub:-:4096:1:0E406D181DCEE19C:1691020800:::-:::scESC::::::23::0:"
    echo "fpr:::::::::7CE0331F71E0A238BB1002D70E406D181DCEE19C:"
fi''',
    "waydroid": r'''echo "waydroid $*" >> "$T/log"''',
    "pacman": r'''case "$1" in
    -Qu) cat "$T/pacman-waiting" 2>/dev/null; exit ;;
    -Qq) grep -qxF -- "$2" "$T/pacman-has" 2>/dev/null; exit ;;
esac
echo "pacman $*" >> "$T/log"''',
    "palemu": r'''case "$1" in
    selftest) echo "palemu $*" >> "$T/log"
              rc="$(cat "$T/selftest" 2>/dev/null || echo 0)"
              echo "Starting Android: a first start takes a minute or two..."
              case "$rc" in
                  0) echo "Android started and drew its screen." ;;
                  2) echo "no desktop session here to start Android in (run this from your desktop)" ;;
                  *) echo "Android started, but its screen stayed blank: the graphics driver drew nothing."
                     echo "To get help, send the file this makes:  palemu report" ;;
              esac
              exit "$rc" ;;
    *) printf 'ID NAME\n1 Account\n' ;;
esac''',
}


def sandbox_works() -> bool:
    if not shutil.which("bwrap") or not os.path.isdir("/sys/class/drm"):
        return False
    return subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "true"],
                          capture_output=True).returncode == 0


@unittest.skipUnless(sandbox_works(), "needs bwrap")
class SetupBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = pathlib.Path(tmp.name)
        (self.t / "bin").mkdir()
        (self.t / "home").mkdir()
        for name, body in STAND_INS.items():
            f = self.t / "bin" / name
            f.write_text("#!/bin/sh\n" + body + "\n")
            f.chmod(0o755)
        (self.t / "os-release").write_text('ID=ubuntu\nVERSION_CODENAME=noble\nPRETTY_NAME="Ubuntu 24.04.4 LTS"\n')
        (self.t / "log").write_text("")
        (self.t / "sim.main").write_text(SIM)
        (self.t / "sim.kernel").write_text(SIM_KERNEL)
        (self.t / "sim.extra").write_text("Inst linux-modules-extra-{0} (6.8.0-151.151 Ubuntu [amd64])\n".format(GA))
        (self.t / "candidates").write_text("".join("{} {}\n".format(*c) for c in CANDIDATES.items()))

    def run_setup(self, *args, gpu="amdgpu", kernel=GA, installed="", desktop=DESKTOP, binder=True, boot_mb=2000,
                  answers="y\n", drm=(), nvidiactl=True):
        """drm: more of /sys/class/drm, as (name, driver) for a card or render node, or
        (card-connector, "connected" or "disconnected") for a screen's port."""
        t = self.t
        (t / "installed").write_text("\n".join((desktop + " " + installed).split()) + "\n")
        (t / "kernel").write_text(kernel + "\n")
        (t / "boot-kb").write_text(str(boot_mb * 1024))
        (t / "filesystems").write_text("nodev\tsysfs\n\text4\n" + ("nodev\tbinder\n" if binder else ""))
        driver = t / "drivers" / gpu
        driver.mkdir(parents=True, exist_ok=True)
        cmd = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
               "--bind", str(t), str(t), "--ro-bind", str(t / "os-release"), "/etc/os-release",
               "--bind", str(t / "filesystems"), "/proc/filesystems",
               "--tmpfs", "/sys/class/drm", "--dir", "/sys/class/drm/card0/device",
               "--symlink", str(driver), "/sys/class/drm/card0/device/driver"]
        for name, what in drm:
            if "-" in name:
                (t / name).write_text(what + "\n")
                cmd += ["--dir", "/sys/class/drm/" + name, "--ro-bind", str(t / name), "/sys/class/drm/{}/status".format(name)]
            else:
                (t / "drivers" / what).mkdir(parents=True, exist_ok=True)
                cmd += ["--dir", "/sys/class/drm/{}/device".format(name),
                        "--symlink", str(t / "drivers" / what), "/sys/class/drm/{}/device/driver".format(name)]
        if gpu == "nvidia" and nvidiactl:
            cmd += ["--ro-bind", "/dev/null", "/dev/nvidiactl"]
        for hidden in ("/var/lib/waydroid", "/var/lib/palemu", "/etc/apt", "/etc/timeshift", "/etc/snapper"):
            if os.path.isdir(hidden):
                cmd += ["--tmpfs", hidden]
        if (t / "apt").is_dir():                # an apt set up already, in place of none
            if not os.path.isdir("/etc/apt"):   # (a PC without apt has nowhere to put it)
                cmd[4:4] = ["--overlay-src", "/etc", "--tmp-overlay", "/etc"]
            cmd += ["--ro-bind", str(t / "apt"), "/etc/apt"]
        if (t / "waydroid").is_dir():           # Android's images, there already
            cmd += ["--ro-bind", str(t / "waydroid"), "/var/lib/waydroid"]
        env = {"PATH": "{}/bin:/usr/bin:/bin".format(t), "T": str(t), "HOME": str(t / "home"),
               "XDG_SESSION_TYPE": "wayland"}
        r = subprocess.run(cmd + ["sh", str(SETUP)] + list(args), input=answers, env=env, capture_output=True,
                           text=True, timeout=120)
        self.out = r.stdout + r.stderr
        self.log = (t / "log").read_text()
        return r.returncode

    def installs(self) -> list:
        """The packages apt was told to install, in order."""
        out = []
        for line in self.log.splitlines():
            m = re.match(r"apt-get .*? install (.*)", line)
            if m:
                out += [a for a in m.group(1).split() if not a.startswith("-")]
        return out


class PackagesTest(SetupBase):
    def test_only_what_is_missing_is_installed(self):
        """Naming an installed package would update it: Mesa, with libgbm1."""
        self.assertEqual(self.run_setup(), 0, self.out)
        got = self.installs()
        self.assertIn("waydroid", got)
        self.assertIn("weston", got)
        for there in DESKTOP.split():
            self.assertNotIn(there, got)
        self.assertNotIn("curl", got)           # wget fetches the key where there is no curl
        for line in self.log.splitlines():      # and never what a package merely recommends
            if " install " in line and line.startswith("apt-get"):
                self.assertIn(" --no-remove --no-install-recommends ", line)
        self.assertFalse([p for p in got if p.startswith("linux-")], got)

    def test_nothing_to_install(self):
        everything = ("waydroid python3-gbinder lxc ca-certificates librsvg2-common adb wl-clipboard weston xclip ffmpeg "
                      "pulseaudio-utils gir1.2-shumate-1.0")
        self.assertEqual(self.run_setup(installed=everything), 0, self.out)
        self.assertEqual(self.installs(), [])
        self.assertIn("nothing new", self.out)

    def test_a_removal_stops_it(self):
        (self.t / "sim.main").write_text(SIM + "Remv pulseaudio [1:16.1]\n")
        self.assertEqual(self.run_setup(), 1)
        self.assertIn("would remove packages (pulseaudio )", self.out)
        self.assertEqual(self.installs(), [])

    def test_a_kernel_or_driver_on_the_side_stops_it(self):
        for line in ("Inst linux-image-7.0.0-44-generic (7.0.0-44.44 Ubuntu [amd64])",
                     "Inst linux-headers-generic (6.8.0-151.151 Ubuntu [amd64])",
                     "Inst libnvidia-gl-580 [580.95] (580.126 Ubuntu [amd64])",
                     "Inst nvidia-dkms-580 (580.126 Ubuntu [amd64])",
                     "Inst v4l2loopback-dkms (0.12 Ubuntu [all])",
                     "Inst grub-efi-amd64-signed [1.202] (1.209 Ubuntu [amd64])",
                     "Inst linux-firmware [2024] (2025 Ubuntu [amd64])"):
            with self.subTest(line):
                (self.t / "log").write_text("")
                (self.t / "sim.main").write_text(SIM + line + "\n")
                self.assertEqual(self.run_setup(), 1)
                self.assertIn("would also install or change: " + line.split()[1], self.out)
                self.assertEqual(self.installs(), [])

    def test_an_update_the_new_packages_need_is_asked_about(self):
        (self.t / "sim.main").write_text(SIM + "Inst libpulse0 [1:16.1-2ubuntu10] (1:16.1-2ubuntu10.1 Ubuntu [amd64])\n")
        self.assertEqual(self.run_setup(answers="y\ny\n"), 0, self.out)
        self.assertIn("the new packages need them newer: libpulse0", self.out)
        self.assertIn("waydroid", self.installs())
        (self.t / "log").write_text("")
        self.assertEqual(self.run_setup(answers="y\nn\n"), 0, self.out)
        self.assertIn("Nothing was installed.", self.out)
        self.assertEqual(self.installs(), [])

    def test_an_installed_graphics_library_is_never_updated(self):
        """Mesa is the AMD and Intel driver's other half; libdrm and the X server sit under every driver."""
        for name in ("libgl1-mesa-dri", "mesa-libgallium", "libgbm1", "libglx-mesa0", "libegl-mesa0", "mesa-vulkan-drivers",
                     "libdrm2", "libdrm-amdgpu1", "mesa-va-drivers", "libva2", "xserver-xorg-core", "xwayland", "libllvm20"):
            with self.subTest(name):
                (self.t / "log").write_text("")
                (self.t / "sim.main").write_text(SIM + "Inst {} [24.0.5-1ubuntu1] (25.2.8-0ubuntu0.24.04.5 Ubuntu [amd64])\n".format(name))
                self.assertEqual(self.run_setup("--yes"), 1)
                self.assertIn("would update your graphics libraries: " + name, self.out)
                self.assertEqual(self.installs(), [])

    def test_a_graphics_library_that_is_new_may_come_in(self):
        (self.t / "sim.main").write_text(SIM + "Inst libva2 (2.20.0-2ubuntu0.2 Ubuntu [amd64])\n"
                                               "Inst libgbm1 (25.2.8-0ubuntu0.24.04.5 Ubuntu [amd64])\n")
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertIn("waydroid", self.installs())

    def test_the_repository_is_pinned_to_waydroids_packages(self):
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertIn("tee /etc/apt/preferences.d/palemu-waydroid", self.log)
        self.assertLess(self.log.index("preferences.d/palemu-waydroid"), self.log.index("sources.list.d/waydroid.list"))
        pin = (self.t / "written").read_text()
        self.assertIn("Package: *\nPin: origin repo.waydro.id\nPin-Priority: -1\n\n"
                      "Package: waydroid waydroid-sensors python3-gbinder libgbinder libgbinder-tools libglibutil\n"
                      "Pin: origin repo.waydro.id\nPin-Priority: 500\n", pin)

    def test_lxcs_own_bridge_is_switched_off_again(self):
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertIn("systemctl mask --now lxc-net", self.log)

    def test_a_bridge_that_was_on_before_stays_on(self):
        (self.t / "lxc-net").write_text("")
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertNotIn("lxc-net", self.log)

    def test_check_changes_nothing(self):
        self.assertEqual(self.run_setup("--check", gpu="nvidia", installed="linux-modules-nvidia-580-generic"), 0, self.out)
        self.assertEqual(self.log, "")

    def test_saying_no(self):
        self.assertEqual(self.run_setup(answers="n\n"), 0)
        self.assertIn("Nothing was changed.", self.out)
        self.assertEqual(self.log, "")


class QuietAndTestedTest(SetupBase):
    def test_what_apt_prints_goes_to_the_log(self):
        (self.t / "sim.main").write_text(SIM)
        apt = self.t / "bin" / "apt-get"
        apt.write_text(apt.read_text().replace('[ ! -f "$T/fail.$kind" ] || exit 100',
                                               'echo "Unpacking a great many things"\n[ ! -f "$T/fail.$kind" ] || exit 100'))
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertNotIn("Unpacking a great many things", self.out)
        log = (self.t / "home" / ".cache" / "palemu" / "setup.log").read_text()
        self.assertIn("Unpacking a great many things", log)
        self.assertIn("installing 3 packages (a few minutes): done", self.out)
        (self.t / "log").write_text("")
        self.assertEqual(self.run_setup("--verbose"), 0, self.out)
        self.assertIn("Unpacking a great many things", self.out)

    def test_the_package_lists_in_use_are_waited_for(self):
        """apt waits for the lock on installing by itself, but not for the one on its lists, which
        Ubuntu's own update check holds for a while after the computer starts."""
        apt = self.t / "bin" / "apt-get"
        apt.write_text(apt.read_text().replace(
            '*" update "*) [ ! -f "$T/fail.update" ] || exit 100; exit 0 ;;',
            '*" update "*) [ -f "$T/locked" ] || exit 0; rm "$T/locked"\n'
            '        echo "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 812 (apt-get)"; exit 100 ;;'))
        nap = self.t / "bin" / "sleep"
        nap.write_text("#!/bin/sh\nexit 0\n")
        nap.chmod(0o755)
        (self.t / "locked").write_text("")
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertIn("another program is using apt: trying again", self.out)
        self.assertFalse((self.t / "locked").exists())

    def test_a_changed_config_file_is_never_asked_about(self):
        self.assertEqual(self.run_setup(), 0, self.out)
        installs = [line for line in (self.t / "log").read_text().splitlines()
                    if "apt-get" in line and " install " in line and " -s " not in line]
        self.assertTrue(installs)
        for line in installs:
            self.assertIn("-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold", line)

    def test_an_install_that_fails_shows_the_end_of_the_log(self):
        apt = self.t / "bin" / "apt-get"
        apt.write_text(apt.read_text().replace('[ ! -f "$T/fail.$kind" ] || exit 100',
                                               '[ ! -f "$T/fail.$kind" ] || { echo "E: no room left"; exit 100; }'))
        (self.t / "fail.main").write_text("")
        self.assertEqual(self.run_setup(), 1)
        self.assertIn("failed", self.out)
        self.assertIn("E: no room left", self.out)
        self.assertIn("setup.log", self.out)

    def test_apt_cannot_stop_to_ask(self):
        sudo = self.t / "bin" / "sudo"
        sudo.write_text(sudo.read_text().replace('[ "$1" != env ]', 'echo "$*" >> "$T/asked"\n[ "$1" != env ]'))
        self.assertEqual(self.run_setup(), 0, self.out)
        asked = (self.t / "asked").read_text()
        for line in asked.splitlines():
            if "apt-get" in line and " -s " not in line:
                self.assertTrue(line.startswith("env DEBIAN_FRONTEND=noninteractive NEEDRESTART_SUSPEND=1 apt-get "), line)

    def test_it_ends_with_android_running(self):
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertIn("palemu selftest --keep", self.log)
        self.assertIn("✓ Android started and drew its screen.", self.out)
        self.assertIn("Android is running in its window.", self.out)

    def test_android_that_does_not_run_is_said(self):
        (self.t / "selftest").write_text("1")
        self.assertEqual(self.run_setup(), 3, self.out)
        self.assertIn("✗ Android started, but its screen stayed blank", self.out)
        self.assertIn("Installed, but Android didn't run here", self.out)
        self.assertIn("palemu report", self.out)
        self.assertNotIn("Setup didn't finish", self.out)

    def test_nowhere_to_try_it(self):
        (self.t / "selftest").write_text("2")
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertIn("couldn't try it here: no desktop session", self.out)
        self.assertIn("start your device from the terminal", self.out)

    def test_asked_not_to_try(self):
        self.assertEqual(self.run_setup("--no-test"), 0, self.out)
        self.assertNotIn("selftest", self.log)

    def test_an_update_leaves_the_devices_alone(self):
        """The Update button and `palemu update`: no device created or started to try Android."""
        self.assertEqual(self.run_setup("--update"), 0, self.out)
        self.assertNotIn("selftest", self.log)
        self.assertNotIn("Your first Android device", self.out)
        self.assertNotIn("Trying it out", self.out)
        self.assertIn("Palemu is updated. If its window is open, restart it from there", self.out)
        # Palemu's window offers the restart once this is there (updates.update_finished_at)
        self.assertTrue((self.t / "home" / ".cache" / "palemu" / "updated").exists())
        self.assertEqual(self.run_setup("--update", "--check"), 0, self.out)
        self.assertIn("Nothing was changed", self.out)
        self.assertNotIn("Palemu is updated", self.out)

    def test_check_starts_nothing(self):
        self.assertEqual(self.run_setup("--check"), 0, self.out)
        self.assertEqual(self.log, "")


class CheckReportTest(SetupBase):
    """--check reports on the computer and ends with a verdict: it doesn't read like an install."""

    def test_a_computer_that_is_ready(self):
        self.assertEqual(self.run_setup("--check"), 0, self.out)
        headings = [line[4:] for line in self.out.splitlines() if line.startswith("==> ")]
        self.assertEqual(headings, ["This computer", "What installing would do", "Kernel", "Result"])
        for install_words in ("Setting up", "Trying it out", "would run", "would add", "Open 'Palemu'"):
            self.assertNotIn(install_words, self.out)
        self.assertIn("✓ Ready: Palemu should install and run on this computer.", self.out)
        self.assertIn("Nothing was changed. To install:", self.out)
        self.assertEqual(self.log, "")

    def test_things_to_know_are_counted(self):
        self.assertEqual(self.run_setup("--check", gpu="vmwgfx"), 0, self.out)
        self.assertIn("! no GPU driver found", self.out)
        self.assertIn("✓ Ready, with 1 thing to know (the lines marked ! above)", self.out)

    def test_what_stops_setup_is_the_verdict(self):
        self.assertEqual(self.run_setup("--check", gpu="nouveau"), 1)
        self.assertIn("==> Result\n    ✗ Not ready: this NVIDIA card runs the open nouveau driver", self.out)
        self.assertIn("Nothing was changed.", self.out)
        self.assertNotIn("Setup stopped", self.out)
        self.assertNotIn("Ready:", self.out.replace("Not ready:", ""))

    def test_each_step_is_named_with_verbose(self):
        self.assertEqual(self.run_setup("--check", "--verbose"), 0, self.out)
        self.assertIn("would add https://repo.waydro.id/ noble", self.out)
        self.assertIn("would run: sudo waydroid init -s GAPPS", self.out)
        self.assertIn("==> Result", self.out)
        self.assertEqual(self.log, "")

    def test_an_install_still_says_what_it_does(self):
        self.assertEqual(self.run_setup(), 0, self.out)
        for heading in ("Checking this computer", "What setup will do", "Installing what Palemu needs", "Done"):
            self.assertIn("==> " + heading, self.out)
        self.assertNotIn("==> Result", self.out)


class BinderTest(SetupBase):
    BARE = DESKTOP.replace("linux-modules-extra-" + GA, "")     # a system without the extra modules

    def test_a_module_at_hand_needs_no_package(self):
        (self.t / "modinfo-binder").write_text("")
        (self.t / "modules-extra").write_text("")
        self.assertEqual(self.run_setup(binder=False), 0, self.out)
        self.assertNotIn("linux-modules-extra", " ".join(self.installs()))
        self.assertIn("tee /etc/modules-load.d/palemu.conf", self.log)

    def test_the_running_kernels_extra_modules(self):
        self.assertEqual(self.run_setup(binder=False, desktop=self.BARE), 0, self.out)
        self.assertIn("add Ubuntu's extra modules for the kernel you are running (linux-modules-extra-" + GA + ")", self.out)
        self.assertEqual([p for p in self.installs() if p.startswith("linux-")], ["linux-modules-extra-" + GA])

    def test_extra_modules_that_bring_a_kernel_are_refused(self):
        (self.t / "sim.extra").write_text("Inst linux-modules-extra-{0} (1 Ubuntu [amd64])\n"
                                          "Inst linux-image-6.8.0-200-generic (1 Ubuntu [amd64])\n".format(GA))
        self.assertEqual(self.run_setup(binder=False, desktop=self.BARE), 1)
        self.assertIn("would also install or change: linux-image-6.8.0-200-generic", self.out)
        self.assertFalse([p for p in self.installs() if p.startswith("linux-")])


class EarlyBinderTest(SetupBase):
    """A kernel that can't have Android's binder driver stops setup before it installs anything."""

    def test_ubuntu_without_extra_modules_for_this_kernel(self):
        """A kernel not from Ubuntu, or one updates have replaced in Ubuntu's lists since the last start."""
        (self.t / "candidates").write_text("linux-image-generic-hwe-24.04 " + HWE + "\n")
        self.assertEqual(self.run_setup(binder=False, desktop=BinderTest.BARE), 1)
        self.assertIn("Ubuntu has no\n    extra modules for it", self.out)
        self.assertIn("Nothing was changed", self.out)
        self.assertNotIn("What setup will do", self.out)
        self.assertEqual(self.log, "")

    def test_arch_kernel_without_binder(self):
        """Arch's linux-lts has none; its linux and linux-zen do, as CachyOS's kernels do."""
        (self.t / "os-release").write_text('ID=arch\nPRETTY_NAME="Arch Linux"\n')
        self.assertEqual(self.run_setup(binder=False, kernel="6.18.9-1-lts"), 1)
        self.assertIn("this kernel (6.18.9-1-lts) has no Android binder driver", self.out)
        self.assertIn("linux-lts doesn't", self.out)
        self.assertNotIn("What setup will do", self.out)
        self.assertEqual(self.log, "")

    def test_arch_kernel_with_binder_goes_on(self):
        (self.t / "os-release").write_text('ID=cachyos\nID_LIKE=arch\nPRETTY_NAME="CachyOS"\n')
        self.assertEqual(self.run_setup("--check", kernel="7.3.6-3-cachyos"), 0, self.out)
        self.assertIn("Android binder driver", self.out)
        self.assertIn("What installing would do", self.out)
        self.assertIn("Ready: Palemu should install and run on this computer", self.out)


class UpdatingTest(SetupBase):
    """--update installs Palemu's own files: what only a first install needs doesn't stop it."""
    ARCH = ("waydroid python-gbinder lxc dnsmasq iproute2 openssl python python-dbus python-gobject python-cairo "
            "gtk4 libadwaita librsvg pango libepoxy mesa android-tools wl-clipboard weston xclip ffmpeg libpulse "
            "libshumate iptables")

    def arch(self, waiting="", missing=""):
        (self.t / "os-release").write_text('ID=arch\nPRETTY_NAME="Arch Linux"\n')
        (self.t / "pacman-has").write_text("".join(p + "\n" for p in self.ARCH.split() if p != missing))
        (self.t / "pacman-waiting").write_text(waiting)

    def test_arch_updates_waiting(self):
        waiting = "firefox 1-1 -> 2-1\nlinux 6.18-1 -> 6.19-1\n"
        self.arch(waiting)
        self.assertEqual(self.run_setup("--update", "--check"), 0, self.out)
        self.assertNotIn("updates are waiting", self.out)
        self.arch(waiting, missing="weston")            # one to install: the system comes first
        self.assertEqual(self.run_setup("--update", "--check"), 1)
        self.assertIn("2 system updates are waiting", self.out)

    def test_arch_packages_held_back_aren_t_waiting(self):
        self.arch("linux 6.18-1 -> 6.19-1 [ignored]\n", missing="weston")
        self.assertEqual(self.run_setup("--check"), 0, self.out)
        self.assertIn("no system updates waiting", self.out)

    def test_a_broken_repository_of_the_user_s_on_ubuntu(self):
        everything = ("waydroid python3-gbinder lxc ca-certificates librsvg2-common adb wl-clipboard weston xclip ffmpeg "
                      "pulseaudio-utils gir1.2-shumate-1.0")
        (self.t / "fail.update").write_text("")
        self.assertEqual(self.run_setup("--update", installed=everything), 0, self.out)
        self.assertIn("Palemu is updated", self.out)
        self.assertEqual(self.run_setup("--update"), 1)         # packages to install need the lists
        self.assertIn("package lists couldn't be refreshed", self.out)

    @unittest.skipUnless(os.path.isdir("/var/lib/waydroid"), "needs a /var/lib/waydroid to stand in for")
    def test_the_disk_space_an_update_needs(self):
        (self.t / "waydroid").mkdir()
        for f in ("system.img", "vendor.img"):
            (self.t / "waydroid" / f).write_text("")
        (self.t / "waydroid" / "waydroid.cfg").write_text("[waydroid]\nimages_path = /var/lib/waydroid\n")
        (self.t / "free-kb").write_text(str(3 << 20))
        self.assertEqual(self.run_setup("--check"), 1)
        self.assertIn("needs about 6 GB free", self.out)
        self.assertEqual(self.run_setup("--update", "--check"), 0, self.out)
        (self.t / "free-kb").write_text(str(1 << 19))
        self.assertEqual(self.run_setup("--update", "--check"), 1)
        self.assertIn("needs about 1 GB free", self.out)


class HybridGraphicsTest(SetupBase):
    """A laptop's built-in graphics show the screen, NVIDIA's card sits beside them: Android draws
    with the built-in one (gpu.mode), which needs no newer kernel."""
    LAPTOP = (("card1", "i915"), ("renderD128", "i915"), ("renderD129", "nvidia"),
              ("card1-eDP-1", "connected"), ("card0-HDMI-A-1", "disconnected"))

    def test_no_kernel_is_suggested(self):
        self.assertEqual(self.run_setup("--with-kernel", "--yes", gpu="nvidia", drm=self.LAPTOP,
                                        installed=NvidiaKernelTest.READY), 0, self.out)
        self.assertIn("Android draws with i915, which shows your desktop", self.out)
        self.assertNotIn("Android draws on the CPU here", self.out)
        self.assertNotIn("Setup leaves your kernel alone", self.out)
        self.assertIn("a screen plugged into the NVIDIA card would move Android onto it", self.out)
        self.assertFalse([p for p in self.installs() if p.startswith("linux-")], self.installs())
        self.assertIn("Done", self.out)

    def test_nvidias_driver_not_loaded_is_no_reason_to_stop(self):
        self.assertEqual(self.run_setup(gpu="nvidia", drm=self.LAPTOP, nvidiactl=False), 0, self.out)

    def test_nvidia_showing_the_screen_is_nvidias(self):
        """An outside screen on the NVIDIA card's port: Android moves onto it."""
        drm = tuple(d for d in self.LAPTOP if d[0] != "card0-HDMI-A-1") + (("card0-HDMI-A-1", "connected"),)
        self.assertEqual(self.run_setup(gpu="nvidia", drm=drm, installed=NvidiaKernelTest.READY), 0, self.out)
        self.assertIn("Android draws on the CPU here", self.out)
        self.assertIn("Setup leaves your kernel alone unless", self.out)

    def test_new_enough_kernel_says_nothing_more(self):
        self.assertEqual(self.run_setup(gpu="nvidia", drm=self.LAPTOP, kernel="7.0.0-44-generic"), 0, self.out)
        self.assertNotIn("a screen plugged into the NVIDIA card", self.out)


class NvidiaKernelTest(SetupBase):
    """NVIDIA on Ubuntu's 6.8: Android's graphics need a newer kernel."""
    READY = "linux-modules-nvidia-580-generic"      # Ubuntu's ready-made driver for its kernels

    def kernel_installs(self) -> list:
        return [p for p in self.installs() if p.startswith("linux-")]

    def test_the_kernel_is_left_alone_unless_asked(self):
        for args in ((), ("--yes",)):
            with self.subTest(args):
                (self.t / "log").write_text("")
                self.assertEqual(self.run_setup(*args, gpu="nvidia", installed=self.READY), 0, self.out)
                self.assertEqual(self.kernel_installs(), [])
                self.assertIn("Setup leaves your kernel alone unless", self.out)
                self.assertIn("--with-kernel", self.out)
                self.assertIn("Done", self.out)

    def test_a_computer_on_ubuntus_newer_kernels_gets_it_from_its_updates(self):
        self.assertEqual(self.run_setup("--with-kernel", gpu="nvidia",
                                        installed=self.READY + " linux-image-generic-hwe-24.04"), 0, self.out)
        self.assertEqual(self.kernel_installs(), [])
        self.assertIn("comes with your system's own updates", self.out)

    def test_asked_for_with_the_driver_ready(self):
        self.assertEqual(self.run_setup("--with-kernel", gpu="nvidia", installed=self.READY, answers="y\ny\n"), 0, self.out)
        self.assertEqual(self.kernel_installs(), ["linux-generic-hwe-24.04", "linux-modules-nvidia-580-generic-hwe-24.04"])
        self.assertLess(self.out.index("the kernel ending in " + GA), self.out.index("Install it?"))
        self.assertIn("restart the computer to start the new kernel", self.out)

    def test_the_open_driver(self):
        self.assertEqual(self.run_setup("--with-kernel", "--yes", gpu="nvidia",
                                        installed="linux-modules-nvidia-580-open-generic"), 0, self.out)
        self.assertEqual(self.kernel_installs(), ["linux-generic-hwe-24.04", "linux-modules-nvidia-580-open-generic-hwe-24.04"])

    def test_asked_for_and_then_declined(self):
        self.assertEqual(self.run_setup("--with-kernel", gpu="nvidia", installed=self.READY, answers="y\n\n"), 0, self.out)
        self.assertEqual(self.kernel_installs(), [])
        self.assertIn("kernel left as it is", self.out)

    def refused(self, why: str, **kw):
        kw.setdefault("installed", self.READY)
        self.assertEqual(self.run_setup("--with-kernel", "--yes", gpu="nvidia", **kw), 0, self.out)
        self.assertEqual(self.kernel_installs(), [])
        self.assertIn(why, self.out)
        self.assertIn("Done", self.out)

    def test_a_driver_built_on_the_computer(self):
        self.refused("isn't one of Ubuntu's ready-made ones", installed="nvidia-dkms-470 nvidia-driver-470")

    def test_a_driver_ubuntu_has_not_built_for_the_new_kernel(self):
        """470's newest is for 6.11: the 7.0 kernel would start with no driver."""
        self.refused("no NVIDIA driver for its newer kernel that matches yours", installed="linux-modules-nvidia-470-generic")

    def test_one_driver_of_two_without_a_match(self):
        self.refused("matches yours (linux-modules-nvidia-470-generic)",
                     installed=self.READY + " linux-modules-nvidia-470-generic")

    def test_no_room_in_boot(self):
        self.refused("/boot has 200 MB free", boot_mb=200)

    def test_a_kernel_of_its_own(self):
        self.refused("doesn't follow Ubuntu's standard kernel", desktop=DESKTOP.replace("linux-image-generic", "linux-system76"))

    def test_ubuntu_has_no_kernel_new_enough(self):
        (self.t / "candidates").write_text("linux-image-generic-hwe-24.04 6.17.0-40.40~24.04.1\n")
        self.refused("Ubuntu doesn't offer a kernel that new yet")

    def test_it_would_remove_a_package(self):
        (self.t / "sim.kernel").write_text(SIM_KERNEL + "Remv nvidia-prime [0.8]\n")
        self.refused("would remove packages")

    def test_it_would_change_the_driver_the_running_kernel_uses(self):
        (self.t / "sim.kernel").write_text(SIM_KERNEL + "Inst libnvidia-gl-580 [580.95] (580.126 Ubuntu [amd64])\n")
        self.refused("NVIDIA's driver has an update waiting (libnvidia-gl-580 )")

    def test_an_install_that_fails_says_how_to_get_back(self):
        (self.t / "fail.kernel").write_text("")
        self.assertEqual(self.run_setup("--with-kernel", "--yes", gpu="nvidia", installed=self.READY), 1)
        self.assertIn("The kernel install did not finish", self.out)
        self.assertIn("sudo dpkg --configure -a", self.out)
        self.assertEqual(self.out.count("the kernel ending in " + GA), 2)

    def test_a_new_enough_kernel_needs_nothing(self):
        self.assertEqual(self.run_setup(gpu="nvidia", kernel="7.0.0-44-generic", installed=self.READY), 0, self.out)
        self.assertIn("kernel 7.0.0-44-generic", self.out)
        self.assertEqual(self.kernel_installs(), [])

    def test_amd_is_never_asked(self):
        self.assertEqual(self.run_setup("--with-kernel", "--yes"), 0, self.out)
        self.assertEqual(self.kernel_installs(), [])


class UbuntuReleasesTest(SetupBase):
    RELEASES = {"noble": "24.04.4 LTS", "questing": "25.10", "resolute": "26.04.1 LTS"}

    def on(self, codename: str, extra: str = "") -> None:
        (self.t / "os-release").write_text('ID=ubuntu\nVERSION_CODENAME={0}\nUBUNTU_CODENAME={0}\n{1}'
                                           'PRETTY_NAME="Ubuntu {2}"\n'.format(codename, extra,
                                                                              self.RELEASES.get(codename, "22.04 LTS")))

    def written(self) -> str:
        """The apt sources setup wrote (the install record goes through tee too)."""
        f = self.t / "written"
        return "".join(l for l in f.read_text().splitlines(True) if "repo.waydro.id" in l) if f.exists() else ""

    def test_each_release_gets_waydroids_packages_for_it(self):
        for codename in self.RELEASES:
            with self.subTest(codename):
                (self.t / "written").write_text("")
                self.on(codename)
                self.assertEqual(self.run_setup(), 0, self.out)
                self.assertIn("https://repo.waydro.id/ {} main\n".format(codename), self.written())
                self.assertIn("waydroid", self.installs())

    def test_a_derivative_goes_by_ubuntus_codename(self):
        """Linux Mint 23 calls itself something else and names the Ubuntu it is built on."""
        (self.t / "os-release").write_text('ID=linuxmint\nID_LIKE="ubuntu debian"\nVERSION_CODENAME=zena\n'
                                           'UBUNTU_CODENAME=resolute\nPRETTY_NAME="Linux Mint 23"\n')
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertIn("https://repo.waydro.id/ resolute main", self.written())

    def test_an_older_ubuntu_is_turned_away(self):
        self.on("jammy")
        self.assertEqual(self.run_setup(), 1)
        self.assertIn("needs Ubuntu 24.04, 25.10 or 26.04", self.out)
        self.assertEqual(self.installs(), [])

    def test_a_repository_from_before_an_upgrade_is_moved(self):
        """Upgrading Ubuntu switches other repositories off; setup points Waydroid's at the new one."""
        lists = self.t / "apt" / "sources.list.d"
        lists.mkdir(parents=True)
        (lists / "waydroid.list").write_text(
            "# deb [signed-by=/usr/share/keyrings/waydroid.gpg] https://repo.waydro.id/ noble main"
            " # disabled on upgrade to resolute\n")
        self.on("resolute")
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertIn("moved to Ubuntu 26.04's packages", self.out)
        self.assertIn("install -Dm644", self.log)      # with Waydroid's key, checked, where it was missing
        self.assertEqual(self.written().strip(),
                         "deb [signed-by=/usr/share/keyrings/waydroid.gpg] https://repo.waydro.id/ resolute main")

    def test_waydroid_s_key_must_come_alone(self):
        """A second key beside Waydroid's in the download could sign packages apt would trust."""
        (self.t / "gpg-keys").write_text(
            "pub:-:4096:1:0E406D181DCEE19C:1691020800:::-:::scESC::::::23::0:\n"
            "fpr:::::::::7CE0331F71E0A238BB1002D70E406D181DCEE19C:\n"
            "pub:-:4096:1:1111111111111111:1691020800:::-:::scESC::::::23::0:\n"
            "fpr:::::::::AAAA1111111111111111111111111111111111:\n")
        self.on("resolute")
        self.assertEqual(self.run_setup(), 1, self.out)
        self.assertIn("isn't the expected one", self.out)
        self.assertNotIn("install -Dm644", self.log)

    def test_a_repository_already_right_is_left(self):
        """However it was written: Waydroid's own instructions name the architecture too."""
        for line in ("deb [signed-by=/usr/share/keyrings/waydroid.gpg] https://repo.waydro.id/ resolute main",
                     "deb [arch=amd64 signed-by=/etc/apt/keyrings/waydroid.gpg] https://repo.waydro.id resolute main"):
            with self.subTest(line):
                lists = self.t / "apt" / "sources.list.d"
                lists.mkdir(parents=True, exist_ok=True)
                (lists / "waydroid.list").write_text(line + "\n")
                self.on("resolute")
                self.assertEqual(self.run_setup(), 0, self.out)
                self.assertIn("Waydroid repository already set up", self.out)
                self.assertEqual(self.written(), "")

    def test_nvidia_on_2604_needs_no_other_kernel(self):
        self.on("resolute")
        self.assertEqual(self.run_setup(gpu="nvidia", kernel="7.0.0-14-generic", installed=NvidiaKernelTest.READY),
                         0, self.out)
        self.assertIn("kernel 7.0.0-14-generic", self.out)
        self.assertNotIn("--with-kernel", self.out)

    def test_2510_is_told_it_is_past_support(self):
        self.on("questing")
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertIn("Ubuntu stopped updating 25.10 in July 2026", self.out)
        self.assertIn("waydroid", self.installs())
        self.on("resolute")
        self.assertEqual(self.run_setup(), 0, self.out)
        self.assertNotIn("Ubuntu stopped updating", self.out)

    def test_2510_whose_packages_are_gone(self):
        """Ubuntu moves a release's packages to old-releases some time after its support ends."""
        self.on("questing")
        (self.t / "fail.update").write_text("")
        self.assertEqual(self.run_setup(), 1)
        self.assertIn("Ubuntu may have taken its packages off its servers: upgrade to Ubuntu 26.04", self.out)
        self.assertEqual(self.installs(), [])
        self.on("noble")
        self.assertEqual(self.run_setup(), 1)
        self.assertIn("the package lists couldn't be refreshed (above)", self.out)
        self.assertNotIn("upgrade to Ubuntu 26.04", self.out)

    def test_nvidia_on_2510_is_told_about_2604(self):
        """25.10 has 6.17 and no newer kernel line: Android draws on the CPU there."""
        self.on("questing")
        self.assertEqual(self.run_setup("--with-kernel", gpu="nvidia", kernel="6.17.0-5-generic",
                                        installed=NvidiaKernelTest.READY), 0, self.out)
        self.assertIn("Ubuntu 25.10 has no newer kernel; Ubuntu 26.04 comes with one new enough", self.out)
        self.assertFalse([p for p in self.installs() if p.startswith("linux-")], self.installs())


if __name__ == "__main__":
    unittest.main()
