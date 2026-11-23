# SPDX-License-Identifier: GPL-3.0-or-later
"""Wayland proxy between a device's hwcomposer (HWC) and the desktop's compositor.

Android's HWC talks Wayland to whatever compositor it is given. Given the desktop's directly, its
window would be a bare surface at Android's size and density, named "Waydroid", answering nothing
while Android is busy. The proxy sits between the two and gives each device's window:

* **Labels**: "Palemu · <name>" and app id "palemu.<id>[.<package>]", so each device is its own
  app in the dock (surfaces.py).
* **Zoom**: Android keeps drawing at its own size while the window is shown smaller or larger.
  The HWC's sizes and positions are scaled, input is scaled back, and the HWC is kept at scale 1
  with no sized configures, which would make Android hotplug its display (geometry.py,
  windowstate.py, input.py).
* **Turning**: the picture turns with Android's display rotation; input is turned back.
* **A frame**: title bar, side toolbar with tooltips, resize edges, all surfaces of our own whose
  input never reaches the HWC (chrome.py, actions.py).
* **Pinch zoom** from the wheel and the toolbar, for games that only take two fingers (pinch.py).
* **Clipboard** both ways without stalling the HWC (clipboard.py), and **APK drops** (dragdrop.py).
* **Pings** answered by us, so a busy Android is never called not responding (events.py).
* **Software buffers** for compositors that can't import Android's (buffers.py).

Under that: wire.py frames messages and keeps their fds in step, ids.py renumbers objects between
the HWC's id space and the compositor's, connection.py runs one HWC connection, and server.py is
the process: `python -m palemu.session.proxy --help`.
"""
