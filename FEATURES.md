# GH7 Unlocker — Feature Guide

> **100% Volatile DRAM Only:** All patches live strictly in camera RAM. Nothing is ever written to flash, EEPROM, or NVRAM — patches survive power-switch off/on cycles while the battery stays in, and **pulling the battery** restores 100% stock Firmware 1.8.

See [GUIDE.md](GUIDE.md) for the full setup, CLI reference, and live hardware notes.

---

## 1. Stabilization (`stabilization.py` — MFT Sync IS & Body IBIS, 22 Atomic Hooks / 23 Slots)

* **MFT Sync IS & Body IBIS (`full` default; `--stab-mode=full|sync-is|ibis-only`):**
  * **Live Lens Capability Probing (`0xC1 0x02 0x01 0x1A` + `0xC1 0x02 0x02 0x02`):** Reads per-lens OIS stroke tables (1..32 zoom steps, strict `zoom_idx < N`), `d2` divisor, capability flags (bit 1 -> `is_mode |= 0x20`), and Sync IS protocol version (`algo_ver` 0..3) into a guarded 512B RX buffer (`0x11DDEE040`) with strict zero/overflow protection (`0x11DDFCC38`) and synchronous command-wrapper recovery (`0x11DE11B40`).
  * **Native `0x60 0x09` Sync IS Protocol (`--proto=auto|0x0d|0x01`):** Sends 15B `0x0D` for Gen 1 (`algo_ver == 0`) or 17B `0x1D` (`hpf_yaw = hpf_pitch`) for Gen 2+ (`algo_ver >= 1`) with 9-point focal-length HPF interpolation, `d2`-scaled integrators, Movie pan/S1 fix, mount-bound 3B Park (`0x0040`/`0x0060`), and continuous `0%` Dual IS ratio floor (avoiding `[LENS_INFO+0xB80]` deref on Olympus/OM lenses).
  * **Extended Body IBIS Curve + Sensor Fusion (`--gen1-body-stroke=max|stock`, `--no-sensor-fusion`):** Enables extended body stroke (`11505..12184 um` Stills / `11505..11834 um` Movie, up to `1350 um` / `1000 um` travel), slow-shutter booster (with `[LENS_INFO+0x2F48]` NULL guard), true focal-length IBIS curve, and sensor-fusion drift cancellation for OM Sync IS (Gen 1 & Gen 2+) and OM non-OIS lenses (`--gen1-body-stroke=stock` keeps stock `11505 um` on Gen 1), while keeping OM non-Sync OIS and Panasonic/Leica/Sigma lenses 100% stock.
  * **Live Telemetry (`--status`) & Safe Revert (`--revert`):** Prints live lens capability responses, zoom-index stroke table, last ACKed `0x60 0x09` payload, and SPI error counters; Parks cleanly and atomically restores stock FW 1.8.

---

## 2. Autofocus (`af.py` — 10 Default Atomic Hooks; 31 Catalog Total)

* **Non-Panasonic AF / PDAF / Damping — Critically Damped Default (9 hooks):**
  * Removes the 14-lens Olympus PRO start-stop busy-wait (`Retarget=0`) so PDAF can re-target mid-flight.
  * Adds **`CAVE_AF_DAMP` (`w6=70`, `--af-damp 0..100`)** tuning Mode 2 Movie AF proportional gain for non-Panasonic lenses (`28%/frame` @ 60fps vs `6.4%` stock), cutting lock time **`2.6x`** (`1168 ms -> 450 ms` on `+3000` defocus) with **`0.0%` overshoot**. Leaves Panasonic lenses untouched.
  * Enables Mode 2 PDAF on `25mm f/1.2 PRO` (`0x1028`), AF-C fast-track (`Sigma` + `7-14 PRO` / `14-42 EZ`), step-clamp relaxation (`7-14 PRO` / `14-42 EZ`), and `>60fps` AF for Sigma lenses.
* **Non-Panasonic Video AF Speed (`CAVE_VIDEO_SPD`, 1 hook):** Passes `0=uncapped` stock lenses (such as `40-150mm f/2.8 PRO`) through without throttling, while lifting non-zero stock video caps (e.g. `4.5%`) to `37.5%` of `1x` base stills max speed. Leaves Panasonic lenses untouched. Can be turned off (`--keep-video-cap`) to keep stock limits.
* **Opt-In `--vcm2x` (11 hooks, OFF by default):** `2.00x` dual-VCM speed mode for `40-150mm f/2.8 PRO` (`0x1020`). Disabled by default because `1x` + `CAVE_AF_DAMP` locks faster without hard-pull overshoot/30 Hz buzz.
* **Aggressive AF Overrides (`--aggressive-af`, 10 hooks, OFF by default):** Adds raw un-damped Mode 2 (`0x11D9D25E8`), Mode 3->2 force (`0x11D9D193C`), PredJump (`0x11D9DA468`), and 7 CDAF/DFD peak-overshoot scan hooks (`Step2x`, `PeakAF`, `Cont 1/2/3`, `0x11D9DBB54`). Disabled by default because they can cause overshoot or telephoto blur/unblur hunting.

---

## 3. Standalone Recording Resolutions *(Opt-In)*

* **5.1K 3:2 (`5088x3392`):** 6 standalone MOV LongGOP 10-bit 4:2:0 HEVC entries (`23.98p`, `24.00p`, `25.00p`, `29.97p`, `50.00p`, `59.94p`).
* **5.4K 16:9 (`5376x3024`):** 4 standalone MOV LongGOP 10-bit 4:2:0 HEVC entries (`23.98p`, `24.00p`, `50.00p`, `59.94p`).
* **Open Gate 4:3 Standalone (`og-5k8-48p-drb`, `og-4k-43-60p`, `og-3k3-60p`, `og-5k8-60p-666`, `og-5k8-60p-asym`):** Keeps stock `5.8K 29.97p` intact.
* **Default OFF in TUI:** Known issue — stock `5.7K 60p` can fail to stop recording when all 15 video modes are installed together (battery pull restores stock cleanly).

---

## 4. USB Transport Options (`OP 0x5C` Accelerator & Verify)

* **`OP 0x5C` 1 KiB Bulk-DMA Accelerator (ON by default, `--no-fast` to disable):** Temporarily installs a 112 B ARM64 helper at `0x11DC69E00` to transfer 1 KiB chunks instead of 2-byte `OP 0x75`/`0x76` cycles, cutting full installs to seconds and self-reverting cleanly before exit.
* **Full Readback Verify (`--verify`, OFF by default):** Reads back cold caves and installed hooks after patching.

---

## 5. Custom Human AI AF

* **Custom Human AI AF (`custom_ai.py`, Opt-In):** Loads `GH7_AI.NB` from card root (`B:\GH7_AI.NB` or `A:\GH7_AI.NB`) into a 1.44 MB RAM cache with `[RAM OK]` status (`Options 3 & 4`).
