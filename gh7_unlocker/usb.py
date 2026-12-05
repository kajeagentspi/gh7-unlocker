#!/usr/bin/env python3
"""
Pure-Python USB transport for Panasonic Lumix DC-GH7 service mode (04DA:2370).

Uses standard-library `ctypes` + `libusb-1.0` (no pip packages required):
  - macOS:          brew install libusb
  - Ubuntu/Debian:  sudo apt install libusb-1.0-0
  - Android Termux: pkg install libusb termux-api
                    termux-usb -r -e "python3 gh7_perfect_lenses.py --apply" /dev/bus/usb/...
"""

import ctypes
import ctypes.util
import os
import re
import stat
import struct
import sys
import time

PANASONIC_VID = 0x04DA
GH7_SERVICE_PID = 0x2370

DRAM_BASE = 0x400000000
VA_TO_PA = 0x300000000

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


class StalledError(USBError):
    """USB channel wedged or camera disconnected; requires cable replug."""


class ReplyError(USBError):
    """Malformed or rejected reply frame from camera."""


class TransportError(ReplyError):
    """Short/corrupt/unexpected reply frame (transient, safe to retry)."""


class StatusError(ReplyError):
    """Camera returned non-zero status byte."""


def load_libusb():
    """Load libusb-1.0 shared library across macOS, Linux, and Termux."""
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
            "ERROR: Could not load libusb-1.0.\n"
            "  macOS:   brew install libusb\n"
            "  Ubuntu:  sudo apt install libusb-1.0-0\n"
            "  Termux:  pkg install libusb"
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
    """Single-handle libusb-1.0 transport for Panasonic service-mode USB."""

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
        self.lib = load_libusb()
        self.vid = vid
        self.pid = pid
        self.fd = fd
        self.iface = iface
        self.ep_out = ep_out
        self.ep_in = ep_in
        self.timeout_ms = timeout_ms
        self.ctx = ctypes.c_void_p()
        self.handle = ctypes.c_void_p()
        self.open()

    def open(self):
        self.close()
        if self.fd is not None and hasattr(self.lib, "libusb_set_option"):
            self.lib.libusb_set_option(None, LIBUSB_OPTION_NO_DEVICE_DISCOVERY)

        rc = self.lib.libusb_init(ctypes.byref(self.ctx))
        if rc != 0:
            raise USBError(f"libusb_init failed: {self.err(rc)}")

        if self.fd is not None:
            if not hasattr(self.lib, "libusb_wrap_sys_device"):
                raise USBError("libusb_wrap_sys_device missing (need libusb >= 1.0.23)")
            rc = self.lib.libusb_wrap_sys_device(
                self.ctx, ctypes.c_ssize_t(self.fd), ctypes.byref(self.handle)
            )
            if rc != 0 or not self.handle:
                raise USBError(f"libusb_wrap_sys_device(fd={self.fd}) failed: {self.err(rc)}")
        else:
            self.handle = self.lib.libusb_open_device_with_vid_pid(
                self.ctx, self.vid, self.pid
            )
            if not self.handle:
                raise USBError(
                    f"Camera {self.vid:04X}:{self.pid:04X} not found. "
                    "Ensure GH7 is in service mode and connected via USB.\n"
                    "If the channel stalled, unplug and replug the USB cable (camera stays in service mode).\n"
                    'On Termux run: termux-usb -r -e "python3 -m gh7_unlocker" /dev/bus/usb/...'
                )

        self.lib.libusb_detach_kernel_driver(self.handle, self.iface)
        rc = self.lib.libusb_claim_interface(self.handle, self.iface)
        if rc != 0:
            self.close()
            raise USBError(f"libusb_claim_interface({self.iface}) failed: {self.err(rc)}")

    def err(self, rc):
        msg = self.lib.libusb_strerror(rc)
        return f"{rc} ({msg.decode('utf-8', 'replace') if msg else 'unknown'})"

    def close(self):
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
        buf = (ctypes.c_ubyte * length)()
        xfer = ctypes.c_int(0)
        rc = self.lib.libusb_bulk_transfer(
            self.handle, ep, buf, length, ctypes.byref(xfer), tmo
        )
        if rc != 0:
            raise USBError(f"bulk_in(ep=0x{ep:02x}, len={length}) failed: {self.err(rc)}")
        return bytes(buf[: xfer.value])

    def clear_halt(self, ep):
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
        self._cache = {}
        self.stats = {"reads": 0, "writes": 0, "retries": 0}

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
                    if _libusb_rc(last) == LIBUSB_ERROR_NO_DEVICE:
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

    def read_u16_map(self, vas):
        self._cache.clear()
        out = {}
        for va in sorted(set(vas)):
            out[va] = self.read16(va, use_cache=self.wide)
        return out

    def write16(self, va, val16):
        self.stats["writes"] += 1
        self._cache.pop(va, None)
        self._request(
            frame_op76(self.widx(va), val16),
            self.WRITE_GAP_MS,
            self._parse_ack,
            f"op76@{va:#x}",
        )
        time.sleep(self.WRITE_SETTLE_S)

    def read_pa_u16_map(self, pas):
        va_map = self.read_u16_map([pa - VA_TO_PA for pa in pas])
        return {va + VA_TO_PA: val for va, val in va_map.items()}

    def write_pa16(self, pa, val16):
        self.write16(pa - VA_TO_PA, val16)
