#!/usr/bin/env python3
"""
Lumix DC-GH7 (FW 1.8) — Perfect Lenses (Pure Python 3, Zero-C-Binary Edition)

Works natively on macOS, Linux/Ubuntu, and Android Termux (via termux-usb).
Uses gh7_usb.py (ctypes + libusb-1.0) over a single persistent USB handle
with safe pacing, wide OP 0x75 reads, and clean replug-resume on stalls.

100% volatile DRAM only — pulling the battery restores stock FW 1.8.
"""

import argparse
import struct
import sys
import time

from .usb import Cam, LumixUSB, is_usb_fd

DRAM = 0x400000000
VA_TO_PA = 0x300000000
D07P_BASE = 0x11D674000
D03P_BASE = 0x11DA00000
D04P_BASE = 0x11F3A0000

OLY_LENS_NAMES = {
    0x1019: "12-40mm f/2.8 PRO", 0x1020: "40-150mm f/2.8 PRO", 0x1021: "14-42mm EZ",
    0x1022: "25mm f/1.8", 0x1023: "7-14mm f/2.8 PRO", 0x1024: "300mm f/4.0 IS PRO",
    0x1025: "8mm f/1.8 Fisheye PRO", 0x1026: "12-100mm f/4.0 IS PRO", 0x1027: "30mm f/3.5 Macro",
    0x1028: "25mm f/1.2 PRO", 0x1029: "17mm f/1.2 PRO", 0x1030: "45mm f/1.2 PRO",
    0x1032: "12-200mm", 0x1033: "150-400mm f/4.5 TC1.25x IS PRO", 0x1034: "12-45mm f/4.0 PRO",
    0x1035: "100-400mm IS (Mk I)", 0x1036: "8-25mm f/4.0 PRO", 0x1037: "40-150mm f/4.0 PRO",
    0x1038: "20mm f/1.4 PRO", 0x1039: "90mm f/3.5 Macro IS PRO", 0x1040: "150-600mm IS",
    0x1041: "50-200mm f/2.8 IS PRO",
}

scale_100 = 1089
keep_video_cap = False
# -----------------------------------------------------------------------------
# ARM64 Instruction Encoders (every instruction verified via Capstone!)
# -----------------------------------------------------------------------------
def enc_b(pc, target):
    delta = target - pc
    assert delta % 4 == 0 and -(1 << 27) <= delta < (1 << 27), f"b out of range: {pc:#x}->{target:#x}"
    return 0x14000000 | ((delta >> 2) & 0x03FFFFFF)

def enc_bl(pc, target):
    delta = target - pc
    assert delta % 4 == 0 and -(1 << 27) <= delta < (1 << 27), f"bl out of range: {pc:#x}->{target:#x}"
    return 0x94000000 | ((delta >> 2) & 0x03FFFFFF)

def enc_b_cond(pc, target, cond):
    delta = target - pc
    assert delta % 4 == 0 and -(1 << 20) <= delta < (1 << 20), f"b.cond out of range: {pc:#x}->{target:#x}"
    return 0x54000000 | (((delta >> 2) & 0x7FFFF) << 5) | (cond & 0xF)

def enc_cbz(pc, target, rt, nonzero=False, is64=False):
    delta = target - pc
    assert delta % 4 == 0 and -(1 << 20) <= delta < (1 << 20), f"cbz out of range: {pc:#x}->{target:#x}"
    op = (0xB5000000 if nonzero else 0xB4000000) if is64 else (0x35000000 if nonzero else 0x34000000)
    return op | (((delta >> 2) & 0x7FFFF) << 5) | (rt & 31)

def enc_adr(pc, target, rd):
    delta = target - pc
    assert -(1 << 20) <= delta < (1 << 20), f"adr out of range: {pc:#x}->{target:#x}"
    return 0x10000000 | ((delta & 3) << 29) | (((delta >> 2) & 0x7FFFF) << 5) | (rd & 31)

def enc_adrp(pc, page_target, rd):
    delta_pages = (page_target >> 12) - (pc >> 12)
    assert -(1 << 20) <= delta_pages < (1 << 20)
    return 0x90000000 | ((delta_pages & 3) << 29) | (((delta_pages >> 2) & 0x7FFFF) << 5) | (rd & 31)

def enc_ldr_lit64(pc, target, rt):
    delta = target - pc
    assert delta % 4 == 0 and -(1 << 20) <= delta < (1 << 20)
    return 0x58000000 | (((delta >> 2) & 0x7FFFF) << 5) | (rt & 31)

def enc_movz(rd, imm16, shift=0, is64=False):
    assert 0 <= imm16 <= 0xFFFF and shift in (0, 16, 32, 48)
    base = 0xD2800000 if is64 else 0x52800000
    return base | ((shift // 16) << 21) | (imm16 << 5) | (rd & 31)

def enc_add_imm(rd, rn, imm12, is64=False):
    assert 0 <= imm12 < 4096
    base = 0x91000000 if is64 else 0x11000000
    return base | (imm12 << 10) | ((rn & 31) << 5) | (rd & 31)

def enc_subs_imm32(rd, rn, imm12):
    assert 0 <= imm12 < 4096
    return 0x71000000 | (imm12 << 10) | ((rn & 31) << 5) | (rd & 31)

def enc_cmp_imm(rn, imm12, is64=False):
    assert 0 <= imm12 < 4096
    base = 0xF1000000 if is64 else 0x71000000
    return base | (imm12 << 10) | ((rn & 31) << 5) | 31

def enc_cmp_reg32(rn, rm):
    return 0x6B00001F | ((rm & 31) << 16) | ((rn & 31) << 5)

def enc_ldr_uimm(rt, rn, offset, size=4):
    scale = {1: 0, 2: 1, 4: 2, 8: 3}[size]
    assert offset % size == 0 and 0 <= (offset >> scale) < 4096
    base = {1: 0x39400000, 2: 0x79400000, 4: 0xB9400000, 8: 0xF9400000}[size]
    return base | ((offset >> scale) << 10) | ((rn & 31) << 5) | (rt & 31)

def enc_str_uimm(rt, rn, offset, size=4):
    scale = {1: 0, 2: 1, 4: 2, 8: 3}[size]
    assert offset % size == 0 and 0 <= (offset >> scale) < 4096
    base = {1: 0x39000000, 2: 0x79000000, 4: 0xB9000000, 8: 0xF9000000}[size]
    return base | ((offset >> scale) << 10) | ((rn & 31) << 5) | (rt & 31)

def enc_ldr_post32(rt, rn, imm9):
    assert -256 <= imm9 <= 255
    return 0xB8400400 | ((imm9 & 0x1FF) << 12) | ((rn & 31) << 5) | (rt & 31)

def enc_mul32(rd, rn, rm):
    return 0x1B007C00 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31)

def enc_udiv32(rd, rn, rm):
    return 0x1AC00800 | ((rm & 31) << 16) | ((rn & 31) << 5) | (rd & 31)

def enc_lsl_imm32(rd, rn, shift):
    assert 1 <= shift <= 31
    immr = (-shift) & 31
    imms = 31 - shift
    return 0x53000000 | (immr << 16) | (imms << 10) | ((rn & 31) << 5) | (rd & 31)

def enc_csel32(rd, rn, rm, cond):
    return 0x1A800000 | ((rm & 31) << 16) | ((cond & 0xF) << 12) | ((rn & 31) << 5) | (rd & 31)

def enc_br(rn):
    return 0xD61F0000 | ((rn & 31) << 5)

NOP_INSN       = 0xD503201F
RET_INSN       = 0xD65F03C0
TST_W1_0C      = 0x721E043F   # tst w1, #0xc
TST_W2_0C      = 0x721E045F   # tst w2, #0xc
TST_W3_0C      = 0x721E047F   # tst w3, #0xc
AND_W10_3      = 0x1200054A   # and w10, w10, #3
EOR_W9_W10_3   = 0x52000549   # eor w9, w10, #3
ADD_X9_0X1000  = 0x91400529   # add x9, x9, #1, lsl #12
ORR_X9_1G      = 0xB2600129   # orr x9, x9, #0x100000000
DC_CVAC_X9     = 0xD50B7A29
DC_CIVAC_X11   = 0xD50B7E2B
DC_CIVAC_X12   = 0xD50B7E2C
IC_IVAU_X9     = 0xD50B7529
DSB_ISH        = 0xD5033B9F
DSB_SY         = 0xD5033F9F
ISB_INSN       = 0xD5033FDF

# -----------------------------------------------------------------------------
# Self-Contained Cold Zero-Padded RAM Layout (0x11DDEE500..0x11DDEEB7F)
# 100% disjoint from legacy v2.1 caves (0x11DDEE080..0x11DDEE4FF) so hot-upgrade
# on top of a running camera needs ZERO battery pull!
# -----------------------------------------------------------------------------
CAVE_ENTRY        = 0x11DDEE500   # 6 insns (0x18B) — universal 1-hw trigger target!
CAVE_ATOMIC       = 0x11DDEE518   # 25 insns (0x64B) -> 0x11DDEE57C
CTRL_REQ          = 0x11DDEE5C0   # cache-line aligned (+0x00 req, +0x04 done, +0x08 magic, +0x0C sync_en)
CTRL_DONE         = 0x11DDEE5C4
CTRL_MAGIC        = 0x11DDEE5C8
CTRL_SYNC_EN      = 0x11DDEE5CC
PERF_MAGIC_VAL    = 0x50455246    # "PERF"

PATCH_TABLE       = 0x11DDEE600   # 7 cache lines (448B = 0x1C0B): up to 55 atomic hooks + 0 terminator!
PATCH_TABLE_LINES = 7
PATCH_TABLE_MAX   = (PATCH_TABLE_LINES * 64 // 8) - 1   # 55

LIT_BASE          = 0x11DDEE7C0
LIT_LENS_CTRL     = 0x11DDEE7C0   # 0x1179F84E0
LIT_DUAL_TX       = 0x11DDEE7C8   # 0x1179EE380
LIT_TX_DESC       = 0x11DDEE7D0   # 0x1179EE328
LIT_IS_STATE      = 0x11DDEE7D8   # 0x117E71AA0
LIT_DUAL_FLAG     = 0x11DDEE7E0   # 0x1179EE370
LIT_LENS_INFO     = 0x11DDEE7E8   # 0x117E6E990

CAVE_IS_SYNC_IS   = 0x11DDEE800   # 14 insns (0x38B): universal OM Sync IS auto-detector!
CAVE_TX_6009      = 0x11DDEE840   # 33 insns (0x84B): universal 0x6009 ratio translator
CAVE_DIRTY_DSP    = 0x11DDEE8D0   # 6 insns
CAVE_SYNC_3B      = 0x11DDEE8F0   # 5 insns
CAVE_DUAL_CAP     = 0x11DDEE910   # 26 insns (0x68B): Dual IS caps + hot-swap safe cleanup
CAVE_OIS_STRK     = 0x11DDEE980   # 18 insns (0x48B): dynamic focal-length optical stroke!
CAVE_RATIO_GT     = 0x11DDEE9D0   # 6 insns: hook @ 0x11DDEF348
CAVE_PAN_FLAG     = 0x11DDEE9F0   # 6 insns: hook @ 0x11DDEF3DC (panning / Mode-2 flag sync)
CAVE_UI_STATUS    = 0x11DDEEA10   # 8 insns: hook @ 0x11DAF58D4
CAVE_UI_ICON      = 0x11DDEEA38   # 6 insns: hook @ 0x11DE0AA58
CAVE_BIS_FLAG     = 0x11DDEEA58   # 8 insns: hook @ 0x11DAF33DC
CAVE_LV_MODE6     = 0x11DDEEA80   # 11 insns: hook @ 0x11DDF0320
CAVE_BIS_MODE     = 0x11DDEEAB8   # 7 insns: hook @ 0x11DAF5F88
CAVE_PANA_OIS     = 0x11DDEEAE0   # 8 insns: hook @ 0x11DAF28E8
CAVE_NONPANA      = 0x11DDEEB08   # 8 insns: hook @ 0x11DAF2928 (unlocks IS_SensorFusion!)

# Universal 1-HALFWORD HARDWARE-ATOMIC TRIGGER (runs EVERY tick for ANY lens or body cap!)
# 0x11DE142BC: bl #0x11ddf0180 (0x97FF6FB1) -> bl #0x11ddee500 (0x97FF6891)
TRIG_VA     = 0x11DE142BC
TRIG_ORIG32 = 0x97FF6FB1
TRIG_TGT32  = enc_bl(TRIG_VA, CAVE_ENTRY)
assert (TRIG_ORIG32 >> 16) == (TRIG_TGT32 >> 16), "Trigger must be 1-halfword atomic!"

# -----------------------------------------------------------------------------
# Firmware 1.8 Verification Anchors (D07P + D03P + D04P)
# -----------------------------------------------------------------------------
ANCHORS = [
    (0x11DE142BC, "b16fff97bf820771", "D03P universal frame-tick bl 0x11ddf0180 (1-hw trigger)"),
    (0x11DDF0750, "c0feff1700000090", "D03P Dual IS tail-call"),
    (0x11DE03E60, "01000090224c47f9", "D03P cmd #0x3b Dual IS TX builder"),
    (0x11DDF09A8, "213c44393f040071", "D03P dirty_flg sync-comm dispatcher"),
    (0x11DDEF450, "5f0000b963aa6e39", "D03P lens OIS stroke default zero"),
    (0x11DDEF348, "5f041e72e0010054", "D03P Dual IS ratio setter 0xc check"),
    (0x11DDEF3DC, "7f041e7280010054", "D03P Dual IS panning/mode flag 0xc check"),
    (0x11DAF58D4, "001855b91f080071", "D03P live Dual IS status bit 0x100 gate"),
    (0x11DE0AA58, "3f041e7221040054", "D03P DUAL2 EVF/LCD icon 0xc gate"),
    (0x11DAF33DC, "001855b91f080071", "D03P BIS Dual IS flag gate"),
    (0x11DDF0320, "a8020054f50b40f9", "D03P LV Dual IS mode 6 gate"),
    (0x11DAF5F88, "2011005440030034", "D03P bis_sync_mft_mode 5-axis IBIS gate"),
    (0x11DAF28E8, "001855b91f080071", "D03P is_pana_ois maker_id gate"),
    (0x11DAF2928, "001855b91f080071", "D03P is_non_pana_ois (IS_SensorFusion) gate"),
    (0x11F5BE618, "301be11d01000000", "D04P CMD_TBL[0x3b].h_async == 0x11DE11B30"),
    (0x11D9DBDD0, "0000009000f446f9", "D07P is_non_panasonic_pdaf() prologue"),
    (0x11D984DBC, "055c01941f1c0072", "D07P scan /2 caller"),
    (0x11D9D1908, "1300009060b644f9", "D07P af_pd_lens_drive mode selector"),
    (0x11D972CF8, "411855b921020035", "D07P af_cont Sigma/Oly fast-track blacklist"),
    (0x11D98923C, "001855b91f040071", "D07P af_dfd_main Sigma >60fps gate"),
    (0x11D9C05D4, "815443f9251855b9", "D07P af_main Olympus focus-step clamp"),
    (0x11DAF1F50, "001855b91f080071", "D03P slow-shutter IBIS/DualIS stroke booster gate"),
    (0x11DDEB3E0, "00000090000442f9", "D03P GetLensMaxSpeed_PerZoom() prologue"),
    (0x11DDEC118, "e0849f1701000000", "D03P IsOlympusProBlacklist() literal -> lens_ctrl"),
]

# -----------------------------------------------------------------------------
# Complete Universal Hook Table (48 hooks — ALL installed atomically on-camera!)
# ORDERING INVARIANT: retarget (0x11DDEC0D0..D4) -> vcm2x cave (0x11DDEC0D8..FC)
# -> vcm2x branch (0x11DDEB3FC), and REVERSED on --revert!
# -----------------------------------------------------------------------------
SYNC_IS_HOOKS = [
    (0x11F5BE604, 0x00000000, 0x00000001,                             "sync-is", "DATA CMD_TBL[0x3b].flag = 1"),
    (0x11F5BE610, 0x00000000, CAVE_SYNC_3B & 0xFFFFFFFF,              "sync-is", "DATA CMD_TBL[0x3b].h_sync lo32"),
    (0x11F5BE614, 0x00000000, (CAVE_SYNC_3B >> 32) & 0xFFFFFFFF,      "sync-is", "DATA CMD_TBL[0x3b].h_sync hi32"),
    (0x11DE03E60, 0x90000001, enc_b(0x11DE03E60, CAVE_TX_6009),       "sync-is", "cmd#0x3b TX -> CAVE_TX_6009"),
    (0x11DDF09A8, 0x39443C21, enc_b(0x11DDF09A8, CAVE_DIRTY_DSP),     "sync-is", "dirty_flg -> CAVE_DIRTY_DSP"),
    (0x11DDEF450, 0xB900005F, enc_b(0x11DDEF450, CAVE_OIS_STRK),      "sync-is", "dynamic focal OIS stroke -> CAVE_OIS_STRK"),
    (0x11DDEF348, 0x721E045F, enc_b(0x11DDEF348, CAVE_RATIO_GT),      "sync-is", "ratio setter -> CAVE_RATIO_GT"),
    (0x11DDEF3DC, 0x721E047F, enc_b(0x11DDEF3DC, CAVE_PAN_FLAG),      "sync-is", "panning/mode flags -> CAVE_PAN_FLAG"),
    (0x11DAF58D4, 0xB9551800, enc_b(0x11DAF58D4, CAVE_UI_STATUS),     "sync-is", "live Dual IS status -> CAVE_UI_STATUS"),
    (0x11DE0AA58, 0x721E043F, enc_b(0x11DE0AA58, CAVE_UI_ICON),       "sync-is", "DUAL2 EVF/LCD icon -> CAVE_UI_ICON"),
    (0x11DAF33DC, 0xB9551800, enc_b(0x11DAF33DC, CAVE_BIS_FLAG),      "sync-is", "BIS Dual IS flag -> CAVE_BIS_FLAG"),
    (0x11DDF0320, 0x540002A8, enc_b(0x11DDF0320, CAVE_LV_MODE6),      "sync-is", "LV Dual IS mode 6 -> CAVE_LV_MODE6"),
    (0x11DAF5F88, 0x54001120, enc_b(0x11DAF5F88, CAVE_BIS_MODE),      "sync-is", "5-axis IBIS+OIS -> CAVE_BIS_MODE"),
    (0x11DAF28E8, 0xB9551800, enc_b(0x11DAF28E8, CAVE_PANA_OIS),      "sync-is", "is_pana_ois -> CAVE_PANA_OIS"),
    (0x11DAF2928, 0xB9551800, enc_b(0x11DAF2928, CAVE_NONPANA),       "sync-is", "is_non_pana_ois (IS_SensorFusion) -> CAVE_NONPANA"),
    (0x11DDF0750, 0x17FFFEC0, enc_b(0x11DDF0750, CAVE_DUAL_CAP),      "sync-is", "DualIS caps + hot-swap cleanup -> CAVE_DUAL_CAP"),
]

AF_UNIVERSAL_HOOKS = [
    # 1. Disable 14-lens Olympus PRO start-stop busy-wait (enables mid-flight PDAF re-targeting)
    (0x11DDEC0D0, 0x90000000, 0x52800000, "af", "Retarget: adrp -> mov w0, #0 (disable 14-lens stop-and-wait)"),
    (0x11DDEC0D4, 0xF9408C01, 0xD65F03C0, "af", "Retarget: ldr  -> ret (frees 0x11DDEC0D8..FC cave)"),
    # 2. Surgical 2.00x dual-VCM unlock for 40-150 f/2.8 PRO (0x1020 bare+MC14+MC20 -> 160k/s; others stock)
    (0x11DDEC0D8, 0x52800000, 0x90000001, "af", "VCM2x: cave adrp x1, #0x11ddec000"),
    (0x11DDEC0DC, 0xB9407022, 0xF9408C21, "af", "VCM2x: cave ldr  x1, [x1, #0x118] (lens_ctrl)"),
    (0x11DDEC0E0, 0x350001A2, 0xB9407022, "af", "VCM2x: cave ldr  w2, [x1, #0x70] (maker_id)"),
    (0x11DDEC0E4, 0x7940E821, 0x350000C2, "af", "VCM2x: cave cbnz w2, #0x11ddec0fc"),
    (0x11DDEC0E8, 0x12820302, 0x7940E822, "af", "VCM2x: cave ldrh w2, [x1, #0x74] (lens_id)"),
    (0x11DDEC0EC, 0x0B020021, 0x52820403, "af", "VCM2x: cave mov  w3, #0x1020 (40-150 f/2.8 PRO)"),
    (0x11DDEC0F0, 0x12003C21, 0x6B03005F, "af", "VCM2x: cave cmp  w2, w3"),
    (0x11DDEC0F4, 0x71007C3F, 0x54000041, "af", "VCM2x: cave b.ne #0x11ddec0fc"),
    (0x11DDEC0F8, 0x540000E8, 0x531F7800, "af", "VCM2x: cave lsl  w0, w0, #1 (2.00x VCM)"),
    (0x11DDEC0FC, 0xD2800020, 0xD65F03C0, "af", "VCM2x: cave ret"),
    (0x11DDEB3FC, 0xD65F03C0, 0x14000337, "af", "VCM2x: GetLensMaxSpeed_PerZoom() -> b #0x11ddec0d8"),
    # 3. Core Olympus/Sigma/3rd-party PDAF & scan unlocks
    (0x11D984DD4, 0x54000060, 0x14000003, "af", "Step2x: skip (w19+1)>>1 scan halving"),
    (0x11D9DAEC4, 0x1A9300B3, 0x2A0503F3, "af", "Step2x: keep full 5 scan steps instead of 3"),
    (0x11D9836AC, 0xB9551801, 0x52800041, "af", "PeakAF: direct peak-jump + safe /2"),
    (0x11D9D1924, 0x54000120, NOP_INSN,   "af", "Oly25f1.2: unlock Mode 2 PDAF for 0x1028 (25mm f/1.2 PRO)"),
    (0x11D9D193C, 0x52800061, 0x52800041, "af", "Mode2: upgrade Mode 3 fallback -> Mode 2"),
    (0x11D9D25E8, 0x54000048, 0x14000002, "af", "Mode2: lift Mode 2 single-frame step clamp"),
    (0x11D9DB208, 0x52800022, 0x52800042, "af", "PDAF: continuous state #1 (1->2)"),
    (0x11D9DB430, 0x52800022, 0x52800042, "af", "PDAF: continuous state #2 (1->2)"),
    (0x11D9DB4B0, 0x52800022, 0x52800042, "af", "PDAF: continuous state #3 (1->2)"),
    (0x11D9DA468, 0x1A820002, 0x2A0003E2, "af", "PDAF: add predictive jump offset"),
    (0x11D9DBB54, 0x540004A0, 0x14000025, "af", "PDAF: direct 12ms Panasonic latency path"),
    # 4. Universal Sigma + remaining Olympus lens fast-track / >60fps / step-clamp unlocks
    (0x11D972CF0, 0x90000001, 0x52800000, "af", "FastTrack: mov w0, #0 (unlock AF-C fast track for Sigma + 7-14 PRO/14-42 EZ)"),
    (0x11D972CF4, 0xF946BC22, 0xD65F03C0, "af", "FastTrack: ret"),
    (0x11D974504, 0x54FFFC01, NOP_INSN,   "af", "FastTrack: bypass duplicate 7-lens Olympus AF-C fast-track block"),
    (0x11D9C05DC, 0x350003A5, enc_b(0x11D9C05DC, 0x11D9C0650), "af", "StepClamp: remove focus-step clamp on 7-14 PRO / 14-42 EZ"),
    (0x11D989244, 0x54FFF7C1, enc_b(0x11D989244, 0x11D98913C), "af", "Sigma>60fps: unlock >60fps AF for all Sigma lenses"),
]

AF_VIDEO_HOOKS = [
    (0x11D9D1C88, 0x941065E2, 0x14000119, "af-video", "VideoVCM: lift 4.5% Video/Movie AF speed ceiling"),
]

IBIS_HOOKS = [
    (0x11DAF1F58, 0x54FFFEA1, NOP_INSN,   "ibis", "IBIS/DualIS: unlock slow-shutter stroke booster (600->1400um + DualIS budget)"),
    (0x11DAF3C10, 0x34000A6A, NOP_INSN,   "ibis", "IBIS-NonOIS: use 70-150mm curve instead of 500-700mm fallback"),
]

ALL_CATALOG_HOOKS = SYNC_IS_HOOKS + AF_UNIVERSAL_HOOKS + AF_VIDEO_HOOKS + IBIS_HOOKS
assert len(ALL_CATALOG_HOOKS) <= PATCH_TABLE_MAX, f"Hook overflow: {len(ALL_CATALOG_HOOKS)} > {PATCH_TABLE_MAX}"

def active_hooks(sync_is=True, af=True, af_video=None, ibis=True):
    if af_video is None:
        af_video = not keep_video_cap
    hooks = []
    if sync_is:
        hooks += SYNC_IS_HOOKS
    if af:
        hooks += AF_UNIVERSAL_HOOKS
    if af_video:
        hooks += AF_VIDEO_HOOKS
    if ibis:
        hooks += IBIS_HOOKS
    return hooks

# -----------------------------------------------------------------------------
# Cold Cave Builder
# -----------------------------------------------------------------------------
def emit_call_is_sync_is(pc, fail_target, tag):
    return [
        (pc + 0x00, enc_adr(pc + 0x00, pc + 0x08, 11),           f"{tag}: adr x11, .+8"),
        (pc + 0x04, enc_b(pc + 0x04, CAVE_IS_SYNC_IS),           f"{tag}: b is_oly_sync_is"),
        (pc + 0x08, enc_cbz(pc + 0x08, fail_target, 9, True),    f"{tag}: cbnz w9, non_sync"),
    ], pc + 0x0C

def build_atomic_patcher_caves():
    w = []
    # CAVE_ENTRY @ 0x11DDEE500 (preserves x30; tail-calls stock 0x11DDF0180!)
    w += [
        (CAVE_ENTRY + 0x00, enc_adr(CAVE_ENTRY + 0x00, CTRL_REQ, 12),         "entry: adr x12, CTRL_REQ"),
        (CAVE_ENTRY + 0x04, enc_ldr_uimm(9, 12, 0, 4),                        "entry: ldr w9, [x12] (req)"),
        (CAVE_ENTRY + 0x08, enc_cbz(CAVE_ENTRY + 0x08, CAVE_ATOMIC, 9, True), "entry: cbnz w9, CAVE_ATOMIC"),
        (CAVE_ENTRY + 0x0C, DC_CIVAC_X12,                                     "entry: dc civac, x12"),
        (CAVE_ENTRY + 0x10, DSB_SY,                                           "entry: dsb sy"),
        (CAVE_ENTRY + 0x14, enc_b(CAVE_ENTRY + 0x14, 0x11DDF0180),            "entry: b 0x11ddf0180 (stock)"),
    ]
    # CAVE_ATOMIC @ 0x11DDEE518 (32-bit atomic STR W + DC CVAC + DSB ISH + IC IVAU + ISB)
    ap = CAVE_ATOMIC
    ap_loop  = ap + 0x04
    ap_done  = ap + 0x28
    ap_evict = ap + 0x38
    w += [
        (ap + 0x00, enc_adr(ap + 0x00, PATCH_TABLE, 11),             "atomic: adr x11, PATCH_TABLE"),
        (ap_loop + 0x00, enc_ldr_post32(9, 11, 4),                   "atomic: ldr w9, [x11], #4 (va_lo32)"),
        (ap_loop + 0x04, enc_cbz(ap_loop + 0x04, ap_done, 9, False), "atomic: cbz w9, .done"),
        (ap_loop + 0x08, ORR_X9_1G,                                  "atomic: orr x9, x9, #0x100000000"),
        (ap_loop + 0x0C, enc_ldr_post32(10, 11, 4),                  "atomic: ldr w10, [x11], #4 (target u32)"),
        (ap_loop + 0x10, enc_str_uimm(10, 9, 0, 4),                  "atomic: str w10, [x9] (ATOMIC 32-bit)"),
        (ap_loop + 0x14, DC_CVAC_X9,                                 "atomic: dc cvac, x9"),
        (ap_loop + 0x18, DSB_ISH,                                    "atomic: dsb ish"),
        (ap_loop + 0x1C, IC_IVAU_X9,                                 "atomic: ic ivau, x9"),
        (ap_loop + 0x20, enc_b(ap_loop + 0x20, ap_loop),             "atomic: b .loop"),
        (ap_done + 0x00, DSB_ISH,                                    "atomic: dsb ish"),
        (ap_done + 0x04, ISB_INSN,                                   "atomic: isb"),
        (ap_done + 0x08, enc_adr(ap_done + 0x08, PATCH_TABLE, 11),   "atomic: adr x11, PATCH_TABLE"),
        (ap_done + 0x0C, enc_movz(9, PATCH_TABLE_LINES),             f"atomic: mov w9, #{PATCH_TABLE_LINES}"),
        (ap_evict + 0x00, DC_CIVAC_X11,                              "atomic: dc civac, x11"),
        (ap_evict + 0x04, enc_add_imm(11, 11, 0x40, True),           "atomic: add x11, x11, #0x40"),
        (ap_evict + 0x08, enc_subs_imm32(9, 9, 1),                   "atomic: subs w9, w9, #1"),
        (ap_evict + 0x0C, enc_b_cond(ap_evict + 0x0C, ap_evict, 1),  "atomic: b.ne .evict"),
        (ap_evict + 0x10, enc_ldr_uimm(9, 12, 4, 4),                 "atomic: ldr w9, [x12, #4] (done_cnt)"),
        (ap_evict + 0x14, enc_add_imm(9, 9, 1),                      "atomic: add w9, w9, #1"),
        (ap_evict + 0x18, enc_str_uimm(9, 12, 4, 4),                 "atomic: str w9, [x12, #4]"),
        (ap_evict + 0x1C, enc_str_uimm(31, 12, 0, 4),                "atomic: str wzr, [x12] (req = 0)"),
        (ap_evict + 0x20, DC_CIVAC_X12,                              "atomic: dc civac, x12"),
        (ap_evict + 0x24, DSB_SY,                                    "atomic: dsb sy"),
        (ap_evict + 0x28, enc_b(ap_evict + 0x28, 0x11DDF0180),       "atomic: b 0x11ddf0180 (stock)"),
    ]
    assert ap_evict + 0x2C <= CTRL_REQ
    return w

def build_sync_is_caves():
    w = []
    # Literal pool (0x11DDEE7C0..0x11DDEE7EF)
    for addr, val, name in [
        (LIT_LENS_CTRL, 0x1179F84E0, "LENS_CTRL"),
        (LIT_DUAL_TX,   0x1179EE380, "DUAL_TX_BUF"),
        (LIT_TX_DESC,   0x1179EE328, "TX_DESC"),
        (LIT_IS_STATE,  0x117E71AA0, "IS_STATE"),
        (LIT_DUAL_FLAG, 0x1179EE370, "DUAL_MODE_FLAG"),
        (LIT_LENS_INFO, 0x117E6E990, "LENS_INFO"),
    ]:
        w.append((addr,     val & 0xFFFFFFFF,         f"LIT {name} lo32"))
        w.append((addr + 4, (val >> 32) & 0xFFFFFFFF, f"LIT {name} hi32"))

    # 1. CAVE_IS_SYNC_IS @ 0x11DDEE800 (14 insns; preserves x0..x8, x12..x30, NZCV!)
    #    Returns w9 == 0 iff Olympus/OM lens (maker_id==0) with has_ois!=0 AND (*[lens_info+0xb78])[2] & 3 == 3!
    no_lbl = CAVE_IS_SYNC_IS + 0x30
    w += [
        (CAVE_IS_SYNC_IS + 0x00, enc_ldr_lit64(CAVE_IS_SYNC_IS + 0x00, LIT_LENS_CTRL, 9), "syncchk: ldr x9, =LENS_CTRL"),
        (CAVE_IS_SYNC_IS + 0x04, enc_ldr_uimm(10, 9, 0x70, 4),                            "syncchk: ldr w10, [x9, #0x70] (maker_id)"),
        (CAVE_IS_SYNC_IS + 0x08, enc_cbz(CAVE_IS_SYNC_IS + 0x08, no_lbl, 10, True),       "syncchk: cbnz w10, .no"),
        (CAVE_IS_SYNC_IS + 0x0C, enc_ldr_lit64(CAVE_IS_SYNC_IS + 0x0C, LIT_LENS_INFO, 9), "syncchk: ldr x9, =LENS_INFO"),
        (CAVE_IS_SYNC_IS + 0x10, enc_ldr_uimm(10, 9, 0xbaa, 1),                           "syncchk: ldrb w10, [x9, #0xbaa] (has_ois)"),
        (CAVE_IS_SYNC_IS + 0x14, enc_cbz(CAVE_IS_SYNC_IS + 0x14, no_lbl, 10, False),      "syncchk: cbz w10, .no"),
        (CAVE_IS_SYNC_IS + 0x18, enc_ldr_uimm(9, 9, 0xb78, 8),                            "syncchk: ldr x9, [x9, #0xb78] (ois_cap_ptr)"),
        (CAVE_IS_SYNC_IS + 0x1C, enc_cbz(CAVE_IS_SYNC_IS + 0x1C, no_lbl, 9, False, True), "syncchk: cbz x9, .no (null guard)"),
        (CAVE_IS_SYNC_IS + 0x20, enc_ldr_uimm(10, 9, 2, 1),                               "syncchk: ldrb w10, [x9, #2] (bit0=OIS, bit1=SyncIS)"),
        (CAVE_IS_SYNC_IS + 0x24, AND_W10_3,                                               "syncchk: and w10, w10, #3"),
        (CAVE_IS_SYNC_IS + 0x28, EOR_W9_W10_3,                                            "syncchk: eor w9, w10, #3 (0 iff both bits set!)"),
        (CAVE_IS_SYNC_IS + 0x2C, enc_br(11),                                              "syncchk: br x11"),
        (no_lbl + 0x00,          enc_movz(9, 1),                                          "syncchk: mov w9, #1 (.no)"),
        (no_lbl + 0x04,          enc_br(11),                                              "syncchk: br x11"),
    ]
    assert no_lbl + 0x08 <= CAVE_TX_6009

    # 2. CAVE_TX_6009 @ 0x11DDEE840 (universal 0x6009 ratio translator)
    tx_non = CAVE_TX_6009 + 0x7C
    chk, p = emit_call_is_sync_is(CAVE_TX_6009, tx_non, "tx6009")
    w += chk + [
        (p + 0x00, enc_ldr_lit64(p + 0x00, LIT_DUAL_TX, 3), "tx6009: ldr x3, =DUAL_TX_BUF"),
        (p + 0x04, enc_ldr_uimm(1, 3, 0, 1),                "tx6009: ldrb w1, [x3] (ratio_200)"),
        (p + 0x08, enc_lsl_imm32(1, 1, 7),                  "tx6009: lsl w1, w1, #7 (*128)"),
        (p + 0x0C, enc_add_imm(1, 1, 100),                  "tx6009: add w1, w1, #100 (round)"),
        (p + 0x10, enc_movz(4, 200),                        "tx6009: mov w4, #200"),
        (p + 0x14, enc_udiv32(1, 1, 4),                     "tx6009: udiv w1, w1, w4"),
        (p + 0x18, enc_cmp_imm(1, 0x80),                    "tx6009: cmp w1, #0x80"),
        (p + 0x1C, enc_movz(4, 0x80),                       "tx6009: mov w4, #0x80"),
        (p + 0x20, enc_csel32(1, 1, 4, 9),                  "tx6009: csel w1, w1, w4, ls"),
        (p + 0x24, enc_movz(4, 0x0701),                     "tx6009: mov w4, #0x0701"),
        (p + 0x28, enc_str_uimm(4, 3, 2, 2),                "tx6009: strh w4, [x3, #2]"),
        (p + 0x2C, enc_str_uimm(31, 3, 4, 1),               "tx6009: strb wzr, [x3, #4]"),
        (p + 0x30, enc_str_uimm(1, 3, 5, 1),                "tx6009: strb w1, [x3, #5]"),
        (p + 0x34, enc_str_uimm(1, 3, 6, 1),                "tx6009: strb w1, [x3, #6]"),
        (p + 0x38, enc_ldr_uimm(4, 3, 7, 1),                "tx6009: ldrb w4, [x3, #7]"),
        (p + 0x3C, enc_add_imm(4, 4, 1),                    "tx6009: add w4, w4, #1"),
        (p + 0x40, enc_str_uimm(4, 3, 7, 1),                "tx6009: strb w4, [x3, #7]"),
        (p + 0x44, enc_ldr_lit64(p + 0x44, LIT_TX_DESC, 2), "tx6009: ldr x2, =TX_DESC"),
        (p + 0x48, enc_movz(1, 0x6009),                     "tx6009: mov w1, #0x6009"),
        (p + 0x4C, enc_str_uimm(1, 2, 4, 2),                "tx6009: strh w1, [x2, #4]"),
        (p + 0x50, enc_movz(1, 1),                          "tx6009: mov w1, #1"),
        (p + 0x54, enc_str_uimm(1, 2, 6, 2),                "tx6009: strh w1, [x2, #6]"),
        (p + 0x58, enc_movz(1, 5),                          "tx6009: mov w1, #5"),
        (p + 0x5C, enc_str_uimm(1, 2, 0x1a, 2),             "tx6009: strh w1, [x2, #0x1a]"),
        (p + 0x60, enc_add_imm(4, 3, 2, True),              "tx6009: add x4, x3, #2"),
        (p + 0x64, enc_str_uimm(4, 2, 0x20, 8),             "tx6009: str x4, [x2, #0x20]"),
        (p + 0x68, enc_str_uimm(0, 2, 0x30, 8),             "tx6009: str x0, [x2, #0x30]"),
        (p + 0x6C, RET_INSN,                                "tx6009: ret"),
        (tx_non + 0x00, enc_adrp(tx_non + 0x00, 0x11DE03000, 1), "tx6009: orig adrp"),
        (tx_non + 0x04, enc_b(tx_non + 0x04, 0x11DE03E64),       "tx6009: b stock"),
    ]
    assert p + 0x70 == tx_non and tx_non + 0x08 <= CAVE_DIRTY_DSP

    # 3. CAVE_DIRTY_DSP @ 0x11DDEE8D0
    dirty_non = CAVE_DIRTY_DSP + 0x10
    chk, p = emit_call_is_sync_is(CAVE_DIRTY_DSP, dirty_non, "dirty")
    w += chk + [
        (p + 0x00, enc_b(p + 0x00, 0x11DDF09D4),                     "dirty: b 0x11ddf09d4"),
        (dirty_non + 0x00, enc_ldr_uimm(1, 1, 0x10f, 1),             "dirty: orig ldrb"),
        (dirty_non + 0x04, enc_b(dirty_non + 0x04, 0x11DDF09AC),     "dirty: b stock"),
    ]
    assert dirty_non + 0x08 <= CAVE_SYNC_3B

    # 4. CAVE_SYNC_3B @ 0x11DDEE8F0
    s3b_non = CAVE_SYNC_3B + 0x10
    chk, p = emit_call_is_sync_is(CAVE_SYNC_3B, s3b_non, "sync3b")
    w += chk + [
        (p + 0x00, enc_b(p + 0x00, 0x11DE11B30),   "sync3b: b 0x11de11b30"),
        (s3b_non,  enc_b(s3b_non,  0x11DE0EFA0),   "sync3b: b stock no-op"),
    ]
    assert s3b_non + 0x04 <= CAVE_DUAL_CAP

    # 5. CAVE_DUAL_CAP @ 0x11DDEE910 (Hot-swap safe: clears 0x1602/0x1604 whenever non-SyncIS or IS OFF!)
    cap_clear = CAVE_DUAL_CAP + 0x44
    cap_done  = CAVE_DUAL_CAP + 0x58
    w += [
        (CAVE_DUAL_CAP + 0x00, enc_adr(CAVE_DUAL_CAP + 0x00, CTRL_SYNC_EN, 12),   "dualcap: adr x12, CTRL_SYNC_EN"),
        (CAVE_DUAL_CAP + 0x04, enc_ldr_uimm(10, 12, 0, 4),                        "dualcap: ldr w10, [x12] (sync_en)"),
        (CAVE_DUAL_CAP + 0x08, enc_cbz(CAVE_DUAL_CAP + 0x08, cap_clear, 10, False), "dualcap: cbz w10, clear"),
    ]
    chk, p = emit_call_is_sync_is(CAVE_DUAL_CAP + 0x0C, cap_clear, "dualcap")
    w += chk + [
        (p + 0x00, enc_ldr_lit64(p + 0x00, LIT_IS_STATE, 9),  "dualcap: ldr x9, =IS_STATE"),
        (p + 0x04, enc_ldr_uimm(10, 9, 0x1e, 1),              "dualcap: ldrb w10, [x9, #0x1e] (IS switch)"),
        (p + 0x08, enc_cbz(p + 0x08, cap_clear, 10, False),   "dualcap: cbz w10, clear"),
        (p + 0x0C, enc_ldr_lit64(p + 0x0C, LIT_DUAL_FLAG, 9), "dualcap: ldr x9, =DUAL_MODE_FLAG"),
        (p + 0x10, enc_movz(10, 1),                           "dualcap: mov w10, #1"),
        (p + 0x14, enc_str_uimm(10, 9, 0, 4),                 "dualcap: str w10, [x9] (mode6 = 1)"),
        (p + 0x18, enc_ldr_lit64(p + 0x18, LIT_LENS_INFO, 9), "dualcap: ldr x9, =LENS_INFO"),
        (p + 0x1C, ADD_X9_0X1000,                             "dualcap: add x9, x9, #0x1000"),
        (p + 0x20, enc_str_uimm(10, 9, 0x602, 1),             "dualcap: strb w10, [x9, #0x602]"),
        (p + 0x24, enc_str_uimm(10, 9, 0x604, 1),             "dualcap: strb w10, [x9, #0x604] (DUAL2)"),
        (p + 0x28, enc_b(p + 0x28, cap_done),                 "dualcap: b done"),
        # cap_clear: non-SyncIS (e.g. 100-400 Mk I hot-swap) OR IS switch OFF -> clear 1602/1604!
        (cap_clear + 0x00, enc_ldr_lit64(cap_clear + 0x00, LIT_LENS_INFO, 9), "dualcap: ldr x9, =LENS_INFO (clear)"),
        (cap_clear + 0x04, ADD_X9_0X1000,                                     "dualcap: add x9, x9, #0x1000"),
        (cap_clear + 0x08, enc_str_uimm(31, 9, 0x602, 1),                     "dualcap: strb wzr, [x9, #0x602]"),
        (cap_clear + 0x0C, enc_str_uimm(31, 9, 0x604, 1),                     "dualcap: strb wzr, [x9, #0x604]"),
        (cap_clear + 0x10, enc_b(cap_clear + 0x10, cap_done),                 "dualcap: b done"),
        (cap_done,         enc_b(cap_done, 0x11DDF0250),                      "dualcap: b 0x11ddf0250 (tail-call)"),
    ]
    assert p + 0x2C == cap_clear and cap_clear + 0x14 == cap_done and cap_done + 0x04 <= CAVE_OIS_STRK

    # 6. CAVE_OIS_STRK @ 0x11DDEE980 (Dynamic live focal-length optical OIS stroke!)
    #    x19 == lens_info (0x117E6E990), x2 == out_ois_stroke.
    #    stroke_um = clamp((*(u16*)(x19 + 0x14ac) * scale_100) / 100, 120, 12000)
    strk_non = CAVE_OIS_STRK + 0x48
    chk, p = emit_call_is_sync_is(CAVE_OIS_STRK, strk_non, "stroke")
    have_fl = p + 0x0C
    w += chk + [
        (p + 0x00, enc_ldr_uimm(9, 19, 0x14ac, 2),          "stroke: ldrh w9, [x19, #0x14ac] (live f_mm w/ TC!)"),
        (p + 0x04, enc_cbz(p + 0x04, have_fl, 9, True),     "stroke: cbnz w9, .have_fl"),
        (p + 0x08, enc_movz(9, 50),                         "stroke: mov w9, #50 (fallback 50mm)"),
        (have_fl + 0x00, enc_movz(10, scale_100),           f"stroke: mov w10, #{scale_100} ({scale_100/100:.2f} um/mm)"),
        (have_fl + 0x04, enc_mul32(9, 9, 10),               "stroke: mul w9, w9, w10"),
        (have_fl + 0x08, enc_movz(10, 100),                 "stroke: mov w10, #100"),
        (have_fl + 0x0C, enc_udiv32(9, 9, 10),              "stroke: udiv w9, w9, w10"),
        (have_fl + 0x10, enc_cmp_imm(9, 120),               "stroke: cmp w9, #120"),
        (have_fl + 0x14, enc_movz(10, 120),                 "stroke: mov w10, #120 (min clamp)"),
        (have_fl + 0x18, enc_csel32(9, 9, 10, 2),           "stroke: csel w9, w9, w10, hs"),
        (have_fl + 0x1C, enc_movz(10, 12000),               "stroke: mov w10, #12000 (max clamp)"),
        (have_fl + 0x20, enc_cmp_reg32(9, 10),              "stroke: cmp w9, w10"),
        (have_fl + 0x24, enc_csel32(9, 9, 10, 9),           "stroke: csel w9, w9, w10, ls"),
        (have_fl + 0x28, enc_str_uimm(9, 2, 0, 4),          "stroke: str w9, [x2] (*out_ois_stroke)"),
        (have_fl + 0x2C, enc_b(have_fl + 0x2C, 0x11DDEF460),"stroke: b 0x11ddef460 (return)"),
        (strk_non + 0x00, enc_str_uimm(31, 2, 0, 4),        "stroke: orig str wzr, [x2]"),
        (strk_non + 0x04, enc_b(strk_non + 0x04, 0x11DDEF454), "stroke: b stock"),
    ]
    assert have_fl + 0x30 == strk_non and strk_non + 0x08 <= CAVE_RATIO_GT

    # 7. CAVE_RATIO_GT @ 0x11DDEE9D0 (Hook @ 0x11DDEF348)
    w += [
        (CAVE_RATIO_GT + 0x00, TST_W2_0C,                                        "ratio: orig tst w2, #0xc"),
        (CAVE_RATIO_GT + 0x04, enc_b_cond(CAVE_RATIO_GT + 0x04, 0x11DDEF350, 1), "ratio: b.ne 0x11ddef350 (Pana)"),
    ]
    chk, p = emit_call_is_sync_is(CAVE_RATIO_GT + 0x08, 0x11DDEF388, "ratio")
    w += chk + [(p + 0x00, enc_b(p + 0x00, 0x11DDEF350), "ratio: b 0x11ddef350 (SyncIS)")]
    assert p + 0x04 <= CAVE_PAN_FLAG

    # 8. CAVE_PAN_FLAG @ 0x11DDEE9F0 (Hook @ 0x11DDEF3DC: panning / Mode-2 flag setter)
    w += [
        (CAVE_PAN_FLAG + 0x00, TST_W3_0C,                                        "pan: orig tst w3, #0xc"),
        (CAVE_PAN_FLAG + 0x04, enc_b_cond(CAVE_PAN_FLAG + 0x04, 0x11DDEF3E4, 1), "pan: b.ne 0x11ddef3e4 (Pana)"),
    ]
    chk, p = emit_call_is_sync_is(CAVE_PAN_FLAG + 0x08, 0x11DDEF410, "pan")
    w += chk + [(p + 0x00, enc_b(p + 0x00, 0x11DDEF3E4), "pan: b 0x11ddef3e4 (SyncIS)")]
    assert p + 0x04 <= CAVE_UI_STATUS

    # 9. CAVE_UI_STATUS @ 0x11DDEEA10 (Hook @ 0x11DAF58D4)
    ui_ok, ui_no = CAVE_UI_STATUS + 0x18, CAVE_UI_STATUS + 0x1C
    w += [
        (CAVE_UI_STATUS + 0x00, enc_ldr_uimm(0, 0, 0x1518, 4),             "uists: orig ldr"),
        (CAVE_UI_STATUS + 0x04, enc_cmp_imm(0, 2),                         "uists: cmp w0, #2"),
        (CAVE_UI_STATUS + 0x08, enc_b_cond(CAVE_UI_STATUS + 0x08, ui_ok, 0), "uists: b.eq ui_ok"),
    ]
    chk, p = emit_call_is_sync_is(CAVE_UI_STATUS + 0x0C, ui_no, "uists")
    w += chk + [
        (ui_ok, enc_b(ui_ok, 0x11DAF58E0), "uists: b Dual IS bit 0x100"),
        (ui_no, enc_b(ui_no, 0x11DAF58B0), "uists: b stock"),
    ]
    assert p == ui_ok and ui_no + 0x04 <= CAVE_UI_ICON

    # 10. CAVE_UI_ICON @ 0x11DDEEA38 (Hook @ 0x11DE0AA58)
    w += [
        (CAVE_UI_ICON + 0x00, TST_W1_0C,                                       "icon: orig tst w1, #0xc"),
        (CAVE_UI_ICON + 0x04, enc_b_cond(CAVE_UI_ICON + 0x04, 0x11DE0AAE0, 1), "icon: b.ne 0x11de0aae0"),
    ]
    chk, p = emit_call_is_sync_is(CAVE_UI_ICON + 0x08, 0x11DE0AA60, "icon")
    w += chk + [(p + 0x00, enc_b(p + 0x00, 0x11DE0AAE0), "icon: b 0x11de0aae0 (DUAL2)")]
    assert p + 0x04 <= CAVE_BIS_FLAG

    # 11. CAVE_BIS_FLAG @ 0x11DDEEA58 (Hook @ 0x11DAF33DC)
    bis_done = CAVE_BIS_FLAG + 0x1C
    w += [
        (CAVE_BIS_FLAG + 0x00, enc_ldr_uimm(0, 0, 0x1518, 4),                "bisf: orig ldr"),
        (CAVE_BIS_FLAG + 0x04, enc_cmp_imm(0, 2),                            "bisf: cmp w0, #2"),
        (CAVE_BIS_FLAG + 0x08, enc_b_cond(CAVE_BIS_FLAG + 0x08, bis_done, 0), "bisf: b.eq done"),
    ]
    chk, p = emit_call_is_sync_is(CAVE_BIS_FLAG + 0x0C, bis_done, "bisf")
    w += chk + [
        (p + 0x00, enc_movz(0, 2),               "bisf: mov w0, #2"),
        (bis_done, enc_b(bis_done, 0x11DAF33E0), "bisf: b 0x11daf33e0"),
    ]
    assert p + 0x04 == bis_done and bis_done + 0x04 <= CAVE_LV_MODE6

    # 12. CAVE_LV_MODE6 @ 0x11DDEEA80 (Hook @ 0x11DDF0320)
    lv_skip, lv_go = CAVE_LV_MODE6 + 0x20, CAVE_LV_MODE6 + 0x24
    w += [(CAVE_LV_MODE6 + 0x00, enc_b_cond(CAVE_LV_MODE6 + 0x00, lv_go, 9), "lv6: b.ls lv_go")]
    chk, p = emit_call_is_sync_is(CAVE_LV_MODE6 + 0x04, lv_skip, "lv6")
    w += chk + [
        (p + 0x00, enc_ldr_lit64(p + 0x00, LIT_IS_STATE, 9), "lv6: ldr x9, =IS_STATE"),
        (p + 0x04, enc_ldr_uimm(10, 9, 0x1e, 1),             "lv6: ldrb w10, [x9, #0x1e]"),
        (p + 0x08, enc_cbz(p + 0x08, lv_skip, 10, False),    "lv6: cbz w10, lv_skip"),
        (p + 0x0C, enc_b(p + 0x0C, lv_go),                   "lv6: b lv_go"),
        (lv_skip,  enc_b(lv_skip, 0x11DDF0374),              "lv6: b stock"),
        (lv_go,    enc_b(lv_go,   0x11DDF0324),              "lv6: b mode6"),
    ]
    assert p + 0x10 == lv_skip and lv_go + 0x04 <= CAVE_BIS_MODE

    # 13. CAVE_BIS_MODE @ 0x11DDEEAB8 (Hook @ 0x11DAF5F88)
    bm_non, bm_ne = CAVE_BIS_MODE + 0x14, CAVE_BIS_MODE + 0x18
    w += [(CAVE_BIS_MODE + 0x00, enc_b_cond(CAVE_BIS_MODE + 0x00, bm_ne, 1), "bism: b.ne bm_ne")]
    chk, p = emit_call_is_sync_is(CAVE_BIS_MODE + 0x04, bm_non, "bism")
    w += chk + [
        (p + 0x00, enc_b(p + 0x00, 0x11DAF61E4), "bism: b 5-axis IBIS+OIS"),
        (bm_non,   enc_b(bm_non,   0x11DAF61AC), "bism: b stock OIS only"),
        (bm_ne,    enc_b(bm_ne,    0x11DAF5F8C), "bism: b stock fallthrough"),
    ]
    assert p + 0x04 == bm_non and bm_ne + 0x04 <= CAVE_PANA_OIS

    # 14. CAVE_PANA_OIS @ 0x11DDEEAE0 (Hook @ 0x11DAF28E8)
    po_done = CAVE_PANA_OIS + 0x1C
    w += [
        (CAVE_PANA_OIS + 0x00, enc_ldr_uimm(0, 0, 0x1518, 4),                "panaois: orig ldr"),
        (CAVE_PANA_OIS + 0x04, enc_cmp_imm(0, 2),                            "panaois: cmp w0, #2"),
        (CAVE_PANA_OIS + 0x08, enc_b_cond(CAVE_PANA_OIS + 0x08, po_done, 0), "panaois: b.eq done"),
    ]
    chk, p = emit_call_is_sync_is(CAVE_PANA_OIS + 0x0C, po_done, "panaois")
    w += chk + [
        (p + 0x00, enc_movz(0, 2),               "panaois: mov w0, #2"),
        (po_done,  enc_b(po_done, 0x11DAF28EC),  "panaois: b 0x11daf28ec"),
    ]
    assert p + 0x04 == po_done and po_done + 0x04 <= CAVE_NONPANA

    # 15. CAVE_NONPANA @ 0x11DDEEB08 (Hook @ 0x11DAF2928 -> unlocks IS_SensorFusion!)
    np_done = CAVE_NONPANA + 0x1C
    w += [
        (CAVE_NONPANA + 0x00, enc_ldr_uimm(0, 0, 0x1518, 4),                 "nonpana: orig ldr"),
        (CAVE_NONPANA + 0x04, enc_cmp_imm(0, 2),                             "nonpana: cmp w0, #2"),
        (CAVE_NONPANA + 0x08, enc_b_cond(CAVE_NONPANA + 0x08, np_done, 0),   "nonpana: b.eq done"),
    ]
    chk, p = emit_call_is_sync_is(CAVE_NONPANA + 0x0C, np_done, "nonpana")
    w += chk + [
        (p + 0x00, enc_movz(0, 2),               "nonpana: mov w0, #2"),
        (np_done,  enc_b(np_done, 0x11DAF292C),  "nonpana: b 0x11daf292c"),
    ]
    assert p + 0x04 == np_done
    return w

def build_patch_table_words(entries):
    assert len(entries) <= PATCH_TABLE_MAX, f"PATCH_TABLE overflow: {len(entries)} > {PATCH_TABLE_MAX}"
    w = []
    pt = PATCH_TABLE
    for hva, val32, desc in entries:
        assert (hva >> 32) == 1, f"Hook VA upper32 != 1: {hva:#x}"
        w.append((pt,     hva & 0xFFFFFFFF, f"TBL va: {hva:#x} ({desc})"))
        w.append((pt + 4, val32,            f"TBL val: {val32:#010x}"))
        pt += 8
    w.append((pt, 0, "TBL terminator (0)"))
    return w


def u32_from(vals, va):
    return vals[va] | (vals[va + 2] << 16)


def anchor_vas():
    vas = []
    for va, exp_hex, _ in ANCHORS:
        for k in range(0, len(bytes.fromhex(exp_hex)), 2):
            vas.append(va + k)
    return vas


def verify_anchors_from(vals):
    ok = True
    for va, exp_hex, label in ANCHORS:
        exp = bytes.fromhex(exp_hex)
        got = b"".join(struct.pack("<H", vals[va + k]) for k in range(0, len(exp), 2)).hex()
        m = (got == exp_hex) or (got[8:] == exp_hex[8:])
        ok = ok and m
        if not m:
            print(f"  [FAIL] ANCHOR {va:#x} ({label}): got={got} exp={exp_hex}")
    if not ok:
        raise RuntimeError("Live firmware anchor mismatch — aborting (not FW 1.8?)")
    print(f"  [OK] All {len(ANCHORS)} live FW 1.8 anchors verified (D07P + D03P + D04P)!")


def run_apply(cam, verify=False, sync_is=True, af=True, af_video=None, ibis=True):
    active = active_hooks(sync_is=sync_is, af=af, af_video=af_video, ibis=ibis)
    if not active:
        print("No lens hooks selected.")
        return 1
    sentinels = [CAVE_ENTRY, CAVE_ATOMIC, CTRL_MAGIC, LIT_BASE, CAVE_IS_SYNC_IS, CAVE_DUAL_CAP]
    pre_vas = anchor_vas() + sentinels + [
        0x1179F84E0 + 0x70, 0x1179F84E0 + 0x72, 0x1179F84E0 + 0x74,
        0x117E6E990 + 0x14AC,
        CAVE_OIS_STRK + 0x18, CAVE_OIS_STRK + 0x1A,
        CTRL_REQ, CTRL_REQ + 2, CTRL_DONE, CTRL_DONE + 2,
        CTRL_MAGIC, CTRL_MAGIC + 2, CTRL_SYNC_EN, CTRL_SYNC_EN + 2,
    ]
    for hva, _, _, _, _ in active:
        pre_vas += [hva, hva + 2]
    cur = cam.read_u16_map(pre_vas)
    verify_anchors_from(cur)

    maker_id = u32_from(cur, 0x1179F84E0 + 0x70)
    lens_id = cur[0x1179F84E0 + 0x74]
    f_mm = cur[0x117E6E990 + 0x14AC]
    trig_cur = u32_from(cur, TRIG_VA)
    done_before = u32_from(cur, CTRL_DONE)
    print(f"Mounted lens: maker_id={maker_id}, lens_id={lens_id:#06x}, f={f_mm}mm | Installing Perfect Lenses ({len(active)} hooks, scale={scale_100/100:.2f} um/mm)")

    already_armed = trig_cur == TRIG_TGT32 and u32_from(cur, CTRL_MAGIC) == PERF_MAGIC_VAL

    for hva, o32, t32, grp, desc in active:
        v = u32_from(cur, hva)
        if v not in (o32, t32):
            if grp == "sync-is" and ((v >> 26) == 0x05 or hva in (0x11F5BE610, 0x11F5BE614)):
                continue
            raise RuntimeError(f"Unexpected opcode at {hva:#x} ({desc}): cur={v:#010x} (orig={o32:#010x}, tgt={t32:#010x})")

    tbl_entries = [(hva, t32, desc) for hva, o32, t32, grp, desc in active if u32_from(cur, hva) != t32]
    if already_armed:
        tbl_entries.append((CAVE_OIS_STRK + 0x18, enc_movz(10, scale_100), f"SyncIS: scale={scale_100}"))

    post_ctrl_vas = [TRIG_VA, TRIG_VA + 2, CTRL_REQ, CTRL_REQ + 2, CTRL_DONE, CTRL_DONE + 2]
    post_hook_vas = sorted({hva for hva, _, _, _, _ in active} | {hva + 2 for hva, _, _, _, _ in active})

    if already_armed:
        if len(tbl_entries) == 1 and u32_from(cur, CAVE_OIS_STRK + 0x18) == enc_movz(10, scale_100):
            print("Perfect Lenses is already 100% applied in DRAM!")
            return 0
        print(f"Perfect Lenses already armed (done={done_before}). Atomically updating {len(tbl_entries)} entries...")
        tbl_words = [(CTRL_SYNC_EN, 1, "sync_en=1")] + build_patch_table_words(tbl_entries)
        for va, val32, _ in tbl_words:
            cam.write16(va, val32 & 0xFFFF)
            cam.write16(va + 2, (val32 >> 16) & 0xFFFF)
        cam.write16(CTRL_REQ, 1)
        cam.write16(CTRL_REQ + 2, 0)
        time.sleep(0.25)
        post = cam.read_u16_map(post_ctrl_vas + (post_hook_vas if verify else []))
    else:
        assert trig_cur == TRIG_ORIG32, f"Unexpected trigger opcode @ {TRIG_VA:#x}: {trig_cur:#010x}"
        cold_words = (
            build_atomic_patcher_caves()
            + build_sync_is_caves()
            + [
                (CTRL_REQ, 1, "CTRL req=1"),
                (CTRL_DONE, 0, "CTRL done=0"),
                (CTRL_MAGIC, PERF_MAGIC_VAL, "CTRL magic='PERF'"),
                (CTRL_SYNC_EN, 1, "CTRL sync_en=1"),
            ]
            + build_patch_table_words(tbl_entries)
        )
        all_hw = []
        for va, val32, _ in cold_words:
            all_hw += [(va, val32 & 0xFFFF), (va + 2, (val32 >> 16) & 0xFFFF)]
        virgin = all(cur[s] == 0 for s in sentinels)
        if virgin:
            to_write = [(va, v) for va, v in all_hw if v != 0]
        else:
            existing = cam.read_u16_map([va for va, _ in all_hw])
            to_write = [(va, v) for va, v in all_hw if existing.get(va) != v]

        print(f"Step 1/2: Writing {len(to_write)} cold halfwords (ZERO live code touched)...")
        for va, v in to_write:
            cam.write16(va, v)

        if verify and to_write:
            print(f"  Verifying {len(to_write)} cold halfwords (--verify)...")
            ver = cam.read_u16_map([va for va, _ in to_write])
            bad = [(hex(va), hex(ver.get(va, -1)), hex(val16)) for va, val16 in to_write if ver.get(va) != val16]
            if bad:
                raise RuntimeError(f"Cold cave readback FAILED (camera untouched!): {bad[:5]}")

        print(f"Step 2/2: Flipping 16-bit atomic trigger @ {TRIG_VA:#x} ({TRIG_ORIG32&0xFFFF:#06x} -> {TRIG_TGT32&0xFFFF:#06x})...")
        cam.write16(TRIG_VA, TRIG_TGT32 & 0xFFFF)
        time.sleep(0.25)
        post = cam.read_u16_map(post_ctrl_vas + (post_hook_vas if verify else []))

    preq = u32_from(post, CTRL_REQ)
    pcnt = u32_from(post, CTRL_DONE)
    print(f"\nOn-camera ARM64 EL1 atomic patcher: req={preq} (expect 0), done={pcnt} (was {done_before})")
    if preq != 0:
        print(f"ERROR: Atomic install incomplete (req={preq})")
        return 1
    if verify:
        bad_hooks = [(hex(hva), hex(u32_from(post, hva)), hex(t32), desc) for hva, _, t32, _, desc in active if u32_from(post, hva) != t32]
        if bad_hooks:
            print(f"ERROR: Hook verification mismatch ({len(bad_hooks)}):")
            for b in bad_hooks[:6]:
                print("  ", b)
            return 1

    print(f"SUCCESS! {len(active)}/{len(active)} Perfect Lenses hooks atomically installed + I-cache flushed!")
    print("Unplug USB and shoot with ANY lens!")
    return 0


def main():
    global scale_100, keep_video_cap

    ap = argparse.ArgumentParser(description="Lumix DC-GH7 (FW 1.8) Perfect Lenses Patcher (Pure Python 3)")
    ap.add_argument("--scale", type=int, default=1089, help="OIS scale 400..2500 (0.01 um/mm, default 1089)")
    ap.add_argument("--keep-video-cap", action="store_true", help="Keep stock video AF VCM cap")
    ap.add_argument("--verify", action="store_true", help="Full cold-cave readback verification")
    ap.add_argument("--fd", type=int, default=None, help="USB file descriptor (Termux termux-usb)")
    ap.add_argument("--gap", type=int, default=20, help="OP 0x75 read gap in ms (default 20)")
    ap.add_argument("--no-wide", action="store_true", help="Disable wide OP 0x75 pair reads")
    ap.add_argument("termux_fd", nargs="?", type=int, default=None, help=argparse.SUPPRESS)

    args = ap.parse_args()
    if not (400 <= args.scale <= 2500):
        ap.error(f"--scale must be 400..2500, got {args.scale}")
    scale_100 = args.scale
    keep_video_cap = args.keep_video_cap

    usb_fd = args.fd
    if usb_fd is None and args.termux_fd is not None and is_usb_fd(args.termux_fd):
        usb_fd = args.termux_fd

    with LumixUSB(fd=usb_fd) as link:
        cam = Cam(link)
        cam.READ_GAP_MS = args.gap
        if not args.no_wide:
            cam.detect_wide(sorted({va & ~3 for va in anchor_vas()})[:6])

        rc = run_apply(cam, verify=args.verify)
        print(f"[USB stats: reads={cam.stats['reads']}, writes={cam.stats['writes']}, retries={cam.stats['retries']}, wide={cam.wide}]")
        sys.exit(rc)


if __name__ == "__main__":
    main()
