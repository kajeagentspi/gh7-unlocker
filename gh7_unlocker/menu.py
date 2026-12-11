#!/usr/bin/env python3
"""
Interactive Terminal TUI for Lumix DC-GH7 (FW 1.8) Unlocker.

Works on macOS, Linux/Ubuntu, and Android Termux (`termux-usb -r -e`).
Runs selected modules over ONE persistent libusb handle using the 1 KiB
OP 0x5C USB Bulk-DMA Accelerator by default.
"""

import argparse
try:
    import curses
except ImportError:
    curses = None
from pathlib import Path
import sys
import time

from . import af as af_mod, custom_ai, stabilization, video_modes
from .usb import Cam, GH7_SERVICE_PID, LumixUSB, PANASONIC_VID, USBError, is_usb_fd


def detect_installed_state(cam):
    """Return strict stabilization hook status: stock | installed | partial."""
    return stabilization.detect_installed_state(cam)


def probe_usb_and_stab_status(usb_fd=None):
    """Return (connected: bool, message: str, stab_badge: str | None)."""
    try:
        with LumixUSB(vid=PANASONIC_VID, pid=GH7_SERVICE_PID, fd=usb_fd) as link:
            msg = (
                f"Termux USB fd={usb_fd} ready"
                if usb_fd is not None
                else f"GH7 Service Mode ({PANASONIC_VID:04X}:{GH7_SERVICE_PID:04X}) connected"
            )
            try:
                cam = Cam(link, replug_prompt=False)
                cam.verify_target()
                st = detect_installed_state(cam)
                state = st["state"]
                if state == "installed":
                    badge = f"[STAB ACTIVE: {st['stab_mode']}]"
                elif state == "partial":
                    badge = "[PARTIAL — REVERT RECOMMENDED]"
                else:
                    badge = "[STOCK]"
                return True, msg, badge
            except Exception:
                return True, msg, None
    except SystemExit as e:
        return False, str(e), None
    except USBError:
        return False, f"Camera not detected ({PANASONIC_VID:04X}:{GH7_SERVICE_PID:04X} not found)", None


def check_usb_status(usb_fd=None):
    """Return (connected: bool, message: str) without keeping the device open."""
    if usb_fd is not None:
        return True, f"Termux USB fd={usb_fd} ready"
    try:
        with LumixUSB(vid=PANASONIC_VID, pid=GH7_SERVICE_PID) as _:
            return True, f"GH7 Service Mode ({PANASONIC_VID:04X}:{GH7_SERVICE_PID:04X}) connected"
    except SystemExit as e:
        return False, str(e)
    except USBError:
        return False, f"Camera not detected ({PANASONIC_VID:04X}:{GH7_SERVICE_PID:04X} not found)"


def build_features(no_fast=False):
    feats = [
        {
            "id": "stabilization",
            "section": "STABILIZATION",
            "title": "MFT Sync IS & Body IBIS (Olympus / OM System Lenses)",
            "desc": "Live lens IS probe + 15B/17B 0x6009 Sync IS + extended IBIS curve + 0% ratio floor",
            "details": (
                "MFT Sync IS & Body IBIS Interoperability (22 atomic hooks / 23 PATCH_TABLE slots, lens-agnostic):\n"
                "  - Queries mounted Sync IS lenses live via 0xC1 0x02 0x01 0x1A (per-zoom OIS stroke table,\n"
                "    d2 divisor, capability flags) and 0xC1 0x02 0x02 0x02 (Gen 1 15B 0x0D vs Gen 2+ 17B 0x1D).\n"
                "  - Computes focal-length-interpolated HPF & d2-scaled integrators, Movie pan/S1 fix,\n"
                "    mount-bound 3B Park, and continuous 0% Dual IS ratio floor.\n"
                "  - Applies extended body IBIS stroke curve (up to 12184 um Stills / 11834 um Movie) for\n"
                "    OM Sync IS & OM non-OIS lenses, plus sensor-fusion drift cancellation.\n"
                "  - Uncheck & Apply (or choose Revert Stabilization) to Park and cleanly restore stock."
            ),
            "indent": 0,
            "enabled": True,
        },
        {
            "id": "all_af",
            "section": "AUTOFOCUS",
            "title": "All Autofocus Mods (Critically Damped Default)",
            "desc": "Select / deselect default non-Panasonic AF & Video AF mods below",
            "details": (
                "All Autofocus Mods (10 default atomic hooks; +11 --vcm2x, +10 Aggressive AF):\n"
                "  Decoupled from Stabilization — installs and reverts ONLY AF hooks."
            ),
            "is_group": True,
            "indent": 0,
            "enabled": True,
        },
        {
            "id": "af",
            "section": "AUTOFOCUS",
            "title": "Non-Panasonic AF / PDAF / Damping (Anti-Hunt)",
            "desc": "Mid-flight PDAF + CAVE_AF_DAMP (w6=70, 2.6x faster, 0% OS) + Sigma >60fps",
            "details": (
                "Non-Panasonic AF / PDAF / Damping (9 hooks, Critically Damped Default):\n"
                "  - Disables the 14-lens Olympus PRO start-stop busy-wait so PDAF can re-target mid-flight.\n"
                "  - Adds CAVE_AF_DAMP (w6=70 -> 28% per-frame gain at 60fps vs 6.4% stock) for non-Pana\n"
                "    lenses in Movie AF, achieving ~2.6x faster lock (450ms vs 1168ms) with 0.0% overshoot.\n"
                "  - Keeps stock 1x lens max speed (11-hook VCM2x is opt-in via --vcm2x CLI).\n"
                "  - Enables Mode 2 PDAF on 25mm f/1.2 PRO, AF-C fast-track (Sigma + 7-14 PRO / 14-42 EZ),\n"
                "    step-clamp relaxation (7-14 PRO / 14-42 EZ), and >60fps AF for Sigma lenses."
            ),
            "parent": "all_af",
            "indent": 2,
            "enabled": True,
        },
        {
            "id": "af_video",
            "section": "AUTOFOCUS",
            "title": "Non-Panasonic Video AF Speed (CAVE_VIDEO_SPD)",
            "desc": "0=uncapped pass-through (40-150 PRO) + lifts capped lenses to 37.5%",
            "details": (
                "Non-Panasonic Video AF Speed (1 hook + CAVE_VIDEO_SPD):\n"
                "  - Checked: passes through 0=uncapped stock lenses (such as 40-150mm f/2.8 PRO)\n"
                "    without throttling, while lifting non-zero stock video caps (e.g. 4.5%) to a\n"
                "    smooth 37.5% of 1x base stills max VCM speed. Leaves Panasonic lenses untouched.\n"
                "  - Unchecked: keeps stock Movie AF VCM limits."
            ),
            "parent": "all_af",
            "indent": 2,
            "enabled": True,
        },
        {
            "id": "af_aggressive",
            "section": "AUTOFOCUS",
            "title": "Aggressive AF Overrides (Raw Mode 2 + DFD Scan)",
            "desc": "OFF recommended — raw Mode 2, PredJump + 7 CDAF/DFD peak-overshoot hooks",
            "details": (
                "Aggressive AF Overrides (10 hooks, OFF by default):\n"
                "  - Enables un-damped Mode 2 (0x11D9D25E8), Mode 3->2 force, PredJump\n"
                "    (0x11D9DA468), plus 7 CDAF/DFD peak-overshoot scan hooks (Step2x, PeakAF,\n"
                "    Cont 1/2/3, and 0x11D9DBB54 State 0x0C override).\n"
                "  - Can cause overshoot and telephoto blur/unblur hunting (e.g. 40-150 f/2.8, 300 f/4)."
            ),
            "indent": 2,
            "enabled": False,
        },
        {
            "id": "all_video",
            "section": "RECORDING RESOLUTIONS",
            "title": "All Video Modes (5.1K + 5.4K + Standalone Open Gate)",
            "desc": "Select / deselect all 15 standalone MOV recording entries below",
            "details": (
                "All Video Modes (15 Standalone Entries, Opt-In):\n"
                "  Adds standalone 10-bit 4:2:0 LongGOP HEVC entries at the top of MOV Rec Quality\n"
                "  without overwriting stock 5.7K or 5.8K 29.97p modes. Survives warm reboot.\n"
                "  Known issue: stock 5.7K 60p may fail to stop recording when all 15 modes are\n"
                "  installed together (pulling the battery restores stock FW 1.8 cleanly)."
            ),
            "is_group": True,
            "indent": 0,
            "enabled": False,
        },
    ]

    group_info = {
        "5k1": ("5088x3392 3:2", "Standalone QID"),
        "5k4": ("5376x3024 16:9", "Standalone QID"),
        "og":  ("Open Gate 4:3", "Standalone QID, keeps stock 5.8K 29.97p intact"),
    }
    for m in video_modes.MODE_SPECS:
        res_desc, slot_note = group_info[m["group"]]
        drv_note = " (extends sensor drv 9)" if m["needs_drv9"] else ""
        feats.append({
            "id": f"vmode:{m['key']}",
            "mode_key": m["key"],
            "section": "RECORDING RESOLUTIONS",
            "title": f"{m['label']}  [{m['freq_name']}]",
            "desc": f"{res_desc}, {slot_note}{drv_note}",
            "details": (
                f"{m['label']} ({res_desc}):\n"
                f"  - System frequency: {m['freq_name']}\n"
                f"  - Standalone slot QID: 0x{m['qid']:04x} ({slot_note}{drv_note})\n"
                "  - Appears in MOV -> Rec Quality as a standalone recording entry."
            ),
            "parent": "all_video",
            "indent": 2,
            "compact": True,
            "enabled": False,
        })

    feats += [
        {
            "id": "fast_mode",
            "section": "OPTIONS",
            "title": "OP 0x5C 1 KiB USB Bulk-DMA Accelerator",
            "desc": "Fast bulk read/write transfer (cleanly restores stock OP 0x5C on exit)",
            "details": (
                "OP 0x5C 1 KiB USB Bulk-DMA Accelerator:\n"
                "  - Installs a temporary 112B ARM64 helper at 0x11DC69E00 for 1 KiB reads & writes.\n"
                "  - Cuts full patch transfer from minutes down to ~1-2 seconds.\n"
                "  - Automatically restores stock OP 0x5C handler & zeros 0x11DC69E00 before exit."
            ),
            "indent": 0,
            "enabled": not no_fast,
        },
        {
            "id": "verify",
            "section": "OPTIONS",
            "title": "Full Readback Verify",
            "desc": "Read back every written halfword after applying",
            "details": (
                "Full Readback Verify:\n"
                "  - Unchecked (default): trusts each write's checksummed status=0x00 ACK.\n"
                "  - Checked: reads back every written halfword after applying."
            ),
            "indent": 0,
            "enabled": False,
        },
        {
            "id": "custom_ai",
            "section": "EXPERIMENTAL",
            "title": "Custom Human AI AF (Options 3 & 4)  [EXPERIMENTAL]",
            "desc": "Eye/Face/Body & Eye/Face/Head via GH7_AI.NB on card root + 1.44MB RAM cache",
            "details": (
                "Custom Human AI AF (Options 3 & 4) [EXPERIMENTAL]:\n"
                "  - Adds Option 3 (Eye/Face/Body) and Option 4 (Eye/Face/Head) to AF Detection ->\n"
                "    Target Parts (Human) and the AF Mode Quick-Picker.\n"
                "  - Loads GH7_AI.NB from B:\\GH7_AI.NB (fallback A:\\GH7_AI.NB) once into RAM cache\n"
                "    with live [RAM OK] status text. Survives warm reboots until battery pull."
            ),
            "indent": 0,
            "enabled": False,
        },
    ]
    return feats


def toggle_feature(features, idx):
    feat = features[idx]
    if feat.get("is_group"):
        children = [f for f in features if f.get("parent") == feat["id"]]
        new_val = not all(c["enabled"] for c in children)
        feat["enabled"] = new_val
        for c in children:
            c["enabled"] = new_val
    else:
        feat["enabled"] = not feat["enabled"]
        parent_id = feat.get("parent")
        if parent_id:
            parent = next(f for f in features if f["id"] == parent_id)
            children = [f for f in features if f.get("parent") == parent_id]
            parent["enabled"] = all(c["enabled"] for c in children)


def checkbox_glyph(features, feat):
    if feat.get("is_group"):
        children = [f for f in features if f.get("parent") == feat["id"]]
        n_on = sum(1 for c in children if c["enabled"])
        if n_on == len(children):
            return "[x]"
        if n_on > 0:
            return "[-]"
        return "[ ]"
    return "[x]" if feat["enabled"] else "[ ]"


def show_feature_guide(feat=None):
    """Display contextual details for the highlighted item, or FEATURES.md."""
    print("\n" + "=" * 68)
    if feat is not None and feat.get("details"):
        print(feat["details"])
        print("\n(100% volatile DRAM only — battery pull restores stock FW 1.8)")
    else:
        guide_path = Path(__file__).resolve().parent.parent / "FEATURES.md"
        if guide_path.is_file():
            print(guide_path.read_text().strip())
        else:
            print(
                "GH7 Unlocker — Feature Guide (Volatile DRAM Only; battery pull restores stock)\n\n"
                "  - MFT Sync IS & Body IBIS: Live lens IS capability probe + 15B/17B 0x6009 Sync IS\n"
                "    + focal-length HPF/integrators + extended body IBIS curve + 0% ratio floor + Sensor Fusion.\n"
                "  - Non-Panasonic AF/PDAF: Mid-flight Retarget=0 + CAVE_AF_DAMP (w6=70) + Mode 2 PDAF + Sigma >60fps.\n"
                "  - Video AF Ceiling: Lift 4.5% Movie AF speed cap (37.5% base max; 0=uncapped pass-through).\n"
                "  - Video Modes: 15 standalone modes (5.1K 3:2, 5.4K 16:9, Open Gate 4:3)."
            )
    print("=" * 68)
    input("\nPress Enter to return to menu...")


def _apply_on_cam(cam, features):
    sel = {f["id"]: f["enabled"] for f in features}
    want_stab = bool(sel.get("stabilization"))

    af = bool(sel.get("af"))
    af_video = bool(sel.get("af_video"))
    af_aggressive = bool(sel.get("af_aggressive"))
    want_af = af or af_video or af_aggressive

    video_keys = [f["mode_key"] for f in features if f.get("mode_key") and f["enabled"]]
    want_custom_ai = bool(sel.get("custom_ai"))
    verify = bool(sel.get("verify"))

    stab_st = detect_installed_state(cam)
    state = stab_st["state"]
    need_stab_revert = (not want_stab) and (state == "installed")

    if not want_stab and state == "partial":
        print(
            "\n[WARN] [PARTIAL — REVERT RECOMMENDED] Partial stabilization hooks detected "
            f"({len(stab_st['mismatched'])} non-stock entries: {stab_st['mismatched'][:5]}).\n"
            "       Not treating partial state as cleanly installed — use 'Revert Stabilization to Stock'\n"
            "       or run `python3 -m gh7_unlocker.stabilization --revert` to restore stock cleanly."
        )
        if not want_af and not video_keys and not want_custom_ai:
            return 1

    if not want_stab and not need_stab_revert and not want_af and not video_keys and not want_custom_ai:
        print("\nNo mods selected (stabilization is already stock FW 1.8).")
        return 0

    rc = 0
    if want_stab:
        rc = stabilization.run_apply(
            cam,
            verify=verify,
            stab_mode="full",
            proto="auto",
            gen1_body_stroke="max",
            sensor_fusion=True,
        )
    elif need_stab_revert:
        print(f"\nStabilization deselected while {state} — parking lens and reverting to stock...")
        rc = stabilization.run_revert(cam, verify=verify)

    if rc == 0 and want_af:
        if want_stab or need_stab_revert:
            print()
        rc = af_mod.run_apply(
            cam,
            verify=verify,
            af=af,
            af_video=af_video,
            af_aggressive=af_aggressive,
        )
    if rc == 0 and video_keys:
        print()
        rc = video_modes.run_apply(
            cam,
            video_keys,
            verify=verify,
        )
    if rc == 0 and want_custom_ai:
        print()
        rc = custom_ai.run_apply(cam, verify=verify)
    return rc


def apply_selected(features, usb_fd=None, cam_override=None):
    sel = {f["id"]: f["enabled"] for f in features}
    use_fast = bool(sel.get("fast_mode", True))
    t_start = time.monotonic()

    if cam_override is not None:
        return _apply_on_cam(cam_override, features)

    with LumixUSB(fd=usb_fd) as link:
        cam = Cam(link)
        cam.verify_target()
        if not use_fast:
            cam.detect_wide(sorted({va & ~3 for va in stabilization.anchor_vas()})[:6])
        with cam.fast_mode(enabled=use_fast):
            rc = _apply_on_cam(cam, features)
        dt = time.monotonic() - t_start
        print(f"[Done in {dt:.2f}s | USB stats: {cam.stats}, wide={cam.wide}]")
        return rc


def revert_stabilization_action(features, usb_fd=None, cam_override=None):
    """Explicit full stabilization revert (also clears PARTIAL states)."""
    sel = {f["id"]: f["enabled"] for f in features}
    use_fast = bool(sel.get("fast_mode", True))
    verify = bool(sel.get("verify"))
    if cam_override is not None:
        return stabilization.run_revert(cam_override, verify=verify)
    with LumixUSB(fd=usb_fd) as link:
        cam = Cam(link)
        cam.verify_target()
        if not use_fast:
            cam.detect_wide(sorted({va & ~3 for va in stabilization.anchor_vas()})[:6])
        with cam.fast_mode(enabled=use_fast):
            return stabilization.run_revert(cam, verify=verify)


def run_tui(stdscr, features, usb_fd=None):
    curses.curs_set(0)
    curses.use_default_colors()
    if curses.has_colors():
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_GREEN, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_GREEN)
        curses.init_pair(6, curses.COLOR_WHITE, -1)

    actions = [
        ("apply", ">>> Apply Selected Patches <<<"),
        ("revert_stab", "Revert Stabilization to Stock FW 1.8"),
        ("guide", "View Feature Guide (What each patch does)"),
        ("refresh", "Refresh USB & Hook Status"),
        ("quit", "Quit"),
    ]
    total_rows = len(features) + len(actions)
    cursor = 0
    scroll = 0
    connected, status_msg, stab_badge = probe_usb_and_stab_status(usb_fd)

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        def safe_add(y, x, text, attr=0):
            if 0 <= y < h and 0 <= x < w:
                try:
                    stdscr.addnstr(y, x, text, max(0, w - x - 1), attr)
                except curses.error:
                    pass

        safe_add(0, 1, "LUMIX DC-GH7 (FW 1.8) — PATCHER", curses.color_pair(1) | curses.A_BOLD)
        safe_add(1, 1, "=" * min(70, max(10, w - 2)), curses.color_pair(1))
        c_attr = (curses.color_pair(2) if connected else curses.color_pair(3)) | curses.A_BOLD
        badge_txt = f"  {stab_badge}" if stab_badge else ""
        safe_add(2, 1, f"USB Status: {status_msg}{badge_txt}", c_attr)
        safe_add(3, 1, "Controls: [Up/Down] Move  [Space] Toggle  [Enter/p] Apply  [?] Explain  [q] Quit", curses.color_pair(6))

        vlines = []
        row_bounds = {}
        last_sec = None
        for idx, feat in enumerate(features):
            if feat["section"] != last_sec:
                if last_sec is not None:
                    vlines.append((None, 0, "", 0))
                last_sec = feat["section"]
                vlines.append((None, 2, last_sec, curses.color_pair(1) | curses.A_BOLD))
            ind = feat.get("indent", 0)
            chk = checkbox_glyph(features, feat)
            line = f" {chk} {feat['title']}"
            if idx == cursor:
                attr = curses.color_pair(4) | curses.A_BOLD
            elif chk != "[ ]":
                attr = curses.color_pair(2) | curses.A_BOLD
            else:
                attr = curses.color_pair(6)
            start_l = len(vlines)
            vlines.append((idx, 3 + ind, line.ljust(min(56, max(20, w - 6 - ind))), attr))
            if not feat.get("compact"):
                vlines.append((None, 8 + ind, feat["desc"], curses.color_pair(6)))
            row_bounds[idx] = (start_l, len(vlines) - 1)

        vlines.append((None, 0, "", 0))
        vlines.append((None, 2, "ACTIONS", curses.color_pair(1) | curses.A_BOLD))
        for a_idx, (aid, label) in enumerate(actions):
            row = len(features) + a_idx
            if row == cursor:
                attr = (curses.color_pair(5) if aid == "apply" else curses.color_pair(4)) | curses.A_BOLD
            elif aid == "apply":
                attr = curses.color_pair(2) | curses.A_BOLD
            else:
                attr = curses.color_pair(6)
            start_l = len(vlines)
            vlines.append((row, 3, f" {label} ", attr))
            row_bounds[row] = (start_l, start_l)

        body_top = 5
        body_h = max(3, h - body_top - 2)
        c_start, c_end = row_bounds[cursor]
        if c_start < scroll:
            scroll = max(0, c_start - 1)
        elif c_end >= scroll + body_h:
            scroll = c_end - body_h + 1

        for vy in range(body_h):
            li = scroll + vy
            if li >= len(vlines):
                break
            _, x, text, attr = vlines[li]
            safe_add(body_top + vy, x, text, attr)

        if cursor < len(features):
            safe_add(h - 1, 1, f"Info: {features[cursor]['desc']}", curses.color_pair(1))

        stdscr.refresh()
        ch = stdscr.getch()

        if ch in (ord("q"), ord("Q"), 27):
            return
        elif ch in (curses.KEY_UP, ord("k")):
            cursor = (cursor - 1) % total_rows
        elif ch in (curses.KEY_DOWN, ord("j")):
            cursor = (cursor + 1) % total_rows
        elif ch == ord(" "):
            if cursor < len(features):
                toggle_feature(features, cursor)
        elif ch in (ord("?"), ord("i"), ord("I")):
            curses.def_prog_mode()
            curses.endwin()
            feat = features[cursor] if (ch == ord("?") and cursor < len(features)) else None
            show_feature_guide(feat)
            curses.reset_prog_mode()
        elif ch in (ord("p"), ord("P"), 10, 13, curses.KEY_ENTER):
            if cursor < len(features) and ch in (10, 13, curses.KEY_ENTER):
                toggle_feature(features, cursor)
                continue

            act = "apply" if ch in (ord("p"), ord("P")) else actions[cursor - len(features)][0]
            if act == "quit":
                return
            if act == "guide":
                curses.def_prog_mode()
                curses.endwin()
                show_feature_guide()
                curses.reset_prog_mode()
                continue
            if act == "refresh":
                connected, status_msg, stab_badge = probe_usb_and_stab_status(usb_fd)
                continue
            if act == "revert_stab":
                curses.def_prog_mode()
                curses.endwin()
                try:
                    revert_stabilization_action(features, usb_fd=usb_fd)
                except Exception as e:
                    print(f"\nERROR: {e}", file=sys.stderr)
                input("\nPress Enter to return to menu...")
                curses.reset_prog_mode()
                connected, status_msg, stab_badge = probe_usb_and_stab_status(usb_fd)
                continue
            if act == "apply":
                curses.def_prog_mode()
                curses.endwin()
                try:
                    apply_selected(features, usb_fd=usb_fd)
                except Exception as e:
                    print(f"\nERROR: {e}", file=sys.stderr)
                input("\nPress Enter to return to menu...")
                curses.reset_prog_mode()
                connected, status_msg, stab_badge = probe_usb_and_stab_status(usb_fd)


def run_fallback_menu(features, usb_fd=None):
    """Simple numbered menu when curses/TTY is unavailable."""
    while True:
        connected, status_msg, stab_badge = probe_usb_and_stab_status(usb_fd)
        print("\n=== LUMIX DC-GH7 (FW 1.8) — PATCHER ===")
        badge_txt = f"  {stab_badge}" if stab_badge else ""
        print(f"USB Status: {status_msg}{badge_txt}\n")
        for i, feat in enumerate(features, 1):
            ind = " " * feat.get("indent", 0)
            chk = checkbox_glyph(features, feat)
            print(f"  [{i:2d}] {ind}{chk} {feat['title']}")
        print("\n  [a] Apply Selected Patches")
        print("  [r] Revert Stabilization to Stock FW 1.8")
        print("  [?] View Feature Guide")
        print("  [q] Quit")
        choice = input("\nSelect option: ").strip().lower()
        if choice == "q":
            return
        if choice in ("?", "i"):
            show_feature_guide()
            continue
        if choice == "r":
            revert_stabilization_action(features, usb_fd=usb_fd)
            continue
        if choice == "a":
            apply_selected(features, usb_fd=usb_fd)
            return
        if choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(features):
                toggle_feature(features, idx)


def main():
    ap = argparse.ArgumentParser(description="Lumix DC-GH7 (FW 1.8) Interactive Patcher")
    ap.add_argument("--no-fast", action="store_true", help="Disable 1 KiB OP 0x5C USB bulk-DMA accelerator")
    ap.add_argument("--fd", type=int, default=None, help="USB file descriptor (Termux termux-usb)")
    ap.add_argument("termux_fd", nargs="?", type=int, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()

    usb_fd = args.fd
    if usb_fd is None and args.termux_fd is not None and is_usb_fd(args.termux_fd):
        usb_fd = args.termux_fd

    features = build_features(no_fast=args.no_fast)
    if curses is not None and sys.stdin.isatty() and sys.stdout.isatty():
        try:
            curses.wrapper(run_tui, features, usb_fd)
            return
        except curses.error:
            pass
    run_fallback_menu(features, usb_fd)


if __name__ == "__main__":
    main()
