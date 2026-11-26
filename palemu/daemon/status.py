# SPDX-License-Identifier: GPL-3.0-or-later
"""What the daemon tells about its instances: their info for List and Get, their names on the
network, and what they use of the disk, the memory and the CPUs."""
import os
import subprocess
import threading
import time

from ..instance import Instance
from ..netconfig import host_names
from . import rootfs, storage
from .core import ACTIVE

DISK_EVERY_S = 60           # du is slow on a big /data, and List runs on the main loop
IN_FLIGHT = float("inf")    # a measure's time while du runs: none piles up behind a slow one


class StatusMixin:
    """Instance info, host names, and the disk figure."""

    def info(self, inst: Instance) -> dict:
        d = inst.info()
        d["state"] = self.state(inst.id)
        d["ip"] = self.net.ip_for(inst)
        d["session"] = "yes" if inst.id in self.sessions else "no"
        d["pending_id_reset"] = inst.cfg["instance"].get("pending_id_reset", "false")
        d["android"] = rootfs.android_of(inst) or ""
        d["disk_used"] = self.disk_used(inst)
        d["adb_host"] = self.names.get(inst.id, "")
        d["mem_used"] = ""
        d["shared_status"] = self.shares.status(inst.id) if d["state"] in ACTIVE else ""
        d["pinned"] = ""  # CPUs in use: the cpuset setting, or the ones picked at start
        if d["state"] in ACTIVE:
            for key, name in (("mem_used", "memory.current"), ("pinned", "cpuset.cpus")):
                try:
                    with open("/sys/fs/cgroup/lxc.payload.{}/{}".format(inst.container, name)) as f:
                        d[key] = f.read().strip()
                except OSError:
                    pass
        return d

    def images_in_use(self) -> list:
        """(image set, Android version) of every instance, for the store's gc: #0 runs stock's
        images (the current set), any other switches to the newest of its version at its next start."""
        return [(i.image_id, i.get("android") if i.index else "") for i in self.all_instances()]

    # -- names on the network -----------------------------------------------------------------

    def hosts(self) -> list:
        return [(i.mac, self.net.ip_for(i)) for i in self.all_instances()]

    def refresh_hosts(self) -> None:
        """DHCP leases and the /etc/hosts names (adb) for the current instances."""
        self.net.reload_hosts(self.hosts())
        self.refresh_names()

    def refresh_names(self) -> None:
        # Load the instances under the lock: a thread with an older list can't write after a newer one
        with self.names_lock:
            insts = self.all_instances()
            self.names = host_names([(i.id, i.name) for i in insts])
            self.net.write_names([(self.net.ip_for(i), self.names[i.id]) for i in insts])

    # -- the disk -----------------------------------------------------------------------------

    def disk_used(self, inst: Instance) -> str:
        """Bytes the instance's directory takes (data, writable layers), as last measured: a new
        measure starts in a thread once the last is a minute old."""
        val, at = self.disk.get(inst.id, ("", 0))
        if time.time() - at > DISK_EVERY_S:
            mark = self.disk[inst.id] = (val, IN_FLIGHT)

            def measure():
                size = val
                try:
                    size = du(inst) or val
                finally:
                    if self.disk.get(inst.id) is mark:      # not once deleted: a new one may take the number
                        self.disk[inst.id] = (size, time.time())
            threading.Thread(target=measure, daemon=True, name="du-" + inst.id).start()
        return val


def du(inst: Instance) -> str:
    """The bytes du counts for the instance, or "" if it gave no total."""
    args, fds = [inst.dir], []
    if inst.index == 0:
        # #0's data is stock's, in the user's home (bound at data/ only while running)
        try:
            fds.append(storage.open_stock_data(inst.owner_uid))
            args = ["/proc/self/fd/{}".format(fds[0])] + [
                os.path.join(inst.dir, n) for n in os.listdir(inst.dir) if n != "data"]
        except OSError:
            pass
    # -x: not into the mounted rootfs (shared images); -D: through the fd link only;
    # du exits 1 when Android deletes files mid-walk but still prints the total
    try:
        r = subprocess.run(["du", "-sxcD", "--block-size=1"] + args, capture_output=True, text=True, pass_fds=fds)
    finally:
        for fd in fds:
            os.close(fd)
    return r.stdout.split()[-2] if r.stdout.split() else ""
