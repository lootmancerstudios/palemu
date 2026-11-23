# SPDX-License-Identifier: GPL-3.0-or-later
import mmap
import os
import sys
from .. import wlproto as P
from ..wlproto import msg
from .common import OWN_DMABUF_NAME


class BuffersMixin:
    """linux-dmabuf served here, and Android's buffers shown through the CPU."""

    # -- linux-dmabuf served here ---------------------------------------------------------
    # cpu_buffers with a compositor that offers no linux-dmabuf (Weston drawing in software, on an
    # X11 desktop): the HWC still needs one for Android's buffers. We serve it, and its buffers
    # reach the compositor as shared memory (_dmabuf_request), so nothing of it goes upstream.

    def serve_dmabuf(self):
        return bool(self.cfg.cpu_buffers) and all(g != "zwp_linux_dmabuf_v1" for g, _ in self.globals.values())

    @staticmethod
    def own_dmabuf_global(rid):
        return msg(rid, P.WL_REGISTRY_EV_GLOBAL, "usu", OWN_DMABUF_NAME, "zwp_linux_dmabuf_v1", 3)

    def _own(self, oid, iface):
        self.objs[oid] = iface
        self.own_dmabuf.add(oid)
        self.tr.iface[oid] = iface      # so the Stream counts the fds of its requests

    def _own_dmabuf_bind(self, new, version):
        self._own(new, "zwp_linux_dmabuf_v1")
        # formats wl_shm takes as they are; LINEAR, since each frame is read through the CPU
        for fmt in (P.DRM_FORMAT_ARGB8888, P.DRM_FORMAT_XRGB8888, P.DRM_FORMAT_ABGR8888, P.DRM_FORMAT_XBGR8888):
            self.to_client(msg(new, P.ZWP_LINUX_DMABUF_EV_FORMAT, "u", fmt))
            if version >= 3:
                self.to_client(msg(new, P.ZWP_LINUX_DMABUF_EV_MODIFIER, "uuu", fmt, 0, P.DRM_FORMAT_MOD_LINEAR))
        return []

    def _own_dmabuf_request(self, obj, iface, op, r):
        if iface == "zwp_linux_dmabuf_v1":
            if op == P.ZWP_LINUX_DMABUF_CREATE_PARAMS:
                self._own(r.n(), "zwp_linux_buffer_params_v1")
            out = None
        elif op == P.ZWP_LINUX_BUFFER_PARAMS_CREATE:      # the HWC creates immed; refuse the rest
            for plane in self.dmabuf_planes.pop(obj, []):
                os.close(plane[0])
            self.to_client(msg(obj, P.ZWP_LINUX_BUFFER_PARAMS_EV_FAILED))
            out = None
        else:
            out = self._dmabuf_request(obj, iface, op, r)
        if op == (P.ZWP_LINUX_DMABUF_DESTROY if iface == "zwp_linux_dmabuf_v1" else P.ZWP_LINUX_BUFFER_PARAMS_DESTROY):
            self.own_dmabuf.discard(obj)
            self.objs.pop(obj, None)
            self.tr.iface.pop(obj, None)
            self.to_client(msg(1, P.WL_DISPLAY_EV_DELETE_ID, "u", obj))
        return out or []

    def _dmabuf_request(self, obj, iface, op, r):
        """cpu_buffers: Android's dmabufs reach the compositor as shared memory. A compositor may
        not import dmabufs from another device (GNOME on NVIDIA doesn't, from vkms or an iGPU).
        "shared": vkms's linear ones go over the same fd, mapped where they are. A render node:
        the buffer gets memory of our own, which each attach fills through that GPU (cfg.gpu)."""
        if iface == "zwp_linux_dmabuf_v1":
            if op == P.ZWP_LINUX_DMABUF_CREATE_PARAMS:
                self.objs[r.n()] = "zwp_linux_buffer_params_v1"
            return None
        if op == P.ZWP_LINUX_BUFFER_PARAMS_ADD:
            fd = self.c2s.peek_fd()
            if fd is not None:
                r.u()                       # plane index
                offset, stride, hi, lo = r.u(), r.u(), r.u(), r.u()
                self.dmabuf_planes.setdefault(obj, []).append((fd, offset, stride, hi << 32 | lo))
            return None
        if op not in (P.ZWP_LINUX_BUFFER_PARAMS_CREATE_IMMED, P.ZWP_LINUX_BUFFER_PARAMS_DESTROY):
            return None
        planes = self.dmabuf_planes.pop(obj, [])
        try:
            if op == P.ZWP_LINUX_BUFFER_PARAMS_DESTROY or self.shm is None:
                return None
            buf, width, height, fmt = r.n(), r.i(), r.i(), r.u()
            kind = (len(planes), planes[0][3] if planes else None, fmt)
            if len(planes) != 1 and kind not in self.dmabuf_kept:
                self.dmabuf_kept.add(kind)
                sys.stderr.write("proxy: dmabuf with {} planes left as is\n".format(len(planes)))
            if len(planes) != 1:
                return None
            fd, offset, stride, modifier = planes[0]
            code = {P.DRM_FORMAT_ARGB8888: 0, P.DRM_FORMAT_XRGB8888: 1}.get(fmt, fmt)
            if getattr(self.cfg.gpu, "rgba", False):   # read back as RGBA bytes, whatever its format
                code = P.DRM_FORMAT_XBGR8888 if fmt in (P.DRM_FORMAT_XRGB8888, P.DRM_FORMAT_XBGR8888) \
                    else P.DRM_FORMAT_ABGR8888
            size = offset + stride * height
            pool_fd = None
            if code not in self.shm_formats:
                pass
            elif self.cfg.gpu:
                bo = self.cfg.gpu.import_buffer(fd, width, height, fmt, offset, stride, modifier)
                if bo:
                    # Our rows as Mesa maps the buffer's, so each attach copies the frame in one go
                    # (row by row it took 1.15 ms for 900x1600 instead of 0.34)
                    stride = self.cfg.gpu.map_stride(bo, width, height) or stride
                    offset, size = 0, stride * height
                    try:
                        pool_fd = os.memfd_create("palemu-frame", os.MFD_CLOEXEC)
                        os.ftruncate(pool_fd, size)
                        self.copies[buf] = (bo, width, height, mmap.mmap(pool_fd, size), stride)
                    except OSError:
                        self.cfg.gpu.free(bo)
                        if pool_fd is not None:
                            os.close(pool_fd)
                        raise
            elif modifier in (P.DRM_FORMAT_MOD_LINEAR, P.DRM_FORMAT_MOD_INVALID) and \
                    os.lseek(fd, 0, os.SEEK_END) >= size:
                pool_fd = fd
                planes.clear()              # the fd now travels with create_pool
            if pool_fd is None:
                if kind not in self.dmabuf_kept:
                    self.dmabuf_kept.add(kind)
                    sys.stderr.write("proxy: dmabuf modifier {:#x} format {:#x} left as is\n".format(modifier, fmt))
                return None
            pool = self.new_id("pool")
            self.objs[buf] = "wl_buffer"
            return [(msg(self.shm, P.WL_SHM_CREATE_POOL, "ni", pool, size), [pool_fd]),
                    msg(pool, P.WL_SHM_POOL_CREATE_BUFFER, "niiiiu", buf, offset, width, height, stride, code),
                    msg(pool, P.WL_SHM_POOL_DESTROY)]
        finally:
            for plane in planes:
                os.close(plane[0])
