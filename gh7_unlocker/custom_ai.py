#!/usr/bin/env python3
"""
Lumix DC-GH7 (FW 1.8) — Custom Human AI AF Menu Options (Options 3 & 4)

Pure Python 3 module using gh7_unlocker.usb.Cam over a single USB handle.
100% volatile DRAM only — pulling the battery restores stock FW 1.8.
Requires GH7_AI.NB on the camera's SD/CFexpress card root (B:\ or A:\).
"""

import argparse
import re
import struct
import sys
import time
from types import SimpleNamespace

from .usb import Cam, LumixUSB, is_usb_fd

DRAM_BASE = 0x400000000
VA_TO_PA = 0x300000000
# =============================================================================
# Conflict-Free Verified Executable .text Zero Caves (GH7 FW v1.8)
# =============================================================================
# D03P Cave 1: 0x11DC254C0..0x11DC264AF (4080 zero bytes; backend stubs + state)
D03_CAVE1     = 0x11DC254C0
D03_CAVE1_MAX = 0xFF0

# D03P Cave 2: 0x11DD59080..0x11DD5A02F (4016 zero bytes; NAND reset + NPU wrap + Body filter)
D03_CAVE2     = 0x11DD59080
D03_CAVE2_MAX = 0xFB0

# D03P Cave 3: 0x11DE0F080..0x11DE1005F (4064 zero bytes; EL1 Atomic Patcher, -20 KB below 0x11DE14234!)
D03_CAVE3     = 0x11DE0F080
D03_CAVE3_MAX = 0xFE0

# D09P Cave: 0x11FC86340..0x11FC8703F (3328 zero bytes; cold OOR GetString hooks + UI tables/strings)
D09_CAVE      = 0x11FC86340
D09_CAVE_MAX  = 0xD00

# D03P Cave 3 (On-Camera EL1 Atomic Patcher) Fixed Cache-Line Layout
CAVE_ENTRY        = D03_CAVE3 + 0x000  # entry + D01P soft-reboot auto-repatcher
CTRL_REQ          = D03_CAVE3 + 0x100  # cache-line aligned (+0x00 req, +0x04 done, +0x08 magic, +0x0c persist, +0x10 parts_lo32)
CTRL_DONE         = D03_CAVE3 + 0x104
CTRL_MAGIC        = D03_CAVE3 + 0x108
CTRL_PERSIST      = D03_CAVE3 + 0x10C
CTRL_PARTS_LO32   = D03_CAVE3 + 0x110
AFAI_MAGIC_VAL    = 0x41464132         # "AFA2" (v2 with D01P 4-ptr support + warm-boot auto-repatch)
D01_PERSIST_TBL   = D03_CAVE3 + 0x120  # 5 * 4B = 20B: 4 D01P ptr VAs (lo32) + 0 terminator
FLUSH_TABLE       = D03_CAVE3 + 0x140  # 4 * 8B = 32B: (base_lo32, cache_lines) pairs + 0 terminator
PATCH_TABLE       = D03_CAVE3 + 0x180  # 4 cache lines (256B = up to 31 entries + 0 terminator)
PATCH_TABLE_LINES = 4
PATCH_TABLE_MAX   = (PATCH_TABLE_LINES * 64 // 8) - 1  # 31

# D03P Cave 1 Data Layout (0x11DC254C0..0x11DC2557F)
VA_CUSTOM_MODE   = D03_CAVE1 + 0x000  # u32: 0=Stock, 1=Custom E/F/B (0x0C), 2=Custom E/F/Head (0x0D)
VA_LOADED_MODEL  = D03_CAVE1 + 0x004  # u32: 0=Stock in nw_buf[1], 1=Custom in nw_buf[1]
VA_FAIL_COOLDOWN = D03_CAVE1 + 0x008  # u32: frames until retry if card/file missing
VA_SWAP_COUNT    = D03_CAVE1 + 0x00C  # u32: diagnostic count of completed swaps
VA_LAST_READ_RC  = D03_CAVE1 + 0x010  # s32: diagnostic last read_file() return value
VA_LAST_MAGIC    = D03_CAVE1 + 0x014  # u32: diagnostic first 4B of nw_buf[1] ("VPMN"=0x4e4d5056)
VA_LOAD_STATUS   = D03_CAVE1 + 0x018  # u32: 0=WAIT/Stock, 1=RAM OK, 2=CARD OK, 3=NO NB/ERR
VA_RAM_VALID     = D03_CAVE1 + 0x01C  # u32: 0=empty, 1=1.44MB custom .nb cached in VA_RAM_CACHE_PTR
VA_PATH_PRI      = D03_CAVE1 + 0x020  # 16B: "B:\GH7_AI.NB\0"
VA_PATH_FB       = D03_CAVE1 + 0x030  # 16B: "A:\GH7_AI.NB\0"
VA_PARTS_LIST    = D03_CAVE1 + 0x040  # 5 * 16B = 0x50B: selectable Target Parts (Human) list
VA_RAM_CACHE_PTR = D03_CAVE1 + 0x090  # u64: 64B-aligned VA of 1.44MB pool #10 RAM cache (0=unalloc)
VA_RAM_CACHE_HDL = D03_CAVE1 + 0x098  # u64: raw RTOS pool #10 handle (diagnostics)
D03_CAVE1_CODE   = D03_CAVE1 + 0x0C0  # Backend stubs

# D09P Cave Layout (0x11FC86340..0x11FC8703F)
D09_CODE_BASE    = D09_CAVE + 0x000
VA_MENU_TBL      = D09_CAVE + 0x0C0
VA_QPICK_TBL     = D09_CAVE + 0x100
VA_STR_PTR_TBL   = D09_CAVE + 0x140
VA_STR_DATA_BASE = D09_CAVE + 0x200

ITEM_CUSTOM_EFB  = 0x0C
ITEM_CUSTOM_HEAD = 0x0D
STR_ID_BASE      = 0x48B2
STR_ID_COUNT     = 6
STATUS_VARIANTS  = 4

# Key RTOS / Firmware Functions & Globals
FN_MEMCPY           = 0x11D64624C
FN_POOL_ALLOC       = 0x11DF651C0
FN_HANDLE_PHYS      = 0x11DF656B0
FN_PHYS_TO_VA       = 0x11DE1DC90
FN_READ_FILE        = 0x11DE1CB80
FN_NAND_READ        = 0x11DE37BC0
FN_SEM_PREP         = 0x11D6472D4
FN_SEM_WAIT         = 0x11D6472C4
FN_IS_VIPLITE_OPEN  = 0x11DB74CE0
FN_IAN_OPEN         = 0x11E247DB0
FN_IAN_CLOSE        = 0x11E247EA0
FN_IAN_CB           = 0x11DD73CB0
FN_GET_TARGET_PARTS = 0x11DC5B8B0
FN_HD_EXEC          = 0x11DD73E00
FN_HD_PUBLISH       = 0x11DD73D00
FN_TRIG_STOCK       = 0x11DE0CBA0  # stock callee of 0x11DE14234
VA_IAN_SEM          = 0x117962C54
VA_NW_BUF1_PTR      = 0x117963048
VA_HD_OUT_BUF       = 0x1179629D0
VA_NW_CTX1_HNET     = 0x118EBEEB8
VA_LAST_VIP_STAT    = 0x118EC04F8
VA_UI_PARTS_HUMAN   = 0x11781BFF3
VA_NVRAM_PARTS_HUM  = 0x10F820163
NAND_HUMAN_OFF      = 0x09D20000
NW_SLOT1_SIZE       = 0x00160000
VPMN_MAGIC          = 0x4E4D5056

# ARM64 System / Barrier / Cache-Maintenance Opcodes (matches perfect_lenses.py)
ORR_X9_1G    = 0xB2600129  # orr x9, x9, #0x100000000
ORR_X10_1G   = 0xB260014A  # orr x10, x10, #0x100000000
DC_CVAC_X9   = 0xD50B7A29  # dc cvac, x9
DC_CVAC_X10  = 0xD50B7A2A  # dc cvac, x10
DC_CIVAC_X11 = 0xD50B7E2B  # dc civac, x11
DC_CIVAC_X12 = 0xD50B7E2C  # dc civac, x12
IC_IVAU_X9   = 0xD50B7529  # ic ivau, x9
DSB_ISH      = 0xD5033B9F  # dsb ish
DSB_SY       = 0xD5033F9F  # dsb sy
ISB_INSN     = 0xD5033FDF  # isb

# =============================================================================
# ARM64 Mini-Assembler (Verified Against Capstone in --offline-check)
# =============================================================================
def enc_b(pc, target):
    off = (target - pc) >> 2
    assert -0x2000000 <= off < 0x2000000, f"B out of range: 0x{pc:x} -> 0x{target:x}"
    return 0x14000000 | (off & 0x03FFFFFF)

def enc_bl(pc, target):
    off = (target - pc) >> 2
    assert -0x2000000 <= off < 0x2000000, f"BL out of range: 0x{pc:x} -> 0x{target:x}"
    return 0x94000000 | (off & 0x03FFFFFF)

def enc_bcond(cond, pc, target):
    off = (target - pc) >> 2
    assert -0x40000 <= off < 0x40000, f"B.cond out of range: 0x{pc:x} -> 0x{target:x}"
    return 0x54000000 | ((off & 0x7FFFF) << 5) | (cond & 0xF)

def enc_cbz_w(rt, pc, target):
    off = (target - pc) >> 2
    assert -0x40000 <= off < 0x40000
    return 0x34000000 | ((off & 0x7FFFF) << 5) | rt

def enc_cbnz_w(rt, pc, target):
    off = (target - pc) >> 2
    assert -0x40000 <= off < 0x40000
    return 0x35000000 | ((off & 0x7FFFF) << 5) | rt

def enc_cbz_x(rt, pc, target):
    off = (target - pc) >> 2
    assert -0x40000 <= off < 0x40000
    return 0xB4000000 | ((off & 0x7FFFF) << 5) | rt

def enc_cbnz_x(rt, pc, target):
    off = (target - pc) >> 2
    assert -0x40000 <= off < 0x40000
    return 0xB5000000 | ((off & 0x7FFFF) << 5) | rt

def enc_adr(rd, pc, target):
    imm = target - pc
    assert -0x100000 <= imm < 0x100000, f"ADR out of range: 0x{pc:x} -> 0x{target:x}"
    return 0x10000000 | ((imm & 3) << 29) | (((imm >> 2) & 0x7FFFF) << 5) | rd

def enc_ldr_lit_x(rt, pc, target):
    off = (target - pc) >> 2
    assert -0x40000 <= off < 0x40000
    return 0x58000000 | ((off & 0x7FFFF) << 5) | rt

def enc_movz_w(rd, imm16, hw=0):
    return 0x52800000 | ((hw & 1) << 21) | ((imm16 & 0xFFFF) << 5) | rd

def enc_movk_w(rd, imm16, hw=0):
    return 0x72800000 | ((hw & 1) << 21) | ((imm16 & 0xFFFF) << 5) | rd

def enc_cmp_w_imm(rn, imm12):
    return 0x7100001F | ((imm12 & 0xFFF) << 10) | (rn << 5)

def enc_sub_w_imm(rd, rn, imm12):
    return 0x51000000 | ((imm12 & 0xFFF) << 10) | (rn << 5) | rd

def enc_subs_w_imm(rd, rn, imm12):
    return 0x71000000 | ((imm12 & 0xFFF) << 10) | (rn << 5) | rd

def enc_add_w_imm(rd, rn, imm12):
    return 0x11000000 | ((imm12 & 0xFFF) << 10) | (rn << 5) | rd

def enc_add_x_imm(rd, rn, imm12):
    return 0x91000000 | ((imm12 & 0xFFF) << 10) | (rn << 5) | rd

def enc_ldr_w_uoff(rt, rn, byte_off):
    assert byte_off % 4 == 0 and 0 <= byte_off < 0x4000
    return 0xB9400000 | ((byte_off // 4) << 10) | (rn << 5) | rt

def enc_ldr_post32(rt, rn, imm9):
    assert -256 <= imm9 <= 255
    return 0xB8400400 | ((imm9 & 0x1FF) << 12) | (rn << 5) | rt

def enc_str_w_uoff(rt, rn, byte_off):
    assert byte_off % 4 == 0 and 0 <= byte_off < 0x4000
    return 0xB9000000 | ((byte_off // 4) << 10) | (rn << 5) | rt

def enc_ldrh_uoff(rt, rn, byte_off):
    assert byte_off % 2 == 0 and 0 <= byte_off < 0x2000
    return 0x79400000 | ((byte_off // 2) << 10) | (rn << 5) | rt

def enc_ldr_x_uoff(rt, rn, byte_off):
    assert byte_off % 8 == 0 and 0 <= byte_off < 0x8000
    return 0xF9400000 | ((byte_off // 8) << 10) | (rn << 5) | rt

def enc_str_x_uoff(rt, rn, byte_off):
    assert byte_off % 8 == 0 and 0 <= byte_off < 0x8000
    return 0xF9000000 | ((byte_off // 8) << 10) | (rn << 5) | rt

def enc_strb_uoff(rt, rn, byte_off):
    assert 0 <= byte_off < 0x1000
    return 0x39000000 | (byte_off << 10) | (rn << 5) | rt

def enc_mov_x(rd, rm):
    return 0xAA0003E0 | (rm << 16) | rd

def enc_mov_w(rd, rm):
    return 0x2A0003E0 | (rm << 16) | rd

COND_EQ, COND_NE, COND_HS, COND_LO, COND_HI, COND_LS, COND_GE, COND_LT = 0, 1, 2, 3, 8, 9, 10, 11

# Universal 1-HALFWORD HARDWARE-ATOMIC TRIGGER (100% disjoint from perfect_lenses.py!)
# 0x11DE14234: bl #0x11de0cba0 (0x97FFE25B) -> bl #0x11de0f080 (0x97FFEB93)
TRIG_VA     = 0x11DE14234
TRIG_ORIG32 = 0x97FFE25B
TRIG_TGT32  = enc_bl(TRIG_VA, CAVE_ENTRY)
assert (TRIG_ORIG32 >> 16) == (TRIG_TGT32 >> 16), "Trigger must be 1-halfword atomic!"

# Untouched static anchor signatures (VA, expected_hex, label)
ANCHORS = [
    (TRIG_VA - 4, "200e0054",                 "D03P frame-tick b.eq before 1-hw trigger @ 0x11de14234"),
    (TRIG_VA + 4, "00000090014842f9",         "D03P frame-tick after 1-hw trigger"),
    (0x10F9ACFC0, "0000040100000000",         "D01P stock Human Target Parts[0]"),
    (0x10F9ACFD0, "0100040100000000",         "D01P stock Human Target Parts[1]"),
    (0x10F9ACFE0, "ffff000000000000",         "D01P stock Human Target Parts terminator"),
    (0x11DC5B8E4, "02a844f942404091408c4539", "D03P GetTargetParts Human ldrb [0x10f820163]"),
    (0x11DC5B970, "03044139",                 "D03P GetRawRecogMode ldrb w3"),
    (0x11DC5BA08, "4000805261feff343f040071e0179f1a", "D03P GetRawRecogMode Human branch"),
    (0x11DC5BB00, "03044139",                 "D03P ComputeRecogMode ldrb w3"),
    (0x11DC5BBC8, "5300805200fdff341f040071f3179f1a", "D03P ComputeRecogMode Human branch"),
    (0x11DC5BCE8, "40040054",                 "D03P SetTargetParts b.eq subject5"),
    (0x11DC5BCF4, "7fffff97",                 "D03P SetTargetParts bl ComputeRecogMode"),
    (0x11DD75080, "e0630091",                 "D03P human_detect caller1"),
    (0x11DD750E0, "e0630091",                 "D03P human_detect caller2"),
    (0x11DD741A4, "e00315aaa16a40b9",         "D03P human_detect pre-publish"),
    (0x11DD76054, "418f40f9",                 "D03P human_detect_middle_nand ldr x1"),
    (0x11DD76060, "d8060394",                 "D03P human_detect_middle_nand bl nand_read"),
    (0x11DE1CB80, "f353bba9f57b01a9",         "D03P read_file prologue"),
    (0x11DF651C0, "f353b8a9433c0012",         "D03P pool_alloc prologue"),
    (0x11DF656B0, "f353bea902000090",         "D03P handle_to_phys prologue"),
    (0x11DE1DC90, "f353b5a9f57b01a9",         "D03P phys_to_va prologue"),
    (0x11FDF9090, "211689521f00016bc8030054", "D09P GetStringChar bounds check <= 0x48b1"),
    (0x11FDF90FC, "941e7fd3",                 "D09P GetStringChar ubfiz"),
    (0x11FDF9158, "211689521f00016bfe0b00f9", "D09P GetStringPtr bounds check <= 0x48b1"),
    (0x11FDF91C8, "e00313aa",                 "D09P GetStringPtr mov x0,x19"),
    (0x11FEE6DA8, "01e046f9a0308052",         "D09P Target Parts Human menu builder"),
    (0x11FFF20F0, "0000ec10ed10b5240100ee10ef10b524ffff0000", "D09P stock Human menu table"),
    (0x1201E0960, "0000f145fb100100f245fc10ffff", "D09P stock AF Quick-Picker Human Parts table"),
    (0x11DC254A8, "00040014",                 "D03P alignment jump before Cave 1"),
    (0x11DD59030, "00040014",                 "D03P alignment jump before Cave 2"),
    (0x11DE0F060, "00040014",                 "D03P alignment jump before Cave 3 (Atomic Patcher)"),
    (D09_CAVE + D09_CAVE_MAX, "3f000071",     "D09P code after D09P cave"),
]


class AsmBuilder:
    """Two-pass ARM64 emitter with labels and aligned 64-bit literal pool."""
    def __init__(self, base_va):
        self.base_va = base_va
        self.ops = []
        self.labels = {}
        self.lits = []

    def label(self, name):
        self.ops.append(("label", name))

    def align(self, n):
        self.ops.append(("align", n))

    def raw(self, word):
        self.ops.append(("word", word))

    def emit(self, fn):
        self.ops.append(("fn", fn))

    def lit64(self, val):
        name = f"__lit_{len(self.lits)}"
        self.lits.append((name, val))
        return name

    def finish(self):
        if self.lits:
            self.align(8)
            for name, val in self.lits:
                self.label(name)
                self.raw(val & 0xFFFFFFFF)
                self.raw((val >> 32) & 0xFFFFFFFF)
        pc = self.base_va
        self.labels = {}
        for kind, arg in self.ops:
            if kind == "label":
                self.labels[arg] = pc
            elif kind == "align":
                while pc % arg:
                    pc += 4
            else:
                pc += 4
        out = bytearray()
        pc = self.base_va
        for kind, arg in self.ops:
            if kind == "label":
                continue
            elif kind == "align":
                while pc % arg:
                    out += struct.pack("<I", 0xD503201F)
                    pc += 4
            elif kind == "word":
                out += struct.pack("<I", arg & 0xFFFFFFFF)
                pc += 4
            elif kind == "fn":
                w = arg(pc, self.labels)
                out += struct.pack("<I", w & 0xFFFFFFFF)
                pc += 4
        return bytes(out), dict(self.labels)


def validate_filename(name):
    if not re.fullmatch(r"[A-Za-z0-9_]{1,8}\.[A-Za-z0-9_]{1,3}", name):
        raise ValueError(f"Filename must be DOS 8.3 (e.g. GH7_AI.NB), got: {name!r}")
    return name.upper()


# =============================================================================
# Build D03P Cave 1 @ 0x11DC254C0 (State + Selectable List + Backend Stubs)
# =============================================================================
def build_d03_cave1(nb_filename):
    fname = validate_filename(nb_filename)
    pri_bytes = f"B:\\{fname}\x00".encode("ascii")
    fb_bytes  = f"A:\\{fname}\x00".encode("ascii")
    assert len(pri_bytes) <= 16 and len(fb_bytes) <= 16

    a = AsmBuilder(D03_CAVE1_CODE)
    lit_ui_parts = a.lit64(VA_UI_PARTS_HUMAN)

    a.label("STUB_SET_PARTS")
    a.raw(enc_strb_uoff(0, 1, 0x1F3))
    a.emit(lambda pc, L: enc_adr(3, pc, D03_CAVE1))
    a.raw(enc_cmp_w_imm(0, ITEM_CUSTOM_EFB))
    a.emit(lambda pc, L: enc_bcond(COND_EQ, pc, L["set_c1"]))
    a.raw(enc_cmp_w_imm(0, ITEM_CUSTOM_HEAD))
    a.emit(lambda pc, L: enc_bcond(COND_EQ, pc, L["set_c2"]))
    a.raw(enc_str_w_uoff(31, 3, 0))                                # custom_mode = 0
    a.raw(enc_ldr_w_uoff(4, 3, 0x1C))                              # ram_valid
    a.emit(lambda pc, L: enc_cbnz_w(4, pc, L["set_stk_nv"]))
    a.raw(enc_ldr_w_uoff(4, 3, 4))                                 # loaded_model
    a.emit(lambda pc, L: enc_cbnz_w(4, pc, L["set_stk_nv"]))
    a.raw(enc_str_w_uoff(31, 3, 0x18))                             # clear stale NO NB
    a.label("set_stk_nv")
    a.raw(enc_strb_uoff(0, 2, 0x163))
    a.emit(lambda pc, L: enc_b(pc, 0x11DC5BCF4))
    a.label("set_c1")
    a.raw(enc_movz_w(4, 1))
    a.emit(lambda pc, L: enc_b(pc, L["set_custom_store"]))
    a.label("set_c2")
    a.raw(enc_movz_w(4, 2))
    a.label("set_custom_store")
    a.raw(enc_str_w_uoff(4, 3, 0))
    a.raw(enc_str_w_uoff(31, 3, 8))
    a.raw(enc_strb_uoff(31, 2, 0x163))                             # NVRAM = valid stock 0!
    a.emit(lambda pc, L: enc_b(pc, 0x11DC5BCF4))

    # Preserves w3 (Subject ID) strictly! Only touches x0, x1, x2 + stack-saved x30.
    a.label("STUB_GET_PARTS_WRAP")
    a.raw(0xF81F0FFE)                                              # str  x30, [sp, #-0x10]!
    a.emit(lambda pc, L: enc_bl(pc, FN_GET_TARGET_PARTS))
    a.emit(lambda pc, L: enc_cbnz_w(3, pc, L["gp_ret"]))
    a.emit(lambda pc, L: enc_adr(1, pc, D03_CAVE1))
    a.raw(enc_ldr_w_uoff(2, 1, 0))
    a.emit(lambda pc, L: enc_cbz_w(2, pc, L["gp_ret"]))
    a.raw(enc_add_w_imm(0, 2, ITEM_CUSTOM_EFB - 1))
    a.emit(lambda pc, L: enc_ldr_lit_x(1, pc, L[lit_ui_parts]))
    a.raw(enc_strb_uoff(0, 1, 0))
    a.label("gp_ret")
    a.raw(0xF84107FE)                                              # ldr  x30, [sp], #0x10
    a.raw(0xD65F03C0)

    a.label("STUB_RECOG_MODE")
    a.raw(enc_cmp_w_imm(0, ITEM_CUSTOM_EFB))
    a.emit(lambda pc, L: enc_bcond(COND_EQ, pc, L["rm_set2"]))
    a.raw(enc_cmp_w_imm(0, ITEM_CUSTOM_HEAD))
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["rm_done"]))
    a.label("rm_set2")
    a.raw(enc_movz_w(19, 2))
    a.label("rm_done")
    a.emit(lambda pc, L: enc_b(pc, 0x11DC5BB6C))

    a.label("STUB_RAW_RECOG_MODE")
    a.raw(enc_cmp_w_imm(1, ITEM_CUSTOM_EFB))
    a.emit(lambda pc, L: enc_bcond(COND_EQ, pc, L["rrm_set2"]))
    a.raw(enc_cmp_w_imm(1, ITEM_CUSTOM_HEAD))
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["rrm_done"]))
    a.label("rrm_set2")
    a.raw(enc_movz_w(0, 2))
    a.label("rrm_done")
    a.emit(lambda pc, L: enc_b(pc, 0x11DC5B9D8))

    code_bytes, labels = a.finish()
    blob = bytearray(D03_CAVE1_CODE - D03_CAVE1 + len(code_bytes))
    blob[0x020 : 0x020 + len(pri_bytes)] = pri_bytes
    blob[0x030 : 0x030 + len(fb_bytes)]  = fb_bytes
    for i, (item_id, menu_type) in enumerate([
        (0x0000, 0x0104), (0x0001, 0x0104),
        (ITEM_CUSTOM_EFB, 0x0104), (ITEM_CUSTOM_HEAD, 0x0104),
        (0xFFFF, 0x0000),
    ]):
        struct.pack_into("<HH", blob, 0x040 + i * 16, item_id, menu_type)
    blob[D03_CAVE1_CODE - D03_CAVE1 :] = code_bytes
    assert len(blob) <= D03_CAVE1_MAX
    return bytes(blob), labels


# =============================================================================
# Build D03P Cave 2 @ 0x11DD59080 (NAND Reset + NPU RAM-Cache Wrapper + Body Filter)
# =============================================================================
def build_d03_cave2():
    a = AsmBuilder(D03_CAVE2)
    lit_cave1    = a.lit64(D03_CAVE1)
    lit_nw_buf1  = a.lit64(VA_NW_BUF1_PTR)
    lit_ian_sem  = a.lit64(VA_IAN_SEM)
    lit_ian_cb   = a.lit64(FN_IAN_CB)
    lit_out_buf  = a.lit64(VA_HD_OUT_BUF)

    a.label("STUB_NAND_RESET")
    a.emit(lambda pc, L: enc_ldr_lit_x(0, pc, L[lit_cave1]))
    a.raw(enc_str_w_uoff(31, 0, 4))
    a.raw(enc_str_w_uoff(31, 0, 8))
    a.raw(enc_str_w_uoff(31, 0, 0x18))
    a.raw(enc_str_w_uoff(31, 0, 0x1C))
    a.raw(enc_str_x_uoff(31, 0, 0x90))
    a.raw(enc_str_x_uoff(31, 0, 0x98))
    a.raw(0xD2A13A40)
    a.emit(lambda pc, L: enc_b(pc, 0x11DD76054))

    a.label("STUB_FILTER_PUB")
    a.emit(lambda pc, L: enc_cbnz_w(1, pc, L["fp_done"]))
    a.emit(lambda pc, L: enc_ldr_lit_x(2, pc, L[lit_cave1]))
    a.raw(enc_ldr_w_uoff(3, 2, 0))
    a.raw(enc_cmp_w_imm(3, 2))
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["fp_done"]))
    a.emit(lambda pc, L: enc_ldr_lit_x(2, pc, L[lit_out_buf]))
    a.raw(enc_ldrh_uoff(3, 2, 0))
    a.emit(lambda pc, L: enc_cbz_w(3, pc, L["fp_done"]))
    a.raw(enc_cmp_w_imm(3, 0x27))
    a.emit(lambda pc, L: enc_bcond(COND_HI, pc, L["fp_done"]))
    a.raw(enc_add_x_imm(2, 2, 4))
    a.label("fp_loop")
    a.raw(enc_ldr_w_uoff(4, 2, 0))
    a.raw(enc_cmp_w_imm(4, 1))
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["fp_next"]))
    a.raw(enc_str_w_uoff(31, 2, 0))
    a.label("fp_next")
    a.raw(enc_add_x_imm(2, 2, 0x10))
    a.raw(enc_subs_w_imm(3, 3, 1))
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["fp_loop"]))
    a.label("fp_done")
    a.emit(lambda pc, L: enc_b(pc, FN_HD_PUBLISH))

    a.label("STUB_NPU_WRAP")
    a.raw(enc_ldr_w_uoff(1, 0, 0x68))
    a.emit(lambda pc, L: enc_cbnz_w(1, pc, L["npu_tail"]))
    a.emit(lambda pc, L: enc_ldr_lit_x(1, pc, L[lit_cave1]))
    a.raw(enc_ldr_w_uoff(2, 1, 0))
    a.raw(enc_cmp_w_imm(2, 0))
    a.raw(0x1A9F07E2)
    a.raw(enc_ldr_w_uoff(3, 1, 4))
    a.raw(0x6B03005F)
    a.emit(lambda pc, L: enc_bcond(COND_EQ, pc, L["npu_tail"]))
    a.emit(lambda pc, L: enc_cbz_w(2, pc, L["swap_do"]))
    a.raw(enc_ldr_w_uoff(3, 1, 8))
    a.emit(lambda pc, L: enc_cbz_w(3, pc, L["swap_do"]))
    a.raw(enc_sub_w_imm(3, 3, 1))
    a.raw(enc_str_w_uoff(3, 1, 8))
    a.label("npu_tail")
    a.emit(lambda pc, L: enc_b(pc, FN_HD_EXEC))

    a.label("swap_do")
    a.raw(0xA9BA53F3)                                              # stp  x19, x20, [sp, #-0x60]!
    a.raw(0xA9015BF5)                                              # stp  x21, x22, [sp, #0x10]
    a.raw(0xA90263F7)                                              # stp  x23, x24, [sp, #0x20]
    a.raw(0xA9037BF9)                                              # stp  x25, x30, [sp, #0x30]
    a.raw(enc_mov_x(25, 0))
    a.raw(enc_mov_x(19, 1))
    a.raw(enc_mov_w(20, 2))
    a.emit(lambda pc, L: enc_ldr_lit_x(0, pc, L[lit_nw_buf1]))
    a.raw(enc_ldr_x_uoff(21, 0, 0))
    a.emit(lambda pc, L: enc_cbz_x(21, pc, L["swap_epilogue"]))

    a.emit(lambda pc, L: enc_bl(pc, FN_IS_VIPLITE_OPEN))
    a.raw(enc_mov_w(24, 0))
    a.raw(enc_cmp_w_imm(24, 1))
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["swap_load"]))
    a.emit(lambda pc, L: enc_ldr_lit_x(0, pc, L[lit_ian_sem]))
    a.emit(lambda pc, L: enc_bl(pc, FN_SEM_PREP))
    a.emit(lambda pc, L: enc_ldr_lit_x(0, pc, L[lit_ian_cb]))
    a.raw(0xA90503FF)                                              # stp  xzr, x0, [sp, #0x50]
    a.raw(0x910143E0)                                              # add  x0, sp, #0x50
    a.emit(lambda pc, L: enc_bl(pc, FN_IAN_CLOSE))
    a.emit(lambda pc, L: enc_cbnz_w(0, pc, L["swap_load"]))
    a.emit(lambda pc, L: enc_bl(pc, FN_SEM_WAIT))

    a.label("swap_load")
    a.emit(lambda pc, L: enc_cbz_w(20, pc, L["swap_load_stock"]))

    # Fast RAM Cache path (ZERO card I/O!)
    a.raw(enc_ldr_w_uoff(0, 19, 0x1C))
    a.emit(lambda pc, L: enc_cbz_w(0, pc, L["swap_from_card"]))
    a.raw(enc_ldr_x_uoff(22, 19, 0x90))
    a.emit(lambda pc, L: enc_cbz_x(22, pc, L["swap_from_card"]))
    a.raw(enc_ldr_w_uoff(1, 22, 0))
    a.raw(enc_movz_w(2, VPMN_MAGIC & 0xFFFF, 0))
    a.raw(enc_movk_w(2, VPMN_MAGIC >> 16, 1))
    a.raw(0x6B02003F)
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["swap_from_card"]))
    a.raw(enc_mov_x(0, 21))
    a.raw(enc_mov_x(1, 22))
    a.raw(enc_movz_w(2, 0x16, 1))
    a.emit(lambda pc, L: enc_bl(pc, FN_MEMCPY))
    a.raw(enc_movz_w(22, 1))
    a.emit(lambda pc, L: enc_b(pc, L["swap_custom_ok"]))

    a.label("swap_from_card")
    a.raw(0x91008260)
    a.raw(enc_mov_x(1, 21))
    a.raw(enc_movz_w(2, 0x16, 1))
    a.emit(lambda pc, L: enc_bl(pc, FN_READ_FILE))
    a.raw(enc_str_w_uoff(0, 19, 0x10))
    a.raw(0x7100041F | (0x1 << 22))
    a.emit(lambda pc, L: enc_bcond(COND_LT, pc, L["swap_try_fb"]))
    a.raw(enc_ldr_w_uoff(1, 21, 0))
    a.raw(enc_movz_w(2, VPMN_MAGIC & 0xFFFF, 0))
    a.raw(enc_movk_w(2, VPMN_MAGIC >> 16, 1))
    a.raw(0x6B02003F)
    a.emit(lambda pc, L: enc_bcond(COND_EQ, pc, L["swap_card_ok"]))

    a.label("swap_try_fb")
    a.raw(0x9100C260)
    a.raw(enc_mov_x(1, 21))
    a.raw(enc_movz_w(2, 0x16, 1))
    a.emit(lambda pc, L: enc_bl(pc, FN_READ_FILE))
    a.raw(enc_str_w_uoff(0, 19, 0x10))
    a.raw(0x7100041F | (0x1 << 22))
    a.emit(lambda pc, L: enc_bcond(COND_LT, pc, L["swap_custom_fail"]))
    a.raw(enc_ldr_w_uoff(1, 21, 0))
    a.raw(enc_movz_w(2, VPMN_MAGIC & 0xFFFF, 0))
    a.raw(enc_movk_w(2, VPMN_MAGIC >> 16, 1))
    a.raw(0x6B02003F)
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["swap_custom_fail"]))

    a.label("swap_card_ok")
    a.raw(enc_ldr_x_uoff(22, 19, 0x90))
    a.emit(lambda pc, L: enc_cbnz_x(22, pc, L["swap_fill_cache"]))
    a.raw(enc_movz_w(0, 0x40, 0))
    a.raw(enc_movk_w(0, 0x16, 1))
    a.raw(enc_movz_w(1, 0x0A))
    a.raw(enc_movz_w(2, 0))
    a.emit(lambda pc, L: enc_bl(pc, FN_POOL_ALLOC))
    a.emit(lambda pc, L: enc_cbz_x(0, pc, L["swap_card_only"]))
    a.raw(0xD2FFFFF7)
    a.raw(0x92503C01)
    a.raw(0xEB17003F)
    a.emit(lambda pc, L: enc_bcond(COND_EQ, pc, L["swap_card_only"]))
    a.raw(enc_str_x_uoff(0, 19, 0x98))
    a.emit(lambda pc, L: enc_bl(pc, FN_HANDLE_PHYS))
    a.raw(enc_movz_w(1, 1))
    a.emit(lambda pc, L: enc_bl(pc, FN_PHYS_TO_VA))
    a.raw(0x9100FC00)
    a.raw(0x927AE416)
    a.raw(enc_str_x_uoff(22, 19, 0x90))

    a.label("swap_fill_cache")
    a.raw(enc_mov_x(0, 22))
    a.raw(enc_mov_x(1, 21))
    a.raw(enc_movz_w(2, 0x16, 1))
    a.emit(lambda pc, L: enc_bl(pc, FN_MEMCPY))
    a.raw(enc_movz_w(0, 1))
    a.raw(enc_str_w_uoff(0, 19, 0x1C))
    a.raw(enc_movz_w(22, 1))
    a.emit(lambda pc, L: enc_b(pc, L["swap_custom_ok"]))

    a.label("swap_card_only")
    a.raw(enc_movz_w(22, 2))

    a.label("swap_custom_ok")
    a.raw(enc_movz_w(0, 1))
    a.raw(enc_str_w_uoff(0, 19, 4))
    a.raw(enc_str_w_uoff(31, 19, 8))
    a.raw(enc_str_w_uoff(22, 19, 0x18))
    a.raw(enc_ldr_w_uoff(0, 19, 0x0C))
    a.raw(enc_add_w_imm(0, 0, 1))
    a.raw(enc_str_w_uoff(0, 19, 0x0C))
    a.emit(lambda pc, L: enc_b(pc, L["swap_reopen"]))

    a.label("swap_custom_fail")
    a.raw(enc_movz_w(0, 120))
    a.raw(enc_str_w_uoff(0, 19, 8))
    a.raw(enc_str_w_uoff(31, 19, 4))
    a.raw(enc_movz_w(0, 3))
    a.raw(enc_str_w_uoff(0, 19, 0x18))
    a.raw(0xD2A13A40)
    a.raw(enc_mov_x(1, 21))
    a.raw(enc_movz_w(2, 0x16, 1))
    a.emit(lambda pc, L: enc_bl(pc, FN_NAND_READ))
    a.emit(lambda pc, L: enc_b(pc, L["swap_reopen"]))

    a.label("swap_load_stock")
    a.raw(0xD2A13A40)
    a.raw(enc_mov_x(1, 21))
    a.raw(enc_movz_w(2, 0x16, 1))
    a.emit(lambda pc, L: enc_bl(pc, FN_NAND_READ))
    a.raw(enc_str_w_uoff(31, 19, 4))
    a.raw(enc_str_w_uoff(31, 19, 8))
    a.raw(enc_ldr_w_uoff(0, 19, 0x1C))
    a.raw(enc_str_w_uoff(0, 19, 0x18))
    a.raw(enc_ldr_w_uoff(0, 19, 0x0C))
    a.raw(enc_add_w_imm(0, 0, 1))
    a.raw(enc_str_w_uoff(0, 19, 0x0C))

    a.label("swap_reopen")
    a.raw(enc_ldr_w_uoff(0, 21, 0))
    a.raw(enc_str_w_uoff(0, 19, 0x14))
    a.raw(enc_cmp_w_imm(24, 1))
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["swap_epilogue"]))
    a.emit(lambda pc, L: enc_ldr_lit_x(0, pc, L[lit_ian_sem]))
    a.emit(lambda pc, L: enc_bl(pc, FN_SEM_PREP))
    a.emit(lambda pc, L: enc_ldr_lit_x(0, pc, L[lit_ian_cb]))
    a.raw(0xA90503FF)
    a.raw(0x910143E0)
    a.emit(lambda pc, L: enc_bl(pc, FN_IAN_OPEN))
    a.emit(lambda pc, L: enc_cbz_w(0, pc, L["swap_open_wait"]))
    a.raw(enc_movz_w(0, 3))
    a.raw(enc_str_w_uoff(0, 19, 0x18))
    a.emit(lambda pc, L: enc_b(pc, L["swap_epilogue"]))
    a.label("swap_open_wait")
    a.emit(lambda pc, L: enc_bl(pc, FN_SEM_WAIT))

    a.label("swap_epilogue")
    a.raw(enc_mov_x(0, 25))
    a.raw(0xA9437BF9)
    a.raw(0xA94263F7)
    a.raw(0xA9415BF5)
    a.raw(0xA8C653F3)
    a.emit(lambda pc, L: enc_b(pc, FN_HD_EXEC))

    code_bytes, labels = a.finish()
    assert len(code_bytes) <= D03_CAVE2_MAX
    return code_bytes, labels


# =============================================================================
# Build D03P Cave 3 @ 0x11DE0F080 (On-Camera EL1 Atomic Patcher — exact Perfect Lenses design!)
# =============================================================================
def build_d03_cave3_code():
    """Builds CAVE_ENTRY (0x11DE0F080) + D01P warm-boot auto-repatcher + CAVE_ATOMIC.
    On every tick:
      - If CTRL_REQ != 0 -> runs CAVE_ATOMIC (flushes code caves + applies PATCH_TABLE via
        32-bit atomic STR W + DC CVAC + DSB ISH + IC IVAU).
      - Else if CTRL_PERSIST != 0 and *(u32*)0x10F9AC908 != VA_PARTS_LIST_lo32 (D01P was
        just reloaded from flash on a soft power-switch reboot!) -> auto-repatches all 4
        D01P menu tree pointers in place!
    """
    a = AsmBuilder(CAVE_ENTRY)
    a.label("CAVE_ENTRY")
    a.emit(lambda pc, L: enc_adr(12, pc, CTRL_REQ))
    a.raw(enc_ldr_w_uoff(9, 12, 0))                                # ldr w9, [x12] (req)
    a.emit(lambda pc, L: enc_cbnz_w(9, pc, L["CAVE_ATOMIC"]))
    # Warm-boot D01P persistence check (cost: 1 cached ldr per tick!)
    a.raw(enc_ldr_w_uoff(9, 12, 0x0C))                             # ldr w9, [x12, #0xc] (CTRL_PERSIST)
    a.emit(lambda pc, L: enc_cbz_w(9, pc, L["entry_stock"]))
    a.emit(lambda pc, L: enc_adr(11, pc, D01_PERSIST_TBL))
    a.raw(enc_ldr_w_uoff(9, 11, 0))                                # w9 = 0x0f9ac908
    a.raw(ORR_X9_1G)                                               # x9 = 0x10f9ac908
    a.raw(enc_ldr_w_uoff(10, 9, 0))                                # w10 = *(u32*)0x10f9ac908
    a.raw(enc_ldr_w_uoff(9, 12, 0x10))                             # w9 = VA_PARTS_LIST lo32
    a.raw(0x6B09015F)                                              # cmp w10, w9
    a.emit(lambda pc, L: enc_bcond(COND_EQ, pc, L["entry_stock"]))
    # Soft reboot reloaded D01P -> re-patch all 4 D01P pointers immediately!
    a.label("d01_loop")
    a.raw(enc_ldr_post32(10, 11, 4))                               # w10 = d01_va_lo32
    a.emit(lambda pc, L: enc_cbz_w(10, pc, L["d01_done"]))
    a.raw(ORR_X10_1G)                                              # x10 |= 0x100000000
    a.raw(enc_str_w_uoff(9, 10, 0))                                # *(u32*)x10 = VA_PARTS_LIST lo32
    a.raw(DC_CVAC_X10)
    a.emit(lambda pc, L: enc_b(pc, L["d01_loop"]))
    a.label("d01_done")
    a.raw(DSB_SY)
    a.label("entry_stock")
    a.raw(DC_CIVAC_X12)
    a.raw(DSB_SY)
    a.emit(lambda pc, L: enc_b(pc, FN_TRIG_STOCK))

    # CAVE_ATOMIC: Phase 1 — flush code caves (DC CVAC + DSB ISH + IC IVAU per 64B line)
    a.label("CAVE_ATOMIC")
    a.emit(lambda pc, L: enc_adr(11, pc, FLUSH_TABLE))
    a.label("fl_outer")
    a.raw(enc_ldr_post32(9, 11, 4))                                # w9 = cave_base_lo32
    a.emit(lambda pc, L: enc_cbz_w(9, pc, L["fl_done"]))
    a.raw(ORR_X9_1G)                                               # x9 |= 0x100000000
    a.raw(enc_ldr_post32(10, 11, 4))                               # w10 = n_lines
    a.label("fl_inner")
    a.raw(DC_CVAC_X9)
    a.raw(DSB_ISH)
    a.raw(IC_IVAU_X9)
    a.raw(enc_add_x_imm(9, 9, 0x40))
    a.raw(enc_subs_w_imm(10, 10, 1))
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["fl_inner"]))
    a.emit(lambda pc, L: enc_b(pc, L["fl_outer"]))
    a.label("fl_done")
    a.raw(DSB_ISH)
    a.raw(ISB_INSN)

    # Phase 2 — apply all PATCH_TABLE entries atomically (STR W + DC CVAC + DSB ISH + IC IVAU)
    a.emit(lambda pc, L: enc_adr(11, pc, PATCH_TABLE))
    a.label("ap_loop")
    a.raw(enc_ldr_post32(9, 11, 4))                                # w9 = va_lo32
    a.emit(lambda pc, L: enc_cbz_w(9, pc, L["ap_done"]))
    a.raw(ORR_X9_1G)                                               # x9 |= 0x100000000
    a.raw(enc_ldr_post32(10, 11, 4))                               # w10 = target u32
    a.raw(enc_str_w_uoff(10, 9, 0))                                # ATOMIC 32-bit STR W!
    a.raw(DC_CVAC_X9)
    a.raw(DSB_ISH)
    a.raw(IC_IVAU_X9)
    a.emit(lambda pc, L: enc_b(pc, L["ap_loop"]))
    a.label("ap_done")
    a.raw(DSB_ISH)
    a.raw(ISB_INSN)

    # Phase 3 — evict PATCH_TABLE lines, bump CTRL_DONE, clear CTRL_REQ, flush CTRL
    a.emit(lambda pc, L: enc_adr(11, pc, PATCH_TABLE))
    a.raw(enc_movz_w(9, PATCH_TABLE_LINES))
    a.label("ap_evict")
    a.raw(DC_CIVAC_X11)
    a.raw(enc_add_x_imm(11, 11, 0x40))
    a.raw(enc_subs_w_imm(9, 9, 1))
    a.emit(lambda pc, L: enc_bcond(COND_NE, pc, L["ap_evict"]))
    a.raw(enc_ldr_w_uoff(9, 12, 4))                                # done++
    a.raw(enc_add_w_imm(9, 9, 1))
    a.raw(enc_str_w_uoff(9, 12, 4))
    a.raw(enc_str_w_uoff(31, 12, 0))                               # req = 0
    a.raw(DC_CIVAC_X12)
    a.raw(DSB_SY)
    a.emit(lambda pc, L: enc_b(pc, FN_TRIG_STOCK))

    code_bytes, labels = a.finish()
    assert CAVE_ENTRY + len(code_bytes) <= CTRL_REQ, f"Cave 3 code overflow: {len(code_bytes)}"
    return code_bytes, labels

def build_patch_table_words(entries):
    assert len(entries) <= PATCH_TABLE_MAX
    words = []
    for i, (va, val32, desc) in enumerate(entries):
        assert (va >> 32) == 1 and (va & 3) == 0, f"Bad VA in PATCH_TABLE: {va:#x} ({desc})"
        words.append((PATCH_TABLE + i * 8,     va & 0xFFFFFFFF, f"PTBL[{i}] va={va:#x}"))
        words.append((PATCH_TABLE + i * 8 + 4, val32 & 0xFFFFFFFF, f"PTBL[{i}] val={val32:#010x} ({desc})"))
    words.append((PATCH_TABLE + len(entries) * 8, 0, "PTBL terminator"))
    return words


# =============================================================================
# Build D09P Cave (Dynamic Status GetString Hooks + Menu Tables + UTF-16LE Strings)
# =============================================================================
def build_status_strings(nb_filename, args):
    fn = validate_filename(nb_filename)
    t3, t4, s3, s4 = args.opt3_title, args.opt4_title, args.opt3_short, args.opt4_short
    return [
        [f"{t3} (AI)",      f"{fn}: Waiting.\nExit menu to load.", f"{t4} (AI)",      f"{fn}: Waiting.\nExit menu to load.", f"{s3} [AI:WAIT]",    f"{s4} [AI:WAIT]"],
        [f"{t3} [RAM OK]",  f"{fn}: IN RAM.\nCard free.",          f"{t4} [RAM OK]",  f"{fn}: IN RAM.\nCard free.",          f"{s3} [AI:RAM OK]",  f"{s4} [AI:RAM OK]"],
        [f"{t3} [CARD OK]", f"{fn}: FROM CARD.\nLoaded OK.",       f"{t4} [CARD OK]", f"{fn}: FROM CARD.\nLoaded OK.",       f"{s3} [AI:CARD OK]", f"{s4} [AI:CARD OK]"],
        [f"{t3} [NO NB]",   f"{fn}: NOT FOUND.\nStock AF active.", f"{t4} [NO NB]",   f"{fn}: NOT FOUND.\nStock AF active.", f"{s3} [AI:NO NB]",   f"{s4} [AI:NO NB]"],
    ]

def build_d09_cave(status_strings):
    assert len(status_strings) == STATUS_VARIANTS
    str_blob = bytearray()
    str_cache = {}
    str_vas = []
    for variant in status_strings:
        assert len(variant) == STR_ID_COUNT
        for s in variant:
            if s in str_cache:
                str_vas.append(str_cache[s])
            else:
                while len(str_blob) % 4 != 0:
                    str_blob += b"\x00\x00"
                sva = VA_STR_DATA_BASE + len(str_blob)
                str_blob += (s + "\x00").encode("utf-16le")
                str_cache[s] = sva
                str_vas.append(sva)

    a = AsmBuilder(D09_CODE_BASE)
    lit_load_status = a.lit64(VA_LOAD_STATUS)

    a.label("CAVE_GETSTR_CHAR")
    a.raw(enc_movz_w(1, STR_ID_BASE))
    a.raw(0x4B010002)
    a.raw(enc_cmp_w_imm(2, STR_ID_COUNT))
    a.emit(lambda pc, L: enc_bcond(COND_HS, pc, L["gc_fallback"]))
    a.emit(lambda pc, L: enc_ldr_lit_x(1, pc, L[lit_load_status]))
    a.raw(enc_ldr_w_uoff(1, 1, 0))
    a.raw(enc_cmp_w_imm(1, STATUS_VARIANTS - 1))
    a.emit(lambda pc, L: enc_bcond(COND_LS, pc, L["gc_st_ok"]))
    a.raw(enc_movz_w(1, 0))
    a.label("gc_st_ok")
    a.raw(0x0B010421)
    a.raw(0x0B010442)
    a.emit(lambda pc, L: enc_adr(1, pc, VA_STR_PTR_TBL))
    a.raw(0xF8625833)
    a.emit(lambda pc, L: enc_b(pc, 0x11FDF90FC))
    a.label("gc_fallback")
    a.raw(enc_movz_w(2, 0x27C))
    a.emit(lambda pc, L: enc_b(pc, 0x11FDF9114))

    a.label("CAVE_GETSTR_PTR")
    a.raw(enc_movz_w(1, STR_ID_BASE))
    a.raw(0x4B010002)
    a.raw(enc_cmp_w_imm(2, STR_ID_COUNT))
    a.emit(lambda pc, L: enc_bcond(COND_HS, pc, L["gp_fallback"]))
    a.emit(lambda pc, L: enc_ldr_lit_x(1, pc, L[lit_load_status]))
    a.raw(enc_ldr_w_uoff(1, 1, 0))
    a.raw(enc_cmp_w_imm(1, STATUS_VARIANTS - 1))
    a.emit(lambda pc, L: enc_bcond(COND_LS, pc, L["gp_st_ok"]))
    a.raw(enc_movz_w(1, 0))
    a.label("gp_st_ok")
    a.raw(0x0B010421)
    a.raw(0x0B010442)
    a.emit(lambda pc, L: enc_adr(1, pc, VA_STR_PTR_TBL))
    a.raw(0xF8625833)
    a.emit(lambda pc, L: enc_b(pc, 0x11FDF91C8))
    a.label("gp_fallback")
    a.raw(enc_movz_w(2, 0x2B2))
    a.emit(lambda pc, L: enc_b(pc, 0x11FDF91DC))

    code_bytes, labels = a.finish()
    assert len(code_bytes) <= (VA_MENU_TBL - D09_CODE_BASE)
    total_len = (VA_STR_DATA_BASE - D09_CAVE) + len(str_blob)
    if total_len % 4:
        total_len += 4 - (total_len % 4)
    assert total_len <= D09_CAVE_MAX

    blob = bytearray(total_len)
    blob[0 : len(code_bytes)] = code_bytes
    for i, e in enumerate([
        (0x0000,           0x10EC, 0x10ED, 0x24B5),
        (0x0001,           0x10EE, 0x10EF, 0x24B5),
        (ITEM_CUSTOM_EFB,  0x48B2, 0x48B3, 0x24B5),
        (ITEM_CUSTOM_HEAD, 0x48B4, 0x48B5, 0x24B5),
        (0xFFFF,           0x0000, 0x0000, 0x0000),
    ]):
        struct.pack_into("<HHHH", blob, (VA_MENU_TBL - D09_CAVE) + i * 8, *e)
    for i, e in enumerate([
        (0x0000,           0x45F1, 0x10FB),
        (0x0001,           0x45F2, 0x10FC),
        (ITEM_CUSTOM_EFB,  0x45F1, 0x48B6),
        (ITEM_CUSTOM_HEAD, 0x45F2, 0x48B7),
        (0xFFFF,           0x0000, 0x0000),
    ]):
        struct.pack_into("<HHH", blob, (VA_QPICK_TBL - D09_CAVE) + i * 6, *e)
    for i, sva in enumerate(str_vas):
        struct.pack_into("<Q", blob, (VA_STR_PTR_TBL - D09_CAVE) + i * 8, sva)
    blob[VA_STR_DATA_BASE - D09_CAVE : VA_STR_DATA_BASE - D09_CAVE + len(str_blob)] = str_blob
    return bytes(blob), labels, str_vas


# =============================================================================
# Complete Patch Plan (EL1 Atomic Table: 11 Hooks + 8 Menu Pointers = 19 u32s!)
# =============================================================================
def blob_to_u32_words(base_va, blob, label):
    assert len(blob) % 4 == 0
    return [(base_va + off, struct.unpack_from("<I", blob, off)[0], f"{label}+0x{off:x}")
            for off in range(0, len(blob), 4)]

def build_patch_plan(nb_filename, status_strings):
    c1_blob, c1_lbl = build_d03_cave1(nb_filename)
    c2_blob, c2_lbl = build_d03_cave2()
    c3_code, c3_lbl = build_d03_cave3_code()
    d09_blob, d09_lbl, str_vas = build_d09_cave(status_strings)

    # All 19 live hooks & pointers installed atomically on-camera by CAVE_ATOMIC!
    # Ordered: 1) GetString + Backend hooks -> 2) Menu pointers LAST (reversed on --revert!)
    atomic_hooks = [
        # 11 ARM64 code hooks
        (0x11FDF9110, 0x52804F82, enc_b(0x11FDF9110, d09_lbl["CAVE_GETSTR_CHAR"]),   "D09P GetStringChar -> CAVE_GETSTR_CHAR"),
        (0x11FDF91D8, 0x52805642, enc_b(0x11FDF91D8, d09_lbl["CAVE_GETSTR_PTR"]),    "D09P GetStringPtr  -> CAVE_GETSTR_PTR"),
        (0x11DC5BCEC, 0x39058C40, enc_b(0x11DC5BCEC, c1_lbl["STUB_SET_PARTS"]),      "D03P SetTargetParts -> STUB_SET_PARTS"),
        (0x11DD76050, 0xD2A13A40, enc_b(0x11DD76050, c2_lbl["STUB_NAND_RESET"]),     "D03P human_detect_nand -> STUB_NAND_RESET"),
        (0x11DC5B974, 0x97FFFFCF, enc_bl(0x11DC5B974, c1_lbl["STUB_GET_PARTS_WRAP"]),"D03P GetRawRecogMode bl -> STUB_GET_PARTS_WRAP"),
        (0x11DC5BB04, 0x97FFFF6B, enc_bl(0x11DC5BB04, c1_lbl["STUB_GET_PARTS_WRAP"]),"D03P ComputeRecogMode bl -> STUB_GET_PARTS_WRAP"),
        (0x11DC5BBD8, 0x17FFFFE5, enc_b(0x11DC5BBD8, c1_lbl["STUB_RECOG_MODE"]),     "D03P ComputeRecogMode b -> STUB_RECOG_MODE"),
        (0x11DC5BA18, 0x17FFFFF0, enc_b(0x11DC5BA18, c1_lbl["STUB_RAW_RECOG_MODE"]), "D03P GetRawRecogMode b -> STUB_RAW_RECOG_MODE"),
        (0x11DD75084, 0x97FFFB5F, enc_bl(0x11DD75084, c2_lbl["STUB_NPU_WRAP"]),      "D03P human_detect caller1 -> STUB_NPU_WRAP"),
        (0x11DD750E4, 0x97FFFB47, enc_bl(0x11DD750E4, c2_lbl["STUB_NPU_WRAP"]),      "D03P human_detect caller2 -> STUB_NPU_WRAP"),
        (0x11DD741AC, 0x97FFFED5, enc_bl(0x11DD741AC, c2_lbl["STUB_FILTER_PUB"]),    "D03P human_detect publish -> STUB_FILTER_PUB"),
        # 12 Menu & Quick-Picker 64-bit pointers (all hi32 == 0x00000001 unchanged -> atomic lo32!)
        # 4 D01P menu tree pointers (also auto-repatched on soft reboot by CAVE_ENTRY!)
        (0x10F9AC908, 0x0F9ACFC0, VA_PARTS_LIST & 0xFFFFFFFF, "D01P AF Detection Human submenu ptr"),
        (0x10F9BDC80, 0x0F9ACFC0, VA_PARTS_LIST & 0xFFFFFFFF, "D01P Main Menu tree Human Parts ptr #1"),
        (0x10F9BE9E0, 0x0F9ACFC0, VA_PARTS_LIST & 0xFFFFFFFF, "D01P Main Menu tree Human Parts ptr #2"),
        (0x10F9BEAC0, 0x0F9ACFC0, VA_PARTS_LIST & 0xFFFFFFFF, "D01P Main Menu tree Human Parts ptr #3"),
        # 5 D07P / D03P selectable list pointers
        (0x11D7FDCD0, 0x0F9ACFC0, VA_PARTS_LIST & 0xFFFFFFFF, "D07P QuickPicker nav list ptr"),
        (0x11D802E60, 0x0F9ACFC0, VA_PARTS_LIST & 0xFFFFFFFF, "D07P menu table list ptr"),
        (0x11D847730, 0x0F9ACFC0, VA_PARTS_LIST & 0xFFFFFFFF, "D07P Main Menu opener list ptr"),
        (0x11DEC0798, 0x0F9ACFC0, VA_PARTS_LIST & 0xFFFFFFFF, "D03P setting list ptr #1"),
        (0x11DED8930, 0x0F9ACFC0, VA_PARTS_LIST & 0xFFFFFFFF, "D03P setting list ptr #2"),
        # 3 D09P UI & Quick-Picker tables
        (0x11FEE6DC0, 0x1FFF20F0, VA_MENU_TBL   & 0xFFFFFFFF, "D09P Main Menu Human Parts tbl"),
        (0x11FE8A158, 0x201E0960, VA_QPICK_TBL  & 0xFFFFFFFF, "D09P QuickPicker cmp ptr"),
        (0x11FE95920, 0x201E0960, VA_QPICK_TBL  & 0xFFFFFFFF, "D09P QuickPicker tbl ptr"),
    ]
    assert len(atomic_hooks) <= PATCH_TABLE_MAX

    d01_persist_words = [
        (D01_PERSIST_TBL + 0x00, 0x0F9AC908, "D01P persist #0"),
        (D01_PERSIST_TBL + 0x04, 0x0F9BDC80, "D01P persist #1"),
        (D01_PERSIST_TBL + 0x08, 0x0F9BE9E0, "D01P persist #2"),
        (D01_PERSIST_TBL + 0x0C, 0x0F9BEAC0, "D01P persist #3"),
        (D01_PERSIST_TBL + 0x10, 0,          "D01P persist terminator"),
    ]

    # Flush table for EL1 DC CVAC + IC IVAU over all 3 newly written code caves!
    c1_lines  = (len(c1_blob) + 63) // 64
    c2_lines  = (len(c2_blob) + 63) // 64
    d09_lines = (len(d09_blob) + 63) // 64
    flush_words = [
        (FLUSH_TABLE + 0x00, D03_CAVE1 & 0xFFFFFFFF, "FLUSH C1 base"),
        (FLUSH_TABLE + 0x04, c1_lines,               "FLUSH C1 lines"),
        (FLUSH_TABLE + 0x08, D03_CAVE2 & 0xFFFFFFFF, "FLUSH C2 base"),
        (FLUSH_TABLE + 0x0C, c2_lines,               "FLUSH C2 lines"),
        (FLUSH_TABLE + 0x10, D09_CAVE  & 0xFFFFFFFF, "FLUSH D09 base"),
        (FLUSH_TABLE + 0x14, d09_lines,              "FLUSH D09 lines"),
        (FLUSH_TABLE + 0x18, 0,                      "FLUSH terminator"),
    ]

    cold_words = (
        blob_to_u32_words(D03_CAVE1, c1_blob, "C1")
        + blob_to_u32_words(D03_CAVE2, c2_blob, "C2")
        + blob_to_u32_words(D09_CAVE, d09_blob, "D09")
        + blob_to_u32_words(CAVE_ENTRY, c3_code, "C3_ATOMIC")
        + d01_persist_words
        + flush_words
        + [
            (CTRL_REQ,        1,                          "CTRL req=1"),
            (CTRL_DONE,       0,                          "CTRL done=0"),
            (CTRL_MAGIC,      AFAI_MAGIC_VAL,             "CTRL magic='AFA2'"),
            (CTRL_PERSIST,    1,                          "CTRL persist=1"),
            (CTRL_PARTS_LO32, VA_PARTS_LIST & 0xFFFFFFFF, "CTRL parts_lo32"),
        ]
        + build_patch_table_words([(va, t32, desc) for va, _, t32, desc in atomic_hooks])
    )

    return {
        "c1_blob": c1_blob, "c1_lbl": c1_lbl,
        "c2_blob": c2_blob, "c2_lbl": c2_lbl,
        "c3_code": c3_code, "c3_lbl": c3_lbl,
        "d09_blob": d09_blob, "d09_lbl": d09_lbl, "str_vas": str_vas,
        "atomic_hooks": atomic_hooks,
        "cold_words": cold_words,
    }


def anchor_vas():
    vas = [TRIG_VA, TRIG_VA + 2]
    for va, exp_hex, _ in ANCHORS:
        for k in range(0, len(bytes.fromhex(exp_hex)), 2):
            vas.append(va + k)
    return vas

def verify_anchors_from(vals):
    for va, exp_hex, desc in ANCHORS:
        exp = bytes.fromhex(exp_hex)
        got = b"".join(struct.pack("<H", vals[va + k]) for k in range(0, len(exp), 2))
        if got != exp:
            raise SystemExit(f"ABORT: Live anchor mismatch @ 0x{va:09x} ({desc}): got {got.hex()}, want {exp_hex}")
    print(f"  [OK] All {len(ANCHORS)} live FW v1.8 anchors verified!")



def u32_from(vals, va):
    return vals[va] | (vals[va + 2] << 16)


def default_patch_plan(nb_filename="GH7_AI.NB"):
    ns = SimpleNamespace(
        opt3_title="Eye/Face/Body",
        opt4_title="Eye/Face/Head",
        opt3_short="E/F/Body",
        opt4_short="E/F/Head",
    )
    return build_patch_plan(nb_filename, build_status_strings(nb_filename, ns))


def run_apply(cam, nb_filename="GH7_AI.NB", verify=False):
    plan = default_patch_plan(nb_filename)
    hooks = plan["atomic_hooks"]
    sentinels = [D03_CAVE1 + 0x20, D03_CAVE2, CAVE_ENTRY, CTRL_MAGIC, D09_CAVE]
    pre_vas = anchor_vas() + sentinels + [
        CTRL_REQ, CTRL_REQ + 2, CTRL_DONE, CTRL_DONE + 2, CTRL_MAGIC, CTRL_MAGIC + 2,
    ]
    for va, _, _, _ in hooks:
        pre_vas += [va, va + 2]
    cur = cam.read_u16_map(pre_vas)
    verify_anchors_from(cur)

    trig_cur = u32_from(cur, TRIG_VA)
    done_before = u32_from(cur, CTRL_DONE)
    np = ns = no = 0
    for va, o32, t32, desc in hooks:
        v = u32_from(cur, va)
        if v == t32:
            np += 1
        elif v == o32:
            ns += 1
        else:
            no += 1
            print(f"  [WARN] Unexpected @ {va:#x} ({desc}): cur={v:#010x}")
    if no > 0:
        raise RuntimeError("ABORT: Unexpected values in live DRAM (possible conflict or non-v1.8 state).")

    post_ctrl_vas = [TRIG_VA, TRIG_VA + 2, CTRL_REQ, CTRL_REQ + 2, CTRL_DONE, CTRL_DONE + 2]
    post_hook_vas = sorted({va for va, _, _, _ in hooks} | {va + 2 for va, _, _, _ in hooks})

    cur_magic = u32_from(cur, CTRL_MAGIC)
    already_armed = trig_cur == TRIG_TGT32 and cur_magic == AFAI_MAGIC_VAL
    if already_armed and np == len(hooks):
        print("Custom Human AI AF patch is already 100% applied in DRAM!")
        return 0

    if already_armed:
        tbl = [(va, t32, desc) for va, _, t32, desc in hooks if u32_from(cur, va) != t32]
        tbl_words = [(CTRL_PERSIST, 1, "persist=1")] + build_patch_table_words(tbl)
        print(f"Trigger already armed (done={done_before}). Atomically applying {len(tbl)} hooks...")
        for va, w, _ in tbl_words:
            cam.write16(va, w & 0xFFFF)
            cam.write16(va + 2, (w >> 16) & 0xFFFF)
        cam.write16(CTRL_REQ, 1)
        cam.write16(CTRL_REQ + 2, 0)
        time.sleep(0.25)
        post = cam.read_u16_map(post_ctrl_vas + (post_hook_vas if verify else []))
    else:
        hot_v1 = trig_cur == TRIG_TGT32 and cur_magic == 0x41464149
        if hot_v1:
            print("Hot-upgrading from v1 ('AFAI') -> v2 ('AFA2')...")
            cam.write16(TRIG_VA, TRIG_ORIG32 & 0xFFFF)
            time.sleep(0.1)
            trig_cur = TRIG_ORIG32
            done_before = 0
        assert trig_cur == TRIG_ORIG32, f"Unexpected trigger @ {TRIG_VA:#x}: {trig_cur:#010x}"

        all_hw = []
        for va, val32, _ in plan["cold_words"]:
            if hot_v1 and not (D03_CAVE3 <= va < D03_CAVE3 + D03_CAVE3_MAX):
                continue
            all_hw += [(va, val32 & 0xFFFF), (va + 2, (val32 >> 16) & 0xFFFF)]

        virgin = all(cur[s] == 0 for s in sentinels)
        if virgin:
            to_write = [(va, v) for va, v in all_hw if v != 0]
        elif hot_v1:
            to_write = all_hw
        else:
            existing = cam.read_u16_map([va for va, _ in all_hw])
            to_write = [(va, v) for va, v in all_hw if existing.get(va) != v]

        print(f"Step 1/2: Writing {len(to_write)} cold halfwords (ZERO live code touched)...")
        for va, v in to_write:
            cam.write16(va, v)

        if verify and to_write:
            print(f"  Verifying {len(to_write)} cold halfwords (--verify)...")
            ver = cam.read_u16_map([va for va, _ in to_write])
            bad = [(hex(va), hex(ver.get(va, -1)), hex(v)) for va, v in to_write if ver.get(va) != v]
            if bad:
                raise RuntimeError(f"Cold cave readback FAILED (camera untouched!): {bad[:5]}")

        print(f"Step 2/2: Arming 1-hw EL1 trigger @ {TRIG_VA:#x} ({TRIG_ORIG32 & 0xFFFF:#06x} -> {TRIG_TGT32 & 0xFFFF:#06x})...")
        cam.write16(TRIG_VA, TRIG_TGT32 & 0xFFFF)
        time.sleep(0.25)
        post = cam.read_u16_map(post_ctrl_vas + (post_hook_vas if verify else []))

    done_after = u32_from(post, CTRL_DONE)
    req_after = u32_from(post, CTRL_REQ)
    if req_after != 0 or done_after <= done_before:
        raise RuntimeError(f"EL1 atomic patcher did not fire! req={req_after}, done={done_after}")
    if verify:
        for va, _, t32, desc in hooks:
            got = u32_from(post, va)
            if got != t32:
                raise RuntimeError(f"EL1 VERIFY FAILED @ {va:#x} ({desc}): got {got:#010x}, want {t32:#010x}")

    print(f"SUCCESS! Custom Human AI AF active (done={done_after}, {len(hooks)} hooks installed)!")
    print(f"Options 3 & 4 are live in AF Detection -> Target Parts (Human). (Requires {nb_filename} on card root)")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Lumix DC-GH7 (FW 1.8) Custom Human AI AF Patcher (Pure Python 3)")
    ap.add_argument("--file", default="GH7_AI.NB", help="8.3 NBG filename on card root (default: GH7_AI.NB)")
    ap.add_argument("--verify", action="store_true", help="Full cold-cave readback verification")
    ap.add_argument("--fd", type=int, default=None, help="USB file descriptor (Termux termux-usb)")
    ap.add_argument("--gap", type=int, default=20, help="OP 0x75 read gap in ms (default 20)")
    ap.add_argument("--no-wide", action="store_true", help="Disable wide OP 0x75 pair reads")
    ap.add_argument("termux_fd", nargs="?", type=int, default=None, help=argparse.SUPPRESS)

    args = ap.parse_args()
    usb_fd = args.fd
    if usb_fd is None and args.termux_fd is not None and is_usb_fd(args.termux_fd):
        usb_fd = args.termux_fd

    with LumixUSB(fd=usb_fd) as link:
        cam = Cam(link)
        cam.READ_GAP_MS = args.gap
        if not args.no_wide:
            cam.detect_wide(sorted({va & ~3 for va in anchor_vas()})[:6])
        rc = run_apply(cam, nb_filename=args.file, verify=args.verify)
        print(f"[USB stats: reads={cam.stats['reads']}, writes={cam.stats['writes']}, retries={cam.stats['retries']}, wide={cam.wide}]")
        sys.exit(rc)


if __name__ == "__main__":
    main()
