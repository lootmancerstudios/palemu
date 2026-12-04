# SPDX-License-Identifier: GPL-3.0-or-later
"""The battery Android sees: a full one, on mains power.

The PC's own /sys/class/power_supply stays hidden from Android (lxcconf.HIDDEN_HOST_PATHS): its
battery, chargers and USB-C ports say what the PC is. With nothing there, Android reports no
battery and its status bar shows an unknown one, and Android 17's setup refuses to finish ("Low
battery"). In its place Android gets this folder, which its health service reads the way it reads
a phone's: a battery at 100 %, full, and a charger plugged in.
"""
import os
import shutil

from ..files import write_atomic
from ..instance import Instance

# what Android's BatteryMonitor reads from each supply; units as the kernel gives them
SUPPLIES = {
    "battery": {
        "type": "Battery",
        "present": "1",
        "status": "Full",
        "health": "Good",
        "capacity": "100",
        "technology": "Li-ion",
        "voltage_now": "4350000",       # µV
        "temp": "250",                  # tenths of a degree Celsius
        "current_now": "0",             # µA
        "charge_full": "4500000",       # µAh
        "charge_counter": "4500000",
        "cycle_count": "1",
    },
    "ac": {
        "type": "Mains",
        "online": "1",
        "voltage_max": "5000000",
        "current_max": "2000000",
    },
}


def write_power_supply(inst: Instance) -> str:
    """The folder Android gets as /sys/class/power_supply, written afresh; returns its path."""
    root = os.path.join(inst.dir, "power_supply")
    shutil.rmtree(root, ignore_errors=True)
    for name, attrs in SUPPLIES.items():
        d = os.path.join(root, name)
        os.makedirs(d, mode=0o755)
        os.chmod(d, 0o755)                  # past the umask: Android's health service isn't root
        for attr, value in attrs.items():
            write_atomic(os.path.join(d, attr), value + "\n", mode=0o444)
    os.chmod(root, 0o755)
    return root
