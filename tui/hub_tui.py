#!/usr/bin/env python3
"""Jellyfin Reel Sort — Unified Control Dashboard TUI."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from lib.config import (
    ReelConfig,
    check_jellyfin_status,
    format_bytes,
    get_disk_usage,
    load_config,
)
from lib.tui import (
    TerminalScreen,
    Theme,
    draw_box,
    hstack,
    modal_message,
    pad_ansi,
    render_banner,
    render_bar,
    render_footer,
    run_with_spinner,
    truncate_ansi,
)
from tui.delete_tui import scan_library


def _read_lock_status(lock_file: str) -> Tuple[bool, str]:
    if not lock_file or not os.path.isfile(lock_file):
        return False, ""
    try:
        content = open(lock_file, encoding="utf-8", errors="ignore").read().strip()
        if content.isdigit():
            pid = int(content)
            try:
                os.kill(pid, 0)
                return True, str(pid)
            except OSError:
                return False, ""
    except OSError:
        pass
    return False, ""


def _resolve_log_path(cfg: ReelConfig) -> str:
    if cfg.log_file and os.path.isfile(cfg.log_file):
        return cfg.log_file
    candidates: List[Optional[str]] = [cfg.log_file, "/var/log/jellyfin-reel-sort.log"]
    for env_home in (os.environ.get("TARGET_HOME"), os.environ.get("TARGET_REAL_HOME")):
        if env_home:
            candidates.append(os.path.join(env_home, ".local", "state", "jellyfin-reel-sort", "sync.log"))
            candidates.append(os.path.join(env_home, "Jellyfin", "sync.log"))
    candidates.extend(
        [
            os.path.expanduser("~/.local/state/jellyfin-reel-sort/sync.log"),
            os.path.expanduser("~/Jellyfin/sync.log"),
        ]
    )
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    default_home = os.environ.get("TARGET_HOME") or os.path.expanduser("~")
    return cfg.log_file or os.path.join(default_home, ".local", "state", "jellyfin-reel-sort", "sync.log")


def _view_log_modal(screen: TerminalScreen, log_path: str, theme: Theme) -> None:
    offset = 0
    follow_tail = True

    def _load_lines() -> List[str]:
        if not os.path.isfile(log_path):
            return [theme.paint(f"Log file does not exist yet: {log_path}", theme.muted)]
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                raw = f.read().splitlines()
            return raw[-500:] if len(raw) > 500 else raw
        except OSError as exc:
            return [theme.paint(f"Cannot read {log_path}: {exc}", theme.rose)]

    lines = _load_lines()
    while True:
        cols, rows = screen.size()
        banner = render_banner("SYNC LOG VIEWER", cols, rows, theme, compact=True)
        box_h = max(6, rows - len(banner) - 1)
        body_h = max(3, box_h - 2)
        max_off = max(0, len(lines) - body_h)
        if follow_tail:
            offset = max_off
        offset = max(0, min(max_off, offset))

        vis = lines[offset : offset + body_h]
        inner_w = max(12, cols - 4)
        formatted = [truncate_ansi(l, inner_w) for l in vis]
        box = draw_box(
            formatted,
            width=cols,
            title=f"Log: {log_path}",
            subtitle=f"{len(lines)} lines",
            border_color=theme.sky,
            title_color=theme.bold + theme.sky,
            fill_height=box_h,
        )
        footer = render_footer(
            [("↑↓/PgUp/PgDn", "Scroll"), ("End", "Tail"), ("r", "Reload"), ("Esc/q", "Back")],
            cols,
            theme,
        )
        frame = list(banner) + box
        while len(frame) < rows - 1:
            frame.append("")
        screen.render(frame[: rows - 1] + [footer])

        key = screen.read_key(timeout=0.3)
        if key is None or key == "RESIZE":
            continue
        if key == "CTRL_C":
            raise KeyboardInterrupt
        if key in ("ESC", "q", "Q"):
            return
        if key in ("UP", "k"):
            follow_tail = False
            offset = max(0, offset - 1)
        elif key in ("DOWN", "j"):
            follow_tail = False
            offset = min(max_off, offset + 1)
        elif key == "PGUP":
            follow_tail = False
            offset = max(0, offset - body_h)
        elif key == "PGDN":
            follow_tail = False
            offset = min(max_off, offset + body_h)
        elif key == "HOME":
            follow_tail = False
            offset = 0
        elif key == "END":
            follow_tail = True
            offset = max_off
        elif key in ("r", "R"):
            lines = _load_lines()


class HubDashboardApp:
    MENU_ITEMS: Tuple[Tuple[str, str, str], ...] = (
        ("delete", "Magic Janitor (Cleanup & Delete)", "Inspect hardlinks, orphans & reclaim space safely"),
        ("get", "Cloud Media Downloader", "Browse remote videos, queue & download with streams"),
        ("import", "Initial Bulk Import", "Sort & hardlink existing downloads into Jellyfin"),
        ("sync", "Run Sync & Sort Now (putsync)", "Execute full cloud sync + sort + Jellyfin refresh"),
        ("logs", "View Sync Logs", "Inspect recent putsync & rclone transfer logs"),
        ("docker", "Docker Jellyfin Setup", "Deploy or repair Jellyfin container + VAAPI"),
        ("install", "Setup & Configuration Wizard", "Edit paths, remote, subtitles & API settings"),
        ("update", "Update Jellyfin Reel Sort", "Back up local edits, git pull latest & refresh PATH links"),
        ("quit", "Quit", "Exit Jellyfin Reel Sort dashboard"),
    )

    def __init__(self, cfg: ReelConfig, py_cmd: str, dry_run: bool = False, theme: Optional[Theme] = None) -> None:
        self.cfg = cfg
        self.py_cmd = py_cmd or sys.executable
        self.dry_run = dry_run
        self.theme = theme or Theme()
        self.cursor = 0
        self.snapshot: Dict[str, Any] = {}

    def _refresh_snapshot(self, screen: TerminalScreen) -> None:
        def _collect() -> Dict[str, Any]:
            jf = check_jellyfin_status(self.cfg.jellyfin_url)
            cat = scan_library(self.cfg.shows_dir, self.cfg.movies_dir, self.cfg.downloads_dir)
            try:
                du = get_disk_usage(self.cfg.media_dir)
            except OSError:
                du = None
            locked, lock_pid = _read_lock_status(self.cfg.lock_file)
            return {
                "jf": jf,
                "cat": cat,
                "du": du,
                "locked": locked,
                "lock_pid": lock_pid,
            }

        snap, err = run_with_spinner(
            screen,
            "Loading Dashboard",
            "Checking Jellyfin server, storage, and library stats...",
            _collect,
            self.theme,
            banner_subtitle="CONTROL DASHBOARD",
        )
        if not err and snap:
            self.snapshot = snap

    def _launch_action(self, screen: TerminalScreen, action_key: str) -> bool:
        if action_key == "quit":
            return False
        if action_key == "logs":
            _view_log_modal(screen, _resolve_log_path(self.cfg), self.theme)
            return True

        cmd_map = {
            "delete": [os.path.join(SCRIPT_DIR, "delete.sh")] + (["--dry-run"] if self.dry_run else []),
            "get": [os.path.join(SCRIPT_DIR, "get_movie.sh")],
            "import": [os.path.join(SCRIPT_DIR, "initial-import.sh")] + (["--dry-run"] if self.dry_run else []),
            "sync": [os.path.join(SCRIPT_DIR, "putsync.sh")] + (["--dry-run"] if self.dry_run else []),
            "docker": [os.path.join(SCRIPT_DIR, "jellyfin-docker-setup.sh")],
            "install": [os.path.join(SCRIPT_DIR, "install.sh")],
            "update": [os.path.join(SCRIPT_DIR, "install.sh"), "--update"],
        }
        cmd = cmd_map.get(action_key)
        if not cmd:
            return True

        with screen.suspend():
            subprocess.run(cmd, check=False)
            if action_key in ("sync", "update"):
                input("\nPress Enter to return to dashboard...")

        # Reload config in case install/docker setup updated it
        self.cfg = load_config(script_dir=SCRIPT_DIR)
        self._refresh_snapshot(screen)
        return True

    def _render_status_panel(self, width: int, height: int) -> List[str]:
        t = self.theme
        inner_w = max(12, width - 4)
        jf = self.snapshot.get("jf")
        cat = self.snapshot.get("cat")
        du = self.snapshot.get("du")
        locked = self.snapshot.get("locked", False)
        lock_pid = self.snapshot.get("lock_pid", "")

        lines: List[str] = []
        if jf and jf.online:
            jf_str = t.paint(f"● Online ({jf.version or 'ready'})", t.bold, t.emerald)
            jf_url = jf.url
        else:
            jf_str = t.paint("○ Offline / Not Detected", t.amber)
            jf_url = self.cfg.jellyfin_url or "http://localhost:8096"

        lines.append(f"{t.paint('Jellyfin:', t.muted)}  {jf_str}")
        lines.append(f"{t.paint('Endpoint:', t.muted)}  {truncate_ansi(jf_url, inner_w - 11)}")

        sync_str = (
            t.paint(f"● Active Sync (PID {lock_pid})", t.bold, t.amber)
            if locked
            else t.paint("● Idle (ready)", t.emerald)
        )
        lines.append(f"{t.paint('Pipeline:', t.muted)}  {sync_str}")
        lines.append(f"{t.paint('Remote:', t.muted)}    {t.paint(self.cfg.remote_name, t.cyan)}")
        lines.append(t.paint("─" * inner_w, t.divider))

        if cat:
            lines.append(
                f"{t.paint('Movies:', t.muted)}    {t.paint(str(len(cat.movies)), t.bold, t.cyan)} "
                f"({format_bytes(cat.total_movies_size)})"
            )
            lines.append(
                f"{t.paint('TV Shows:', t.muted)}  {t.paint(str(len(cat.shows)), t.bold, t.purple)} "
                f"({format_bytes(cat.total_shows_size)})"
            )
            lines.append(
                f"{t.paint('Orphans:', t.muted)}   {t.paint(str(len(cat.orphans)), t.bold, t.amber)} "
                f"({format_bytes(cat.total_orphans_size)})"
            )

        if du:
            lines.append("")
            bar_w = max(10, min(22, inner_w - 18))
            col = t.rose if du.percent >= 90 else (t.amber if du.percent >= 75 else t.emerald)
            bar = render_bar(du.percent / 100.0, bar_w, t, fill_color=col)
            lines.append(f"{bar} {t.paint(f'{du.percent:.1f}%', t.bold, col)}")
            lines.append(
                f"{t.paint(format_bytes(du.free), t.bold, t.emerald)} free of {format_bytes(du.total)}"
            )

        lines.append("")
        lines.append(f"{t.paint('Config:', t.muted)} {truncate_ansi(self.cfg.config_file or 'Defaults', inner_w - 8)}")

        return draw_box(
            lines,
            width=width,
            title="System Status",
            border_color=t.slate,
            title_color=t.bold + t.cyan,
            fill_height=height,
        )

    def _render_menu_panel(self, width: int, height: int) -> List[str]:
        t = self.theme
        inner_w = max(16, width - 4)
        rows: List[str] = []
        for idx, (_, title, desc) in enumerate(self.MENU_ITEMS):
            is_cur = idx == self.cursor
            num = t.paint(f"{idx + 1})", t.sky if is_cur else t.muted)
            arrow = t.paint("▸", t.bold, t.cyan) if is_cur else " "
            lbl = t.paint(title, t.bold, t.white) if is_cur else t.paint(title, t.white)
            line = f"{arrow} {num} {lbl}"
            if is_cur:
                line = f"{t.bg_selected}{pad_ansi(line, inner_w)}{t.reset}"
            rows.append(line)
            if height >= 18:
                rows.append(f"     {t.paint(truncate_ansi(desc, inner_w - 6), t.muted)}")

        return draw_box(
            rows,
            width=width,
            title="Actions",
            border_color=t.sky,
            title_color=t.bold + t.sky,
            fill_height=height,
        )

    def run(self) -> int:
        if not os.isatty(sys.stdin.fileno()) or not os.isatty(sys.stdout.fileno()):
            print("Jellyfin Reel Sort — Control Dashboard requires an interactive terminal (TTY).")
            return 0

        with TerminalScreen() as screen:
            self._refresh_snapshot(screen)
            while True:
                t = self.theme
                cols, rows = screen.size()
                banner = render_banner(
                    "CONTROL DASHBOARD // DRY-RUN" if self.dry_run else "CONTROL DASHBOARD",
                    cols,
                    rows,
                    t,
                )
                avail_h = max(8, rows - len(banner) - 1)
                if cols >= 94:
                    left_w = int(cols * 0.56)
                    right_w = cols - left_w - 1
                    body = hstack(
                        self._render_menu_panel(left_w, avail_h),
                        self._render_status_panel(right_w, avail_h),
                        gap=1,
                    )
                else:
                    stat_h = min(10, max(6, avail_h // 3))
                    menu_h = max(6, avail_h - stat_h)
                    body = self._render_menu_panel(cols, menu_h) + self._render_status_panel(cols, stat_h)

                footer = render_footer(
                    [("↑↓", "Navigate"), ("1-9", "Quick Launch"), ("Enter", "Open"), ("r", "Refresh"), ("q", "Quit")],
                    cols,
                    t,
                )
                frame = list(banner) + body
                while len(frame) < rows - 1:
                    frame.append("")
                screen.render(frame[: rows - 1] + [footer])

                key = screen.read_key(timeout=0.3)
                if key is None or key == "RESIZE":
                    continue
                if key == "CTRL_C":
                    return 130
                if key in ("q", "Q", "ESC"):
                    return 0
                if key in ("UP", "k"):
                    self.cursor = (self.cursor - 1) % len(self.MENU_ITEMS)
                elif key in ("DOWN", "j"):
                    self.cursor = (self.cursor + 1) % len(self.MENU_ITEMS)
                elif key in ("r", "R"):
                    self._refresh_snapshot(screen)
                elif key == "ENTER":
                    if not self._launch_action(screen, self.MENU_ITEMS[self.cursor][0]):
                        return 0
                elif key.isdigit() and 1 <= int(key) <= len(self.MENU_ITEMS):
                    self.cursor = int(key) - 1
                    if not self._launch_action(screen, self.MENU_ITEMS[self.cursor][0]):
                        return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Jellyfin Reel Sort — Unified Control Dashboard")
    parser.add_argument("--dry-run", action="store_true", help="Pass --dry-run to launched tools")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    args = parser.parse_args(argv)

    cfg = load_config(script_dir=SCRIPT_DIR)
    theme = Theme(no_color=args.no_color or None)
    py_cmd = os.environ.get("PY_CMD") or sys.executable
    app = HubDashboardApp(cfg, py_cmd=py_cmd, dry_run=args.dry_run, theme=theme)
    try:
        return app.run()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
