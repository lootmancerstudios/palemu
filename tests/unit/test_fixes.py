# SPDX-License-Identifier: GPL-3.0-or-later
"""The property_contexts and Houdini cpuinfo fixes bind patched copies over the guest's files."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from palemu.daemon import fixes

CONTEXTS = "system/etc/selinux/plat_property_contexts"
# An excerpt of Android 13's plat_property_contexts
PROPERTY_CONTEXTS = (
    b"net.rmnet               u:object_r:net_radio_prop:s0\n"
    b"net.dns                 u:object_r:net_dns_prop:s0\n"
    b"dalvik.                 u:object_r:dalvik_prop:s0\n"
    b"ro.dalvik.              u:object_r:dalvik_prop:s0\n"
    b"ro.dalvik.vm.native.bridge u:object_r:dalvik_prop:s0 exact string\n"
    b"dalvik.vm.isa.arm.features u:object_r:dalvik_config_prop:s0 exact string\n"
    b"ro.zygote u:object_r:exported_default_prop:s0 exact enum zygote32 zygote64 zygote64_32\n"
)
ISA_LINES = [
    b"ro.dalvik.vm.isa. u:object_r:dalvik_prop:s0",
    b"ro.dalvik.vm.isa.arm u:object_r:dalvik_prop:s0 exact string",
    b"ro.dalvik.vm.isa.arm64 u:object_r:dalvik_prop:s0 exact string",
]
# What Houdini's templates are replaced with: an x86 host's must not show through
X86_CPUINFO = (
    b"processor\t: 0\n"
    b"vendor_id\t: GenuineIntel\n"
    b"cpu family\t: 6\n"
    b"model\t\t: 154\n"
    b"model name\t: 12th Gen Intel(R) Core(TM) i7-1260P\n"
    b"flags\t\t: fpu vme de pse tsc msr pae mce cx8 apic sep sse sse2 ht syscall nx lm hypervisor\n"
    b"bogomips\t: 4992.00\n\n"
)
ARM64_FEATURES = "fp asimd aes pmull sha1 sha2 crc32 atomics"
ARM_FEATURES = "neon vfp half thumb fastmult edsp vfpv3 vfpv4 idiva idivt tls aes sha1 sha2 crc32"


def instance(tmp, **settings):
    return SimpleNamespace(id="3", dir=tmp, rootfs=tmp + "/rootfs", lxc_dir=tmp + "/lxc",
                           get=lambda k: settings.get(k, ""))


def arm_cpuinfo(cores, features):
    return "".join(
        "processor\t: {}\n"
        "BogoMIPS\t: 38.40\n"
        "Features\t: {}\n"
        "CPU implementer\t: 0x41\n"
        "CPU architecture: 8\n"
        "CPU variant\t: 0x2\n"
        "CPU part\t: 0xd46\n"
        "CPU revision\t: 0\n\n".format(n, features) for n in range(cores)
    ) + "Hardware\t: Qualcomm Technologies, Inc SM8550\n"


def guest_file(inst, rel, data):
    path = Path(inst.rootfs, rel)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class BindPatchedTest(unittest.TestCase):
    def test_mounts_a_linked_copy_through_the_open_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp)
            guest = guest_file(inst, "system/etc/thing", b"old")
            Path(tmp, "thing").write_bytes(b"left from the last start")
            calls = []

            def bind(src, dst):
                # By fd, not by name: a link in a writable layer can't redirect the mount
                self.assertRegex(src, r"^/proc/self/fd/\d+$")
                self.assertRegex(dst, r"^/proc/self/fd/\d+$")
                calls.append((os.readlink(src), os.readlink(dst), Path(src).read_bytes()))

            with guest.open("rb") as src, mock.patch.object(fixes, "bind_mount", side_effect=bind):
                fixes.bind_patched(inst, src, b"new", "thing", 0o600)
            self.assertEqual(calls, [(str(Path(tmp, "thing")), str(guest), b"new")])
            self.assertEqual(Path(tmp, "thing").read_bytes(), b"new")
            self.assertEqual(Path(tmp, "thing").stat().st_mode & 0o777, 0o600)
            self.assertFalse(Path(tmp, "thing.tmp").exists())
            self.assertEqual(guest.read_bytes(), b"old")


class PropertyContextsTest(unittest.TestCase):
    def fix(self, inst):
        mounted = []

        def bind(src, dst):
            self.assertEqual(os.readlink(dst), str(Path(inst.rootfs, CONTEXTS)))
            self.assertEqual(os.readlink(src), str(Path(inst.dir, "plat_property_contexts")))
            self.assertEqual(os.stat(src).st_mode & 0o777, 0o644)
            mounted.append(Path(src).read_bytes())

        with mock.patch.object(fixes, "bind_mount", side_effect=bind):
            fixes.fix_property_contexts(inst)
        return mounted

    def test_isa_properties_get_their_own_context_after_the_image_entries(self):
        for arm in ("houdini", "libndk"):
            with self.subTest(arm), tempfile.TemporaryDirectory() as tmp:
                inst = instance(tmp, arm_translation=arm)
                guest = guest_file(inst, CONTEXTS, PROPERTY_CONTEXTS)
                mounted = self.fix(inst)
                self.assertEqual(len(mounted), 1)
                self.assertTrue(mounted[0].startswith(PROPERTY_CONTEXTS))
                added = mounted[0][len(PROPERTY_CONTEXTS):].split(b"\n")
                self.assertEqual([line for line in added if line], ISA_LINES)
                self.assertTrue(mounted[0].endswith(b"\n"))
                self.assertEqual(guest.read_bytes(), PROPERTY_CONTEXTS)

    def test_last_entry_without_a_newline_stays_on_its_own_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp)
            guest_file(inst, CONTEXTS, PROPERTY_CONTEXTS.rstrip(b"\n"))
            lines = self.fix(inst)[0].split(b"\n")
            self.assertEqual(lines[:7], PROPERTY_CONTEXTS.split(b"\n")[:7])
            self.assertEqual(lines[7:], ISA_LINES + [b""])

    def test_already_patched_contexts_are_not_bound_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp)
            guest = guest_file(inst, CONTEXTS, PROPERTY_CONTEXTS)
            first = self.fix(inst)
            # As the mount would show it to the next call
            guest.write_bytes(first[0])
            self.assertEqual(self.fix(inst), [])

    def test_devices_without_arm_translation_are_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp, arm_translation="none")
            guest_file(inst, CONTEXTS, PROPERTY_CONTEXTS)
            self.assertEqual(self.fix(inst), [])

    def test_missing_contexts_are_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "rootfs/system/etc").mkdir(parents=True)
            self.assertEqual(self.fix(instance(tmp)), [])

    def test_contexts_over_the_cap_are_refused_without_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp)
            guest = guest_file(inst, CONTEXTS, b"")
            with guest.open("wb") as f:
                f.truncate(fixes.CONTEXTS_MAX + 1)
            with self.assertRaisesRegex(ValueError, "plat_property_contexts is too large"):
                self.fix(inst)
            self.assertFalse(Path(tmp, "plat_property_contexts").exists())

    def test_contexts_at_the_cap_are_patched(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp)
            data = PROPERTY_CONTEXTS + b"#" * (fixes.CONTEXTS_MAX - len(PROPERTY_CONTEXTS) - 1) + b"\n"
            guest_file(inst, CONTEXTS, data)
            self.assertEqual(self.fix(inst), [data + fixes.ISA_PROP_CONTEXTS])

    def test_guest_link_or_special_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp)
            path = Path(inst.rootfs, CONTEXTS)
            path.parent.mkdir(parents=True)
            path.symlink_to("/etc/passwd")
            with self.assertRaises(OSError):
                self.fix(inst)
            path.unlink()
            os.mkfifo(path)
            with self.assertRaisesRegex(RuntimeError, "plat_property_contexts is not a regular file"):
                self.fix(inst)
            path.unlink()
            path.mkdir()
            with self.assertRaisesRegex(RuntimeError, "plat_property_contexts is not a regular file"):
                self.fix(inst)


class HoudiniCpuinfoTest(unittest.TestCase):
    def fix(self, inst):
        mounted = {}

        def bind(src, dst):
            name = os.path.basename(os.readlink(dst))
            self.assertEqual(os.readlink(dst), str(Path(inst.rootfs, "system/etc", name)))
            self.assertEqual(os.readlink(src), str(Path(inst.dir, name)))
            self.assertEqual(os.stat(src).st_mode & 0o777, 0o644)
            mounted[name] = Path(src).read_text()

        with mock.patch.object(fixes, "bind_mount", side_effect=bind):
            fixes.fix_cpuinfo(inst)
        return mounted

    def test_templates_get_an_arm_phones_cpuinfo_with_their_own_features(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp, cpus="2")
            arm = guest_file(inst, "system/etc/cpuinfo.arm.txt", X86_CPUINFO)
            arm64 = guest_file(inst, "system/etc/cpuinfo.arm64.txt", X86_CPUINFO)
            mounted = self.fix(inst)
            self.assertEqual(mounted, {
                "cpuinfo.arm.txt": arm_cpuinfo(2, ARM_FEATURES),
                "cpuinfo.arm64.txt": arm_cpuinfo(2, ARM64_FEATURES),
            })
            for text in mounted.values():
                self.assertNotIn("Intel", text)
                self.assertNotIn("hypervisor", text)
            self.assertEqual(arm.read_bytes(), X86_CPUINFO)
            self.assertEqual(arm64.read_bytes(), X86_CPUINFO)

    def test_core_count_follows_the_cpus_setting(self):
        for cpus, cores in (("3", 3), ("2.6", 3), ("2.5", 3), ("2.1", 3), ("0.2", 1), ("", 4), ("lots", 4)):
            with self.subTest(cpus=cpus), tempfile.TemporaryDirectory() as tmp:
                inst = instance(tmp, cpus=cpus)
                guest_file(inst, "system/etc/cpuinfo.arm64.txt", X86_CPUINFO)
                text = self.fix(inst)["cpuinfo.arm64.txt"]
                self.assertEqual(text, arm_cpuinfo(cores, ARM64_FEATURES))

    def test_core_count_is_the_cpus_it_was_pinned_to(self):
        """As /proc/cpuinfo counts them (lxcconf): ARM apps must see the same number of cores."""
        from palemu import lxcconfig
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp, cpus="2")
            os.makedirs(inst.lxc_dir)
            with open(os.path.join(inst.lxc_dir, "config"), "w") as f:
                f.write("{} = 0-4,7\n".format(lxcconfig.CPUSET_KEY))
            guest_file(inst, "system/etc/cpuinfo.arm64.txt", X86_CPUINFO)
            self.assertEqual(self.fix(inst)["cpuinfo.arm64.txt"], arm_cpuinfo(6, ARM64_FEATURES))

    def test_missing_templates_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp, cpus="2")
            Path(inst.rootfs, "system/etc").mkdir(parents=True)
            self.assertEqual(self.fix(inst), {})
            guest_file(inst, "system/etc/cpuinfo.arm64.txt", X86_CPUINFO)
            self.assertEqual(list(self.fix(inst)), ["cpuinfo.arm64.txt"])

    def test_a_template_that_is_not_a_file_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp, cpus="2")
            Path(inst.rootfs, "system/etc").mkdir(parents=True)
            os.mkfifo(Path(inst.rootfs, "system/etc/cpuinfo.arm.txt"))
            guest_file(inst, "system/etc/cpuinfo.arm64.txt", X86_CPUINFO)
            self.assertEqual(list(self.fix(inst)), ["cpuinfo.arm64.txt"])
            os.unlink(Path(inst.rootfs, "system/etc/cpuinfo.arm.txt"))
            Path(inst.rootfs, "system/etc/cpuinfo.arm.txt").mkdir()          # nor a directory
            self.assertEqual(list(self.fix(inst)), ["cpuinfo.arm64.txt"])

    def test_guest_link_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            inst = instance(tmp, cpus="2")
            Path(inst.rootfs, "system/etc").mkdir(parents=True)
            Path(inst.rootfs, "system/etc/cpuinfo.arm.txt").symlink_to("/proc/cpuinfo")
            with mock.patch.object(fixes, "bind_mount") as bind, self.assertRaises(OSError):
                fixes.fix_cpuinfo(inst)
            bind.assert_not_called()


if __name__ == "__main__":
    unittest.main()
