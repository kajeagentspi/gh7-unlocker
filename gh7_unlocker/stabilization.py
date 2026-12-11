#!/usr/bin/env python3
"""
Lumix DC-GH7 (FW 1.8) — Micro Four Thirds Sync IS & Body IBIS Interoperability.

Strictly scoped to Lumix DC-GH7 Firmware 1.8 (100% volatile DRAM only).
Decoupled from `af.py` — installs and reverts ONLY stabilization hooks via
the shared EL1 atomic engine (`atomic.py`).

Architecture:
  1. Live Lens Capability Query (`0xC1 0x02 0x01 0x1A` & `0xC1 0x02 0x02 0x02`):
     - Dedicated 512B RX buffer (`0x11DDEE040..0x11DDEE23F`) guarded at `0x11DDFCC38`
       against both zero-length (`W0 == 0`) and oversized (`W0 > 512`) responses (writes
       `TX_DESC+0x18 = 1` and skips RX so the completion handler logs 0 bytes).
     - Reads per-lens IS attributes (`div_d2 = attr[2] or 1`), capability flags
       (bit 1 `0x0002` -> `is_mode |= 0x0020` on Active & Park), per-zoom OIS stroke
       table (1..32 zoom steps, strict `zoom_idx < N`), and Sync IS protocol version
       (`algo_ver` 0..3).
     - Wraps the command handler at `0x11DE11B40` (`CAVE_CMD3B_WRAP`) to catch
       callback-free exits (retry exhaustion, detach/cancel) synchronously and
       invalidate `ack_key64 = 0xFFFFFFFFFFFFFFFF` on failed stage-3 TX.
  2. MFT Sync IS `0x60 0x09` Wire Protocol & Filter Curves:
     - Gen 1 (`algo_ver == 0`): 15B `flags = 0x0D` with 9-point HPF interpolation
       (`1176..14` LV, flat `14` S1/Exp/Movie) and `d2`-scaled integrators.
     - Gen 2+ (`algo_ver >= 1`): 17B `flags = 0x1D` (`hpf_yaw = hpf_pitch`, `5..2` LV,
       flat `5` S1/Exp/Movie) and `d2`-scaled integrators (`<=600mm` LV, `<=36mm` Exp/Movie).
     - Clean 3B Park (`flags = 0x00`, `is_mode = 0x40`/`0x60`) bound to `(host_park_seq,
       host_park_mount_gen)` and Movie panning/S1 suppression fix.
  3. Body IBIS Stroke Curve & Continuous Ratio Calculation:
     - Full body IBIS stroke curve (`max(11505, 10834 + body_stroke(f_mm))`, up to
       `1350 um` Stills / `1000 um` Movie) for OM Sync IS lenses (Gen 1 & Gen 2+,
       default `--gen1-body-stroke=max`) and OM non-OIS lenses; `--gen1-body-stroke=stock`
       keeps stock `11505 um` (`671 um`) on Gen 1; OM non-Sync OIS and Panasonic/Leica/Sigma
       lenses stay 100% stock on every path.
     - `CAVE_IBIS_MAKER @ 0x11DAF1F58` adds a defensive `[LENS_INFO+0x2F48] != NULL` guard.
     - `CAVE_RATIO_SAFE_B80 @ 0x11DAF5C70` avoids `[LENS_INFO+0xB80]` dereference on
       Olympus/OM lenses; `CAVE_RATIO_CONT @ 0x11DAF5D08` removes the 31% ratio floor cleanly.
  4. Cache-Line-Disjoint Cold RAM & Quiescent-by-Construction Table Walk:
     - All code caves live in contiguous `0x11DDE8040..0x11DDE8FFF` (63 clean 64B cache
       lines, zero overlap with `af.py`, `atomic.py`, or stock code).
     - Installs/reverts all 23 hook slots with `cfg_flags = 0` & `CTRL_SYNC_EN = 0`
       so every intermediate prefix behaves 100% identically to stock.
"""

import argparse
import struct
import time
import zlib

from .atomic import (
    ATOMIC_ANCHORS,
    CTRL_MAGIC,
    CTRL_SYNC_EN,
    LDR_X30_POST16,
    NOP_INSN,
    RET_INSN,
    STR_X30_PRE16,
    TRIG_ORIG32,
    TRIG_TGT32,
    TRIG_VA,
    TRIG_VALID_WORDS,
    AsmBlock,
    anchor_vas as _anchor_vas,
    enc_add_imm,
    enc_add_reg,
    enc_adr,
    enc_adrp,
    enc_and_lowbits,
    enc_b,
    enc_b_cond,
    enc_bl,
    enc_br,
    enc_cbz,
    enc_clz32,
    enc_cmp_imm,
    enc_cmp_reg,
    enc_csel32,
    enc_ldp64_off,
    enc_ldp64_post,
    enc_ldr_lit64,
    enc_ldr_reg_u8,
    enc_ldr_reg_u16,
    enc_ldr_uimm,
    enc_lsl_imm32,
    enc_lsl_imm64,
    enc_lsr_imm32,
    enc_lsr_imm64,
    enc_mov_reg32,
    enc_mov_reg64,
    enc_movk,
    enc_movn,
    enc_movz,
    enc_mul,
    enc_orr_bit32,
    enc_orr_reg32,
    enc_orr_reg64,
    enc_stp64_off,
    enc_stp64_pre,
    enc_str_reg_u16,
    enc_str_uimm,
    enc_sub_imm,
    enc_sub_reg,
    enc_tbz,
    enc_udiv,
    ensure_atomic_engine,
    execute_atomic_batch,
    read_lens_summary,
    read_u8_fresh,
    read_u32_coherent,
    read_u64_coherent,
    u32_from,
    u64_from,
    usb_host_lock,
    verify_anchors_from,
    write_u32,
)

try:
    from .usb import Cam, LumixUSB, is_usb_fd
except ImportError:
    Cam = None
    LumixUSB = None
    is_usb_fd = lambda _fd: False

# -----------------------------------------------------------------------------
# Stabilization Cold RAM Layout (100% 64B Cache-Line Disjoint)
#   0x11DDEE040..0x11DDEE23F : SYNC_RX_BUF (512B, 8 cache lines)
#   0x11DDEE240..0x11DDEE3FF : SYNC_STATE (448B, 7 cache lines)
#   0x11DDE8040..0x11DDE8FFF : Contiguous Code Caves (4032B, 63 cache lines)
#                              (Zero shared cache lines with af.py, atomic.py, or stock!)
# -----------------------------------------------------------------------------
SYNC_RX_BUF      = 0x11DDEE040
SYNC_RX_BUF_SIZE = 512

SYNC_STATE       = 0x11DDEE240
SYNC_STATE_SZ    = 448           # 0x11DDEE240..0x11DDEE3FF (112 u32 words)
STAB_MAGIC       = 0x53544142    # "STAB" (internal state signature; 0 when stock)
SPI_BUSY_FLAG_VA = 0x1179FA5E5   # u8[0x1179FA5E5] == 1 while lens SPI transaction is in flight

# SYNC_STATE field offsets (all u64 8B-aligned, all u32 4B-aligned, all < 448)
OFF_STAB_MAGIC          = 0x00   # u32: STAB_MAGIC (written LAST after install; 0 on revert)
OFF_CAVE_HASH           = 0x04   # u32: CRC32 of all stabilization code caves
OFF_CFG_FLAGS           = 0x08   # u32: CFG_* bitmask (0 during install/revert table walk!)
OFF_CUSTOM_STROKE_UM    = 0x0C   # u32: 0=auto probed stroke, else 50..12000 um override
OFF_SCALE_100           = 0x10   # u32: fallback scale (default 1089) for --proto=0x01
OFF_MOUNT_GEN           = 0x14   # u32: monotonic mount generation (starts at 1)
OFF_LAST_MOUNT_KEY      = 0x18   # u32: (maker<<24) | (has_ois<<16) | lens_id
OFF_PREV_WAS_SYNC       = 0x1C   # u32: 1 while OM Sync IS had DUAL2 armed
OFF_DESIRED_KEY64       = 0x20   # u64: exact 64-bit desired 0x60 0x09 state key
OFF_ACK_KEY64           = 0x28   # u64: last ACKed key (0xFFFFFFFFFFFFFFFF = unacked/dirty)
OFF_IN_FLIGHT_KEY64     = 0x30   # u64: key of in-flight stage-3 transfer
OFF_IN_FLIGHT_CMD       = 0x38   # u32: 0=idle, 1=is_caps, 2=proto_ver, 3=0x6009
OFF_IN_FLIGHT_GEN       = 0x3C   # u32: mount_gen captured at TX build time
OFF_IN_FLIGHT_PARK_SEQ  = 0x40   # u32: host_park_seq captured if stage-3 TX is host Park
OFF_HOST_PARK_SEQ       = 0x44   # u32: host writes AFTER host_park_mount_gen
OFF_HOST_PARK_GEN       = 0x48   # u32: host writes BEFORE host_park_seq
OFF_PARK_ACK_SEQ        = 0x4C   # u32: echoed by CAVE_SPI_CB on matching mount_gen ACK
OFF_PROBE_STATE         = 0x50   # u32: 0=NEED_CAPS, 1=NEED_PROTO, 2=READY, 3=FAILED_STOCK
OFF_PROBE_RETRIES       = 0x54   # u32: 0..3 -> FAILED_STOCK
OFF_LAST_PROBE_GEN      = 0x58   # u32: mount_gen when Stage 2 reached READY
OFF_PROTO_FROZEN        = 0x5C   # u32: 0=unfrozen, 0x01=5B, 0x0D=15B, 0x1D=17B
OFF_TX_CONSEC_ERR       = 0x60   # u32: 0..5 -> FAILED_STOCK
OFF_TX_ACK_CNT          = 0x64   # u32: total successful SPI callbacks
OFF_TX_ERR_CNT          = 0x68   # u32: total SPI errors / bad payloads / wrap aborts
OFF_LAST_ERR_STATUS     = 0x6C   # u32: last error status code
OFF_RX_ZERO_DROPS       = 0x70   # u32: CAVE_RX_GUARD W0 == 0 drops
OFF_RX_OVF_DROPS        = 0x74   # u32: CAVE_RX_GUARD W0 > 512 drops
OFF_DIRTY_KICKS         = 0x78   # u32: total dirty kicks
OFF_LIVE_RAW            = 0x7C   # u32: ratio_200 | (dual_flags<<8) | (bis_mode<<16) | (is_menu<<24)
OFF_LAST_OIS_STROKE     = 0x80   # u32: last resolved OIS stroke (um)
OFF_LAST_ZOOM_FLAGS     = 0x84   # u32: zoom_idx | (flags<<16) [b0=IDX_OOB, b1=CUSTOM, b2=FALLBACK]
OFF_LAST_CIRCLE_STILL   = 0x88   # u32: computed still body circle (um)
OFF_LAST_CIRCLE_MOVIE   = 0x8C   # u32: computed movie body circle (um)
OFF_PROTO_INFO          = 0x90   # u32: raw 0xC102 0x0202 response
OFF_ALGO_VER            = 0x94   # u32: 0..3 derived from proto_info & 0x0F
OFF_CAPS_N_STEPS        = 0x98   # u32: N in 1..32
OFF_CAPS_FLAGS          = 0x9C   # u32: u16 LE capability flags (bit 1 -> is_mode |= 0x20)
OFF_CAPS_DIV_D2         = 0xA0   # u32: attr[2] divisor (or 1)
OFF_CAPS_RX_LEN         = 0xA4   # u32: raw IS capability table payload byte length
OFF_CAPS_ATTR           = 0xA8   # 12B: IS attributes[0..9] + 2B pad
OFF_LAST_TX_LEN         = 0xB4   # u32: 3 / 5 / 15 / 17
OFF_TX_PAYLOAD          = 0xB8   # 24B (8B aligned): immutable active SPI TX buffer
OFF_LAST_ACK_PAYLOAD    = 0xD0   # 24B (8B aligned): snapshot of last ACKed 0x6009 payload
OFF_CAPS_STROKES        = 0xE8   # 64B (8B aligned): 32 x u16 LE per-zoom OIS strokes (um)
OFF_LUT_HPF_AXIS        = 0x128  # 18B: focal-length axis (9 x u16, f_mm * 16)
OFF_LUT_HPF_G1_LV       = 0x13A  # 18B: Gen 1 LV HPF curve (9 x u16)
OFF_LUT_HPF_G2_LV       = 0x14C  # 18B: Gen 2+ LV HPF curve (9 x u16)

# Convenience host VAs
STAB_MAGIC_VA           = SYNC_STATE + OFF_STAB_MAGIC
SYNC_HASH_VA            = SYNC_STATE + OFF_CAVE_HASH
CFG_FLAGS_VA            = SYNC_STATE + OFF_CFG_FLAGS
CUSTOM_STROKE_VA        = SYNC_STATE + OFF_CUSTOM_STROKE_UM
SCALE_100_VA            = SYNC_STATE + OFF_SCALE_100
MOUNT_GEN_VA            = SYNC_STATE + OFF_MOUNT_GEN
HOST_PARK_SEQ_VA        = SYNC_STATE + OFF_HOST_PARK_SEQ
HOST_PARK_GEN_VA        = SYNC_STATE + OFF_HOST_PARK_GEN
PARK_ACK_SEQ_VA         = SYNC_STATE + OFF_PARK_ACK_SEQ
PROBE_STATE_VA          = SYNC_STATE + OFF_PROBE_STATE
LAST_PROBE_GEN_VA       = SYNC_STATE + OFF_LAST_PROBE_GEN

# cfg_flags bit definitions
CFG_SYNC_ACTIVE_EN      = 1 << 0   # Sync IS active hooks enabled
CFG_IBIS_CURVE_EN       = 1 << 1   # Extended body IBIS curve + slow-shutter + non-OIS curve
CFG_GEN1_MAX_STROKE     = 1 << 2   # Default ON: apply full body curve (up to 1350um) to Gen 1 Sync IS lenses
CFG_PROTO_FORCE_0D      = 1 << 3   # Opt-in: force 15B 0x0D even on Gen 2+ lenses
CFG_PROTO_FORCE_01      = 1 << 4   # Diagnostic: force 5B 0x01 without waiting for probe
CFG_SENSOR_FUSION_EN    = 1 << 5   # Metadata mirror: sensor-fusion hook active

# Sync IS Live View HPF interoperability filter curves (f_mm * 16 -> filter param)
SYNC_HPF_AXIS   = (224, 288, 384, 448, 576, 800, 1600, 20000, 30000)
SYNC_HPF_G1_LV  = (1176, 940, 235, 117, 14, 14, 14, 14, 14)
SYNC_HPF_G2_LV  = (5, 5, 5, 5, 5, 5, 5, 5, 2)

# Contiguous Cold Code Cave Zone (0x11DDE8040..0x11DDE8FFF, 4032B = 63 clean cache lines)
STAB_CAVE_START         = 0x11DDE8040
STAB_CAVE_LIMIT         = 0x11DDE9000   # Strictly < 0x11DDE9000 (stock starts at 0x11DDE9030)

# Literal pool @ 0x11DDE8040..0x11DDE807F (8 x u64 = 64B)
LIT_LENS_CTRL           = 0x11DDE8040   # 0x1179F84E0
LIT_LENS_INFO           = 0x11DDE8048   # 0x117E6E990
LIT_DUAL_BASE           = 0x11DDE8050   # 0x1179EE360
LIT_TX_DESC             = 0x11DDE8058   # 0x1179F81E8
LIT_IS_STATE            = 0x11DDE8060   # 0x117E71AA0
LIT_BIS_STATE           = 0x11DDE8068   # 0x117638B70
LIT_SPI_ERR             = 0x11DDE8070   # 0x1179F81AC
LIT_ZOOM_IDX            = 0x11DDE8078   # 0x1179F8A5C

# Deterministic tightly-packed 4-byte-aligned cave VAs inside contiguous 0x11DDE8040..0x11DDE8FFF
CAVE_IS_OM_SYNC_HW      = 0x11DDE8080   #  17 insns ( 68B)
CAVE_IS_PARK_PENDING    = 0x11DDE80C4   #  10 insns ( 40B)
CAVE_IS_SYNC_BUS        = 0x11DDE80EC   #  13 insns ( 52B)
CAVE_IS_SYNC_ACTIVE     = 0x11DDE8120   #  18 insns ( 72B)
CAVE_IS_OM_BODY_ELIG    = 0x11DDE8168   #  35 insns (140B)
CAVE_DIRTY_KICK         = 0x11DDE81F4   #  30 insns (120B)
CAVE_DIRTY_DSP          = 0x11DDE826C   #   6 insns ( 24B)
CAVE_SYNC_3B            = 0x11DDE8284   #   5 insns ( 20B)
CAVE_RATIO_GT           = 0x11DDE8298   #   7 insns ( 28B)
CAVE_PAN_FLAG           = 0x11DDE82B4   #   7 insns ( 28B)
CAVE_UI_STATUS          = 0x11DDE82D0   #   8 insns ( 32B)
CAVE_BIS_FLAG           = 0x11DDE82F0   #   8 insns ( 32B)
CAVE_LV_MODE6           = 0x11DDE8310   #  11 insns ( 44B)
CAVE_BIS_MODE           = 0x11DDE833C   #   7 insns ( 28B)
CAVE_PANA_OIS           = 0x11DDE8358   #   8 insns ( 32B)
CAVE_NONPANA            = 0x11DDE8378   #   8 insns ( 32B)
CAVE_PAN_MODE           = 0x11DDE8398   #   9 insns ( 36B)
CAVE_RATIO_SAFE_B80     = 0x11DDE83BC   #   5 insns ( 20B)
CAVE_RATIO_CONT         = 0x11DDE83D0   #   8 insns ( 32B)
CAVE_IBIS_MAKER         = 0x11DDE83F0   #   9 insns ( 36B)
CAVE_IBIS_CURVE         = 0x11DDE8414   #  12 insns ( 48B)
CAVE_RX_GUARD           = 0x11DDE8444   #  22 insns ( 88B)
CAVE_SPI_ERR_COMMON     = 0x11DDE849C   #  23 insns ( 92B)  (shared by CAVE_CMD3B_WRAP & CAVE_SPI_CB)
CAVE_CMD3B_WRAP         = 0x11DDE84F8   #  19 insns ( 76B)
CAVE_COMPUTE_SYNC       = 0x11DDE8544   # 178 insns (712B)
CAVE_TX_6009            = 0x11DDE880C   # 114 insns (456B)
CAVE_SPI_CB             = 0x11DDE89D4   # 146 insns (584B)
CAVE_SYNC_MGR           = 0x11DDE8C1C   # 131 insns (524B)
CAVE_OIS_STRK           = 0x11DDE8E28   # 112 insns (448B -> 0x11DDE8FE8 < 0x11DDE9000!)

# Bitwise ARM64 opcodes
AND_W10_3       = 0x1200054A   # and w10, w10, #3
AND_W10_FF      = 0x12001D4A   # and w10, w10, #0xff
EOR_W9_W10_3    = 0x52000549   # eor w9, w10, #3
TST_W2_0C       = 0x721E045F   # tst w2, #0xc
TST_W3_0C       = 0x721E047F   # tst w3, #0xc
ORR_W12_2       = 0x321F018C   # orr w12, w12, #2
ORR_W12_4       = 0x321E018C   # orr w12, w12, #4
ORR_W12_20      = 0x321B018C   # orr w12, w12, #0x20
ADD_X9_0X1000   = 0x91400529   # add x9, x9, #0x1000
STP_X19_X20_M48 = 0xA9BD53F3   # stp x19, x20, [sp, #-48]! (displaced @ 0x11DDF0250)

DEFAULT_SCALE_100 = 1089
scale_100 = DEFAULT_SCALE_100

# -----------------------------------------------------------------------------
# Live FW 1.8 Anchors
# -----------------------------------------------------------------------------
STAB_ANCHORS = ATOMIC_ANCHORS + [
    (0x11DDE8030, "0004001400684079", "FW 1.8 cold zero-cave entry prologue (b 0x11dde9030)"),
    (0x11F5BE600, "3b000000",         "FW 1.8 CMD_TBL[0x3b].id == 0x3b"),
    (0x11F5BE618, "301be11d01000000", "FW 1.8 CMD_TBL[0x3b].h_async == 0x11DE11B30"),
    (0x11DE11B38, "0000009000a445f9", "FW 1.8 CMD_TBL[0x3b].h_async builder-list load"),
    (0x11DE11B40, "14faff171f2003d5", "FW 1.8 CMD_TBL[0x3b].h_async -> b 0x11de10390"),
    (0x11DE03E60, "01000090224c47f9", "FW 1.8 cmd#0x3b TX builder"),
    (0x11DDFCC38, "20300079a00e0034", "FW 1.8 SPI RX wire length store"),
    (0x11DDF097C, "a102003401000090", "FW 1.8 dirty_flg zero check"),
    (0x11DDF09A8, "213c44393f040071", "FW 1.8 dirty_flg +0x10F deferral"),
    (0x11DDF09B4, "01000090210c45f9", "FW 1.8 dirty_flg lens-fw-ver gate"),
    (0x11DDF0250, "f353bda914000090", "FW 1.8 universal mount/IS entry"),
    (0x11DDEF450, "5f0000b963aa6e39", "FW 1.8 lens OIS stroke default zero"),
    (0x11DDEF348, "5f041e72e0010054", "FW 1.8 Dual IS ratio setter 0xc check"),
    (0x11DDEF3DC, "7f041e7280010054", "FW 1.8 Dual IS panning/mode flag 0xc check"),
    (0x11DAF58D4, "001855b91f080071", "FW 1.8 live Dual IS status bit 0x100 gate"),
    (0x11DAF33DC, "001855b91f080071", "FW 1.8 IBIS Dual IS flag gate"),
    (0x11DDF0320, "a8020054f50b40f9", "FW 1.8 LV Dual IS mode 6 gate"),
    (0x11DAF5F88, "2011005440030034", "FW 1.8 5-axis IBIS+OIS mode gate"),
    (0x11DAF5C70, "00c045f905004039", "FW 1.8 ratio calc LENS_INFO+0xB80 deref"),
    (0x11DAF5C78, "a51044d337020035", "FW 1.8 ratio calc wide/tele clamp capability gate"),
    (0x11DAF5D08, "e30300aa bf920171".replace(" ", ""), "FW 1.8 ratio calc lower-floor mov x3, x0"),
    (0x11DAF5FB8, "3f1c0071e0130054", "FW 1.8 Panning Mode 2/3 IBIS mode gate"),
    (0x11DAF28E8, "001855b91f080071", "FW 1.8 Panasonic OIS maker_id gate"),
    (0x11DAF2928, "001855b91f080071", "FW 1.8 sensor-fusion maker_id gate"),
    (0x11DAF1F50, "001855b91f080071", "FW 1.8 slow-shutter IBIS stroke booster gate"),
    (0x11DAF1F58, "a1feff54f55b01a9", "FW 1.8 slow-shutter IBIS maker_id != 2 branch"),
    (0x11DAF3C10, "6a0a0034df00056b", "FW 1.8 IBIS focal-length curve maker_id == 0 branch"),
]

# -----------------------------------------------------------------------------
# Stabilization Hook Catalog: (va, orig, tgt, group, desc, width)
#   Total: 22 hook entries (21 x 32-bit + 1 x 64-bit) = 23 expanded PATCH_TABLE slots <= 43!
#   Install order (while cfg_flags=0 & CTRL_SYNC_EN=0):
#     - 0x11DAF5C70 (CAVE_RATIO_SAFE_B80) BEFORE 0x11DAF28E8 (CAVE_PANA_OIS)
#     - All code hooks BEFORE 64-bit CMD_TBL[0x3B].h_sync (0x11F5BE610)
#     - CMD_TBL[0x3B].flag (0x11F5BE604) = 1 LAST!
#   Revert reverses this order:
#     - flag=0 FIRST -> h_sync=0 SECOND -> 0x11DAF28E8 BEFORE 0x11DAF5C70 -> code hooks!
# -----------------------------------------------------------------------------
SHARED_STROKE_HOOKS = [
    (0x11DDEF450, 0xB900005F, enc_b(0x11DDEF450, CAVE_OIS_STRK),      "shared",  "Body circle + probed OIS stroke -> CAVE_OIS_STRK", 4),
]

IBIS_HOOKS = [
    (0x11DAF1F58, 0x54FFFEA1, enc_b(0x11DAF1F58, CAVE_IBIS_MAKER),    "ibis",    "IBIS slow-shutter booster (+0x2F48 NULL guard) -> CAVE_IBIS_MAKER", 4),
    (0x11DAF3C10, 0x34000A6A, enc_b(0x11DAF3C10, CAVE_IBIS_CURVE),    "ibis",    "IBIS true focal-length curve (all-reg safe) -> CAVE_IBIS_CURVE", 4),
]

SENSOR_FUSION_HOOKS = [
    (0x11DAF2928, 0xB9551800, enc_b(0x11DAF2928, CAVE_NONPANA),       "fusion",  "Sensor-fusion drift gate -> CAVE_NONPANA", 4),
]

SYNC_IS_HOOKS = [
    (0x11DDFCC38, 0x79003020, enc_b(0x11DDFCC38, CAVE_RX_GUARD),      "sync-is", "SPI RX 0/512B underflow+overflow guard -> CAVE_RX_GUARD", 4),
    (0x11DE11B40, 0x17FFFA14, enc_b(0x11DE11B40, CAVE_CMD3B_WRAP),    "sync-is", "CMD_TBL[0x3b] sync wrapper -> CAVE_CMD3B_WRAP", 4),
    (0x11DE03E60, 0x90000001, enc_b(0x11DE03E60, CAVE_TX_6009),       "sync-is", "TX 0xC102/0x6009 builder -> CAVE_TX_6009", 4),
    (0x11DDF097C, 0x340002A1, enc_b(0x11DDF097C, CAVE_DIRTY_KICK),    "sync-is", "dirty_flg wake kick -> CAVE_DIRTY_KICK", 4),
    (0x11DDF09A8, 0x39443C21, enc_b(0x11DDF09A8, CAVE_DIRTY_DSP),     "sync-is", "dirty_flg (pre +0x10F sync mode) -> CAVE_DIRTY_DSP", 4),
    (0x11DDEF348, 0x721E045F, enc_b(0x11DDEF348, CAVE_RATIO_GT),      "sync-is", "ratio setter -> CAVE_RATIO_GT", 4),
    (0x11DDEF3DC, 0x721E047F, enc_b(0x11DDEF3DC, CAVE_PAN_FLAG),      "sync-is", "panning/mode flags -> CAVE_PAN_FLAG", 4),
    (0x11DAF58D4, 0xB9551800, enc_b(0x11DAF58D4, CAVE_UI_STATUS),     "sync-is", "live Dual IS status bit 0x100 -> CAVE_UI_STATUS", 4),
    (0x11DAF33DC, 0xB9551800, enc_b(0x11DAF33DC, CAVE_BIS_FLAG),      "sync-is", "IBIS Dual IS flag -> CAVE_BIS_FLAG", 4),
    (0x11DDF0320, 0x540002A8, enc_b(0x11DDF0320, CAVE_LV_MODE6),      "sync-is", "LV Dual IS mode 6 -> CAVE_LV_MODE6", 4),
    (0x11DAF5F88, 0x54001120, enc_b(0x11DAF5F88, CAVE_BIS_MODE),      "sync-is", "5-axis IBIS+OIS -> CAVE_BIS_MODE", 4),
    (0x11DAF5C70, 0xF945C000, enc_b(0x11DAF5C70, CAVE_RATIO_SAFE_B80),"sync-is", "ratio calc safe skip +0xB80 -> CAVE_RATIO_SAFE_B80", 4),
    (0x11DAF5D08, 0xAA0003E3, enc_b(0x11DAF5D08, CAVE_RATIO_CONT),    "sync-is", "ratio calc continuous 0% floor -> CAVE_RATIO_CONT", 4),
    (0x11DAF5FB8, 0x71001C3F, enc_b(0x11DAF5FB8, CAVE_PAN_MODE),      "sync-is", "Panning Mode 2/3 IBIS -> CAVE_PAN_MODE", 4),
    (0x11DAF28E8, 0xB9551800, enc_b(0x11DAF28E8, CAVE_PANA_OIS),      "sync-is", "OIS capability gate -> CAVE_PANA_OIS", 4),
    (0x11DDF0250, 0xA9BD53F3, enc_b(0x11DDF0250, CAVE_SYNC_MGR),      "sync-is", "universal mount/hot-swap/probe/park mgr -> CAVE_SYNC_MGR", 4),
    # 64-bit atomic h_sync pointer SECOND-TO-LAST, then flag=1 LAST!
    (0x11F5BE610, 0x0000000000000000, CAVE_SYNC_3B,                   "sync-is", "CMD_TBL[0x3b].h_sync (64-bit atomic STR X)", 8),
    (0x11F5BE604, 0x00000000, 0x00000001,                             "sync-is", "CMD_TBL[0x3b].flag = 1 (armed LAST)", 4),
]

ALL_STAB_HOOKS = SHARED_STROKE_HOOKS + IBIS_HOOKS + SENSOR_FUSION_HOOKS + SYNC_IS_HOOKS


def compute_cfg_flags(stab_mode="full", proto="auto", gen1_body_stroke="max", sensor_fusion=True):
    """Compute cfg_flags bitmask from high-level CLI/TUI options."""
    if stab_mode not in ("full", "sync-is", "ibis-only"):
        raise ValueError(f"Invalid stab_mode: {stab_mode}")
    if proto not in ("auto", "0x0d", "0x01"):
        raise ValueError(f"Invalid proto: {proto}")
    if gen1_body_stroke not in ("stock", "max"):
        raise ValueError(f"Invalid gen1_body_stroke: {gen1_body_stroke}")

    flags = 0
    if stab_mode in ("full", "sync-is"):
        flags |= CFG_SYNC_ACTIVE_EN
        if sensor_fusion:
            flags |= CFG_SENSOR_FUSION_EN
    if stab_mode in ("full", "ibis-only"):
        flags |= CFG_IBIS_CURVE_EN
    if gen1_body_stroke == "max":
        flags |= CFG_GEN1_MAX_STROKE
    if proto == "0x0d":
        flags |= CFG_PROTO_FORCE_0D
    elif proto == "0x01":
        flags |= CFG_PROTO_FORCE_01
    return flags


def active_hooks(sync_is=True, ibis=True, sensor_fusion=True, stab_mode=None):
    """Return ordered active hook list for the requested stabilization configuration."""
    if stab_mode is not None:
        sync_is = stab_mode in ("full", "sync-is")
        ibis = stab_mode in ("full", "ibis-only")
    hooks = []
    if sync_is or ibis:
        hooks += SHARED_STROKE_HOOKS
    if ibis:
        hooks += IBIS_HOOKS
    if sync_is:
        if sensor_fusion:
            hooks += SENSOR_FUSION_HOOKS
        hooks += SYNC_IS_HOOKS
    return hooks


def _emit_call_detector(blk, detector_va, fail_label, label):
    blk.emit(lambda pc, L: enc_adr(pc, pc + 8, 11),           f"{label}: adr x11, .+8")
    blk.emit(lambda pc, L: enc_b(pc, detector_va),            f"{label}: b detector")
    blk.emit(lambda pc, L: enc_cbz(pc, L[fail_label], 9, True), f"{label}: cbnz w9, .{fail_label}")


def _check_fit(blk, limit_va, name):
    if blk.pc() > limit_va:
        raise RuntimeError(f"{name} overflow: end {blk.pc():#x} > limit {limit_va:#x}")


# -----------------------------------------------------------------------------
# Build All Stabilization Caves (Contiguous 0x11DDE8040..0x11DDE8FFF)
# -----------------------------------------------------------------------------
def build_all_stab_caves():
    """Assemble all stabilization literals and ARM64 caves inside 0x11DDE8040..0x11DDE8FFF."""
    w = []

    # 0. Literal pool @ 0x11DDE8040..0x11DDE807F
    for addr, val, name in [
        (LIT_LENS_CTRL, 0x1179F84E0, "LENS_CTRL"),
        (LIT_LENS_INFO, 0x117E6E990, "LENS_INFO"),
        (LIT_DUAL_BASE, 0x1179EE360, "DUAL_BASE"),
        (LIT_TX_DESC,   0x1179F81E8, "TX_DESC"),
        (LIT_IS_STATE,  0x117E71AA0, "IS_STATE"),
        (LIT_BIS_STATE, 0x117638B70, "BIS_STATE"),
        (LIT_SPI_ERR,   0x1179F81AC, "SPI_ERR"),
        (LIT_ZOOM_IDX,  0x1179F8A5C, "ZOOM_IDX"),
    ]:
        w.append((addr,     val & 0xFFFFFFFF,         f"LIT {name} lo32"))
        w.append((addr + 4, (val >> 32) & 0xFFFFFFFF, f"LIT {name} hi32"))

    # -------------------------------------------------------------------------
    # 1. CAVE_IS_OM_SYNC_HW @ 0x11DDE8080
    #    NZCV-safe leaf helper (`br x11`). Preserves x0..x8, x12..x30, NZCV.
    #    Returns w9 == 0 iff maker_id==0 (both LENS_CTRL+0x70 & LENS_INFO+0x1518),
    #    strict has_ois==1, ois_cap!=NULL, (ois_cap[2] & 3) == 3.
    # -------------------------------------------------------------------------
    hw = AsmBlock(CAVE_IS_OM_SYNC_HW)
    hw.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_CTRL, 9),        "omhw: ldr x9, =LENS_CTRL")
    hw.emit(enc_ldr_uimm(10, 9, 0x70, 4),                             "omhw: ldr w10, [x9, #0x70] (maker_id)")
    hw.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "omhw: cbnz w10, .no")
    hw.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_INFO, 9),        "omhw: ldr x9, =LENS_INFO")
    hw.emit(enc_ldr_uimm(10, 9, 0x1518, 4),                           "omhw: ldr w10, [x9, #0x1518] (info maker)")
    hw.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "omhw: cbnz w10, .no")
    hw.emit(enc_ldr_uimm(10, 9, 0xbaa, 1),                            "omhw: ldrb w10, [x9, #0xbaa] (has_ois)")
    hw.emit(enc_sub_imm(10, 10, 1),                                   "omhw: sub w10, w10, #1 (strict ==1, NZCV-safe)")
    hw.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "omhw: cbnz w10, .no")
    hw.emit(enc_ldr_uimm(9, 9, 0xb78, 8),                             "omhw: ldr x9, [x9, #0xb78] (ois_cap)")
    hw.emit(lambda pc, L: enc_cbz(pc, L["no"], 9, False, True),       "omhw: cbz x9, .no (NULL guard)")
    hw.emit(enc_ldr_uimm(10, 9, 2, 1),                                "omhw: ldrb w10, [x9, #2]")
    hw.emit(AND_W10_3,                                                "omhw: and w10, w10, #3")
    hw.emit(EOR_W9_W10_3,                                             "omhw: eor w9, w10, #3 (0 iff ==3)")
    hw.emit(enc_br(11),                                               "omhw: br x11")
    hw.label("no")
    hw.emit(enc_movz(9, 1),                                           "omhw: mov w9, #1")
    hw.emit(enc_br(11),                                               "omhw: br x11")
    _check_fit(hw, CAVE_IS_PARK_PENDING, "CAVE_IS_OM_SYNC_HW")
    w += hw.finalize()

    # -------------------------------------------------------------------------
    # 1b. CAVE_IS_PARK_PENDING @ 0x11DDE80C4
    #     NZCV-safe leaf helper (`br x10`). Input: x9 = SYNC_STATE.
    #     Returns w12 == host_park_seq (!= 0) iff host_park_seq != park_ack_seq
    #     AND host_park_mount_gen == mount_gen; else w12 == 0!
    #     Clobbers only w12, w13, w14 (preserves x0..x9, x11, x15..x30, NZCV!).
    # -------------------------------------------------------------------------
    pp = AsmBlock(CAVE_IS_PARK_PENDING)
    pp.emit(enc_ldr_uimm(12, 9, OFF_HOST_PARK_SEQ, 4),                "pp: ldr w12, [x9, #host_park_seq]")
    pp.emit(enc_ldr_uimm(13, 9, OFF_PARK_ACK_SEQ, 4),                 "pp: ldr w13, [x9, #park_ack_seq]")
    pp.emit(enc_sub_reg(13, 12, 13),                                  "pp: sub w13, w12, w13 (NZCV-safe)")
    pp.emit(lambda pc, L: enc_cbz(pc, L["no"], 13, False),            "pp: cbz w13, .no")
    pp.emit(enc_ldr_uimm(13, 9, OFF_HOST_PARK_GEN, 4),                "pp: ldr w13, [x9, #host_park_gen]")
    pp.emit(enc_ldr_uimm(14, 9, OFF_MOUNT_GEN, 4),                    "pp: ldr w14, [x9, #mount_gen]")
    pp.emit(enc_sub_reg(13, 13, 14),                                  "pp: sub w13, w13, w14 (NZCV-safe)")
    pp.emit(lambda pc, L: enc_cbz(pc, L["yes"], 13, False),           "pp: cbz w13, .yes (pending!)")
    pp.label("no")
    pp.emit(enc_movz(12, 0),                                          "pp: mov w12, #0")
    pp.label("yes")
    pp.emit(enc_br(10),                                               "pp: br x10")
    _check_fit(pp, CAVE_IS_SYNC_BUS, "CAVE_IS_PARK_PENDING")
    w += pp.finalize()

    # -------------------------------------------------------------------------
    # 2. CAVE_IS_SYNC_BUS @ 0x11DDE80F0
    #    NZCV-safe leaf (`br x11`). Preserves x0..x8, x15..x30, NZCV.
    #    Returns w9 == 0 iff OM Sync IS hardware AND either:
    #      (CTRL_SYNC_EN == 1 && (cfg_flags & CFG_SYNC_ACTIVE_EN))
    #      OR (host_park_seq != park_ack_seq && host_park_mount_gen == mount_gen).
    # -------------------------------------------------------------------------
    sb = AsmBlock(CAVE_IS_SYNC_BUS)
    sb.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "sbus: adr x9, SYNC_STATE")
    sb.emit(lambda pc, L: enc_adr(pc, pc + 8, 10),                    "sbus: adr x10, .+8")
    sb.emit(lambda pc, L: enc_b(pc, CAVE_IS_PARK_PENDING),            "sbus: b CAVE_IS_PARK_PENDING")
    sb.emit(lambda pc, L: enc_cbz(pc, L["go_hw"], 12, True),          "sbus: cbnz w12, .go_hw (host park!)")
    sb.emit(enc_ldr_uimm(10, 9, OFF_CFG_FLAGS, 4),                 "sbus: ldr w10, [x9, #cfg_flags]")
    sb.emit(lambda pc, L: enc_tbz(pc, L["no"], 10, 0, False),         "sbus: tbz w10, #0, .no (SYNC_ACTIVE_EN)")
    sb.emit(lambda pc, L: enc_adr(pc, CTRL_SYNC_EN, 9),               "sbus: adr x9, CTRL_SYNC_EN")
    sb.emit(enc_ldr_uimm(10, 9, 0, 4),                                "sbus: ldr w10, [x9] (sync_en)")
    sb.emit(enc_sub_imm(10, 10, 1),                                   "sbus: sub w10, w10, #1")
    sb.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "sbus: cbnz w10, .no")
    sb.label("go_hw")
    sb.emit(lambda pc, L: enc_b(pc, CAVE_IS_OM_SYNC_HW),              "sbus: b CAVE_IS_OM_SYNC_HW")
    sb.label("no")
    sb.emit(enc_movz(9, 1),                                           "sbus: mov w9, #1")
    sb.emit(enc_br(11),                                               "sbus: br x11")
    _check_fit(sb, CAVE_IS_SYNC_ACTIVE, "CAVE_IS_SYNC_BUS")
    w += sb.finalize()

    # -------------------------------------------------------------------------
    # 3. CAVE_IS_SYNC_ACTIVE @ 0x11DDE8140
    #    NZCV-safe leaf (`br x11`). Preserves x0..x8, x13..x30, NZCV. (Clobbers x9, x10, x12.)
    #    Returns w9 == 0 iff CTRL_SYNC_EN==1 && (cfg_flags & SYNC_ACTIVE_EN)
    #    && ((probe_state==2 && last_probe_mount_gen==mount_gen) || PROTO_FORCE_01)
    #    && OM Sync IS hardware.
    # -------------------------------------------------------------------------
    sa = AsmBlock(CAVE_IS_SYNC_ACTIVE)
    sa.emit(lambda pc, L: enc_adr(pc, CTRL_SYNC_EN, 9),               "sact: adr x9, CTRL_SYNC_EN")
    sa.emit(enc_ldr_uimm(10, 9, 0, 4),                                "sact: ldr w10, [x9] (sync_en)")
    sa.emit(enc_sub_imm(10, 10, 1),                                   "sact: sub w10, w10, #1")
    sa.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "sact: cbnz w10, .no")
    sa.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "sact: adr x9, SYNC_STATE")
    sa.emit(enc_ldr_uimm(10, 9, OFF_CFG_FLAGS, 4),                 "sact: ldr w10, [x9, #cfg_flags]")
    sa.emit(lambda pc, L: enc_tbz(pc, L["no"], 10, 0, False),         "sact: tbz w10, #0, .no (SYNC_ACTIVE_EN)")
    sa.emit(lambda pc, L: enc_tbz(pc, L["go_hw"], 10, 4, True),       "sact: tbnz w10, #4, .go_hw (PROTO_FORCE_01)")
    sa.emit(enc_ldr_uimm(10, 9, OFF_PROBE_STATE, 4),                  "sact: ldr w10, [x9, #probe_state]")
    sa.emit(enc_sub_imm(10, 10, 2),                                   "sact: sub w10, w10, #2 (READY?)")
    sa.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "sact: cbnz w10, .no")
    sa.emit(enc_ldr_uimm(10, 9, OFF_LAST_PROBE_GEN, 4),               "sact: ldr w10, [x9, #last_probe_gen]")
    sa.emit(enc_ldr_uimm(12, 9, OFF_MOUNT_GEN, 4),                    "sact: ldr w12, [x9, #mount_gen]")
    sa.emit(enc_sub_reg(10, 10, 12),                                  "sact: sub w10, w10, w12 (same mount?)")
    sa.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "sact: cbnz w10, .no")
    sa.label("go_hw")
    sa.emit(lambda pc, L: enc_b(pc, CAVE_IS_OM_SYNC_HW),              "sact: b CAVE_IS_OM_SYNC_HW")
    sa.label("no")
    sa.emit(enc_movz(9, 1),                                           "sact: mov w9, #1")
    sa.emit(enc_br(11),                                               "sact: br x11")
    _check_fit(sa, CAVE_IS_OM_BODY_ELIG, "CAVE_IS_SYNC_ACTIVE")
    w += sa.finalize()

    # -------------------------------------------------------------------------
    # 4. CAVE_IS_OM_BODY_ELIG @ 0x11DDE81B0
    #    NZCV-safe leaf (`br x11`). Preserves x0..x8, x13..x30, NZCV. (Clobbers x9, x10, x12.)
    #    Returns w9 == 0 iff (cfg_flags & IBIS_CURVE_EN) && maker_id==0 (both places)
    #    AND either:
    #      - has_ois == 0 (Class 3: OM non-OIS), OR
    #      - has_ois == 1 && ois_cap!=NULL && (ois_cap[2]&3)==3 && probe READY && same mount
    #        && (algo_ver >= 1 || GEN1_MAX_STROKE).
    #    Excludes Class 4 (OM non-Sync OIS) & Class 5 (Pana/Sigma) -> 100% stock!
    # -------------------------------------------------------------------------
    be = AsmBlock(CAVE_IS_OM_BODY_ELIG)
    be.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "body: adr x9, SYNC_STATE")
    be.emit(enc_ldr_uimm(12, 9, OFF_CFG_FLAGS, 4),                 "body: ldr w12, [x9, #cfg_flags]")
    be.emit(lambda pc, L: enc_tbz(pc, L["no"], 12, 1, False),         "body: tbz w12, #1, .no (IBIS_CURVE_EN)")
    be.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_CTRL, 9),        "body: ldr x9, =LENS_CTRL")
    be.emit(enc_ldr_uimm(10, 9, 0x70, 4),                             "body: ldr w10, [x9, #0x70] (maker_id)")
    be.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "body: cbnz w10, .no")
    be.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_INFO, 9),        "body: ldr x9, =LENS_INFO")
    be.emit(enc_ldr_uimm(10, 9, 0x1518, 4),                           "body: ldr w10, [x9, #0x1518] (info maker)")
    be.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "body: cbnz w10, .no")
    be.emit(enc_ldr_uimm(10, 9, 0xbaa, 1),                            "body: ldrb w10, [x9, #0xbaa] (has_ois)")
    be.emit(lambda pc, L: enc_cbz(pc, L["yes"], 10, False),           "body: cbz w10, .yes (Class 3: OM non-OIS!)")
    be.emit(enc_sub_imm(10, 10, 1),                                   "body: sub w10, w10, #1 (strict ==1)")
    be.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "body: cbnz w10, .no")
    be.emit(enc_ldr_uimm(9, 9, 0xb78, 8),                             "body: ldr x9, [x9, #0xb78] (ois_cap)")
    be.emit(lambda pc, L: enc_cbz(pc, L["no"], 9, False, True),       "body: cbz x9, .no (Class 4 NULL)")
    be.emit(enc_ldr_uimm(10, 9, 2, 1),                                "body: ldrb w10, [x9, #2]")
    be.emit(AND_W10_3,                                                "body: and w10, w10, #3")
    be.emit(EOR_W9_W10_3,                                             "body: eor w9, w10, #3")
    be.emit(lambda pc, L: enc_cbz(pc, L["no"], 9, True),              "body: cbnz w9, .no (Class 4 non-Sync)")
    # OM Sync IS lens: require probe READY && same mount && (algo_ver >= 1 || GEN1_MAX_STROKE)
    be.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "body: adr x9, SYNC_STATE")
    be.emit(enc_ldr_uimm(10, 9, OFF_PROBE_STATE, 4),                  "body: ldr w10, [x9, #probe_state]")
    be.emit(enc_sub_imm(10, 10, 2),                                   "body: sub w10, w10, #2 (READY?)")
    be.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "body: cbnz w10, .no")
    be.emit(enc_ldr_uimm(10, 9, OFF_LAST_PROBE_GEN, 4),               "body: ldr w10, [x9, #last_probe_gen]")
    be.emit(enc_ldr_uimm(9, 9, OFF_MOUNT_GEN, 4),                     "body: ldr w9, [x9, #mount_gen]")
    be.emit(enc_sub_reg(10, 10, 9),                                   "body: sub w10, w10, w9 (same mount?)")
    be.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, True),             "body: cbnz w10, .no")
    be.emit(lambda pc, L: enc_tbz(pc, L["yes"], 12, 2, True),         "body: tbnz w12, #2, .yes (GEN1_MAX_STROKE)")
    be.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "body: adr x9, SYNC_STATE")
    be.emit(enc_ldr_uimm(10, 9, OFF_ALGO_VER, 4),                     "body: ldr w10, [x9, #algo_ver]")
    be.emit(lambda pc, L: enc_cbz(pc, L["no"], 10, False),            "body: cbz w10, .no (Gen 1 stock opt-out=11505)")
    be.label("yes")
    be.emit(enc_movz(9, 0),                                           "body: mov w9, #0 (eligible)")
    be.emit(enc_br(11),                                               "body: br x11")
    be.label("no")
    be.emit(enc_movz(9, 1),                                           "body: mov w9, #1 (stock)")
    be.emit(enc_br(11),                                               "body: br x11")
    _check_fit(be, CAVE_DIRTY_KICK, "CAVE_IS_OM_BODY_ELIG")
    w += be.finalize()

    # -------------------------------------------------------------------------
    # 5. CAVE_DIRTY_KICK @ 0x11DDE8240 (Hook @ 0x11DDF097C, orig = cbz w1, 0x11ddf09d0)
    #    Preserves x0 (&dirty_flg). Wakes stock bus-ready checks whenever probe,
    #    state update, or mount-bound host Park is pending and in_flight_cmd == 0.
    # -------------------------------------------------------------------------
    dk = AsmBlock(CAVE_DIRTY_KICK)
    dk.emit(lambda pc, L: enc_cbz(pc, L["wake"], 1, True),            "dkick: cbnz w1, .wake (already dirty)")
    _emit_call_detector(dk, CAVE_IS_SYNC_BUS, "ret_stock", "dkick")
    dk.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "dkick: adr x9, SYNC_STATE")
    dk.emit(enc_ldr_uimm(10, 9, OFF_IN_FLIGHT_CMD, 4),                "dkick: ldr w10, [x9, #in_flight_cmd]")
    dk.emit(lambda pc, L: enc_cbz(pc, L["ret_stock"], 10, True),      "dkick: cbnz w10, .ret_stock (busy)")
    # Pending mount-bound host Park?
    dk.emit(lambda pc, L: enc_adr(pc, pc + 8, 10),                    "dkick: adr x10, .+8")
    dk.emit(lambda pc, L: enc_b(pc, CAVE_IS_PARK_PENDING),            "dkick: b CAVE_IS_PARK_PENDING")
    dk.emit(lambda pc, L: enc_cbz(pc, L["wake"], 12, True),           "dkick: cbnz w12, .wake (host park!)")
    dk.label("chk_probe")
    dk.emit(enc_ldr_uimm(12, 9, OFF_CFG_FLAGS, 4),                 "dkick: ldr w12, [x9, #cfg_flags]")
    dk.emit(lambda pc, L: enc_tbz(pc, L["chk_key"], 12, 4, True),     "dkick: tbnz w12, #4, .chk_key (PROTO_FORCE_01)")
    dk.emit(enc_ldr_uimm(10, 9, OFF_PROBE_STATE, 4),                  "dkick: ldr w10, [x9, #probe_state]")
    dk.emit(enc_cmp_imm(10, 2),                                       "dkick: cmp w10, #2")
    dk.emit(lambda pc, L: enc_b_cond(pc, L["wake"], 3),               "dkick: b.lo .wake (probe_state < 2)")
    dk.emit(lambda pc, L: enc_b_cond(pc, L["ret_stock"], 8),          "dkick: b.hi .ret_stock (FAILED_STOCK)")
    dk.emit(enc_ldr_uimm(10, 9, OFF_LAST_PROBE_GEN, 4),               "dkick: ldr w10, [x9, #last_probe_gen]")
    dk.emit(enc_ldr_uimm(11, 9, OFF_MOUNT_GEN, 4),                    "dkick: ldr w11, [x9, #mount_gen]")
    dk.emit(enc_cmp_reg(10, 11),                                      "dkick: cmp w10, w11")
    dk.emit(lambda pc, L: enc_b_cond(pc, L["ret_stock"], 1),          "dkick: b.ne .ret_stock")
    dk.label("chk_key")
    dk.emit(enc_ldr_uimm(10, 9, OFF_DESIRED_KEY64, 8),                "dkick: ldr x10, [x9, #desired_key64]")
    dk.emit(enc_ldr_uimm(11, 9, OFF_ACK_KEY64, 8),                    "dkick: ldr x11, [x9, #ack_key64]")
    dk.emit(enc_cmp_reg(10, 11, is64=True),                           "dkick: cmp x10, x11")
    dk.emit(lambda pc, L: enc_b_cond(pc, L["ret_stock"], 0),          "dkick: b.eq .ret_stock (steady)")
    # Suppress redundant park when ack_key64 == ~0 (nothing sent yet) && desired is park (bit 63 == 1)
    dk.emit(enc_movn(12, 0, is64=True),                               "dkick: mov x12, #-1")
    dk.emit(enc_cmp_reg(11, 12, is64=True),                           "dkick: cmp x11, #-1")
    dk.emit(lambda pc, L: enc_b_cond(pc, L["wake"], 1),               "dkick: b.ne .wake")
    dk.emit(lambda pc, L: enc_tbz(pc, L["ret_stock"], 10, 63, True),  "dkick: tbnz x10, #63, .ret_stock (unneeded initial park)")
    dk.label("wake")
    dk.emit(lambda pc, L: enc_b(pc, 0x11DDF0980),                     "dkick: b 0x11ddf0980 (stock bus-ready checks)")
    dk.label("ret_stock")
    dk.emit(lambda pc, L: enc_b(pc, 0x11DDF09D0),                     "dkick: b 0x11ddf09d0 (ret)")
    _check_fit(dk, CAVE_DIRTY_DSP, "CAVE_DIRTY_KICK")
    w += dk.finalize()

    # -------------------------------------------------------------------------
    # 6. CAVE_DIRTY_DSP @ 0x11DDE826C (Hook @ 0x11DDF09A8 — PRE +0x10F sync check!)
    #    Stock +0x10F == 1 means synchronous Live View bus mode is active, where
    #    Panasonic lenses embed Dual IS inside CMD 0x0C (0x11DDF09E0) instead of
    #    CMD 0x3B. Olympus lenses MUST dispatch CMD 0x3B (0x11DDF09D4 -> h_sync =
    #    CAVE_SYNC_3B) in sync mode too; non-Sync lenses execute displaced
    #    `ldrb w1, [x1, #0x10f]` and return to 0x11DDF09AC (100% stock).
    # -------------------------------------------------------------------------
    dd = AsmBlock(CAVE_DIRTY_DSP)
    _emit_call_detector(dd, CAVE_IS_SYNC_BUS, "non_sync", "dirty")
    dd.emit(lambda pc, L: enc_b(pc, 0x11DDF09D4),                     "dirty: b 0x11ddf09d4 (send cmd#0x3b)")
    dd.label("non_sync")
    dd.emit(0x39443C21,                                               "dirty: orig ldrb w1, [x1, #0x10f]")
    dd.emit(lambda pc, L: enc_b(pc, 0x11DDF09AC),                     "dirty: b 0x11ddf09ac (stock)")
    _check_fit(dd, CAVE_SYNC_3B, "CAVE_DIRTY_DSP")
    w += dd.finalize()

    # -------------------------------------------------------------------------
    # 7. CAVE_SYNC_3B @ 0x11DDE8300 (CMD_TBL[0x3B].h_sync @ 0x11F5BE610)
    # -------------------------------------------------------------------------
    s3 = AsmBlock(CAVE_SYNC_3B)
    _emit_call_detector(s3, CAVE_IS_SYNC_BUS, "non_sync", "sync3b")
    s3.emit(lambda pc, L: enc_b(pc, 0x11DE11B30),                     "sync3b: b 0x11de11b30 (-> CAVE_CMD3B_WRAP)")
    s3.label("non_sync")
    s3.emit(lambda pc, L: enc_b(pc, 0x11DE0EFA0),                     "sync3b: b 0x11de0efa0 (stock complete no-op)")
    _check_fit(s3, CAVE_RATIO_GT, "CAVE_SYNC_3B")
    w += s3.finalize()

    # -------------------------------------------------------------------------
    # 8. CAVE_RATIO_GT @ 0x11DDE8320 (Hook @ 0x11DDEF348)
    # -------------------------------------------------------------------------
    rg = AsmBlock(CAVE_RATIO_GT)
    rg.emit(TST_W2_0C,                                                "ratio: orig tst w2, #0xc")
    rg.emit(lambda pc, L: enc_b_cond(pc, L["ok"], 1),                 "ratio: b.ne .ok (Pana)")
    _emit_call_detector(rg, CAVE_IS_SYNC_ACTIVE, "no", "ratio")
    rg.label("ok")
    rg.emit(lambda pc, L: enc_b(pc, 0x11DDEF350),                     "ratio: b 0x11ddef350")
    rg.label("no")
    rg.emit(lambda pc, L: enc_b(pc, 0x11DDEF388),                     "ratio: b 0x11ddef388")
    _check_fit(rg, CAVE_PAN_FLAG, "CAVE_RATIO_GT")
    w += rg.finalize()

    # -------------------------------------------------------------------------
    # 9. CAVE_PAN_FLAG @ 0x11DDE8340 (Hook @ 0x11DDEF3DC)
    # -------------------------------------------------------------------------
    pf = AsmBlock(CAVE_PAN_FLAG)
    pf.emit(TST_W3_0C,                                                "pan: orig tst w3, #0xc")
    pf.emit(lambda pc, L: enc_b_cond(pc, L["ok"], 1),                 "pan: b.ne .ok (Pana)")
    _emit_call_detector(pf, CAVE_IS_SYNC_ACTIVE, "no", "pan")
    pf.label("ok")
    pf.emit(lambda pc, L: enc_b(pc, 0x11DDEF3E4),                     "pan: b 0x11ddef3e4")
    pf.label("no")
    pf.emit(lambda pc, L: enc_b(pc, 0x11DDEF410),                     "pan: b 0x11ddef410")
    _check_fit(pf, CAVE_UI_STATUS, "CAVE_PAN_FLAG")
    w += pf.finalize()

    # -------------------------------------------------------------------------
    # 10. CAVE_UI_STATUS @ 0x11DDE8360 (Hook @ 0x11DAF58D4)
    # -------------------------------------------------------------------------
    ui = AsmBlock(CAVE_UI_STATUS)
    ui.emit(enc_ldr_uimm(0, 0, 0x1518, 4),                            "uists: orig ldr w0, [x0, #0x1518]")
    ui.emit(enc_cmp_imm(0, 2),                                        "uists: cmp w0, #2")
    ui.emit(lambda pc, L: enc_b_cond(pc, L["ok"], 0),                 "uists: b.eq .ok")
    _emit_call_detector(ui, CAVE_IS_SYNC_ACTIVE, "no", "uists")
    ui.label("ok")
    ui.emit(lambda pc, L: enc_b(pc, 0x11DAF58E0),                     "uists: b Dual IS bit 0x100")
    ui.label("no")
    ui.emit(lambda pc, L: enc_b(pc, 0x11DAF58B0),                     "uists: b stock")
    _check_fit(ui, CAVE_BIS_FLAG, "CAVE_UI_STATUS")
    w += ui.finalize()

    # -------------------------------------------------------------------------
    # 11. CAVE_BIS_FLAG @ 0x11DDE8390 (Hook @ 0x11DAF33DC)
    # -------------------------------------------------------------------------
    bf = AsmBlock(CAVE_BIS_FLAG)
    bf.emit(enc_ldr_uimm(0, 0, 0x1518, 4),                            "bisf: orig ldr w0, [x0, #0x1518]")
    bf.emit(enc_cmp_imm(0, 2),                                        "bisf: cmp w0, #2")
    bf.emit(lambda pc, L: enc_b_cond(pc, L["done"], 0),               "bisf: b.eq .done")
    _emit_call_detector(bf, CAVE_IS_SYNC_ACTIVE, "done", "bisf")
    bf.emit(enc_movz(0, 2),                                           "bisf: mov w0, #2")
    bf.label("done")
    bf.emit(lambda pc, L: enc_b(pc, 0x11DAF33E0),                     "bisf: b 0x11daf33e0")
    _check_fit(bf, CAVE_LV_MODE6, "CAVE_BIS_FLAG")
    w += bf.finalize()

    # -------------------------------------------------------------------------
    # 12. CAVE_LV_MODE6 @ 0x11DDE83C0 (Hook @ 0x11DDF0320)
    # -------------------------------------------------------------------------
    lv = AsmBlock(CAVE_LV_MODE6)
    lv.emit(lambda pc, L: enc_b_cond(pc, L["go"], 9),                 "lv6: b.ls .go")
    _emit_call_detector(lv, CAVE_IS_SYNC_ACTIVE, "skip", "lv6")
    lv.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_IS_STATE, 9),         "lv6: ldr x9, =IS_STATE")
    lv.emit(enc_ldr_uimm(10, 9, 0x1e, 1),                             "lv6: ldrb w10, [x9, #0x1e] (is_menu)")
    lv.emit(lambda pc, L: enc_cbz(pc, L["skip"], 10, False),          "lv6: cbz w10, .skip")
    lv.emit(enc_cmp_imm(10, 0xFF),                                    "lv6: cmp w10, #0xff")
    lv.emit(lambda pc, L: enc_b_cond(pc, L["skip"], 0),               "lv6: b.eq .skip")
    lv.label("go")
    lv.emit(lambda pc, L: enc_b(pc, 0x11DDF0324),                     "lv6: b 0x11ddf0324 (mode 6)")
    lv.label("skip")
    lv.emit(lambda pc, L: enc_b(pc, 0x11DDF0374),                     "lv6: b 0x11ddf0374 (stock)")
    _check_fit(lv, CAVE_BIS_MODE, "CAVE_LV_MODE6")
    w += lv.finalize()

    # -------------------------------------------------------------------------
    # 13. CAVE_BIS_MODE @ 0x11DDE8400 (Hook @ 0x11DAF5F88)
    # -------------------------------------------------------------------------
    bm = AsmBlock(CAVE_BIS_MODE)
    bm.emit(lambda pc, L: enc_b_cond(pc, L["ne"], 1),                 "bism: b.ne .ne")
    _emit_call_detector(bm, CAVE_IS_SYNC_ACTIVE, "non", "bism")
    bm.emit(lambda pc, L: enc_b(pc, 0x11DAF61E4),                     "bism: b 5-axis IBIS+OIS")
    bm.label("non")
    bm.emit(lambda pc, L: enc_b(pc, 0x11DAF61AC),                     "bism: b stock OIS only")
    bm.label("ne")
    bm.emit(lambda pc, L: enc_b(pc, 0x11DAF5F8C),                     "bism: b stock fallthrough")
    _check_fit(bm, CAVE_PANA_OIS, "CAVE_BIS_MODE")
    w += bm.finalize()

    # -------------------------------------------------------------------------
    # 14. CAVE_PANA_OIS @ 0x11DDE8430 (Hook @ 0x11DAF28E8)
    # -------------------------------------------------------------------------
    po = AsmBlock(CAVE_PANA_OIS)
    po.emit(enc_ldr_uimm(0, 0, 0x1518, 4),                            "panaois: orig ldr w0, [x0, #0x1518]")
    po.emit(enc_cmp_imm(0, 2),                                        "panaois: cmp w0, #2")
    po.emit(lambda pc, L: enc_b_cond(pc, L["done"], 0),               "panaois: b.eq .done")
    _emit_call_detector(po, CAVE_IS_SYNC_ACTIVE, "done", "panaois")
    po.emit(enc_movz(0, 2),                                           "panaois: mov w0, #2")
    po.label("done")
    po.emit(lambda pc, L: enc_b(pc, 0x11DAF28EC),                     "panaois: b 0x11daf28ec")
    _check_fit(po, CAVE_NONPANA, "CAVE_PANA_OIS")
    w += po.finalize()

    # -------------------------------------------------------------------------
    # 15. CAVE_NONPANA @ 0x11DDE8378 (Hook @ 0x11DAF2928 -> sensor-fusion drift gate)
    # -------------------------------------------------------------------------
    np = AsmBlock(CAVE_NONPANA)
    np.emit(enc_ldr_uimm(0, 0, 0x1518, 4),                            "nonpana: orig ldr w0, [x0, #0x1518]")
    np.emit(enc_cmp_imm(0, 2),                                        "nonpana: cmp w0, #2")
    np.emit(lambda pc, L: enc_b_cond(pc, L["done"], 0),               "nonpana: b.eq .done")
    _emit_call_detector(np, CAVE_IS_SYNC_ACTIVE, "done", "nonpana")
    np.emit(enc_movz(0, 2),                                           "nonpana: mov w0, #2")
    np.label("done")
    np.emit(lambda pc, L: enc_b(pc, 0x11DAF292C),                     "nonpana: b 0x11daf292c")
    _check_fit(np, CAVE_PAN_MODE, "CAVE_NONPANA")
    w += np.finalize()

    # -------------------------------------------------------------------------
    # 16. CAVE_PAN_MODE @ 0x11DDE8490 (Hook @ 0x11DAF5FB8)
    # -------------------------------------------------------------------------
    pm = AsmBlock(CAVE_PAN_MODE)
    pm.emit(enc_cmp_imm(1, 7),                                        "panmode: orig cmp w1, #7")
    pm.emit(lambda pc, L: enc_b_cond(pc, L["go_pan"], 0),             "panmode: b.eq .go_pan")
    pm.emit(enc_cmp_imm(1, 6),                                        "panmode: cmp w1, #6")
    pm.emit(lambda pc, L: enc_b_cond(pc, L["go_zero"], 1),            "panmode: b.ne .go_zero")
    _emit_call_detector(pm, CAVE_IS_SYNC_ACTIVE, "go_zero", "panmode")
    pm.label("go_pan")
    pm.emit(lambda pc, L: enc_b(pc, 0x11DAF6238),                     "panmode: b 0x11daf6238 (panning IBIS)")
    pm.label("go_zero")
    pm.emit(lambda pc, L: enc_b(pc, 0x11DAF5FC0),                     "panmode: b 0x11daf5fc0 (stock)")
    _check_fit(pm, CAVE_RATIO_SAFE_B80, "CAVE_PAN_MODE")
    w += pm.finalize()

    # -------------------------------------------------------------------------
    # 17. CAVE_RATIO_SAFE_B80 @ 0x11DDE84C0 (Hook @ 0x11DAF5C70, orig = ldr x0, [x0, #0xb80])
    #     Eliminates [LENS_INFO+0xB80] dereference on Olympus (maker_id == 0).
    #     Uses local CBNZ + unconditional +/-128 MiB B (never CBZ across 3 MiB!).
    # -------------------------------------------------------------------------
    rs = AsmBlock(CAVE_RATIO_SAFE_B80)
    rs.emit(enc_ldr_uimm(5, 0, 0x1518, 4),                            "rsb80: ldr w5, [x0, #0x1518] (maker_id)")
    rs.emit(lambda pc, L: enc_cbz(pc, L["pana"], 5, True),            "rsb80: cbnz w5, .pana (local +8B)")
    rs.emit(lambda pc, L: enc_b(pc, 0x11DAF5C7C),                     "rsb80: b 0x11daf5c7c (W5=0, skip +0xB80!)")
    rs.label("pana")
    rs.emit(enc_ldr_uimm(0, 0, 0xb80, 8),                             "rsb80: orig ldr x0, [x0, #0xb80]")
    rs.emit(lambda pc, L: enc_b(pc, 0x11DAF5C74),                     "rsb80: b 0x11daf5c74 (stock)")
    _check_fit(rs, CAVE_RATIO_CONT, "CAVE_RATIO_SAFE_B80")
    w += rs.finalize()

    # -------------------------------------------------------------------------
    # 18. CAVE_RATIO_CONT @ 0x11DDE84E0 (Hook @ 0x11DAF5D08, orig = mov x3, x0)
    #     Zeroes lower floor (W0=0, W3=0) for active OM Sync IS; preserves W1, W4..W8, W21..W24.
    # -------------------------------------------------------------------------
    rc = AsmBlock(CAVE_RATIO_CONT)
    _emit_call_detector(rc, CAVE_IS_SYNC_ACTIVE, "stock", "rcont")
    rc.emit(enc_movz(0, 0),                                           "rcont: mov w0, #0 (0% floor)")
    rc.emit(enc_movz(3, 0),                                           "rcont: mov w3, #0 (0% floor)")
    rc.emit(lambda pc, L: enc_b(pc, 0x11DAF5D0C),                     "rcont: b 0x11daf5d0c")
    rc.label("stock")
    rc.emit(enc_mov_reg64(3, 0),                                      "rcont: orig mov x3, x0")
    rc.emit(lambda pc, L: enc_b(pc, 0x11DAF5D0C),                     "rcont: b 0x11daf5d0c")
    _check_fit(rc, CAVE_IBIS_MAKER, "CAVE_RATIO_CONT")
    w += rc.finalize()

    # -------------------------------------------------------------------------
    # 19. CAVE_IBIS_MAKER @ 0x11DDE8510 (Hook @ 0x11DAF1F58, orig = b.ne 0x11daf1f2c)
    #     Allows stock maker_id==2 OR (CAVE_IS_OM_BODY_ELIG && [LENS_INFO+0x2F48] != NULL).
    # -------------------------------------------------------------------------
    im = AsmBlock(CAVE_IBIS_MAKER)
    im.emit(lambda pc, L: enc_b_cond(pc, L["allow"], 0),              "imkr: b.eq .allow (stock maker==2)")
    _emit_call_detector(im, CAVE_IS_OM_BODY_ELIG, "reject", "imkr")
    # Defensive NULL guard on [LENS_INFO + 0x2F48] before loc_11DAF1FFC -> LDRH W0, [X0, #0x18]
    im.emit(enc_ldr_uimm(9, 20, 1088, 8),                             "imkr: ldr x9, [x20, #1088] (=LENS_INFO)")
    im.emit(enc_ldr_uimm(9, 9, 0x2f48, 8),                            "imkr: ldr x9, [x9, #0x2f48]")
    im.emit(lambda pc, L: enc_cbz(pc, L["reject"], 9, False, True),   "imkr: cbz x9, .reject (NULL guard)")
    im.label("allow")
    im.emit(lambda pc, L: enc_b(pc, 0x11DAF1F5C),                     "imkr: b 0x11daf1f5c (enter slow-shutter)")
    im.label("reject")
    im.emit(lambda pc, L: enc_b(pc, 0x11DAF1F2C),                     "imkr: b 0x11daf1f2c (stock reject)")
    _check_fit(im, CAVE_IBIS_CURVE, "CAVE_IBIS_MAKER")
    w += im.finalize()

    # -------------------------------------------------------------------------
    # 20. CAVE_IBIS_CURVE @ 0x11DDE8550 (Hook @ 0x11DAF3C10, orig = cbz w10, 0x11daf3d5c)
    #     Preserves ALL live registers (W9, W10, W11, W12 are ALL live across 0x11DAF3C10!).
    # -------------------------------------------------------------------------
    ic = AsmBlock(CAVE_IBIS_CURVE)
    ic.emit(lambda pc, L: enc_cbz(pc, L["allow"], 10, True),          "icrv: cbnz w10, .allow (stock non-OM)")
    ic.emit(enc_stp64_pre(9, 10, 31, -32),                            "icrv: stp x9, x10, [sp, #-32]!")
    ic.emit(enc_stp64_off(11, 12, 31, 16),                            "icrv: stp x11, x12, [sp, #16]")
    ic.emit(lambda pc, L: enc_adr(pc, pc + 8, 11),                    "icrv: adr x11, .+8")
    ic.emit(lambda pc, L: enc_b(pc, CAVE_IS_OM_BODY_ELIG),            "icrv: b CAVE_IS_OM_BODY_ELIG")
    ic.emit(lambda pc, L: enc_cbz(pc, L["pop_rej"], 9, True),         "icrv: cbnz w9, .pop_rej")
    ic.emit(enc_ldp64_off(11, 12, 31, 16),                            "icrv: ldp x11, x12, [sp, #16]")
    ic.emit(enc_ldp64_post(9, 10, 31, 32),                            "icrv: ldp x9, x10, [sp], #32")
    ic.label("allow")
    ic.emit(lambda pc, L: enc_b(pc, 0x11DAF3C14),                     "icrv: b 0x11daf3c14 (true focal curve)")
    ic.label("pop_rej")
    ic.emit(enc_ldp64_off(11, 12, 31, 16),                            "icrv: ldp x11, x12, [sp, #16]")
    ic.emit(enc_ldp64_post(9, 10, 31, 32),                            "icrv: ldp x9, x10, [sp], #32")
    ic.emit(lambda pc, L: enc_b(pc, 0x11DAF3D5C),                     "icrv: b 0x11daf3d5c (stock fallback)")
    _check_fit(ic, CAVE_RX_GUARD, "CAVE_IBIS_CURVE")
    w += ic.finalize()

    # -------------------------------------------------------------------------
    # 21. CAVE_RX_GUARD @ 0x11DDE8444 (Hook @ 0x11DDFCC38, orig = strh w0, [x1, #24])
    #     Guards BOTH W0 == 0 AND W0 > 512 when TX_DESC.rx_buf == SYNC_RX_BUF:
    #     clears [X20], writes TX_DESC+0x18 = 1 (so the completion handler computes 1-1 = 0 bytes
    #     logged!), and jumps straight to 0x11DDFCE10 (0 bytes written to SYNC_RX_BUF).
    # -------------------------------------------------------------------------
    rx = AsmBlock(CAVE_RX_GUARD)
    rx.emit(enc_ldr_uimm(9, 1, 0x10, 8),                              "rxg: ldr x9, [x1, #0x10] (rx_buf)")
    rx.emit(lambda pc, L: enc_adr(pc, SYNC_RX_BUF, 10),               "rxg: adr x10, SYNC_RX_BUF")
    rx.emit(enc_cmp_reg(9, 10, is64=True),                            "rxg: cmp x9, x10")
    rx.emit(lambda pc, L: enc_b_cond(pc, L["stock"], 1),              "rxg: b.ne .stock (other transfer)")
    rx.emit(lambda pc, L: enc_cbz(pc, L["zero_len"], 0, False),       "rxg: cbz w0, .zero_len")
    rx.emit(enc_cmp_imm(0, SYNC_RX_BUF_SIZE),                         "rxg: cmp w0, #512")
    rx.emit(lambda pc, L: enc_b_cond(pc, L["ovf_len"], 8),            "rxg: b.hi .ovf_len")
    rx.label("stock")
    rx.emit(enc_str_uimm(0, 1, 24, 2),                                "rxg: orig strh w0, [x1, #24]")
    rx.emit(lambda pc, L: enc_b(pc, 0x11DDFCC3C),                     "rxg: b 0x11ddfcc3c")
    rx.label("zero_len")
    rx.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "rxg: adr x9, SYNC_STATE")
    rx.emit(enc_ldr_uimm(10, 9, OFF_RX_ZERO_DROPS, 4),                "rxg: ldr w10, [x9, #rx_zero_drops]")
    rx.emit(enc_add_imm(10, 10, 1),                                   "rxg: add w10, w10, #1")
    rx.emit(enc_str_uimm(10, 9, OFF_RX_ZERO_DROPS, 4),                "rxg: str w10, [x9, #rx_zero_drops]")
    rx.emit(lambda pc, L: enc_b(pc, L["abort"]),                      "rxg: b .abort")
    rx.label("ovf_len")
    rx.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "rxg: adr x9, SYNC_STATE")
    rx.emit(enc_ldr_uimm(10, 9, OFF_RX_OVF_DROPS, 4),                 "rxg: ldr w10, [x9, #rx_ovf_drops]")
    rx.emit(enc_add_imm(10, 10, 1),                                   "rxg: add w10, w10, #1")
    rx.emit(enc_str_uimm(10, 9, OFF_RX_OVF_DROPS, 4),                 "rxg: str w10, [x9, #rx_ovf_drops]")
    rx.label("abort")
    rx.emit(enc_str_uimm(31, 20, 0, 2),                               "rxg: strh wzr, [x20] (clear rem len)")
    rx.emit(enc_movz(0, 1),                                           "rxg: mov w0, #1 (safe logger sentinel)")
    rx.emit(enc_str_uimm(0, 1, 24, 2),                                "rxg: strh w0, [x1, #24] (1-1 = 0 logged!)")
    rx.emit(lambda pc, L: enc_b(pc, 0x11DDFCE10),                     "rxg: b 0x11ddfce10 (skip all RX bursts)")
    _check_fit(rx, CAVE_SPI_ERR_COMMON, "CAVE_RX_GUARD")
    w += rx.finalize()

    # -------------------------------------------------------------------------
    # 21b. CAVE_SPI_ERR_COMMON @ 0x11DDE849C (shared tail-called leaf `ret`)
    #      Inputs: x9 = SYNC_STATE, w10 = failed cmd (1/2=probe, 3=0x6009).
    #      Increments tx_err_cnt, accounts probe_retries (cap 3) or tx_consec_err
    #      (cap 5) -> FAILED_STOCK, and invalidates ack_key64 = ~0 on stage-3 error!
    # -------------------------------------------------------------------------
    ec = AsmBlock(CAVE_SPI_ERR_COMMON)
    ec.emit(enc_ldr_uimm(3, 9, OFF_TX_ERR_CNT, 4),                    "serr: ldr w3, [x9, #tx_err_cnt]")
    ec.emit(enc_add_imm(3, 3, 1),                                     "serr: add w3, w3, #1")
    ec.emit(enc_str_uimm(3, 9, OFF_TX_ERR_CNT, 4),                    "serr: str w3, [x9, #tx_err_cnt]")
    ec.emit(enc_cmp_imm(10, 3),                                       "serr: cmp w10, #3")
    ec.emit(lambda pc, L: enc_b_cond(pc, L["err_st3"], 0),            "serr: b.eq .err_st3")
    ec.emit(enc_ldr_uimm(3, 9, OFF_PROBE_RETRIES, 4),                 "serr: ldr w3, [x9, #probe_retries]")
    ec.emit(enc_add_imm(3, 3, 1),                                     "serr: add w3, w3, #1")
    ec.emit(enc_str_uimm(3, 9, OFF_PROBE_RETRIES, 4),                 "serr: str w3, [x9, #probe_retries]")
    ec.emit(enc_cmp_imm(3, 3),                                        "serr: cmp w3, #3")
    ec.emit(lambda pc, L: enc_b_cond(pc, L["ret"], 3),                "serr: b.lo .ret")
    ec.emit(enc_movz(3, 3),                                           "serr: mov w3, #3 (FAILED_STOCK)")
    ec.emit(enc_str_uimm(3, 9, OFF_PROBE_STATE, 4),                   "serr: str w3, [x9, #probe_state]")
    ec.emit(RET_INSN,                                                 "serr: ret")
    ec.label("err_st3")
    # Invalidate ack_key64 = 0xFFFFFFFFFFFFFFFF so A->B(fail)->A schedules corrective TX!
    ec.emit(enc_movn(3, 0, is64=True),                                "serr: mov x3, #-1")
    ec.emit(enc_str_uimm(3, 9, OFF_ACK_KEY64, 8),                     "serr: str x3, [x9, #ack_key64]")
    ec.emit(enc_ldr_uimm(3, 9, OFF_TX_CONSEC_ERR, 4),                 "serr: ldr w3, [x9, #tx_consec_err]")
    ec.emit(enc_add_imm(3, 3, 1),                                     "serr: add w3, w3, #1")
    ec.emit(enc_str_uimm(3, 9, OFF_TX_CONSEC_ERR, 4),                 "serr: str w3, [x9, #tx_consec_err]")
    ec.emit(enc_cmp_imm(3, 5),                                        "serr: cmp w3, #5")
    ec.emit(lambda pc, L: enc_b_cond(pc, L["ret"], 3),                "serr: b.lo .ret")
    ec.emit(enc_movz(3, 3),                                           "serr: mov w3, #3 (FAILED_STOCK)")
    ec.emit(enc_str_uimm(3, 9, OFF_PROBE_STATE, 4),                   "serr: str w3, [x9, #probe_state]")
    ec.label("ret")
    ec.emit(RET_INSN,                                                 "serr: ret")
    _check_fit(ec, CAVE_CMD3B_WRAP, "CAVE_SPI_ERR_COMMON")
    w += ec.finalize()

    # -------------------------------------------------------------------------
    # 22. CAVE_CMD3B_WRAP @ 0x11DDE84F8 (Hook @ 0x11DE11B40, orig = b 0x11de10390)
    #     Catches 100% of callback-free exits from the SPI command handler synchronously,
    #     checks in_flight_mount_gen == mount_gen FIRST, clears in_flight_cmd AFTER,
    #     and tail-calls CAVE_SPI_ERR_COMMON on matching mount!
    # -------------------------------------------------------------------------
    cw = AsmBlock(CAVE_CMD3B_WRAP)
    cw.emit(STR_X30_PRE16,                                            "cwrap: str x30, [sp, #-16]!")
    cw.emit(lambda pc, L: enc_bl(pc, 0x11DE10390),                    "cwrap: bl 0x11de10390 (sync to completion)")
    cw.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "cwrap: adr x9, SYNC_STATE")
    cw.emit(enc_ldr_uimm(10, 9, OFF_IN_FLIGHT_CMD, 4),                "cwrap: ldr w10, [x9, #in_flight_cmd]")
    cw.emit(lambda pc, L: enc_cbz(pc, L["ret"], 10, False),           "cwrap: cbz w10, .ret (callback handled)")
    cw.emit(enc_ldr_uimm(11, 9, OFF_IN_FLIGHT_GEN, 4),                "cwrap: ldr w11, [x9, #in_flight_gen]")
    cw.emit(enc_ldr_uimm(12, 9, OFF_MOUNT_GEN, 4),                    "cwrap: ldr w12, [x9, #mount_gen]")
    cw.emit(enc_cmp_reg(11, 12),                                      "cwrap: cmp w11, w12 (gen match FIRST)")
    cw.emit(lambda pc, L: enc_b_cond(pc, L["clear_ret"], 1),          "cwrap: b.ne .clear_ret (stale mount)")
    cw.emit(enc_movz(11, 0x0001),                                     "cwrap: movz w11, #0x0001")
    cw.emit(enc_movk(11, 0xDEAD, hw=1),                               "cwrap: movk w11, #0xdead, lsl #16")
    cw.emit(enc_str_uimm(11, 9, OFF_LAST_ERR_STATUS, 4),              "cwrap: str w11, [x9, #last_err_status]")
    cw.emit(enc_str_uimm(31, 9, OFF_IN_FLIGHT_CMD, 4),                "cwrap: str wzr, [x9, #in_flight_cmd]")
    cw.emit(LDR_X30_POST16,                                           "cwrap: ldr x30, [sp], #16")
    cw.emit(lambda pc, L: enc_b(pc, CAVE_SPI_ERR_COMMON),             "cwrap: b CAVE_SPI_ERR_COMMON")
    cw.label("clear_ret")
    cw.emit(enc_str_uimm(31, 9, OFF_IN_FLIGHT_CMD, 4),                "cwrap: str wzr, [x9, #in_flight_cmd]")
    cw.label("ret")
    cw.emit(LDR_X30_POST16,                                           "cwrap: ldr x30, [sp], #16")
    cw.emit(RET_INSN,                                                 "cwrap: ret")
    _check_fit(cw, CAVE_COMPUTE_SYNC, "CAVE_CMD3B_WRAP")
    w += cw.finalize()

    # -------------------------------------------------------------------------
    # 23. CAVE_COMPUTE_SYNC @ 0x11DDE8690
    #     Leaf helper (`br x11`). Preserves x0, x18..x30, sp.
    #     Returns:
    #       w12 = is_mode (incl. 0x0020 if caps_flags & 2)
    #       w13 = ratio_yaw (0..128), w14 = ratio_pitch (0..128)
    #       w15 = hpf_val (u16), w4 = int1/d2 (u16), w5 = int2/d2 (u16)
    #       w6  = is_park (1=3B Park, 0=Active)
    #       w7  = live_raw telemetry word
    #       x16 = desired_key64 (64-bit collision-free key; never 0xFFFFFFFFFFFFFFFF)
    # -------------------------------------------------------------------------
    cs = AsmBlock(CAVE_COMPUTE_SYNC)
    cs.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_IS_STATE, 17),        "cs: ldr x17, =IS_STATE")
    cs.emit(enc_ldr_uimm(1, 17, 0x1e, 1),                             "cs: ldrb w1, [x17, #0x1e] (is_menu)")
    cs.emit(enc_ldr_uimm(2, 17, 0x10a, 1),                            "cs: ldrb w2, [x17, #0x10a] (is_movie)")
    cs.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_DUAL_BASE, 17),       "cs: ldr x17, =DUAL_BASE")
    cs.emit(enc_ldr_uimm(3, 17, 0x08, 1),                             "cs: ldrb w3, [x17, #0x08] (ois_paused)")
    cs.emit(enc_ldr_uimm(4, 17, 0x20, 1),                             "cs: ldrb w4, [x17, #0x20] (ratio_200)")
    cs.emit(enc_ldr_uimm(5, 17, 0x21, 1),                             "cs: ldrb w5, [x17, #0x21] (dual_flags)")
    cs.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_BIS_STATE, 17),       "cs: ldr x17, =BIS_STATE")
    cs.emit(enc_ldr_uimm(6, 17, 0x2e, 2),                             "cs: ldrh w6, [x17, #0x2e] (axis_mask)")
    cs.emit(enc_ldr_uimm(7, 17, 0x30, 4),                             "cs: ldr  w7, [x17, #0x30] (bis_mode)")
    cs.emit(enc_ldr_uimm(9, 17, 0x38, 4),                             "cs: ldr  w9, [x17, #0x38] (run_state)")

    # Pack live_raw into w8 temporarily (saved to w7 at end!)
    cs.emit(enc_orr_reg32(8, 4, 5, 8),                                "cs: orr w8, w4, w5, lsl #8")
    cs.emit(enc_and_lowbits(10, 7, 8),                                "cs: and w10, w7, #0xff")
    cs.emit(enc_orr_reg32(8, 8, 10, 16),                              "cs: orr w8, w8, w10, lsl #16")
    cs.emit(enc_orr_reg32(8, 8, 1, 24),                               "cs: orr w8, w8, w1, lsl #24 (live_raw)")

    # Explicit mount-bound host Park takes top priority!
    cs.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 17),             "cs: adr x17, SYNC_STATE")
    cs.emit(enc_mov_reg64(15, 9),                                     "cs: mov x15, x9 (save run_state)")
    cs.emit(enc_mov_reg64(9, 17),                                     "cs: mov x9, x17")
    cs.emit(lambda pc, L: enc_adr(pc, pc + 8, 10),                    "cs: adr x10, .+8")
    cs.emit(lambda pc, L: enc_b(pc, CAVE_IS_PARK_PENDING),            "cs: b CAVE_IS_PARK_PENDING")
    cs.emit(lambda pc, L: enc_cbz(pc, L["park"], 12, True),           "cs: cbnz w12, .park (host Park!)")
    cs.emit(enc_mov_reg64(9, 15),                                     "cs: mov x9, x15 (restore run_state)")

    cs.label("chk_active")
    cs.emit(enc_ldr_uimm(10, 17, OFF_CFG_FLAGS, 4),                "cs: ldr w10, [x17, #cfg_flags]")
    cs.emit(lambda pc, L: enc_tbz(pc, L["park"], 10, 0, False),       "cs: tbz w10, #0, .park (SYNC_ACTIVE_EN)")
    cs.emit(lambda pc, L: enc_adr(pc, CTRL_SYNC_EN, 16),              "cs: adr x16, CTRL_SYNC_EN")
    cs.emit(enc_ldr_uimm(10, 16, 0, 4),                               "cs: ldr w10, [x16]")
    cs.emit(enc_cmp_imm(10, 1),                                       "cs: cmp w10, #1")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["park"], 1),               "cs: b.ne .park")
    cs.emit(lambda pc, L: enc_cbz(pc, L["park"], 1, False),           "cs: cbz w1, .park (is_menu==0)")
    cs.emit(enc_cmp_imm(1, 0xFF),                                     "cs: cmp w1, #0xff")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["park"], 0),               "cs: b.eq .park (uninit)")
    cs.emit(lambda pc, L: enc_cbz(pc, L["park"], 3, True),            "cs: cbnz w3, .park (ois_paused)")
    cs.emit(enc_cmp_imm(7, 3),                                        "cs: cmp w7, #3 (body-only)")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["park"], 0),               "cs: b.eq .park")
    cs.emit(lambda pc, L: enc_cbz(pc, L["park"], 9, False),           "cs: cbz w9, .park (run_state==0)")

    # Active Sync IS: ratio_128 = min(128, (ratio_200 * 128 + 100) / 200) -> w13, w14
    cs.emit(enc_lsl_imm32(13, 4, 7),                                  "cs: lsl w13, w4, #7")
    cs.emit(enc_add_imm(13, 13, 100),                                 "cs: add w13, w13, #100")
    cs.emit(enc_movz(10, 200),                                        "cs: mov w10, #200")
    cs.emit(enc_udiv(13, 13, 10),                                     "cs: udiv w13, w13, w10")
    cs.emit(enc_cmp_imm(13, 0x80),                                    "cs: cmp w13, #0x80")
    cs.emit(enc_movz(10, 0x80),                                       "cs: mov w10, #0x80")
    cs.emit(enc_csel32(13, 13, 10, 9),                                "cs: csel w13, w13, w10, ls (ratio_yaw)")
    cs.emit(enc_mov_reg32(14, 13),                                    "cs: mov w14, w13 (ratio_pitch)")

    # Base is_mode = 0x0041; Movie check BEFORE S1/Exp AND BEFORE panning-axis zeroing!
    cs.emit(enc_movz(12, 0x0041),                                     "cs: mov w12, #0x0041")
    cs.emit(enc_cmp_imm(2, 1),                                        "cs: cmp w2, #1 (is_movie?)")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["movie_slot"], 0),         "cs: b.eq .movie_slot (suppress S1 & Pan!)")

    # Stills: check S1/Exp -> mode_slot in w3 (0=LV, 1=Exp, 2=Movie)
    cs.emit(enc_movz(3, 0),                                           "cs: mov w3, #0 (slot=LV)")
    cs.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_INFO, 16),       "cs: ldr x16, =LENS_INFO")
    cs.emit(enc_ldr_uimm(9, 16, 0x468, 1),                            "cs: ldrb w9, [x16, #0x468] (S1)")
    cs.emit(enc_ldr_uimm(10, 16, 0xcd5, 1),                           "cs: ldrb w10, [x16, #0xcd5] (Exp)")
    cs.emit(enc_orr_reg32(9, 9, 10, 0),                               "cs: orr w9, w9, w10")
    cs.emit(lambda pc, L: enc_cbz(pc, L["chk_pan"], 9, False),        "cs: cbz w9, .chk_pan")
    cs.emit(ORR_W12_2,                                                "cs: orr w12, w12, #2 (0x0043)")
    cs.emit(enc_movz(3, 1),                                           "cs: mov w3, #1 (slot=Exp)")

    # Stills Panning Menu (is_menu in {2, 3, 6, 7})
    cs.label("chk_pan")
    cs.emit(enc_cmp_imm(1, 2),                                        "cs: cmp w1, #2")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["do_pan"], 0),             "cs: b.eq .do_pan")
    cs.emit(enc_cmp_imm(1, 3),                                        "cs: cmp w1, #3")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["do_pan"], 0),             "cs: b.eq .do_pan")
    cs.emit(enc_cmp_imm(1, 6),                                        "cs: cmp w1, #6")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["do_pan"], 0),             "cs: b.eq .do_pan")
    cs.emit(enc_cmp_imm(1, 7),                                        "cs: cmp w1, #7")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["calc_filters"], 1),       "cs: b.ne .calc_filters")
    cs.label("do_pan")
    cs.emit(enc_movz(15, 0),                                          "cs: mov w15, #0 (pan_any=0)")
    cs.emit(lambda pc, L: enc_tbz(pc, L["pan_p"], 6, 0, True),        "cs: tbnz w6, #0, .pan_p")
    cs.emit(enc_movz(13, 0),                                          "cs: mov w13, #0 (yaw released)")
    cs.emit(enc_movz(15, 1),                                          "cs: mov w15, #1")
    cs.label("pan_p")
    cs.emit(lambda pc, L: enc_tbz(pc, L["pan_end"], 6, 1, True),      "cs: tbnz w6, #1, .pan_end")
    cs.emit(enc_movz(14, 0),                                          "cs: mov w14, #0 (pitch released)")
    cs.emit(enc_movz(15, 1),                                          "cs: mov w15, #1")
    cs.label("pan_end")
    cs.emit(lambda pc, L: enc_cbz(pc, L["calc_filters"], 15, False),  "cs: cbz w15, .calc_filters")
    cs.emit(ORR_W12_4,                                                "cs: orr w12, w12, #4 (0x45/0x47)")
    cs.emit(lambda pc, L: enc_b(pc, L["calc_filters"]),               "cs: b .calc_filters")

    cs.label("movie_slot")
    cs.emit(enc_movz(3, 2),                                           "cs: mov w3, #2 (slot=Movie)")

    # Compute Sync IS HPF (w15) and Integrators/d2 (w4, w5) from f_16 = f_mm * 16 (w1)
    cs.label("calc_filters")
    # caps_flags bit 1 -> is_mode |= 0x20
    cs.emit(enc_ldr_uimm(9, 17, OFF_CAPS_FLAGS, 4),                "cs: ldr w9, [x17, #caps_flags]")
    cs.emit(lambda pc, L: enc_tbz(pc, L["no_f20_act"], 9, 1, False),  "cs: tbz w9, #1, .no_f20_act")
    cs.emit(ORR_W12_20,                                               "cs: orr w12, w12, #0x20")
    cs.label("no_f20_act")
    # Determine effective proto_byte -> w2 (0x01 if PROTO_FORCE_01 else proto_frozen or 0x0D)
    cs.emit(enc_ldr_uimm(9, 17, OFF_CFG_FLAGS, 4),                 "cs: ldr w9, [x17, #cfg_flags]")
    cs.emit(lambda pc, L: enc_tbz(pc, L["use_pf"], 9, 4, False),      "cs: tbz w9, #4, .use_pf")
    cs.emit(enc_movz(2, 0x01),                                        "cs: mov w2, #0x01 (force 5B)")
    cs.emit(enc_movz(15, 0),                                          "cs: mov w15, #0 (no HPF in 5B)")
    cs.emit(enc_movz(4, 0),                                           "cs: mov w4, #0")
    cs.emit(enc_movz(5, 0),                                           "cs: mov w5, #0")
    cs.emit(enc_movz(6, 0),                                           "cs: mov w6, #0 (active)")
    cs.emit(lambda pc, L: enc_b(pc, L["pack_key"]),                   "cs: b .pack_key")

    cs.label("use_pf")
    cs.emit(enc_ldr_uimm(2, 17, OFF_PROTO_FROZEN, 4),                 "cs: ldr w2, [x17, #proto_frozen]")
    cs.emit(lambda pc, L: enc_cbz(pc, L["pf_ok"], 2, True),           "cs: cbnz w2, .pf_ok")
    cs.emit(enc_movz(2, 0x0D),                                        "cs: mov w2, #0x0d (fallback)")
    cs.label("pf_ok")
    # f_16 = (f_mm or 50) << 4 -> w1
    cs.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_INFO, 16),       "cs: ldr x16, =LENS_INFO")
    cs.emit(enc_ldr_uimm(1, 16, 0x14ac, 2),                           "cs: ldrh w1, [x16, #0x14ac] (f_mm)")
    cs.emit(lambda pc, L: enc_cbz(pc, L["have_f"], 1, True),          "cs: cbnz w1, .have_f")
    cs.emit(enc_movz(1, 50),                                          "cs: mov w1, #50")
    cs.label("have_f")
    cs.emit(enc_lsl_imm32(1, 1, 4),                                   "cs: lsl w1, w1, #4 (f_16)")

    # HPF: slot != 0 (Exp/Movie) -> flat 5 (Gen2+) or 14 (Gen1); slot == 0 (LV) -> 9-pt interp
    cs.emit(enc_ldr_uimm(9, 17, OFF_ALGO_VER, 4),                     "cs: ldr w9, [x17, #algo_ver]")
    cs.emit(lambda pc, L: enc_cbz(pc, L["hpf_lv"], 3, False),         "cs: cbz w3, .hpf_lv (slot==0)")
    cs.emit(enc_movz(15, 5),                                          "cs: mov w15, #5 (Gen2+ Exp/Mov)")
    cs.emit(enc_movz(10, 14),                                         "cs: mov w10, #14 (Gen1 Exp/Mov)")
    cs.emit(enc_cmp_imm(9, 0),                                        "cs: cmp w9, #0")
    cs.emit(enc_csel32(15, 10, 15, 0),                                "cs: csel w15, w10, w15, eq")
    cs.emit(lambda pc, L: enc_b(pc, L["calc_int"]),                   "cs: b .calc_int")

    cs.label("hpf_lv")
    # x4 = axis ptr, x5 = y ptr (Gen2 if algo_ver >= 1 else Gen1)
    cs.emit(enc_add_imm(4, 17, OFF_LUT_HPF_AXIS, is64=True),          "cs: add x4, x17, #OFF_LUT_HPF_AXIS")
    cs.emit(enc_add_imm(5, 17, OFF_LUT_HPF_G1_LV, is64=True),         "cs: add x5, x17, #OFF_LUT_HPF_G1_LV")
    cs.emit(lambda pc, L: enc_cbz(pc, L["hpf_go"], 9, False),         "cs: cbz w9, .hpf_go")
    cs.emit(enc_add_imm(5, 17, OFF_LUT_HPF_G2_LV, is64=True),         "cs: add x5, x17, #OFF_LUT_HPF_G2_LV")
    cs.label("hpf_go")
    # Clamp low: f_16 <= axis[0] -> y[0]
    cs.emit(enc_ldr_uimm(9, 4, 0, 2),                                 "cs: ldrh w9, [x4] (x0)")
    cs.emit(enc_cmp_reg(1, 9),                                        "cs: cmp w1, w9")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["hpf_hi_chk"], 8),         "cs: b.hi .hpf_hi_chk")
    cs.emit(enc_ldr_uimm(15, 5, 0, 2),                                "cs: ldrh w15, [x5] (y0)")
    cs.emit(lambda pc, L: enc_b(pc, L["calc_int"]),                   "cs: b .calc_int")
    cs.label("hpf_hi_chk")
    # Clamp high: f_16 >= axis[8] -> y[8]
    cs.emit(enc_ldr_uimm(9, 4, 16, 2),                                "cs: ldrh w9, [x4, #16] (x8)")
    cs.emit(enc_cmp_reg(1, 9),                                        "cs: cmp w1, w9")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["hpf_scan"], 3),           "cs: b.lo .hpf_scan")
    cs.emit(enc_ldr_uimm(15, 5, 16, 2),                               "cs: ldrh w15, [x5, #16] (y8)")
    cs.emit(lambda pc, L: enc_b(pc, L["calc_int"]),                   "cs: b .calc_int")
    cs.label("hpf_scan")
    # Loop i = 0..7 in w6 until f_16 <= axis[i+1]
    cs.emit(enc_movz(6, 0),                                           "cs: mov w6, #0 (i)")
    cs.label("hpf_loop")
    cs.emit(enc_add_imm(7, 6, 1),                                     "cs: add w7, w6, #1 (i+1)")
    cs.emit(enc_ldr_reg_u16(9, 4, 7),                                 "cs: ldrh w9, [x4, w7, uxtw #1] (x_{i+1})")
    cs.emit(enc_cmp_reg(1, 9),                                        "cs: cmp w1, w9")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["hpf_interp"], 9),         "cs: b.ls .hpf_interp")
    cs.emit(enc_mov_reg32(6, 7),                                      "cs: mov w6, w7")
    cs.emit(lambda pc, L: enc_b(pc, L["hpf_loop"]),                   "cs: b .hpf_loop")
    cs.label("hpf_interp")
    # Non-increasing table: y_i - ((y_i - y_{i+1}) * (f_16 - x_i)) / (x_{i+1} - x_i)
    cs.emit(enc_ldr_reg_u16(10, 4, 6),                                "cs: ldrh w10, [x4, w6, uxtw #1] (x_i)")
    cs.emit(enc_sub_reg(9, 9, 10),                                    "cs: sub w9, w9, w10 (dx = x_{i+1}-x_i)")
    cs.emit(enc_sub_reg(10, 1, 10),                                   "cs: sub w10, w1, w10 (f_16 - x_i)")
    cs.emit(enc_ldr_reg_u16(15, 5, 6),                                "cs: ldrh w15, [x5, w6, uxtw #1] (y_i)")
    cs.emit(enc_ldr_reg_u16(7, 5, 7),                                 "cs: ldrh w7, [x5, w7, uxtw #1] (y_{i+1})")
    cs.emit(enc_sub_reg(7, 15, 7),                                    "cs: sub w7, w15, w7 (dy = y_i - y_{i+1})")
    cs.emit(enc_mul(7, 7, 10),                                        "cs: mul w7, w7, w10")
    cs.emit(enc_udiv(7, 7, 9),                                        "cs: udiv w7, w7, w9")
    cs.emit(enc_sub_reg(15, 15, 7),                                   "cs: sub w15, w15, w7 (hpf)")

    # Integrators (inclusive <= threshold; wire order [int1/d2, int2/d2])
    cs.label("calc_int")
    cs.emit(lambda pc, L: enc_cbz(pc, L["int_lv"], 3, False),         "cs: cbz w3, .int_lv (slot==0)")
    # Exp / Movie: f_16 <= 576 (36mm) -> [160, 16], else [440, 48]
    cs.emit(enc_cmp_imm(1, 576),                                      "cs: cmp w1, #576 (36mm*16)")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["int_em_hi"], 8),          "cs: b.hi .int_em_hi")
    cs.emit(enc_movz(4, 160),                                         "cs: mov w4, #160")
    cs.emit(enc_movz(5, 16),                                          "cs: mov w5, #16")
    cs.emit(lambda pc, L: enc_b(pc, L["int_div"]),                    "cs: b .int_div")
    cs.label("int_em_hi")
    cs.emit(enc_movz(4, 440),                                         "cs: mov w4, #440")
    cs.emit(enc_movz(5, 48),                                          "cs: mov w5, #48")
    cs.emit(lambda pc, L: enc_b(pc, L["int_div"]),                    "cs: b .int_div")

    cs.label("int_lv")
    # LV: f_16 <= 9600 (600mm) -> [880, 96], else [110, 12]
    cs.emit(enc_movz(9, 9600),                                        "cs: mov w9, #9600 (600mm*16)")
    cs.emit(enc_cmp_reg(1, 9),                                        "cs: cmp w1, w9")
    cs.emit(lambda pc, L: enc_b_cond(pc, L["int_lv_hi"], 8),          "cs: b.hi .int_lv_hi")
    cs.emit(enc_movz(4, 880),                                         "cs: mov w4, #880")
    cs.emit(enc_movz(5, 96),                                          "cs: mov w5, #96")
    cs.emit(lambda pc, L: enc_b(pc, L["int_div"]),                    "cs: b .int_div")
    cs.label("int_lv_hi")
    cs.emit(enc_movz(4, 110),                                         "cs: mov w4, #110")
    cs.emit(enc_movz(5, 12),                                          "cs: mov w5, #12")

    cs.label("int_div")
    cs.emit(enc_ldr_uimm(9, 17, OFF_CAPS_DIV_D2, 4),                   "cs: ldr w9, [x17, #caps_div_d2]")
    cs.emit(lambda pc, L: enc_cbz(pc, L["d2_ok"], 9, True),           "cs: cbnz w9, .d2_ok")
    cs.emit(enc_movz(9, 1),                                           "cs: mov w9, #1")
    cs.label("d2_ok")
    cs.emit(enc_udiv(4, 4, 9),                                        "cs: udiv w4, w4, w9 (int1/d2)")
    cs.emit(enc_udiv(5, 5, 9),                                        "cs: udiv w5, w5, w9 (int2/d2)")
    cs.emit(enc_movz(6, 0),                                           "cs: mov w6, #0 (active)")
    cs.emit(lambda pc, L: enc_b(pc, L["pack_key"]),                   "cs: b .pack_key")

    cs.label("park")
    cs.emit(enc_movz(12, 0x0040),                                     "cs: mov w12, #0x0040 (park)")
    cs.emit(enc_ldr_uimm(9, 17, OFF_CAPS_FLAGS, 4),                "cs: ldr w9, [x17, #caps_flags]")
    cs.emit(lambda pc, L: enc_tbz(pc, L["park_no20"], 9, 1, False),   "cs: tbz w9, #1, .park_no20")
    cs.emit(ORR_W12_20,                                               "cs: orr w12, w12, #0x20 (park 0x60)")
    cs.label("park_no20")
    cs.emit(enc_movz(13, 0),                                          "cs: mov w13, #0 (yaw=0)")
    cs.emit(enc_movz(14, 0),                                          "cs: mov w14, #0 (pitch=0)")
    cs.emit(enc_movz(15, 0),                                          "cs: mov w15, #0 (hpf=0)")
    cs.emit(enc_movz(4, 0),                                           "cs: mov w4, #0 (int1=0)")
    cs.emit(enc_movz(5, 0),                                           "cs: mov w5, #0 (int2=0)")
    cs.emit(enc_movz(2, 0),                                           "cs: mov w2, #0 (proto=0)")
    cs.emit(enc_movz(6, 1),                                           "cs: mov w6, #1 (is_park=1)")

    # Pack exact 64-bit desired_key64 -> x16:
    #   bits 0..7:   is_mode
    #   bits 8..15:  ratio_yaw
    #   bits 16..23: ratio_pitch
    #   bits 24..35: hpf (12b)
    #   bits 36..46: int1 (11b)
    #   bits 47..57: int2 (11b)
    #   bits 58..62: proto (5b)
    #   bit  63:     is_park (1b)
    cs.label("pack_key")
    cs.emit(enc_and_lowbits(16, 12, 8, is64=True),                    "cs: and x16, x12, #0xff")
    cs.emit(enc_orr_reg64(16, 16, 13, 8),                             "cs: orr x16, x16, x13, lsl #8")
    cs.emit(enc_orr_reg64(16, 16, 14, 16),                            "cs: orr x16, x16, x14, lsl #16")
    cs.emit(enc_and_lowbits(9, 15, 12, is64=True),                    "cs: and x9, x15, #0xfff")
    cs.emit(enc_orr_reg64(16, 16, 9, 24),                             "cs: orr x16, x16, x9, lsl #24")
    cs.emit(enc_and_lowbits(9, 4, 11, is64=True),                     "cs: and x9, x4, #0x7ff")
    cs.emit(enc_orr_reg64(16, 16, 9, 36),                             "cs: orr x16, x16, x9, lsl #36")
    cs.emit(enc_and_lowbits(9, 5, 11, is64=True),                     "cs: and x9, x5, #0x7ff")
    cs.emit(enc_orr_reg64(16, 16, 9, 47),                             "cs: orr x16, x16, x9, lsl #47")
    cs.emit(enc_and_lowbits(9, 2, 5, is64=True),                      "cs: and x9, x2, #0x1f")
    cs.emit(enc_orr_reg64(16, 16, 9, 58),                             "cs: orr x16, x16, x9, lsl #58")
    cs.emit(enc_orr_reg64(16, 16, 6, 63),                             "cs: orr x16, x16, x6, lsl #63")
    cs.emit(enc_mov_reg32(7, 8),                                      "cs: mov w7, w8 (live_raw)")
    cs.emit(enc_br(11),                                               "cs: br x11")
    _check_fit(cs, CAVE_TX_6009, "CAVE_COMPUTE_SYNC")
    w += cs.finalize()

    # -------------------------------------------------------------------------
    # 24. CAVE_TX_6009 @ 0x11DDE88C0 (Hook @ 0x11DE03E60)
    #     Strictly idempotent TX builder:
    #       - Preserves incoming X0 -> [TX_DESC + 0x30].
    #       - Single-flight guard: if in_flight_cmd != 0, sets [TX_DESC+4]=0 & RET.
    #       - Initializes [TX_DESC + 0x18] = 1 on BOTH 0xC102 probes (pre-RX error safety!).
    #       - Handles Stage 1 (0xC102 011A), Stage 2 (0xC102 0202), and Stage 3 (0x6009
    #         3B Park / 5B 0x01 / 15B 0x0D / 17B 0x1D).
    # -------------------------------------------------------------------------
    tx = AsmBlock(CAVE_TX_6009)
    _emit_call_detector(tx, CAVE_IS_SYNC_BUS, "non_sync", "tx5")
    tx.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_TX_DESC, 1),          "tx: ldr x1, =TX_DESC")
    tx.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 3),              "tx: adr x3, SYNC_STATE")
    tx.emit(enc_ldr_uimm(9, 3, OFF_IN_FLIGHT_CMD, 4),                 "tx: ldr w9, [x3, #in_flight_cmd]")
    tx.emit(lambda pc, L: enc_cbz(pc, L["skip_tx"], 9, True),         "tx: cbnz w9, .skip_tx (single-flight guard)")

    # Host Park pending (mount-bound)? Always service Stage 3 Park immediately!
    tx.emit(enc_mov_reg64(9, 3),                                      "tx: mov x9, x3")
    tx.emit(lambda pc, L: enc_adr(pc, pc + 8, 10),                    "tx: adr x10, .+8")
    tx.emit(lambda pc, L: enc_b(pc, CAVE_IS_PARK_PENDING),            "tx: b CAVE_IS_PARK_PENDING")
    tx.emit(lambda pc, L: enc_cbz(pc, L["stage3"], 12, True),         "tx: cbnz w12, .stage3 (host Park!)")

    tx.label("chk_stage")
    tx.emit(enc_ldr_uimm(9, 3, OFF_CFG_FLAGS, 4),                  "tx: ldr w9, [x3, #cfg_flags]")
    tx.emit(lambda pc, L: enc_tbz(pc, L["stage3"], 9, 4, True),       "tx: tbnz w9, #4, .stage3 (PROTO_FORCE_01)")
    tx.emit(enc_ldr_uimm(9, 3, OFF_PROBE_STATE, 4),                   "tx: ldr w9, [x3, #probe_state]")
    tx.emit(lambda pc, L: enc_cbz(pc, L["stage1"], 9, False),         "tx: cbz w9, .stage1 (NEED_CAPS)")
    tx.emit(enc_cmp_imm(9, 1),                                        "tx: cmp w9, #1")
    tx.emit(lambda pc, L: enc_b_cond(pc, L["stage2"], 0),             "tx: b.eq .stage2 (NEED_PROTO)")
    tx.emit(enc_cmp_imm(9, 2),                                        "tx: cmp w9, #2")
    tx.emit(lambda pc, L: enc_b_cond(pc, L["skip_tx"], 1),            "tx: b.ne .skip_tx (FAILED_STOCK)")
    # Require probe matches current mount_gen
    tx.emit(enc_ldr_uimm(9, 3, OFF_LAST_PROBE_GEN, 4),                "tx: ldr w9, [x3, #last_probe_gen]")
    tx.emit(enc_ldr_uimm(10, 3, OFF_MOUNT_GEN, 4),                    "tx: ldr w10, [x3, #mount_gen]")
    tx.emit(enc_cmp_reg(9, 10),                                       "tx: cmp w9, w10")
    tx.emit(lambda pc, L: enc_b_cond(pc, L["stage3"], 0),             "tx: b.eq .stage3")

    tx.label("skip_tx")
    tx.emit(enc_str_uimm(31, 1, 4, 2),                                "tx: strh wzr, [x1, #4] (cmd=0 skip)")
    tx.emit(RET_INSN,                                                 "tx: ret")

    # Stage 1: 0xC102 0x1A01 (IS capability table: wire bytes C1 02 01 1A;
    # SPI TX sends TX_DESC+4 big-endian [hi, lo] and TX_DESC+6 little-endian [lo, hi])
    tx.label("stage1")
    tx.emit(enc_movz(2, 0x1A01),                                      "tx: mov w2, #0x1a01 (wire 01 1A = is_caps)")
    tx.emit(enc_movz(4, 1),                                           "tx: mov w4, #1 (in_flight_cmd=1)")
    tx.emit(lambda pc, L: enc_b(pc, L["emit_probe"]),                 "tx: b .emit_probe")

    # Stage 2: 0xC102 0x0202 (Sync IS protocol version: wire bytes C1 02 02 02)
    tx.label("stage2")
    tx.emit(enc_movz(2, 0x0202),                                      "tx: mov w2, #0x0202 (wire 02 02 = proto_ver)")
    tx.emit(enc_movz(4, 2),                                           "tx: mov w4, #2 (in_flight_cmd=2)")

    tx.label("emit_probe")
    tx.emit(enc_movz(5, 0xC102),                                      "tx: mov w5, #0xc102")
    tx.emit(enc_str_uimm(5, 1, 4, 2),                                 "tx: strh w5, [x1, #4] (cmd=0xC102)")
    tx.emit(enc_str_uimm(2, 1, 6, 2),                                 "tx: strh w2, [x1, #6] (param)")
    tx.emit(lambda pc, L: enc_adr(pc, SYNC_RX_BUF, 5),                "tx: adr x5, SYNC_RX_BUF")
    tx.emit(enc_str_uimm(5, 1, 0x10, 8),                              "tx: str x5, [x1, #0x10] (rx_buf)")
    tx.emit(enc_movz(5, 1),                                           "tx: mov w5, #1 (SAFE pre-RX sentinel!)")
    tx.emit(enc_str_uimm(5, 1, 0x18, 2),                              "tx: strh w5, [x1, #0x18] (1-1=0 on pre-RX err)")
    tx.emit(enc_str_uimm(31, 1, 0x1a, 2),                             "tx: strh wzr, [x1, #0x1a] (tx_len=0)")
    tx.emit(enc_str_uimm(31, 1, 0x28, 1),                             "tx: strb wzr, [x1, #0x28]")
    tx.emit(enc_str_uimm(0, 1, 0x30, 8),                              "tx: str x0, [x1, #0x30] (preserve X0)")
    tx.emit(lambda pc, L: enc_adr(pc, CAVE_SPI_CB, 5),             "tx: adr x5, CAVE_SPI_CB")
    tx.emit(enc_str_uimm(5, 1, 0x40, 8),                              "tx: str x5, [x1, #0x40] (cb)")
    tx.emit(enc_ldr_uimm(5, 3, OFF_MOUNT_GEN, 4),                     "tx: ldr w5, [x3, #mount_gen]")
    tx.emit(enc_str_uimm(5, 3, OFF_IN_FLIGHT_GEN, 4),                 "tx: str w5, [x3, #in_flight_gen]")
    tx.emit(enc_str_uimm(31, 3, OFF_IN_FLIGHT_PARK_SEQ, 4),           "tx: str wzr, [x3, #in_flight_park_seq]")
    tx.emit(enc_str_uimm(4, 3, OFF_IN_FLIGHT_CMD, 4),                 "tx: str w4, [x3, #in_flight_cmd]")
    tx.emit(RET_INSN,                                                 "tx: ret")

    # Stage 3: 0x6009 Active (5B/15B/17B) or Park (3B)
    tx.label("stage3")
    tx.emit(lambda pc, L: enc_adr(pc, pc + 8, 11),                    "tx: adr x11, .+8")
    tx.emit(lambda pc, L: enc_b(pc, CAVE_COMPUTE_SYNC),            "tx: b CAVE_COMPUTE_SYNC")
    # Outputs: w12=mode, w13=ry, w14=rp, w15=hpf, w4=int1, w5=int2, w6=is_park, w7=live_raw, x16=key64, w2=proto
    tx.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 3),              "tx: adr x3, SYNC_STATE")
    tx.emit(enc_str_uimm(16, 3, OFF_DESIRED_KEY64, 8),                "tx: str x16, [x3, #desired_key64]")
    tx.emit(enc_str_uimm(7, 3, OFF_LIVE_RAW, 4),                      "tx: str w7, [x3, #live_raw]")
    tx.emit(enc_add_imm(8, 3, OFF_TX_PAYLOAD, is64=True),             "tx: add x8, x3, #OFF_TX_PAYLOAD")

    # Park (3B) vs Active (5B / 15B / 17B)
    tx.emit(lambda pc, L: enc_cbz(pc, L["act_ser"], 6, False),        "tx: cbz w6, .act_ser")
    tx.emit(enc_str_uimm(31, 8, 0, 1),                                "tx: strb wzr, [x8, #0] (flags=0x00)")
    tx.emit(enc_str_uimm(12, 8, 1, 1),                                "tx: strb w12, [x8, #1] (mode_lo)")
    tx.emit(enc_lsr_imm32(9, 12, 8),                                  "tx: lsr w9, w12, #8")
    tx.emit(enc_str_uimm(9, 8, 2, 1),                                 "tx: strb w9, [x8, #2] (mode_hi)")
    # Capture in_flight_park_seq ONLY if host Park is pending for current mount_gen!
    tx.emit(enc_mov_reg64(9, 3),                                      "tx: mov x9, x3")
    tx.emit(lambda pc, L: enc_adr(pc, pc + 8, 10),                    "tx: adr x10, .+8")
    tx.emit(lambda pc, L: enc_b(pc, CAVE_IS_PARK_PENDING),            "tx: b CAVE_IS_PARK_PENDING")
    tx.emit(enc_mov_reg32(11, 12),                                    "tx: mov w11, w12 (in_flight_park_seq)")
    tx.emit(enc_movz(10, 3),                                          "tx: mov w10, #3 (tx_len=3)")
    tx.emit(lambda pc, L: enc_b(pc, L["emit_6009"]),                  "tx: b .emit_6009")

    tx.label("act_ser")
    tx.emit(enc_movz(11, 0),                                          "tx: mov w11, #0 (in_flight_park_seq=0)")
    tx.emit(enc_str_uimm(2, 8, 0, 1),                                 "tx: strb w2, [x8, #0] (flags=01/0D/1D)")
    tx.emit(enc_str_uimm(12, 8, 1, 1),                                "tx: strb w12, [x8, #1] (mode_lo)")
    tx.emit(enc_lsr_imm32(9, 12, 8),                                  "tx: lsr w9, w12, #8")
    tx.emit(enc_str_uimm(9, 8, 2, 1),                                 "tx: strb w9, [x8, #2] (mode_hi)")
    tx.emit(enc_str_uimm(13, 8, 3, 1),                                "tx: strb w13, [x8, #3] (ratio_yaw)")
    tx.emit(enc_str_uimm(14, 8, 4, 1),                                "tx: strb w14, [x8, #4] (ratio_pitch)")
    tx.emit(enc_movz(10, 5),                                          "tx: mov w10, #5")
    tx.emit(enc_cmp_imm(2, 0x01),                                     "tx: cmp w2, #1")
    tx.emit(lambda pc, L: enc_b_cond(pc, L["emit_6009"], 0),          "tx: b.eq .emit_6009 (5B)")
    # 15B (0x0D) / 17B (0x1D): HPF_yaw (5..6), int1/2_yaw (7..10), int1/2_pitch (11..14)
    tx.emit(enc_str_uimm(15, 8, 5, 1),                                "tx: strb w15, [x8, #5] (hpf_y lo)")
    tx.emit(enc_lsr_imm32(9, 15, 8),                                  "tx: lsr w9, w15, #8")
    tx.emit(enc_str_uimm(9, 8, 6, 1),                                 "tx: strb w9, [x8, #6] (hpf_y hi)")
    tx.emit(enc_str_uimm(4, 8, 7, 1),                                 "tx: strb w4, [x8, #7] (int1_y lo)")
    tx.emit(enc_lsr_imm32(7, 4, 8),                                   "tx: lsr w7, w4, #8")
    tx.emit(enc_str_uimm(7, 8, 8, 1),                                 "tx: strb w7, [x8, #8] (int1_y hi)")
    tx.emit(enc_str_uimm(5, 8, 9, 1),                                 "tx: strb w5, [x8, #9] (int2_y lo)")
    tx.emit(enc_lsr_imm32(6, 5, 8),                                   "tx: lsr w6, w5, #8")
    tx.emit(enc_str_uimm(6, 8, 10, 1),                                "tx: strb w6, [x8, #10] (int2_y hi)")
    tx.emit(enc_str_uimm(4, 8, 11, 1),                                "tx: strb w4, [x8, #11] (int1_p lo)")
    tx.emit(enc_str_uimm(7, 8, 12, 1),                                "tx: strb w7, [x8, #12] (int1_p hi)")
    tx.emit(enc_str_uimm(5, 8, 13, 1),                                "tx: strb w5, [x8, #13] (int2_p lo)")
    tx.emit(enc_str_uimm(6, 8, 14, 1),                                "tx: strb w6, [x8, #14] (int2_p hi)")
    tx.emit(enc_movz(10, 15),                                         "tx: mov w10, #15")
    tx.emit(enc_cmp_imm(2, 0x0D),                                     "tx: cmp w2, #0x0d")
    tx.emit(lambda pc, L: enc_b_cond(pc, L["emit_6009"], 0),          "tx: b.eq .emit_6009 (15B)")
    # 17B (0x1D): append hpf_pitch (15..16)
    tx.emit(enc_str_uimm(15, 8, 15, 1),                               "tx: strb w15, [x8, #15] (hpf_p lo)")
    tx.emit(enc_str_uimm(9, 8, 16, 1),                                "tx: strb w9, [x8, #16] (hpf_p hi)")
    tx.emit(enc_movz(10, 17),                                         "tx: mov w10, #17 (17B)")

    tx.label("emit_6009")
    tx.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_TX_DESC, 1),          "tx: ldr x1, =TX_DESC")
    tx.emit(enc_movz(2, 0x6009),                                      "tx: mov w2, #0x6009")
    tx.emit(enc_str_uimm(2, 1, 4, 2),                                 "tx: strh w2, [x1, #4] (cmd=0x6009)")
    tx.emit(enc_movz(2, 0x0001),                                      "tx: mov w2, #0x0001 (wire 01 00; bit0=1!)")
    tx.emit(enc_str_uimm(2, 1, 6, 2),                                 "tx: strh w2, [x1, #6] (param=0x0001)")
    tx.emit(enc_str_uimm(31, 1, 0x18, 2),                             "tx: strh wzr, [x1, #0x18] (rx_len=0)")
    tx.emit(enc_str_uimm(10, 1, 0x1a, 2),                             "tx: strh w10, [x1, #0x1a] (tx_len)")
    tx.emit(enc_str_uimm(10, 3, OFF_LAST_TX_LEN, 4),                  "tx: str w10, [x3, #last_tx_len]")
    tx.emit(enc_str_uimm(8, 1, 0x20, 8),                              "tx: str x8, [x1, #0x20] (tx_buf)")
    tx.emit(enc_str_uimm(0, 1, 0x30, 8),                              "tx: str x0, [x1, #0x30] (preserve X0)")
    tx.emit(lambda pc, L: enc_adr(pc, CAVE_SPI_CB, 2),             "tx: adr x2, CAVE_SPI_CB")
    tx.emit(enc_str_uimm(2, 1, 0x40, 8),                              "tx: str x2, [x1, #0x40] (cb)")
    tx.emit(enc_ldr_uimm(2, 3, OFF_MOUNT_GEN, 4),                     "tx: ldr w2, [x3, #mount_gen]")
    tx.emit(enc_str_uimm(2, 3, OFF_IN_FLIGHT_GEN, 4),                 "tx: str w2, [x3, #in_flight_gen]")
    tx.emit(enc_str_uimm(16, 3, OFF_IN_FLIGHT_KEY64, 8),              "tx: str x16, [x3, #in_flight_key64]")
    tx.emit(enc_str_uimm(11, 3, OFF_IN_FLIGHT_PARK_SEQ, 4),           "tx: str w11, [x3, #in_flight_park_seq]")
    tx.emit(enc_movz(2, 3),                                           "tx: mov w2, #3 (in_flight_cmd=3)")
    tx.emit(enc_str_uimm(2, 3, OFF_IN_FLIGHT_CMD, 4),                 "tx: str w2, [x3, #in_flight_cmd]")
    tx.emit(RET_INSN,                                                 "tx: ret")

    tx.label("non_sync")
    tx.emit(lambda pc, L: enc_adrp(pc, 0x11DE03000, 1),               "tx: orig adrp x1, #0x11de03000")
    tx.emit(lambda pc, L: enc_b(pc, 0x11DE03E64),                     "tx: b 0x11de03e64 (stock Pana 0xE0FC)")
    _check_fit(tx, CAVE_SPI_CB, "CAVE_TX_6009")
    w += tx.finalize()

    # -------------------------------------------------------------------------
    # 25. CAVE_SPI_CB @ 0x11DDE89D4 (called via [TX_DESC + 0x40] on SPI completion)
    #     Pure leaf AAPCS64 callback (uses x0..x15 only, preserves x19..x30/sp).
    #     - Checks in_flight_cmd != 0 and in_flight_mount_gen == mount_gen FIRST.
    #     - Validates IS caps table (Stage 1), Sync proto version (Stage 2, freezing
    #       proto strictly from algo_ver), and 0x6009 ACK + mount-bound park_ack_seq (Stage 3).
    #     - On stage-3 error, invalidates ack_key64 = 0xFFFFFFFFFFFFFFFF.
    # -------------------------------------------------------------------------
    cb = AsmBlock(CAVE_SPI_CB)
    cb.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 9),              "cb: adr x9, SYNC_STATE")
    cb.emit(enc_ldr_uimm(10, 9, OFF_IN_FLIGHT_CMD, 4),                "cb: ldr w10, [x9, #in_flight_cmd]")
    cb.emit(lambda pc, L: enc_cbz(pc, L["ret"], 10, False),           "cb: cbz w10, .ret (spurious guard)")
    cb.emit(enc_ldr_uimm(11, 9, OFF_IN_FLIGHT_GEN, 4),                "cb: ldr w11, [x9, #in_flight_gen]")
    cb.emit(enc_ldr_uimm(12, 9, OFF_MOUNT_GEN, 4),                    "cb: ldr w12, [x9, #mount_gen]")
    cb.emit(enc_cmp_reg(11, 12),                                      "cb: cmp w11, w12 (gen check FIRST!)")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["stale"], 1),              "cb: b.ne .stale (ignore old mount)")
    cb.emit(enc_str_uimm(31, 9, OFF_IN_FLIGHT_CMD, 4),                "cb: str wzr, [x9, #in_flight_cmd]")

    # Check SPI transport status u32[0x1179F81AC] == 0
    cb.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_SPI_ERR, 1),          "cb: ldr x1, =SPI_ERR")
    cb.emit(enc_ldr_uimm(2, 1, 0, 4),                                 "cb: ldr w2, [x1]")
    cb.emit(lambda pc, L: enc_cbz(pc, L["dispatch"], 2, False),       "cb: cbz w2, .dispatch")
    cb.emit(enc_str_uimm(2, 9, OFF_LAST_ERR_STATUS, 4),               "cb: str w2, [x9, #last_err_status]")
    cb.emit(lambda pc, L: enc_b(pc, L["err"]),                        "cb: b .err")

    cb.label("dispatch")
    cb.emit(enc_cmp_imm(10, 1),                                       "cb: cmp w10, #1")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["st1"], 0),                "cb: b.eq .st1 (is_caps)")
    cb.emit(enc_cmp_imm(10, 2),                                       "cb: cmp w10, #2")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["st2"], 0),                "cb: b.eq .st2 (proto_ver)")
    cb.emit(enc_cmp_imm(10, 3),                                       "cb: cmp w10, #3")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["st3"], 0),                "cb: b.eq .st3 (0x6009)")
    cb.emit(RET_INSN,                                                 "cb: ret")

    # Stage 1: Validate & commit lens IS capability table
    cb.label("st1")
    cb.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_TX_DESC, 1),          "cb: ldr x1, =TX_DESC")
    cb.emit(enc_ldr_uimm(3, 1, 0x18, 2),                              "cb: ldrh w3, [x1, #0x18] (rx_wire)")
    cb.emit(lambda pc, L: enc_cbz(pc, L["bad1"], 3, False),           "cb: cbz w3, .bad1")
    cb.emit(enc_sub_imm(3, 3, 1),                                     "cb: sub w3, w3, #1 (payload_len)")
    cb.emit(enc_str_uimm(3, 9, OFF_CAPS_RX_LEN, 4),                    "cb: str w3, [x9, #caps_rx_len]")
    cb.emit(enc_cmp_imm(3, 26),                                       "cb: cmp w3, #26")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["bad1"], 3),               "cb: b.lo .bad1")
    cb.emit(enc_cmp_imm(3, 460),                                      "cb: cmp w3, #460")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["bad1"], 8),               "cb: b.hi .bad1")
    cb.emit(enc_sub_imm(4, 3, 12),                                    "cb: sub w4, w3, #12")
    cb.emit(enc_movz(5, 14),                                          "cb: mov w5, #14")
    cb.emit(enc_udiv(6, 4, 5),                                        "cb: udiv w6, w4, w5 (N)")
    cb.emit(enc_mul(7, 6, 5),                                         "cb: mul w7, w6, w5")
    cb.emit(enc_cmp_reg(4, 7),                                        "cb: cmp w4, w7 ((len-12)%14==0?)")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["bad1"], 1),               "cb: b.ne .bad1")
    cb.emit(lambda pc, L: enc_cbz(pc, L["bad1"], 6, False),           "cb: cbz w6, .bad1")
    cb.emit(enc_cmp_imm(6, 32),                                       "cb: cmp w6, #32")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["bad1"], 8),               "cb: b.hi .bad1")
    # Pre-validate ALL N strokes [50..12000] um before committing!
    cb.emit(lambda pc, L: enc_adr(pc, SYNC_RX_BUF, 2),                "cb: adr x2, SYNC_RX_BUF")
    cb.emit(enc_add_imm(4, 2, 12, is64=True),                         "cb: add x4, x2, #12 (&ois_stroke[0])")
    cb.emit(enc_movz(5, 0),                                           "cb: mov w5, #0 (i)")
    cb.emit(enc_movz(13, 12000),                                      "cb: mov w13, #12000")
    cb.label("st1_chk_loop")
    cb.emit(enc_cmp_reg(5, 6),                                        "cb: cmp w5, w6")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["st1_commit"], 2),         "cb: b.hs .st1_commit")
    cb.emit(enc_ldr_reg_u16(7, 4, 5),                                 "cb: ldrh w7, [x4, w5, uxtw #1]")
    cb.emit(enc_cmp_imm(7, 50),                                       "cb: cmp w7, #50")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["bad1"], 3),               "cb: b.lo .bad1")
    cb.emit(enc_cmp_reg(7, 13),                                       "cb: cmp w7, w13")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["bad1"], 8),               "cb: b.hi .bad1")
    cb.emit(enc_add_imm(5, 5, 1),                                     "cb: add w5, w5, #1")
    cb.emit(lambda pc, L: enc_b(pc, L["st1_chk_loop"]),               "cb: b .st1_chk_loop")

    cb.label("st1_commit")
    # Copy IS attributes[0..9] (10B: u64 @ 0 + u16 @ 8)
    cb.emit(enc_ldr_uimm(7, 2, 0, 8),                                 "cb: ldr x7, [x2, #0]")
    cb.emit(enc_str_uimm(7, 9, OFF_CAPS_ATTR, 8),                     "cb: str x7, [x9, #caps_attr]")
    cb.emit(enc_ldr_uimm(7, 2, 8, 2),                                 "cb: ldrh w7, [x2, #8]")
    cb.emit(enc_str_uimm(7, 9, OFF_CAPS_ATTR + 8, 2),                 "cb: strh w7, [x9, #caps_attr+8]")
    # div_d2 = RX[2] or 1
    cb.emit(enc_ldr_uimm(7, 2, 2, 1),                                 "cb: ldrb w7, [x2, #2] (attr[2])")
    cb.emit(lambda pc, L: enc_cbz(pc, L["d2_nz"], 7, True),           "cb: cbnz w7, .d2_nz")
    cb.emit(enc_movz(7, 1),                                           "cb: mov w7, #1")
    cb.label("d2_nz")
    cb.emit(enc_str_uimm(7, 9, OFF_CAPS_DIV_D2, 4),                   "cb: str w7, [x9, #caps_div_d2]")
    # caps_flags = u16 LE RX[10..11]
    cb.emit(enc_ldr_uimm(7, 2, 10, 2),                                "cb: ldrh w7, [x2, #10]")
    cb.emit(enc_str_uimm(7, 9, OFF_CAPS_FLAGS, 4),                    "cb: str w7, [x9, #caps_flags]")
    cb.emit(enc_str_uimm(6, 9, OFF_CAPS_N_STEPS, 4),                  "cb: str w6, [x9, #caps_n_steps]")
    # Copy all N strokes into SYNC_STATE.caps_strokes
    cb.emit(enc_add_imm(8, 9, OFF_CAPS_STROKES, is64=True),           "cb: add x8, x9, #OFF_CAPS_STROKES")
    cb.emit(enc_movz(5, 0),                                           "cb: mov w5, #0")
    cb.label("st1_cp_loop")
    cb.emit(enc_cmp_reg(5, 6),                                        "cb: cmp w5, w6")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["st1_done"], 2),           "cb: b.hs .st1_done")
    cb.emit(enc_ldr_reg_u16(7, 4, 5),                                 "cb: ldrh w7, [x4, w5, uxtw #1]")
    cb.emit(enc_str_reg_u16(7, 8, 5),                                 "cb: strh w7, [x8, w5, uxtw #1]")
    cb.emit(enc_add_imm(5, 5, 1),                                     "cb: add w5, w5, #1")
    cb.emit(lambda pc, L: enc_b(pc, L["st1_cp_loop"]),                "cb: b .st1_cp_loop")
    cb.label("st1_done")
    cb.emit(enc_movz(7, 1),                                           "cb: mov w7, #1 (NEED_PROTO)")
    cb.emit(enc_str_uimm(7, 9, OFF_PROBE_STATE, 4),                   "cb: str w7, [x9, #probe_state]")
    cb.emit(enc_str_uimm(31, 9, OFF_PROBE_RETRIES, 4),                "cb: str wzr, [x9, #probe_retries]")
    cb.emit(lambda pc, L: enc_b(pc, L["ack_inc"]),                    "cb: b .ack_inc")

    cb.label("bad1")
    cb.emit(enc_movz(7, 0x0001),                                      "cb: movz w7, #1")
    cb.emit(enc_movk(7, 0xBAD1, hw=1),                                "cb: movk w7, #0xbad1, lsl #16")
    cb.emit(enc_str_uimm(7, 9, OFF_LAST_ERR_STATUS, 4),               "cb: str w7, [x9, #last_err_status]")
    cb.emit(lambda pc, L: enc_b(pc, L["err"]),                        "cb: b .err")

    # Stage 2: Validate Sync IS protocol version & freeze proto strictly from algo_ver!
    cb.label("st2")
    cb.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_TX_DESC, 1),          "cb: ldr x1, =TX_DESC")
    cb.emit(enc_ldr_uimm(3, 1, 0x18, 2),                              "cb: ldrh w3, [x1, #0x18]")
    cb.emit(lambda pc, L: enc_cbz(pc, L["bad2"], 3, False),           "cb: cbz w3, .bad2")
    cb.emit(enc_sub_imm(3, 3, 1),                                     "cb: sub w3, w3, #1 (payload_len)")
    cb.emit(lambda pc, L: enc_adr(pc, SYNC_RX_BUF, 2),                "cb: adr x2, SYNC_RX_BUF")
    cb.emit(enc_cmp_imm(3, 4),                                        "cb: cmp w3, #4")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["st2_4b"], 0),             "cb: b.eq .st2_4b")
    cb.emit(enc_cmp_imm(3, 1),                                        "cb: cmp w3, #1")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["bad2"], 1),               "cb: b.ne .bad2")
    cb.emit(enc_ldr_uimm(4, 2, 0, 1),                                 "cb: ldrb w4, [x2]")
    cb.emit(lambda pc, L: enc_cbz(pc, L["bad2"], 4, True),            "cb: cbnz w4, .bad2 (must be 0x00)")
    cb.emit(enc_movz(4, 1),                                           "cb: mov w4, #1 (Gen 1 unsupported subcmd)")
    cb.emit(lambda pc, L: enc_b(pc, L["st2_parse"]),                  "cb: b .st2_parse")

    cb.label("st2_4b")
    cb.emit(enc_ldr_uimm(4, 2, 0, 4),                                 "cb: ldr w4, [x2] (u32 LE proto_info)")
    cb.emit(lambda pc, L: enc_cbz(pc, L["st2_parse"], 4, True),       "cb: cbnz w4, .st2_parse")
    cb.emit(enc_movz(4, 1),                                           "cb: mov w4, #1 (0 -> 1)")

    cb.label("st2_parse")
    cb.emit(enc_str_uimm(4, 9, OFF_PROTO_INFO, 4),                     "cb: str w4, [x9, #proto_info]")
    cb.emit(enc_and_lowbits(5, 4, 4),                                 "cb: and w5, w4, #0x0f (low nibble)")
    cb.emit(enc_movz(6, 0),                                           "cb: mov w6, #0 (algo_ver=0 if low==0)")
    cb.emit(lambda pc, L: enc_cbz(pc, L["st2_ver_ok"], 5, False),     "cb: cbz w5, .st2_ver_ok (never clz(0)!)")
    cb.emit(enc_clz32(6, 5),                                          "cb: clz w6, w5")
    cb.emit(enc_movz(7, 31),                                          "cb: mov w7, #31")
    cb.emit(enc_sub_reg(6, 7, 6),                                     "cb: sub w6, w7, w6 (algo_ver 0..3)")
    cb.label("st2_ver_ok")
    cb.emit(enc_str_uimm(6, 9, OFF_ALGO_VER, 4),                      "cb: str w6, [x9, #algo_ver]")
    # Freeze proto strictly from algo_ver (w6) & cfg_flags!
    cb.emit(enc_ldr_uimm(7, 9, OFF_CFG_FLAGS, 4),                  "cb: ldr w7, [x9, #cfg_flags]")
    cb.emit(enc_movz(8, 0x01),                                        "cb: mov w8, #0x01")
    cb.emit(lambda pc, L: enc_tbz(pc, L["st2_frz"], 7, 4, True),      "cb: tbnz w7, #4, .st2_frz (FORCE_01)")
    cb.emit(enc_movz(8, 0x0D),                                        "cb: mov w8, #0x0d")
    cb.emit(lambda pc, L: enc_tbz(pc, L["st2_frz"], 7, 3, True),      "cb: tbnz w7, #3, .st2_frz (FORCE_0D)")
    cb.emit(lambda pc, L: enc_cbz(pc, L["st2_frz"], 6, False),        "cb: cbz w6, .st2_frz (algo_ver==0 -> 0x0D)")
    cb.emit(enc_movz(8, 0x1D),                                        "cb: mov w8, #0x1d (algo_ver>=1 -> 17B)")
    cb.label("st2_frz")
    cb.emit(enc_str_uimm(8, 9, OFF_PROTO_FROZEN, 4),                  "cb: str w8, [x9, #proto_frozen]")
    cb.emit(enc_str_uimm(12, 9, OFF_LAST_PROBE_GEN, 4),               "cb: str w12, [x9, #last_probe_gen]")
    cb.emit(enc_movz(7, 2),                                           "cb: mov w7, #2 (READY)")
    cb.emit(enc_str_uimm(7, 9, OFF_PROBE_STATE, 4),                   "cb: str w7, [x9, #probe_state]")
    cb.emit(enc_str_uimm(31, 9, OFF_PROBE_RETRIES, 4),                "cb: str wzr, [x9, #probe_retries]")
    cb.emit(enc_movn(7, 0, is64=True),                                "cb: mov x7, #-1")
    cb.emit(enc_str_uimm(7, 9, OFF_ACK_KEY64, 8),                     "cb: str x7, [x9, #ack_key64] (force initial TX)")
    cb.emit(lambda pc, L: enc_b(pc, L["ack_inc"]),                    "cb: b .ack_inc")

    cb.label("bad2")
    cb.emit(enc_movz(7, 0x0002),                                      "cb: movz w7, #2")
    cb.emit(enc_movk(7, 0xBAD2, hw=1),                                "cb: movk w7, #0xbad2, lsl #16")
    cb.emit(enc_str_uimm(7, 9, OFF_LAST_ERR_STATUS, 4),               "cb: str w7, [x9, #last_err_status]")
    cb.emit(lambda pc, L: enc_b(pc, L["err"]),                        "cb: b .err")

    # Stage 3: 0x6009 ACK + snapshot + mount-bound park_ack_seq!
    cb.label("st3")
    cb.emit(enc_ldr_uimm(3, 9, OFF_IN_FLIGHT_KEY64, 8),               "cb: ldr x3, [x9, #in_flight_key64]")
    cb.emit(enc_str_uimm(3, 9, OFF_ACK_KEY64, 8),                     "cb: str x3, [x9, #ack_key64]")
    cb.emit(enc_str_uimm(31, 9, OFF_TX_CONSEC_ERR, 4),                "cb: str wzr, [x9, #tx_consec_err]")
    # Snapshot 24B tx_payload_buf -> last_ack_payload
    cb.emit(enc_ldr_uimm(3, 9, OFF_TX_PAYLOAD, 8),                    "cb: ldr x3, [x9, #tx_payload+0]")
    cb.emit(enc_str_uimm(3, 9, OFF_LAST_ACK_PAYLOAD, 8),              "cb: str x3, [x9, #last_ack+0]")
    cb.emit(enc_ldr_uimm(3, 9, OFF_TX_PAYLOAD + 8, 8),                "cb: ldr x3, [x9, #tx_payload+8]")
    cb.emit(enc_str_uimm(3, 9, OFF_LAST_ACK_PAYLOAD + 8, 8),          "cb: str x3, [x9, #last_ack+8]")
    cb.emit(enc_ldr_uimm(3, 9, OFF_TX_PAYLOAD + 16, 8),               "cb: ldr x3, [x9, #tx_payload+16]")
    cb.emit(enc_str_uimm(3, 9, OFF_LAST_ACK_PAYLOAD + 16, 8),         "cb: str x3, [x9, #last_ack+16]")
    # Mount-bound Park ACK!
    cb.emit(enc_ldr_uimm(4, 9, OFF_IN_FLIGHT_PARK_SEQ, 4),            "cb: ldr w4, [x9, #in_flight_park_seq]")
    cb.emit(lambda pc, L: enc_cbz(pc, L["ack_inc"], 4, False),        "cb: cbz w4, .ack_inc")
    cb.emit(enc_ldr_uimm(5, 9, OFF_HOST_PARK_GEN, 4),                 "cb: ldr w5, [x9, #host_park_gen]")
    cb.emit(enc_cmp_reg(11, 5),                                       "cb: cmp w11, w5 (in_flight_gen==host_park_gen?)")
    cb.emit(lambda pc, L: enc_b_cond(pc, L["ack_inc"], 1),            "cb: b.ne .ack_inc")
    cb.emit(enc_str_uimm(4, 9, OFF_PARK_ACK_SEQ, 4),                  "cb: str w4, [x9, #park_ack_seq]")

    cb.label("ack_inc")
    cb.emit(enc_ldr_uimm(3, 9, OFF_TX_ACK_CNT, 4),                    "cb: ldr w3, [x9, #tx_ack_cnt]")
    cb.emit(enc_add_imm(3, 3, 1),                                     "cb: add w3, w3, #1")
    cb.emit(enc_str_uimm(3, 9, OFF_TX_ACK_CNT, 4),                    "cb: str w3, [x9, #tx_ack_cnt]")
    cb.emit(RET_INSN,                                                 "cb: ret")

    # Error accounting -> tail-branch to shared CAVE_SPI_ERR_COMMON!
    cb.label("err")
    cb.emit(lambda pc, L: enc_b(pc, CAVE_SPI_ERR_COMMON),             "cb: b CAVE_SPI_ERR_COMMON")

    cb.label("stale")
    cb.emit(enc_str_uimm(31, 9, OFF_IN_FLIGHT_CMD, 4),                "cb: str wzr, [x9, #in_flight_cmd] (release stale)")
    cb.label("ret")
    cb.emit(RET_INSN,                                                 "cb: ret")
    _check_fit(cb, CAVE_SYNC_MGR, "CAVE_SPI_CB")
    w += cb.finalize()

    # -------------------------------------------------------------------------
    # 26. CAVE_SYNC_MGR @ 0x11DDE8CC0 (Hook @ 0x11DDF0250)
    #     Universal mount/hot-swap/remount/probe/park manager.
    #     Never touches in_flight_cmd or in_flight_mount_gen on mount change!
    #     Never touches DUAL2 or DUAL_MODE_FLAG when new lens is Panasonic (2) or Leica (3)!
    # -------------------------------------------------------------------------
    mg = AsmBlock(CAVE_SYNC_MGR)
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_CTRL, 1),        "mgr: ldr x1, =LENS_CTRL")
    mg.emit(enc_ldr_uimm(2, 1, 0x70, 4),                              "mgr: ldr w2, [x1, #0x70] (maker_id)")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_INFO, 3),        "mgr: ldr x3, =LENS_INFO")
    mg.emit(enc_ldr_uimm(4, 3, 0xbaa, 1),                             "mgr: ldrb w4, [x3, #0xbaa] (has_ois)")
    mg.emit(enc_ldr_uimm(5, 3, 0xbbe, 2),                             "mgr: ldrh w5, [x3, #0xbbe] (lens_id)")
    mg.emit(enc_orr_reg32(6, 5, 4, 16),                               "mgr: orr w6, w5, w4, lsl #16")
    mg.emit(enc_orr_reg32(6, 6, 2, 24),                               "mgr: orr w6, w6, w2, lsl #24 (mount_key)")

    mg.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 12),             "mgr: adr x12, SYNC_STATE")
    mg.emit(enc_ldr_uimm(7, 12, OFF_LAST_MOUNT_KEY, 4),               "mgr: ldr w7, [x12, #last_mount_key]")
    mg.emit(enc_cmp_reg(6, 7),                                        "mgr: cmp w6, w7")
    mg.emit(lambda pc, L: enc_b_cond(pc, L["same_mount"], 0),         "mgr: b.eq .same_mount")

    # Mount or OIS switch changed: bump mount_gen, reset all per-mount state (NOT in_flight_*)
    mg.emit(enc_str_uimm(6, 12, OFF_LAST_MOUNT_KEY, 4),               "mgr: str w6, [x12, #last_mount_key]")
    mg.emit(lambda pc, L: enc_adr(pc, pc + 8, 11),                    "mgr: adr x11, .+8")
    mg.emit(lambda pc, L: enc_b(pc, L["reset_mount"]),                "mgr: b .reset_mount")
    mg.emit(enc_ldr_uimm(7, 12, OFF_PREV_WAS_SYNC, 4),                "mgr: ldr w7, [x12, #prev_was_sync]")
    mg.emit(lambda pc, L: enc_cbz(pc, L["same_mount"], 7, False),     "mgr: cbz w7, .same_mount")
    mg.emit(enc_str_uimm(31, 12, OFF_PREV_WAS_SYNC, 4),               "mgr: str wzr, [x12, #prev_was_sync]")
    # Never touch DUAL2 / DUAL_MODE_FLAG when new lens is Panasonic (2) or Leica (3)!
    mg.emit(enc_sub_imm(7, 2, 2),                                     "mgr: sub w7, w2, #2")
    mg.emit(enc_cmp_imm(7, 1),                                        "mgr: cmp w7, #1 (maker 2 or 3?)")
    mg.emit(lambda pc, L: enc_b_cond(pc, L["same_mount"], 9),         "mgr: b.ls .same_mount")
    mg.emit(enc_add_imm(9, 3, 1, is64=True, shift12=True),            "mgr: add x9, x3, #0x1000")
    mg.emit(enc_str_uimm(31, 9, 0x604, 1),                            "mgr: strb wzr, [x9, #0x604] (DUAL2=0)")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_DUAL_BASE, 9),        "mgr: ldr x9, =DUAL_BASE")
    mg.emit(enc_str_uimm(31, 9, 0x10, 4),                             "mgr: str wzr, [x9, #0x10] (DUAL_MODE_FLAG=0)")

    mg.label("same_mount")
    _emit_call_detector(mg, CAVE_IS_SYNC_BUS, "done", "mgr5")
    mg.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 12),             "mgr: adr x12, SYNC_STATE")

    # Mount-bound explicit host Park pending?
    mg.emit(enc_mov_reg64(9, 12),                                     "mgr: mov x9, x12")
    mg.emit(lambda pc, L: enc_adr(pc, pc + 8, 10),                    "mgr: adr x10, .+8")
    mg.emit(lambda pc, L: enc_b(pc, CAVE_IS_PARK_PENDING),            "mgr: b CAVE_IS_PARK_PENDING")
    mg.emit(enc_mov_reg64(10, 12),                                    "mgr: mov x10, x12 (park_pending)")
    mg.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 12),             "mgr: adr x12, SYNC_STATE")
    mg.emit(lambda pc, L: enc_cbz(pc, L["oly_park"], 10, True),       "mgr: cbnz w10, .oly_park")

    mg.label("chk_menu")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_IS_STATE, 9),         "mgr: ldr x9, =IS_STATE")
    mg.emit(enc_ldr_uimm(0, 9, 0x1e, 1),                              "mgr: ldrb w0, [x9, #0x1e] (is_menu)")
    mg.emit(enc_cmp_imm(0, 0xFF),                                     "mgr: cmp w0, #0xff")
    mg.emit(lambda pc, L: enc_b_cond(pc, L["oly_uninit"], 0),         "mgr: b.eq .oly_uninit")
    mg.emit(lambda pc, L: enc_cbz(pc, L["oly_park"], 0, False),       "mgr: cbz w0, .oly_park (IS OFF)")

    # Active menu: check if Sync IS is active (probe READY or PROTO_FORCE_01)
    _emit_call_detector(mg, CAVE_IS_SYNC_ACTIVE, "kick_probe", "mgr5")
    mg.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 12),             "mgr: adr x12, SYNC_STATE")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_INFO, 9),        "mgr: ldr x9, =LENS_INFO")
    mg.emit(ADD_X9_0X1000,                                            "mgr: add x9, x9, #0x1000")
    mg.emit(enc_ldr_uimm(10, 9, 0x604, 1),                            "mgr: ldrb w10, [x9, #0x604] (DUAL2)")
    mg.emit(lambda pc, L: enc_cbz(pc, L["arm_dual"], 10, True),       "mgr: cbnz w10, .arm_dual")
    # DUAL2 == 0: if prev_was_sync == 1, same-lens detach & remount occurred -> full per-mount reset & re-probe!
    mg.emit(enc_ldr_uimm(10, 12, OFF_PREV_WAS_SYNC, 4),               "mgr: ldr w10, [x12, #prev_was_sync]")
    mg.emit(lambda pc, L: enc_cbz(pc, L["arm_dual"], 10, False),      "mgr: cbz w10, .arm_dual")
    mg.emit(enc_str_uimm(31, 12, OFF_PREV_WAS_SYNC, 4),               "mgr: str wzr, [x12, #prev_was_sync]")
    mg.emit(lambda pc, L: enc_adr(pc, pc + 8, 11),                    "mgr: adr x11, .+8")
    mg.emit(lambda pc, L: enc_b(pc, L["reset_mount"]),                "mgr: b .reset_mount (full remount reset!)")
    mg.emit(lambda pc, L: enc_b(pc, L["kick_probe"]),                 "mgr: b .kick_probe")

    mg.label("arm_dual")
    mg.emit(enc_movz(10, 1),                                          "mgr: mov w10, #1")
    mg.emit(enc_str_uimm(10, 12, OFF_PREV_WAS_SYNC, 4),               "mgr: str w10, [x12, #prev_was_sync]")
    mg.emit(enc_str_uimm(10, 9, 0x604, 1),                            "mgr: strb w10, [x9, #0x604] (DUAL2=1)")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_DUAL_BASE, 9),        "mgr: ldr x9, =DUAL_BASE")
    mg.emit(enc_str_uimm(10, 9, 0x10, 4),                             "mgr: str w10, [x9, #0x10] (DUAL_MODE_FLAG=1)")
    mg.emit(lambda pc, L: enc_b(pc, L["check_dirty"]),                "mgr: b .check_dirty")

    mg.label("oly_park")
    mg.emit(enc_str_uimm(31, 12, OFF_PREV_WAS_SYNC, 4),               "mgr: str wzr, [x12, #prev_was_sync]")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_INFO, 9),        "mgr: ldr x9, =LENS_INFO")
    mg.emit(ADD_X9_0X1000,                                            "mgr: add x9, x9, #0x1000")
    mg.emit(enc_str_uimm(31, 9, 0x604, 1),                            "mgr: strb wzr, [x9, #0x604] (DUAL2=0)")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_DUAL_BASE, 9),        "mgr: ldr x9, =DUAL_BASE")
    mg.emit(enc_str_uimm(31, 9, 0x10, 4),                             "mgr: str wzr, [x9, #0x10] (DUAL_MODE_FLAG=0)")
    mg.emit(lambda pc, L: enc_b(pc, L["check_dirty"]),                "mgr: b .check_dirty")

    mg.label("kick_probe")
    mg.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 12),             "mgr: adr x12, SYNC_STATE")
    mg.emit(enc_ldr_uimm(10, 12, OFF_PROBE_STATE, 4),                 "mgr: ldr w10, [x12, #probe_state]")
    mg.emit(enc_cmp_imm(10, 2),                                       "mgr: cmp w10, #2")
    mg.emit(lambda pc, L: enc_b_cond(pc, L["fail_clear"], 2),         "mgr: b.hs .fail_clear (FAILED_STOCK/stale)")
    mg.emit(enc_ldr_uimm(10, 12, OFF_IN_FLIGHT_CMD, 4),               "mgr: ldr w10, [x12, #in_flight_cmd]")
    mg.emit(lambda pc, L: enc_cbz(pc, L["done"], 10, True),           "mgr: cbnz w10, .done (busy)")
    mg.emit(lambda pc, L: enc_b(pc, L["do_kick"]),                    "mgr: b .do_kick (probe_state < 2)")

    # On FAILED_STOCK (after 5 consecutive SPI errors), immediately clear stale DUAL2 & DUAL_MODE_FLAG!
    mg.label("fail_clear")
    mg.emit(enc_ldr_uimm(10, 12, OFF_PREV_WAS_SYNC, 4),               "mgr: ldr w10, [x12, #prev_was_sync]")
    mg.emit(lambda pc, L: enc_cbz(pc, L["done"], 10, False),          "mgr: cbz w10, .done (already stock)")
    mg.emit(enc_str_uimm(31, 12, OFF_PREV_WAS_SYNC, 4),               "mgr: str wzr, [x12, #prev_was_sync]")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_INFO, 9),        "mgr: ldr x9, =LENS_INFO")
    mg.emit(ADD_X9_0X1000,                                            "mgr: add x9, x9, #0x1000")
    mg.emit(enc_str_uimm(31, 9, 0x604, 1),                            "mgr: strb wzr, [x9, #0x604] (DUAL2=0)")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_DUAL_BASE, 9),        "mgr: ldr x9, =DUAL_BASE")
    mg.emit(enc_str_uimm(31, 9, 0x10, 4),                             "mgr: str wzr, [x9, #0x10] (DUAL_MODE_FLAG=0)")
    mg.emit(lambda pc, L: enc_b(pc, L["done"]),                       "mgr: b .done")

    # Shared leaf helper (`br x11`): bump mount_gen (never 0) & reset ALL per-mount fields (never in_flight_*)
    mg.label("reset_mount")
    mg.emit(enc_ldr_uimm(7, 12, OFF_MOUNT_GEN, 4),                    "mgr: ldr w7, [x12, #mount_gen]")
    mg.emit(enc_add_imm(7, 7, 1),                                     "mgr: add w7, w7, #1")
    mg.emit(lambda pc, L: enc_cbz(pc, L["rm_nz"], 7, True),           "mgr: cbnz w7, .rm_nz")
    mg.emit(enc_movz(7, 1),                                           "mgr: mov w7, #1 (never 0)")
    mg.label("rm_nz")
    mg.emit(enc_str_uimm(7, 12, OFF_MOUNT_GEN, 4),                    "mgr: str w7, [x12, #mount_gen]")
    mg.emit(enc_str_uimm(31, 12, OFF_PROBE_STATE, 4),                 "mgr: str wzr, [x12, #probe_state]")
    mg.emit(enc_str_uimm(31, 12, OFF_PROBE_RETRIES, 4),               "mgr: str wzr, [x12, #probe_retries]")
    mg.emit(enc_str_uimm(31, 12, OFF_TX_CONSEC_ERR, 4),               "mgr: str wzr, [x12, #tx_consec_err]")
    mg.emit(enc_str_uimm(31, 12, OFF_PROTO_FROZEN, 4),                "mgr: str wzr, [x12, #proto_frozen]")
    mg.emit(enc_str_uimm(31, 12, OFF_CAPS_N_STEPS, 4),                 "mgr: str wzr, [x12, #caps_n_steps]")
    mg.emit(enc_str_uimm(31, 12, OFF_CAPS_FLAGS, 4),               "mgr: str wzr, [x12, #caps_flags]")
    mg.emit(enc_movz(7, 1),                                           "mgr: mov w7, #1")
    mg.emit(enc_str_uimm(7, 12, OFF_CAPS_DIV_D2, 4),                   "mgr: str w7, [x12, #caps_div_d2]")
    mg.emit(enc_movn(7, 0, is64=True),                                "mgr: mov x7, #-1")
    mg.emit(enc_str_uimm(7, 12, OFF_ACK_KEY64, 8),                    "mgr: str x7, [x12, #ack_key64]")
    mg.emit(enc_br(11),                                               "mgr: br x11")

    mg.label("check_dirty")
    mg.emit(enc_ldr_uimm(10, 12, OFF_IN_FLIGHT_CMD, 4),               "mgr: ldr w10, [x12, #in_flight_cmd]")
    mg.emit(lambda pc, L: enc_cbz(pc, L["done"], 10, True),           "mgr: cbnz w10, .done (busy)")
    mg.emit(lambda pc, L: enc_adr(pc, pc + 8, 11),                    "mgr: adr x11, .+8")
    mg.emit(lambda pc, L: enc_b(pc, CAVE_COMPUTE_SYNC),            "mgr: b CAVE_COMPUTE_SYNC")
    mg.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 12),             "mgr: adr x12, SYNC_STATE")
    mg.emit(enc_str_uimm(16, 12, OFF_DESIRED_KEY64, 8),               "mgr: str x16, [x12, #desired_key64]")
    mg.emit(enc_str_uimm(7, 12, OFF_LIVE_RAW, 4),                     "mgr: str w7, [x12, #live_raw]")
    # Always kick if mount-bound host Park is pending!
    mg.emit(enc_mov_reg64(9, 12),                                     "mgr: mov x9, x12")
    mg.emit(lambda pc, L: enc_adr(pc, pc + 8, 10),                    "mgr: adr x10, .+8")
    mg.emit(lambda pc, L: enc_b(pc, CAVE_IS_PARK_PENDING),            "mgr: b CAVE_IS_PARK_PENDING")
    mg.emit(enc_mov_reg64(10, 12),                                    "mgr: mov x10, x12")
    mg.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 12),             "mgr: adr x12, SYNC_STATE")
    mg.emit(lambda pc, L: enc_cbz(pc, L["do_kick"], 10, True),        "mgr: cbnz w10, .do_kick")

    mg.label("cmp_keys")
    mg.emit(enc_ldr_uimm(10, 12, OFF_ACK_KEY64, 8),                   "mgr: ldr x10, [x12, #ack_key64]")
    mg.emit(enc_cmp_reg(16, 10, is64=True),                           "mgr: cmp x16, x10")
    mg.emit(lambda pc, L: enc_b_cond(pc, L["done"], 0),               "mgr: b.eq .done (steady -> 0 SPI)")
    mg.emit(enc_movn(9, 0, is64=True),                                "mgr: mov x9, #-1")
    mg.emit(enc_cmp_reg(10, 9, is64=True),                            "mgr: cmp x10, #-1")
    mg.emit(lambda pc, L: enc_b_cond(pc, L["do_kick"], 1),            "mgr: b.ne .do_kick")
    mg.emit(lambda pc, L: enc_cbz(pc, L["do_kick"], 6, False),        "mgr: cbz w6, .do_kick (active)")
    mg.emit(lambda pc, L: enc_b(pc, L["done"]),                       "mgr: b .done (skip initial unneeded park)")

    mg.label("do_kick")
    mg.emit(enc_ldr_uimm(10, 12, OFF_DIRTY_KICKS, 4),                 "mgr: ldr w10, [x12, #dirty_kicks]")
    mg.emit(enc_add_imm(10, 10, 1),                                   "mgr: add w10, w10, #1")
    mg.emit(enc_str_uimm(10, 12, OFF_DIRTY_KICKS, 4),                 "mgr: str w10, [x12, #dirty_kicks]")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_DUAL_BASE, 9),        "mgr: ldr x9, =DUAL_BASE")
    mg.emit(enc_movz(10, 1),                                          "mgr: mov w10, #1")
    mg.emit(enc_str_uimm(10, 9, 0x0b, 1),                             "mgr: strb w10, [x9, #0x0b] (dirty_flg=1)")
    mg.emit(lambda pc, L: enc_b(pc, L["done"]),                       "mgr: b .done")

    mg.label("oly_uninit")
    mg.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_LENS_INFO, 9),        "mgr: ldr x9, =LENS_INFO")
    mg.emit(ADD_X9_0X1000,                                            "mgr: add x9, x9, #0x1000")
    mg.emit(enc_str_uimm(31, 9, 0x604, 1),                            "mgr: strb wzr, [x9, #0x604] (DUAL2=0)")

    mg.label("done")
    mg.emit(STP_X19_X20_M48,                                          "mgr: orig stp x19, x20, [sp, #-48]!")
    mg.emit(lambda pc, L: enc_b(pc, 0x11DDF0254),                     "mgr: b 0x11ddf0254")
    _check_fit(mg, CAVE_OIS_STRK, "CAVE_SYNC_MGR")
    w += mg.finalize()

    # -------------------------------------------------------------------------
    # 27. CAVE_OIS_STRK @ 0x11DDE8E28 (Hook @ 0x11DDEF450, orig = str wzr, [x2])
    #     - X0 = out_circle_body_only, X1 = out_circle_dual_is, X2 = out_ois_stroke, X19 = LENS_INFO.
    #     - Applies extended body circle curve (Stills vs Movie selected via IS_STATE+0x10A)
    #       to BOTH *X0 and *X1 iff CAVE_IS_OM_BODY_ELIG passes (OM Sync IS & OM non-OIS).
    #     - Applies OIS stroke (*X2) iff CAVE_IS_SYNC_ACTIVE passes:
    #         custom_stroke_um (clamped 50..12000) -> else probed ois_stroke[zoom_idx]
    #         (strict zoom_idx < N; out-of-bounds sets *X2=0 + IDX_OOB!) -> else PROTO_FORCE_01
    #         fallback clamp((f_mm * scale_100)/100, 120, 12000).
    #     - If NEITHER body nor sync eligible (OM non-Sync OIS, Pana/Sigma, or quiescent install):
    #       executes 100% stock `str wzr, [x2]; b 0x11DDEF454`!
    # -------------------------------------------------------------------------
    st = AsmBlock(CAVE_OIS_STRK)
    st.emit(lambda pc, L: enc_adr(pc, pc + 8, 11),                    "strk: adr x11, .+8")
    st.emit(lambda pc, L: enc_b(pc, CAVE_IS_OM_BODY_ELIG),            "strk: b CAVE_IS_OM_BODY_ELIG")
    st.emit(enc_mov_reg32(14, 9),                                     "strk: mov w14, w9 (0=body elig)")
    st.emit(lambda pc, L: enc_adr(pc, pc + 8, 11),                    "strk: adr x11, .+8")
    st.emit(lambda pc, L: enc_b(pc, CAVE_IS_SYNC_ACTIVE),          "strk: b CAVE_IS_SYNC_ACTIVE")
    st.emit(enc_mov_reg32(15, 9),                                     "strk: mov w15, w9 (0=sync active)")
    # Neither eligible -> 100% stock!
    st.emit(lambda pc, L: enc_cbz(pc, L["handled"], 14, False),       "strk: cbz w14, .handled")
    st.emit(lambda pc, L: enc_cbz(pc, L["handled"], 15, False),       "strk: cbz w15, .handled")
    st.emit(enc_str_uimm(31, 2, 0, 4),                                "strk: orig str wzr, [x2]")
    st.emit(lambda pc, L: enc_b(pc, 0x11DDEF454),                     "strk: b 0x11ddef454 (100% stock!)")

    st.label("handled")
    st.emit(lambda pc, L: enc_adr(pc, SYNC_STATE, 12),             "strk: adr x12, SYNC_STATE")
    st.emit(enc_ldr_uimm(3, 19, 0x14ac, 2),                           "strk: ldrh w3, [x19, #0x14ac] (f_mm)")
    st.emit(lambda pc, L: enc_cbz(pc, L["f_ok"], 3, True),            "strk: cbnz w3, .f_ok")
    st.emit(enc_movz(3, 50),                                          "strk: mov w3, #50")
    st.label("f_ok")
    st.emit(lambda pc, L: enc_cbz(pc, L["ois_part"], 14, True),       "strk: cbnz w14, .ois_part (keep stock 11505)")

    # Compute body stroke travel for movie (w4) and stills (w5):
    #   f <= 24 -> 549
    #   24 < f < 50 -> 549 + ((f - 24) * 451) / 26
    #   50 <= f <= 100 -> 1000
    #   100 < f < 200 -> still = 1000 + ((f - 100) * 350) / 100, movie = 1000
    #   f >= 200 -> still = 1350, movie = 1000
    st.emit(enc_cmp_imm(3, 24),                                       "strk: cmp w3, #24")
    st.emit(lambda pc, L: enc_b_cond(pc, L["f_gt24"], 8),             "strk: b.hi .f_gt24")
    st.emit(enc_movz(4, 549),                                         "strk: mov w4, #549 (movie)")
    st.emit(enc_movz(5, 549),                                         "strk: mov w5, #549 (still)")
    st.emit(lambda pc, L: enc_b(pc, L["apply_circ"]),                 "strk: b .apply_circ")

    st.label("f_gt24")
    st.emit(enc_cmp_imm(3, 50),                                       "strk: cmp w3, #50")
    st.emit(lambda pc, L: enc_b_cond(pc, L["f_ge50"], 2),             "strk: b.hs .f_ge50")
    st.emit(enc_sub_imm(4, 3, 24),                                    "strk: sub w4, w3, #24")
    st.emit(enc_movz(6, 451),                                         "strk: mov w6, #451")
    st.emit(enc_mul(4, 4, 6),                                         "strk: mul w4, w4, w6")
    st.emit(enc_movz(6, 26),                                          "strk: mov w6, #26")
    st.emit(enc_udiv(4, 4, 6),                                        "strk: udiv w4, w4, w6")
    st.emit(enc_add_imm(4, 4, 549),                                   "strk: add w4, w4, #549")
    st.emit(enc_mov_reg32(5, 4),                                      "strk: mov w5, w4")
    st.emit(lambda pc, L: enc_b(pc, L["apply_circ"]),                 "strk: b .apply_circ")

    st.label("f_ge50")
    st.emit(enc_movz(4, 1000),                                        "strk: mov w4, #1000 (movie cap)")
    st.emit(enc_cmp_imm(3, 100),                                      "strk: cmp w3, #100")
    st.emit(lambda pc, L: enc_b_cond(pc, L["f_gt100"], 8),            "strk: b.hi .f_gt100")
    st.emit(enc_movz(5, 1000),                                        "strk: mov w5, #1000 (still)")
    st.emit(lambda pc, L: enc_b(pc, L["apply_circ"]),                 "strk: b .apply_circ")

    st.label("f_gt100")
    st.emit(enc_cmp_imm(3, 200),                                      "strk: cmp w3, #200")
    st.emit(lambda pc, L: enc_b_cond(pc, L["f_ge200"], 2),            "strk: b.hs .f_ge200")
    st.emit(enc_sub_imm(5, 3, 100),                                   "strk: sub w5, w3, #100")
    st.emit(enc_movz(6, 350),                                         "strk: mov w6, #350")
    st.emit(enc_mul(5, 5, 6),                                         "strk: mul w5, w5, w6")
    st.emit(enc_movz(6, 100),                                         "strk: mov w6, #100")
    st.emit(enc_udiv(5, 5, 6),                                        "strk: udiv w5, w5, w6")
    st.emit(enc_add_imm(5, 5, 1000),                                  "strk: add w5, w5, #1000")
    st.emit(lambda pc, L: enc_b(pc, L["apply_circ"]),                 "strk: b .apply_circ")

    st.label("f_ge200")
    st.emit(enc_movz(5, 1350),                                        "strk: mov w5, #1350 (still cap)")

    st.label("apply_circ")
    # circle = max(11505, 10834 + stroke) for BOTH movie (w4) and still (w5)
    st.emit(enc_movz(6, 10834),                                       "strk: mov w6, #10834")
    st.emit(enc_movz(7, 11505),                                       "strk: mov w7, #11505 (stock floor)")
    st.emit(enc_add_reg(4, 4, 6),                                     "strk: add w4, w4, w6 (movie)")
    st.emit(enc_cmp_reg(4, 7),                                        "strk: cmp w4, w7")
    st.emit(enc_csel32(4, 4, 7, 2),                                   "strk: csel w4, w4, w7, hs (circle_movie)")
    st.emit(enc_add_reg(5, 5, 6),                                     "strk: add w5, w5, w6 (still)")
    st.emit(enc_cmp_reg(5, 7),                                        "strk: cmp w5, w7")
    st.emit(enc_csel32(5, 5, 7, 2),                                   "strk: csel w5, w5, w7, hs (circle_still)")
    st.emit(enc_str_uimm(5, 12, OFF_LAST_CIRCLE_STILL, 4),            "strk: str w5, [x12, #last_circle_still]")
    st.emit(enc_str_uimm(4, 12, OFF_LAST_CIRCLE_MOVIE, 4),            "strk: str w4, [x12, #last_circle_movie]")
    # Select still vs movie via IS_STATE+0x10A and write to BOTH *X0 (body-only) and *X1 (dual-IS)!
    st.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_IS_STATE, 6),         "strk: ldr x6, =IS_STATE")
    st.emit(enc_ldr_uimm(6, 6, 0x10a, 1),                             "strk: ldrb w6, [x6, #0x10a] (is_movie)")
    st.emit(enc_cmp_imm(6, 1),                                        "strk: cmp w6, #1")
    st.emit(enc_csel32(6, 4, 5, 0),                                   "strk: csel w6, w4, w5, eq")
    st.emit(enc_str_uimm(6, 0, 0, 4),                                 "strk: str w6, [x0] (body-only circle)")
    st.emit(enc_str_uimm(6, 1, 0, 4),                                 "strk: str w6, [x1] (dual-IS circle)")

    # OIS stroke output (*X2)
    st.label("ois_part")
    st.emit(lambda pc, L: enc_cbz(pc, L["ois_active"], 15, False),    "strk: cbz w15, .ois_active")
    st.emit(enc_str_uimm(31, 2, 0, 4),                                "strk: str wzr, [x2] (Class 3 / ibis-only)")
    st.emit(enc_str_uimm(31, 12, OFF_LAST_OIS_STROKE, 4),             "strk: str wzr, [x12, #last_ois_stroke]")
    st.emit(lambda pc, L: enc_b(pc, 0x11DDEF460),                     "strk: b 0x11ddef460 (epilogue)")

    st.label("ois_active")
    st.emit(lambda pc, L: enc_ldr_lit64(pc, LIT_ZOOM_IDX, 6),         "strk: ldr x6, =ZOOM_IDX (0x1179F8A5C)")
    st.emit(enc_ldr_uimm(7, 6, 0, 1),                                 "strk: ldrb w7, [x6] (zoom_idx)")
    # 1. Explicit custom_stroke_um override (clamped [50..12000])
    st.emit(enc_ldr_uimm(9, 12, OFF_CUSTOM_STROKE_UM, 4),             "strk: ldr w9, [x12, #custom_stroke_um]")
    st.emit(lambda pc, L: enc_cbz(pc, L["try_probed"], 9, False),     "strk: cbz w9, .try_probed")
    st.emit(enc_movz(10, 50),                                         "strk: mov w10, #50")
    st.emit(enc_cmp_reg(9, 10),                                       "strk: cmp w9, w10")
    st.emit(enc_csel32(9, 9, 10, 2),                                  "strk: csel w9, w9, w10, hs")
    st.emit(enc_movz(10, 12000),                                      "strk: mov w10, #12000")
    st.emit(enc_cmp_reg(9, 10),                                       "strk: cmp w9, w10")
    st.emit(enc_csel32(9, 9, 10, 9),                                  "strk: csel w9, w9, w10, ls")
    st.emit(enc_movz(8, 2),                                           "strk: mov w8, #2 (USED_CUSTOM)")
    st.emit(lambda pc, L: enc_b(pc, L["ois_store"]),                  "strk: b .ois_store")

    # 2. Probed per-zoom ois_stroke[zoom_idx] (strict zoom_idx < N!)
    st.label("try_probed")
    st.emit(enc_ldr_uimm(9, 12, OFF_PROBE_STATE, 4),                  "strk: ldr w9, [x12, #probe_state]")
    st.emit(enc_cmp_imm(9, 2),                                        "strk: cmp w9, #2 (READY?)")
    st.emit(lambda pc, L: enc_b_cond(pc, L["ois_fallback"], 1),       "strk: b.ne .ois_fallback")
    st.emit(enc_ldr_uimm(9, 12, OFF_LAST_PROBE_GEN, 4),               "strk: ldr w9, [x12, #last_probe_gen]")
    st.emit(enc_ldr_uimm(10, 12, OFF_MOUNT_GEN, 4),                   "strk: ldr w10, [x12, #mount_gen]")
    st.emit(enc_cmp_reg(9, 10),                                       "strk: cmp w9, w10")
    st.emit(lambda pc, L: enc_b_cond(pc, L["ois_fallback"], 1),       "strk: b.ne .ois_fallback")
    st.emit(enc_ldr_uimm(10, 12, OFF_CAPS_N_STEPS, 4),                 "strk: ldr w10, [x12, #caps_n_steps]")
    st.emit(enc_cmp_reg(7, 10),                                       "strk: cmp w7, w10 (strict zoom_idx < N!)")
    st.emit(lambda pc, L: enc_b_cond(pc, L["idx_oob"], 2),            "strk: b.hs .idx_oob (refuse OOB!)")
    st.emit(enc_add_imm(6, 12, OFF_CAPS_STROKES, is64=True),           "strk: add x6, x12, #OFF_CAPS_STROKES")
    st.emit(enc_ldr_reg_u16(9, 6, 7),                                 "strk: ldrh w9, [x6, w7, uxtw #1]")
    st.emit(enc_movz(8, 0),                                           "strk: mov w8, #0 (probed OK)")
    st.emit(lambda pc, L: enc_b(pc, L["ois_store"]),                  "strk: b .ois_store")

    st.label("idx_oob")
    st.emit(enc_movz(9, 0),                                           "strk: mov w9, #0 (OOB -> 0)")
    st.emit(enc_movz(8, 1),                                           "strk: mov w8, #1 (IDX_OOB)")
    st.emit(lambda pc, L: enc_b(pc, L["ois_store"]),                  "strk: b .ois_store")

    # 3. Fallback formula (PROTO_FORCE_01 before probe READY)
    st.label("ois_fallback")
    st.emit(enc_ldr_uimm(10, 12, OFF_SCALE_100, 4),                   "strk: ldr w10, [x12, #scale_100]")
    st.emit(lambda pc, L: enc_cbz(pc, L["sc_ok"], 10, True),          "strk: cbnz w10, .sc_ok")
    st.emit(enc_movz(10, DEFAULT_SCALE_100),                          "strk: mov w10, #1089")
    st.label("sc_ok")
    st.emit(enc_mul(9, 3, 10),                                        "strk: mul w9, w3, w10")
    st.emit(enc_movz(10, 100),                                        "strk: mov w10, #100")
    st.emit(enc_udiv(9, 9, 10),                                       "strk: udiv w9, w9, w10")
    st.emit(enc_movz(10, 120),                                        "strk: mov w10, #120")
    st.emit(enc_cmp_reg(9, 10),                                       "strk: cmp w9, w10")
    st.emit(enc_csel32(9, 9, 10, 2),                                  "strk: csel w9, w9, w10, hs")
    st.emit(enc_movz(10, 12000),                                      "strk: mov w10, #12000")
    st.emit(enc_cmp_reg(9, 10),                                       "strk: cmp w9, w10")
    st.emit(enc_csel32(9, 9, 10, 9),                                  "strk: csel w9, w9, w10, ls")
    st.emit(enc_movz(8, 4),                                           "strk: mov w8, #4 (USED_FALLBACK)")

    st.label("ois_store")
    st.emit(enc_orr_reg32(7, 7, 8, 16),                               "strk: orr w7, w7, w8, lsl #16")
    st.emit(enc_str_uimm(7, 12, OFF_LAST_ZOOM_FLAGS, 4),              "strk: str w7, [x12, #last_zoom_flags]")
    st.emit(enc_str_uimm(9, 12, OFF_LAST_OIS_STROKE, 4),              "strk: str w9, [x12, #last_ois_stroke]")
    st.emit(enc_str_uimm(9, 2, 0, 4),                                 "strk: str w9, [x2] (*out_ois_stroke)")
    st.emit(lambda pc, L: enc_b(pc, 0x11DDEF460),                     "strk: b 0x11ddef460 (epilogue)")
    _check_fit(st, STAB_CAVE_LIMIT, "CAVE_OIS_STRK")
    w += st.finalize()

    return w


def stab_cave_hash(cave_words=None):
    if cave_words is None:
        cave_words = build_all_stab_caves()
    payload = b"".join(struct.pack("<II", va & 0xFFFFFFFF, val) for va, val, _ in cave_words)
    return zlib.crc32(payload) & 0xFFFFFFFF


def build_sync_state_init_bytes(
    cfg_flags=0,
    custom_stroke_um=0,
    cur_scale_100=DEFAULT_SCALE_100,
    cave_hash_val=0,
    stab_magic=0,
    mount_gen=1,
):
    """Build full 448B SYNC_STATE initialization image (including Sync IS HPF LUTs)."""
    if custom_stroke_um != 0 and not (50 <= custom_stroke_um <= 12000):
        raise ValueError(f"custom_stroke_um must be 0 or 50..12000: {custom_stroke_um}")
    if not (400 <= cur_scale_100 <= 2500):
        raise ValueError(f"scale_100 must be 400..2500: {cur_scale_100}")
    buf = bytearray(SYNC_STATE_SZ)
    struct.pack_into("<I", buf, OFF_STAB_MAGIC, stab_magic & 0xFFFFFFFF)
    struct.pack_into("<I", buf, OFF_CAVE_HASH, cave_hash_val & 0xFFFFFFFF)
    struct.pack_into("<I", buf, OFF_CFG_FLAGS, cfg_flags & 0xFFFFFFFF)
    struct.pack_into("<I", buf, OFF_CUSTOM_STROKE_UM, custom_stroke_um & 0xFFFFFFFF)
    struct.pack_into("<I", buf, OFF_SCALE_100, cur_scale_100 & 0xFFFFFFFF)
    struct.pack_into("<I", buf, OFF_MOUNT_GEN, mount_gen & 0xFFFFFFFF)
    struct.pack_into("<Q", buf, OFF_ACK_KEY64, 0xFFFFFFFFFFFFFFFF)
    struct.pack_into("<I", buf, OFF_CAPS_DIV_D2, 1)
    for i, val in enumerate(SYNC_HPF_AXIS):
        struct.pack_into("<H", buf, OFF_LUT_HPF_AXIS + i * 2, val)
    for i, val in enumerate(SYNC_HPF_G1_LV):
        struct.pack_into("<H", buf, OFF_LUT_HPF_G1_LV + i * 2, val)
    for i, val in enumerate(SYNC_HPF_G2_LV):
        struct.pack_into("<H", buf, OFF_LUT_HPF_G2_LV + i * 2, val)
    return bytes(buf)


def anchor_vas():
    return _anchor_vas(STAB_ANCHORS)


def _allowed_anchor_first_words():
    allowed = {TRIG_VA: set(TRIG_VALID_WORDS)}
    for hva, o, t, _, _, width in ALL_STAB_HOOKS:
        if width == 4:
            allowed.setdefault(hva, set()).update({o, t})
    return allowed


def _read_hook_vas(hooks):
    vas = []
    for hva, _, _, _, _, width in hooks:
        for off in range(0, width, 2):
            vas.append(hva + off)
    return vas


def _cur_hook_val(cur, hva, width):
    return u64_from(cur, hva) if width == 8 else u32_from(cur, hva)


# -----------------------------------------------------------------------------
# Strict Live Hook Detector (used by menu.py & --status)
# -----------------------------------------------------------------------------
def detect_installed_state(cam):
    """Inspect ALL live stabilization hooks and return strict state dict.

    Returns dict with keys:
      - state: 'stock' | 'installed' | 'partial'
      - cfg_flags: live cfg_flags (int)
      - magic: live state signature (int)
      - stab_mode: 'full' | 'sync-is' | 'ibis-only' | None
      - mismatched: list of (va_hex, got_hex, desc) when partial
    """
    vas = _read_hook_vas(ALL_STAB_HOOKS) + [
        STAB_MAGIC_VA, STAB_MAGIC_VA + 2,
        SYNC_HASH_VA, SYNC_HASH_VA + 2,
        CFG_FLAGS_VA, CFG_FLAGS_VA + 2,
        CTRL_SYNC_EN, CTRL_SYNC_EN + 2,
    ]
    cur = cam.read_u16_map(vas)
    cur_magic = u32_from(cur, STAB_MAGIC_VA)
    cur_hash = u32_from(cur, SYNC_HASH_VA)
    cfg_flags = u32_from(cur, CFG_FLAGS_VA)

    # 1. All stock?
    if all(_cur_hook_val(cur, hva, w) == o for hva, o, _, _, _, w in ALL_STAB_HOOKS):
        return {
            "state": "stock",
            "cfg_flags": cfg_flags,
            "magic": cur_magic,
            "stab_mode": None,
            "mismatched": [],
        }

    # 2. Exact match for one of the valid hook configurations?
    want_hash = stab_cave_hash()
    if cur_magic == STAB_MAGIC and cur_hash == want_hash:
        want_sync = bool(cfg_flags & CFG_SYNC_ACTIVE_EN)
        want_ibis = bool(cfg_flags & CFG_IBIS_CURVE_EN)
        want_fusion = bool(cfg_flags & CFG_SENSOR_FUSION_EN) if want_sync else False
        if want_sync or want_ibis:
            exp_active = {h[0]: h[2] for h in active_hooks(sync_is=want_sync, ibis=want_ibis, sensor_fusion=want_fusion)}
            all_ok = True
            for hva, o, _, _, _, width in ALL_STAB_HOOKS:
                exp = exp_active.get(hva, o)
                if _cur_hook_val(cur, hva, width) != exp:
                    all_ok = False
                    break
            # Explicitly assert h_sync == CAVE_SYNC_3B whenever flag == 1!
            if all_ok and _cur_hook_val(cur, 0x11F5BE604, 4) == 1 and _cur_hook_val(cur, 0x11F5BE610, 8) != CAVE_SYNC_3B:
                all_ok = False
            if all_ok:
                mode = "full" if (want_sync and want_ibis) else ("sync-is" if want_sync else "ibis-only")
                return {
                    "state": "installed",
                    "cfg_flags": cfg_flags,
                    "magic": cur_magic,
                    "stab_mode": mode,
                    "mismatched": [],
                }

    # 3. Otherwise partial / mismatched!
    mismatched = []
    for hva, o, _, _, desc, width in ALL_STAB_HOOKS:
        got = _cur_hook_val(cur, hva, width)
        if got != o:
            mismatched.append((hex(hva), hex(got), desc))
    return {
        "state": "partial",
        "cfg_flags": cfg_flags,
        "magic": cur_magic,
        "stab_mode": None,
        "mismatched": mismatched,
    }


# -----------------------------------------------------------------------------
# Mount-Bound Lens Park & SPI Quiescence Helpers
# -----------------------------------------------------------------------------
def _wait_spi_idle(cam, timeout_s=0.4):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if read_u8_fresh(cam, SPI_BUSY_FLAG_VA) == 0:
            return True
        time.sleep(0.02)
    return read_u8_fresh(cam, SPI_BUSY_FLAG_VA) == 0


def _is_live_om_sync_hw(cam):
    """Return True iff an Olympus/OM Sync IS capable lens is currently mounted."""
    m = cam.read_u16_map([
        0x1179F84E0 + 0x70, 0x1179F84E0 + 0x72,
        0x117E6E990 + 0x1518, 0x117E6E990 + 0x151A,
        0x117E6E990 + 0xBAA,
        0x117E6E990 + 0xB78, 0x117E6E990 + 0xB7A,
        0x117E6E990 + 0xB7C, 0x117E6E990 + 0xB7E,
    ])
    if u32_from(m, 0x1179F84E0 + 0x70) != 0 or u32_from(m, 0x117E6E990 + 0x1518) != 0:
        return False
    if (m[0x117E6E990 + 0xBAA] & 0xFF) != 1:
        return False
    cap_ptr = u64_from(m, 0x117E6E990 + 0xB78)
    if not (0x100000000 <= cap_ptr < 0x200000000):
        return False
    return (read_u8_fresh(cam, cap_ptr + 2) & 3) == 3


def _park_sync_lens(cam, timeout_s=0.5):
    """Execute mount-bound Park protocol (HOST_PARK_MOUNT_GEN before HOST_PARK_SEQ).

    Runs whenever a live OM Sync IS lens is mounted and Sync IS was active (probe READY for
    cur mount, PROTO_FORCE_01, OR an Active 0x6009 was ACKed before FAILED_STOCK).
    Returns True if confirmed ACKed or no active Sync IS lens needed parking; False on timeout.
    """
    if read_u32_coherent(cam, STAB_MAGIC_VA) != STAB_MAGIC:
        return False
    if not _is_live_om_sync_hw(cam):
        return True
    cfg = read_u32_coherent(cam, CFG_FLAGS_VA)
    cur_gen = read_u32_coherent(cam, MOUNT_GEN_VA)
    pstate = read_u32_coherent(cam, PROBE_STATE_VA)
    pgen = read_u32_coherent(cam, LAST_PROBE_GEN_VA)
    ack_key = read_u64_coherent(cam, SYNC_STATE + OFF_ACK_KEY64)
    force01 = bool(cfg & CFG_PROTO_FORCE_01)
    had_active_ack = (ack_key != 0xFFFFFFFFFFFFFFFF) and ((ack_key >> 63) == 0)
    is_active = (pstate == 2 and pgen == cur_gen) or force01 or had_active_ack
    if not is_active:
        return True

    cur_seq = read_u32_coherent(cam, HOST_PARK_SEQ_VA)
    req_seq = ((cur_seq + 1) & 0xFFFFFFFF) or 1
    print(f"  Parking Sync IS lens (mount_gen={cur_gen}, park_seq={req_seq})...")
    # Ordering CRITICAL: write HOST_PARK_MOUNT_GEN BEFORE HOST_PARK_SEQ!
    write_u32(cam, HOST_PARK_GEN_VA, cur_gen)
    write_u32(cam, HOST_PARK_SEQ_VA, req_seq)

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.04)
        now_gen = read_u32_coherent(cam, MOUNT_GEN_VA)
        if now_gen != cur_gen:
            print(f"  [INFO] Lens detached/swapped during Park (mount_gen {cur_gen} -> {now_gen}); old lens gone.")
            return True
        ack_seq = read_u32_coherent(cam, PARK_ACK_SEQ_VA)
        if ack_seq == req_seq and read_u8_fresh(cam, SPI_BUSY_FLAG_VA) == 0:
            print(f"  [OK] Sync IS lens parked cleanly (park_ack_seq={ack_seq}, SPI idle).")
            return True

    print("  [WARN] Lens Park timed out (non-Sync lens, camera asleep, or bus busy) — verify lens state if attached.")
    return False


# -----------------------------------------------------------------------------
# Offline Self-Check
# -----------------------------------------------------------------------------
def offline_self_check():
    """Verify stabilization caves, bounds, 64B cache-line disjointness, slots, and encodings offline."""
    caves = build_all_stab_caves()
    chash = stab_cave_hash(caves)
    state_bytes = build_sync_state_init_bytes(
        cfg_flags=compute_cfg_flags("full", "auto", "max", True),
        cave_hash_val=chash,
        stab_magic=STAB_MAGIC,
    )
    if len(state_bytes) != SYNC_STATE_SZ:
        raise RuntimeError(f"SYNC_STATE size mismatch: {len(state_bytes)} != {SYNC_STATE_SZ}")

    seen = {}
    max_va = STAB_CAVE_START
    for va, val32, desc in caves:
        if va % 4 != 0:
            raise RuntimeError(f"Unaligned VA {va:#x} ({desc})")
        if not (STAB_CAVE_START <= va < STAB_CAVE_LIMIT):
            raise RuntimeError(f"VA out of cave bounds {STAB_CAVE_START:#x}..{STAB_CAVE_LIMIT:#x}: {va:#x} ({desc})")
        if va in seen:
            raise RuntimeError(f"VA collision at {va:#x}: '{seen[va]}' vs '{desc}'")
        seen[va] = desc
        if va + 4 > max_va:
            max_va = va + 4

    # Verify strict 64B cache-line disjointness from atomic.py, af.py, and stock code
    cave_lines = {va & ~63 for va in seen}
    forbidden_ranges = [
        (0x11DDE8000, 0x11DDE8040, "stock code before cave"),
        (0x11DDE9000, 0x11DDE9040, "stock code after cave"),
        (0x11DDEE400, 0x11DDEE7C0, "atomic.py engine/ctrl/table"),
        (0x11DDEEB00, 0x11DDEEC00, "af.py exclusive zone"),
    ]
    for s, e, label in forbidden_ranges:
        for line in range(s & ~63, e, 64):
            if line in cave_lines:
                raise RuntimeError(f"Cache-line collision with {label} at {line:#x}!")

    hvas = [h[0] for h in ALL_STAB_HOOKS]
    if len(hvas) != len(set(hvas)):
        raise RuntimeError("Duplicate stabilization hook VA!")

    expanded_slots = sum(2 if h[5] == 8 else 1 for h in ALL_STAB_HOOKS)
    if expanded_slots > 43:
        raise RuntimeError(f"Stabilization hooks exceed PATCH_TABLE_MAX: {expanded_slots} > 43")

    # Verify hook ordering invariants: 0x11DAF5C70 before 0x11DAF28E8; h_sync second-to-last; flag LAST!
    idx_c70 = hvas.index(0x11DAF5C70)
    idx_8e8 = hvas.index(0x11DAF28E8)
    if not (idx_c70 < idx_8e8):
        raise RuntimeError("Hook ordering bug: 0x11DAF5C70 must precede 0x11DAF28E8!")
    if hvas[-2] != 0x11F5BE610 or hvas[-1] != 0x11F5BE604:
        raise RuntimeError("Hook ordering bug: CMD_TBL[0x3B].h_sync must be [-2] and .flag [-1]!")

    print(
        f"[OK] Stabilization offline check PASS: {len(ALL_STAB_HOOKS)} hooks "
        f"({expanded_slots} PATCH_TABLE slots <= 43), {len(caves)} cold u32 words "
        f"({STAB_CAVE_START:#x}..{max_va:#x}, {max_va - STAB_CAVE_START}B / {STAB_CAVE_LIMIT - STAB_CAVE_START}B), "
        f"hash={chash:#010x}, ZERO VA or 64B cache-line overlaps!"
    )
    return 0


# -----------------------------------------------------------------------------
# Live Status Telemetry (--status)
# -----------------------------------------------------------------------------
def run_status(cam):
    """Read and print live stabilization telemetry and lens capability query results."""
    with usb_host_lock():
        cam.verify_target()
        st = detect_installed_state(cam)
        maker, lid, f_mm, lens_desc = read_lens_summary(cam)
        print(f"Installed State : {st['state']} (mode={st['stab_mode']})")
        if st["state"] == "partial":
            print(f"  [WARN] Partial/mismatched hooks ({len(st['mismatched'])}): {st['mismatched'][:6]}")
        print(f"Mounted Lens    : {lens_desc} (maker={maker}, lid={lid:#06x}, f={f_mm}mm)")

        # Read live lens capability & zoom index
        info_vas = [0x117E6E990 + 0xBAA, 0x117E6E990 + 0xB78, 0x117E6E990 + 0xB7A,
                    0x117E6E990 + 0xB7C, 0x117E6E990 + 0xB7E, 0x1179F8A5C]
        im = cam.read_u16_map(info_vas)
        has_ois = im[0x117E6E990 + 0xBAA] & 0xFF
        ois_cap_ptr = u64_from(im, 0x117E6E990 + 0xB78)
        zoom_idx_live = im[0x1179F8A5C] & 0xFF
        ois_cap_b2 = None
        if 0x100000000 <= ois_cap_ptr < 0x200000000:
            ois_cap_b2 = read_u8_fresh(cam, ois_cap_ptr + 2)
        print(f"Lens OIS Info   : has_ois={has_ois}, ois_cap={ois_cap_ptr:#x}, ois_cap[2]={ois_cap_b2}, zoom_idx={zoom_idx_live}")

        if st["magic"] != STAB_MAGIC:
            print("SYNC_STATE      : not initialized (stabilization patch not installed).")
            return 0

        raw = cam.read_bytes(SYNC_STATE, SYNC_STATE_SZ)
        u32 = lambda off: struct.unpack_from("<I", raw, off)[0]
        u64 = lambda off: struct.unpack_from("<Q", raw, off)[0]

        cfg = u32(OFF_CFG_FLAGS)
        pstate = u32(OFF_PROBE_STATE)
        pnames = {0: "NEED_CAPS", 1: "NEED_PROTO", 2: "READY", 3: "FAILED_STOCK"}
        print(
            f"Config Flags    : {cfg:#010x} "
            f"(Sync={'ON' if cfg & CFG_SYNC_ACTIVE_EN else 'OFF'}, "
            f"IBIS={'ON' if cfg & CFG_IBIS_CURVE_EN else 'OFF'}, "
            f"Gen1Max={'ON' if cfg & CFG_GEN1_MAX_STROKE else 'OFF'}, "
            f"Force0D={'ON' if cfg & CFG_PROTO_FORCE_0D else 'OFF'}, "
            f"Force01={'ON' if cfg & CFG_PROTO_FORCE_01 else 'OFF'}, "
            f"Fusion={'ON' if cfg & CFG_SENSOR_FUSION_EN else 'OFF'})"
        )
        print(
            f"Mount & Probe   : mount_gen={u32(OFF_MOUNT_GEN)}, last_probe_gen={u32(OFF_LAST_PROBE_GEN)}, "
            f"probe_state={pnames.get(pstate, pstate)}, retries={u32(OFF_PROBE_RETRIES)}, "
            f"in_flight_cmd={u32(OFF_IN_FLIGHT_CMD)}, spi_busy={read_u8_fresh(cam, SPI_BUSY_FLAG_VA)}"
        )
        print(
            f"SPI Telemetry   : acks={u32(OFF_TX_ACK_CNT)}, errs={u32(OFF_TX_ERR_CNT)} "
            f"(consec={u32(OFF_TX_CONSEC_ERR)}, last_err={u32(OFF_LAST_ERR_STATUS):#010x}), "
            f"rx_zero_drops={u32(OFF_RX_ZERO_DROPS)}, rx_ovf_drops={u32(OFF_RX_OVF_DROPS)}, "
            f"dirty_kicks={u32(OFF_DIRTY_KICKS)}"
        )

        # Lens IS capability table & Sync protocol version responses
        n_steps = u32(OFF_CAPS_N_STEPS)
        attr = raw[OFF_CAPS_ATTR:OFF_CAPS_ATTR + 10]
        caps_flags = u32(OFF_CAPS_FLAGS)
        div_d2 = u32(OFF_CAPS_DIV_D2)
        strokes = [struct.unpack_from("<H", raw, OFF_CAPS_STROKES + i * 2)[0] for i in range(min(n_steps, 32))]
        print(
            f"IS Caps (011A)  : rx_len={u32(OFF_CAPS_RX_LEN)}B, N={n_steps}, "
            f"attr={attr.hex(' ')}, div_d2={div_d2}, flags={caps_flags:#06x} "
            f"(bit1_mode20={bool(caps_flags & 2)})"
        )
        if strokes:
            print(f"OIS Strokes[]   : {strokes}")
        proto_info = u32(OFF_PROTO_INFO)
        algo_ver = u32(OFF_ALGO_VER)
        proto_frz = u32(OFF_PROTO_FROZEN)
        print(
            f"ProtoVer (0202) : raw={proto_info:#010x}, algo_ver={algo_ver}, proto_frozen={proto_frz:#04x}"
        )

        last_stroke = u32(OFF_LAST_OIS_STROKE)
        zf = u32(OFF_LAST_ZOOM_FLAGS)
        z_idx, z_fl = zf & 0xFFFF, (zf >> 16) & 0xFFFF
        k_ratio = (last_stroke / f_mm) if f_mm > 0 else 0.0
        print(
            f"Resolved Stroke : OIS={last_stroke} um (k={k_ratio:.2f} um/mm, zoom_idx={z_idx}, flags={z_fl:#x} "
            f"[OOB={bool(z_fl & 1)}, CUSTOM={bool(z_fl & 2)}, FALLBACK={bool(z_fl & 4)}], "
            f"custom_um={u32(OFF_CUSTOM_STROKE_UM)}, scale_100={u32(OFF_SCALE_100)})"
        )
        print(
            f"Body Circles    : still={u32(OFF_LAST_CIRCLE_STILL)} um, movie={u32(OFF_LAST_CIRCLE_MOVIE)} um"
        )

        tx_len = u32(OFF_LAST_TX_LEN)
        ack_pl = raw[OFF_LAST_ACK_PAYLOAD:OFF_LAST_ACK_PAYLOAD + min(tx_len, 24)]
        print(
            f"Last 0x6009 ACK : len={tx_len}B, hex={ack_pl.hex(' ')}, "
            f"desired_key={u64(OFF_DESIRED_KEY64):#018x}, ack_key={u64(OFF_ACK_KEY64):#018x}"
        )
        print(
            f"Host Park State : host_seq={u32(OFF_HOST_PARK_SEQ)}, host_gen={u32(OFF_HOST_PARK_GEN)}, "
            f"park_ack_seq={u32(OFF_PARK_ACK_SEQ)}"
        )
        return 0


# -----------------------------------------------------------------------------
# Live Revert & Apply (Wrapped in Full-Transaction usb_host_lock())
# -----------------------------------------------------------------------------
def run_revert(cam, verify=False):
    """Park Sync IS lens cleanly, quiesce caves, and atomically revert ONLY stabilization hooks."""
    with usb_host_lock():
        return _run_revert_locked(cam, verify=verify)


def _run_revert_locked(cam, verify=False):
    cam.verify_target()
    pre_vas = anchor_vas() + _read_hook_vas(ALL_STAB_HOOKS) + [STAB_MAGIC_VA, STAB_MAGIC_VA + 2]
    cur = cam.read_u16_map(pre_vas)
    verify_anchors_from(cur, STAB_ANCHORS, _allowed_anchor_first_words(), "GH7 FW 1.8 Stabilization")

    cur_magic = u32_from(cur, STAB_MAGIC_VA)

    # 1. Park active lens cleanly BEFORE disabling hooks!
    if _cur_hook_val(cur, 0x11F5BE604, 4) != 0 and cur_magic == STAB_MAGIC:
        _park_sync_lens(cam)

    # 2. Quiesce ALL caves (100% stock pass-through on every ratio/IBIS/UI consumer!) BEFORE reverting hooks!
    any_non_stock = any(_cur_hook_val(cur, hva, w) != o for hva, o, _, _, _, w in ALL_STAB_HOOKS)
    write_u32(cam, CTRL_SYNC_EN, 0)
    write_u32(cam, CFG_FLAGS_VA, 0)
    if any_non_stock or cur_magic == STAB_MAGIC:
        time.sleep(0.10)
        _wait_spi_idle(cam, timeout_s=0.3)

    # 3. Revert in STRICT REVERSE ORDER:
    #    flag=0 FIRST -> h_sync=0 SECOND -> 0x11DAF28E8 BEFORE 0x11DAF5C70 -> remaining hooks!
    tbl_entries = []
    for hva, o, _, _, desc, width in reversed(ALL_STAB_HOOKS):
        if _cur_hook_val(cur, hva, width) != o:
            if width == 8:
                tbl_entries.append((hva, o, f"REVERT {desc}", 8))
            else:
                tbl_entries.append((hva, o, f"REVERT {desc}"))

    if tbl_entries:
        print(f"Atomically reverting {len(tbl_entries)} stabilization hooks to stock FW 1.8...")
        pcnt = execute_atomic_batch(cam, tbl_entries)
        print(f"  [OK] EL1 atomic stabilization revert complete (done={pcnt}).")
    else:
        print("All stabilization hooks are already at stock FW 1.8 opcodes.")

    # Always zero state signature and cfg_flags so residual metadata never looks installed
    write_u32(cam, STAB_MAGIC_VA, 0)
    write_u32(cam, CFG_FLAGS_VA, 0)

    if verify:
        post = cam.read_u16_map(_read_hook_vas(ALL_STAB_HOOKS))
        bad = [
            (hex(hva), hex(_cur_hook_val(post, hva, width)), hex(o), desc)
            for hva, o, _, _, desc, width in ALL_STAB_HOOKS
            if _cur_hook_val(post, hva, width) != o
        ]
        if bad:
            print(f"ERROR: Stabilization revert verification mismatch ({len(bad)}): {bad[:5]}")
            return 1

    print(f"SUCCESS! Reverted {len(tbl_entries)} stabilization hooks to stock FW 1.8.")
    return 0


def run_apply(
    cam,
    verify=False,
    sync_is=True,
    ibis=True,
    sensor_fusion=True,
    stab_mode=None,
    proto="auto",
    gen1_body_stroke="max",
    custom_stroke_um=None,
    cur_scale_100=None,
):
    """Install or reconfigure MFT Sync IS / Body IBIS with quiescent-by-construction table walk."""
    with usb_host_lock():
        return _run_apply_locked(
            cam,
            verify=verify,
            sync_is=sync_is,
            ibis=ibis,
            sensor_fusion=sensor_fusion,
            stab_mode=stab_mode,
            proto=proto,
            gen1_body_stroke=gen1_body_stroke,
            custom_stroke_um=custom_stroke_um,
            cur_scale_100=cur_scale_100,
        )


def _run_apply_locked(
    cam,
    verify=False,
    sync_is=True,
    ibis=True,
    sensor_fusion=True,
    stab_mode=None,
    proto="auto",
    gen1_body_stroke="max",
    custom_stroke_um=None,
    cur_scale_100=None,
):
    cam.verify_target()
    if stab_mode is None:
        if sync_is and ibis:
            stab_mode = "full"
        elif sync_is:
            stab_mode = "sync-is"
        elif ibis:
            stab_mode = "ibis-only"
        else:
            print("No stabilization hooks selected.")
            return 1
    else:
        sync_is = stab_mode in ("full", "sync-is")
        ibis = stab_mode in ("full", "ibis-only")

    sc = scale_100 if cur_scale_100 is None else cur_scale_100
    if not (400 <= sc <= 2500):
        raise ValueError(f"scale_100 out of range 400..2500: {sc}")
    if custom_stroke_um is not None and custom_stroke_um != 0 and not (50 <= custom_stroke_um <= 12000):
        raise ValueError(f"--set-stroke must be 0 or 50..12000 um: {custom_stroke_um}")

    want_cfg = compute_cfg_flags(
        stab_mode=stab_mode,
        proto=proto,
        gen1_body_stroke=gen1_body_stroke,
        sensor_fusion=sensor_fusion,
    )
    active = active_hooks(sync_is=sync_is, ibis=ibis, sensor_fusion=sensor_fusion)
    cave_words = build_all_stab_caves()
    want_hash = stab_cave_hash(cave_words)

    pre_vas = (
        anchor_vas()
        + _read_hook_vas(ALL_STAB_HOOKS)
        + [
            STAB_MAGIC_VA, STAB_MAGIC_VA + 2,
            SYNC_HASH_VA, SYNC_HASH_VA + 2,
            CFG_FLAGS_VA, CFG_FLAGS_VA + 2,
            CUSTOM_STROKE_VA, CUSTOM_STROKE_VA + 2,
            SCALE_100_VA, SCALE_100_VA + 2,
            CTRL_SYNC_EN, CTRL_SYNC_EN + 2,
        ]
    )
    cur = cam.read_u16_map(pre_vas)
    verify_anchors_from(cur, STAB_ANCHORS, _allowed_anchor_first_words(), "GH7 FW 1.8 Stabilization")

    _, _, _, lens_desc = read_lens_summary(cam)
    print(f"  Mounted: {lens_desc}")

    cur_magic = u32_from(cur, STAB_MAGIC_VA)
    cur_hash = u32_from(cur, SYNC_HASH_VA)
    caves_ok = (cur_magic == STAB_MAGIC and cur_hash == want_hash)

    migrated_custom = 0
    if cur_magic == STAB_MAGIC:
        prev_c = u32_from(cur, CUSTOM_STROKE_VA)
        if 50 <= prev_c <= 12000:
            migrated_custom = prev_c

    # 1. If any hooks are armed with a stale/mismatched cave hash, park & disarm FIRST!
    if not caves_ok:
        any_armed = any(_cur_hook_val(cur, hva, w) != o for hva, o, _, _, _, w in ALL_STAB_HOOKS)
        if any_armed:
            print("  Disarming prior stabilization hooks cleanly before uploading caves...")
            if cur_magic == STAB_MAGIC and _cur_hook_val(cur, 0x11F5BE604, 4) != 0:
                _park_sync_lens(cam)
            write_u32(cam, CTRL_SYNC_EN, 0)
            write_u32(cam, CFG_FLAGS_VA, 0)
            disarm = []
            for hva, o, _, _, desc, width in reversed(ALL_STAB_HOOKS):
                if _cur_hook_val(cur, hva, width) != o:
                    disarm.append((hva, o, f"disarm {desc}", 8) if width == 8 else (hva, o, f"disarm {desc}"))
            if disarm:
                ensure_atomic_engine(cam, verify=verify)
                execute_atomic_batch(cam, disarm)
                time.sleep(0.15)
                _wait_spi_idle(cam, timeout_s=0.3)
            cur = cam.read_u16_map(pre_vas)

    final_custom = migrated_custom if custom_stroke_um is None else custom_stroke_um

    # 2. If reconfiguring already-installed stabilization (e.g. changing proto or toggling Sync IS), Park / re-probe cleanly!
    need_reprobe = False
    if caves_ok:
        old_cfg = u32_from(cur, CFG_FLAGS_VA)
        proto_changed = (old_cfg & (CFG_PROTO_FORCE_0D | CFG_PROTO_FORCE_01)) != (want_cfg & (CFG_PROTO_FORCE_0D | CFG_PROTO_FORCE_01))
        enabling_sync = sync_is and not bool(old_cfg & CFG_SYNC_ACTIVE_EN)
        disabling_sync = (not sync_is) and (_cur_hook_val(cur, 0x11F5BE604, 4) != 0)
        if disabling_sync or proto_changed:
            _park_sync_lens(cam)
        if proto_changed or enabling_sync:
            need_reprobe = True

    # 3. Upload SYNC_STATE (with cfg_flags = 0 & stab_magic = 0 during install!) & code caves
    cave_flush_va = 0
    cave_flush_len = 0
    if not caves_ok:
        state_init = build_sync_state_init_bytes(
            cfg_flags=0,
            custom_stroke_um=final_custom,
            cur_scale_100=sc,
            cave_hash_val=want_hash,
            stab_magic=0,
            mount_gen=1,
        )
        print(f"  Writing SYNC_STATE ({len(state_init)}B @ {SYNC_STATE:#x}) & zeroing SYNC_RX_BUF...")
        cam.write_blob(SYNC_STATE, state_init)
        cam.write_blob(SYNC_RX_BUF, bytes(SYNC_RX_BUF_SIZE))

        # Write contiguous code caves @ 0x11DDE8040..max_va
        max_va = max(va + 4 for va, _, _ in cave_words)
        cave_blob = bytearray(max_va - STAB_CAVE_START)
        for va, val32, _ in cave_words:
            struct.pack_into("<I", cave_blob, va - STAB_CAVE_START, val32)
        print(f"  Writing {len(cave_blob)}B stabilization code caves ({STAB_CAVE_START:#x}..{max_va:#x})...")
        cam.write_blob(STAB_CAVE_START, bytes(cave_blob))

        # Always readback-verify uploaded code caves before arming!
        rb = cam.read_bytes(STAB_CAVE_START, len(cave_blob))
        if rb != bytes(cave_blob):
            raise RuntimeError("Stabilization code-cave readback verification failed!")
        cave_flush_va = STAB_CAVE_START
        cave_flush_len = len(cave_blob)

    # 4. Quiesce before hook table walk (every intermediate prefix behaves 100% stock!)
    write_u32(cam, CTRL_SYNC_EN, 0)
    write_u32(cam, CFG_FLAGS_VA, 0)
    if caves_ok:
        time.sleep(0.08)
        _wait_spi_idle(cam, timeout_s=0.3)

    active_map = {hva: (o, t, grp, desc, width) for hva, o, t, grp, desc, width in active}
    tbl_entries = []

    ordered_hooks = list(ALL_STAB_HOOKS) if sync_is else list(reversed(ALL_STAB_HOOKS))
    for hva, o, t, grp, desc, width in ordered_hooks:
        want = active_map[hva][1] if hva in active_map else o
        if _cur_hook_val(cur, hva, width) != want:
            if width == 8:
                tbl_entries.append((hva, want, desc, 8))
            else:
                tbl_entries.append((hva, want, desc))

    ensure_atomic_engine(cam, verify=verify)
    if tbl_entries or cave_flush_len > 0:
        print(
            f"Applying {len(tbl_entries)} stabilization atomic updates "
            f"(mode={stab_mode}, proto={proto}, gen1_body={gen1_body_stroke})..."
        )
        pcnt = execute_atomic_batch(cam, tbl_entries, flush_va=cave_flush_va, flush_len=cave_flush_len)
        print(f"  [OK] EL1 atomic stabilization apply complete (done={pcnt}).")

    # 5. Update runtime config parameters, force re-probe if proto changed, then activate!
    write_u32(cam, CUSTOM_STROKE_VA, final_custom)
    write_u32(cam, SCALE_100_VA, sc)
    if need_reprobe:
        cur_gen = read_u32_coherent(cam, MOUNT_GEN_VA)
        next_gen = ((cur_gen + 1) & 0xFFFFFFFF) or 1
        write_u32(cam, MOUNT_GEN_VA, next_gen)
        write_u32(cam, SYNC_STATE + OFF_PREV_WAS_SYNC, 0)
        write_u32(cam, PROBE_STATE_VA, 0)
        write_u32(cam, SYNC_STATE + OFF_PROBE_RETRIES, 0)
        write_u32(cam, SYNC_STATE + OFF_TX_CONSEC_ERR, 0)
        write_u32(cam, SYNC_STATE + OFF_PROTO_FROZEN, 0)
        write_u32(cam, SYNC_STATE + OFF_CAPS_N_STEPS, 0)
        write_u32(cam, SYNC_STATE + OFF_CAPS_FLAGS, 0)
        write_u32(cam, SYNC_STATE + OFF_CAPS_DIV_D2, 1)
        write_u32(cam, SYNC_STATE + OFF_ACK_KEY64, 0xFFFFFFFF)
        write_u32(cam, SYNC_STATE + OFF_ACK_KEY64 + 4, 0xFFFFFFFF)

    # Enable cfg_flags & CTRL_SYNC_EN AFTER full hook batch is I-cache synced!
    write_u32(cam, CFG_FLAGS_VA, want_cfg)
    write_u32(cam, CTRL_SYNC_EN, 1 if sync_is else 0)
    # Write cave_hash and STAB_MAGIC LAST!
    write_u32(cam, SYNC_HASH_VA, want_hash)
    write_u32(cam, STAB_MAGIC_VA, STAB_MAGIC)

    if verify:
        post = cam.read_u16_map(_read_hook_vas(ALL_STAB_HOOKS))
        bad = []
        for hva, o, t, _, desc, width in ALL_STAB_HOOKS:
            want = active_map[hva][1] if hva in active_map else o
            got = _cur_hook_val(post, hva, width)
            if got != want:
                bad.append((hex(hva), hex(got), hex(want), desc))
        if bad:
            print(f"ERROR: Stabilization post-verify mismatch ({len(bad)}): {bad[:5]}")
            return 1

    print(
        f"SUCCESS! Stabilization active ({len(active)} hooks, mode={stab_mode}, "
        f"proto={proto}, gen1_body={gen1_body_stroke}, fusion={'ON' if (sync_is and sensor_fusion) else 'OFF'}, "
        f"custom_stroke={final_custom}um)."
    )
    return 0


def main():
    global scale_100
    ap = argparse.ArgumentParser(
        description="Lumix DC-GH7 (FW 1.8) Micro Four Thirds Sync IS & Body IBIS Patcher"
    )
    ap.add_argument(
        "--stab-mode",
        choices=("full", "sync-is", "ibis-only"),
        default=None,
        help="Stabilization mode (default: full = Sync IS + Extended Body IBIS + Sensor Fusion)",
    )
    ap.add_argument("--sync-is-only", action="store_true", help="Alias for --stab-mode=sync-is")
    ap.add_argument("--ibis-only", action="store_true", help="Alias for --stab-mode=ibis-only")
    ap.add_argument(
        "--proto",
        choices=("auto", "0x0d", "0x01"),
        default="auto",
        help="0x6009 framing mode: auto (15B Gen1 / 17B Gen2+), 0x0d (15B), or 0x01 (5B diagnostic)",
    )
    ap.add_argument(
        "--gen1-body-stroke",
        choices=("max", "stock"),
        default="max",
        help="Gen 1 Sync IS body stroke: max (full curve up to 12184um / 1350um travel, default) or stock (11505um / 671um)",
    )
    ap.add_argument("--no-sensor-fusion", action="store_true", help="Disable sensor-fusion drift cancellation (A/B testing)")
    ap.add_argument(
        "--set-stroke",
        type=int,
        default=None,
        metavar="UM",
        help="Manual OIS stroke override (50..12000 um, or 0 to clear back to probed lens stroke)",
    )
    ap.add_argument(
        "--scale",
        type=int,
        default=DEFAULT_SCALE_100,
        help="Fallback OIS scale 400..2500 (0.01 um/mm, default 1089; used only with --proto=0x01)",
    )
    ap.add_argument("--status", action="store_true", help="Print live stabilization telemetry and lens capability status")
    ap.add_argument("--revert", action="store_true", help="Park lens and atomically revert ONLY stabilization hooks")
    ap.add_argument("--offline-check", action="store_true", help="Verify caves, bounds, and cache-line safety offline")
    ap.add_argument("--no-fast", action="store_true", help="Disable 1 KiB OP 0x5C USB bulk-DMA accelerator")
    ap.add_argument("--verify", action="store_true", help="Full readback verification after patching")
    ap.add_argument("--fd", type=int, default=None, help="USB file descriptor (Termux termux-usb)")
    ap.add_argument("termux_fd", nargs="?", type=int, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()

    # Conflict & range validation
    if args.status and args.revert:
        raise SystemExit("ERROR: --status and --revert cannot be combined")
    mode_flags = sum(bool(x) for x in (args.stab_mode is not None, args.sync_is_only, args.ibis_only))
    if mode_flags > 1:
        raise SystemExit("ERROR: specify at most one of --stab-mode, --sync-is-only, or --ibis-only")
    stab_mode = args.stab_mode or ("sync-is" if args.sync_is_only else ("ibis-only" if args.ibis_only else "full"))

    if not (400 <= args.scale <= 2500):
        raise SystemExit("ERROR: --scale must be in 400..2500 (4.00..25.00 um/mm)")
    if args.set_stroke is not None and args.set_stroke != 0 and not (50 <= args.set_stroke <= 12000):
        raise SystemExit("ERROR: --set-stroke must be 0 (auto) or in 50..12000 um")
    scale_100 = args.scale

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
            if args.status:
                rc = run_status(cam)
            elif args.revert:
                rc = run_revert(cam, verify=args.verify)
            else:
                rc = run_apply(
                    cam,
                    verify=args.verify,
                    stab_mode=stab_mode,
                    proto=args.proto,
                    gen1_body_stroke=args.gen1_body_stroke,
                    sensor_fusion=not args.no_sensor_fusion,
                    custom_stroke_um=args.set_stroke,
                    cur_scale_100=args.scale,
                )
        print(f"[USB stats: {cam.stats}, wide={cam.wide}]")
        raise SystemExit(rc)


if __name__ == "__main__":
    main()
