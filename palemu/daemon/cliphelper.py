# SPDX-License-Identifier: GPL-3.0-or-later
"""Android's clip of the PC's text, set again as Android's own copy (clipboard.py says why).

The daemon runs it once for each announcement, as Android's shell user, which may read the
clipboard without a window in front:

  python3 -m palemu.daemon.cliphelper BINDER SERVICE_MANAGER_PROTOCOL BINDER_PROTOCOL ANDROID

with the device's binder as its instance.cfg names it (binderfs/plm<id>-binder): the shell user
can't read that file, so the daemon passes what it needs.

It calls Android's clipboard service over binder: getPrimaryClip, then setPrimaryClip with the
ClipData that came back, as it is. What it handles is what the user copied, so it prints nothing,
takes nothing of it on its command line, and can't be read by a debugger of its own user.
Exit status: ANNOUNCED, NOTHING (the clip isn't the PC's text) or FAILED.
"""
import collections
import ctypes
import struct
import sys
from typing import Optional

# exit statuses: 1 is Python's own for an uncaught exception, so none of these
ANNOUNCED, NOTHING, FAILED = 0, 3, 4

SERVICE = "clipboard"
INTERFACE = "android.content.IClipboard"
PACKAGE = "com.android.shell"       # the shell user's package: the caller's, as Android checks
LABEL = "host clipboard"            # the clip Waydroid's getPrimaryClip makes of the PC's text
MAX_BYTES = 1 << 16                 # a clip of more is left alone
PR_SET_DUMPABLE = 4

# IClipboard's transaction codes and arguments, from each version's framework.jar
# (IClipboard$Stub's TRANSACTION_* and the methods' prototypes); setPrimaryClip is 1 everywhere.
# Only the Androids whose clipboard Waydroid links to the PC's: 14 and 15's images have no such
# link (their ClipboardService never asks the PC), so there is no "host clipboard" clip to take.
Calls = collections.namedtuple("Calls", "get tag device")
CALLS = {
    "11": Calls(get=3, tag=False, device=False),    # (pkg, user)
    "13": Calls(get=4, tag=True, device=False),     # (pkg, attributionTag, user)
    "16": Calls(get=4, tag=True, device=True),      # (pkg, attributionTag, user, deviceId)
    "17": Calls(get=4, tag=True, device=True),
}
SET = 1


def _string_at(data: bytes, at: int, text: str) -> bool:
    """Whether a Parcel string at `at` is text: written as UTF-8 (writeString8) or UTF-16."""
    if at + 4 > len(data):
        return False
    n = struct.unpack_from("<i", data, at)[0]
    return data[at + 4:at + 4 + n] == text.encode() or data[at + 4:at + 4 + 2 * n] == text.encode("utf-16-le")


def host_clip(clip: bytes) -> bool:
    """Whether getPrimaryClip's ClipData (after the reply's exception word) is Waydroid's clip of
    the PC's text: non-null, its label LABEL (TextUtils writes a kind, then the string)."""
    return (len(clip) <= MAX_BYTES and clip[:4] == struct.pack("<i", 1)
            and clip[4:8] == struct.pack("<i", 1) and _string_at(clip, 8, LABEL))


def caller(writer, calls: Calls) -> None:
    """The caller's arguments after a call's own: package, attribution tag, user, device."""
    writer.append_string16(PACKAGE)
    if calls.tag:
        writer.append_string16("")
    writer.append_int32(0)
    if calls.device:
        writer.append_int32(0)


def get_clip(client, calls: Calls) -> Optional[bytes]:
    """getPrimaryClip's ClipData as a typed object (its non-null word, then the parcelable)."""
    request = client.new_request()
    caller(request.init_writer(), calls)
    reply, status = client.transact_sync_reply(calls.get, request)
    if status or reply is None:
        return None
    reader = reply.init_reader()
    ok, exception = reader.read_int32()
    if not ok or exception != 0:
        return None
    words = []
    while reader.bytes_remaining() >= 4 and len(words) * 4 <= MAX_BYTES:
        ok, word = reader.read_uint32()
        if not ok:
            return None
        words.append(word)
    return struct.pack("<%dI" % len(words), *words)


def set_clip(client, calls: Calls, clip: bytes) -> bool:
    """setPrimaryClip with that ClipData; True if Android took it (a reply with no exception)."""
    request = client.new_request()
    writer = request.init_writer()
    writer.append_bytes(clip, len(clip))
    caller(writer, calls)
    reply, status = client.transact_sync_reply(SET, request)
    if status or reply is None:
        return False
    ok, exception = reply.init_reader().read_int32()
    return ok and exception == 0


def announce(client, calls: Calls) -> int:
    clip = get_clip(client, calls)
    if clip is None or not host_clip(clip):
        return NOTHING
    return ANNOUNCED if set_clip(client, calls, clip) else FAILED


def main(argv: Optional[list] = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if len(argv) != 4 or argv[3] not in CALLS:
        return FAILED
    binder, sm_protocol, binder_protocol, key = argv
    # before anything holds the text: no ptrace or core dump of this process by its user
    ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    from palemu.stock import load_gbinder
    gbinder = load_gbinder()        # first: our libgbinder must load before anything opens the system's
    sm = gbinder.ServiceManager("/dev/" + binder, sm_protocol, binder_protocol)
    if not sm.is_present():
        return FAILED
    remote, _ = sm.get_service_sync(SERVICE)
    if not remote:
        return FAILED
    return announce(gbinder.Client(remote, INTERFACE), CALLS[key])


if __name__ == "__main__":
    sys.exit(main())
