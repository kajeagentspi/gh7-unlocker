#!/usr/bin/env python3
"""
Pure-Python USB transport for Panasonic Lumix DC-GH7 (FW 1.8) service mode (04DA:2370).

Uses backend-neutral `pyusb` + `libusb-package` across macOS, Linux, and Windows:
  pip install pyusb libusb-package
  (Windows: bind the WinUSB driver to 04DA:2370 via Zadig if not detected.)
  (Android Termux: pkg install python libusb termux-api; uses libusb_wrap_sys_device
   automatically when a Termux USB file descriptor is passed.)
"""

import ctypes
import ctypes.util
import errno
import os
import re
import stat
import struct
import sys
import time

try:
    import usb.core as _usb_core
    import usb.util as _usb_util
except ImportError:
    _usb_core = None
    _usb_util = None

PANASONIC_VID = 0x04DA
GH7_SERVICE_PID = 0x2370

DRAM_BASE = 0x400000000
VA_TO_PA = 0x300000000

VA_MODEL = 0x10F88C020      # 16 bytes: NUL-terminated ASCII ("DC-GH7")
TARGET_MODEL = "DC-GH7"
TARGET_FW = "1.8"

LIBUSB_ENDPOINT_OUT = 0x00
LIBUSB_REQUEST_TYPE_VENDOR = 0x40
LIBUSB_OPTION_NO_DEVICE_DISCOVERY = 2
LIBUSB_ERROR_NO_DEVICE = -4

CLASS_LEN = {
    0x08: 16,
    0x01: 1030,
    0x02: 32774,
    0x03: 8198,
    0x04: 4102,
    0x05: 106,
    0x10: 262,
}


class USBError(RuntimeError):
    """Base USB transport error."""

    def __init__(self, msg, errno_val=None, backend_error_code=None):
        super().__init__(msg)
        self.errno = errno_val
        self.backend_error_code = backend_error_code


class StalledError(USBError):
    """USB channel wedged or camera disconnected; requires cable replug."""


class ReplyError(USBError):
    """Malformed or rejected reply frame from camera."""


class TransportError(ReplyError):
    """Short/corrupt/unexpected reply frame (transient, safe to retry)."""


class StatusError(ReplyError):
    """Camera returned non-zero status byte."""


def find_usb_device(vid=PANASONIC_VID, pid=GH7_SERVICE_PID):
    """Find Lumix Service Mode device using backend-neutral pyusb discovery."""
    if _usb_core is None:
        raise SystemExit("pyusb is required: pip install pyusb libusb-package")
    try:
        return _usb_core.find(idVendor=vid, idProduct=pid)
    except _usb_core.NoBackendError:
        be = None
        try:
            import libusb_package
            be = libusb_package.get_libusb1_backend()
        except ImportError:
            pass
        if be is None:
            from usb.backend import libusb1
            be = libusb1.get_backend(
                find_library=lambda n: next(
                    (
                        p
                        for p in (
                            ctypes.util.find_library(n),
                            "/opt/homebrew/lib/libusb-1.0.dylib",
                            "/usr/local/lib/libusb-1.0.dylib",
                            "/opt/local/lib/libusb-1.0.dylib",
                        )
                        if p and (os.path.exists(p) or "/" not in p)
                    ),
                    None,
                )
            )
        if be is None:
            raise SystemExit(
                "No pyusb backend found.\n"
                "Install `pip install libusb-package`, `brew install libusb`, or `sudo apt install libusb-1.0-0`."
            )
        return _usb_core.find(idVendor=vid, idProduct=pid, backend=be)


def _load_termux_libusb():
    """Load libusb-1.0 via ctypes (only used for Termux termux-usb fd wrapping)."""
    candidates = [
        ctypes.util.find_library("usb-1.0"),
        "libusb-1.0.so",
        "libusb-1.0.so.0",
        "/data/data/com.termux/files/usr/lib/libusb-1.0.so",
        "/opt/homebrew/lib/libusb-1.0.dylib",
        "/usr/local/lib/libusb-1.0.dylib",
    ]
    lib = None
    for name in candidates:
        if not name:
            continue
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError:
            continue
    if lib is None:
        raise SystemExit(
            "ERROR: Could not load libusb-1.0 for Termux USB fd wrapping.\n"
            "  Termux: pkg install libusb termux-api"
        )

    lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.libusb_init.restype = ctypes.c_int
    lib.libusb_exit.argtypes = [ctypes.c_void_p]
    lib.libusb_exit.restype = None

    if hasattr(lib, "libusb_set_option"):
        lib.libusb_set_option.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_set_option.restype = ctypes.c_int
    if hasattr(lib, "libusb_wrap_sys_device"):
        lib.libusb_wrap_sys_device.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ssize_t,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.libusb_wrap_sys_device.restype = ctypes.c_int

    lib.libusb_open_device_with_vid_pid.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint16,
        ctypes.c_uint16,
    ]
    lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
    lib.libusb_close.argtypes = [ctypes.c_void_p]
    lib.libusb_close.restype = None
    lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_claim_interface.restype = ctypes.c_int
    lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_release_interface.restype = ctypes.c_int
    lib.libusb_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_detach_kernel_driver.restype = ctypes.c_int
    lib.libusb_clear_halt.argtypes = [ctypes.c_void_p, ctypes.c_ubyte]
    lib.libusb_clear_halt.restype = ctypes.c_int
    lib.libusb_control_transfer.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint16,
        ctypes.c_uint16,
        ctypes.c_void_p,
        ctypes.c_uint16,
        ctypes.c_uint,
    ]
    lib.libusb_control_transfer.restype = ctypes.c_int
    lib.libusb_bulk_transfer.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ubyte,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
    ]
    lib.libusb_bulk_transfer.restype = ctypes.c_int
    lib.libusb_strerror.argtypes = [ctypes.c_int]
    lib.libusb_strerror.restype = ctypes.c_char_p
    return lib


def is_usb_fd(fd):
    """Return True if fd is an open character device (Termux termux-usb)."""
    if fd < 3:
        return False
    try:
        return stat.S_ISCHR(os.fstat(fd).st_mode)
    except OSError:
        return False


def _libusb_rc(text):
    m = re.search(r"(-?\d+) \(", text)
    return int(m.group(1)) if m else None


def _is_no_device(err):
    if getattr(err, "errno", None) == errno.ENODEV:
        return True
    if getattr(err, "backend_error_code", None) == LIBUSB_ERROR_NO_DEVICE:
        return True
    return _libusb_rc(str(err)) == LIBUSB_ERROR_NO_DEVICE


def frame_op75(widx):
    """Build 16-byte OP 0x75 RAM-relative halfword read frame."""
    b = bytearray(16)
    b[0], b[1], b[2], b[3] = 0x08, 0x00, 0xFF, 0x75
    struct.pack_into("<I", b, 4, widx & 0xFFFFFFFF)
    b[14] = sum(b[1:14]) & 0xFF
    return bytes(b)


def frame_op76(widx, val16):
    """Build 16-byte OP 0x76 RAM-relative volatile DRAM halfword write frame."""
    b = bytearray(16)
    b[0], b[1], b[2], b[3] = 0x08, 0x00, 0xFF, 0x76
    struct.pack_into("<I", b, 4, widx & 0xFFFFFFFF)
    struct.pack_into("<H", b, 8, val16 & 0xFFFF)
    b[15] = sum(b[1:15]) & 0xFF
    return bytes(b)



OP5C_CAVE_VA = 0x11DC69E00
OP5C_ENTRY_VA = 0x120C00180
OP5C_NORM_VA = 0x120C00208
OP5C_DONE_VA = 0x120C0024C

# Expected stock code around OP 0x5C handler (0x120C00180) in GH7 FW 1.8
OP5C_ANCHORS = (
    (0x120C00180, 0xA9BE7BF3),  # stp x19, x30, [sp, #-0x20]!
    (0x120C00184, 0xAA0003F3),  # mov x19, x0
    (0x120C0019C, 0x39401260),  # ldrb w0, [x19, #4]
    (0x120C00200, 0x528080C2),  # mov w2, #0x406
    (0x120C00208, 0x4B030000),  # sub w0, w0, w3
    (0x120C0020C, 0xB9000022),  # str w2, [x1]
    (0x120C0024C, 0x52800020),  # mov w0, #1
)

OP5C_STOCK_WORDS = (
    (0x120C00188, 0x5282C2E2),  # mov w2, #0x1617
    (0x120C0018C, 0x90000000),  # adrp x0, #0x120c00000
    (0x120C00190, 0xF9416801),  # ldr x1, [x0, #0x2d0]
    (0x120C00194, 0x52800000),  # mov w0, #0
    (0x120C00204, 0xA94103E3),  # ldp x3, x0, [sp, #0x10]
)


def _enc_b(from_va, to_va):
    return 0x14000000 | (((to_va - from_va) // 4) & 0x03FFFFFF)


def _enc_bcond(cond, from_va, to_va):
    return 0x54000000 | ((((to_va - from_va) // 4) & 0x7FFFF) << 5) | cond


def _enc_cbz_w(rt, from_va, to_va):
    return 0x34000000 | ((((to_va - from_va) // 4) & 0x7FFFF) << 5) | rt


OP5C_HOOK_WORDS = (
    (0x120C00188, 0x14000005),  # b 0x120c0019c (skip debug log)
    (0x120C0018C, 0xA94103E3),  # ldp x3, x0, [sp, #0x10]
    (0x120C00190, 0xB25E0063),  # orr x3, x3, #0x400000000
    (0x120C00194, _enc_b(0x120C00194, OP5C_CAVE_VA)),
    (0x120C00204, 0x17FFFFE2),  # b 0x120c0018c (written LAST on arm, restored FIRST on disarm)
)


def build_op5c_cave_blob():
    """Build 28-instruction (112B) OP 0x5C bulk-read/write accelerator at OP5C_CAVE_VA."""
    c = OP5C_CAVE_VA
    insns = [
        0x39403264,                                  # +0x00: ldrb w4, [x19, #12]
        0x7102EC9F,                                  # +0x04: cmp  w4, #0xbb
        _enc_bcond(0, c + 0x08, c + 0x10),           # +0x08: b.eq .bulk_write
        _enc_b(c + 0x0C, OP5C_NORM_VA),              # +0x0C: b    0x120c00208 (normal 1KiB OP 0x5C read)
        0xB9000022,                                  # +0x10: .bulk_write: str w2, [x1]
        0x91004264,                                  # +0x14: add  x4, x19, #0x10
        0x52800005,                                  # +0x18: mov  w5, #0
        0x78402486,                                  # +0x1C: .outer: ldrh w6, [x4], #2 (va_lo16)
        0x78402487,                                  # +0x20: ldrh w7, [x4], #2 (va_hi16)
        0x78402488,                                  # +0x24: ldrh w8, [x4], #2 (n_hw)
        _enc_cbz_w(8, c + 0x28, c + 0x60),           # +0x28: cbz  w8, .done
        0x2A0740C6,                                  # +0x2C: orr  w6, w6, w7, lsl #16
        0xD2C00027,                                  # +0x30: mov  x7, #0x100000000
        0xAA0600E7,                                  # +0x34: orr  x7, x7, x6
        0x78402489,                                  # +0x38: .inner: ldrh w9, [x4], #2
        0x790000E9,                                  # +0x3C: strh w9, [x7]
        0xD50B7A27,                                  # +0x40: dc   cvac, x7
        0xD5033B9F,                                  # +0x44: dsb  ish
        0xD50B7527,                                  # +0x48: ic   ivau, x7
        0x910008E7,                                  # +0x4C: add  x7, x7, #2
        0x110004A5,                                  # +0x50: add  w5, w5, #1
        0x71000508,                                  # +0x54: subs w8, w8, #1
        _enc_bcond(1, c + 0x58, c + 0x38),           # +0x58: b.ne .inner
        _enc_b(c + 0x5C, c + 0x1C),                  # +0x5C: b    .outer
        0xD5033F9F,                                  # +0x60: .done: dsb sy
        0xD5033FDF,                                  # +0x64: isb
        0x79000A65,                                  # +0x68: strh w5, [x19, #4]
        _enc_b(c + 0x6C, OP5C_DONE_VA),              # +0x6C: b    0x120c0024c
    ]
    return b"".join(struct.pack("<I", w) for w in insns)


def frame_op5c_read(start_lo32, end_lo32):
    """Build 1030-byte Class-1 OP 0x5C frame reading [start_lo32, end_lo32) in 0x4_xxxx_xxxx."""
    b = bytearray(1030)
    b[0], b[1], b[2], b[3] = 0x01, 0x00, 0xFF, 0x5C
    struct.pack_into("<II", b, 4, start_lo32 & 0xFFFFFFFF, end_lo32 & 0xFFFFFFFF)
    b[12] = 0x01
    b[1028] = sum(b[1:1028]) & 0xFF
    return bytes(b)


def frame_op5c_write(records_bytes):
    """Build 1030-byte Class-1 OP 0x5C 0xBB bulk-write frame from pre-packed records."""
    if len(records_bytes) > 1006:
        raise ValueError(f"OP 0x5C write payload too large: {len(records_bytes)} > 1006")
    b = bytearray(1030)
    b[0], b[1], b[2], b[3] = 0x01, 0x00, 0xFF, 0x5C
    b[12] = 0xBB
    b[16 : 16 + len(records_bytes)] = records_bytes
    b[1028] = sum(b[1:1028]) & 0xFF
    return bytes(b)


def check_frame(rep, cls, op):
    """Validate reply length, class/opcode header, checksum, and status."""
    n = CLASS_LEN[cls]
    if len(rep) != n:
        raise TransportError(f"short reply: {len(rep)} of {n} bytes")
    if rep[0] != cls or rep[3] != op:
        raise TransportError(
            f"unexpected reply header {rep[:4].hex()} (want {cls:02x} 00 FF {op:02x})"
        )
    if rep[n - 2] != (sum(rep[1 : n - 2]) & 0xFF):
        raise TransportError(
            f"bad checksum (rx {rep[n - 2]:02x}, calc {sum(rep[1:n-2]) & 0xFF:02x})"
        )
    if rep[n - 1] != 0:
        raise StatusError(f"camera returned status 0x{rep[n - 1]:02x}")


class LumixUSB:
    """Single-handle USB transport for Panasonic service-mode USB (pyusb + Termux fd)."""

    def __init__(
        self,
        vid=PANASONIC_VID,
        pid=GH7_SERVICE_PID,
        fd=None,
        iface=0,
        ep_out=0x01,
        ep_in=None,
        timeout_ms=1500,
    ):
        self.vid = vid
        self.pid = pid
        self.fd = fd
        self.iface = iface
        self.ep_out = ep_out
        self.ep_in = ep_in
        self.timeout_ms = timeout_ms
        self.dev = None
        self.lib = _load_termux_libusb() if fd is not None else None
        self.ctx = ctypes.c_void_p()
        self.handle = ctypes.c_void_p()
        self.open()

    def open(self):
        self.close()
        if self.fd is not None:
            if hasattr(self.lib, "libusb_set_option"):
                self.lib.libusb_set_option(None, LIBUSB_OPTION_NO_DEVICE_DISCOVERY)
            rc = self.lib.libusb_init(ctypes.byref(self.ctx))
            if rc != 0:
                raise USBError(f"libusb_init failed: {self.err(rc)}")
            if not hasattr(self.lib, "libusb_wrap_sys_device"):
                raise USBError("libusb_wrap_sys_device missing (need libusb >= 1.0.23)")
            rc = self.lib.libusb_wrap_sys_device(
                self.ctx, ctypes.c_ssize_t(self.fd), ctypes.byref(self.handle)
            )
            if rc != 0 or not self.handle:
                raise USBError(f"libusb_wrap_sys_device(fd={self.fd}) failed: {self.err(rc)}")
            self.lib.libusb_detach_kernel_driver(self.handle, self.iface)
            rc = self.lib.libusb_claim_interface(self.handle, self.iface)
            if rc != 0:
                self.close()
                raise USBError(f"libusb_claim_interface({self.iface}) failed: {self.err(rc)}")
            return

        dev = find_usb_device(self.vid, self.pid)
        if dev is None:
            hint = (
                "\nOn Windows, bind the WinUSB driver to 04DA:2370 via Zadig."
                if os.name == "nt"
                else ""
            )
            raise USBError(
                f"Camera {self.vid:04X}:{self.pid:04X} not found. "
                "Ensure GH7 is in service mode and connected via USB.\n"
                "If the channel stalled, unplug and replug the USB cable (camera stays in service mode)."
                f"{hint}"
            )
        try:
            try:
                dev.detach_kernel_driver(self.iface)
            except (NotImplementedError, _usb_core.USBError):
                pass
            _usb_util.claim_interface(dev, self.iface)
        except _usb_core.USBError as e:
            try:
                _usb_util.dispose_resources(dev)
            except Exception:
                pass
            if getattr(e, "errno", None) == errno.EACCES:
                raise USBError(
                    "Permission denied opening GH7 USB device. "
                    "Retry with sudo or add a udev rule for 04da:2370.",
                    errno_val=e.errno,
                    backend_error_code=getattr(e, "backend_error_code", None),
                ) from e
            raise USBError(
                f"Could not claim GH7 USB interface {self.iface}: {e}",
                errno_val=getattr(e, "errno", None),
                backend_error_code=getattr(e, "backend_error_code", None),
            ) from e
        self.dev = dev

    def err(self, rc):
        msg = self.lib.libusb_strerror(rc)
        return f"{rc} ({msg.decode('utf-8', 'replace') if msg else 'unknown'})"

    def close(self):
        if self.dev is not None:
            try:
                _usb_util.release_interface(self.dev, self.iface)
            except Exception:
                pass
            try:
                _usb_util.dispose_resources(self.dev)
            except Exception:
                pass
            self.dev = None
        if self.handle:
            try:
                self.lib.libusb_release_interface(self.handle, self.iface)
            except Exception:
                pass
            try:
                self.lib.libusb_close(self.handle)
            except Exception:
                pass
            self.handle = ctypes.c_void_p()
        if self.ctx:
            try:
                self.lib.libusb_exit(self.ctx)
            except Exception:
                pass
            self.ctx = ctypes.c_void_p()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def ctl(self, index, timeout_ms=None):
        tmo = self.timeout_ms if timeout_ms is None else timeout_ms
        if self.dev is not None:
            try:
                self.dev.ctrl_transfer(
                    LIBUSB_REQUEST_TYPE_VENDOR | LIBUSB_ENDPOINT_OUT,
                    0,
                    0,
                    index,
                    None,
                    timeout=tmo,
                )
            except _usb_core.USBError as e:
                raise USBError(
                    f"ctl(wIndex={index}) failed: {e}",
                    errno_val=getattr(e, "errno", None),
                    backend_error_code=getattr(e, "backend_error_code", None),
                ) from e
            return
        rc = self.lib.libusb_control_transfer(
            self.handle,
            LIBUSB_REQUEST_TYPE_VENDOR | LIBUSB_ENDPOINT_OUT,
            0,
            0,
            index,
            None,
            0,
            tmo,
        )
        if rc < 0:
            raise USBError(f"ctl(wIndex={index}) failed: {self.err(rc)}")

    def bulk_out(self, data, timeout_ms=None):
        tmo = self.timeout_ms if timeout_ms is None else timeout_ms
        if self.dev is not None:
            try:
                xfer = self.dev.write(self.ep_out, data, timeout=tmo)
            except (_usb_core.USBError, ValueError) as e:
                raise USBError(
                    f"bulk_out(ep=0x{self.ep_out:02x}) failed: {e}",
                    errno_val=getattr(e, "errno", None),
                    backend_error_code=getattr(e, "backend_error_code", None),
                ) from e
            if xfer != len(data):
                raise USBError(
                    f"bulk_out(ep=0x{self.ep_out:02x}) short write: xfer={xfer}/{len(data)}"
                )
            return
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        xfer = ctypes.c_int(0)
        rc = self.lib.libusb_bulk_transfer(
            self.handle, self.ep_out, buf, len(data), ctypes.byref(xfer), tmo
        )
        if rc != 0 or xfer.value != len(data):
            raise USBError(
                f"bulk_out(ep=0x{self.ep_out:02x}) failed: {self.err(rc)} xfer={xfer.value}"
            )

    def bulk_in(self, ep, length, timeout_ms=None):
        tmo = self.timeout_ms if timeout_ms is None else timeout_ms
        if self.dev is not None:
            try:
                return bytes(self.dev.read(ep, length, timeout=tmo))
            except (_usb_core.USBError, ValueError) as e:
                raise USBError(
                    f"bulk_in(ep=0x{ep:02x}, len={length}) failed: {e}",
                    errno_val=getattr(e, "errno", None),
                    backend_error_code=getattr(e, "backend_error_code", None),
                ) from e
        buf = (ctypes.c_ubyte * length)()
        xfer = ctypes.c_int(0)
        rc = self.lib.libusb_bulk_transfer(
            self.handle, ep, buf, length, ctypes.byref(xfer), tmo
        )
        if rc != 0:
            raise USBError(f"bulk_in(ep=0x{ep:02x}, len={length}) failed: {self.err(rc)}")
        return bytes(buf[: xfer.value])

    def clear_halt(self, ep):
        if self.dev is not None:
            try:
                self.dev.clear_halt(ep)
            except (_usb_core.USBError, ValueError):
                pass
            return
        self.lib.libusb_clear_halt(self.handle, ep)

    def xfer(self, frame, gap_ms=20, timeout_ms=None):
        """One transaction: ctl(0) -> OUT -> sleep -> ctl(1) -> IN(1) -> ctl(1) -> IN(full)."""
        tmo = self.timeout_ms if timeout_ms is None else timeout_ms
        self.ctl(0, timeout_ms=tmo)
        self.bulk_out(frame, timeout_ms=tmo)
        if gap_ms > 0:
            time.sleep(gap_ms / 1000.0)
        self.ctl(1, timeout_ms=tmo)

        if self.ep_in is None:
            for cand in (0x81, 0x82):
                try:
                    tbyte = self.bulk_in(cand, 1, timeout_ms=tmo)
                    self.ep_in = cand
                    break
                except USBError:
                    self.clear_halt(cand)
            else:
                raise USBError("Could not read reply type byte on bulk IN 0x81 or 0x82")
        else:
            tbyte = self.bulk_in(self.ep_in, 1, timeout_ms=tmo)

        if len(tbyte) != 1:
            raise TransportError(f"Expected 1-byte type header, got {len(tbyte)}")

        cls = tbyte[0]
        rlen = CLASS_LEN.get(cls)
        if rlen is None:
            raise TransportError(f"Unknown reply class 0x{cls:02x}")

        self.ctl(1, timeout_ms=tmo)
        return self.bulk_in(self.ep_in, rlen, timeout_ms=tmo)


class Cam:
    """High-level GH7 DRAM read/write session with safe pacing and stall recovery."""

    MAX_ROUNDS = 3
    READ_GAP_MS = 20
    WRITE_GAP_MS = 12
    WRITE_SETTLE_S = 0.005
    TIMEOUT_MS = 1200
    DRAIN_MS = 300
    DRAIN_ROUNDS = 4
    DRAIN_BYTES = 262
    SETTLE_S = 0.05

    def __init__(self, link, replug_prompt=True):
        self.link = link
        self.replug_prompt = replug_prompt
        self.wide = False
        self._fast_mode = False
        self._fast_installed = False
        self._target_verified = False
        self.model = None
        self._cache = {}
        self.stats = {"reads": 0, "writes": 0, "retries": 0, "bulk_reads": 0, "bulk_writes": 0}

    def read_model(self):
        """Read NUL-terminated camera model string from DRAM (0x10F88C020, read-only OP 0x75)."""
        vas = [VA_MODEL + i for i in range(0, 16, 4)]
        words = self._read_u32_map_op75(vas)
        raw = b"".join(struct.pack("<I", words[va]) for va in vas)
        return raw.split(b"\x00", 1)[0].decode("ascii", "replace")

    def verify_target(self, expected_model=TARGET_MODEL):
        """Strictly scope all patches to Lumix DC-GH7 Firmware 1.8 before any DRAM write."""
        if self._target_verified:
            return self.model
        model = self.read_model()
        if model != expected_model:
            raise RuntimeError(
                f"ABORT: Connected camera model is {model!r}, expected {expected_model!r}. "
                "Refusing to patch an unsupported camera."
            )
        anchor_vas = [va for va, _ in OP5C_ANCHORS]
        cur = self._read_u32_map_op75(anchor_vas)
        for va, want in OP5C_ANCHORS:
            if cur[va] != want:
                raise RuntimeError(
                    f"ABORT: {expected_model} firmware signature mismatch (expected FW {TARGET_FW}) "
                    f"at {va:#x}: got {cur[va]:08x}, want {want:08x}. Refusing to patch."
                )
        self.model = model
        self._target_verified = True
        print(f"  [OK] Target verified: {model} (FW {TARGET_FW})")
        return model

    @staticmethod
    def widx(va):
        pa = va + VA_TO_PA
        if pa % 2 != 0 or not (DRAM_BASE <= pa < DRAM_BASE + 0x100000000):
            raise ValueError(f"VA {va:#x} (PA {pa:#x}) is outside aligned DRAM window")
        return (pa - DRAM_BASE) >> 1

    def _drain(self):
        ep_in = self.link.ep_in or 0x81
        for ep in (ep_in, self.link.ep_out):
            try:
                self.link.clear_halt(ep)
            except Exception:
                pass
        for _ in range(self.DRAIN_ROUNDS):
            try:
                self.link.ctl(1, timeout_ms=self.DRAIN_MS)
                data = self.link.bulk_in(ep_in, self.DRAIN_BYTES, timeout_ms=self.DRAIN_MS)
                if not data:
                    break
            except Exception:
                break
        time.sleep(self.SETTLE_S)

    def _wait_for_replug(self, reason):
        if not self.replug_prompt or not sys.stdin.isatty() or self.link.fd is not None:
            raise StalledError(
                f"USB channel stalled ({reason}). Unplug and replug the USB cable "
                "(camera stays in service mode) and re-run."
            )
        print(
            f"\n[USB STALL] {reason}\n"
            "  -> Unplug and replug the USB cable (camera stays in service mode),\n"
            "  -> then press Enter to resume...",
            file=sys.stderr,
            flush=True,
        )
        input()
        for _ in range(10):
            try:
                self.link.open()
                return
            except USBError:
                time.sleep(0.5)
        raise StalledError("Could not reopen camera after replug.")

    def _request(self, frame, gap_ms, parse, kind):
        while True:
            last = "no reply"
            for attempt in range(1, self.MAX_ROUNDS + 1):
                try:
                    return parse(self.link.xfer(frame, gap_ms=gap_ms, timeout_ms=self.TIMEOUT_MS))
                except StatusError:
                    raise
                except (USBError, ReplyError) as e:
                    self.stats["retries"] += 1
                    last = str(e)
                    if _is_no_device(e):
                        break
                    if attempt < self.MAX_ROUNDS:
                        self._drain()
            self._wait_for_replug(f"{kind} failed: {last}")

    @staticmethod
    def _parse_read(rep):
        check_frame(rep, 0x08, 0x36)
        return rep[4] | (rep[5] << 8)

    @staticmethod
    def _parse_pair(rep):
        check_frame(rep, 0x08, 0x36)
        return rep[4] | (rep[5] << 8), rep[6] | (rep[7] << 8)

    @staticmethod
    def _parse_ack(rep):
        check_frame(rep, 0x08, 0x01)
        val = rep[4] | (rep[5] << 8)
        if val != 0:
            raise StatusError(f"OP 0x76 NAK val=0x{val:04x}")

    def detect_wide(self, sample_vas):
        """Detect if OP 0x75 returns the next halfword in reply[6:8] (halves read traffic)."""
        agree = 0
        informative = 0
        for va in sample_vas:
            base = va & ~3
            h0, h1 = self._request(frame_op75(self.widx(base)), self.READ_GAP_MS, self._parse_pair, "op75")
            self._cache[base] = h0
            following = self._request(frame_op75(self.widx(base + 2)), self.READ_GAP_MS, self._parse_read, "op75")
            self._cache[base + 2] = following
            if h1 != 0 and h1 != h0:
                informative += 1
                if h1 == following:
                    agree += 1
            if informative and agree < informative:
                break
            if agree >= 2:
                break
        self.wide = informative >= 2 and agree == informative
        return self.wide

    def read16(self, va, use_cache=False):
        if use_cache and va in self._cache:
            return self._cache[va]
        self.stats["reads"] += 1
        if self.wide:
            base = va & ~3
            h0, h1 = self._request(frame_op75(self.widx(base)), self.READ_GAP_MS, self._parse_pair, f"op75@{va:#x}")
            self._cache[base] = h0
            self._cache[base + 2] = h1
            return h0 if base == va else h1
        val = self._request(frame_op75(self.widx(va)), self.READ_GAP_MS, self._parse_read, f"op75@{va:#x}")
        self._cache[va] = val
        return val


    def _read_u32_map_op75(self, vas):
        hws = []
        for va in vas:
            hws.append(va)
            hws.append(va + 2)
        m = {}
        for va in sorted(set(hws)):
            self.stats["reads"] += 1
            m[va] = self._request(frame_op75(self.widx(va)), self.READ_GAP_MS, self._parse_read, f"op75@{va:#x}")
        return {va: (m[va] | (m[va + 2] << 16)) for va in vas}

    def _write16_op76(self, va, val16):
        if not self._target_verified:
            self.verify_target()
        self.stats["writes"] += 1
        self._cache.pop(va, None)
        self._request(
            frame_op76(self.widx(va), val16),
            self.WRITE_GAP_MS,
            self._parse_ack,
            f"op76@{va:#x}",
        )
        time.sleep(self.WRITE_SETTLE_S)

    def _op5c_read_chunk(self, start_pa, nbytes):
        if nbytes <= 0 or nbytes > 1024 or (nbytes & 1) or (start_pa & 1):
            raise ValueError(f"Bad OP 0x5C read chunk: pa={start_pa:#x} len={nbytes}")
        if (start_pa >> 32) != ((start_pa + nbytes - 1) >> 32):
            raise ValueError("OP 0x5C read crosses 4 GiB boundary")
        start32 = start_pa & 0xFFFFFFFF
        end32 = (start32 + nbytes) & 0xFFFFFFFF
        self.stats["bulk_reads"] += 1
        self.stats["reads"] += 1
        frame = frame_op5c_read(start32, end32)

        def parse(rep):
            check_frame(rep, 0x01, 0x05)
            return rep[4 : 4 + nbytes]

        return self._request(frame, 2, parse, f"op5c_r@{start_pa:#x}+{nbytes}")

    def _op5c_write_runs(self, runs):
        """Pack [(va, [u16, ...]), ...] into 1030B OP 0x5C 0xBB bulk-write frames."""
        if not self._target_verified:
            self.verify_target()
        buf = bytearray()
        total_hw = 0
        max_body = 1006  # leaves >= 6 bytes of zero terminator before checksum byte 1028

        def flush():
            nonlocal buf, total_hw
            if not buf:
                return
            frame = frame_op5c_write(buf)
            expect_hw = total_hw
            self.stats["bulk_writes"] += 1
            self.stats["writes"] += 1

            def parse(rep):
                check_frame(rep, 0x01, 0x05)
                got_hw = struct.unpack_from("<H", rep, 4)[0]
                if got_hw != expect_hw:
                    raise ReplyError(f"OP 0x5C write count mismatch: got {got_hw}, want {expect_hw}")

            self._request(frame, 2, parse, f"op5c_w({expect_hw}hw)")
            buf = bytearray()
            total_hw = 0

        for va, vals in runs:
            if not (0x100000000 <= va < 0x200000000) or (va & 1):
                raise ValueError(f"OP 0x5C write target VA invalid/unaligned: {va:#x}")
            idx = 0
            while idx < len(vals):
                if len(buf) + 8 > max_body:
                    flush()
                avail_hw = (max_body - len(buf) - 6) // 2
                take = min(avail_hw, len(vals) - idx)
                cur_va = va + idx * 2
                buf += struct.pack("<HHH", cur_va & 0xFFFF, (cur_va >> 16) & 0xFFFF, take)
                buf += struct.pack(f"<{take}H", *vals[idx : idx + take])
                total_hw += take
                idx += take
        flush()

    def enable_fast_mode(self):
        """Install 1 KiB OP 0x5C USB bulk-DMA cave at 0x11DC69E00 (100% volatile)."""
        if self._fast_mode:
            return
        self.verify_target()
        cave_blob = build_op5c_cave_blob()
        cave_vas = [OP5C_CAVE_VA + i for i in range(0, len(cave_blob), 4)]
        hook_vas = [va for va, _ in OP5C_HOOK_WORDS]
        anchor_vas = [va for va, _ in OP5C_ANCHORS]
        cur = self._read_u32_map_op75(anchor_vas + hook_vas + cave_vas[:4])
        for va, want in OP5C_ANCHORS:
            if cur[va] != want:
                raise RuntimeError(f"OP 0x5C anchor mismatch @ {va:#x}: got {cur[va]:08x}, want {want:08x}")

        already_armed = (
            cur[0x120C00204] == OP5C_HOOK_WORDS[4][1]
            and cur[0x120C00194] == OP5C_HOOK_WORDS[3][1]
            and cur[OP5C_CAVE_VA] == struct.unpack_from("<I", cave_blob, 0)[0]
        )
        if not already_armed:
            stock_map = dict(OP5C_STOCK_WORDS)
            for va in hook_vas:
                if cur[va] != stock_map[va]:
                    raise RuntimeError(f"Unexpected instruction at OP 0x5C {va:#x}: {cur[va]:08x}")
            # Verify full cave zero-padded before writing
            cave_all = self._read_u32_map_op75(cave_vas)
            for va in cave_vas:
                if cave_all[va] != 0:
                    raise RuntimeError(f"OP 0x5C cave @ {va:#x} not zero: {cave_all[va]:08x}")
            for i in range(0, len(cave_blob), 2):
                hw = struct.unpack_from("<H", cave_blob, i)[0]
                if hw != 0:
                    self._write16_op76(OP5C_CAVE_VA + i, hw)
            # Install 0x120C00188..194 first, then arm 0x120C00204 LAST!
            for va, w in OP5C_HOOK_WORDS:
                self._write16_op76(va, w & 0xFFFF)
                self._write16_op76(va + 2, (w >> 16) & 0xFFFF)
            self._fast_installed = True
        self._fast_mode = True
        self._cache.clear()

    def disable_fast_mode(self):
        """Atomically restore stock OP 0x5C handler and zero the 112B cave."""
        if not self._fast_mode and not self._fast_installed:
            return
        self._fast_mode = False
        try:
            # Disarm 0x120C00204 FIRST, then restore 0x120C00188..194
            for va, w in reversed(OP5C_STOCK_WORDS):
                self._write16_op76(va, w & 0xFFFF)
                self._write16_op76(va + 2, (w >> 16) & 0xFFFF)
            cave_len = len(build_op5c_cave_blob())
            for i in range(0, cave_len, 2):
                self._write16_op76(OP5C_CAVE_VA + i, 0)
        finally:
            self._fast_installed = False
            self._cache.clear()

    def fast_mode(self, enabled=True):
        """Context manager enabling OP 0x5C bulk USB transfers with guaranteed cleanup."""
        cam = self

        class _FastCtx:
            def __enter__(self_ctx):
                if enabled:
                    cam.enable_fast_mode()
                return cam

            def __exit__(self_ctx, *_):
                if enabled:
                    cam.disable_fast_mode()

        return _FastCtx()

    def read_bytes(self, va, length):
        """Read arbitrary byte slice from DRAM VA."""
        if length == 0:
            return b""
        pa = va + VA_TO_PA
        start = pa & ~1
        end = (pa + length + 1) & ~1
        chunks = []
        if self._fast_mode:
            cur = start
            while cur < end:
                n = min(1024, end - cur)
                chunks.append(self._op5c_read_chunk(cur, n))
                cur += n
        else:
            for cur in range(start, end, 2):
                hw = self.read16(cur - VA_TO_PA)
                chunks.append(struct.pack("<H", hw))
        raw = b"".join(chunks)
        lead = pa - start
        return raw[lead : lead + length]

    def write_blob(self, base_va, data):
        """Write a contiguous even-sized byte buffer to DRAM VA."""
        if len(data) & 1 or (base_va & 1):
            raise ValueError("write_blob requires even VA and even byte length")
        if not data:
            return
        vals = list(struct.unpack(f"<{len(data) // 2}H", data))
        if self._fast_mode:
            self._op5c_write_runs([(base_va, vals)])
            for i in range(len(vals)):
                self._cache.pop(base_va + i * 2, None)
        else:
            for i, v in enumerate(vals):
                self._write16_op76(base_va + i * 2, v)

    def write16_pairs(self, pairs):
        """Write [(va, val16), ...] using OP 0x5C bulk DMA when fast mode is active."""
        if not pairs:
            return
        if not self._fast_mode:
            for va, val16 in pairs:
                self._write16_op76(va, val16)
            return
        # Group contiguous halfwords in given order (preserves caller hook ordering when non-contiguous!)
        runs = []
        cur_va = None
        cur_vals = []
        for va, val16 in pairs:
            self._cache.pop(va, None)
            if cur_va is not None and va == cur_va + len(cur_vals) * 2:
                cur_vals.append(val16 & 0xFFFF)
            else:
                if cur_vals:
                    runs.append((cur_va, cur_vals))
                cur_va = va
                cur_vals = [val16 & 0xFFFF]
        if cur_vals:
            runs.append((cur_va, cur_vals))
        self._op5c_write_runs(runs)

    def read_u16_map(self, vas):
        self._cache.clear()
        uniq = sorted(set(vas))
        if not uniq:
            return {}
        if not self._fast_mode:
            out = {}
            for va in uniq:
                out[va] = self.read16(va, use_cache=self.wide)
            return out
        # Coalesce sorted VAs within 1024B span / <=512B gap into 1 KiB OP 0x5C DMA chunks
        out = {}
        i = 0
        while i < len(uniq):
            s = uniq[i]
            j = i + 1
            while j < len(uniq) and (uniq[j] + 2 - s) <= 1024 and (uniq[j] - uniq[j - 1]) <= 512:
                j += 1
            e = uniq[j - 1] + 2
            raw = self._op5c_read_chunk(s + VA_TO_PA, e - s)
            for k in range(i, j):
                va = uniq[k]
                val = struct.unpack_from("<H", raw, va - s)[0]
                out[va] = val
                self._cache[va] = val
            i = j
        return out

    def write16(self, va, val16):
        self._write16_op76(va, val16)

    def read_pa_u16_map(self, pas):
        va_map = self.read_u16_map([pa - VA_TO_PA for pa in pas])
        return {va + VA_TO_PA: val for va, val in va_map.items()}

    def write_pa16(self, pa, val16):
        self.write16(pa - VA_TO_PA, val16)
