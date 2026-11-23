# SPDX-License-Identifier: GPL-3.0-or-later
"""A 64-bit WebView for images whose 32-bit renderers die (catalog "webview64"): the image's own
webview.apk with use32bitAbi cleared and re-signed, as a layer of its image set.

The images' WebView prefers its 32-bit build (use32bitAbi), so its renderers run as i386. From
Android 16, 32-bit bionic calls shutdown() as its own syscall rather than through socketcall,
and Chromium's renderer sandbox allows that syscall on every architecture but i386: the
renderer is killed (SIGSYS) and takes the app with it. 64-bit renderers aren't affected.

WebView 150's synchronous default-user-agent lookup can also deadlock Unity ad SDKs: the
Unity thread waits for Chromium's UI startup while the UI waits for Unity's callback. Enable
the existing WebViewFasterGetDefaultUserAgent path, which schedules startup asynchronously.
"""
import hashlib
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import zipfile
import zlib
from typing import Optional

from . import layers
from .util import CommandError, log

APK = "system/product/app/webview/webview.apk"
LAYER = "webview-2"                 # keep mounted older layers intact during upgrades
OLD_LAYERS = ("webview",)           # removed once no instance has them mounted
_UA_DEX_SHA256 = "67ccc320333b08297c3c0bdb04949198145032c12357b152ad4dad2f925feda7"
_UA_OFFSET = 0x16FB00
_USE32BITABI = 0x01010515           # android:use32bitAbi
_V2_BLOCK_ID = 0x7109871A
_RSA_PKCS1_SHA256 = 0x0103
_lock = threading.Lock()            # parallel starts of one image set share its layer
_unpatched = set()                  # layer dirs no patch applies to: not read and hashed at every start


def layer(system_root: str, d: str) -> Optional[str]:
    """The layer d with the patched WebView of the mounted system image, built on first use.
    Returns d, or None if no patch applies or the layer can't be built."""
    with _lock:
        _drop_old(os.path.dirname(d))
        if d in _unpatched:
            return None
        return d if os.path.isdir(d) else _build(system_root, d)


def _drop_old(images_dir: str) -> None:
    """Remove the image set's layers of earlier revisions that no overlay has in its stack (an
    instance started before the upgrade keeps its own until it stops)."""
    with open("/proc/self/mountinfo") as f:
        mounts = f.read()
    for name in OLD_LAYERS:
        old = os.path.join(images_dir, name)
        # in a lowerdir list as the layer itself or its vendor/
        if os.path.isdir(old) and not re.search(re.escape(old) + r"[:,/\s]", mounts):
            log.info("removing the old WebView layer %s", old)
            shutil.rmtree(old, ignore_errors=True)


def _build(system_root: str, d: str) -> Optional[str]:
    """The layer built from the image's WebView APK, or None if the image has none."""
    src = os.path.join(system_root, APK)
    if not os.path.isfile(src):
        return None
    tmp = d + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        os.makedirs(os.path.dirname(os.path.join(tmp, APK)))
        if not patch_apk(src, os.path.join(tmp, APK)):
            log.info("no compatibility patch applies to the image's WebView; no layer")
            _unpatched.add(d)
            return None
        layers.set_modes(tmp)
        os.rename(tmp, d)
        return d
    except (CommandError, OSError, ValueError, zipfile.BadZipFile) as e:
        log.warning("keeping the image's original WebView: %s", e)
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def clear_use32bitabi(axml: bytes) -> Optional[bytes]:
    """The binary AndroidManifest.xml with every android:use32bitAbi="true" set to false, or
    None if it has none."""
    buf = bytearray(axml)
    names, off, changed = (), 8, False
    while off + 8 <= len(buf):
        typ, hsize, size = struct.unpack_from("<HHI", buf, off)
        if size < 8:
            raise ValueError("bad AndroidManifest.xml")
        if typ == 0x0180:           # resource map: attribute name string index -> resource id
            names = struct.unpack_from("<{}I".format((size - hsize) // 4), buf, off + hsize)
        elif typ == 0x0102:         # start element
            start, asize, count = struct.unpack_from("<HHH", buf, off + hsize + 8)
            for a in range(off + hsize + start, off + hsize + start + asize * count, asize):
                name, = struct.unpack_from("<I", buf, a + 4)
                # ns, name, rawValue, then Res_value: size, res0, dataType (0x12: boolean), data
                if name < len(names) and names[name] == _USE32BITABI and buf[a + 15] == 0x12 \
                        and struct.unpack_from("<I", buf, a + 16)[0]:
                    struct.pack_into("<I", buf, a + 16, 0)
                    changed = True
        off += size
    return bytes(buf) if changed else None


def patch_apk(src: str, dst: str) -> None:
    """Write the compatible WebView, aligned and signed to dst. False if no patch applies."""
    with zipfile.ZipFile(src) as zin:
        manifest = clear_use32bitabi(zin.read("AndroidManifest.xml"))
        dex = fast_user_agent(zin.read("classes.dex")) if "classes.dex" in zin.namelist() else None
        if manifest is None and dex is None:
            return False
        with zipfile.ZipFile(dst, "w") as zout:
            for info in zin.infolist():
                # the old signature no longer matches; v2 below replaces it
                if info.filename.startswith("META-INF/") and \
                        info.filename.endswith((".SF", ".RSA", ".DSA", ".EC", "MANIFEST.MF")):
                    continue
                out = zipfile.ZipInfo(info.filename, info.date_time)
                out.compress_type, out.external_attr = info.compress_type, info.external_attr
                out.file_size = info.file_size
                if info.compress_type == zipfile.ZIP_STORED:
                    # native libraries are mapped straight from the APK: page-aligned (16K pages
                    # too); everything else stored (resources.arsc) to 4 bytes
                    align = 16384 if info.filename.endswith(".so") else 4
                    data_at = zout.fp.tell() + 30 + len(info.filename.encode())
                    out.extra = b"\0" * (-data_at % align)
                if info.filename == "AndroidManifest.xml" and manifest is not None:
                    zout.writestr(out, manifest)
                    continue
                if info.filename == "classes.dex" and dex is not None:
                    zout.writestr(out, dex)
                    continue
                with zin.open(info) as s, zout.open(out, "w") as o:
                    shutil.copyfileobj(s, o, 1 << 20)
    sign_v2(dst)
    return True


def fast_user_agent(dex: bytes) -> Optional[bytes]:
    """Enable Chromium's async UA path in the image's WebView 150.0.7871.63 classes.dex."""
    # shortcut: pinned bytecode, revalidate against upstream SharedStatics.java on WebView upgrades.
    if hashlib.sha256(dex).hexdigest() != _UA_DEX_SHA256:
        log.warning("WebView build not recognized; leaving its user-agent startup behavior unchanged")
        return None
    # StaticsAdapter.getDefaultUserAgent: move-result v4 -> const/4 v4, 1 after the
    # WebViewFasterGetDefaultUserAgent flag lookup; keep the async startup call and UA intact.
    if dex[_UA_OFFSET:_UA_OFFSET + 2] != b"\x0a\x04":
        raise ValueError("unexpected WebView user-agent instruction")
    buf = bytearray(dex)
    buf[_UA_OFFSET:_UA_OFFSET + 2] = b"\x12\x14"
    buf[12:32] = hashlib.sha1(buf[32:]).digest()
    struct.pack_into("<I", buf, 8, zlib.adler32(buf[12:]))
    return bytes(buf)


def _lp(b: bytes) -> bytes:
    """A length-prefixed field of the APK signing block."""
    return struct.pack("<I", len(b)) + b


def _ssl(args: list, data: Optional[bytes] = None) -> bytes:
    """Run openssl; its output."""
    try:
        r = subprocess.run(["openssl"] + args, input=data, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CommandError("openssl: {}".format(e)) from e
    if r.returncode:
        raise CommandError("openssl {}: {}".format(args[0], r.stderr.decode(errors="replace").strip()))
    return r.stdout


def _digest(f, ranges) -> bytes:
    """APK Signature Scheme v2 content digest (SHA-256 over 1 MiB chunks) of the file ranges."""
    chunks = []
    for start, end in ranges:
        f.seek(start)
        while start < end:
            data = f.read(min(1 << 20, end - start))
            chunks.append(hashlib.sha256(b"\xa5" + struct.pack("<I", len(data)) + data).digest())
            start += len(data)
    return hashlib.sha256(b"\x5a" + struct.pack("<I", len(chunks)) + b"".join(chunks)).digest()


def sign_v2(path: str) -> None:
    """Sign the APK at path in place (APK Signature Scheme v2) with a throwaway key: a system
    app may change signer, and the image's WebView provider entry names no signature."""
    # ponytail: a new key per build; Android accepts a system app's signer changing, so a kept key buys nothing yet
    with open(path, "r+b") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(size - 22)
        eocd = f.read()
        if eocd[:4] != b"PK\5\6":
            raise ValueError("unexpected zip layout (archive comment or zip64)")
        cd_size, cd_off = struct.unpack_from("<II", eocd, 12)
        if cd_off + cd_size != size - 22:
            raise ValueError("unexpected zip layout")
        # entries, central directory, EOCD; the EOCD's central directory offset is digested as
        # it is now, which is where the signing block will start
        digest = _digest(f, ((0, cd_off), (cd_off, size - 22), (size - 22, size)))
        with tempfile.TemporaryDirectory() as tmp:
            key = os.path.join(tmp, "key.pem")
            cert = _ssl(["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-outform", "DER",
                         "-subj", "/CN=palemu WebView", "-days", "36500"])
            pub = _ssl(["pkey", "-in", key, "-pubout", "-outform", "DER"])
            signed = _lp(_lp(struct.pack("<I", _RSA_PKCS1_SHA256) + _lp(digest))) \
                + _lp(_lp(cert)) + _lp(b"")
            sig = _ssl(["dgst", "-sha256", "-sign", key], signed)
        signer = _lp(signed) + _lp(_lp(struct.pack("<I", _RSA_PKCS1_SHA256) + _lp(sig))) + _lp(pub)
        value = _lp(_lp(signer))
        pair = struct.pack("<QI", 4 + len(value), _V2_BLOCK_ID) + value
        block_size = len(pair) + 8 + 16
        block = struct.pack("<Q", block_size) + pair + struct.pack("<Q", block_size) + b"APK Sig Block 42"
        f.seek(cd_off)
        cd = f.read(cd_size)
        f.seek(cd_off)
        f.write(block + cd + eocd[:16] + struct.pack("<I", cd_off + len(block)) + eocd[20:])
