#!/usr/bin/env python3
"""
Lumix DC-GH7 (FW 1.8) — 5.1K 3:2, 5.4K 16:9 & Standalone Open Gate 4:3 Video Modes

Pure Python 3 module using gh7_unlocker.usb.Cam (1 KiB OP 0x5C bulk DMA).
100% volatile DRAM only — pulling the battery restores stock FW 1.8.
"""

import argparse
import struct
import sys
import time

from .usb import Cam, LumixUSB, is_usb_fd

DRAM = 0x400000000
VA_TO_PA = 0x300000000
CAVE1_QBASE = 0x10FA0B048  # covers 0x0089..0x008C, 0x0138..0x0141, 0x015A (< +0x8000)

# 15 verified standalone hidden MOV QID slots (6x 5.1K 3:2 + 4x 5.4K 16:9 + 5x Open Gate 4:3)
# Stock 5.8K 4:3 (0x0146..0x0149) is NEVER overwritten!
MODE_SPECS = [
    # --- 5.1K 3:2 (5088x3392) — native aspect 0x200 slots 0x0138..0x013d ---
    dict(key="5k1-59p", group="5k1", label="5.1K 3:2 59.94p", freq_name="NTSC 59.94Hz", freq=0, qid=0x0138, d01p_va=0x10FA0B588,
         stock=(10, 3, 200, 2, 1104), target=(10, 7, 300, 1, 1271),
         str_va=0x12011BCA0, str_old="5952x3968(3:2),29.97p", str_new="5088x3392(3:2),59.94p",
         short_va=0x1200C21C0, short_old="5952x3968", short_new="5088x3392",
         needs_drv9=True, ui_ref_qid=0x0152, ui_stk_qid=0x0156, ui_patch_br=True,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="5k1-29p", group="5k1", label="5.1K 3:2 29.97p", freq_name="NTSC 59.94Hz", freq=0, qid=0x013D, d01p_va=0x10FA0B648,
         stock=(11, 3, 200, 2, 701), target=(10, 3, 200, 1, 1274),
         str_va=0x1200C2740, str_old="5376x3584(3:2),29.97p", str_new="5088x3392(3:2),29.97p",
         short_va=0x1200C21E0, short_old="5376x3584", short_new="5088x3392",
         needs_drv9=False, ui_ref_qid=None, ui_stk_qid=None, ui_patch_br=False,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="5k1-23p", group="5k1", label="5.1K 3:2 23.98p", freq_name="NTSC 59.94Hz", freq=0, qid=0x013A, d01p_va=0x10FA0B5E8,
         stock=(10, 0, 200, 2, 699), target=(10, 0, 200, 1, 1275),
         str_va=0x1200C2710, str_old="5952x3968(3:2),23.98p", str_new="5088x3392(3:2),23.98p",
         short_va=0x1200C21C0, short_old="5952x3968", short_new="5088x3392",
         needs_drv9=False, ui_ref_qid=None, ui_stk_qid=None, ui_patch_br=False,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="5k1-50p", group="5k1", label="5.1K 3:2 50.00p", freq_name="PAL  50.00Hz", freq=1, qid=0x0139, d01p_va=0x10FA0B5B8,
         stock=(10, 2, 200, 2, 1104), target=(10, 6, 300, 1, 1271),
         str_va=0x12011BE50, str_old="5952x3968(3:2),25.00p", str_new="5088x3392(3:2),50.00p",
         short_va=0x1200C21C0, short_old="5952x3968", short_new="5088x3392",
         needs_drv9=True, ui_ref_qid=0x0155, ui_stk_qid=0x0159, ui_patch_br=True,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="5k1-25p", group="5k1", label="5.1K 3:2 25.00p", freq_name="PAL  50.00Hz", freq=1, qid=0x013C, d01p_va=0x10FA0B678,
         stock=(11, 2, 200, 2, 701), target=(10, 2, 200, 1, 1274),
         str_va=0x1200C29E0, str_old="5376x3584(3:2),25.00p", str_new="5088x3392(3:2),25.00p",
         short_va=0x1200C21E0, short_old="5376x3584", short_new="5088x3392",
         needs_drv9=False, ui_ref_qid=None, ui_stk_qid=None, ui_patch_br=False,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="5k1-24p", group="5k1", label="5.1K 3:2 24.00p", freq_name="Cine 24.00Hz", freq=2, qid=0x013B, d01p_va=0x10FA0B618,
         stock=(10, 1, 200, 2, 700), target=(10, 1, 200, 1, 1276),
         str_va=0x1200C2B30, str_old="5952x3968(3:2),24.00p", str_new="5088x3392(3:2),24.00p",
         short_va=0x1200C21C0, short_old="5952x3968", short_new="5088x3392",
         needs_drv9=False, ui_ref_qid=None, ui_stk_qid=None, ui_patch_br=False,
         f5_lv_sid=None, f5_box_sid=None),

    # --- 5.4K 16:9 (5376x3024, native YouTube 16:9, ZERO sensor mod!) — slots 0x013e..0x0141 ---
    dict(key="5k4-59p", group="5k4", label="5.4K 16:9 59.94p", freq_name="NTSC 59.94Hz", freq=0, qid=0x0141, d01p_va=0x10FA0B708,
         stock=(10, 3, 200, 2, 702), target=(10, 7, 300, 1, 782),
         str_va=0x1200C2770, str_old="5888x3312(16:9),29.97p", str_new="5376x3024(16:9),59.94p",
         short_va=0x1200C2200, short_old="5888x3312", short_new="5376x3024",
         needs_drv9=False, ui_ref_qid=0x0152, ui_stk_qid=0x0156, ui_patch_br=True,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="5k4-23p", group="5k4", label="5.4K 16:9 23.98p", freq_name="NTSC 59.94Hz", freq=0, qid=0x013E, d01p_va=0x10FA0B6A8,
         stock=(10, 0, 200, 2, 703), target=(10, 0, 200, 1, 786),
         str_va=0x1200C27A0, str_old="5888x3312(16:9),23.98p", str_new="5376x3024(16:9),23.98p",
         short_va=0x1200C2200, short_old="5888x3312", short_new="5376x3024",
         needs_drv9=False, ui_ref_qid=None, ui_stk_qid=None, ui_patch_br=False,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="5k4-50p", group="5k4", label="5.4K 16:9 50.00p", freq_name="PAL  50.00Hz", freq=1, qid=0x0140, d01p_va=0x10FA0B738,
         stock=(10, 2, 200, 2, 702), target=(10, 6, 300, 1, 782),
         str_va=0x1200C2A10, str_old="5888x3312(16:9),25.00p", str_new="5376x3024(16:9),50.00p",
         short_va=0x1200C2200, short_old="5888x3312", short_new="5376x3024",
         needs_drv9=False, ui_ref_qid=0x0155, ui_stk_qid=0x0159, ui_patch_br=True,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="5k4-24p", group="5k4", label="5.4K 16:9 24.00p", freq_name="Cine 24.00Hz", freq=2, qid=0x013F, d01p_va=0x10FA0B6D8,
         stock=(10, 1, 200, 2, 704), target=(10, 1, 200, 1, 786),
         str_va=0x1200C2B60, str_old="5888x3312(16:9),24.00p", str_new="5376x3024(16:9),24.00p",
         short_va=0x1200C2200, short_old="5888x3312", short_new="5376x3024",
         needs_drv9=False, ui_ref_qid=None, ui_stk_qid=None, ui_patch_br=False,
         f5_lv_sid=None, f5_box_sid=None),

    # --- Open Gate 4:3 Standalone Modes — native aspect 0x100 via res=9 (0x0089..0x008c, 0x015a) ---
    dict(key="og-5k8-48p-drb", group="og", label="5.8K 4:3 47.95p DR-Boost", freq_name="NTSC 59.94Hz", freq=0, qid=0x0089, d01p_va=0x10FA0B048,
         stock=(9, 3, 200, 2, 767), target=(9, 4, 300, 1, 1278),
         str_va=0x1200CC940, str_old="4992x3744(4:3),29.97p", str_new="5760x4320(4:3),47.95p",
         short_va=None, short_old="", short_new="",
         needs_drv9=False, ui_ref_qid=0x0153, ui_stk_qid=0x0156, ui_patch_br=True,
         f5_lv_sid=(0x44DD, 0x4328), f5_box_sid=None),
    dict(key="og-4k-43-60p", group="og", label="4K 4:3 59.94p Oversampled", freq_name="NTSC 59.94Hz", freq=0, qid=0x008A, d01p_va=0x10FA0B078,
         stock=(9, 2, 200, 2, 767), target=(9, 7, 300, 1, 1247),
         str_va=0x1200CC9A0, str_old="4992x3744(4:3),25.00p", str_new="3840x2880(4:3),59.94p",
         short_va=None, short_old="", short_new="",
         needs_drv9=False, ui_ref_qid=0x0152, ui_stk_qid=0x0159, ui_patch_br=True,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="og-3k3-60p", group="og", label="3.3K 4:3 59.94p Oversampled", freq_name="NTSC 59.94Hz", freq=0, qid=0x008B, d01p_va=0x10FA0B0A8,
         stock=(9, 0, 200, 2, 768), target=(9, 7, 200, 1, 768),
         str_va=0x1200CC970, str_old="4992x3744(4:3),23.98p", str_new="3328x2496(4:3),59.94p",
         short_va=None, short_old="", short_new="",
         needs_drv9=False, ui_ref_qid=0x0152, ui_stk_qid=0x0157, ui_patch_br=False,
         f5_lv_sid=None, f5_box_sid=None),
    dict(key="og-5k8-60p-666", group="og", label="5.8K 4:3 59.94p [666MHz]", freq_name="NTSC 59.94Hz", freq=0, qid=0x008C, d01p_va=0x10FA0B0D8,
         stock=(9, 1, 200, 2, 769), target=(9, 7, 300, 1, 1277),
         str_va=0x1200CC9D0, str_old="4992x3744(4:3),24.00p", str_new="5760x4320(4:3),59.94p",
         short_va=None, short_old="", short_new="",
         needs_drv9=False, ui_ref_qid=0x0152, ui_stk_qid=0x0158, ui_patch_br=True,
         f5_lv_sid=(0x44DD, 0x4328), f5_box_sid=None),
    dict(key="og-5k8-60p-asym", group="og", label="5.8K 4:3 59.94p [Asym]", freq_name="NTSC 59.94Hz", freq=0, qid=0x015A, d01p_va=0x10FA0B7C8,
         stock=(10, 3, 200, 2, 1101), target=(9, 7, 300, 1, 1256),
         str_va=0x12011BCD0, str_old="5952x3136(17:9),29.97p", str_new="5760x4320(4:3)A,59.94p",
         short_va=None, short_old="", short_new="",
         needs_drv9=False, ui_ref_qid=0x0152, ui_stk_qid=0x0156, ui_patch_br=True,
         f5_lv_sid=(0x3D27, 0x4328), f5_box_sid=None),
]

KEYS_5K1 = [m["key"] for m in MODE_SPECS if m["group"] == "5k1"]
KEYS_5K4 = [m["key"] for m in MODE_SPECS if m["group"] == "5k4"]
KEYS_OG = [m["key"] for m in MODE_SPECS if m["group"] == "og"]
ALL_KEYS = [m["key"] for m in MODE_SPECS]
BY_KEY = {m["key"]: m for m in MODE_SPECS}

# Untouched FW 1.8 static anchor signatures (VA, expected_hex, label)
ANCHORS = [
    (0x11DDA2CA4, "200000b9001c8252baffff17",         "FW 1.8 video pipeline case19 tail"),
    (0x11DDA2C8C, "00f08052400000b900878052400400b9", "FW 1.8 video pipeline case20 (16:9) 1920x1080 LV/proxy"),
    (0x11DE8E9AC, "610240393f000071",                 "FW 1.8 res=9 drive selector pre-hook"),
    (0x11DE8E9B8, "010c8052d602811a",                 "FW 1.8 res=9 drive selector post-hook"),
    (0x11DC80A50, "00000090008c45f901184091",         "FW 1.8 active-QID helper entry"),
    (0x11F4DB0A0, "0e0c0202",                         "FW 1.8 drive 9 reg[18] (0x0c0e)"),
    (0x11F4DB0A8, "120c0701",                         "FW 1.8 drive 9 reg[20] (0x0c12)"),
    (0x11F9623D0, "00000000000000001617",             "FW 1.8 drive 9 geom raw_w=5910"),
    (0x11F9623DC, "36000000",                         "FW 1.8 drive 9 geom +0x34"),
    (0x11F3B9324, "f7040000080000000400000008000000", "FW 1.8 profile id=1271 (5088x3392 59/50p)"),
    (0x11F3B2088, "0e030000080000000400000008000000", "FW 1.8 profile id=782  (5376x3024 59/50p)"),
    (0x11F916228, "80160000e0100000",                 "FW 1.8 crop table row5 col0 (5760x4320)"),
    (0x10FA0B048, "890000000600000009000000",         "FW 1.8 QID 0x0089 hdr (cat=6, res=9)"),
    (0x10FA0B588, "38010000060000000a000000",         "FW 1.8 QID 0x0138 hdr (cat=6, res=10)"),
    (0x10FA0B708, "41010000060000000a000000",         "FW 1.8 QID 0x0141 hdr (cat=6, res=10)"),
    (0x10FA0B7C8, "5a01000006000000",                 "FW 1.8 QID 0x015A hdr (qid, cat=6)"),
    (0x10F9B4B10, "340200000b00000000000000",         "FW 1.8 stock allowlist[0] (0x0234, cat=11, freq=0)"),
    (0x11DC503BA, "9b0f01000000",                     "FW 1.8 allowlist ptr hi48 (0x000000010f9bxxxx)"),
    (0x11D75B46A, "9b0f01000000",                     "FW 1.8 menu-builder allowlist ptr hi48 (0x000000010f9bxxxx)"),
    (0x1200C2CA6, "0000",                             "FW 1.8 null terminator after '5.1K(3:2)' slot"),
    (0x11DC69038, "00040014",                         "FW 1.8 alignment jump before 0x11DC69080 cave"),
    (0x11DC69600, "0000000000000000",                 "FW 1.8 zero padding after Open Gate stubs"),
    (0x11FEC24EC, "edffff17",                         "FW 1.8 branch before 0x11FEC2540 cave"),
    (0x11FEC27F0, "0000000000000000",                 "FW 1.8 zero padding after 0x11FEC2540 cave"),
]

# Sensor drive 9 (+112 rows -> 5854x3408 valid @ 50/59.94p, 16-bit DR-Boost; ONLY for 5.1K 3:2 50/59.94p!)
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

# Isolated 3:2 pipeline (aspect 0x200: video pipeline case 18 + crop table row 5 col 1)
PIPELINE_5K1_PATCHES = [
    (0x11DDA2CB0, 4, 0x5282E800, 0x52827C00, "video pipeline case18 (3:2) main_w: mov w0, #5952 -> #5088 [atomic 16b]"),
    (0x11DDA2CB8, 4, 0x5281F000, 0x5281A800, "video pipeline case18 (3:2) main_h: mov w0, #3968 -> #3392 [atomic 16b]"),
    (0x11F916230, 2, 5776,       5088,       "crop table row5 col1 (3:2) crop w: 5776 -> 5088"),
    (0x11F916234, 2, 3848,       3392,       "crop table row5 col1 (3:2) crop h: 3848 -> 3392"),
]

# Isolated 16:9 pipeline (aspect 0x300: video pipeline case 20 + crop table row 5 col 2; ZERO sensor mod!)
PIPELINE_5K4_PATCHES = [
    (0x11DDA2C7C, 4, 0x5282E000, 0x5282A000, "video pipeline case20 (16:9) main_w: mov w0, #5888 -> #5376 [atomic 16b]"),
    (0x11DDA2C84, 4, 0x52819E00, 0x52817A00, "video pipeline case20 (16:9) main_h: mov w0, #3312 -> #3024 [atomic 16b]"),
    (0x11F916238, 2, 5728,       5376,       "crop table row5 col2 (16:9) crop w: 5728 -> 5376 (h already 3024)"),
]

# Shared D08P #11 3-core symmetric 1920x3 tile splitter for RCP 4585/4588 (5760x4320)
D08P_TILE11_5K8_SYM = [
    (0x11E99AA00, 2, 0x019A, 0x02A2, "D08P #11 col_ctu ptr lo16: (3,48,51) -> (3,60,60)"),
    (0x11E99AA08, 2, 0x0914, 0x0B24, "D08P #11 row_ctu ptr lo16: 3552 -> 4320 (4,34,34,34)"),
    (0x11E9A1FD8, 2, 1536,   1920,   "D08P #11 tile_geom c0 w: 1536 -> 1920"),
    (0x11E9A1FDC, 2, 3552,   4320,   "D08P #11 tile_geom c0 h: 3552 -> 4320"),
    (0x11E9A1FE0, 2, 4736,   5760,   "D08P #11 tile_geom c0 fw: 4736 -> 5760"),
    (0x11E9A1FE4, 2, 3552,   4320,   "D08P #11 tile_geom c0 fh: 3552 -> 4320"),
    (0x11E9A1FF8, 2, 1536,   1920,   "D08P #11 tile_geom c1 x: 1536 -> 1920"),
    (0x11E9A2000, 2, 1632,   1920,   "D08P #11 tile_geom c1 w: 1632 -> 1920"),
    (0x11E9A2004, 2, 3552,   4320,   "D08P #11 tile_geom c1 h: 3552 -> 4320"),
    (0x11E9A2008, 2, 4736,   5760,   "D08P #11 tile_geom c1 fw: 4736 -> 5760"),
    (0x11E9A200C, 2, 3552,   4320,   "D08P #11 tile_geom c1 fh: 3552 -> 4320"),
    (0x11E9A2020, 2, 3168,   3840,   "D08P #11 tile_geom c2 x: 3168 -> 3840"),
    (0x11E9A2028, 2, 1568,   1920,   "D08P #11 tile_geom c2 w: 1568 -> 1920"),
    (0x11E9A202C, 2, 3552,   4320,   "D08P #11 tile_geom c2 h: 3552 -> 4320"),
    (0x11E9A2030, 2, 4736,   5760,   "D08P #11 tile_geom c2 fw: 4736 -> 5760"),
    (0x11E9A2034, 2, 3552,   4320,   "D08P #11 tile_geom c2 fh: 3552 -> 4320"),
    (0x11E9A48F0, 2, 1536,   1920,   "D08P #11 tile_sz c0 w: 1536 -> 1920"),
    (0x11E9A48F4, 2, 3552,   4320,   "D08P #11 tile_sz c0 h: 3552 -> 4320"),
    (0x11E9A48F8, 2, 1632,   1920,   "D08P #11 tile_sz c1 w: 1632 -> 1920"),
    (0x11E9A48FC, 2, 3552,   4320,   "D08P #11 tile_sz c1 h: 3552 -> 4320"),
    (0x11E9A4900, 2, 1568,   1920,   "D08P #11 tile_sz c2 w: 1568 -> 1920"),
    (0x11E9A4904, 2, 3552,   4320,   "D08P #11 tile_sz c2 h: 3552 -> 4320"),
]

# Drive key pairs (0xFF04/05 = Pipe 11 12b 60p; 0xFF0A/0B = Pipe 16 16b DRB 47.95p; 0xFF0C/0D = Pipe 16 12b 60p)
D04P_KEYS_PIPE11_60P = [
    (0x11F90AE04, 2, 13,     14,     "D04P key=0xff04 u1: 13 (1:1) -> 14 (Pipe 11 downscaler)"),
    (0x11F90AE08, 2, 124,    133,    "D04P key=0xff04 lid: 124 -> 133 (drv1 12b full 59.94p)"),
    (0x11F90AE10, 2, 0x8188, 0x7B58, "D04P key=0xff04 p4 lo16 -> Pipe 11 4K FULL"),
    (0x11F90AE1C, 2, 13,     14,     "D04P key=0xff05 u1: 13 (1:1) -> 14 (Pipe 11 E-Stab)"),
    (0x11F90AE20, 2, 125,    133,    "D04P key=0xff05 lid: 125 -> 133 (drv1 12b full 59.94p)"),
    (0x11F90AE28, 2, 0x8188, 0x7B88, "D04P key=0xff05 p4 lo16 -> Pipe 11 4K FULL E-Stab"),
]

D04P_KEYS_PIPE16_60P = [
    (0x11F90AE50, 2, 132,    133,    "D04P key=0xff0c lid: 132 -> 133 (drv1 12b full 59.94p)"),
    (0x11F90AE58, 2, 0x7858, 0x7AF8, "D04P key=0xff0c p4 lo16 -> is_5k8_43"),
    (0x11F90AED0, 2, 0x8188, 0x7B28, "D04P key=0xff0d p4 lo16 -> is_5k8_43 E-Stab"),
]

# Non-conflicting per-mode Open Gate pipeline patch lists
OPEN_GATE_PIPELINE = {
    "og-5k8-48p-drb": [
        # Uses dedicated lid=130 + keys 0xFF0A/0xFF0B so lid=133 stays 12-bit 59.94p for other OG modes!
        (0x11F909268, 2, 0x000A,    0x000C,     "D04P lid=130 flg lo16: 0x0a -> 0x0c (47.95p)"),
        (0x11F90F188, 2, 4,         0xFFFF,     "D04P lid=130 mt: 4 -> 65535 (16b DR-Boost movie!)"),
        (0x11F90F354, 2, 2998,      4795,       "D04P lid=130 fx: 2998 -> 4795"),
        (0x11F90F484, 2, 30,        48,         "D04P lid=130 fi: 30 -> 48"),
        (0x11F963444, 2, 5994,      4795,       "D04P timing [42] mid=7 fps: 5994 -> 4795"),
        (0x11F963448, 2, 0xC1A8,    0xBFC8,     "D04P timing [42] mid=7 ptr lo16 -> 0x11f95bfc8 (VMAX=4778)"),
        (0x11F90AEB4, 2, 30,        48,         "D04P key=0xff0a fps: 30 -> 48"),
        (0x11F90AE38, 2, 131,       130,        "D04P key=0xff0b lid: 131 -> 130"),
        (0x11F90AE3C, 2, 60,        48,         "D04P key=0xff0b fps: 60 -> 48"),
        (0x11F90AE40, 2, 0x7858,    0x7B28,     "D04P key=0xff0b p4 lo16 -> is_5k8_43 E-Stab"),
        (0x11F3B94E8, 2, 39,        17,         "D04P tag=1278 rc: 39 -> 17 (5760x4320)"),
        (0x11E996350, 2, 0xAD90,    0xADE0,     "D08P #9 RCP 4588 p1 lo16 -> 0x11e8aade0 (116M,64K,40M,64M)"),
        (0x11E8C5424, 2, 4736,      5760,       "D08P #9 RCP 4588 p0 width:  4736 -> 5760"),
        (0x11E8C5428, 2, 3552,      4320,       "D08P #9 RCP 4588 p0 height: 3552 -> 4320"),
        (0x11E8C5460, 2, 74,        90,         "D08P #9 RCP 4588 p0 core0 MB-rows: 74 -> 90"),
        (0x11E8C5468, 2, 74,        90,         "D08P #9 RCP 4588 p0 core1 MB-rows: 74 -> 90"),
        (0x11E8C546C, 2, 21904,     32400,      "D08P #9 RCP 4588 p0 core1 start MB: 21904 -> 32400"),
        (0x11E8C5470, 2, 74,        90,         "D08P #9 RCP 4588 p0 core2 MB-rows: 74 -> 90"),
        (0x11E8C5474, 2, 43808,     64800,      "D08P #9 RCP 4588 p0 core2 start MB: 43808 -> 64800"),
        (0x11E95327C, 4, 44000000,  65000000,   "D08P #1 RCP 4588 0x74c +0x4cc: 44M -> 65M"),
        (0x11E9534DC, 2, 1536,      1920,       "D08P #1 RCP 4588 0x74c tile0_w: 1536 -> 1920"),
        (0x11E9534E0, 2, 3552,      4320,       "D08P #1 RCP 4588 0x74c tile0_h: 3552 -> 4320"),
        (0x11E9534E4, 2, 1632,      1920,       "D08P #1 RCP 4588 0x74c tile1_w: 1632 -> 1920"),
        (0x11E9534E8, 2, 3552,      4320,       "D08P #1 RCP 4588 0x74c tile1_h: 3552 -> 4320"),
        (0x11E9534EC, 2, 1568,      1920,       "D08P #1 RCP 4588 0x74c tile2_w: 1568 -> 1920"),
        (0x11E9534F0, 2, 3552,      4320,       "D08P #1 RCP 4588 0x74c tile2_h: 3552 -> 4320"),
        (0x11E8AAA8E, 2, 0x01F0,    0x0400,     "D08P #10 RCP 4588 pool2 refbuf hi16: 31M -> 64M"),
    ] + D08P_TILE11_5K8_SYM,

    "og-4k-43-60p": D04P_KEYS_PIPE11_60P + [
        (0x11F3B8E58, 2, 36,        32,         "D04P tag=1247 rc: 36 -> 32 (3840x2880)"),
        (0x11F3B8E68, 2, 4558,      4557,       "D04P tag=1247 rcp2: 4558 -> 4557"),
        (0x11E8C95C4, 2, 5952,      3840,       "D08P #9 RCP 4557 p0 width:  5952 -> 3840"),
        (0x11E8C95C8, 2, 2512,      2880,       "D08P #9 RCP 4557 p0 height: 2512 -> 2880"),
        (0x11E8C9600, 2, 52,        60,         "D08P #9 RCP 4557 p0 core0 MB-rows: 52 -> 60"),
        (0x11E8C9608, 2, 52,        60,         "D08P #9 RCP 4557 p0 core1 MB-rows: 52 -> 60"),
        (0x11E8C960C, 2, 19344,     14400,      "D08P #9 RCP 4557 p0 core1 start MB: 19344 -> 14400"),
        (0x11E8C9610, 2, 53,        60,         "D08P #9 RCP 4557 p0 core2 MB-rows: 53 -> 60"),
        (0x11E8C9614, 2, 38688,     28800,      "D08P #9 RCP 4557 p0 core2 start MB: 38688 -> 28800"),
        (0x11E951C98, 4, 39000000,  29000000,   "D08P #1 RCP 4557 0x74c +0x4cc: 39M -> 29M"),
        (0x11E951EF8, 2, 2016,      1280,       "D08P #1 RCP 4557 0x74c tile0_w: 2016 -> 1280"),
        (0x11E951EFC, 2, 2512,      2880,       "D08P #1 RCP 4557 0x74c tile0_h: 2512 -> 2880"),
        (0x11E951F00, 2, 2016,      1280,       "D08P #1 RCP 4557 0x74c tile1_w: 2016 -> 1280"),
        (0x11E951F04, 2, 2512,      2880,       "D08P #1 RCP 4557 0x74c tile1_h: 2512 -> 2880"),
        (0x11E951F08, 2, 1920,      1280,       "D08P #1 RCP 4557 0x74c tile2_w: 1920 -> 1280"),
        (0x11E951F0C, 2, 2512,      2880,       "D08P #1 RCP 4557 0x74c tile2_h: 2512 -> 2880"),
        (0x11E9A0328, 2, 63,        40,         "D08P #11 RCP 4557 col_ctu[0]: 63 -> 40 (1280px)"),
        (0x11E9A032A, 2, 63,        40,         "D08P #11 RCP 4557 col_ctu[1]: 63 -> 40 (1280px)"),
        (0x11E99A7D8, 2, 0x063E,    0x0704,     "D08P #11 RCP 4557 row_ctu ptr lo16: 2512 -> 2880"),
        (0x11E9A26B8, 2, 2016,      1280,       "D08P #11 RCP 4557 tile_geom c0 w: 2016 -> 1280"),
        (0x11E9A26BC, 2, 2512,      2880,       "D08P #11 RCP 4557 tile_geom c0 h: 2512 -> 2880"),
        (0x11E9A26C0, 2, 5952,      3840,       "D08P #11 RCP 4557 tile_geom c0 fw: 5952 -> 3840"),
        (0x11E9A26C4, 2, 2512,      2880,       "D08P #11 RCP 4557 tile_geom c0 fh: 2512 -> 2880"),
        (0x11E9A26D8, 2, 2016,      1280,       "D08P #11 RCP 4557 tile_geom c1 x: 2016 -> 1280"),
        (0x11E9A26E0, 2, 2016,      1280,       "D08P #11 RCP 4557 tile_geom c1 w: 2016 -> 1280"),
        (0x11E9A26E4, 2, 2512,      2880,       "D08P #11 RCP 4557 tile_geom c1 h: 2512 -> 2880"),
        (0x11E9A26E8, 2, 5952,      3840,       "D08P #11 RCP 4557 tile_geom c1 fw: 5952 -> 3840"),
        (0x11E9A26EC, 2, 2512,      2880,       "D08P #11 RCP 4557 tile_geom c1 fh: 2512 -> 2880"),
        (0x11E9A2700, 2, 4032,      2560,       "D08P #11 RCP 4557 tile_geom c2 x: 4032 -> 2560"),
        (0x11E9A2708, 2, 1920,      1280,       "D08P #11 RCP 4557 tile_geom c2 w: 1920 -> 1280"),
        (0x11E9A270C, 2, 2512,      2880,       "D08P #11 RCP 4557 tile_geom c2 h: 2512 -> 2880"),
        (0x11E9A2710, 2, 5952,      3840,       "D08P #11 RCP 4557 tile_geom c2 fw: 5952 -> 3840"),
        (0x11E9A2714, 2, 2512,      2880,       "D08P #11 RCP 4557 tile_geom c2 fh: 2512 -> 2880"),
        (0x11E9A4AD0, 2, 2016,      1280,       "D08P #11 RCP 4557 tile_sz c0 w: 2016 -> 1280"),
        (0x11E9A4AD4, 2, 2512,      2880,       "D08P #11 RCP 4557 tile_sz c0 h: 2512 -> 2880"),
        (0x11E9A4AD8, 2, 2016,      1280,       "D08P #11 RCP 4557 tile_sz c1 w: 2016 -> 1280"),
        (0x11E9A4ADC, 2, 2512,      2880,       "D08P #11 RCP 4557 tile_sz c1 h: 2512 -> 2880"),
        (0x11E9A4AE0, 2, 1920,      1280,       "D08P #11 RCP 4557 tile_sz c2 w: 1920 -> 1280"),
        (0x11E9A4AE4, 2, 2512,      2880,       "D08P #11 RCP 4557 tile_sz c2 h: 2512 -> 2880"),
    ],

    "og-3k3-60p": D04P_KEYS_PIPE11_60P + [
        (0x11F3B1D48, 2, 0,         4,          "D04P tag=768 f1: 0 -> 4 (59.94p)"),
        (0x11F3B1D4C, 2, 16,        8,          "D04P tag=768 f2: 16 -> 8 (59.94p)"),
        (0x11F3B1D60, 2, 4,         9,          "D04P tag=768 rc: 4 -> 9 (3328x2496)"),
        (0x11F3B1D6C, 2, 4355,      4194,       "D04P tag=768 rcp1: 4355 -> 4194 (stock 3.3K 59.94p)"),
        (0x11F3B1D70, 2, 4355,      4195,       "D04P tag=768 rcp2: 4355 -> 4195 (stock 3.3K 50.00p)"),
        (0x11F3B1D78, 2, 72,        70,         "D04P tag=768 f14: 72 -> 70"),
    ],

    "og-5k8-60p-666": D04P_KEYS_PIPE16_60P + [
        (0x11DA59860, 4, 0x2A020022, 0x321D0022, "encoder clk gate: orr w2, w1, #8 (allow >480MHz)"),
        (0x11DA59830, 4, 0x52800102, 0x528001E2, "encoder clk sel: >480MHz 0x8(600)->0xF(666MHz)"),
        (0x11F3B94AC, 2, 39,         17,         "D04P tag=1277 rc: 39 -> 17 (5760x4320)"),
        (0x11F3B94BC, 2, 4586,       4585,       "D04P tag=1277 rcp2: 4586 -> 4585"),
        (0x11E996308, 2, 0xAC10,     0xAC60,     "D08P #9 RCP 4585 p1 lo16 -> 0x11e8aac60 (108M,64K,40M,64M)"),
        (0x11E8C5540, 2, 600,        666,        "D08P #9 RCP 4585 p0 clk: 600 -> 666"),
        (0x11E8C5544, 2, 4736,       5760,       "D08P #9 RCP 4585 p0 width:  4736 -> 5760"),
        (0x11E8C5548, 2, 3552,       4320,       "D08P #9 RCP 4585 p0 height: 3552 -> 4320"),
        (0x11E8C5580, 2, 74,         90,         "D08P #9 RCP 4585 p0 core0 MB-rows: 74 -> 90"),
        (0x11E8C5588, 2, 74,         90,         "D08P #9 RCP 4585 p0 core1 MB-rows: 74 -> 90"),
        (0x11E8C558C, 2, 21904,      32400,      "D08P #9 RCP 4585 p0 core1 start MB: 21904 -> 32400"),
        (0x11E8C5590, 2, 74,         90,         "D08P #9 RCP 4585 p0 core2 MB-rows: 74 -> 90"),
        (0x11E8C5594, 2, 43808,      64800,      "D08P #9 RCP 4585 p0 core2 start MB: 43808 -> 64800"),
        (0x11E9539C8, 4, 44000000,   65000000,   "D08P #1 RCP 4585 0x74c +0x4cc: 44M -> 65M"),
        (0x11E953C28, 2, 1536,       1920,       "D08P #1 RCP 4585 0x74c tile0_w: 1536 -> 1920"),
        (0x11E953C2C, 2, 3552,       4320,       "D08P #1 RCP 4585 0x74c tile0_h: 3552 -> 4320"),
        (0x11E953C30, 2, 1632,       1920,       "D08P #1 RCP 4585 0x74c tile1_w: 1632 -> 1920"),
        (0x11E953C34, 2, 3552,       4320,       "D08P #1 RCP 4585 0x74c tile1_h: 3552 -> 4320"),
        (0x11E953C38, 2, 1568,       1920,       "D08P #1 RCP 4585 0x74c tile2_w: 1568 -> 1920"),
        (0x11E953C3C, 2, 3552,       4320,       "D08P #1 RCP 4585 0x74c tile2_h: 3552 -> 4320"),
        (0x11E8AA926, 2, 0x01F0,     0x0400,     "D08P #10 RCP 4585 pool2 refbuf hi16: 31M -> 64M"),
    ] + D08P_TILE11_5K8_SYM,

    "og-5k8-60p-asym": D04P_KEYS_PIPE16_60P + [
        (0x11F3B8FC0, 2, 2,          17,         "D04P tag=1256 rc: 2 -> 17 (5760x4320)"),
        (0x11F3B8FD0, 2, 4540,       4539,       "D04P tag=1256 rcp2: 4540 -> 4539"),
        (0x11E995EB8, 2, 0xAC40,     0xAC60,     "D08P #9 RCP 4539 p1 lo16 -> 0x11e8aac60 (108M,64K,40M,64M)"),
        (0x11E8C9140, 2, 600,        666,        "D08P #9 RCP 4539 p0 clk: 600 -> 666"),
        (0x11E8C9144, 2, 5888,       5760,       "D08P #9 RCP 4539 p0 width:  5888 -> 5760"),
        (0x11E8C9148, 2, 3312,       4320,       "D08P #9 RCP 4539 p0 height: 3312 -> 4320"),
        (0x11E8C9180, 2, 69,         90,         "D08P #9 RCP 4539 p0 core0 MB-rows: 69 -> 90"),
        (0x11E8C9188, 2, 69,         90,         "D08P #9 RCP 4539 p0 core1 MB-rows: 69 -> 90"),
        (0x11E8C918C, 2, 25392,      32400,      "D08P #9 RCP 4539 p0 core1 start MB: 25392 -> 32400"),
        (0x11E8C9190, 2, 69,         90,         "D08P #9 RCP 4539 p0 core2 MB-rows: 69 -> 90"),
        (0x11E8C9194, 2, 50784,      64800,      "D08P #9 RCP 4539 p0 core2 start MB: 50784 -> 64800"),
        (0x11E957B74, 4, 51000000,   65000000,   "D08P #1 RCP 4539 0x74c +0x4cc: 51M -> 65M"),
        (0x11E957DD4, 2, 1920,       2048,       "D08P #1 RCP 4539 0x74c tile0_w: 1920 -> 2048"),
        (0x11E957DD8, 2, 3312,       4320,       "D08P #1 RCP 4539 0x74c tile0_h: 3312 -> 4320"),
        (0x11E957DDC, 2, 2016,       2048,       "D08P #1 RCP 4539 0x74c tile1_w: 2016 -> 2048"),
        (0x11E957DE0, 2, 3312,       4320,       "D08P #1 RCP 4539 0x74c tile1_h: 3312 -> 4320"),
        (0x11E957DE4, 2, 1952,       1664,       "D08P #1 RCP 4539 0x74c tile2_w: 1952 -> 1664"),
        (0x11E957DE8, 2, 3312,       4320,       "D08P #1 RCP 4539 0x74c tile2_h: 3312 -> 4320"),
        (0x11E8AA93E, 2, 0x0240,     0x0400,     "D08P #10 RCP 4539 pool2 refbuf hi16: 36M -> 64M"),
        (0x11E9A02E6, 2, 60,         64,         "D08P #11 RCP 4539 col_ctu[0]: 60 -> 64 (2048px)"),
        (0x11E9A02E8, 2, 63,         64,         "D08P #11 RCP 4539 col_ctu[1]: 63 -> 64 (2048px; last=52=1664px)"),
        (0x11E99A698, 2, 0x084E,     0x0B24,     "D08P #11 RCP 4539 row_ctu ptr lo16: 3312 -> 4320"),
        (0x11E9A2578, 2, 1920,       2048,       "D08P #11 RCP 4539 tile_geom c0 w: 1920 -> 2048"),
        (0x11E9A257C, 2, 3312,       4320,       "D08P #11 RCP 4539 tile_geom c0 h: 3312 -> 4320"),
        (0x11E9A2580, 2, 5888,       5760,       "D08P #11 RCP 4539 tile_geom c0 fw: 5888 -> 5760"),
        (0x11E9A2584, 2, 3312,       4320,       "D08P #11 RCP 4539 tile_geom c0 fh: 3312 -> 4320"),
        (0x11E9A2598, 2, 1920,       2048,       "D08P #11 RCP 4539 tile_geom c1 x: 1920 -> 2048"),
        (0x11E9A25A0, 2, 2016,       2048,       "D08P #11 RCP 4539 tile_geom c1 w: 2016 -> 2048"),
        (0x11E9A25A4, 2, 3312,       4320,       "D08P #11 RCP 4539 tile_geom c1 h: 3312 -> 4320"),
        (0x11E9A25A8, 2, 5888,       5760,       "D08P #11 RCP 4539 tile_geom c1 fw: 5888 -> 5760"),
        (0x11E9A25AC, 2, 3312,       4320,       "D08P #11 RCP 4539 tile_geom c1 fh: 3312 -> 4320"),
        (0x11E9A25C0, 2, 3936,       4096,       "D08P #11 RCP 4539 tile_geom c2 x: 3936 -> 4096"),
        (0x11E9A25C8, 2, 1952,       1664,       "D08P #11 RCP 4539 tile_geom c2 w: 1952 -> 1664"),
        (0x11E9A25CC, 2, 3312,       4320,       "D08P #11 RCP 4539 tile_geom c2 h: 3312 -> 4320"),
        (0x11E9A25D0, 2, 5888,       5760,       "D08P #11 RCP 4539 tile_geom c2 fw: 5888 -> 5760"),
        (0x11E9A25D4, 2, 3312,       4320,       "D08P #11 RCP 4539 tile_geom c2 fh: 3312 -> 4320"),
        (0x11E9A4A90, 2, 1920,       2048,       "D08P #11 RCP 4539 tile_sz c0 w: 1920 -> 2048"),
        (0x11E9A4A94, 2, 3312,       4320,       "D08P #11 RCP 4539 tile_sz c0 h: 3312 -> 4320"),
        (0x11E9A4A98, 2, 2016,       2048,       "D08P #11 RCP 4539 tile_sz c1 w: 2016 -> 2048"),
        (0x11E9A4A9C, 2, 3312,       4320,       "D08P #11 RCP 4539 tile_sz c1 h: 3312 -> 4320"),
        (0x11E9A4AA0, 2, 1952,       1664,       "D08P #11 RCP 4539 tile_sz c2 w: 1952 -> 1664"),
        (0x11E9A4AA4, 2, 3312,       4320,       "D08P #11 RCP 4539 tile_sz c2 h: 3312 -> 4320"),
    ],
}


# ---------- ARM64 mini-assembler for Cave 1, Cave 2, and Open Gate D03P hooks ----------
def enc_b(from_va, to_va):
    return 0x14000000 | (((to_va - from_va) // 4) & 0x03FFFFFF)


def enc_bl(from_va, to_va):
    return 0x94000000 | (((to_va - from_va) // 4) & 0x03FFFFFF)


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


def enc_movz_w(rd, imm16):
    return 0x52800000 | ((imm16 & 0xFFFF) << 5) | rd


def enc_cmp_w_imm(rn, imm12):
    assert 0 <= imm12 < 4096
    return 0x7100001F | (imm12 << 10) | (rn << 5)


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
        assert 0 <= off < 0x8000, f"Cave 1 q_off out of range: {off:#x}"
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
        enc_ldr_lit_x(1, cave_va + 0x08, qbase_va),      # ldr x1, .qbase (0x10FA0B048)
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
    blob = b"".join(struct.pack("<I", w) for w in insns) + struct.pack("<Q", CAVE1_QBASE) + bytes(qtbl) + bytes(atbl)
    assert len(blob) <= (0x11DC694E0 - cave_va), f"Cave 1 overflow: {len(blob)}B"
    return blob


def build_cave2_blob(ui_entries, cave_va=0x11FEC2540, ret_va=0x11FE877D0):
    """Build Cave 2 UI runtime fixer supporting fps, bitrate, ic, lv_sid (+0x04), box_sid (+0x0e)."""
    assert len(ui_entries) >= 1
    f5base_va = cave_va + 0x98
    p2base_va = cave_va + 0xA0
    utbl_va = cave_va + 0xA8
    guard_off = (len(ui_entries) - 1) * 16
    done_va = cave_va + 0x94
    uloop_va = cave_va + 0x24
    unext_va = cave_va + 0x8C
    insns = [
        enc_ldr_lit_x(6, cave_va + 0x00, f5base_va),             # +0x00: ldr x6, .f5210_base
        enc_adr(8, cave_va + 0x04, utbl_va),                     # +0x04: adr x8, .uitbl
        0x79400104 | ((guard_off // 2) << 10),                   # +0x08: ldrh w4, [x8, #guard_off]
        0x8B0400C4,                                              # +0x0C: add x4, x6, x4
        0x79403884,                                              # +0x10: ldrh w4, [x4, #0x1c]
        0x79400109 | (((guard_off + 10) // 2) << 10),            # +0x14: ldrh w9, [x8, #guard_off+10]
        0x6B09009F,                                              # +0x18: cmp w4, w9
        enc_bcond(0, cave_va + 0x1C, done_va),                   # +0x1C: b.eq .done
        enc_ldr_lit_x(7, cave_va + 0x20, p2base_va),             # +0x20: ldr x7, .p2_base
        0x79400104,                                              # +0x24: .uloop: ldrh w4, [x8, #0]
        enc_tbnz(4, 15, cave_va + 0x28, done_va),                # +0x28: tbnz w4, #15, .done
        0x8B0400C4,                                              # +0x2C: add x4, x6, x4
        0x79400089,                                              # +0x30: ldrh w9, [x4, #0]
        0x79400904,                                              # +0x34: ldrh w4, [x8, #4]
        0x6B04013F,                                              # +0x38: cmp w9, w4
        enc_bcond(1, cave_va + 0x3C, unext_va),                  # +0x3C: b.ne .unext
        0x79400509,                                              # +0x40: ldrh w9, [x8, #2]
        0x8B0900E9,                                              # +0x44: add x9, x7, x9
        0x79400D04,                                              # +0x48: ldrh w4, [x8, #6]
        0x79000D24,                                              # +0x4C: strh w4, [x9, #6]
        0x79401104,                                              # +0x50: ldrh w4, [x8, #8]
        enc_cbz_w(4, cave_va + 0x54, cave_va + 0x5C),            # +0x54: cbz w4, .skip_br
        0x79001124,                                              # +0x58: strh w4, [x9, #8]
        0x79400109,                                              # +0x5C: .skip_br: ldrh w9, [x8, #0]
        0x8B0900C9,                                              # +0x60: add x9, x6, x9
        0x79400D04,                                              # +0x64: ldrh w4, [x8, #6]
        0x79002D24,                                              # +0x68: strh w4, [x9, #0x16]
        0x79401504,                                              # +0x6C: ldrh w4, [x8, #10]
        0x79003924,                                              # +0x70: strh w4, [x9, #0x1c]
        0x79401904,                                              # +0x74: ldrh w4, [x8, #12]
        enc_cbz_w(4, cave_va + 0x78, cave_va + 0x80),            # +0x78: cbz w4, .skip_lv
        0x79000924,                                              # +0x7C: strh w4, [x9, #4]
        0x79401D04,                                              # +0x80: .skip_lv: ldrh w4, [x8, #14]
        enc_cbz_w(4, cave_va + 0x84, unext_va),                  # +0x84: cbz w4, .unext
        0x79001D24,                                              # +0x88: strh w4, [x9, #0x0e]
        0x91004108,                                              # +0x8C: .unext: add x8, x8, #16
        enc_b(cave_va + 0x90, uloop_va),                         # +0x90: b .uloop
        enc_b(done_va, ret_va),                                  # +0x94: .done: b ret_va
    ]
    assert cave_va + len(insns) * 4 == f5base_va
    utbl = b"".join(struct.pack("<8H", *e) for e in ui_entries) + struct.pack("<H", 0xFFFF)
    if len(utbl) % 4:
        utbl += b"\x00\x00"
    blob = b"".join(struct.pack("<I", w) for w in insns) + struct.pack("<QQ", 0x1220F5210, 0x1220F8450) + utbl
    assert len(blob) <= (0x11FEC27F0 - cave_va), f"Cave 2 overflow: {len(blob)}B"
    return blob


def build_drive_key_stub(selected_keys, stub_va=0x11DC69500, ret_va=0x11DE8E9C0, get_qid_va=0x11DC80A50):
    """QID-aware res=9 drive-key dispatcher in Cave 1 (keeps stock 5.8K 29.97p 100% intact)."""
    qid_keys = [
        (0x0089, 0xFF0A, "og-5k8-48p-drb"),
        (0x008A, 0xFF04, "og-4k-43-60p"),
        (0x008B, 0xFF04, "og-3k3-60p"),
        (0x008C, 0xFF0C, "og-5k8-60p-666"),
        (0x015A, 0xFF0C, "og-5k8-60p-asym"),
    ]
    active = [(q, dk) for q, dk, mk in qid_keys if mk in selected_keys]
    c = stub_va
    insns = [
        0xA9BE07E0,                  # stp x0, x1, [sp, #-32]!
        0xA9017BE2,                  # stp x2, x30, [sp, #16]
        enc_bl(c + 0x08, get_qid_va),
        0x2A0003F6,                  # mov w22, w0
        0xA9417BE2,                  # ldp x2, x30, [sp, #16]
        0xA8C207E0,                  # ldp x0, x1, [sp], #32
    ]
    n_cases = len(active)
    fallback_off = 0x18 + n_cases * 8
    set_base_off = fallback_off + 20  # 5 insns in fallback (cmp, mov, mov, csel, b)
    for i, (qid, _) in enumerate(active):
        insns.append(enc_cmp_w_imm(22, qid))
        insns.append(enc_bcond(0, c + 0x18 + i * 8 + 4, c + set_base_off + i * 8))
    insns.extend([
        0x7100003F,                                     # cmp w1, #0 (stock res=9)
        0x52800D56,                                     # mov w22, #0x6a
        0x52800C01,                                     # mov w1, #0x60
        0x1A8102D6,                                     # csel w22, w22, w1, eq
        enc_b(c + fallback_off + 16, ret_va),
    ])
    for i, (_, dk) in enumerate(active):
        off = set_base_off + i * 8
        insns.append(enc_movz_w(22, dk))
        insns.append(enc_b(c + off + 4, ret_va))
    assert len(insns) * 4 <= 0x80, f"Drive key stub overflow: {len(insns)*4}B"
    return b"".join(struct.pack("<I", w) for w in insns)


def build_icm19_stub(selected_keys, stub_va=0x11DC69580, ret_va=0x11DDA2B94, get_qid_va=0x11DC80A50):
    """QID-aware video pipeline case19 dispatcher (3840x2880 for 4K, 3328x2496 for 3.3K, else 5760x4320)."""
    cases = []
    if "og-4k-43-60p" in selected_keys:
        cases.append((0x008A, 3840, 2880))
    if "og-3k3-60p" in selected_keys:
        cases.append((0x008B, 3328, 2496))
    c = stub_va
    insns = [
        0xA9BE0BE1,                  # stp x1, x2, [sp, #-32]!
        0xA9017BE0,                  # stp x0, x30, [sp, #16]
        enc_bl(c + 0x08, get_qid_va),
        0x2A0003E3,                  # mov w3, w0
        0xF9400FFE,                  # ldr x30, [sp, #24]
        0xA8C20BE1,                  # ldp x1, x2, [sp], #32
    ]
    n_cases = len(cases)
    default_off = 0x18 + n_cases * 8
    set_base_off = default_off + 16  # 4 insns in default (mov w, str, mov h, b ret)
    for i, (qid, _, _) in enumerate(cases):
        insns.append(enc_cmp_w_imm(3, qid))
        insns.append(enc_bcond(0, c + 0x18 + i * 8 + 4, c + set_base_off + i * 16))
    insns.extend([
        enc_movz_w(0, 5760),
        0xB9000020,                  # str w0, [x1]
        enc_movz_w(0, 4320),
        enc_b(c + default_off + 12, ret_va),
    ])
    for i, (_, w, h) in enumerate(cases):
        off = set_base_off + i * 16
        insns.extend([
            enc_movz_w(0, w),
            0xB9000020,
            enc_movz_w(0, h),
            enc_b(c + off + 12, ret_va),
        ])
    assert len(insns) * 4 <= 0x80, f"ICM19 stub overflow: {len(insns)*4}B"
    return b"".join(struct.pack("<I", w) for w in insns)


def str_diff_patches(va, old_s, new_s, label):
    assert len(old_s) == len(new_s), f"string length mismatch for {label}: {len(old_s)} != {len(new_s)}"
    out = []
    for idx, (a, b) in enumerate(zip(old_s, new_s)):
        if a != b:
            out.append((va + idx * 2, 2, ord(a), ord(b), f"{label}: {a!r}->{b!r}"))
    return out


def discover_runtime_ui(modes_sel, hw_map):
    p2_by_qid = {}
    for idx in range(235, 300):
        pa = 0x4220F8450 + idx * 0x12
        p2_by_qid[hw_map[pa]] = (pa, idx)
    f5_by_qid = {}
    for idx in range(241, 305):
        pa = 0x4220F5210 + idx * 0x20
        f5_by_qid[hw_map[pa]] = (pa, idx)

    runtime_patches = []
    ui_entries_cave2 = []
    hfr_ui_modes = [m for m in modes_sel if m["ui_ref_qid"] is not None]
    # Primary guard entry LAST so fast-path guard flips after all other entries
    hfr_ui_modes.sort(key=lambda m: 1 if m["qid"] in (0x0138, 0x0141, 0x008C) else 0)

    for m in hfr_ui_modes:
        qid, ref_qid, stk_qid = m["qid"], m["ui_ref_qid"], m["ui_stk_qid"]
        for label, tbl, q in [("p2", p2_by_qid, qid), ("f5210", f5_by_qid, qid),
                              ("p2 ref", p2_by_qid, ref_qid), ("f5210 ref", f5_by_qid, ref_qid),
                              ("p2 stock-ref", p2_by_qid, stk_qid), ("f5210 stock-ref", f5_by_qid, stk_qid)]:
            if q not in tbl:
                raise RuntimeError(f"ABORT: QID 0x{q:04x} not found in live DRAM {label} scan window.")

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

        want_lv_sid = 0
        if m["f5_lv_sid"]:
            stk_lv, want_lv_sid = m["f5_lv_sid"]
            runtime_patches.append((f5_pa + 0x04, 2, stk_lv, want_lv_sid, f"DRAM f5210 QID 0x{qid:04x} ({m['label']}) LV icon sid"))

        want_box_sid = 0
        if m["f5_box_sid"]:
            stk_bx, want_box_sid = m["f5_box_sid"]
            runtime_patches.append((f5_pa + 0x0E, 2, stk_bx, want_box_sid, f"DRAM f5210 QID 0x{qid:04x} ({m['label']}) BOX icon sid"))

        ui_entries_cave2.append((
            f5_pa - 0x4220F5210,
            p2_pa - 0x4220F8450,
            qid,
            want_fps,
            want_br if (m["ui_patch_br"] and stk_br != want_br) else 0,
            want_ic,
            want_lv_sid,
            want_box_sid,
        ))
    return runtime_patches, ui_entries_cave2


def dedup_patches(patch_list):
    """Deduplicate identical (va, width, stock, patched) entries while preserving order and rejecting conflicts."""
    seen = {}
    out = []
    for va, width, stock, patched, desc in patch_list:
        key = (va, width)
        if key in seen:
            prev_s, prev_p, prev_d = seen[key]
            if (prev_s, prev_p) != (stock, patched):
                raise ValueError(
                    f"Conflicting patch at 0x{va:09x} ({width}B): ({prev_s:#x}->{prev_p:#x}) {prev_d!r} vs ({stock:#x}->{patched:#x}) {desc!r}"
                )
            continue
        seen[key] = (stock, patched, desc)
        out.append((va, width, stock, patched, desc))
    return out


def build_static_patch_plan(selected_keys, ui_entries_for_cave2=None):
    modes = [m for m in MODE_SPECS if m["key"] in selected_keys]
    if not modes:
        raise ValueError("ERROR: at least one mode must be selected.")

    has_5k1 = any(m["group"] == "5k1" for m in modes)
    has_5k4 = any(m["group"] == "5k4" for m in modes)
    has_og = any(m["group"] == "og" for m in modes)
    needs_drv9 = any(m["needs_drv9"] for m in modes)
    needs_icm19 = ("og-4k-43-60p" in selected_keys) or ("og-3k3-60p" in selected_keys)

    cold_patches = []
    if needs_drv9:
        cold_patches += SENSOR_DRV9_PATCHES
    if has_5k1:
        cold_patches += PIPELINE_5K1_PATCHES
    if has_5k4:
        cold_patches += PIPELINE_5K4_PATCHES
    for m in modes:
        if m["key"] in OPEN_GATE_PIPELINE:
            cold_patches += OPEN_GATE_PIPELINE[m["key"]]

    # Quality-table patches + track relative offsets from CAVE1_QBASE for Cave 1
    q_patches_rel = []
    FIELD_OFFS = [(0x08, "w2"), (0x0C, "fps"), (0x14, "mbps"), (0x18, "w6"), (0x28, "tag")]
    for m in modes:
        for (foff, fname), sv, tv in zip(FIELD_OFFS, m["stock"], m["target"]):
            if sv != tv:
                va = m["d01p_va"] + foff
                cold_patches.append((va, 2, sv, tv, f"QID 0x{m['qid']:04x} ({m['label']}) {fname}: {sv} -> {tv}"))
                q_patches_rel.append((va - CAVE1_QBASE, tv))

    # UI UTF-16LE strings
    if has_5k1:
        cold_patches += str_diff_patches(0x1200C2C90, "\u202a6K(3:2)\u202c\x00\x00", "\u202a5.1K(3:2)\u202c", "UI 5.1K cat str")
    if has_5k4:
        cold_patches += str_diff_patches(0x1200C2CD0, "\u202a5.9K(16:9)\u202c", "\u202a5.4K(16:9)\u202c", "UI 5.4K cat str")
    seen_short = set()
    for m in modes:
        cold_patches += str_diff_patches(m["str_va"], m["str_old"], m["str_new"], f"UI {m['label']} detail")
        if m["short_va"] and m["short_va"] not in seen_short:
            seen_short.add(m["short_va"])
            cold_patches += str_diff_patches(m["short_va"], m["short_old"], m["short_new"], "UI short res")

    # Allowlist prepend slots: 0x10F9B4B10 - N*12 .. 0x10F9B4B04
    n_modes = len(modes)
    alist_start = 0x10F9B4B10 - n_modes * 12
    alist_entries_rev = []
    for idx in range(n_modes - 1, -1, -1):
        m = modes[idx]
        slot_va = alist_start + idx * 12
        cold_patches.append((slot_va + 4, 2, 0x0000, 0x0006, f"allowlist[{idx}].cat ({m['label']}): 0 -> 6 (MOV)"))
        if m["freq"] != 0:
            cold_patches.append((slot_va + 8, 2, 0x0000, m["freq"], f"allowlist[{idx}].freq ({m['label']}): 0 -> {m['freq']}"))
        cold_patches.append((slot_va + 0, 2, 0x0000, m["qid"], f"allowlist[{idx}].qid ({m['label']}): 0 -> 0x{m['qid']:04x}"))
        alist_entries_rev.append((idx * 12, m["qid"], 6, m["freq"]))

    # Soft-reboot persistence: Cave 1 + Cave 2 + Open Gate stubs (all cold!)
    cave1_blob = build_cave1_blob(q_patches_rel, alist_entries_rev)
    cold_patches += blob_to_zero_cave_patches(0x11DC69080, cave1_blob, "persist cave1")

    if has_og:
        dk_blob = build_drive_key_stub(selected_keys)
        cold_patches += blob_to_zero_cave_patches(0x11DC69500, dk_blob, "og drive_key stub")
    if needs_icm19:
        icm_blob = build_icm19_stub(selected_keys)
        cold_patches += blob_to_zero_cave_patches(0x11DC69580, icm_blob, "og case19 stub")

    if ui_entries_for_cave2:
        cave2_blob = build_cave2_blob(ui_entries_for_cave2)
        cold_patches += blob_to_zero_cave_patches(0x11FEC2540, cave2_blob, "UI persist cave2")

    # Atomic live hook flips LAST (caves must already be coherent in RAM!)
    new_lo16 = alist_start & 0xFFFF
    live_hooks = [
        (0x11DC503B8, 2, 0x4B10, new_lo16, f"allowlist ptr lo16: 0x4B10 -> 0x{new_lo16:04x} [atomic 16b]"),
        (0x11D75B468, 2, 0x4B10, new_lo16, f"menu-builder allowlist ptr lo16: 0x4B10 -> 0x{new_lo16:04x} [atomic 16b]"),
        (0x11DC50318, 4, 0x14000004, 0x1400635A, "allowlist loader hook: b 0x11dc69080 [atomic 16b]"),
    ]
    if ui_entries_for_cave2:
        live_hooks.append((0x11FE877C4, 4, 0x14000003, 0x1400EB5F, "UI table lookup hook: b 0x11fec2540 [atomic 16b]"))
    if has_og:
        live_hooks.append((0x11DE8E9B4, 4, 0x52800D56, enc_b(0x11DE8E9B4, 0x11DC69500), "res=9 drive-key hook: b 0x11dc69500"))
    if needs_icm19:
        live_hooks.append((0x11DDA2CA0, 4, 0x5282D000, enc_b(0x11DDA2CA0, 0x11DC69580), "video pipeline case19 hook: b 0x11dc69580"))

    all_patches = dedup_patches(cold_patches) + dedup_patches(live_hooks)
    return modes, all_patches, alist_start


def extract_bytes(hw_map, pa, n):
    out = bytearray()
    for off in range(0, n, 2):
        out += struct.pack("<H", hw_map[pa + off])
    return bytes(out)


def collect_write_pairs(ordered_patches, cur_vals, apply_mode=True):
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


def run_apply(cam, selected_keys, verify=False):
    cam.verify_target()
    selected_keys = list(selected_keys)
    modes_sel = [m for m in MODE_SPECS if m["key"] in selected_keys]
    if not modes_sel:
        print("No video modes selected.")
        return 1

    labels = ", ".join(m["label"] for m in modes_sel)
    drv9 = "ON" if any(m["needs_drv9"] for m in modes_sel) else "OFF"
    print(f"=== Video Modes: {len(modes_sel)} modes [{labels}] | drv9={drv9} ===")

    print("[1/3] Verifying FW 1.8 live DRAM anchors & UI tables...")
    need_ui = any(m["ui_ref_qid"] is not None or m["f5_lv_sid"] or m["f5_box_sid"] for m in modes_sel)
    all_anchors = list(ANCHORS)

    scan_addrs = []
    for va, exp_hex, _ in all_anchors:
        for off in range(0, len(bytes.fromhex(exp_hex)), 2):
            scan_addrs.append(va + VA_TO_PA + off)
    if need_ui:
        for idx in range(235, 300):
            pa = 0x4220F8450 + idx * 0x12
            scan_addrs += [pa, pa + 6, pa + 8]
        for idx in range(241, 305):
            pa = 0x4220F5210 + idx * 0x20
            scan_addrs += [pa, pa + 0x04, pa + 0x0E, pa + 0x16, pa + 0x1C]

    hw_scan = cam.read_pa_u16_map(scan_addrs)
    for va, exp_hex, desc in all_anchors:
        exp = bytes.fromhex(exp_hex)
        got = extract_bytes(hw_scan, va + VA_TO_PA, len(exp))
        if got != exp:
            raise RuntimeError(f"ABORT: anchor mismatch ({desc}) at PA 0x{va+VA_TO_PA:09x}: got {got.hex()}, exp {exp_hex}")

    runtime_patches, ui_entries_cave2 = discover_runtime_ui(modes_sel, hw_scan) if need_ui else ([], [])
    _, all_static, _ = build_static_patch_plan(
        {m["key"] for m in modes_sel},
        ui_entries_for_cave2=ui_entries_cave2,
    )
    live_patches = [(va + VA_TO_PA, w, s, p, d) for va, w, s, p, d in all_static] + runtime_patches
    live_patches = dedup_patches(live_patches)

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

    print(f"[2/3] Applying {len(modes_sel)} modes...")
    scalar_pairs = collect_write_pairs(live_patches, cur_vals, True)
    if scalar_pairs:
        t0 = time.monotonic()
        cam.write16_pairs([(pa - VA_TO_PA, v16) for pa, v16 in scalar_pairs])
        print(f"  Wrote {len(scalar_pairs)} scalar halfwords in {time.monotonic() - t0:.2f}s (caves first, atomic hooks last).")

    if verify:
        print("[3/3] Verifying readback (--verify)...")
        time.sleep(0.05)
        if scalar_pairs:
            ver = cam.read_pa_u16_map([p_addr for p_addr, _ in scalar_pairs])
            bad = [(hex(p), hex(ver.get(p, -1)), hex(v)) for p, v in scalar_pairs if ver.get(p) != v]
            if bad:
                raise RuntimeError(f"Video mode readback mismatch: {bad[:5]}")
    else:
        print("[3/3] Done (all writes ACKed status=0x00)!")

    print("SUCCESS! Extra video modes installed in volatile DRAM (MOV -> Rec Quality).")
    return 0


def offline_self_check():
    """Verify video-mode caves, patch deduplication, and anchor encodings offline (no USB)."""
    for va, exp_hex, desc in ANCHORS:
        raw = bytes.fromhex(exp_hex)
        assert len(raw) >= 2 and (len(raw) % 2) == 0, f"Bad anchor length: {desc}"

    fake_ui = [
        (0x100 + i * 0x20, 0x100 + i * 0x12, m["qid"], 0x1781, 0x1CD8, 1,
         m["f5_lv_sid"][1] if m["f5_lv_sid"] else 0,
         m["f5_box_sid"][1] if m["f5_box_sid"] else 0)
        for i, m in enumerate(MODE_SPECS)
        if m["ui_ref_qid"] is not None or m["f5_lv_sid"] or m["f5_box_sid"]
    ]
    _, all_patches, alist_start = build_static_patch_plan(set(ALL_KEYS), ui_entries_for_cave2=fake_ui)
    assert len(all_patches) > 0
    print(
        f"[OK] Video modes offline check PASS: {len(MODE_SPECS)} standalone modes, "
        f"{len(ANCHORS)} anchors, {len(all_patches)} patches, alist=0x{alist_start:09x}!"
    )
    return 0


def main():
    ap = argparse.ArgumentParser(description="Lumix DC-GH7 (FW 1.8) 5.1K / 5.4K / Open Gate 4:3 Video Modes")
    ap.add_argument("--all", action="store_true", help="Install all 15 modes (5.1K 3:2 + 5.4K 16:9 + Open Gate 4:3)")
    ap.add_argument("--5k1", dest="use_5k1", action="store_true", help="Install all 6 5.1K 3:2 modes")
    ap.add_argument("--5k4", dest="use_5k4", action="store_true", help="Install all 4 5.4K 16:9 modes")
    ap.add_argument("--og", dest="use_og", action="store_true", help="Install all 5 standalone Open Gate 4:3 modes")
    ap.add_argument("--modes", nargs="+", choices=ALL_KEYS, default=[], help="Specific mode keys to install")
    ap.add_argument("--no-fast", action="store_true", help="Disable 1 KiB OP 0x5C USB bulk-DMA accelerator")
    ap.add_argument("--verify", action="store_true", help="Full readback verification")
    ap.add_argument("--offline-check", action="store_true", help="Verify patch plans and cave bounds offline (no USB)")
    ap.add_argument("--fd", type=int, default=None, help="USB file descriptor (Termux termux-usb)")
    ap.add_argument("--gap", type=int, default=20, help="OP 0x75 read gap in ms (default 20)")
    ap.add_argument("--no-wide", action="store_true", help="Disable wide OP 0x75 pair reads")
    ap.add_argument("termux_fd", nargs="?", type=int, default=None, help=argparse.SUPPRESS)

    args = ap.parse_args()
    if args.offline_check:
        raise SystemExit(offline_self_check())

    keys = list(args.modes)
    if args.all:
        keys = list(ALL_KEYS)
    else:
        if args.use_5k1:
            keys += [k for k in KEYS_5K1 if k not in keys]
        if args.use_5k4:
            keys += [k for k in KEYS_5K4 if k not in keys]
        if args.use_og:
            keys += [k for k in KEYS_OG if k not in keys]
    if not keys:
        keys = list(ALL_KEYS)

    usb_fd = args.fd
    if usb_fd is None and args.termux_fd is not None and is_usb_fd(args.termux_fd):
        usb_fd = args.termux_fd

    with LumixUSB(fd=usb_fd) as link:
        cam = Cam(link)
        cam.READ_GAP_MS = args.gap
        if not args.no_wide and args.no_fast:
            cam.detect_wide(sorted({(va & ~3) for va, _, _ in ANCHORS})[:6])
        with cam.fast_mode(enabled=not args.no_fast):
            rc = run_apply(cam, keys, verify=args.verify)
        print(f"[USB stats: {cam.stats}, wide={cam.wide}]")
        sys.exit(rc)


if __name__ == "__main__":
    main()
