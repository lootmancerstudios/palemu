# SPDX-License-Identifier: GPL-3.0-or-later
"""Android's buffers shown through the CPU (the cpu_buffers setting), and linux-dmabuf served here.

Some compositors won't import dmabufs from another device: GNOME on NVIDIA doesn't take them from
vkms or an iGPU. With cpu_buffers, each of Android's dmabufs reaches the compositor as shared
memory instead. vkms's linear buffers ("shared") go over the same fd, mapped where they are; with
a render node, each buffer gets memory of our own, which every attach fills through that GPU
(cfg.gpu, see gbm.py and surfaces.py).

A compositor with no linux-dmabuf at all (Weston drawing in software, on an X11 desktop) still
leaves the HWC needing one for Android's buffers: we serve it, so nothing of it goes upstream.
"""
import mmap
import os
import sys
from typing import Optional

from .. import wlproto as P
from ..wlproto import msg
from .common import OWN_DMABUF_NAME

OWN_DMABUF_VERSION = 3      # the first with modifier events, which the HWC reads
WL_SHM_FORMAT_XRGB8888 = 1
# formats wl_shm takes as they are
SHM_READY_FORMATS = (P.DRM_FORMAT_ARGB8888, P.DRM_FORMAT_XRGB8888, P.DRM_FORMAT_ABGR8888, P.DRM_FORMAT_XBGR8888)
CPU_MODIFIERS = (P.DRM_FORMAT_MOD_LINEAR, P.DRM_FORMAT_MOD_INVALID)   # rows as the CPU reads them


def shm_format(fmt: int, rgba: bool) -> int:
    """The wl_shm format for a dmabuf's DRM format. wl_shm has its own codes for the two formats
    every compositor takes, and the DRM code for the rest. A GPU that reads back as RGBA bytes
    (gbm.py) gives ABGR8888 in DRM's terms, whatever the buffer was."""
    if rgba:
        return P.DRM_FORMAT_XBGR8888 if fmt in (P.DRM_FORMAT_XRGB8888, P.DRM_FORMAT_XBGR8888) \
            else P.DRM_FORMAT_ABGR8888
    return {P.DRM_FORMAT_ARGB8888: P.WL_SHM_FORMAT_ARGB8888,
            P.DRM_FORMAT_XRGB8888: WL_SHM_FORMAT_XRGB8888}.get(fmt, fmt)


class BuffersMixin:
    """Turns Android's dmabufs into shared memory, and serves linux-dmabuf where there is none."""

    # -- linux-dmabuf served here -------------------------------------------------------------

    def serve_dmabuf(self) -> bool:
        return bool(self.cfg.cpu_buffers) and all(g != "zwp_linux_dmabuf_v1" for g, _ in self.globals.values())

    @staticmethod
    def own_dmabuf_global(rid: int) -> bytes:
        return msg(rid, P.WL_REGISTRY_EV_GLOBAL, "usu", OWN_DMABUF_NAME, "zwp_linux_dmabuf_v1", OWN_DMABUF_VERSION)

    def _own(self, oid: int, iface: str) -> None:
        self.objs[oid] = iface
        self.own_dmabuf.add(oid)
        self.tr.iface[oid] = iface        # so the Stream counts the fds of its requests

    def _own_dmabuf_bind(self, new: int, version: int) -> list:
        self._own(new, "zwp_linux_dmabuf_v1")
        # LINEAR only: each frame is read through the CPU
        for fmt in SHM_READY_FORMATS:
            self.to_client(msg(new, P.ZWP_LINUX_DMABUF_EV_FORMAT, "u", fmt))
            if version >= 3:
                self.to_client(msg(new, P.ZWP_LINUX_DMABUF_EV_MODIFIER, "uuu", fmt, 0, P.DRM_FORMAT_MOD_LINEAR))
        return []

    def _own_dmabuf_request(self, obj: int, iface: str, op: int, r) -> list:
        if iface == "zwp_linux_dmabuf_v1":
            if op == P.ZWP_LINUX_DMABUF_CREATE_PARAMS:
                self._own(r.n(), "zwp_linux_buffer_params_v1")
            out = None
        elif op == P.ZWP_LINUX_BUFFER_PARAMS_CREATE:
            # the HWC uses create_immed; the asynchronous create is refused
            for plane in self.dmabuf_planes.pop(obj, []):
                os.close(plane[0])
            self.to_client(msg(obj, P.ZWP_LINUX_BUFFER_PARAMS_EV_FAILED))
            out = None
        else:
            out = self._dmabuf_request(obj, iface, op, r)
        destroy = P.ZWP_LINUX_DMABUF_DESTROY if iface == "zwp_linux_dmabuf_v1" else P.ZWP_LINUX_BUFFER_PARAMS_DESTROY
        if op == destroy:
            self._own_gone(obj)
        return out or []

    def _own_gone(self, obj: int) -> None:
        self.own_dmabuf.discard(obj)
        self.objs.pop(obj, None)
        self.tr.iface.pop(obj, None)
        self.to_client(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", obj))

    # -- dmabufs as shared memory -------------------------------------------------------------

    def _dmabuf_request(self, obj: int, iface: str, op: int, r) -> Optional[list]:
        if iface == "zwp_linux_dmabuf_v1":
            if op == P.ZWP_LINUX_DMABUF_CREATE_PARAMS:
                self.objs[r.n()] = "zwp_linux_buffer_params_v1"
            return None
        if op == P.ZWP_LINUX_BUFFER_PARAMS_ADD:
            self._add_plane(obj, r)
            return None
        if op not in (P.ZWP_LINUX_BUFFER_PARAMS_CREATE_IMMED, P.ZWP_LINUX_BUFFER_PARAMS_DESTROY):
            return None
        planes = self.dmabuf_planes.pop(obj, [])
        try:
            if op == P.ZWP_LINUX_BUFFER_PARAMS_DESTROY or self.shm is None:
                return None
            return self._as_shm(planes, r)
        finally:
            for plane in planes:
                os.close(plane[0])

    def _add_plane(self, params: int, r) -> None:
        """Keep a copy of the plane's fd: the request goes upstream with the original."""
        fd = self.c2s.peek_fd()
        if fd is None:
            return
        r.u()                             # plane index
        offset, stride, hi, lo = r.u(), r.u(), r.u(), r.u()
        self.dmabuf_planes.setdefault(params, []).append((fd, offset, stride, hi << 32 | lo))

    def _as_shm(self, planes: list, r) -> Optional[list]:
        """create_immed: the buffer as wl_shm, or None to pass the dmabuf on as it is. Planes this
        takes over (their fd goes with create_pool) are removed from the list."""
        buf, width, height, fmt = r.n(), r.i(), r.i(), r.u()
        kind = (len(planes), planes[0][3] if planes else None, fmt)
        if len(planes) != 1:
            self._note_kept(kind, "dmabuf with {} planes left as is".format(len(planes)))
            return None
        fd, offset, stride, modifier = planes[0]
        code = shm_format(fmt, getattr(self.cfg.gpu, "rgba", False))
        size = offset + stride * height
        pool_fd = None
        if code not in self.shm_formats:
            pass
        elif self.cfg.gpu:
            copy = self._gpu_copy(buf, fd, width, height, fmt, offset, stride, modifier)
            if copy:
                pool_fd, stride = copy
                offset, size = 0, stride * height
        elif modifier in CPU_MODIFIERS and os.lseek(fd, 0, os.SEEK_END) >= size:
            pool_fd = fd
            planes.clear()                # the fd now travels with create_pool
        if pool_fd is None:
            self._note_kept(kind, "dmabuf modifier {:#x} format {:#x} left as is".format(modifier, fmt))
            return None
        pool = self.new_id("pool")
        self.objs[buf] = "wl_buffer"
        return [(msg(self.shm, P.WL_SHM_CREATE_POOL, "ni", pool, size), [pool_fd]),
                msg(pool, P.WL_SHM_POOL_CREATE_BUFFER, "niiiiu", buf, offset, width, height, stride, code),
                msg(pool, P.WL_SHM_POOL_DESTROY)]

    def _gpu_copy(self, buf: int, fd: int, width: int, height: int, fmt: int, offset: int, stride: int,
                  modifier: int) -> Optional[tuple]:
        """Memory of our own for the buffer, which each attach fills through the GPU: (its fd, its
        stride), or None if the GPU can't import the buffer."""
        gpu = self.cfg.gpu
        bo = gpu.import_buffer(fd, width, height, fmt, offset, stride, modifier)
        if not bo:
            return None
        # Our rows as Mesa maps the buffer's, so each attach copies the frame in one go
        # (row by row it took 1.15 ms for 900x1600 instead of 0.34)
        stride = gpu.map_stride(bo, width, height) or stride
        size = stride * height
        pool_fd = None
        try:
            pool_fd = os.memfd_create("palemu-frame", os.MFD_CLOEXEC)
            os.ftruncate(pool_fd, size)
            self.copies[buf] = (bo, width, height, mmap.mmap(pool_fd, size), stride)
        except OSError:
            gpu.free(bo)
            if pool_fd is not None:
                os.close(pool_fd)
            raise
        return pool_fd, stride

    def _note_kept(self, kind: tuple, text: str) -> None:
        """Say once per kind of buffer that it went on as a dmabuf."""
        if kind not in self.dmabuf_kept:
            self.dmabuf_kept.add(kind)
            sys.stderr.write("proxy: {}\n".format(text))
