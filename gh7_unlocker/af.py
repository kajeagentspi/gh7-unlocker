#!/usr/bin/env python3
"""
Lumix DC-GH7 (FW 1.8) — Non-Panasonic Autofocus / PDAF / Movie AF Patcher.

Strictly scoped to Lumix DC-GH7 Firmware 1.8 (volatile DRAM only).
Decoupled from `stabilization.py` — installs and reverts ONLY AF hooks via
the shared EL1 atomic engine (`atomic.py`) with its own cold-cave zone
(`0x11DDEEB28..0x11DDEEBC7`).

Features:
  - Removes the 14-lens Olympus PRO start-stop busy-wait (`Retarget=0`) so PDAF
    can re-target mid-flight.
  - Critically damped Mode 2 Movie AF proportional gain (`CAVE_AF_DAMP`, default
    w6=70 via `--af-damp 0..100`) for non-Panasonic lenses (~2.6x faster lock with
    0% overshoot; respects debug override and leaves Panasonic lenses stock).
  - Enables Mode 2 PDAF on 25mm f/1.2 PRO (`0x1028`), AF-C fast-track & step-clamp
    relaxation (Sigma + Olympus 7-14 PRO / 14-42 EZ), and >60fps Sigma AF.
  - Video AF speed (`CAVE_VIDEO_SPD`): passes 0=uncapped stock lenses (e.g. 40-150 PRO)
    through without throttling while lifting capped lenses (e.g. 4.5%) to 37.5% of
    1x base stills max (`--keep-video-cap` to disable). Leaves Panasonic lenses stock.
  - Opt-in `--vcm2x` (OFF by default): 2.00x dual-VCM speed mode for 40-150 f/2.8 PRO.
  - Opt-in `--aggressive-af` (OFF by default): raw un-damped Mode 2, Mode 3->2 force,
    PredJump, and 7 CDAF/DFD peak-overshoot scan hooks.
"""

import argparse
import struct
import sys
import time
import zlib

from .atomic import (
    ATOMIC_ANCHORS,
    CTRL_MAGIC,
    NOP_INSN,
    RET_INSN,
    TRIG_ORIG32,
    TRIG_TGT32,
    TRIG_VA,
    TRIG_VALID_WORDS,
    anchor_vas as _anchor_vas,
    enc_adr,
    enc_b,
    enc_b_cond,
    enc_bl,
    enc_cbz,
    enc_cmp_imm,
    enc_cmp_reg,
    enc_csel32,
    enc_ldr_lit64,
    enc_ldr_uimm,
    enc_movz,
    ensure_atomic_engine,
    execute_atomic_batch,
    read_lens_summary,
    u32_from,
    usb_host_lock,
    verify_anchors_from,
)

try:
    from .usb import Cam, LumixUSB, is_usb_fd
except ImportError:
    Cam = None
    LumixUSB = None
    is_usb_fd = lambda _fd: False

# -----------------------------------------------------------------------------
# AF Cold RAM Zone (100% disjoint from atomic.py and stabilization.py)
#   0x11DDEEB28..0x11DDEEB2F : LIT_AF_LENS_CTRL (0x1179F84E0, 8B aligned)
#   0x11DDEEB30..0x11DDEEB9B : CAVE_VIDEO_SPD (27 insns)
#   0x11DDEEBA0..0x11DDEEBC7 : CAVE_AF_DAMP (10 insns)
#   0x11DDEEBD0..0x11DDEEBD3 : AF_CAVE_HASH (u32 CRC32 sentinel)
# -----------------------------------------------------------------------------
AF_ZONE_START    = 0x11DDEEB28
LIT_AF_LENS_CTRL = 0x11DDEEB28
CAVE_VIDEO_SPD   = 0x11DDEEB30
CAVE_AF_DAMP     = 0x11DDEEBA0
AF_DAMP_MOV_VA   = CAVE_AF_DAMP + 0x20
AF_CAVE_HASH_VA  = 0x11DDEEBD0
AF_ZONE_END      = 0x11DDEEBF8

DEFAULT_AF_DAMP = 70

# Runtime options (overridable via CLI)
keep_video_cap = False
aggressive_af = False
vcm2x_enable = False
af_damp_w6 = DEFAULT_AF_DAMP

# -----------------------------------------------------------------------------
# Live FW 1.8 Anchors
# -----------------------------------------------------------------------------
AF_ANCHORS = ATOMIC_ANCHORS + [
    (0x11D9D1908, "1300009060b644f9", "FW 1.8 PDAF lens-drive mode selector"),
    (0x11D972CF8, "411855b921020035", "FW 1.8 AF-C fast-track lens-list check"),
    (0x11D98923C, "001855b91f040071", "FW 1.8 high-fps AF gate"),
    (0x11D9C05D4, "815443f9251855b9", "FW 1.8 focus-step clamp gate"),
    (0x11DDEB3E0, "00000090000442f9", "FW 1.8 per-zoom lens max-speed entry"),
    (0x11DDEC118, "e0849f1701000000", "FW 1.8 lens-ctrl pointer literal"),
]

# -----------------------------------------------------------------------------
# AF Hook Catalog: (va, orig32, tgt32, group, desc)
# -----------------------------------------------------------------------------
AF_UNIVERSAL_HOOKS = [
    (0x11DDEC0D0, 0x90000000, 0x52800000, "af", "Retarget: adrp -> mov w0, #0 (disable 14-lens stop-and-wait)"),
    (0x11DDEC0D4, 0xF9408C01, 0xD65F03C0, "af", "Retarget: ldr  -> ret (frees 0x11DDEC0D8..FC cave)"),
    (0x11D9D1924, 0x54000120, NOP_INSN,   "af", "Oly25f1.2: enable Mode 2 PDAF for 0x1028 (25mm f/1.2 PRO)"),
    (0x11D972CF0, 0x90000001, 0x52800000, "af", "FastTrack: mov w0, #0 (enable AF-C fast track for Sigma + 7-14 PRO/14-42 EZ)"),
    (0x11D972CF4, 0xF946BC22, 0xD65F03C0, "af", "FastTrack: ret"),
    (0x11D974504, 0x54FFFC01, NOP_INSN,   "af", "FastTrack: skip duplicate 7-lens AF-C fast-track gate"),
    (0x11D9C05DC, 0x350003A5, enc_b(0x11D9C05DC, 0x11D9C0650), "af", "StepClamp: relax focus-step clamp on 7-14 PRO / 14-42 EZ"),
    (0x11D989244, 0x54FFF7C1, enc_b(0x11D989244, 0x11D98913C), "af", "Sigma>60fps: enable >60fps AF for Sigma lenses"),
    (0x11D9D1B48, 0x79794006, enc_b(0x11D9D1B48, CAVE_AF_DAMP), "af", "AFDamp: tuned Movie AF Mode 2 damping via CAVE_AF_DAMP"),
]

AF_VCM2X_HOOKS = [
    (0x11DDEC0D8, 0x52800000, 0x90000001, "af-vcm2x", "VCM2x: cave adrp x1, #0x11ddec000"),
    (0x11DDEC0DC, 0xB9407022, 0xF9408C21, "af-vcm2x", "VCM2x: cave ldr  x1, [x1, #0x118] (lens_ctrl)"),
    (0x11DDEC0E0, 0x350001A2, 0xB9407022, "af-vcm2x", "VCM2x: cave ldr  w2, [x1, #0x70] (maker_id)"),
    (0x11DDEC0E4, 0x7940E821, 0x350000C2, "af-vcm2x", "VCM2x: cave cbnz w2, #0x11ddec0fc"),
    (0x11DDEC0E8, 0x12820302, 0x7940E822, "af-vcm2x", "VCM2x: cave ldrh w2, [x1, #0x74] (lens_id)"),
    (0x11DDEC0EC, 0x0B020021, 0x52820403, "af-vcm2x", "VCM2x: cave mov  w3, #0x1020 (40-150 f/2.8 PRO)"),
    (0x11DDEC0F0, 0x12003C21, 0x6B03005F, "af-vcm2x", "VCM2x: cave cmp  w2, w3"),
    (0x11DDEC0F4, 0x71007C3F, 0x54000041, "af-vcm2x", "VCM2x: cave b.ne #0x11ddec0fc"),
    (0x11DDEC0F8, 0x540000E8, 0x531F7800, "af-vcm2x", "VCM2x: cave lsl  w0, w0, #1 (2.00x VCM)"),
    (0x11DDEC0FC, 0xD2800020, 0xD65F03C0, "af-vcm2x", "VCM2x: cave ret"),
    (0x11DDEB3FC, 0xD65F03C0, 0x14000337, "af-vcm2x", "VCM2x: per-zoom max speed -> b #0x11ddec0d8"),
]

AF_AGGRESSIVE_HOOKS = [
    (0x11D9D193C, 0x52800061, 0x52800041, "af-agg", "Mode2: force Mode 3 fallback -> Mode 2 relative"),
    (0x11D9D25E8, 0x54000048, 0x14000002, "af-agg", "Mode2: skip proportional damping [x26,#60] -> raw 100% w22"),
    (0x11D9DA468, 0x1A820002, 0x2A0003E2, "af-agg", "PDAF: force Panasonic predictive jump offset on non-Pana"),
    (0x11D984DD4, 0x54000060, 0x14000003, "af-agg", "Step2x: skip (w19+1)>>1 scan halving"),
    (0x11D9DAEC4, 0x1A9300B3, 0x2A0503F3, "af-agg", "Step2x: keep full 5 scan steps instead of 3"),
    (0x11D9836AC, 0xB9551801, 0x52800041, "af-agg", "PeakAF: direct peak-jump + safe /2"),
    (0x11D9DB208, 0x52800022, 0x52800042, "af-agg", "PDAF: continuous state #1 (1->2)"),
    (0x11D9DB430, 0x52800022, 0x52800042, "af-agg", "PDAF: continuous state #2 (1->2)"),
    (0x11D9DB4B0, 0x52800022, 0x52800042, "af-agg", "PDAF: continuous state #3 (1->2)"),
    (0x11D9DBB54, 0x540004A0, 0x14000025, "af-agg", "PDAF: force State 0x0C DFD/CDAF peak-overshoot scan"),
]

AF_VIDEO_HOOKS = [
    (0x11D9D1C88, 0x941065E2, enc_bl(0x11D9D1C88, CAVE_VIDEO_SPD), "af-video", "VideoVCM: smooth 37.5% damped Movie AF speed via CAVE_VIDEO_SPD"),
]

ALL_AF_HOOKS = AF_UNIVERSAL_HOOKS + AF_VCM2X_HOOKS + AF_AGGRESSIVE_HOOKS + AF_VIDEO_HOOKS


def active_hooks(af=True, af_video=None, af_aggressive=None, af_vcm2x=None, af_damp=None):
    if af_video is None:
        af_video = not keep_video_cap
    if af_aggressive is None:
        af_aggressive = aggressive_af
    if af_vcm2x is None:
        af_vcm2x = vcm2x_enable
    if af_damp is None:
        af_damp = af_damp_w6
    hooks = []
    if af:
        for h in AF_UNIVERSAL_HOOKS:
            if h[0] == 0x11D9D1B48 and af_damp == 0:
                continue
            hooks.append(h)
    if af_vcm2x:
        hooks += AF_VCM2X_HOOKS
    if af_aggressive:
        hooks += AF_AGGRESSIVE_HOOKS
    if af_video:
        hooks += AF_VIDEO_HOOKS
    return hooks


def build_af_caves(damp_w6=None):
    """Build decoupled AF cold caves in 0x11DDEEB28..0x11DDEEBD3."""
    if damp_w6 is None:
        damp_w6 = af_damp_w6
    # 1. Decoupled LIT_AF_LENS_CTRL @ 0x11DDEEB28 (0x1179F84E0)
    w = [
        (LIT_AF_LENS_CTRL,     0x1179F84E0 & 0xFFFFFFFF,         "AF LIT LENS_CTRL lo32"),
        (LIT_AF_LENS_CTRL + 4, (0x1179F84E0 >> 32) & 0xFFFFFFFF, "AF LIT LENS_CTRL hi32"),
    ]

    # 2. CAVE_VIDEO_SPD @ 0x11DDEEB30 (27 insns -> 0x11DDEEB9C)
    p = CAVE_VIDEO_SPD
    w += [
        (p + 0x00, enc_ldr_lit64(p + 0x00, LIT_AF_LENS_CTRL, 9), "vidspd: ldr x9, =LENS_CTRL"),
        (p + 0x04, enc_ldr_uimm(10, 9, 0x70, 4),                 "vidspd: ldr w10, [x9, #0x70] (maker_id)"),
        (p + 0x08, enc_cmp_imm(10, 2),                           "vidspd: cmp w10, #2"),
        (p + 0x0C, enc_b_cond(p + 0x0C, p + 0x68, 0),            "vidspd: b.eq .pana_stock"),
        (p + 0x10, 0xF81F0FFE,                                   "vidspd: str x30, [sp, #-16]!"),
        (p + 0x14, enc_bl(p + 0x14, 0x11DDEB410),                "vidspd: bl stock_video_cap"),
        (p + 0x18, enc_cbz(p + 0x18, p + 0x60, 0, False),        "vidspd: cbz w0, .epilogue (0 = uncapped stock)"),
        (p + 0x1C, 0x2A0003EB,                                   "vidspd: mov w11, w0 (floor)"),
        (p + 0x20, enc_bl(p + 0x20, 0x11DDEB3E0),                "vidspd: bl stock_max_speed"),
        (p + 0x24, enc_ldr_lit64(p + 0x24, LIT_AF_LENS_CTRL, 9), "vidspd: ldr x9, =LENS_CTRL"),
        (p + 0x28, enc_ldr_uimm(10, 9, 0x70, 4),                 "vidspd: ldr w10, [x9, #0x70] (maker_id)"),
        (p + 0x2C, enc_cbz(p + 0x2C, p + 0x50, 10, True),        "vidspd: cbnz w10, .scale"),
        (p + 0x30, enc_ldr_uimm(10, 9, 0x74, 2),                 "vidspd: ldrh w10, [x9, #0x74] (lens_id)"),
        (p + 0x34, enc_movz(9, 0x1020),                          "vidspd: mov w9, #0x1020 (40-150 PRO)"),
        (p + 0x38, enc_cmp_reg(10, 9),                           "vidspd: cmp w10, w9"),
        (p + 0x3C, enc_b_cond(p + 0x3C, p + 0x50, 1),            "vidspd: b.ne .scale"),
        (p + 0x40, enc_adr(p + 0x40, 0x11DDEB3FC, 9),            "vidspd: adr x9, 0x11ddeb3fc (VCM2x site)"),
        (p + 0x44, enc_ldr_uimm(9, 9, 0, 4),                     "vidspd: ldr w9, [x9]"),
        (p + 0x48, 0x37F80049,                                   "vidspd: tbnz w9, #31, .scale (ret=0xD65F03C0)"),
        (p + 0x4C, 0x53017C00,                                   "vidspd: lsr w0, w0, #1 (norm 2x->1x base)"),
        (p + 0x50, 0x0B000409,                                   "vidspd: add w9, w0, w0, lsl #1 (*3)"),
        (p + 0x54, 0x53037D20,                                   "vidspd: lsr w0, w9, #3 (37.5% base max)"),
        (p + 0x58, enc_cmp_reg(0, 11),                           "vidspd: cmp w0, w11"),
        (p + 0x5C, enc_csel32(0, 0, 11, 2),                      "vidspd: csel w0, w0, w11, hs (floor)"),
        (p + 0x60, 0xF84107FE,                                   "vidspd: ldr x30, [sp], #16"),
        (p + 0x64, RET_INSN,                                     "vidspd: ret"),
        (p + 0x68, enc_b(p + 0x68, 0x11DDEB410),                 "vidspd: b stock_video_cap"),
    ]
    assert p + 27 * 4 == 0x11DDEEB9C and 0x11DDEEB9C <= CAVE_AF_DAMP

    # 3. CAVE_AF_DAMP @ 0x11DDEEBA0 (10 insns -> 0x11DDEEBC8)
    d = CAVE_AF_DAMP
    done = d + 0x24
    w += [
        (d + 0x00, 0x79794006,                                   "afdamp: orig ldrh w6, [x0, #7328]"),
        (d + 0x04, enc_cbz(d + 0x04, done, 6, True),             "afdamp: cbnz w6, .done (keep debug override)"),
        (d + 0x08, enc_cmp_imm(28, 1),                           "afdamp: cmp w28, #1 (Movie AF only)"),
        (d + 0x0C, enc_b_cond(d + 0x0C, done, 1),                "afdamp: b.ne .done"),
        (d + 0x10, enc_ldr_lit64(d + 0x10, LIT_AF_LENS_CTRL, 9), "afdamp: ldr x9, =LIT_AF_LENS_CTRL"),
        (d + 0x14, enc_ldr_uimm(10, 9, 0x70, 4),                 "afdamp: ldr w10, [x9, #0x70] (maker_id)"),
        (d + 0x18, enc_cmp_imm(10, 2),                           "afdamp: cmp w10, #2 (Panasonic)"),
        (d + 0x1C, enc_b_cond(d + 0x1C, done, 0),                "afdamp: b.eq .done (Pana stock)"),
        (d + 0x20, enc_movz(6, damp_w6 & 0xFFFF),                f"afdamp: mov w6, #{damp_w6}"),
        (done,     enc_b(done, 0x11D9D1B4C),                     "afdamp: b 0x11d9d1b4c"),
    ]
    assert d + 10 * 4 == 0x11DDEEBC8 and 0x11DDEEBC8 <= AF_CAVE_HASH_VA
    return w


def af_cave_hash(words):
    payload = b"".join(struct.pack("<II", va & 0xFFFFFFFF, val) for va, val, _ in words if va != AF_DAMP_MOV_VA)
    return zlib.crc32(payload) & 0xFFFFFFFF


def anchor_vas():
    return _anchor_vas(AF_ANCHORS)


def _allowed_anchor_first_words():
    return {TRIG_VA: set(TRIG_VALID_WORDS)}


def offline_self_check():
    """Verify all AF caves, bounds, VA uniqueness, and hook encodings offline."""
    words = build_af_caves(DEFAULT_AF_DAMP) + [(AF_CAVE_HASH_VA, 1, "AF hash")]
    seen = {}
    for va, val32, desc in words:
        assert va % 4 == 0, f"Unaligned VA {va:#x} ({desc})"
        assert AF_ZONE_START <= va < AF_ZONE_END, f"VA out of AF cave bounds: {va:#x} ({desc})"
        assert va not in seen, f"VA collision at {va:#x}: '{seen[va]}' vs '{desc}'"
        seen[va] = desc
    hvas = [h[0] for h in ALL_AF_HOOKS]
    assert len(hvas) == len(set(hvas)), "Duplicate AF hook VA!"
    assert dict((va, v) for va, v, _ in words)[AF_DAMP_MOV_VA] == enc_movz(6, DEFAULT_AF_DAMP)
    print(
        f"[OK] AF offline check PASS: {len(ALL_AF_HOOKS)} hooks, "
        f"{len(words)} cold u32 words ({AF_ZONE_START:#x}..{AF_ZONE_END:#x}), ZERO VA overlaps!"
    )
    return 0


def run_revert(cam, verify=False):
    """Atomically revert ONLY AF hooks back to stock FW 1.8 (leaves Stabilization untouched)."""
    with usb_host_lock():
        return _run_revert_locked(cam, verify=verify)


def _run_revert_locked(cam, verify=False):
    cam.verify_target()
    pre_vas = anchor_vas() + [TRIG_VA, TRIG_VA + 2, CTRL_MAGIC, CTRL_MAGIC + 2]
    for hva, _, _, _, _ in ALL_AF_HOOKS:
        pre_vas += [hva, hva + 2]
    cur = cam.read_u16_map(pre_vas)
    verify_anchors_from(cur, AF_ANCHORS, _allowed_anchor_first_words(), "GH7 FW 1.8 AF")

    tbl_entries = []
    for hva, o32, _, _, desc in reversed(ALL_AF_HOOKS):
        if u32_from(cur, hva) != o32:
            tbl_entries.append((hva, o32, f"REVERT {desc}"))

    if not tbl_entries:
        print("All AF hooks are already at stock FW 1.8 opcodes.")
        return 0

    print(f"Atomically reverting {len(tbl_entries)} AF hooks to stock FW 1.8...")
    pcnt = execute_atomic_batch(cam, tbl_entries)
    print(f"  [OK] EL1 atomic AF revert complete (done={pcnt}).")

    if verify:
        post_vas = sorted({hva for hva, _, _, _, _ in ALL_AF_HOOKS} | {hva + 2 for hva, _, _, _, _ in ALL_AF_HOOKS})
        post = cam.read_u16_map(post_vas)
        bad = [
            (hex(hva), hex(u32_from(post, hva)), hex(o32), desc)
            for hva, o32, _, _, desc in ALL_AF_HOOKS
            if u32_from(post, hva) != o32
        ]
        if bad:
            print(f"ERROR: AF revert verification mismatch ({len(bad)}): {bad[:5]}")
            return 1
    print(f"SUCCESS! Reverted {len(tbl_entries)} AF hooks to stock FW 1.8.")
    return 0


def run_apply(cam, verify=False, af=True, af_video=None, af_aggressive=None, af_vcm2x=None, af_damp=None):
    with usb_host_lock():
        return _run_apply_locked(
            cam,
            verify=verify,
            af=af,
            af_video=af_video,
            af_aggressive=af_aggressive,
            af_vcm2x=af_vcm2x,
            af_damp=af_damp,
        )


def _run_apply_locked(cam, verify=False, af=True, af_video=None, af_aggressive=None, af_vcm2x=None, af_damp=None):
    cam.verify_target()
    damp_val = af_damp_w6 if af_damp is None else af_damp
    active = active_hooks(
        af=af, af_video=af_video, af_aggressive=af_aggressive, af_vcm2x=af_vcm2x, af_damp=damp_val,
    )
    if not active:
        print("No AF hooks selected.")
        return 1

    cave_words = build_af_caves(damp_val if damp_val > 0 else DEFAULT_AF_DAMP)
    want_hash = af_cave_hash(cave_words)

    pre_vas = anchor_vas() + [
        AF_CAVE_HASH_VA, AF_CAVE_HASH_VA + 2,
        AF_DAMP_MOV_VA, AF_DAMP_MOV_VA + 2,
    ]
    for hva, _, _, _, _ in ALL_AF_HOOKS:
        pre_vas += [hva, hva + 2]
    cur = cam.read_u16_map(pre_vas)
    verify_anchors_from(cur, AF_ANCHORS, _allowed_anchor_first_words(), "GH7 FW 1.8 AF")

    _, _, _, lens_desc = read_lens_summary(cam)
    print(f"  Mounted: {lens_desc}")

    # Validate current hook slots
    active_map = {hva: (o32, t32, grp, desc) for hva, o32, t32, grp, desc in active}
    for hva, o32, t32, grp, desc in ALL_AF_HOOKS:
        v = u32_from(cur, hva)
        if v not in (o32, t32):
            raise RuntimeError(f"Unexpected instruction @ {hva:#x} ({desc}): got {v:#010x}")

    cur_hash = u32_from(cur, AF_CAVE_HASH_VA)
    cave_ok = (cur_hash == want_hash)
    any_cave_hook_live = any(
        u32_from(cur, hva) != o32
        for hva, o32, _, _, _ in ALL_AF_HOOKS
        if hva in (0x11D9D1B48, 0x11D9D1C88)
    )

    # Safe cave upgrade: never overwrite executing AF caves in place!
    if not cave_ok:
        if any_cave_hook_live:
            print("  Disarming active AF cave hooks briefly before updating cold caves...")
            disarm = [
                (hva, o32, f"disarm {desc}")
                for hva, o32, _, _, desc in ALL_AF_HOOKS
                if hva in (0x11D9D1B48, 0x11D9D1C88) and u32_from(cur, hva) != o32
            ]
            execute_atomic_batch(cam, disarm)
            time.sleep(0.05)
            for hva, o32, _ in disarm:
                cur[hva] = o32 & 0xFFFF
                cur[hva + 2] = (o32 >> 16) & 0xFFFF

        all_cold = cave_words + [(AF_CAVE_HASH_VA, want_hash, "AF cave hash")]
        cold_pairs = []
        for va, val32, _ in all_cold:
            cold_pairs += [(va, val32 & 0xFFFF), (va + 2, (val32 >> 16) & 0xFFFF)]
        print(f"  Writing {len(cold_pairs)} AF cold halfwords ({AF_ZONE_START:#x}..{AF_ZONE_END:#x})...")
        cam.write16_pairs(cold_pairs)
        if verify:
            chk = cam.read_u16_map([va for va, _ in cold_pairs])
            bad = [(hex(va), hex(chk[va]), hex(v)) for va, v in cold_pairs if chk[va] != v]
            if bad:
                raise RuntimeError(f"AF cold-cave verification failed ({len(bad)}): {bad[:5]}")

    # Build atomic patch list (handles apply, mode toggle, and live --af-damp hot-update!)
    tbl_entries = []
    if cave_ok and damp_val > 0:
        want_damp = enc_movz(6, damp_val & 0xFFFF)
        if u32_from(cur, AF_DAMP_MOV_VA) != want_damp:
            tbl_entries.append((AF_DAMP_MOV_VA, want_damp, f"AFDamp w6={damp_val}"))

    for hva, o32, t32, grp, desc in ALL_AF_HOOKS:
        want = active_map[hva][1] if hva in active_map else o32
        if u32_from(cur, hva) != want:
            tbl_entries.append((hva, want, desc))

    if not tbl_entries and cave_ok:
        print(f"All {len(active)} selected AF hooks already active and verified!")
        return 0

    ensure_atomic_engine(cam, verify=verify)
    flush_va = AF_ZONE_START if not cave_ok else 0
    flush_len = (AF_ZONE_END - AF_ZONE_START) if not cave_ok else 0

    print(f"Applying {len(tbl_entries)} AF atomic updates (damp w6={damp_val})...")
    pcnt = execute_atomic_batch(cam, tbl_entries, flush_va=flush_va, flush_len=flush_len)
    print(f"  [OK] EL1 atomic AF apply complete (done={pcnt}).")

    if verify:
        verify_vas = sorted({hva for hva, _, _, _, _ in ALL_AF_HOOKS} | {hva + 2 for hva, _, _, _, _ in ALL_AF_HOOKS})
        post = cam.read_u16_map(verify_vas)
        bad = []
        for hva, o32, t32, _, desc in ALL_AF_HOOKS:
            want = active_map[hva][1] if hva in active_map else o32
            got = u32_from(post, hva)
            if got != want:
                bad.append((hex(hva), hex(got), hex(want), desc))
        if bad:
            print(f"ERROR: AF post-verify mismatch ({len(bad)}): {bad[:5]}")
            return 1

    print(f"SUCCESS! {len(active)} AF hooks active (damp w6={damp_val}, volatile DRAM only).")
    return 0


def main():
    global keep_video_cap, aggressive_af, vcm2x_enable, af_damp_w6
    ap = argparse.ArgumentParser(description="Lumix DC-GH7 (FW 1.8) Non-Panasonic AF / PDAF / Movie AF Patcher")
    ap.add_argument("--af-damp", type=int, default=DEFAULT_AF_DAMP, help="Movie AF Mode 2 damping w6 (0=stock, default 70)")
    ap.add_argument("--vcm2x", action="store_true", help="Opt-in 2.00x VCM speed for 40-150 f/2.8 PRO (off by default)")
    ap.add_argument("--keep-video-cap", action="store_true", help="Keep stock Movie AF video speed cap")
    ap.add_argument("--aggressive-af", action="store_true", help="Opt-in aggressive raw Mode 2 + DFD scan overrides")
    ap.add_argument("--revert", action="store_true", help="Atomically revert ONLY AF hooks to stock FW 1.8")
    ap.add_argument("--offline-check", action="store_true", help="Verify AF caves and encodings offline (no USB)")
    ap.add_argument("--no-fast", action="store_true", help="Disable 1 KiB OP 0x5C USB bulk-DMA accelerator")
    ap.add_argument("--verify", action="store_true", help="Full readback verification after patching")
    ap.add_argument("--fd", type=int, default=None, help="USB file descriptor (Termux termux-usb)")
    ap.add_argument("termux_fd", nargs="?", type=int, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()

    if not (0 <= args.af_damp <= 100):
        raise SystemExit("ERROR: --af-damp must be in 0..100 (0=stock, 70=default)")
    keep_video_cap = args.keep_video_cap
    aggressive_af = args.aggressive_af
    vcm2x_enable = args.vcm2x
    af_damp_w6 = args.af_damp

    if args.offline_check:
        raise SystemExit(offline_self_check())

    usb_fd = args.fd
    if usb_fd is None and args.termux_fd is not None and is_usb_fd(args.termux_fd):
        usb_fd = args.termux_fd

    with LumixUSB(fd=usb_fd) as link:
        cam = Cam(link)
        cam.verify_target()
        if args.no_fast:
            cam.detect_wide(sorted({va & ~3 for va in anchor_vas()})[:6])
        with cam.fast_mode(enabled=not args.no_fast):
            if args.revert:
                rc = run_revert(cam, verify=args.verify)
            else:
                rc = run_apply(cam, verify=args.verify)
        print(f"[USB stats: {cam.stats}, wide={cam.wide}]")
        raise SystemExit(rc)


if __name__ == "__main__":
    main()
