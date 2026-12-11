# gh7-unlocker

> **Unofficial, Non-Commercial & Use at Your Own Risk:** This is an independent, non-commercial interoperability and research project for hardware you own. It is **not** affiliated with, endorsed by, or supported by Panasonic, OM Digital Solutions (Olympus / OM System), Sigma, Leica, VeriSilicon, or any other manufacturer. All product names and trademarks belong to their respective owners and are used strictly for compatibility identification. **Use at your own risk** — no warranty is provided, and modifying camera behavior may void your warranty.

Pure Python 3 volatile-DRAM runtime tool strictly scoped to the **Panasonic Lumix DC-GH7 (Firmware 1.8)** over USB Service Mode (`04DA:2370`).

Works on **macOS**, **Linux / Ubuntu**, **Windows**, and **Android (Termux)** using `pyusb` + `libusb-package`.

> **100% Volatile DRAM Only & Strictly Scoped:** Never writes to flash, EEPROM, or NVRAM, and verifies both the camera model (`DC-GH7`) and Firmware `1.8` signatures before writing a single byte to DRAM. Does **not** redistribute or decrypt firmware, and does **not** enable paid software upgrades, license keys, or DRM-gated features. Patches survive normal power-switch off/on cycles while the battery is in; **pulling the battery** restores 100% stock Firmware 1.8.

See **[GUIDE.md](GUIDE.md)** for complete step-by-step usage, CLI examples, and live hardware notes.

---

## Features

### Stabilization *(MFT Sync IS & Body IBIS — 22 Atomic Hooks / 23 Slots)*
- **Live Lens Probing + Native `0x60 0x09` Sync IS (`--stab-mode=full|sync-is|ibis-only`, `--proto=auto|0x0d|0x01`)** — Queries mounted Olympus / OM System Sync IS lenses live via `0xC1 0x02 0x01 0x1A` (per-zoom OIS stroke table, `d2` divisor, capability flags) and `0xC1 0x02 0x02 0x02` (Sync IS protocol version), transmits 15B `0x0D` (Gen 1) or 17B `0x1D` (Gen 2+) frames with focal-length HPF interpolation and `d2`-scaled integrators, removes the 31% Dual IS ratio floor cleanly, fixes Movie pan/S1 suppression, enables 5-axis Dual IS & Panning Mode 2/3, displays `DUAL2`, and performs mount-bound 3B Park before `--revert`.
- **Extended Body IBIS Curve + Sensor Fusion (`--gen1-body-stroke=max|stock`, `--no-sensor-fusion`)** — Applies the extended body stroke curve (`11505..12184 um` Stills / `11505..11834 um` Movie, up to `1350 um` / `1000 um` travel), slow-shutter booster, true focal-length IBIS curve, and sensor-fusion drift cancellation for OM Sync IS (Gen 1 & Gen 2+) and OM non-OIS lenses (`--gen1-body-stroke=stock` keeps `11505 um` on Gen 1), while keeping OM non-Sync OIS and Panasonic/Leica/Sigma lenses 100% stock.
- **Live Telemetry (`--status`)** — Inspects live lens IS capability responses, zoom-step strokes, resolved OIS stroke, and last ACKed `0x60 0x09` packet over USB.

### Autofocus *(Non-Panasonic AF / PDAF / Movie AF — 10 Default Hooks; Opt-In `--vcm2x`, `--aggressive-af`)*
- **Non-Panasonic AF / PDAF / Damping — Critically Damped Default (`9` hooks)** — Removes the 14-lens Olympus PRO start-stop busy-wait (`Retarget=0`), adds **`CAVE_AF_DAMP` (`w6=70`, `--af-damp 0..100`)** tuning Mode 2 Movie AF proportional gain for non-Panasonic lenses (**`2.6x` faster lock — `450 ms` vs `1168 ms` stock — with `0.0%` overshoot** on `40-150 PRO`), enables Mode 2 PDAF on `25mm f/1.2 PRO`, enables AF-C fast-track & relaxes step-clamps (`Sigma`, `7-14 PRO`, `14-42 EZ`), and enables `>60fps` Sigma AF while keeping stock `1x` lens max speed.
- **Non-Panasonic Video AF Speed (`CAVE_VIDEO_SPD`, `1` hook)** — Passes `0=uncapped` stock lenses (like `40-150mm f/2.8 PRO`) through without throttling, while lifting non-zero stock video caps (`4.5%`) to `37.5%` of `1x` base stills max (`--keep-video-cap` disables).
- **Opt-In `--vcm2x` (`11` hooks, OFF by default)** — `2.00x` dual-VCM speed mode for `40-150mm f/2.8 PRO` (`0x1020`).
- **Aggressive AF Overrides *(Opt-In `--aggressive-af`, `10` hooks, OFF by default)*** — Enables raw Mode 2, Mode 3->2 force, PredJump, and 7 CDAF/DFD peak-overshoot scan hooks. Can cause overshoot or hunting on telephoto lenses.

### Recording Resolutions *(Opt-In — Standalone QIDs)*
- **5.1K 3:2 (`5088x3392`)** — 6 standalone MOV 10-bit 4:2:0 LongGOP HEVC modes (`23.98p`, `24.00p`, `25.00p`, `29.97p`, `50.00p`, `59.94p`).
- **5.4K 16:9 (`5376x3024`)** — 4 standalone MOV 10-bit 4:2:0 LongGOP HEVC modes (`23.98p`, `24.00p`, `50.00p`, `59.94p`).
- **Standalone Open Gate 4:3 (`og`)** — 5 modes (`og-5k8-48p-drb`, `og-4k-43-60p`, `og-3k3-60p`, `og-5k8-60p-666`, `og-5k8-60p-asym`) keeping stock `5.8K 29.97p` intact.
- *Default OFF in TUI: stock `5.7K 60p` can fail to stop recording when all 15 video modes are installed together (battery pull recovers cleanly).*

### Custom Human AI AF *(Experimental / Opt-In)*
- Loads `assets/GH7_AI.NB` from card root (`B:\GH7_AI.NB` or `A:\GH7_AI.NB`) into a 1.44 MB RAM cache with `[RAM OK]` status (`Option 3: Eye/Face/Body`, `Option 4: Eye/Face/Head`).

### Fast USB Transport (`OP 0x5C` Bulk DMA)
- Temporary self-reverting 1 KiB bulk-DMA helper (`0x11DC69E00`) cuts transfer times from minutes to a few seconds (`--no-fast` disables).

---

## Training Your Own AI Model (BYO `GH7_AI.NB`)

If you want to train and drop in your own Human detector model:

* **NPU Silicon / Target:** VeriSilicon / Vivante **`VIPNANODI_PID0X84`** (`128 KiB` VIP SRAM, `uint8` quantized)
* **Compiler & Exact NBG Version:** [`VeriSilicon/TIM-VX`](https://github.com/VeriSilicon/TIM-VX) tags **`v1.1.42`** or **`v1.1.50`** — emits **`VPMN` `v0x00010014`** (newer/older tags emit incompatible NBG versions).
  ```sh
  export VIVANTE_SDK_DIR=/path/to/TIM-VX/prebuilt-sdk/x86_64_linux
  export LD_LIBRARY_PATH=$VIVANTE_SDK_DIR/lib:$LD_LIBRARY_PATH
  export VSIMULATOR_CONFIG=VIPNANODI_PID0X84
  export VIV_VX_ENABLE_SAVE_NETWORK_BINARY=1
  ```
  Compile your quantized graph via `tim::vx::Graph::CompileToBinary()` (`VIV_VX_ENABLE_SAVE_NETWORK_BINARY=1` preserves real-silicon packing features) and verify it offline with `TIM-VX` `samples/nbg_runner` against `libEmulator.so`.
* **Exact Input / Output Contract:**
  * **Input:** `320×256` full-range BT.601 4:2:0 **NV12**, top-left undistorted black-padded to active camera aspect ratio (e.g., `320×240` for 4:3, `320×180` for 16:9), converted on-NPU via `VSI_NN_OP_PRE_PROCESS_NV12`.
  * **Output:** **`[7, 1680, 1]` `UINT8`** (`scale = 0.0227089524269`, `zero_point = 125`), anchor-free **YOLOX** layout across strides `8` (`40×32`), `16` (`20×16`), and `32` (`10×8`) (`1,280 + 320 + 80 = 1,680` cells).
  * **Channels `[0..6]`:** `[dx, dy, log(w/stride), log(h/stride), sigmoid(obj), sigmoid(cls_body), sigmoid(cls_head)]`.
  * **Decoder Behavior:** `score = p_obj * p_cls >= 0.15`, per-cell `argmax` between Body and Head, per-class NMS `IoU = 0.30`, `topk = 10` per class.
* **Binary & RAM Budgets:**
  * **Max File Size:** `<= 1,441,792` bytes (`0x160000` / `1.44 MB`; zero-pad the compiled `.nb` to exact `0x160000` bytes).
  * **Working RAM Pool:** target `<= 661.5 KiB` (stock pool; hard ceiling `<= 796.4 KiB`), `sh_ops = 1` (NV12 preprocess shader only; keep all network layers native INT8 NN/TP ops).
* **Install:** Copy your compiled `.nb` to the root of your card as `GH7_AI.NB` (`B:\GH7_AI.NB` or `A:\GH7_AI.NB`) and enable **Custom Human AI AF** in the menu.

---

## Requirements

- **Python 3.8+**
- **`pyusb` + `libusb-package`:**
  ```sh
  pip install pyusb libusb-package
  ```
  - **Windows:** Bind the **WinUSB** driver to the camera (`04DA:2370`) using [Zadig](https://zadig.akeo.ie/) if it isn't detected.
  - **Android (Termux):** `pkg install python libusb termux-api` (plus the **Termux:API** app).
- GH7 on **Firmware 1.8** connected via USB in Service Mode (`04DA:2370`)
- *(Optional for Custom Human AI AF)* Copy `assets/GH7_AI.NB` to the root of your SD/CFexpress card (`B:\GH7_AI.NB` or `A:\GH7_AI.NB`)

---

## Usage

### Interactive Menu (Recommended)
* **macOS:** `python3 -m gh7_unlocker`
* **Linux / Ubuntu:** `sudo python3 -m gh7_unlocker` *(or add a udev rule for `04da:2370`)*
* **Android (Termux):**
  ```sh
  termux-usb -l
  termux-usb -r -e "python3 -m gh7_unlocker" /dev/bus/usb/001/002
  ```

Use `Up`/`Down` to navigate, `Space` to toggle checkboxes, `?` for a contextual explanation of any mod, and `Enter` / `p` to apply.

### Direct Module CLI
```sh
python3 -m gh7_unlocker.stabilization [--stab-mode full|sync-is|ibis-only] [--proto auto|0x0d|0x01] [--gen1-body-stroke max|stock] [--no-sensor-fusion] [--set-stroke UM] [--status] [--revert] [--verify] [--no-fast]
python3 -m gh7_unlocker.af [--af-damp 70] [--vcm2x] [--keep-video-cap] [--aggressive-af] [--revert] [--verify] [--no-fast]
python3 -m gh7_unlocker.video_modes --5k1 --5k4 [--verify] [--no-fast]
python3 -m gh7_unlocker.custom_ai
```

---

## Structure

```text
gh7-unlocker/
├── FEATURES.md                    # Concise feature & flag summary
├── GUIDE.md                       # Complete user guide & hardware notes
├── LICENSE                        # MIT License (source code)
├── LICENSE-WEIGHTS                # CC BY-NC-SA 4.0 (model weights & GH7_AI.NB)
├── README.md
├── pyproject.toml                 # optional pip/pipx install & console scripts
├── assets/
│   ├── LICENSE                    # CC BY-NC-SA 4.0 notice for GH7_AI.NB
│   └── GH7_AI.NB                  # Custom Human AI AF model (copy to card root)
└── gh7_unlocker/
    ├── __init__.py
    ├── __main__.py                # launches interactive TUI menu (`python3 -m gh7_unlocker`)
    ├── menu.py                    # curses TUI selector (+ Termux/non-TTY fallback)
    ├── usb.py                     # pyusb + libusb-package + OP 0x5C 1 KiB DMA + GH7 FW 1.8 scoping
    ├── atomic.py                  # Shared ARM64 encoders + EL1 32/64-bit atomic patcher
    ├── stabilization.py           # MFT Sync IS + Extended Body IBIS + Sensor Fusion
    ├── af.py                      # Non-Panasonic AF / PDAF / Movie AF damping & speed
    ├── video_modes.py             # 5.1K 3:2, 5.4K 16:9, and standalone Open Gate 4:3 modes
    └── custom_ai.py               # Custom Human AI AF Options 3 & 4
```

---

## License

- **Source Code:** Licensed under the [MIT License](LICENSE).
- **Model Weights & Compiled Binary (`assets/GH7_AI.NB`):** Licensed under [CC BY-NC-SA 4.0](LICENSE-WEIGHTS) (non-commercial personal and research use only), as the bundled `gh7_tracks_v2` detector was trained from scratch using the CrowdHuman (`CC BY-NC-SA 4.0`) and COCO (`CC BY 4.0`) datasets alongside ConvNeXt (`MIT`), ViTPose (`Apache-2.0`), Awiros RF-DETR (`Apache-2.0`), and compiled with TIM-VX (`MIT`).

*Disclaimer: Independently authored source code and independently trained neural network binary built from scratch on public datasets. Not affiliated with or endorsed by Panasonic Corporation, OM Digital Solutions Corporation, Sigma Corporation, or Leica Camera AG. No vendor firmware, proprietary SDK libraries, stock artwork/icons, or stock model weights are copied, extracted, or redistributed.*
