# SPDX-License-Identifier: GPL-3.0-or-later
"""The voice typing download: transcribe.cpp's library and one Moonshine model, pinned by hash.

Kept per user in ~/.local/share/palemu/voice, apart from Palemu itself, so an update never
fetches it again. Each file is named by its hash: a new pin is a new name, and what the pins
no longer name is removed after the next install.
"""
import os
import shutil
import tarfile
import threading
from typing import Callable, Optional

from .. import fetch, paths

# transcribe.cpp 0.6.0's CPU+Vulkan library for x86_64 (glibc 2.28 or newer), from its release
NATIVE = ("https://github.com/handy-computer/transcribe.cpp/releases/download/v0.6.0/"
          "transcribe-native-0.6.0-linux-x86_64-cpu-vulkan.tar.gz",
          "6c5825c73f98f7413c66450fabb31e9c3213434f9491356aa78e09ea8964da6d", 22614272)
NATIVE_TOP = "transcribe-native-linux-x86_64-cpu-vulkan"      # the folder the archive holds
LIBRARY = "libtranscribe.so"

_HF = "https://huggingface.co/handy-computer/moonshine-streaming-{0}-gguf/resolve/{1}/moonshine-streaming-{0}-Q8_0.gguf"
# name -> (url, sha256, bytes): Moonshine v2 streaming, 8-bit, at a pinned Hugging Face commit
MODELS = {
    "medium": (_HF.format("medium", "56302cde2ae162d1357a833d91775bcd06e91e1b"),
               "f7c9564249b508f6012927ec4f9e536087da53a7047f858ca9975bea5f75299e", 295793568),
    "small": (_HF.format("small", "e53f28b0cb90308390c852068b950a1aadd238b0"),
              "d03670f69629b649085d0f44a63d97668b4119117cc9611a4e4ad94341713dfc", 198506848),
}
DEFAULT_MODEL = "medium"

_lock = threading.Lock()        # one install or removal at a time in this process


def root() -> str:
    return os.path.join(paths.user_data_dir(), "voice")


def native_dir() -> str:
    return os.path.join(root(), "native-" + NATIVE[1][:12])


def model_path(name: str) -> str:
    return os.path.join(root(), "{}-{}.gguf".format(name, MODELS[name][1][:12]))


def installed(name: str) -> bool:
    """The library and the model name are both in place."""
    return name in MODELS and os.path.isfile(os.path.join(native_dir(), LIBRARY)) \
        and os.path.isfile(model_path(name))


def size(name: str) -> int:
    """Bytes the download of name takes: the library's (unless it's there) and the model's."""
    have_native = os.path.isfile(os.path.join(native_dir(), LIBRARY))
    return (0 if have_native else NATIVE[2]) + (0 if os.path.isfile(model_path(name)) else MODELS[name][2])


def used_bytes() -> int:
    """What the voice folder takes on disk now."""
    total = 0
    for top, _dirs, names in os.walk(root()):
        for n in names:
            try:
                total += os.lstat(os.path.join(top, n)).st_size
            except OSError:
                pass
    return total


def install(name: str, progress: Optional[Callable[[int, int], None]] = None,
            cancel: Optional[threading.Event] = None) -> None:
    """Download what name needs; progress(done, total) counts both files as one.
    Raises fetch.FetchError (fetch.Cancelled when cancel was set) or OSError."""
    url, sha, model_bytes = MODELS[name]
    total = size(name)
    with _lock:
        os.makedirs(root(), mode=0o700, exist_ok=True)
        done = 0
        if not os.path.isfile(os.path.join(native_dir(), LIBRARY)):
            _install_native(_tell(progress, 0, total), cancel)
            done = NATIVE[2]
        fetch.download(url, sha, model_path(name), "the voice typing model",
                       progress=_tell(progress, done, total), cancel=cancel)
        _prune()


def remove() -> None:
    """Delete everything voice typing downloaded."""
    with _lock:
        shutil.rmtree(root(), ignore_errors=True)


def _tell(progress: Optional[Callable[[int, int], None]], before: int, total: int) -> Optional[Callable]:
    """One file's progress as part of the whole download."""
    if progress is None:
        return None
    return lambda done, _of: progress(before + done, total)


def _install_native(progress: Optional[Callable], cancel: Optional[threading.Event]) -> None:
    url, sha, _bytes = NATIVE
    archive = native_dir() + ".tar.gz"
    tmp = native_dir() + ".tmp"
    fetch.download(url, sha, archive, "the voice typing library", progress=progress, cancel=cancel)
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        with tarfile.open(archive) as t:
            t.extractall(tmp, filter="data")       # no links out, no devices, no absolute paths
        os.rename(os.path.join(tmp, NATIVE_TOP), native_dir())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        os.unlink(archive)


def _prune() -> None:
    """Remove what older pins left: libraries and models no current pin names."""
    keep = {os.path.basename(native_dir())} | {os.path.basename(model_path(n)) for n in MODELS}
    for entry in os.listdir(root()):
        if entry in keep or entry.endswith(".part"):
            continue
        path = os.path.join(root(), entry)
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.unlink(path)
