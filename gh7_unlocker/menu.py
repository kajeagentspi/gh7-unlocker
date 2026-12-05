#!/usr/bin/env python3
"""
Interactive Terminal TUI for Lumix DC-GH7 (FW 1.8) Unlocker.

Works on macOS, Linux/Ubuntu, and Android Termux (`termux-usb -r -e`).
Runs selected modules over ONE persistent libusb handle.
"""

import argparse
import curses
from pathlib import Path
import sys

from . import custom_ai, perfect_lenses, video_modes
from .usb import Cam, GH7_SERVICE_PID, LumixUSB, PANASONIC_VID, USBError, is_usb_fd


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


def build_features():
    feats = [
        {
            "id": "all_lenses",
            "section": "PERFECT LENSES",
            "title": "All Lens Mods",
            "desc": "Select / deselect all lens, stabilization, and AF mods below",
            "details": (
                "All Lens Mods (48 atomic hooks total):\n"
                "  Installs all 4 Perfect Lenses modules together in one tear-free ARM64 EL1 pass\n"
                "  into volatile DRAM. Power-cycling / pulling the battery restores stock FW 1.8."
            ),
            "is_group": True,
            "indent": 0,
            "enabled": True,
        },
        {
            "id": "sync_is",
            "section": "PERFECT LENSES",
            "title": "OM System / Olympus Sync IS",
            "desc": "Auto Sync IS + dynamic OIS stroke + 5-axis Dual IS + DUAL2 icon",
            "details": (
                "OM System / Olympus Sync IS (16 hooks):\n"
                "  - Auto-detects Sync IS lenses, runs the 0x6009 / cmd#0x3b handshake, computes dynamic\n"
                "    OIS stroke from focal length, enables 5-axis IBIS + OIS + Live View Dual IS mode 6,\n"
                "    shows the DUAL2 EVF/LCD icon, and cleans up cleanly on lens hot-swap."
            ),
            "parent": "all_lenses",
            "indent": 2,
            "enabled": True,
        },
        {
            "id": "af",
            "section": "PERFECT LENSES",
            "title": "Non-Panasonic AF / VCM / PDAF",
            "desc": "40-150 PRO 2x VCM + mid-flight PDAF + Mode 2 + Sigma >60fps",
            "details": (
                "Non-Panasonic AF / VCM / PDAF (29 hooks):\n"
                "  - Disables the 14-lens Olympus PRO start-stop busy-wait so PDAF can re-target mid-flight.\n"
                "  - Doubles (2.00x) dual-VCM focus speed on the Olympus 40-150mm f/2.8 PRO (bare + TCs).\n"
                "  - Unlocks full 5-step PDAF scan, predictive jump, Mode 2 PDAF (incl. 25mm f/1.2 PRO),\n"
                "    and the direct 12ms PDAF latency path.\n"
                "  - Unlocks AF-C fast-track, removes step clamps (7-14 PRO / 14-42 EZ), and enables\n"
                "    >60fps AF for Sigma lenses."
            ),
            "parent": "all_lenses",
            "indent": 2,
            "enabled": True,
        },
        {
            "id": "ibis",
            "section": "PERFECT LENSES",
            "title": "Non-Panasonic IBIS (1400um + Curve)",
            "desc": "Unlock 1400um slow-shutter IBIS + 70-150mm curve on non-Pana lenses",
            "details": (
                "Non-Panasonic IBIS (2 hooks):\n"
                "  - Stock GH7 gates out the slow-shutter IBIS stroke booster (600 -> 1400um) whenever\n"
                "    maker_id != Panasonic, and forces Olympus (maker_id == 0) onto a 500-700mm fallback curve.\n"
                "  - NOPs both gates so non-Panasonic / non-OIS lenses get full 1400um IBIS travel\n"
                "    and the proper 70-150mm / live ratio curve."
            ),
            "parent": "all_lenses",
            "indent": 2,
            "enabled": True,
        },
        {
            "id": "af_video",
            "section": "PERFECT LENSES",
            "title": "Non-Panasonic Video AF Speed Unlock",
            "desc": "Lift 4.5% Movie AF VCM ceiling (uncheck for quieter stock cap)",
            "details": (
                "Non-Panasonic Video AF Speed Unlock (1 hook):\n"
                "  - In Movie AF, GH7 caps non-Panasonic VCM speed via cap[3] & 0x3F (only 4.5% on 40-150 PRO).\n"
                "  - Checked: bypasses that ceiling for full-speed Movie AF (Movie AF Speed -5..+3 still damps).\n"
                "  - Unchecked: keeps the stock 4.5% cap if full-speed VCM noise is audible on mic."
            ),
            "parent": "all_lenses",
            "indent": 2,
            "enabled": True,
        },
        {
            "id": "all_video",
            "section": "RECORDING RESOLUTIONS",
            "title": "All Video Modes",
            "desc": "Select / deselect all 5.1K 3:2 & 5.4K 16:9 frame rates below",
            "details": (
                "All Video Modes:\n"
                "  Adds standalone 10-bit 4:2:0 LongGOP HEVC entries at the top of MOV Rec Quality\n"
                "  without overwriting stock 5.7K or 5.8K modes. Survives warm reboot until battery pull."
            ),
            "is_group": True,
            "indent": 0,
            "enabled": False,
        },
    ]

    for m in video_modes.MODE_SPECS:
        is_5k1 = m["group"] == "5k1"
        res_desc = "5088x3392 3:2" if is_5k1 else "5376x3024 Native 16:9"
        drv_note = " (extends sensor drive 9)" if m["needs_drv9"] else " (zero sensor mod)"
        feats.append({
            "id": f"vmode:{m['key']}",
            "mode_key": m["key"],
            "section": "RECORDING RESOLUTIONS",
            "title": f"{m['label']}  [{m['freq_name']}]",
            "desc": f"{res_desc}, 10-bit HEVC{drv_note}",
            "details": (
                f"{m['label']} ({res_desc}):\n"
                f"  - System frequency: {m['freq_name']}\n"
                f"  - Slot QID: 0x{m['qid']:04x}{drv_note}\n"
                "  - Appears at the top of MOV -> Rec Quality when camera matches its frequency."
            ),
            "parent": "all_video",
            "indent": 2,
            "compact": True,
            "enabled": m["key"] in ("5k1-59p", "5k4-59p"),
        })

    feats += [
        {
            "id": "custom_ai",
            "section": "SUPER EXPERIMENTAL",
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
        {
            "id": "og_3k3_60p",
            "section": "SUPER EXPERIMENTAL",
            "title": "3.3K 4:3 Open Gate 59.94p  [EXPERIMENTAL]",
            "desc": "3328x2496 zero-crop oversampled (replaces 5.8K 29.97p; has split-line bug)",
            "details": (
                "3.3K 4:3 Open Gate 59.94p [SUPER EXPERIMENTAL]:\n"
                "  - 100% uncropped full 4:3 sensor (5760x4320) downscaled to 3328x2496 @ 59.94p.\n"
                "  - KNOWN BUG: Currently shows a split line in recorded video.\n"
                "  - Uses the native FULL 5.8K 4:3 29.97p menu slot (select 5.8K 4:3 29.97p to shoot)."
            ),
            "indent": 0,
            "enabled": False,
        },
        {
            "id": "verify",
            "section": "OPTIONS",
            "title": "Full Cold-Cave Readback Verify",
            "desc": "Read back every written halfword before trigger (~2x USB traffic)",
            "details": (
                "Full Cold-Cave Readback Verify:\n"
                "  - Unchecked (default): trusts each write's checksummed status=0x00 ACK.\n"
                "  - Checked: reads back every written halfword before flipping the trigger (~2x USB ops)."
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
                "  - OM Sync IS: Dual IS + dynamic OIS stroke + DUAL2 icon.\n"
                "  - Non-Panasonic AF/VCM/PDAF: 40-150 PRO 2x VCM + Mode 2 PDAF + Sigma >60fps.\n"
                "  - Non-Panasonic IBIS: 1400um slow-shutter stroke + 70-150mm curve.\n"
                "  - Video AF Ceiling: Lift 4.5% Movie AF speed cap.\n"
                "  - Video Modes: 5.1K 3:2 & 5.4K 16:9 Native (pick per frame rate)."
            )
    print("=" * 68)
    input("\nPress Enter to return to menu...")


def apply_selected(features, usb_fd=None):
    sel = {f["id"]: f["enabled"] for f in features}
    sync_is = bool(sel.get("sync_is"))
    af = bool(sel.get("af"))
    ibis = bool(sel.get("ibis"))
    af_video = bool(sel.get("af_video"))
    want_lenses = sync_is or af or ibis or af_video

    video_keys = {f["mode_key"] for f in features if f.get("mode_key") and f["enabled"]}
    include_3k3_og = bool(sel.get("og_3k3_60p"))
    want_custom_ai = bool(sel.get("custom_ai"))
    verify = bool(sel.get("verify"))

    if not want_lenses and not video_keys and not include_3k3_og and not want_custom_ai:
        print("\nNo mods selected! Toggle at least one mod with [Space] first.")
        return 1

    with LumixUSB(fd=usb_fd) as link:
        cam = Cam(link)
        cam.detect_wide(sorted({va & ~3 for va in perfect_lenses.anchor_vas()})[:6])
        rc = 0
        if want_lenses:
            rc = perfect_lenses.run_apply(
                cam,
                verify=verify,
                sync_is=sync_is,
                af=af,
                af_video=af_video,
                ibis=ibis,
            )
        if rc == 0 and (video_keys or include_3k3_og):
            print()
            rc = video_modes.run_apply(
                cam,
                video_keys,
                include_3k3_og=include_3k3_og,
                verify=verify,
            )
        if rc == 0 and want_custom_ai:
            print()
            rc = custom_ai.run_apply(cam, verify=verify)
        print(
            f"[USB stats: reads={cam.stats['reads']}, writes={cam.stats['writes']}, "
            f"retries={cam.stats['retries']}, wide={cam.wide}]"
        )
        return rc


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
        ("guide", "View Feature Guide (What each patch does)"),
        ("refresh", "Refresh USB Connection"),
        ("quit", "Quit"),
    ]
    total_rows = len(features) + len(actions)
    cursor = 0
    scroll = 0
    connected, status_msg = check_usb_status(usb_fd)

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
        safe_add(2, 1, f"USB Status: {status_msg}", c_attr)
        safe_add(3, 1, "Controls: [Up/Down] Move  [Space] Toggle  [Enter/p] Apply  [?] Explain  [q] Quit", curses.color_pair(6))

        # Build virtual lines for scrollable body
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
            vlines.append((idx, 3 + ind, line.ljust(min(52, max(20, w - 6 - ind))), attr))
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

        # Footer hint for highlighted item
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
                connected, status_msg = check_usb_status(usb_fd)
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
                connected, status_msg = check_usb_status(usb_fd)


def run_fallback_menu(features, usb_fd=None):
    """Simple numbered menu when curses/TTY is unavailable."""
    while True:
        connected, status_msg = check_usb_status(usb_fd)
        print("\n=== LUMIX DC-GH7 (FW 1.8) — PATCHER ===")
        print(f"USB Status: {status_msg}\n")
        for i, feat in enumerate(features, 1):
            ind = " " * feat.get("indent", 0)
            chk = checkbox_glyph(features, feat)
            print(f"  [{i:2d}] {ind}{chk} {feat['title']}")
        print("\n  [a] Apply Selected Patches")
        print("  [?] View Feature Guide")
        print("  [q] Quit")
        choice = input("\nSelect option: ").strip().lower()
        if choice == "q":
            return
        if choice in ("?", "i"):
            show_feature_guide()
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
    ap.add_argument("--fd", type=int, default=None, help="USB file descriptor (Termux termux-usb)")
    ap.add_argument("termux_fd", nargs="?", type=int, default=None, help=argparse.SUPPRESS)
    args = ap.parse_args()

    usb_fd = args.fd
    if usb_fd is None and args.termux_fd is not None and is_usb_fd(args.termux_fd):
        usb_fd = args.termux_fd

    features = build_features()
    if sys.stdin.isatty() and sys.stdout.isatty():
        try:
            curses.wrapper(run_tui, features, usb_fd)
            return
        except curses.error:
            pass
    run_fallback_menu(features, usb_fd)


if __name__ == "__main__":
    main()
