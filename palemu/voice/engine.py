# SPDX-License-Identifier: GPL-3.0-or-later
"""transcribe.cpp's library through ctypes: load a Moonshine model, turn 16 kHz audio into text.

Only the few calls voice typing needs, against transcribe.h of the pinned release (pack.NATIVE).
Every struct Palemu passes is checked against the size the loaded library reports before use:
a layout that disagrees would corrupt memory, so it refuses instead.

A whole clip is transcribed at once (transcribe_run): on a recent laptop's CPU that takes about
0.6 s for 11 s of speech with the medium model, while its streaming decode falls far behind
live speech.
"""
import array
import ctypes
import os

TRANSCRIBE_OK = 0
BACKEND_MASK_CPU = 0x1          # TRANSCRIBE_BACKEND_MASK_CPU: no GPU driver code is ever run
ABI_SESSION_PARAMS = 1          # transcribe_abi_struct ids of the structs used here
ABI_BACKEND_INIT_PARAMS = 15


class EngineError(RuntimeError):
    pass


class _BackendInit(ctypes.Structure):
    _fields_ = [("struct_size", ctypes.c_uint64), ("artifact_dir", ctypes.c_char_p),
                ("allowed_backends", ctypes.c_uint32)]


class _SessionParams(ctypes.Structure):
    _fields_ = [("struct_size", ctypes.c_uint64), ("n_threads", ctypes.c_int), ("kv_type", ctypes.c_int),
                ("n_ctx", ctypes.c_int32)]


class Engine:
    """One model, loaded once; transcribe() may be called again and again, from one thread at a time."""

    def __init__(self, lib_dir: str, model: str, threads: int = 0):
        self.lib = _load(lib_dir)
        _check_layouts(self.lib)
        self.model = model
        init = _BackendInit()
        self.lib.transcribe_backend_init_params_init(ctypes.byref(init))
        init.allowed_backends = BACKEND_MASK_CPU
        init.artifact_dir = lib_dir.encode()     # its CPU modules sit beside it
        self._ok(self.lib.transcribe_init_backends_ex(ctypes.byref(init)), "start")
        params = _SessionParams()
        self.lib.transcribe_session_params_init(ctypes.byref(params))
        params.n_threads = threads
        self.session = ctypes.c_void_p()
        self._ok(self.lib.transcribe_open(model.encode(), None, ctypes.byref(params), ctypes.byref(self.session)),
                 "load the model")

    def transcribe(self, pcm: array.array) -> str:
        """The text in pcm: 16 kHz mono float samples in -1..1."""
        if not len(pcm):
            return ""
        buf = (ctypes.c_float * len(pcm)).from_buffer(pcm)
        self._ok(self.lib.transcribe_run(self.session, buf, len(pcm), None), "transcribe")
        text = self.lib.transcribe_full_text(self.session)
        return (text or b"").decode("utf-8", "replace").strip()

    def close(self) -> None:
        if self.session:
            self.lib.transcribe_session_free(self.session)
            self.session = ctypes.c_void_p()

    def _ok(self, status: int, doing: str) -> None:
        if status != TRANSCRIBE_OK:
            why = self.lib.transcribe_status_string(status)
            raise EngineError("can't {}: {}".format(doing, (why or b"error %d" % status).decode()))


def _load(lib_dir: str) -> ctypes.CDLL:
    """The library, with its calls' types declared."""
    try:
        lib = ctypes.CDLL(os.path.join(lib_dir, "libtranscribe.so"))
    except OSError as e:
        raise EngineError("can't load the voice typing library: {}".format(e)) from e
    vp, cp, i = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
    sigs = {
        "transcribe_abi_struct_size": (ctypes.c_size_t, [i]),
        "transcribe_status_string": (cp, [i]),
        "transcribe_backend_init_params_init": (None, [ctypes.POINTER(_BackendInit)]),
        "transcribe_init_backends_ex": (i, [ctypes.POINTER(_BackendInit)]),
        "transcribe_session_params_init": (None, [ctypes.POINTER(_SessionParams)]),
        "transcribe_open": (i, [cp, vp, ctypes.POINTER(_SessionParams), ctypes.POINTER(vp)]),
        "transcribe_run": (i, [vp, ctypes.POINTER(ctypes.c_float), i, vp]),
        "transcribe_full_text": (cp, [vp]),
        "transcribe_session_free": (None, [vp]),
    }
    for name, (res, args) in sigs.items():
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = res, args
    return lib


def _check_layouts(lib: ctypes.CDLL) -> None:
    for cls, abi in ((_BackendInit, ABI_BACKEND_INIT_PARAMS), (_SessionParams, ABI_SESSION_PARAMS)):
        theirs = lib.transcribe_abi_struct_size(abi)
        if theirs != ctypes.sizeof(cls):
            raise EngineError("the voice typing library doesn't match this Palemu ({} is {} bytes, not {})"
                              .format(cls.__name__, theirs, ctypes.sizeof(cls)))
