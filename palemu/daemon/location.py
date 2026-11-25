# SPDX-License-Identifier: GPL-3.0-or-later
"""A device's location (SetLocation, ClearLocation): Android's own test provider.

Android has a test provider for each location provider; set through `cmd location providers`, it
stands in for the gps provider, and Play Services' fused location follows it. Apps see the
location as a mock one (Location.isMock), and nothing here hides that.

The commands run as Android's shell user (uid 2000), which may use test providers once its
mock_location app op is allowed. One shell per device is kept open and fed a command per update,
each built here from checked numbers: no text from the caller reaches it. Android forgets its test
providers when it restarts, and the shell dies with the container, so a dead shell means setting
the provider up again.
"""
import math
import subprocess
import threading
from typing import Optional

from .. import paths
from .util import CommandError, run

SHELL_UID = 2000
PROVIDER = "gps"
PATH = "PATH=/system/bin:/system/xbin:/vendor/bin"
SETUP = ("appops set com.android.shell android:mock_location allow && "
         "cmd location providers add-test-provider {p} --supportsAltitude --supportsSpeed --supportsBearing "
         "--requiresSatellite && cmd location providers set-test-provider-enabled {p} true").format(p=PROVIDER)
CLEAR = "cmd location providers remove-test-provider {}".format(PROVIDER)


class LocationError(ValueError):
    pass


def update_line(lat: float, lon: float, accuracy: float) -> str:
    """The command that sets the provider's location; refuses anything but a real place."""
    for v in (lat, lon, accuracy):
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            raise LocationError("a location is numbers")
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise LocationError("latitude is -90 to 90, longitude -180 to 180")
    if not 1 <= accuracy <= 100:
        raise LocationError("accuracy is 1 to 100 metres")
    return "cmd location providers set-test-provider-location {} --location {:.7f},{:.7f} --accuracy {:.1f}\n".format(
        PROVIDER, lat, lon, accuracy)


def _attach(container: str) -> list:
    return ["lxc-attach", "-P", paths.LXC_PATH, "-n", container, "--clear-env", "-u", str(SHELL_UID),
            "-g", str(SHELL_UID), "--set-var", PATH, "--"]


class Shells:
    """One open shell per device, as the shell user, for its location updates."""

    def __init__(self):
        self.shells = {}            # id -> Popen
        self.lock = threading.Lock()

    def set(self, iid: str, container: str, lat: float, lon: float, accuracy: float) -> None:
        line = update_line(lat, lon, accuracy)
        with self.lock:
            p = self.shells.get(iid)
            if p is None or p.poll() is not None:
                p = self._open(iid, container)
            try:
                p.stdin.write(line.encode())
                p.stdin.flush()
            except OSError:         # Android stopped this moment: set up again next time
                self._close(iid)
                raise CommandError("the device stopped")

    def clear(self, iid: str, container: Optional[str]) -> None:
        with self.lock:
            self._close(iid)
        if container:       # also after a daemon restart, which forgot the shell but not Android
            run(_attach(container) + ["/system/bin/sh", "-c", CLEAR], check=False, timeout=30)

    def _open(self, iid: str, container: str) -> subprocess.Popen:
        self._close(iid)
        r = run(_attach(container) + ["/system/bin/sh", "-c", SETUP], check=False, timeout=30)
        if r.returncode != 0:
            raise CommandError("Android refused the test location provider: "
                               + (r.stderr or r.stdout).strip()[-200:])
        # its own pipes: lxc-attach chowns/chmods its stdio
        p = subprocess.Popen(_attach(container) + ["/system/bin/sh"], stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.shells[iid] = p
        return p

    def _close(self, iid: str) -> bool:
        p = self.shells.pop(iid, None)
        if p is None:
            return False
        try:
            p.stdin.close()
        except OSError:
            pass
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        return True
