# GH7 Unlocker — Feature Guide

> **100% Volatile DRAM Only:** All patches live strictly in camera RAM. Nothing is ever written to flash, EEPROM, or NVRAM — patches survive power-switch off/on cycles while the battery stays in, and **pulling the battery** restores 100% stock Firmware 1.8.

---

## 1. Perfect Lenses (Universal)
Unlocks full stabilization and autofocus performance for Olympus / OM System, Sigma, and non-OIS lenses on the Lumix DC-GH7 (FW 1.8):

* **OM System / Olympus Sync IS:** Auto-detects Sync IS lenses, performs the `0x6009` / `cmd#0x3b` handshake, computes dynamic OIS stroke from focal length, enables 5-axis IBIS + OIS + Live View Dual IS mode 6, and displays the live `DUAL2` icon. Handles lens hot-swaps cleanly.
* **Non-Panasonic AF / VCM / PDAF:**
  * **Mid-flight PDAF Re-targeting:** Removes the 14-lens Olympus PRO start-stop busy-wait so continuous AF can re-target without stopping.
  * **40–150mm f/2.8 PRO 2.00× VCM Speed:** Doubles `GetLensMaxSpeed_PerZoom()` for `0x1020` (40–150 PRO bare + MC14 + MC20).
  * **Full Scan & Mode 2 PDAF:** Removes scan halving, keeps all 5 scan steps, enables predictive jump + direct 12ms PDAF latency path, and unlocks Mode 2 PDAF (including 25mm f/1.2 PRO).
  * **Sigma & Remaining Olympus Unlocks:** Enables AF-C fast-track for Sigma + 7–14 PRO / 14–42 EZ, lifts the 7–14 PRO / 14–42 EZ step clamp, and unlocks >60fps AF for all Sigma lenses.
* **Non-Panasonic IBIS:** Unlocks the slow-shutter IBIS stroke booster (`600 → 1400 µm`, gated out when `maker_id != Panasonic`) and uses the `70–150mm` IBIS curve instead of the `500–700mm` fallback on non-Panasonic / non-OIS lenses.

---

## 2. Non-Panasonic Video AF Speed Unlock *(Optional)*
* **Unchecked (Default):** Lifts Panasonic's `4.5%` (`cap[3] & 0x3F = 14`) Movie AF VCM speed ceiling so Olympus/3rd-party lenses can drive focus at full speed in video. Your in-camera **Movie AF Speed (`-5..+3`)** setting still controls smoothness.
* **Checked:** Leaves the stock `4.5%` Movie AF speed cap untouched (useful if full-speed VCM motors are audible on an on-camera mic).

---

## 3. Full Cold-Cave Readback Verify *(Optional)*
* **Unchecked (Default):** Trusts each USB write's checksummed `status=0x00` ACK from the camera and checks the on-camera patcher completion counter (`~600` USB ops total).
* **Checked:** Reads back every written halfword before flipping the atomic trigger (`~1,200` USB ops total). Extra peace of mind, but slower and uses more of the camera's ~2,000-request-per-attach USB budget.
