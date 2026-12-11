# GH7 Unlocker — User & Tuning Guide

> **Volatile DRAM Only:** Every module in `gh7-unlocker` writes exclusively to camera volatile RAM over USB Service Mode (`04DA:2370`). Nothing is flashed to EEPROM or NVRAM. Patches survive normal power-switch off/on cycles while the battery remains inserted; **removing the battery restores 100% stock Lumix DC-GH7 Firmware 1.8**.

---

## 1. Setup & Requirements

### Host Dependencies
- **Python 3.8+**
- **`pyusb` + `libusb-package`** (bundles `libusb-1.0` wheels for macOS, Linux, and Windows):
  ```sh
  pip install pyusb libusb-package
  ```
  - **Windows:** Bind the **WinUSB** driver to `04DA:2370` using [Zadig](https://zadig.akeo.ie/) if not detected.
  - **Linux:** Run with `sudo` or add a udev rule for VID `04da` PID `2370`.
  - **Android (Termux):** `pkg install python libusb termux-api` + the **Termux:API** app (uses `libusb_wrap_sys_device` automatically when invoked via `termux-usb`).
- *(Optional)* Install console entry points (`gh7-unlocker`, `gh7-stabilization`, `gh7-af`, `gh7-video-modes`) with `pip install -e .` inside the repo directory.

### Connecting the GH7 in Service Mode (`04DA:2370`)
1. Confirm camera is running **Firmware 1.8**.
2. Boot the camera into Panasonic USB Service Mode (`04DA:2370`) and connect via USB-C.
3. Verify visibility before patching:
   - **macOS:** `ioreg -p IOUSB -l -w 0 | grep -B 5 -A 5 '"DC-GH7"'`
   - **Linux:** `lsusb | grep 04da:2370`
   - **Android:** `termux-usb -l`

---

## 2. Recommended Quick Start (Stabilization + Autofocus)

The TUI defaults to **MFT Sync IS & Body IBIS ON (22 hooks / 23 slots: Sync IS + Extended Body IBIS + Sensor Fusion)**, **Autofocus ON (10 critically damped hooks)**, and **Video Modes / Custom AI / VCM2x / Aggressive AF OFF**.

### Via Interactive Menu
```sh
python3 -m gh7_unlocker
```
- `Up`/`Down` to navigate, `Space` to toggle, `?` to inspect details, `Enter` or `p` to install.
- Wait for `SUCCESS!` and clean exit, then unplug USB and shoot.

### Via Direct CLI (Fastest & Independent)
```sh
python3 -m gh7_unlocker.stabilization --verify
python3 -m gh7_unlocker.af --verify
```
Each module installs and reverts independently using the shared EL1 atomic engine (`atomic.py`) with `OP 0x5C` 1 KiB bulk DMA and full readback verification.

---

## 3. Module-by-Module Reference

### `stabilization.py` — MFT Sync IS & Body IBIS Interoperability
```sh
python3 -m gh7_unlocker.stabilization [--stab-mode full|sync-is|ibis-only] [--proto auto|0x0d|0x01] [--gen1-body-stroke max|stock] [--no-sensor-fusion] [--set-stroke UM] [--scale 1089] [--status] [--revert] [--no-fast] [--verify]
```
- **Live Lens Probing & Native `0x60 0x09` (`22` hooks / `23` slots, lens-agnostic):** Queries every mounted Olympus / OM System Sync IS lens live via `0xC1 0x02 0x01 0x1A` (per-zoom OIS stroke table, `d2` divisor, capability flags) and `0xC1 0x02 0x02 0x02` (Gen 1 15B `0x0D` vs Gen 2+ 17B `0x1D` framing), runs 9-point focal-length HPF interpolation and `d2`-scaled integrators, removes the 31% Dual IS ratio floor cleanly (`CAVE_RATIO_SAFE_B80` + `CAVE_RATIO_CONT`), fixes Movie panning/S1 suppression, and performs mount-bound 3B Park on `--revert`.
- **Extended Body IBIS Curve + Sensor Fusion:** Applies the extended body stroke curve (`11505..12184 um` Stills / `11505..11834 um` Movie, up to `1350 um` / `1000 um` travel), slow-shutter booster (`[LENS_INFO+0x2F48]` NULL-guarded), true focal-length IBIS curve, and sensor-fusion drift cancellation for OM Sync IS (Gen 1 & Gen 2+) and OM non-OIS lenses (`--gen1-body-stroke=stock` keeps stock `11505 um` on Gen 1), while keeping OM non-Sync OIS and Panasonic/Leica/Sigma lenses 100% stock.
- **Diagnostics:** Run `python3 -m gh7_unlocker.stabilization --status` to inspect live lens capability responses, zoom-index stroke table, last ACKed `0x60 0x09` frame, and SPI counters.

### `af.py` — Non-Panasonic AF / PDAF / Movie AF Damping & Speed
```sh
python3 -m gh7_unlocker.af [--af-damp 70] [--vcm2x] [--keep-video-cap] [--aggressive-af] [--revert] [--no-fast] [--verify]
```
- **Critically Damped AF Default (`9` hooks):**
  - `Retarget` (`0x11DDEC0D0/D4`): disables the 14-lens Olympus PRO start-stop busy-wait (`0x9E81CD81`).
  - `CAVE_AF_DAMP` (`0x11D9D1B48 -> 0x11DDEEBA0`, default `w6=70` via `--af-damp 0..100`): tunes Mode 2 Movie AF proportional gain for non-Panasonic lenses (`28%/frame` at 60 fps vs `6.4%` stock; respects `0x10F875CA0` debug override and leaves Panasonic lenses stock). Pass `--af-damp 0` for stock damping.
  - `Oly25f1.2` (`0x11D9D1924`): enables Mode 2 PDAF for `0x1028`.
  - `FastTrack`, `StepClamp`, `Sigma>60fps`: enables AF-C fast-track and relaxes step limits on Sigma + Olympus `7-14 PRO` / `14-42 EZ`, plus `>60fps` Sigma AF.
- **Video AF Speed (`CAVE_VIDEO_SPD`, `1` hook):** Passes `0=uncapped` stock lenses (`40-150 PRO`) straight through at full uncapped speed; lifts non-zero stock video caps (`4.5%`) to `37.5%` of `1x` base stills max; leaves Panasonic lenses stock. Pass `--keep-video-cap` to keep stock caps.
- **Opt-In `--vcm2x` (`11` hooks, OFF by default):** 2.00x per-zoom max speed boost for `0x1020` (`40-150mm f/2.8 PRO` bare + MC14 + MC20).
- **Opt-In `--aggressive-af` (`10` hooks, OFF by default):** Adds raw Mode 2 (`0x11D9D25E8`), Mode 3->2 force (`0x11D9D193C`), `PredJump` (`0x11D9DA468`), and 7 CDAF/DFD peak-overshoot scan hooks.

### `video_modes.py` — Standalone MOV Modes *(Opt-In)*
```sh
python3 -m gh7_unlocker.video_modes [--all | --5k1 | --5k4 | --og | --modes ...] [--verify] [--no-fast] [--offline-check]
```
Installs standalone MOV LongGOP 10-bit 4:2:0 entries (`5.1K 3:2`, `5.4K 16:9 native`, and 5 standalone `Open Gate 4:3` modes). Use `--offline-check` to validate patch plans and cave bounds offline without USB.

> **Important:** Video modes are unchecked by default in the TUI because installing all 15 modes alongside Stabilization + AF hit a live recording-stop hang on stock `5.7K 60p` (see Section 4).

### `custom_ai.py` — Custom Human AI AF *(Experimental)*
```sh
python3 -m gh7_unlocker.custom_ai
```
Copy `assets/GH7_AI.NB` to the root of your CFexpress or SD card (`B:\GH7_AI.NB` or `A:\GH7_AI.NB`) before enabling. Adds **Option 3 (`Eye/Face/Body`)** and **Option 4 (`Eye/Face/Head`)** with live `[RAM OK]` indicator.

### `usb.py` — `pyusb` Transport, Target Scoping & `OP 0x5C` Accelerator
Every write path verifies both the camera model (`DC-GH7` at `0x10F88C020`) and Firmware `1.8` code signatures before touching DRAM, refusing to patch any other camera or firmware. All modules (`stabilization`, `af`, `video_modes`, `menu`) default to `cam.fast_mode(True)`: a self-reverting 112 B ARM64 helper placed at `0x11DC69E00` that transfers 1 KiB bulk packets over `OP 0x5C` and zeroes/restores stock `OP 0x5C` cleanly before exit. Pass `--no-fast` to force 2-byte `OP 0x75`/`0x76` fallback.

---

## 4. Hardware-Verified Notes & Known Limitations

Tested on live **GH7 FW 1.8** with **Olympus `40-150mm f/2.8 PRO` (`0x1020`)** and **Olympus `300mm f/4.0 IS PRO` (`0x1024`)**:

1. **Stock `40-150mm f/2.8 PRO` Video Speed Behavior:**
   - `40-150 PRO` already runs in **Mode 2** (`proto=0x130A`, `mode=2`) with video speed cap (`0x11DDEB410`) returning `0` (`0` = uncapped 100%, per-zoom max speed `148` at 97mm), while `Retarget` defaults to `2` (stop-and-wait on the 14-lens Olympus PRO list `0x9E81CD81`).
   - Passing `0` through uncapped in `CAVE_VIDEO_SPD` keeps full native lens speed while still lifting capped lenses cleanly.
2. **Critically Damped Mode 2 Tuning (`CAVE_AF_DAMP w6=70` + `Retarget=0`, `1x` Speed):**
   - Keeping stock `1x` lens max speed alongside `Retarget=0` and `CAVE_AF_DAMP` (`w6=70`, `28%/frame` @ 60 fps vs `6.4%` stock) cuts focus lock time from **`1168 ms` to `450 ms`** (`234 ms` 10–90% rise, `0.0%` overshoot) on large defocus pulls.
   - `VCM2x` (`--vcm2x`) is kept opt-in only (OFF by default) because combining 2x speed with boosted damping can overshoot past focus and induce 30 Hz oscillation on hard pulls.
3. **Known Video Modes Issue (`5.7K 60p` Stop-Recording Hang):**
   - When all 15 `video_modes` entries were installed alongside Stabilization + AF, starting recording in stock `5.7K 60p` worked but stopping recording hung on live hardware (pulling the battery recovered cleanly). Stabilization + AF alone record and stop `5.7K 60p` cleanly.

---

## 5. Safety & Recovery

- **Power-switch cycle (battery stays in):** Patches remain active in DRAM.
- **100% Factory Stock Restore:** Turn off, **pull the battery** (wait a few seconds), reinsert, and power on. Every hook and cave vanishes completely.
- **USB Stalls:** Never run `gh7-unlocker` and other USB tools simultaneously. If a transfer stalls mid-step before the atomic trigger flips, cold cave writes have zero effect on live firmware; simply replug USB when prompted or pull the battery.
