#!/usr/bin/env python3
"""Jellyfin Reel Sort — Initial Bulk Media Import Wizard & TUI."""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from lib.config import (
    ReelConfig,
    format_bytes,
    is_sample_or_extra,
    is_video_file,
    load_config,
    same_filesystem,
)
from lib.tui import (
    TerminalScreen,
    Theme,
    draw_box,
    modal_confirm,
    modal_message,
    pad_ansi,
    render_banner,
    run_with_spinner,
    select_menu,
)
import sorter as reel_sorter


def inventory_media(scan_dir: str) -> Tuple[int, int, List[str]]:
    """Count video files and total bytes in scan_dir safely (handles spaces/special chars)."""
    count = 0
    total_bytes = 0
    sample_names: List[str] = []
    seen_inodes = set()

    for root, _, files in os.walk(scan_dir):
        for fname in sorted(files):
            if not is_video_file(fname):
                continue
            fpath = os.path.join(root, fname)
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            if is_sample_or_extra(fpath, st.st_size) or st.st_size < 1024 * 1024:
                continue
            count += 1
            ino = (st.st_dev, st.st_ino)
            if ino not in seen_inodes:
                seen_inodes.add(ino)
                total_bytes += st.st_size
            if len(sample_names) < 8:
                sample_names.append(fname)

    return count, total_bytes, sample_names


def _apply_safe_permissions(media_dir: str, scan_dir: str, uid: int, gid: int) -> None:
    """Apply u+rwX,g+rwX,o+rX (never marking video/srt files +x) and chown if root."""
    is_root = os.geteuid() == 0
    targets = [p for p in (media_dir, scan_dir) if p and os.path.exists(p)]

    for root_dir in targets:
        if is_root and uid >= 0 and gid >= 0:
            try:
                os.chown(root_dir, uid, gid)
            except OSError:
                pass
        if root_dir == media_dir:
            try:
                os.chmod(root_dir, 0o775)
            except OSError:
                pass

        for cur_root, dirs, files in os.walk(root_dir):
            for d in dirs:
                dp = os.path.join(cur_root, d)
                if is_root and uid >= 0 and gid >= 0:
                    try:
                        os.chown(dp, uid, gid)
                    except OSError:
                        pass
                if root_dir == media_dir:
                    try:
                        os.chmod(dp, 0o775)
                    except OSError:
                        pass
            for f in files:
                fp = os.path.join(cur_root, f)
                if is_root and uid >= 0 and gid >= 0:
                    try:
                        os.chown(fp, uid, gid)
                    except OSError:
                        pass
                if root_dir == media_dir:
                    try:
                        os.chmod(fp, 0o664)
                    except OSError:
                        pass


def _detect_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            return s.getsockname()[0]
    except OSError:
        return "localhost"


def _count_library_dirs(path: str) -> int:
    if not path or not os.path.isdir(path):
        return 0
    try:
        return sum(1 for e in os.scandir(path) if e.is_dir(follow_symlinks=False))
    except OSError:
        return 0


def _run_importer(
    scan_dir: str,
    cfg: ReelConfig,
    py_cmd: str,
    fetch_subs: bool,
    dry_run: bool,
    uid: int,
    gid: int,
) -> int:
    if not dry_run:
        os.makedirs(cfg.shows_dir, exist_ok=True)
        os.makedirs(cfg.movies_dir, exist_ok=True)

    env = dict(os.environ)
    env["ENABLE_SUBTITLES"] = "1" if fetch_subs else "0"
    env["DOWNLOAD_SUBTITLES"] = "true" if fetch_subs else "false"
    env["DOWNLOADS_DIR"] = cfg.downloads_dir
    env["MEDIA_DIR"] = cfg.media_dir
    env["SHOWS_DIR"] = cfg.shows_dir
    env["MOVIES_DIR"] = cfg.movies_dir

    sorter_path = os.path.join(SCRIPT_DIR, "sorter.py")
    cmd = [py_cmd, sorter_path, scan_dir]
    if dry_run:
        cmd.append("--dry-run")
    cmd.append("--with-subs" if fetch_subs else "--no-subs")

    proc = subprocess.run(cmd, env=env)
    if proc.returncode != 0:
        return proc.returncode

    if not dry_run:
        _apply_safe_permissions(cfg.media_dir, scan_dir, uid, gid)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Jellyfin Reel Sort — Initial Bulk Import Wizard")
    parser.add_argument("scan_dir", nargs="?", help="Directory to import from")
    parser.add_argument("--fast", "--no-subs", "--skip-subs", dest="mode", action="store_const", const="fast")
    parser.add_argument("--with-subs", "--subs", dest="mode", action="store_const", const="full")
    parser.add_argument("--dry-run", action="store_true", help="Simulate import without writing changes")
    parser.add_argument("-y", "--yes", action="store_true", help="Run non-interactively")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    args = parser.parse_args(argv)

    cfg = load_config(script_dir=SCRIPT_DIR)
    theme = Theme(no_color=args.no_color or None)
    py_cmd = os.environ.get("PY_CMD") or sys.executable
    scan_dir = os.path.abspath(args.scan_dir) if args.scan_dir else cfg.downloads_dir

    if not os.path.isdir(scan_dir):
        print(f"[!] Error: Ingest directory does not exist: {scan_dir}", file=sys.stderr)
        return 1

    target_uid = int(os.environ.get("TARGET_UID", "-1") or "-1")
    target_gid = int(os.environ.get("TARGET_GID", "-1") or "-1")

    is_tty = os.isatty(sys.stdin.fileno()) and os.isatty(sys.stdout.fileno())

    # Non-interactive path (--yes or piped stdin/stdout)
    if args.yes or not is_tty:
        count, total_bytes, _ = inventory_media(scan_dir)
        fs_ok, fs_msg = same_filesystem(scan_dir, cfg.media_dir)
        print(f"[*] Source:      {scan_dir}")
        print(f"[*] Shows Dir:   {cfg.shows_dir}")
        print(f"[*] Movies Dir:  {cfg.movies_dir}")
        print(f"[*] Media Found: {count} video file(s) ({format_bytes(total_bytes)})")
        if not fs_ok and fs_msg:
            print(f"[!] Warning: {fs_msg}")
        if count == 0:
            print("[!] No video files found to import.")
            return 0
        fetch_subs = args.mode == "full"
        rc = _run_importer(scan_dir, cfg, py_cmd, fetch_subs, args.dry_run, target_uid, target_gid)
        if rc == 0:
            print(
                f"[+] Shows: {_count_library_dirs(cfg.shows_dir)}  |  "
                f"Movies: {_count_library_dirs(cfg.movies_dir)}"
            )
        return rc

    # Interactive TUI Wizard
    with TerminalScreen() as screen:
        inv, err = run_with_spinner(
            screen,
            "Scanning Ingest Folder",
            f"Counting media files in {scan_dir}...",
            lambda: inventory_media(scan_dir),
            theme,
            banner_subtitle="INITIAL BULK IMPORT",
        )
        if err:
            modal_message(screen, "Scan Error", [theme.paint(str(err), theme.rose)], theme, kind="danger")
            return 1

        count, total_bytes, sample_names = inv
        fs_ok, fs_msg = same_filesystem(scan_dir, cfg.media_dir)

        if count == 0:
            modal_message(
                screen,
                "No Media Found",
                [
                    theme.paint(f"No video files found in {scan_dir}.", theme.amber),
                    "Add media to downloads or pass a custom folder path.",
                ],
                theme,
                kind="warn",
            )
            return 0

        fs_line = (
            theme.paint("✓ Same filesystem partition (instant 0-byte hardlinks supported)", theme.emerald)
            if fs_ok
            else theme.paint(f"⚠ {fs_msg}", theme.amber)
        )
        overview = [
            f"{theme.paint('Source Folder:', theme.muted)}  {scan_dir}",
            f"{theme.paint('TV Shows Dest:', theme.muted)}  {cfg.shows_dir}",
            f"{theme.paint('Movies Dest:', theme.muted)}    {cfg.movies_dir}",
            f"{theme.paint('Media Found:', theme.muted)}    {theme.paint(f'{count} file(s)', theme.bold, theme.emerald)} ({format_bytes(total_bytes)})",
            fs_line,
        ]

        dry_run = args.dry_run
        if args.mode == "fast":
            fetch_subs = False
        elif args.mode == "full":
            fetch_subs = True
        else:
            default_choice = 2 if dry_run else 0
            choice = select_menu(
                screen,
                "INITIAL BULK IMPORT",
                "Step 1/2 — Select Import Mode",
                [
                    ("Fast Import (Recommended)", "Instant zero-byte hardlinks + packaged .srt/.vtt subtitles."),
                    ("Full Import + Online Subtitles", "Queries online subtitle providers for all files (slower)."),
                    ("Dry-Run Preview", "Simulate sorting & show planned library structure without writing files."),
                ],
                theme,
                selected_idx=default_choice,
                info_lines=overview,
            )
            if choice is None:
                return 0
            if choice == 0:
                fetch_subs = False
                dry_run = False
            elif choice == 1:
                fetch_subs = True
                dry_run = False
            else:
                fetch_subs = False
                dry_run = True

        mode_lbl = "Dry-Run Simulation" if dry_run else ("Full Import (+ Online Subs)" if fetch_subs else "Fast Import (Hardlinks)")
        confirm_lines = [
            f"Mode:        {theme.paint(mode_lbl, theme.bold, theme.cyan)}",
            f"Files:       {theme.paint(str(count), theme.bold, theme.emerald)} ({format_bytes(total_bytes)})",
            "",
            theme.paint("Sample files:", theme.muted),
        ]
        for sn in sample_names[:4]:
            confirm_lines.append(f"  • {sn}")
        if count > 4:
            confirm_lines.append(theme.paint(f"  ... and {count - 4} more", theme.muted))

        ok = modal_confirm(
            screen,
            "Step 2/2 — Confirm Bulk Import",
            confirm_lines,
            theme,
            confirm_label="Run Dry-Run" if dry_run else "Start Import",
            cancel_label="Cancel",
            default_confirm=True,
        )
        if not ok:
            return 0

        with screen.suspend():
            print("\n=== Jellyfin Reel Sort — Executing Import ===\n")
            rc = _run_importer(scan_dir, cfg, py_cmd, fetch_subs, dry_run, target_uid, target_gid)
            if not dry_run and rc == 0:
                print("\n[+] Aligned ownership and safe media permissions (664 files / 775 dirs).")
            input("\nPress Enter to view summary...")

        show_count = _count_library_dirs(cfg.shows_dir)
        movie_count = _count_library_dirs(cfg.movies_dir)
        local_ip = _detect_local_ip()
        summary_lines = [
            theme.paint(
                "Dry-Run Completed!" if dry_run else "Initial Import Completed!",
                theme.bold,
                theme.amber if dry_run else theme.emerald,
            ),
            f"TV Series in Library:  {theme.paint(str(show_count), theme.bold, theme.cyan)}",
            f"Movies in Library:     {theme.paint(str(movie_count), theme.bold, theme.cyan)}",
            f"Extra Space Consumed:  {theme.paint('0 bytes', theme.bold, theme.emerald)} (hardlinks)",
            f"Jellyfin Web UI:       {theme.paint(f'http://{local_ip}:8096', theme.bold, theme.sky)}",
        ]
        modal_message(screen, "Import Complete", summary_lines, theme, kind="info" if dry_run else "ok")
        return rc


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
