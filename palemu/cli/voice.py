# SPDX-License-Identifier: GPL-3.0-or-later
"""`palemu voice`: voice typing's download and switches; `palemu type`: text into a device."""
import base64
import sys
import threading

from .. import fetch
from ..voice import config, pack
from .common import die
from .controls import send_control

MB = 1000 * 1000
TYPE_BYTES_MAX = 2800           # one control line stays small (the window takes 4000 bytes)


def cmd_voice(o) -> None:
    a = o.action
    if a == "status":
        _status()
    elif a == "setup":
        name = o.model or config.load()["model"]
        if name not in pack.MODELS:
            die("which model? " + ", ".join(pack.MODELS))
        _setup(name)
    elif a == "remove":
        pack.remove()
        print("Removed voice typing's download.")
    elif a in ("on", "off"):
        config.save(on=a == "on")
        print("Voice typing is {}.".format(a))
    elif a == "look":
        if o.model not in config.LOOKS:
            die("which look? " + ", ".join(config.LOOKS))
        config.save(look=o.model)
        print("Voice typing looks like the {} now.".format({"glow": "edge glow"}.get(o.model, o.model)))


def _status() -> None:
    cfg = config.load()
    ready = [n for n in pack.MODELS if pack.installed(n)]
    print("Voice typing: {}".format("on" if cfg["on"] else "off"))
    print("Model: {}{}".format(cfg["model"], "" if cfg["model"] in ready else " (not downloaded)"))
    print("Downloaded: {} ({} MB)".format(", ".join(ready) or "nothing", round(pack.used_bytes() / MB)))
    print("Microphone: {}".format(cfg["mic"] or "the default"))
    print("Look: {}".format(cfg["look"]))
    print("Press Enter after typing: {}".format("yes" if cfg["enter"] else "no"))
    print("Type on devices in input sync: {}".format("yes" if cfg["sync"] else "no"))
    if not ready:
        print("Set it up with: palemu voice setup")


def _setup(name: str) -> None:
    if pack.installed(name):
        config.save(model=name)
        print("Moonshine {} is there already.".format(name))
        return
    total = pack.size(name)
    print("Downloading Moonshine {} ({} MB)…".format(name, round(total / MB)))
    shown = [-1]

    def progress(done, of):
        pct = int(100 * done / of) if of else 0
        if pct != shown[0] and sys.stdout.isatty():
            shown[0] = pct
            sys.stdout.write("\r{:3d}%  {} of {} MB".format(pct, round(done / MB), round(of / MB)))
            sys.stdout.flush()
    try:
        pack.install(name, progress, threading.Event())
    except (fetch.FetchError, OSError) as e:
        print()
        die(e)
    print("\rDone. Hold the mic button on a device window's toolbar and speak.")
    config.save(model=name, on=True)


def cmd_type(o) -> None:
    words, enter = list(o.text), o.enter
    if "--" in words[:1]:               # some versions of argparse leave it
        del words[0]
    for at in (0, -1):                  # before the text, or after it
        if words and words[at] == "--enter":
            enter = True
            del words[at]
    text = " ".join(words)
    data = text.encode("utf-8")
    if not text.strip():
        die("nothing to type")
    if len(data) > TYPE_BYTES_MAX:
        die("too long: at most {} bytes at a time".format(TYPE_BYTES_MAX))
    send_control(o.id, "type {} {}".format(base64.b64encode(data).decode("ascii"), "1" if enter else "0"))
