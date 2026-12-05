# gh7-unlocker

> **Unofficial & Use at Your Own Risk:** This is an independent, experimental project and is **not** affiliated with, endorsed by, or supported by Panasonic. **Use at your own risk** — no warranty is provided, and modifying camera behavior may void your warranty.

Pure Python 3 volatile-DRAM patcher for the **Panasonic Lumix DC-GH7 (Firmware 1.8)** over USB Service Mode (`04DA:2370`).

Works on **macOS**, **Linux / Ubuntu**, and **Android (Termux)** with zero `pip` dependencies — only Python 3 and `libusb-1.0`.

> **100% Volatile DRAM Only:** Never writes to flash, EEPROM, or NVRAM. Patches survive normal power-switch off/on cycles while the battery is in; **pulling the battery** restores 100% stock Firmware 1.8.
>
> **Use at Your Own Risk:** Experimental software provided as-is with no warranty. The author is not responsible for camera issues, unexpected behavior, or lost footage.

---

## Features

### Perfect Lenses
- **OM System / Olympus Sync IS** — Auto-detects Sync IS lenses, runs the `0x6009` / `cmd#0x3b` handshake, computes dynamic OIS stroke from focal length, enables 5-axis IBIS + OIS + Live View Dual IS mode 6, and displays the `DUAL2` icon.
- **Non-Panasonic AF / VCM / PDAF** — Mid-flight PDAF re-targeting (removes 14-lens Olympus PRO stop-and-wait), 2.00× dual-VCM speed on 40–150mm f/2.8 PRO, full 5-step scan & Mode 2 PDAF (incl. 25mm f/1.2 PRO), 12ms direct PDAF path, AF-C fast-track, step-clamp removal (7–14 PRO / 14–42 EZ), and >60fps AF for Sigma.
- **Non-Panasonic IBIS (1400µm + Curve)** — Unlocks the `600 → 1400 µm` slow-shutter IBIS stroke booster and replaces the Olympus `500–700mm` fallback curve with the `70–150mm` / live ratio curve.
- **Non-Panasonic Video AF Speed Unlock** — Lifts Panasonic's `4.5%` Movie AF VCM speed ceiling (can be unchecked to keep the quieter stock cap).

### Recording Resolutions
- **5.1K 3:2 (`5088×3392`)** — Standalone MOV Rec Quality entries (`23.98p`, `24.00p`, `25.00p`, `29.97p`, `50.00p`, `59.94p`, 10-bit 4:2:0 LongGOP HEVC).
- **5.4K 16:9 Native (`5376×3024`)** — Standalone MOV Rec Quality entries (`23.98p`, `24.00p`, `50.00p`, `59.94p`, 10-bit 4:2:0 LongGOP HEVC).
- Pick individual frame rates or toggle all at once; survives warm power-switch reboots until battery removal.

### Super Experimental *(Opt-In)*
- **Custom Human AI AF (Options 3 & 4)** — Loads `assets/GH7_AI.NB` from your SD/CFexpress card root (`B:\GH7_AI.NB` or `A:\GH7_AI.NB`) into a 1.44 MB RAM cache with live `[RAM OK]` status text:
  - **1. `Eye/Face/Body`** *(Stock)* — Stock NPU (Body + Head) + `kaosvc` (Eye + Face).
  - **2. `Eye/Face`** *(Stock)* — NPU off, `kaosvc` (Eye + Face) only.
  - **3. `Eye/Face/Body [RAM OK]`** *(Custom)* — Custom `GH7_AI.NB` NPU (Body + Head) + `kaosvc` (Eye + Face).
  - **4. `Eye/Face/Head [RAM OK]`** *(Custom)* — Custom `GH7_AI.NB` NPU (Head only, Body boxes dropped) + `kaosvc` (Eye + Face).
  - *Note: The bundled `assets/GH7_AI.NB` is provided strictly for testing / proof-of-concept purposes to demonstrate custom NPU model loading — it is not intended as a production replacement for Panasonic's stock detector and will not be updated. See [Training Your Own AI Model](#training-your-own-ai-model-byo-gh7_ainb) below if you want to build your own.*
- **3.3K 4:3 Open Gate 59.94p (`3328×2496`)** — `1.00×` zero-crop oversampled full-sensor 4:3 via ISP Pipe 11 (`reuses the 5.8K 4:3 29.97p slot`). *Known bug: currently shows a split-line artifact in recorded video.*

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
* **Exact Input / Output Contract (Hardcoded in Firmware Decoder):**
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
- **libusb-1.0**
  - **macOS:** `brew install libusb`
  - **Ubuntu / Debian:** `sudo apt install libusb-1.0-0`
  - **Android (Termux):** `pkg install python libusb termux-api` (plus the **Termux:API** app)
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

### Direct Module CLI (Optional)
```sh
python3 -m gh7_unlocker.perfect_lenses
python3 -m gh7_unlocker.video_modes --5k1 --5k4
python3 -m gh7_unlocker.custom_ai
```

---

## Structure

```text
gh7-unlocker-clean/
├── FEATURES.md                    # In-patcher feature guide (press `?`)
├── LICENSE                        # MIT License (source code)
├── LICENSE-WEIGHTS                # CC BY-NC-SA 4.0 (model weights & GH7_AI.NB)
├── README.md
├── pyproject.toml                 # optional pip/pipx install
├── assets/
│   ├── LICENSE                    # CC BY-NC-SA 4.0 notice for GH7_AI.NB
│   └── GH7_AI.NB                  # Custom Human AI AF model (copy to card root)
└── gh7_unlocker/
    ├── __init__.py
    ├── __main__.py                # launches interactive TUI menu (`python3 -m gh7_unlocker`)
    ├── menu.py                    # curses TUI selector (+ Termux/non-TTY fallback)
    ├── usb.py                     # ctypes + libusb-1.0 transport (macOS, Linux, Termux)
    ├── perfect_lenses.py          # Perfect Lenses patcher (FW 1.8)
    ├── video_modes.py             # 5.1K 3:2, 5.4K 16:9, and experimental 3.3K Open Gate
    └── custom_ai.py               # Custom Human AI AF Options 3 & 4
```

---

## License

- **Source Code:** Licensed under the [MIT License](LICENSE).
- **Model Weights & Compiled Binary (`assets/GH7_AI.NB`):** Licensed under [CC BY-NC-SA 4.0](LICENSE-WEIGHTS) (non-commercial personal and research use only), as the bundled `gh7_tracks_v2` detector was trained from scratch using the CrowdHuman (`CC BY-NC-SA 4.0`) and COCO (`CC BY 4.0`) datasets alongside ConvNeXt (`MIT`), ViTPose (`Apache-2.0`), Awiros RF-DETR (`Apache-2.0`), and compiled with TIM-VX (`MIT`).

*Disclaimer: Independently trained neural network binary built from scratch on public datasets. Not affiliated with or endorsed by Panasonic Corporation. No Panasonic firmware, proprietary SDK libraries, or stock model weights are copied, extracted, or redistributed.*
