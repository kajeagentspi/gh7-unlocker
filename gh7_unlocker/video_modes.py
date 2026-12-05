#!/usr/bin/env python3
"""
Lumix DC-GH7 (FW 1.8) — 5.1K 3:2 & 5.4K 16:9 Native Video Modes

Pure Python 3 module using gh7_unlocker.usb.Cam over a single USB handle.
100% volatile DRAM only — pulling the battery restores stock FW 1.8.
"""

import argparse
import struct
import sys
import time

from .usb import Cam, LumixUSB, is_usb_fd

DRAM = 0x400000000
VA_TO_PA = 0x300000000
# 10 verified standalone hidden MOV QID slots (6 native 3:2 + 4 native 16:9; zero sub_11DCB0AC0 changes!)
MODE_SPECS = [
    # --- 5.1K 3:2 (5088x3392) — native aspect 0x200 slots 0x0138..0x013d ---
    dict(key="5k1-59p", group="5k1", label="5.1K 3:2 59.94p", freq_name="NTSC 59.94Hz", freq=0, qid=0x0138, d01p_va=0x10FA0B588,
         stock=(10, 3, 200, 2, 1104), target=(10, 7, 300, 1, 1271),
         str_va=0x12011BCA0, str_old="5952x3968(3:2),29.97p", str_new="5088x3392(3:2),59.94p",
         short_va=0x1200C21C0, short_old="5952x3968", short_new="5088x3392",
         needs_drv9=True,  ui_ref_qid=0x0152, ui_stk_qid=0x0156, ui_patch_br=True),
    dict(key="5k1-29p", group="5k1", label="5.1K 3:2 29.97p", freq_name="NTSC 59.94Hz", freq=0, qid=0x013D, d01p_va=0x10FA0B648,
         stock=(11, 3, 200, 2,  701), target=(10, 3, 200, 1, 1274),
         str_va=0x1200C2740, str_old="5376x3584(3:2),29.97p", str_new="5088x3392(3:2),29.97p",
         short_va=0x1200C21E0, short_old="5376x3584", short_new="5088x3392",
         needs_drv9=False, ui_ref_qid=None,   ui_stk_qid=None,   ui_patch_br=False),
    dict(key="5k1-23p", group="5k1", label="5.1K 3:2 23.98p", freq_name="NTSC 59.94Hz", freq=0, qid=0x013A, d01p_va=0x10FA0B5E8,
         stock=(10, 0, 200, 2,  699), target=(10, 0, 200, 1, 1275),
         str_va=0x1200C2710, str_old="5952x3968(3:2),23.98p", str_new="5088x3392(3:2),23.98p",
         short_va=0x1200C21C0, short_old="5952x3968", short_new="5088x3392",
         needs_drv9=False, ui_ref_qid=None,   ui_stk_qid=None,   ui_patch_br=False),
    dict(key="5k1-50p", group="5k1", label="5.1K 3:2 50.00p", freq_name="PAL  50.00Hz", freq=1, qid=0x0139, d01p_va=0x10FA0B5B8,
         stock=(10, 2, 200, 2, 1104), target=(10, 6, 300, 1, 1271),
         str_va=0x12011BE50, str_old="5952x3968(3:2),25.00p", str_new="5088x3392(3:2),50.00p",
         short_va=0x1200C21C0, short_old="5952x3968", short_new="5088x3392",
         needs_drv9=True,  ui_ref_qid=0x0155, ui_stk_qid=0x0159, ui_patch_br=True),
    dict(key="5k1-25p", group="5k1", label="5.1K 3:2 25.00p", freq_name="PAL  50.00Hz", freq=1, qid=0x013C, d01p_va=0x10FA0B678,
         stock=(11, 2, 200, 2,  701), target=(10, 2, 200, 1, 1274),
         str_va=0x1200C29E0, str_old="5376x3584(3:2),25.00p", str_new="5088x3392(3:2),25.00p",
         short_va=0x1200C21E0, short_old="5376x3584", short_new="5088x3392",
         needs_drv9=False, ui_ref_qid=None,   ui_stk_qid=None,   ui_patch_br=False),
    dict(key="5k1-24p", group="5k1", label="5.1K 3:2 24.00p", freq_name="Cine 24.00Hz", freq=2, qid=0x013B, d01p_va=0x10FA0B618,
         stock=(10, 1, 200, 2,  700), target=(10, 1, 200, 1, 1276),
         str_va=0x1200C2B30, str_old="5952x3968(3:2),24.00p", str_new="5088x3392(3:2),24.00p",
         short_va=0x1200C21C0, short_old="5952x3968", short_new="5088x3392",
         needs_drv9=False, ui_ref_qid=None,   ui_stk_qid=None,   ui_patch_br=False),

    # --- 5.4K 16:9 (5376x3024, native YouTube 16:9, ZERO sensor mod!) — native aspect 0x300 slots 0x013e..0x0141 ---
    dict(key="5k4-59p", group="5k4", label="5.4K 16:9 59.94p", freq_name="NTSC 59.94Hz", freq=0, qid=0x0141, d01p_va=0x10FA0B708,
         stock=(10, 3, 200, 2,  702), target=(10, 7, 300, 1,  782),
         str_va=0x1200C2770, str_old="5888x3312(16:9),29.97p", str_new="5376x3024(16:9),59.94p",
         short_va=0x1200C2200, short_old="5888x3312", short_new="5376x3024",
         needs_drv9=False, ui_ref_qid=0x0152, ui_stk_qid=0x0156, ui_patch_br=True),
    dict(key="5k4-23p", group="5k4", label="5.4K 16:9 23.98p", freq_name="NTSC 59.94Hz", freq=0, qid=0x013E, d01p_va=0x10FA0B6A8,
         stock=(10, 0, 200, 2,  703), target=(10, 0, 200, 1,  786),
         str_va=0x1200C27A0, str_old="5888x3312(16:9),23.98p", str_new="5376x3024(16:9),23.98p",
         short_va=0x1200C2200, short_old="5888x3312", short_new="5376x3024",
         needs_drv9=False, ui_ref_qid=None,   ui_stk_qid=None,   ui_patch_br=False),
    dict(key="5k4-50p", group="5k4", label="5.4K 16:9 50.00p", freq_name="PAL  50.00Hz", freq=1, qid=0x0140, d01p_va=0x10FA0B738,
         stock=(10, 2, 200, 2,  702), target=(10, 6, 300, 1,  782),
         str_va=0x1200C2A10, str_old="5888x3312(16:9),25.00p", str_new="5376x3024(16:9),50.00p",
         short_va=0x1200C2200, short_old="5888x3312", short_new="5376x3024",
         needs_drv9=False, ui_ref_qid=0x0155, ui_stk_qid=0x0159, ui_patch_br=True),
    dict(key="5k4-24p", group="5k4", label="5.4K 16:9 24.00p", freq_name="Cine 24.00Hz", freq=2, qid=0x013F, d01p_va=0x10FA0B6D8,
         stock=(10, 1, 200, 2,  704), target=(10, 1, 200, 1,  787),
         str_va=0x1200C2B60, str_old="5888x3312(16:9),24.00p", str_new="5376x3024(16:9),24.00p",
         short_va=0x1200C2200, short_old="5888x3312", short_new="5376x3024",
         needs_drv9=False, ui_ref_qid=None,   ui_stk_qid=None,   ui_patch_br=False),
]
SPEC_BY_KEY = {m["key"]: m for m in MODE_SPECS}
KEYS_5K1 = [m["key"] for m in MODE_SPECS if m["group"] == "5k1"]
KEYS_5K4 = [m["key"] for m in MODE_SPECS if m["group"] == "5k4"]

HELP_TEXT = """Usage:
  python3 -m gh7_unlocker.video_modes [ACTION] [OPTIONS]

Actions (default: --dry-run):
  --menu            Interactive terminal menu to toggle modes & run checks/apply/revert
  --offline-check   Verify selected patches against local FW 1.8 binaries (no camera needed)
  --dry-run         Verify live camera DRAM signatures without writing
  --apply           Apply selected volatile DRAM patches (survives soft reboot until battery pull)
  --revert          Restore stock FW 1.8 values for selected options

5.1K 3:2 (5088x3392) Options (default: --5k1-59p only):
  --5k1-59p         59.94p (NTSC 59.94Hz, 300Mbps, QID 0x0138)  [default ON]
  --no-5k1-59p      Disable default 5.1K 59.94p
  --5k1-29p         29.97p (NTSC 59.94Hz, 200Mbps, QID 0x013d)
  --5k1-23p         23.98p (NTSC 59.94Hz, 200Mbps, QID 0x013a)
  --5k1-50p         50.00p (PAL  50.00Hz, 300Mbps, QID 0x0139)
  --5k1-25p         25.00p (PAL  50.00Hz, 200Mbps, QID 0x013c)
  --5k1-24p         24.00p (Cine 24.00Hz, 200Mbps, QID 0x013b)

5.4K 16:9 (5376x3024, YouTube 16:9, ZERO sensor mod!) Options:
  --5k4-59p         59.94p (NTSC 59.94Hz, 300Mbps, QID 0x0141)
  --5k4-23p         23.98p (NTSC 59.94Hz, 200Mbps, QID 0x013e)
  --5k4-50p         50.00p (PAL  50.00Hz, 300Mbps, QID 0x0140)
  --5k4-24p         24.00p (Cine 24.00Hz, 200Mbps, QID 0x013f)

Presets:
  --5k4-only        5.4K 16:9 59.94p ONLY (disables 5.1K 3:2; ZERO sensor mod!)
  --both-59p        Both 5.1K 3:2 59.94p AND 5.4K 16:9 59.94p
  --all-5k1         All 6 5.1K 3:2 frame rates
  --all-5k4         All 4 5.4K 16:9 frame rates (keeps default 5k1-59p unless --no-5k1-59p)
  --all             All 10 modes (6x 5.1K 3:2 + 4x 5.4K 16:9)

Extras:
  --with-glyphs     Also upload custom '5.1K' OpenVG vector icons (~60s; default OFF)
  --fw-dir PATH     Path to FW 1.8 binaries for --offline-check (default: ./1.8)
  -h, --help        Show this help
"""

# Untouched FW 1.8 static anchor signatures (VA, expected_hex, label)
ANCHORS = [
    (0x11DDA2CA0, "00d08252200000b9001c8252baffff17", "D03P img_ctrl_mov case19 (5760x4320) before case18"),
    (0x11DDA2C8C, "00f08052400000b900878052400400b9", "D03P img_ctrl_mov case20 (16:9) 1920x1080 LV/proxy"),
    (0x11F4DB0A0, "0e0c0202",                         "D04P drive 9 reg[18] (0x0c0e)"),
    (0x11F4DB0A8, "120c0701",                         "D04P drive 9 reg[20] (0x0c12)"),
    (0x11F9623D0, "00000000000000001617",             "D04P drive 9 geom raw_w=5910"),
    (0x11F9623DC, "36000000",                         "D04P drive 9 geom +0x34"),
    (0x11F3B9324, "f7040000080000000400000008000000", "D04P avs_mov_util id=1271 (5088x3392 59/50p)"),
    (0x11F3B2088, "0e030000080000000400000008000000", "D04P avs_mov_util id=782  (5376x3024 59/50p)"),
    (0x11F916228, "80160000e0100000",                 "D04P seq_util row5 col0 (5760x4320)"),
    (0x10FA0B588, "38010000060000000a000000",         "D01P QID 0x0138 hdr (cat=6, w2=10)"),
    (0x10FA0B708, "41010000060000000a000000",         "D01P QID 0x0141 hdr (cat=6, w2=10)"),
    (0x10F9B4B10, "340200000b00000000000000",         "D01P stock allowlist[0] (0x0234, cat=11, freq=0)"),
    (0x11DC503BA, "9b0f01000000",                     "D03P allowlist ptr hi48 (0x000000010f9bxxxx)"),
    (0x11D75B46A, "9b0f01000000",                     "D07P menu-builder allowlist ptr hi48 (0x000000010f9bxxxx)"),
    (0x1200C2CA6, "0000",                             "D09P null terminator after '5.1K(3:2)' slot"),
    (0x11DC69038, "00040014",                         "D03P alignment jump before 0x11DC69080 cave"),
    (0x11DC69260, "0000000000000000",                 "D03P zero padding after 0x11DC69080 cave"),
    (0x11FEC24EC, "edffff17",                         "D09P branch before 0x11FEC2540 cave"),
    (0x11FEC2660, "0000000000000000",                 "D09P zero padding after 0x11FEC2540 cave"),
    (0x11FD6E098, "00040014210040b9d9ffff17",         "D09P code before 0x11FD6E100 glyph cave"),
    (0x11FDF92F4, "4200032a22010034",                 "D09P demand-pager range check before 0x11FDF92FC"),
    (0x1201B7EC4, "01000000",                         "D09P glyph_tbl[U+1AA1].start hi32 == 1"),
    (0x1201C2554, "01000000",                         "D09P glyph_tbl[U+250A].start hi32 == 1"),
]

# Sensor drive 9 (+112 rows -> 5854x3408 valid @ 50/59.94p, 16-bit DR-Boost; ONLY needed for 5.1K 3:2 50/59.94p!)
SENSOR_DRV9_PATCHES = [
    (0x11F4DB0A6, 2, 0x066F, 0x06A7, "drv9 reg 0x0c10: valid_h/2 - 1 (1647 -> 1703)"),
    (0x11F4DB0EE, 2, 0x024D, 0x0215, "drv9 reg 0x0c34: V_start + 1 (589 -> 533)"),
    (0x11F4DB132, 2, 0x024C, 0x0214, "drv9 reg 0x0c56: V_start (588 -> 532)"),
    (0x11F4DB136, 2, 0x0F2F, 0x0F67, "drv9 reg 0x0c58: V_start + H - 1 (3887 -> 3943)"),
    (0x11F4DB562, 2, 0x0CF8, 0x0D68, "drv9 reg 0x1c18: H + 20 (3320 -> 3432)"),
    (0x11F4DB56A, 2, 0x0CF8, 0x0D68, "drv9 reg 0x1c1c: H + 20 (3320 -> 3432)"),
    (0x11F9623BE, 2, 0x0CF0, 0x0D60, "drv9 geom +0x16: active_h (3312 -> 3424)"),
    (0x11F9623DA, 2, 0x0CF2, 0x0D62, "drv9 geom +0x32: raw_h (3314 -> 3426)"),
    (0x11F9623E4, 2, 0x0CE0, 0x0D50, "drv9 geom +0x3c: valid_h (3296 -> 3408)"),
]

# Isolated 3:2 pipeline (aspect 0x200: img_ctrl_mov case 18 + D04P seq_util row 5 col 1)
PIPELINE_5K1_PATCHES = [
    (0x11DDA2CB0, 4, 0x5282E800, 0x52827C00, "img_ctrl_mov case18 (3:2) main_w: mov w0, #5952 -> #5088 [atomic 16b]"),
    (0x11DDA2CB8, 4, 0x5281F000, 0x5281A800, "img_ctrl_mov case18 (3:2) main_h: mov w0, #3968 -> #3392 [atomic 16b]"),
    (0x11F916230, 2, 5776,       5088,       "D04P seq_util row5 col1 (3:2) crop w: 5776 -> 5088"),
    (0x11F916234, 2, 3848,       3392,       "D04P seq_util row5 col1 (3:2) crop h: 3848 -> 3392"),
]

# Isolated 16:9 pipeline (aspect 0x300: img_ctrl_mov case 20 + D04P seq_util row 5 col 2; ZERO sensor mod!)
PIPELINE_5K4_PATCHES = [
    (0x11DDA2C7C, 4, 0x5282E000, 0x5282A000, "img_ctrl_mov case20 (16:9) main_w: mov w0, #5888 -> #5376 [atomic 16b]"),
    (0x11DDA2C84, 4, 0x52819E00, 0x52817A00, "img_ctrl_mov case20 (16:9) main_h: mov w0, #3312 -> #3024 [atomic 16b]"),
    (0x11F916238, 2, 5728,       5376,       "D04P seq_util row5 col2 (16:9) crop w: 5728 -> 5376 (h already 3024)"),
]

# ---------- ARM64 mini-assembler for table-driven Cave 1 & Cave 2 ----------
def enc_b(from_va, to_va):
    return 0x14000000 | (((to_va - from_va) // 4) & 0x03FFFFFF)

def enc_bcond(cond, from_va, to_va):
    return 0x54000000 | ((((to_va - from_va) // 4) & 0x7FFFF) << 5) | cond

def enc_cbnz_w(rt, from_va, to_va):
    return 0x35000000 | ((((to_va - from_va) // 4) & 0x7FFFF) << 5) | rt

def enc_cbz_w(rt, from_va, to_va):
    return 0x34000000 | ((((to_va - from_va) // 4) & 0x7FFFF) << 5) | rt

def enc_tbnz(rt, bit, from_va, to_va):
    return ((bit >> 5) << 31) | 0x37000000 | ((bit & 0x1F) << 19) | ((((to_va - from_va) // 4) & 0x3FFF) << 5) | rt

def enc_ldr_lit_x(rt, from_va, lit_va):
    return 0x58000000 | ((((lit_va - from_va) // 4) & 0x7FFFF) << 5) | rt

def enc_adr(rd, from_va, target_va):
    imm = target_va - from_va
    return 0x10000000 | ((imm & 3) << 29) | (((imm >> 2) & 0x7FFFF) << 5) | rd

def blob_to_zero_cave_patches(base_va, blob, label):
    assert len(blob) % 2 == 0
    out = []
    for off in range(0, len(blob), 2):
        v16 = struct.unpack_from("<H", blob, off)[0]
        if v16 != 0:
            out.append((base_va + off, 2, 0x0000, v16, f"{label}+0x{off:x}"))
    return out

def build_cave1_blob(q_patches_rel, alist_entries_rev, cave_va=0x11DC69080, ret_va=0x11DC50328):
    qbase_va = cave_va + 0x58
    qtbl_va = cave_va + 0x60
    qtbl = bytearray()
    for off, val in q_patches_rel:
        assert 0 <= off < 0x8000
        qtbl += struct.pack("<HH", off, val)
    qtbl += struct.pack("<H", 0xFFFF)
    if len(qtbl) % 4:
        qtbl += b"\x00\x00"
    atbl_va = qtbl_va + len(qtbl)
    atbl = bytearray()
    for off, qid, cat, freq in alist_entries_rev:
        assert 0 <= off < 0x8000
        atbl += struct.pack("<HHHH", off, qid, cat, freq)
    atbl += struct.pack("<H", 0xFFFF)
    if len(atbl) % 4:
        atbl += b"\x00\x00"
    insns = [
        0x79400260,                                      # ldrh w0, [x19]
        enc_cbnz_w(0, cave_va + 0x04, ret_va),           # cbnz w0, ret_va
        enc_ldr_lit_x(1, cave_va + 0x08, qbase_va),      # ldr x1, .qbase (0x10FA0B588)
        enc_adr(2, cave_va + 0x0C, qtbl_va),             # adr x2, .qtbl
        0x78402443,                                      # .qloop: ldrh w3, [x2], #2
        enc_tbnz(3, 15, cave_va + 0x14, cave_va + 0x24), # tbnz w3, #15, .alist
        0x78402444,                                      # ldrh w4, [x2], #2
        0x78236824,                                      # strh w4, [x1, x3]
        enc_b(cave_va + 0x20, cave_va + 0x10),           # b .qloop
        enc_adr(2, cave_va + 0x24, atbl_va),             # .alist: adr x2, .atbl
        0x78402443,                                      # .aloop: ldrh w3, [x2], #2
        enc_tbnz(3, 15, cave_va + 0x2C, cave_va + 0x54), # tbnz w3, #15, .done
        0x8B030261,                                      # add x1, x19, x3
        0x78402444,                                      # ldrh w4, [x2], #2 (qid)
        0x78402440,                                      # ldrh w0, [x2], #2 (cat)
        0x79000820,                                      # strh w0, [x1, #4]
        0x78402440,                                      # ldrh w0, [x2], #2 (freq)
        0x79001020,                                      # strh w0, [x1, #8]
        0x79000024,                                      # strh w4, [x1, #0] (qid LAST!)
        enc_b(cave_va + 0x4C, cave_va + 0x28),           # b .aloop
        0xD503201F,                                      # nop
        enc_b(cave_va + 0x54, ret_va),                   # .done: b ret_va
    ]
    blob = b"".join(struct.pack("<I", w) for w in insns) + struct.pack("<Q", 0x10FA0B588) + bytes(qtbl) + bytes(atbl)
    assert len(blob) <= (0x11DC69260 - cave_va), f"Cave 1 overflow: {len(blob)}B"
    return blob

def build_cave2_blob(ui_entries, cave_va=0x11FEC2540, ret_va=0x11FE877D0):
    assert len(ui_entries) >= 1
    f5base_va = cave_va + 0x80
    p2base_va = cave_va + 0x88
    utbl_va = cave_va + 0x90
    guard_off = (len(ui_entries) - 1) * 12
    insns = [
        enc_ldr_lit_x(6, cave_va + 0x00, f5base_va),             # ldr x6, .f5210_base
        enc_adr(8, cave_va + 0x04, utbl_va),                     # adr x8, .uitbl
        0x79400104 | ((guard_off // 2) << 10),                   # ldrh w4, [x8, #guard_off]
        0x8B0400C4,                                              # add x4, x6, x4
        0x79403884,                                              # ldrh w4, [x4, #0x1c]
        0x79400109 | (((guard_off + 10) // 2) << 10),            # ldrh w9, [x8, #guard_off+10]
        0x6B09009F,                                              # cmp w4, w9
        enc_bcond(0, cave_va + 0x1C, cave_va + 0x7C),            # b.eq .done
        enc_ldr_lit_x(7, cave_va + 0x20, p2base_va),             # ldr x7, .p2_base
        0x79400104,                                              # .uloop: ldrh w4, [x8, #0]
        enc_tbnz(4, 15, cave_va + 0x28, cave_va + 0x7C),         # tbnz w4, #15, .done
        0x8B0400C4,                                              # add x4, x6, x4
        0x79400089,                                              # ldrh w9, [x4, #0]
        0x79400904,                                              # ldrh w4, [x8, #4]
        0x6B04013F,                                              # cmp w9, w4
        enc_bcond(1, cave_va + 0x3C, cave_va + 0x74),            # b.ne .unext
        0x79400509,                                              # ldrh w9, [x8, #2]
        0x8B0900E9,                                              # add x9, x7, x9
        0x79400D04,                                              # ldrh w4, [x8, #6]
        0x79000D24,                                              # strh w4, [x9, #6]
        0x79401104,                                              # ldrh w4, [x8, #8]
        enc_cbz_w(4, cave_va + 0x54, cave_va + 0x5C),            # cbz w4, .skip_br
        0x79001124,                                              # strh w4, [x9, #8]
        0x79400109,                                              # .skip_br: ldrh w9, [x8, #0]
        0x8B0900C9,                                              # add x9, x6, x9
        0x79400D04,                                              # ldrh w4, [x8, #6]
        0x79002D24,                                              # strh w4, [x9, #0x16]
        0x79401504,                                              # ldrh w4, [x8, #10]
        0x79003924,                                              # strh w4, [x9, #0x1c]
        0x91003108,                                              # .unext: add x8, x8, #12
        enc_b(cave_va + 0x78, cave_va + 0x24),                   # b .uloop
        enc_b(cave_va + 0x7C, ret_va),                           # .done: b ret_va
    ]
    utbl = bytearray()
    for f5o, p2o, qid, fps_s, br_s, icon in ui_entries:
        assert 0 <= f5o < 0x8000 and 0 <= p2o < 0x8000
        utbl += struct.pack("<HHHHHH", f5o, p2o, qid, fps_s, br_s, icon)
    utbl += struct.pack("<HH", 0xFFFF, 0)
    blob = b"".join(struct.pack("<I", w) for w in insns) + struct.pack("<QQ", 0x1220F5210, 0x1220F8450) + bytes(utbl)
    assert len(blob) <= (0x11FEC2660 - cave_va), f"Cave 2 overflow: {len(blob)}B"
    return blob

def str_diff_patches(va, old_s, new_s, label):
    assert len(old_s) == len(new_s)
    out = []
    for idx, (a, b) in enumerate(zip(old_s, new_s)):
        if a != b:
            out.append((va + idx * 2, 2, ord(a), ord(b), f"{label}: {a!r}->{b!r}"))
    return out

def build_static_patch_plan(selected_keys, ui_entries_for_cave2=None):
    modes = [m for m in MODE_SPECS if m["key"] in selected_keys]
    if not modes:
        raise SystemExit("ERROR: at least one mode must be selected.")

    has_5k1 = any(m["group"] == "5k1" for m in modes)
    has_5k4 = any(m["group"] == "5k4" for m in modes)
    needs_drv9 = any(m["needs_drv9"] for m in modes)

    patches = []
    if needs_drv9:
        patches += SENSOR_DRV9_PATCHES
    if has_5k1:
        patches += PIPELINE_5K1_PATCHES
    if has_5k4:
        patches += PIPELINE_5K4_PATCHES

    # Quality-table patches in D01P + track relative offsets from 0x10FA0B588 for Cave 1
    q_patches_rel = []
    FIELD_OFFS = [(0x08, "w2"), (0x0C, "fps"), (0x14, "mbps"), (0x18, "w6"), (0x28, "tag")]
    for m in modes:
        for (foff, fname), sv, tv in zip(FIELD_OFFS, m["stock"], m["target"]):
            if sv != tv:
                va = m["d01p_va"] + foff
                patches.append((va, 2, sv, tv, f"D01P QID 0x{m['qid']:04x} ({m['label']}) {fname}: {sv} -> {tv}"))
                q_patches_rel.append((va - 0x10FA0B588, tv))

    # D09P UTF-16LE strings
    if has_5k1:
        patches += str_diff_patches(0x1200C2C90, "\u202a6K(3:2)\u202c\x00\x00", "\u202a5.1K(3:2)\u202c", "D09P 5.1K cat str")
    if has_5k4:
        patches += str_diff_patches(0x1200C2CD0, "\u202a5.9K(16:9)\u202c", "\u202a5.4K(16:9)\u202c", "D09P 5.4K cat str")
    seen_short = set()
    for m in modes:
        patches += str_diff_patches(m["str_va"], m["str_old"], m["str_new"], f"D09P {m['label']} detail")
        if m["short_va"] not in seen_short:
            seen_short.add(m["short_va"])
            patches += str_diff_patches(m["short_va"], m["short_old"], m["short_new"], f"D09P short res")

    # Allowlist prepend slots: 0x10F9B4B10 - N*12 .. 0x10F9B4B04
    n_modes = len(modes)
    alist_start = 0x10F9B4B10 - n_modes * 12
    alist_entries_rev = []
    for idx in range(n_modes - 1, -1, -1):
        m = modes[idx]
        slot_va = alist_start + idx * 12
        patches.append((slot_va + 4, 2, 0x0000, 0x0006, f"D01P allowlist[{idx}].cat ({m['label']}): 0 -> 6 (MOV)"))
        if m["freq"] != 0:
            patches.append((slot_va + 8, 2, 0x0000, m["freq"], f"D01P allowlist[{idx}].freq ({m['label']}): 0 -> {m['freq']}"))
        patches.append((slot_va + 0, 2, 0x0000, m["qid"], f"D01P allowlist[{idx}].qid ({m['label']}): 0 -> 0x{m['qid']:04x}"))
        alist_entries_rev.append((idx * 12, m["qid"], 6, m["freq"]))

    # Atomic 16-bit allowlist pointer flips
    new_lo16 = alist_start & 0xFFFF
    patches.append((0x11DC503B8, 2, 0x4B10, new_lo16, f"D03P allowlist ptr lo16: 0x4B10 -> 0x{new_lo16:04x} [atomic 16b]"))
    patches.append((0x11D75B468, 2, 0x4B10, new_lo16, f"D07P menu-builder allowlist ptr lo16: 0x4B10 -> 0x{new_lo16:04x} [atomic 16b]"))

    # Soft-reboot persistence: Cave 1 (always needed for D01P) + Cave 2 (if any UI HFR mode selected)
    cave1_blob = build_cave1_blob(q_patches_rel, alist_entries_rev)
    patches += blob_to_zero_cave_patches(0x11DC69080, cave1_blob, "D03P persist cave1")

    if ui_entries_for_cave2:
        cave2_blob = build_cave2_blob(ui_entries_for_cave2)
        patches += blob_to_zero_cave_patches(0x11FEC2540, cave2_blob, "D09P persist cave2")

    # Atomic hook branches LAST
    patches.append((0x11DC50318, 4, 0x14000004, 0x1400635A, "D03P sub_11DC50300 hook: b 0x11dc69080 [atomic 16b]"))
    if ui_entries_for_cave2:
        patches.append((0x11FE877C4, 4, 0x14000003, 0x1400EB5F, "D09P f5210 lookup hook:  b 0x11fec2540 [atomic 16b]"))

    return modes, patches, alist_start

def extract_bytes(hw_map, pa, n):
    out = bytearray()
    for off in range(0, n, 2):
        out += struct.pack("<H", hw_map[pa + off])
    return bytes(out)

def write16(pa, val16):
    run_batch_ops([("w", pa, val16)])

def write16_batch(pairs):
    if not pairs:
        return
    run_batch_ops([("w", pa, val16) for pa, val16 in pairs])
    print(f"    {len(pairs)} / {len(pairs)} halfwords written (single USB handle)", flush=True)

def collect_write_pairs(ordered_patches, cur_vals, apply_mode):
    pairs = []
    for pa, width, stock, patched, desc in ordered_patches:
        cur = cur_vals[pa]
        want = patched if apply_mode else stock
        if cur == want:
            continue
        if width == 2:
            pairs.append((pa, want & 0xFFFF))
        elif width == 4:
            if (cur & 0xFFFF) != (want & 0xFFFF):
                pairs.append((pa, want & 0xFFFF))
            if ((cur >> 16) & 0xFFFF) != ((want >> 16) & 0xFFFF):
                pairs.append((pa + 2, (want >> 16) & 0xFFFF))
        else:
            raise ValueError(width)
    return pairs

def discover_runtime_ui(modes_sel, hw_map):
    p2_by_qid = {}
    for idx in range(235, 266):
        pa = 0x4220F8450 + idx * 0x12
        p2_by_qid[hw_map[pa]] = (pa, idx)
    f5_by_qid = {}
    for idx in range(241, 272):
        pa = 0x4220F5210 + idx * 0x20
        f5_by_qid[hw_map[pa]] = (pa, idx)

    runtime_patches = []
    ui_entries_cave2 = []
    hfr_ui_modes = [m for m in modes_sel if m["ui_ref_qid"] is not None]
    # Primary entry LAST so fast-path guard flips after all other entries
    hfr_ui_modes.sort(key=lambda m: 1 if m["qid"] in (0x0138, 0x0141) else 0)

    for m in hfr_ui_modes:
        qid, ref_qid, stk_qid = m["qid"], m["ui_ref_qid"], m["ui_stk_qid"]
        for label, tbl, q in [("p2", p2_by_qid, qid), ("f5210", f5_by_qid, qid),
                              ("p2 ref", p2_by_qid, ref_qid), ("f5210 ref", f5_by_qid, ref_qid),
                              ("p2 stock-ref", p2_by_qid, stk_qid), ("f5210 stock-ref", f5_by_qid, stk_qid)]:
            if q not in tbl:
                raise SystemExit(f"ABORT: QID 0x{q:04x} not found in live DRAM {label} scan window.")

        p2_pa, _ = p2_by_qid[qid]
        f5_pa, _ = f5_by_qid[qid]
        ref_p2_pa, _ = p2_by_qid[ref_qid]
        ref_f5_pa, _ = f5_by_qid[ref_qid]
        stk_p2_pa, _ = p2_by_qid[stk_qid]
        stk_f5_pa, _ = f5_by_qid[stk_qid]

        want_fps, want_br, want_ic = hw_map[ref_p2_pa + 6], hw_map[ref_p2_pa + 8], hw_map[ref_f5_pa + 0x1C]
        stk_fps,  stk_br,  stk_ic  = hw_map[stk_p2_pa + 6], hw_map[stk_p2_pa + 8], hw_map[stk_f5_pa + 0x1C]

        runtime_patches.append((p2_pa + 6, 2, stk_fps, want_fps, f"DRAM p2 QID 0x{qid:04x} ({m['label']}) detail fps"))
        if m["ui_patch_br"] and stk_br != want_br:
            runtime_patches.append((p2_pa + 8, 2, stk_br, want_br, f"DRAM p2 QID 0x{qid:04x} ({m['label']}) detail bitrate"))
        runtime_patches.append((f5_pa + 0x16, 2, stk_fps, want_fps, f"DRAM f5210 QID 0x{qid:04x} ({m['label']}) OSD fps"))
        runtime_patches.append((f5_pa + 0x1C, 2, stk_ic, want_ic, f"DRAM f5210 QID 0x{qid:04x} ({m['label']}) LV fps icon"))

        ui_entries_cave2.append((
            f5_pa - 0x4220F5210,
            p2_pa - 0x4220F8450,
            qid,
            want_fps,
            want_br if (m["ui_patch_br"] and stk_br != want_br) else 0,
            want_ic,
        ))
    return runtime_patches, ui_entries_cave2


OPEN_GATE_3K3_PATCHES = [
    (0x11F90A534, 2, 13,         14,         "D04P key=0x60 u1: 13 (1:1) -> 14 (Pipe 11 downscaler)"),
    (0x11F90A538, 2, 37,         133,        "D04P key=0x60 lid: 37 -> 133 (drv1 12b full 5910x4418 59.94p)"),
    (0x11F90A53C, 2, 30,         60,         "D04P key=0x60 fps: 30 -> 60"),
    (0x11F90A540, 2, 0x7AF8,     0x7B58,     "D04P key=0x60 p4 lo16 -> Pipe 11 FULL downscaler"),
    (0x11F90A54C, 2, 13,         14,         "D04P key=0x61 u1: 13 (1:1) -> 14 (Pipe 11 downscaler)"),
    (0x11F90A550, 2, 37,         133,        "D04P key=0x61 lid: 37 -> 133 (drv1 12b full 5910x4418 59.94p)"),
    (0x11F90A554, 2, 30,         60,         "D04P key=0x61 fps: 30 -> 60"),
    (0x11F90A558, 2, 0x7B28,     0x7B88,     "D04P key=0x61 p4 lo16 -> Pipe 11 FULL downscaler"),
    (0x11DDA2CA0, 4, 0x5282D000, 0x5281A000, "D03P img_ctrl_mov case19 w: 5760 -> 3328"),
    (0x11DDA2CA8, 4, 0x52821C00, 0x52813800, "D03P img_ctrl_mov case19 h: 4320 -> 2496"),
    (0x11F3B1DC0, 2, 3,          4,          "D04P tag=770 f1: 3 -> 4 (59.94p)"),
    (0x11F3B1DC4, 2, 7,          8,          "D04P tag=770 f2: 7 -> 8 (59.94p)"),
    (0x11F3B1DD8, 2, 17,         9,          "D04P tag=770 rc: 17 -> 9 (3328x2496)"),
    (0x11F3B1DE4, 2, 4237,       4194,       "D04P tag=770 rcp1: 4237 -> 4194 (stock 3.3K 59.94p 2-core)"),
    (0x11F3B1DE8, 2, 4238,       4195,       "D04P tag=770 rcp2: 4238 -> 4195 (stock 3.3K 50.00p 2-core)"),
    (0x11F3B1DF0, 2, 72,         70,         "D04P tag=770 f14: 72 -> 70"),
]


def run_apply(cam, selected_keys, include_3k3_og=False, verify=False):
    modes_sel = [m for m in MODE_SPECS if m["key"] in selected_keys]
    if not modes_sel and not include_3k3_og:
        print("No video modes selected.")
        return 1

    labels = ", ".join(m["label"] for m in modes_sel)
    if include_3k3_og:
        labels = (labels + ", " if labels else "") + "3.3K 4:3 Open Gate 59.94p"
    drv9 = "ON" if any(m["needs_drv9"] for m in modes_sel) else "OFF (stock sensor)"
    print(f"=== Video Modes: [{labels}] | drv9={drv9} ===")

    print("[1/3] Verifying FW 1.8 live DRAM anchors & UI tables...")
    need_ui = any(m["ui_ref_qid"] is not None for m in modes_sel)
    scan_addrs = []
    for va, exp_hex, _ in ANCHORS:
        for off in range(0, len(bytes.fromhex(exp_hex)), 2):
            scan_addrs.append(va + VA_TO_PA + off)
    if need_ui:
        for idx in range(235, 266):
            pa = 0x4220F8450 + idx * 0x12
            scan_addrs += [pa, pa + 6, pa + 8]
        for idx in range(241, 272):
            pa = 0x4220F5210 + idx * 0x20
            scan_addrs += [pa, pa + 0x16, pa + 0x1C]

    hw_scan = cam.read_pa_u16_map(scan_addrs)
    for va, exp_hex, desc in ANCHORS:
        exp = bytes.fromhex(exp_hex)
        got = extract_bytes(hw_scan, va + VA_TO_PA, len(exp))
        if got != exp:
            raise RuntimeError(f"ABORT: anchor mismatch ({desc}) at PA 0x{va+VA_TO_PA:09x}: got {got.hex()}, exp {exp_hex}")

    runtime_patches, ui_entries_cave2 = discover_runtime_ui(modes_sel, hw_scan) if need_ui else ([], [])
    _, all_static, _ = build_static_patch_plan(selected_keys, ui_entries_cave2) if modes_sel else ([], [], 0)
    if include_3k3_og:
        all_static = list(all_static) + OPEN_GATE_3K3_PATCHES
    live_patches = [(va + VA_TO_PA, w, s, p, d) for va, w, s, p, d in all_static] + runtime_patches

    check_addrs = []
    for pa, width, _, _, _ in live_patches:
        for off in range(0, width, 2):
            if (pa + off) not in hw_scan:
                check_addrs.append(pa + off)
    if check_addrs:
        hw_scan.update(cam.read_pa_u16_map(check_addrs))

    cur_vals = {}
    n_patched = 0
    for pa, width, stock, patched, desc in live_patches:
        fmt = "<H" if width == 2 else "<I"
        cur = struct.unpack(fmt, extract_bytes(hw_scan, pa, width))[0]
        if cur not in (stock, patched):
            raise RuntimeError(
                f"ABORT: unexpected value ({desc}) at PA 0x{pa:09x}: got 0x{cur:x}, expected 0x{stock:x} or 0x{patched:x}"
            )
        cur_vals[pa] = cur
        if cur == patched:
            n_patched += 1
    print(f"  Scalar sites: {n_patched}/{len(live_patches)} already PATCHED, {len(live_patches)-n_patched} STOCK.")

    print(f"[2/3] Applying [{labels}]...")
    scalar_pairs = collect_write_pairs(live_patches, cur_vals, True)
    if scalar_pairs:
        print(f"  Writing {len(scalar_pairs)} scalar halfwords (caves first, atomic hooks last)...")
        for p_addr, v16 in scalar_pairs:
            cam.write_pa16(p_addr, v16)

    if verify and scalar_pairs:
        print("[3/3] Verifying readback (--verify)...")
        time.sleep(0.2)
        ver = cam.read_pa_u16_map([p_addr for p_addr, _ in scalar_pairs])
        bad = [(hex(p), hex(ver.get(p, -1)), hex(v)) for p, v in scalar_pairs if ver.get(p) != v]
        if bad:
            raise RuntimeError(f"Video mode readback mismatch: {bad[:5]}")
    else:
        print("[3/3] Done (all writes ACKed status=0x00)!")

    print("SUCCESS! Extra video modes installed in volatile DRAM (MOV -> Rec Quality).")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Lumix DC-GH7 (FW 1.8) 5.1K 3:2 & 5.4K 16:9 Video Modes")
    ap.add_argument("--5k1", dest="use_5k1", action="store_true", help="Install all 5.1K 3:2 modes")
    ap.add_argument("--5k4", dest="use_5k4", action="store_true", help="Install all 5.4K 16:9 Native modes")
    ap.add_argument("--3k3-og", dest="use_3k3_og", action="store_true", help="Experimental: 3.3K 4:3 Open Gate 59.94p (replaces 5.8K 29.97p)")
    ap.add_argument("--verify", action="store_true", help="Full readback verification")
    ap.add_argument("--fd", type=int, default=None, help="USB file descriptor (Termux termux-usb)")
    ap.add_argument("--gap", type=int, default=20, help="OP 0x75 read gap in ms (default 20)")
    ap.add_argument("--no-wide", action="store_true", help="Disable wide OP 0x75 pair reads")
    ap.add_argument("termux_fd", nargs="?", type=int, default=None, help=argparse.SUPPRESS)

    args = ap.parse_args()
    keys = set()
    if args.use_5k1:
        keys.update(KEYS_5K1)
    if args.use_5k4:
        keys.update(KEYS_5K4)
    if not keys and not args.use_3k3_og:
        keys.update(KEYS_5K1 + KEYS_5K4)

    usb_fd = args.fd
    if usb_fd is None and args.termux_fd is not None and is_usb_fd(args.termux_fd):
        usb_fd = args.termux_fd

    with LumixUSB(fd=usb_fd) as link:
        cam = Cam(link)
        cam.READ_GAP_MS = args.gap
        if not args.no_wide:
            cam.detect_wide(sorted({(va & ~3) for va, _, _ in ANCHORS})[:6])
        rc = run_apply(cam, keys, include_3k3_og=args.use_3k3_og, verify=args.verify)
        print(f"[USB stats: reads={cam.stats['reads']}, writes={cam.stats['writes']}, retries={cam.stats['retries']}, wide={cam.wide}]")
        sys.exit(rc)


if __name__ == "__main__":
    main()
