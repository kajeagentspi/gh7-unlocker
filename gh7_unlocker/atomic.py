#!/usr/bin/env python3
"""
Shared ARM64 EL1 atomic patching engine and instruction encoders for Lumix DC-GH7 (FW 1.8).

Both `stabilization.py` and `af.py` use this engine so each module can be installed,
hot-updated, or reverted independently without stepping on the other's hooks or caves.

Cold RAM layout (zero-padded in stock GH7 FW 1.8):
  0x11DDE8040..0x11DDE8FFF  Stabilization Code Caves (63 clean cache lines, contiguous)
  0x11DDEE040..0x11DDEE23F  SYNC_RX_BUF (512B, 8 cache lines, owned by stabilization.py)
  0x11DDEE240..0x11DDEE3FF  SYNC_STATE (448B, 7 cache lines, owned by stabilization.py)
  0x11DDEE400..0x11DDEE4FF  Shared Atomic Engine (4 cache lines: CAVE_ENTRY + CAVE_ATOMIC + CAVE_ATOMIC_EXT)
  0x11DDEE5C0..0x11DDEE5FF  CTRL cache line (req, done, magic, sync_en, flush_va, flush_len)
  0x11DDEE600..0x11DDEE75F  PATCH_TABLE (43 x 8-byte slots + terminator; 32-bit STR W & 64-bit STR X)
  0x11DDEEB00..0x11DDEEBFF  AF Exclusive Zone (0x11DDEEB28..0x11DDEEBF7, owned by af.py)
"""

from contextlib import contextmanager
import os
import struct
import tempfile
import time

try:
    import fcntl
except ImportError:  # Windows fallback
    fcntl = None

# -----------------------------------------------------------------------------
# Universal 1-halfword atomic trigger in GH7 FW 1.8
#   0x11DE142BC: bl 0x11ddf0180 (0x97FF6FB1) -> bl 0x11ddee400 (0x97FF6851)
#   Upper halfword 0x97FF is identical -> single OP 0x76 halfword arms/disarms!
#   Cold-bootstrap note: OP 0x76 writes 16-bit halfwords to DRAM without an
#   explicit software IC IVAU; on cold boot 0x11DDEE400 is virgin zero RAM
#   (absent from L1I), and arming TRIG_VA is the sole bootstrap write. Once
#   armed, 0x11DDEE400 is never overwritten during that boot, and 100% of
#   stabilization/AF caves and hooks go through EL1 DC CVAC + DSB ISH + IC IVAU + ISB.
# -----------------------------------------------------------------------------
TRIG_VA          = 0x11DE142BC
TRIG_ORIG32      = 0x97FF6FB1
TRIG_TGT32       = 0x97FF6851    # atomic engine trigger -> 0x11ddee400
TRIG_VALID_WORDS = frozenset({TRIG_ORIG32, TRIG_TGT32})
TRIG_STOCK_FN    = 0x11DDF0180

CAVE_ENTRY      = 0x11DDEE400   # 6 insns (24B) -> 0x11DDEE418
CAVE_ATOMIC     = 0x11DDEE418   # 25 insns (100B) -> 0x11DDEE47C (<= 0x11DDEE480)
CAVE_ATOMIC_EXT = 0x11DDEE480   # 24 insns (96B) -> 0x11DDEE4E0 (<= 0x11DDEE500)
ATOMIC_ZONE_END = 0x11DDEE500

CTRL_REQ        = 0x11DDEE5C0   # u32: host writes 1 -> EL1 executes flush + PATCH_TABLE -> done++ -> dsb -> req=0
CTRL_DONE       = 0x11DDEE5C4   # u32: monotonically incremented by EL1 before clearing CTRL_REQ
CTRL_MAGIC      = 0x11DDEE5C8   # u32: ATOMIC_MAGIC (0x47483741 "GH7A")
CTRL_SYNC_EN    = 0x11DDEE5CC   # u32: 0=off, 1=Sync IS active (owned by stabilization.py)
CTRL_FLUSH_VA   = 0x11DDEE5D0   # u32: lo32 of cold-cave VA range to dc cvac + ic ivau on EL1 (0x100000000|lo32)
CTRL_FLUSH_LEN  = 0x11DDEE5D4   # u32: byte length of cold-cave range to flush before PATCH_TABLE (0=skip)
ATOMIC_MAGIC    = 0x47483741    # "GH7A"

PATCH_TABLE     = 0x11DDEE600   # 44 slots * 8B = 352B -> 0x11DDEE760 (43 usable + 1 terminator)
PATCH_TABLE_MAX = 43

# Common ARM64 opcodes
NOP_INSN       = 0xD503201F
RET_INSN       = 0xD65F03C0
DC_CVAC_X1     = 0xD50B7A21
DC_CVAC_X3     = 0xD50B7A23
IC_IVAU_X1     = 0xD50B7521
IC_IVAU_X3     = 0xD50B7523
DSB_ISH        = 0xD5033B9F
ISB_INSN       = 0xD5033FDF
ORR_X1_HIGH1   = 0xB2600021     # orr x1, x1, #0x100000000
ORR_X3_HIGH1   = 0xB2600063     # orr x3, x3, #0x100000000
AND_X3_ALIGN64 = 0x927AE463     # and x3, x3, #~63 (0xffffffffffffffc0)
BIC_X1_1       = 0x927FF821     # bic x1, x1, #1  (and x1, x1, #~1)
ORR_X2_X4_32   = 0xAA048042     # orr x2, x2, x4, lsl #32
STR_X30_PRE16  = 0xF81F0FFE     # str x30, [sp, #-16]!
LDR_X30_POST16 = 0xF84107FE     # ldr x30, [sp], #16

ATOMIC_ANCHORS = [
    (0x11DE142BC, "b16fff97bf820771", "FW 1.8 atomic trigger site (bl 0x11ddf0180)"),
]

# Known MFT maker & Olympus lens names (display/telemetry only)
MAKER_NAMES = {0: "Olympus/OM", 1: "Sigma/3rd", 2: "Panasonic", 3: "Leica/Pana"}
OLY_LENS_NAMES = {
    0x1019: "12-40mm f/2.8 PRO", 0x1020: "40-150mm f/2.8 PRO", 0x1021: "14-42mm EZ",
    0x1022: "25mm f/1.8", 0x1023: "7-14mm f/2.8 PRO", 0x1024: "300mm f/4.0 IS PRO",
    0x1025: "8mm f/1.8 Fisheye PRO", 0x1026: "12-100mm f/4.0 IS PRO", 0x1027: "30mm f/3.5 Macro",
    0x1028: "25mm f/1.2 PRO", 0x1029: "17mm f/1.2 PRO", 0x1030: "45mm f/1.2 PRO",
    0x1032: "12-200mm", 0x1033: "150-400mm f/4.5 TC1.25x IS PRO", 0x1034: "12-45mm f/4.0 PRO",
    0x1035: "100-400mm IS (Mk I)", 0x1036: "8-25mm f/4.0 PRO", 0x1037: "40-150mm f/4.0 PRO",
    0x1038: "20mm f/1.4 PRO", 0x1039: "90mm f/3.5 Macro IS PRO", 0x1040: "150-600mm IS",
}

# Re-entrant process-level host lock state
_HOST_LOCK_DEPTH = 0
_HOST_LOCK_FD = None
HOST_LOCK_PATH = os.path.join(tempfile.gettempdir(), "gh7_unlocker_usb.lock")


@contextmanager
def usb_host_lock(lock_path=None):
    """Re-entrant cross-process host file lock serializing shared DRAM/USB transactions."""
    global _HOST_LOCK_DEPTH, _HOST_LOCK_FD
    if _HOST_LOCK_DEPTH > 0:
        _HOST_LOCK_DEPTH += 1
        try:
            yield
        finally:
            _HOST_LOCK_DEPTH -= 1
        return

    path = lock_path or HOST_LOCK_PATH
    fd = None
    if fcntl is not None:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except Exception:
            os.close(fd)
            raise
    _HOST_LOCK_FD = fd
    _HOST_LOCK_DEPTH = 1
    try:
        yield
    finally:
        _HOST_LOCK_DEPTH -= 1
        if _HOST_LOCK_DEPTH == 0 and _HOST_LOCK_FD is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(_HOST_LOCK_FD, fcntl.LOCK_UN)
            finally:
                os.close(_HOST_LOCK_FD)
                _HOST_LOCK_FD = None


# -----------------------------------------------------------------------------
# Pure-Python ARM64 Instruction Encoders
# -----------------------------------------------------------------------------
def enc_b(pc, target):
    d = (target - pc) // 4
    if not (-(1 << 25) <= d < (1 << 25)):
        raise ValueError(f"B out of range: {pc:#x} -> {target:#x}")
    return 0x14000000 | (d & 0x03FFFFFF)


def enc_bl(pc, target):
    d = (target - pc) // 4
    if not (-(1 << 25) <= d < (1 << 25)):
        raise ValueError(f"BL out of range: {pc:#x} -> {target:#x}")
    return 0x94000000 | (d & 0x03FFFFFF)


def enc_b_cond(pc, target, cond):
    d = (target - pc) // 4
    if not (-(1 << 18) <= d < (1 << 18)):
        raise ValueError(f"B.cond out of range: {pc:#x} -> {target:#x}")
    return 0x54000000 | ((d & 0x7FFFF) << 5) | (cond & 0xF)


def enc_cbz(pc, target, rt, nonzero=False, is64=False):
    d = (target - pc) // 4
    if not (-(1 << 18) <= d < (1 << 18)):
        raise ValueError(f"CBZ out of range: {pc:#x} -> {target:#x}")
    return ((0xB4000000 if is64 else 0x34000000) | (0x01000000 if nonzero else 0) | ((d & 0x7FFFF) << 5) | rt)


def enc_tbz(pc, target, rt, bit, nonzero=False):
    d = (target - pc) // 4
    if not (-(1 << 13) <= d < (1 << 13)):
        raise ValueError(f"TBZ out of range: {pc:#x} -> {target:#x}")
    b5 = (bit >> 5) & 1
    b40 = bit & 0x1F
    return (b5 << 31) | (0x37000000 if nonzero else 0x36000000) | (b40 << 19) | ((d & 0x3FFF) << 5) | rt


def enc_adr(pc, target, rd):
    d = target - pc
    if not (-(1 << 20) <= d < (1 << 20)):
        raise ValueError(f"ADR out of range: {pc:#x} -> {target:#x}")
    u = d & 0x1FFFFF
    return 0x10000000 | ((u & 3) << 29) | (((u >> 2) & 0x7FFFF) << 5) | rd


def enc_adrp(pc, target_page, rd):
    if (target_page & 0xFFF) != 0:
        raise ValueError(f"ADRP target not page aligned: {target_page:#x}")
    d = (target_page - (pc & ~0xFFF)) >> 12
    if not (-(1 << 20) <= d < (1 << 20)):
        raise ValueError(f"ADRP out of range: {pc:#x} -> {target_page:#x}")
    u = d & 0x1FFFFF
    return 0x90000000 | ((u & 3) << 29) | (((u >> 2) & 0x7FFFF) << 5) | rd


def enc_ldr_lit64(pc, target, rt):
    d = (target - pc) // 4
    if not (-(1 << 18) <= d < (1 << 18)):
        raise ValueError(f"LDR lit64 out of range: {pc:#x} -> {target:#x}")
    return 0x58000000 | ((d & 0x7FFFF) << 5) | rt


def enc_ldr_uimm(rt, rn, off, size=4):
    if off % size != 0 or not (0 <= off // size < 4096):
        raise ValueError(f"Bad ldr off={off} size={size}")
    op = {1: 0x39400000, 2: 0x79400000, 4: 0xB9400000, 8: 0xF9400000}[size]
    return op | ((off // size) << 10) | (rn << 5) | rt


def enc_str_uimm(rt, rn, off, size=4):
    if off % size != 0 or not (0 <= off // size < 4096):
        raise ValueError(f"Bad str off={off} size={size}")
    op = {1: 0x39000000, 2: 0x79000000, 4: 0xB9000000, 8: 0xF9000000}[size]
    return op | ((off // size) << 10) | (rn << 5) | rt


def enc_ldr_reg_u8(rt, rn, rm_w):
    """ldrb wt, [xn, wm, uxtw]"""
    return 0x38604800 | (rm_w << 16) | (rn << 5) | rt


def enc_ldr_reg_u16(rt, rn, rm_w):
    """ldrh wt, [xn, wm, uxtw #1]"""
    return 0x78605800 | (rm_w << 16) | (rn << 5) | rt


def enc_str_reg_u16(rt, rn, rm_w):
    """strh wt, [xn, wm, uxtw #1]"""
    return 0x78205800 | (rm_w << 16) | (rn << 5) | rt


def enc_stp64_pre(rt1, rt2, rn, off_bytes):
    if off_bytes % 8 != 0 or not (-512 <= off_bytes <= 504):
        raise ValueError(f"Bad stp64 pre offset: {off_bytes}")
    imm7 = (off_bytes // 8) & 0x7F
    return 0xA9800000 | (imm7 << 15) | (rt2 << 10) | (rn << 5) | rt1


def enc_ldp64_post(rt1, rt2, rn, off_bytes):
    if off_bytes % 8 != 0 or not (-512 <= off_bytes <= 504):
        raise ValueError(f"Bad ldp64 post offset: {off_bytes}")
    imm7 = (off_bytes // 8) & 0x7F
    return 0xA8C00000 | (imm7 << 15) | (rt2 << 10) | (rn << 5) | rt1


def enc_stp64_off(rt1, rt2, rn, off_bytes):
    if off_bytes % 8 != 0 or not (-512 <= off_bytes <= 504):
        raise ValueError(f"Bad stp64 offset: {off_bytes}")
    imm7 = (off_bytes // 8) & 0x7F
    return 0xA9000000 | (imm7 << 15) | (rt2 << 10) | (rn << 5) | rt1


def enc_ldp64_off(rt1, rt2, rn, off_bytes):
    if off_bytes % 8 != 0 or not (-512 <= off_bytes <= 504):
        raise ValueError(f"Bad ldp64 offset: {off_bytes}")
    imm7 = (off_bytes // 8) & 0x7F
    return 0xA9400000 | (imm7 << 15) | (rt2 << 10) | (rn << 5) | rt1


def enc_movz(rd, imm16, hw=0, is64=False):
    return (0xD2800000 if is64 else 0x52800000) | (hw << 21) | ((imm16 & 0xFFFF) << 5) | rd


def enc_movn(rd, imm16, hw=0, is64=False):
    return (0x92800000 if is64 else 0x12800000) | (hw << 21) | ((imm16 & 0xFFFF) << 5) | rd


def enc_movk(rd, imm16, hw=0, is64=False):
    return (0xF2800000 if is64 else 0x72800000) | (hw << 21) | ((imm16 & 0xFFFF) << 5) | rd


def enc_add_imm(rd, rn, imm12, is64=False, shift12=False):
    if not (0 <= imm12 < 4096):
        raise ValueError(f"Bad add imm12: {imm12}")
    return (0x91000000 if is64 else 0x11000000) | (0x00400000 if shift12 else 0) | (imm12 << 10) | (rn << 5) | rd


def enc_sub_imm(rd, rn, imm12, is64=False):
    if not (0 <= imm12 < 4096):
        raise ValueError(f"Bad sub imm12: {imm12}")
    return (0xD1000000 if is64 else 0x51000000) | (imm12 << 10) | (rn << 5) | rd


def enc_add_reg(rd, rn, rm, is64=False, lsl=0):
    if not (0 <= lsl < (64 if is64 else 32)):
        raise ValueError(f"Bad add_reg lsl: {lsl}")
    return (0x8B000000 if is64 else 0x0B000000) | (rm << 16) | (lsl << 10) | (rn << 5) | rd


def enc_sub_reg(rd, rn, rm, is64=False):
    return (0xCB000000 if is64 else 0x4B000000) | (rm << 16) | (rn << 5) | rd


def enc_cmp_imm(rn, imm12, is64=False):
    if not (0 <= imm12 < 4096):
        raise ValueError(f"Bad cmp imm12: {imm12}")
    return (0xF100001F if is64 else 0x7100001F) | (imm12 << 10) | (rn << 5)


def enc_cmp_reg(rn, rm, is64=False):
    return (0xEB00001F if is64 else 0x6B00001F) | (rm << 16) | (rn << 5)


def enc_csel32(rd, rn, rm, cond):
    return 0x1A800000 | (rm << 16) | ((cond & 0xF) << 12) | (rn << 5) | rd


def enc_mul(rd, rn, rm, is64=False):
    return (0x9B007C00 if is64 else 0x1B007C00) | (rm << 16) | (rn << 5) | rd


def enc_udiv(rd, rn, rm, is64=False):
    return (0x9AC00800 if is64 else 0x1AC00800) | (rm << 16) | (rn << 5) | rd


def enc_clz32(rd, rn):
    return 0x5AC01000 | (rn << 5) | rd


def enc_lsr_imm32(rd, rn, shift):
    if not (0 <= shift < 32):
        raise ValueError(f"Bad lsr32 shift: {shift}")
    return 0x53007C00 | (shift << 16) | (rn << 5) | rd


def enc_lsl_imm32(rd, rn, shift):
    if not (1 <= shift < 32):
        raise ValueError(f"Bad lsl32 shift: {shift}")
    return 0x53000000 | (((32 - shift) & 0x1F) << 16) | ((31 - shift) << 10) | (rn << 5) | rd


def enc_lsr_imm64(rd, rn, shift):
    if not (0 <= shift < 64):
        raise ValueError(f"Bad lsr64 shift: {shift}")
    return 0xD340FC00 | (shift << 16) | (rn << 5) | rd


def enc_lsl_imm64(rd, rn, shift):
    if not (1 <= shift < 64):
        raise ValueError(f"Bad lsl64 shift: {shift}")
    return 0xD3400000 | (((64 - shift) & 0x3F) << 16) | ((63 - shift) << 10) | (rn << 5) | rd


def enc_and_lowbits(rd, rn, width_bits, is64=False):
    """and wd/xd, wn/xn, #((1<<width_bits)-1)"""
    limit = 64 if is64 else 32
    if not (1 <= width_bits < limit):
        raise ValueError(f"Bad and_lowbits width: {width_bits}")
    imms = width_bits - 1
    base = 0x92400000 if is64 else 0x12000000
    return base | (imms << 10) | (rn << 5) | rd


def enc_orr_reg32(rd, rn, rm, lsl=0):
    if not (0 <= lsl < 32):
        raise ValueError(f"Bad orr32 lsl: {lsl}")
    return 0x2A000000 | (rm << 16) | (lsl << 10) | (rn << 5) | rd


def enc_orr_reg64(rd, rn, rm, lsl=0):
    if not (0 <= lsl < 64):
        raise ValueError(f"Bad orr64 lsl: {lsl}")
    return 0xAA000000 | (rm << 16) | (lsl << 10) | (rn << 5) | rd


def enc_orr_bit32(rd, rn, bit):
    """orr wd, wn, #(1 << bit)"""
    if not (0 <= bit < 32):
        raise ValueError(f"Bad orr_bit32: {bit}")
    immr = (-bit) & 0x1F
    return 0x32000000 | (immr << 16) | (rn << 5) | rd


def enc_mov_reg32(rd, rm):
    return 0x2A0003E0 | (rm << 16) | rd


def enc_mov_reg64(rd, rm):
    return 0xAA0003E0 | (rm << 16) | rd


def enc_br(rn):
    return 0xD61F0000 | (rn << 5)


def enc_blr(rn):
    return 0xD63F0000 | (rn << 5)


class AsmBlock:
    """Two-pass ARM64 mini-assembler with symbolic labels."""

    def __init__(self, base_va):
        self.base_va = base_va
        self.items = []
        self.labels = {}

    def pc(self):
        return self.base_va + len(self.items) * 4

    def label(self, name):
        if name in self.labels:
            raise ValueError(f"Duplicate label: {name}")
        self.labels[name] = self.pc()

    def emit(self, insn_or_fn, desc):
        self.items.append((self.pc(), insn_or_fn, desc))

    def finalize(self):
        out = []
        for pc, item, desc in self.items:
            val = item(pc, self.labels) if callable(item) else item
            out.append((pc, val & 0xFFFFFFFF, desc))
        return out


# -----------------------------------------------------------------------------
# Shared EL1 Atomic Patcher Caves (0x11DDEE400..0x11DDEE4DF)
# -----------------------------------------------------------------------------
def build_atomic_patcher_caves():
    """Build EL1 atomic patching engine @ 0x11DDEE400..0x11DDEE4DF.

    Safety invariants:
      - CAVE_ATOMIC_EXT computes exclusive end X7 = X3 + X5 before aligning X3 down
        to a 64B cache-line boundary (`and x3, x3, #~63`), ensuring every
        intersecting line is flushed even for unaligned ranges.
      - CAVE_ATOMIC increments CTRL_DONE, executes DSB ISH, and then clears CTRL_REQ=0,
        eliminating any completion-counter race window.
    """
    # 1. CAVE_ENTRY @ 0x11DDEE400 (6 insns -> 0x11DDEE418)
    ent = AsmBlock(CAVE_ENTRY)
    ent.emit(lambda pc, L: enc_adr(pc, CTRL_REQ, 9),          "entry: adr x9, CTRL_REQ")
    ent.emit(enc_ldr_uimm(10, 9, 0, 4),                       "entry: ldr w10, [x9] (req)")
    ent.emit(lambda pc, L: enc_cbz(pc, L["go_stock"], 10),    "entry: cbz w10, .go_stock")
    ent.emit(lambda pc, L: enc_b(pc, CAVE_ATOMIC),            "entry: b CAVE_ATOMIC")
    ent.label("go_stock")
    ent.emit(lambda pc, L: enc_b(pc, TRIG_STOCK_FN),          "entry: b 0x11ddf0180 (stock)")
    ent.emit(NOP_INSN,                                        "entry: pad")
    ent_words = ent.finalize()
    if ent.pc() != CAVE_ATOMIC:
        raise RuntimeError(f"CAVE_ENTRY end mismatch: {ent.pc():#x} != {CAVE_ATOMIC:#x}")

    # 2. CAVE_ATOMIC @ 0x11DDEE418 (25 insns -> 0x11DDEE47C <= 0x11DDEE480)
    at = AsmBlock(CAVE_ATOMIC)
    at.emit(lambda pc, L: enc_adr(pc, CTRL_FLUSH_LEN, 4),     "atomic: adr x4, CTRL_FLUSH_LEN")
    at.emit(enc_ldr_uimm(5, 4, 0, 4),                         "atomic: ldr w5, [x4] (flush_len)")
    at.emit(lambda pc, L: enc_cbz(pc, L["start_tbl"], 5),     "atomic: cbz w5, .start_tbl")
    at.emit(lambda pc, L: enc_b(pc, CAVE_ATOMIC_EXT),         "atomic: b CAVE_ATOMIC_EXT (.flush_caves)")

    at.label("start_tbl")
    at.emit(lambda pc, L: enc_adr(pc, PATCH_TABLE, 0),        "atomic: adr x0, PATCH_TABLE")
    at.label("loop")
    at.emit(enc_ldr_uimm(1, 0, 0, 4),                         "atomic: ldr w1, [x0] (va_lo32)")
    at.emit(lambda pc, L: enc_cbz(pc, L["done"], 1),          "atomic: cbz w1, .done")
    at.emit(enc_ldr_uimm(2, 0, 4, 4),                         "atomic: ldr w2, [x0, #4] (val32)")
    at.emit(ORR_X1_HIGH1,                                     "atomic: orr x1, x1, #0x100000000")
    at.emit(lambda pc, L: enc_tbz(pc, CAVE_ATOMIC_EXT + 0x40, 1, 0, nonzero=True),
            "atomic: tbnz w1, #0, .store64 (+0x40)")
    at.emit(enc_str_uimm(2, 1, 0, 4),                         "atomic: str w2, [x1] (32-bit atomic)")
    at.emit(DC_CVAC_X1,                                       "atomic: dc cvac, x1")
    at.emit(DSB_ISH,                                          "atomic: dsb ish")
    at.emit(IC_IVAU_X1,                                       "atomic: ic ivau, x1")
    at.emit(enc_add_imm(0, 0, 8, is64=True),                  "atomic: add x0, x0, #8")
    at.emit(lambda pc, L: enc_b(pc, L["loop"]),               "atomic: b .loop")

    at.label("done")
    at.emit(DSB_ISH,                                          "atomic: dsb ish")
    at.emit(ISB_INSN,                                         "atomic: isb")
    at.emit(lambda pc, L: enc_adr(pc, CTRL_REQ, 9),           "atomic: adr x9, CTRL_REQ")
    at.emit(enc_ldr_uimm(10, 9, 4, 4),                        "atomic: ldr w10, [x9, #4] (done)")
    at.emit(enc_add_imm(10, 10, 1),                           "atomic: add w10, w10, #1")
    at.emit(enc_str_uimm(10, 9, 4, 4),                        "atomic: str w10, [x9, #4] (done++ FIRST)")
    at.emit(DSB_ISH,                                          "atomic: dsb ish (publish done before req=0)")
    at.emit(enc_str_uimm(31, 9, 0, 4),                        "atomic: str wzr, [x9] (req=0 LAST)")
    at.emit(lambda pc, L: enc_b(pc, TRIG_STOCK_FN),           "atomic: b 0x11ddf0180 (stock)")
    at_words = at.finalize()
    if at.pc() > CAVE_ATOMIC_EXT:
        raise RuntimeError(f"CAVE_ATOMIC overflow: {at.pc():#x} > {CAVE_ATOMIC_EXT:#x}")

    start_tbl_va = at.labels["start_tbl"]
    loop_va = at.labels["loop"]

    # 3. CAVE_ATOMIC_EXT @ 0x11DDEE480 (24 insns -> 0x11DDEE4E0 <= 0x11DDEE500)
    #    +0x00: EL1 64B-aligned cache flush loop for [CTRL_FLUSH_VA & ~63, CTRL_FLUSH_VA + CTRL_FLUSH_LEN)
    #    +0x40: 64-bit aligned atomic STR X2, [X1] helper
    ext = AsmBlock(CAVE_ATOMIC_EXT)
    ext.emit(lambda pc, L: enc_adr(pc, CTRL_FLUSH_VA, 3),     "ext: adr x3, CTRL_FLUSH_VA")
    ext.emit(enc_ldr_uimm(3, 3, 0, 4),                        "ext: ldr w3, [x3] (flush_va_lo32)")
    ext.emit(ORR_X3_HIGH1,                                    "ext: orr x3, x3, #0x100000000")
    ext.emit(0x8B050067,                                      "ext: add x7, x3, x5 (exclusive end BEFORE align)")
    ext.emit(AND_X3_ALIGN64,                                  "ext: and x3, x3, #~63 (align start down)")
    ext.label("fl_loop")
    ext.emit(enc_cmp_reg(3, 7, is64=True),                    "ext: cmp x3, x7")
    ext.emit(lambda pc, L: enc_b_cond(pc, L["fl_done"], 2),   "ext: b.hs .fl_done")
    ext.emit(DC_CVAC_X3,                                      "ext: dc cvac, x3")
    ext.emit(DSB_ISH,                                         "ext: dsb ish")
    ext.emit(IC_IVAU_X3,                                      "ext: ic ivau, x3")
    ext.emit(enc_add_imm(3, 3, 64, is64=True),                "ext: add x3, x3, #64")
    ext.emit(lambda pc, L: enc_b(pc, L["fl_loop"]),           "ext: b .fl_loop")
    ext.label("fl_done")
    ext.emit(DSB_ISH,                                         "ext: dsb ish")
    ext.emit(ISB_INSN,                                        "ext: isb")
    ext.emit(enc_str_uimm(31, 4, 0, 4),                       "ext: str wzr, [x4] (flush_len=0)")
    ext.emit(lambda pc, L: enc_b(pc, start_tbl_va),           "ext: b CAVE_ATOMIC.start_tbl")
    if ext.pc() != CAVE_ATOMIC_EXT + 0x40:
        raise RuntimeError(f"store64 offset mismatch: {ext.pc():#x} != {CAVE_ATOMIC_EXT + 0x40:#x}")

    # +0x40: 64-bit atomic store helper (x1 has bit0 set, w2 = lo32, x0 = slot ptr)
    ext.emit(BIC_X1_1,                                        "ext64: bic x1, x1, #1 (align 8)")
    ext.emit(enc_ldr_uimm(4, 0, 12, 4),                       "ext64: ldr w4, [x0, #12] (hi32)")
    ext.emit(ORR_X2_X4_32,                                    "ext64: orr x2, x2, x4, lsl #32")
    ext.emit(enc_str_uimm(2, 1, 0, 8),                        "ext64: str x2, [x1] (64-bit atomic)")
    ext.emit(DC_CVAC_X1,                                      "ext64: dc cvac, x1")
    ext.emit(DSB_ISH,                                         "ext64: dsb ish")
    ext.emit(enc_add_imm(0, 0, 16, is64=True),                "ext64: add x0, x0, #16")
    ext.emit(lambda pc, L: enc_b(pc, loop_va),                "ext64: b CAVE_ATOMIC.loop")
    ext_words = ext.finalize()
    if ext.pc() > ATOMIC_ZONE_END:
        raise RuntimeError(f"CAVE_ATOMIC_EXT overflow: {ext.pc():#x} > {ATOMIC_ZONE_END:#x}")

    return ent_words + at_words + ext_words


def build_patch_table_words(entries):
    """Build PATCH_TABLE words from entries with explicit RuntimeError validation.

    Each entry is either:
      - (va, val32, desc)           -> 1 slot (32-bit atomic STR W + ic ivau)
      - (va, val64, desc, 8)        -> 2 slots (64-bit atomic STR X, aligned va % 8 == 0)
    """
    slots = []
    for item in entries:
        if len(item) == 4 and item[3] == 8:
            va, val64, desc, _ = item
            if (va % 8) != 0:
                raise RuntimeError(f"64-bit atomic target not 8-byte aligned: {va:#x} ({desc})")
            if not (0x100000000 <= va < 0x200000000):
                raise RuntimeError(f"VA out of 4G..8G window: {va:#x} ({desc})")
            slots.append(((va & 0xFFFFFFFF) | 1, val64 & 0xFFFFFFFF, f"TBL64 lo {desc}"))
            slots.append((0xFFFFFFFF, (val64 >> 32) & 0xFFFFFFFF, f"TBL64 hi {desc}"))
        else:
            va, val32, desc = item[:3]
            if (va % 4) != 0:
                raise RuntimeError(f"32-bit atomic target not 4-byte aligned: {va:#x} ({desc})")
            if not (0x100000000 <= va < 0x200000000):
                raise RuntimeError(f"VA out of 4G..8G window: {va:#x} ({desc})")
            slots.append((va & 0xFFFFFFFF, val32 & 0xFFFFFFFF, f"TBL32 {desc}"))
    if len(slots) > PATCH_TABLE_MAX:
        raise RuntimeError(f"PATCH_TABLE overflow: {len(slots)} expanded slots > {PATCH_TABLE_MAX}")

    words = []
    for i, (va_lo, val, desc) in enumerate(slots):
        words.append((PATCH_TABLE + i * 8,     va_lo, f"{desc} va"))
        words.append((PATCH_TABLE + i * 8 + 4, val,   f"{desc} val"))
    term = PATCH_TABLE + len(slots) * 8
    words.append((term,     0, "TBL end va"))
    words.append((term + 4, 0, "TBL end val"))
    return words


# -----------------------------------------------------------------------------
# Shared Host Helpers
# -----------------------------------------------------------------------------
def u32_from(vals, va):
    return vals[va] | (vals[va + 2] << 16)


def u64_from(vals, va):
    return u32_from(vals, va) | (u32_from(vals, va + 4) << 32)


def _read_u16_fresh(cam, va):
    if hasattr(cam, "read16"):
        return cam.read16(va) & 0xFFFF
    return cam.read_u16_map([va])[va] & 0xFFFF


def read_u8_fresh(cam, va):
    hw = _read_u16_fresh(cam, va & ~1)
    return (hw >> (8 * (va & 1))) & 0xFF


def read_u32_coherent(cam, va, max_retries=16):
    """Tear-free 32-bit read over 16-bit USB OP 0x75 via hi1/lo/hi2 stability check."""
    if (va % 4) != 0:
        raise RuntimeError(f"read_u32_coherent requires 4-byte aligned VA: {va:#x}")
    for _ in range(max_retries):
        hi1 = _read_u16_fresh(cam, va + 2)
        lo = _read_u16_fresh(cam, va)
        hi2 = _read_u16_fresh(cam, va + 2)
        if hi1 == hi2:
            return lo | (hi2 << 16)
    raise RuntimeError(f"Coherent u32 read at {va:#x} did not stabilize after {max_retries} retries")


def read_u64_coherent(cam, va, max_retries=16):
    """Tear-free 64-bit read over 16-bit USB OP 0x75."""
    if (va % 8) != 0:
        raise RuntimeError(f"read_u64_coherent requires 8-byte aligned VA: {va:#x}")
    for _ in range(max_retries):
        hi1 = read_u32_coherent(cam, va + 4)
        lo = read_u32_coherent(cam, va)
        hi2 = read_u32_coherent(cam, va + 4)
        if hi1 == hi2:
            return lo | (hi2 << 32)
    raise RuntimeError(f"Coherent u64 read at {va:#x} did not stabilize after {max_retries} retries")


def write_u32(cam, va, val32):
    if (va % 4) != 0:
        raise RuntimeError(f"write_u32 requires 4-byte aligned VA: {va:#x}")
    cam.write16_pairs([(va, val32 & 0xFFFF), (va + 2, (val32 >> 16) & 0xFFFF)])


def anchor_vas(anchors):
    vas = []
    for va, exp_hex, _ in anchors:
        for k in range(0, len(bytes.fromhex(exp_hex)), 2):
            vas.append(va + k)
    return vas


def verify_anchors_from(vals, anchors, allowed_first_words=None, label_prefix="FW 1.8"):
    """Verify live firmware anchors strictly."""
    allowed = allowed_first_words or {}
    ok = True
    for va, exp_hex, label in anchors:
        exp = bytes.fromhex(exp_hex)
        got_bytes = b"".join(struct.pack("<H", vals[va + k]) for k in range(0, len(exp), 2))
        got_hex = got_bytes.hex()
        if got_hex == exp_hex:
            continue
        valid_first = allowed.get(va)
        first_got = struct.unpack_from("<I", got_bytes, 0)[0]
        if valid_first and first_got in valid_first and got_bytes[4:] == exp[4:]:
            continue
        ok = False
        print(f"  [FAIL] ANCHOR {va:#x} ({label}): got={got_hex} exp={exp_hex}")
    if not ok:
        raise RuntimeError(f"Live firmware anchor mismatch — aborting (not {label_prefix}?)")
    print(f"  [OK] All {len(anchors)} live {label_prefix} anchors verified!")


def _engine_region_matches(mem_u16, expected_words):
    """Compare full 0x11DDEE400..0x11DDEE4FF region against an engine word image (unwritten slots must be 0)."""
    exp_map = {va: val32 for va, val32, _ in expected_words}
    for va in range(CAVE_ENTRY, ATOMIC_ZONE_END, 4):
        got = u32_from(mem_u16, va)
        want = exp_map.get(va, 0)
        if got != want:
            return False
    return True


def _engine_region_all_zero(mem_u16):
    return all(u32_from(mem_u16, va) == 0 for va in range(CAVE_ENTRY, ATOMIC_ZONE_END, 4))


def ensure_atomic_engine(cam, verify=False):
    """Install or safely reuse the EL1 atomic engine @ 0x11DDEE400; return CTRL_DONE.

    Safety contract:
      - Full-word readback of 0x11DDEE400..0x11DDEE4FF even when TRIG_VA == TRIG_ORIG32.
      - Installs the engine strictly into verified virgin all-zero RAM, always reading back
        every written halfword before arming TRIG_VA.
      - Aborts with RuntimeError on any stuck CTRL_REQ != 0 or unrecognized engine bytes.
    """
    with usb_host_lock():
        req_cur = read_u32_coherent(cam, CTRL_REQ)
        if req_cur != 0:
            raise RuntimeError(
                f"Atomic engine CTRL_REQ={req_cur} is still pending (prior timed-out batch?). "
                "Aborting to prevent PATCH_TABLE corruption."
            )

        engine_vas = [TRIG_VA, TRIG_VA + 2, CTRL_MAGIC, CTRL_MAGIC + 2]
        for va in range(CAVE_ENTRY, ATOMIC_ZONE_END, 2):
            engine_vas.append(va)
        pre = cam.read_u16_map(engine_vas)
        trig_cur = u32_from(pre, TRIG_VA)
        done_cur = read_u32_coherent(cam, CTRL_DONE)

        if trig_cur not in TRIG_VALID_WORDS:
            raise RuntimeError(f"Unexpected opcode at TRIG_VA {TRIG_VA:#x}: {trig_cur:#010x}")

        engine_words = build_atomic_patcher_caves()

        if _engine_region_matches(pre, engine_words):
            if trig_cur != TRIG_TGT32:
                # Re-arming previously installed engine in place (zero code overwrite)
                write_u32(cam, CTRL_MAGIC, ATOMIC_MAGIC)
                write_u32(cam, CTRL_FLUSH_VA, 0)
                write_u32(cam, CTRL_FLUSH_LEN, 0)
                cam.write16(TRIG_VA, TRIG_TGT32 & 0xFFFF)
            return done_cur

        if trig_cur == TRIG_TGT32 or not _engine_region_all_zero(pre):
            raise RuntimeError(
                f"Unrecognized non-zero bytes in atomic engine zone {CAVE_ENTRY:#x}..{ATOMIC_ZONE_END:#x} "
                f"(TRIG_VA={trig_cur:#010x}). Pull the battery to restore stock RAM before retrying."
            )

        ctrl_init = [
            (CTRL_REQ, 0, "CTRL req=0"),
            (CTRL_DONE, done_cur, "CTRL done"),
            (CTRL_MAGIC, ATOMIC_MAGIC, "CTRL magic"),
            (CTRL_FLUSH_VA, 0, "CTRL flush_va=0"),
            (CTRL_FLUSH_LEN, 0, "CTRL flush_len=0"),
        ]
        all_words = engine_words + ctrl_init
        pairs = []
        for va, val32, _ in all_words:
            pairs += [(va, val32 & 0xFFFF), (va + 2, (val32 >> 16) & 0xFFFF)]
        cam.write16_pairs(pairs)

        # Always readback-verify the 224B atomic engine before arming TRIG_VA!
        chk = cam.read_u16_map([va for va, _ in pairs])
        bad = [(hex(va), hex(chk[va]), hex(v)) for va, v in pairs if chk[va] != v]
        if bad:
            raise RuntimeError(f"Atomic engine readback mismatch ({len(bad)}): {bad[:5]}")

        # Arm 1-halfword trigger LAST!
        cam.write16(TRIG_VA, TRIG_TGT32 & 0xFFFF)
        return done_cur


def execute_atomic_batch(cam, entries, flush_va=0, flush_len=0, timeout_s=1.0):
    """Write PATCH_TABLE (+ optional EL1 cave cache-flush range), trigger EL1 execution, and poll CTRL_DONE."""
    with usb_host_lock():
        ensure_atomic_engine(cam)
        if read_u32_coherent(cam, CTRL_REQ) != 0:
            raise RuntimeError("Atomic engine CTRL_REQ != 0 before PATCH_TABLE write.")
        done_before = read_u32_coherent(cam, CTRL_DONE)

        tbl_words = build_patch_table_words(entries)
        if flush_len > 0:
            aligned_va = flush_va & ~63
            aligned_end = (flush_va + flush_len + 63) & ~63
            aligned_len = aligned_end - aligned_va
            if not (0x100000000 <= aligned_va < aligned_end < 0x200000000):
                raise RuntimeError(f"Flush range out of 4G..8G window: {aligned_va:#x}..{aligned_end:#x}")
            tbl_words += [
                (CTRL_FLUSH_VA, aligned_va & 0xFFFFFFFF, "CTRL flush_va (64B aligned)"),
                (CTRL_FLUSH_LEN, aligned_len & 0xFFFFFFFF, "CTRL flush_len (64B aligned)"),
            ]
        else:
            tbl_words += [(CTRL_FLUSH_LEN, 0, "CTRL flush_len=0")]

        pairs = []
        for va, val32, _ in tbl_words:
            pairs += [(va, val32 & 0xFFFF), (va + 2, (val32 >> 16) & 0xFFFF)]
        cam.write16_pairs(pairs)

        # Kick EL1 atomic execution (write hi16=0 first, then lo16=1 so CTRL_REQ transitions 0 -> 1 cleanly)
        cam.write16(CTRL_REQ + 2, 0)
        cam.write16(CTRL_REQ, 1)

        # Poll coherently for CTRL_REQ == 0 AND wrap-safe ((CTRL_DONE - done_before) & 0xFFFFFFFF) >= 1
        deadline = time.monotonic() + timeout_s
        preq, pcnt = 1, done_before
        while time.monotonic() < deadline:
            time.sleep(0.05)
            preq = read_u32_coherent(cam, CTRL_REQ)
            pcnt = read_u32_coherent(cam, CTRL_DONE)
            delta = (pcnt - done_before) & 0xFFFFFFFF
            if preq == 0 and 1 <= delta < 0x80000000:
                return pcnt
        raise RuntimeError(
            f"EL1 atomic batch did not complete within {timeout_s:.2f}s "
            f"(req={preq}, done={pcnt}, expected after {done_before}). "
            "Ensure a lens is attached or wake the camera from standby."
        )


def read_lens_summary(cam):
    """Read basic mounted lens identity for human-readable status output."""
    m = cam.read_u16_map([
        0x1179F84E0 + 0x70, 0x1179F84E0 + 0x72,
        0x1179F84E0 + 0x74,
        0x117E6E990 + 0x14AC,
    ])
    maker = u32_from(m, 0x1179F84E0 + 0x70)
    lid = m[0x1179F84E0 + 0x74]
    f_mm = m[0x117E6E990 + 0x14AC]
    mname = MAKER_NAMES.get(maker, f"maker={maker}")
    lname = OLY_LENS_NAMES.get(lid, f"0x{lid:04x}") if maker == 0 else f"0x{lid:04x}"
    return maker, lid, f_mm, f"{mname} {lname} @ {f_mm}mm"


def offline_self_check():
    """Verify atomic engine encoding, bounds, and VA uniqueness offline."""
    words = build_atomic_patcher_caves()
    seen = {}
    for va, val32, desc in words:
        if va % 4 != 0:
            raise RuntimeError(f"Unaligned VA {va:#x} ({desc})")
        if not (CAVE_ENTRY <= va < ATOMIC_ZONE_END):
            raise RuntimeError(f"VA out of atomic bounds: {va:#x} ({desc})")
        if 0x11DDEE580 <= va < 0x11DDEE760:
            raise RuntimeError(f"Atomic cave collided with CTRL/PATCH_TABLE: {va:#x}")
        if va in seen:
            raise RuntimeError(f"VA collision at {va:#x}: '{seen[va]}' vs '{desc}'")
        seen[va] = desc
    if (TRIG_ORIG32 >> 16) != (TRIG_TGT32 >> 16):
        raise RuntimeError("Trigger must be 1-halfword atomic!")
    if TRIG_TGT32 != enc_bl(TRIG_VA, CAVE_ENTRY):
        raise RuntimeError("TRIG_TGT32 must match enc_bl(TRIG_VA, CAVE_ENTRY)!")
    return 0
