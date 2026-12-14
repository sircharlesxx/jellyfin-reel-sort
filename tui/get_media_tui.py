#!/usr/bin/env python3
"""Jellyfin Reel Sort — Cloud Media Downloader TUI."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from lib.config import (
    ReelConfig,
    format_age,
    format_bytes,
    is_sample_or_extra,
    is_subpath,
    is_video_file,
    load_config,
)
from lib.tui import (
    ScrollableList,
    TerminalScreen,
    Theme,
    display_width,
    draw_box,
    modal_confirm,
    modal_input,
    modal_message,
    pad_ansi,
    render_banner,
    render_bar,
    render_footer,
    run_with_spinner,
    truncate_ansi,
)
import sorter as reel_sorter


@dataclass
class RemoteVideo:
    path: str
    name: str
    size: int
    mtime: float
    is_local: bool = False
    in_library: bool = False


def _parse_iso_mtime(raw: str) -> float:
    if not raw:
        return 0.0
    try:
        cleaned = raw.replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return 0.0


def _escape_rclone_glob(text: str) -> str:
    return re.sub(r"([\\*?\[\]{}])", r"\\\1", text)


def _rclone_env(cfg: ReelConfig) -> Dict[str, str]:
    env = dict(os.environ)
    if cfg.rclone_config:
        env["RCLONE_CONFIG"] = cfg.rclone_config
    return env


def fetch_remote_videos(cfg: ReelConfig) -> Tuple[List[RemoteVideo], str]:
    """Fetch remote video files via rclone lsjson --recursive --files-only."""
    if not shutil.which("rclone"):
        return [], "rclone command not found in PATH"

    try:
        proc = subprocess.run(
            ["rclone", "lsjson", f"{cfg.remote_name}:/", "--recursive", "--files-only"],
            capture_output=True,
            text=True,
            timeout=60,
            env=_rclone_env(cfg),
        )
    except subprocess.TimeoutExpired:
        return [], f"Timed out querying remote '{cfg.remote_name}'"
    except Exception as exc:
        return [], str(exc)

    if proc.returncode != 0:
        err = proc.stderr.strip() or f"rclone lsjson exited with {proc.returncode}"
        return [], err

    try:
        raw_items = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        return [], f"Invalid JSON from rclone: {exc}"

    shows_idx, movies_idx = reel_sorter.build_library_index(cfg)

    videos: List[RemoteVideo] = []
    for it in raw_items:
        rel_path = str(it.get("Path") or it.get("Name") or "").lstrip("/")
        if not rel_path or not is_video_file(rel_path):
            continue
        size = max(0, int(it.get("Size", 0) or 0))
        if is_sample_or_extra(rel_path, size):
            continue
        local_dl = os.path.join(cfg.downloads_dir, rel_path) if cfg.downloads_dir else ""
        is_local = (
            bool(local_dl)
            and is_subpath(local_dl, cfg.downloads_dir)
            and os.path.isfile(local_dl)
            and os.path.getsize(local_dl) > 1024 * 1024
        )
        in_lib = bool(reel_sorter.find_existing_library_match(rel_path, shows_idx, movies_idx))
        videos.append(
            RemoteVideo(
                path=rel_path,
                name=os.path.basename(rel_path),
                size=size,
                mtime=_parse_iso_mtime(str(it.get("ModTime", ""))),
                is_local=is_local,
                in_library=in_lib,
            )
        )

    return videos, ""


class SyncLockGuard:
    """Non-truncating kernel flock + PID guard compatible with lib/common.sh."""

    def __init__(self, lock_file: str) -> None:
        self.lock_file = lock_file
        self.fd: Optional[int] = None
        self.held = False

    def try_acquire(self) -> Tuple[bool, str]:
        os.makedirs(os.path.dirname(os.path.abspath(self.lock_file)), exist_ok=True)
        self.fd = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            os.chmod(self.lock_file, 0o666)
        except OSError:
            pass
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = ""
            try:
                os.lseek(self.fd, 0, os.SEEK_SET)
                holder = os.read(self.fd, 64).decode("utf-8", errors="ignore").strip()
            except OSError:
                pass
            return False, holder or "unknown"

        self._write_pid()
        self.held = True
        return True, ""

    def wait_acquire(self) -> None:
        assert self.fd is not None
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        self._write_pid()
        self.held = True

    def _write_pid(self) -> None:
        assert self.fd is not None
        os.ftruncate(self.fd, 0)
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.write(self.fd, f"{os.getpid()}\n".encode("ascii"))

    def release(self) -> None:
        if self.fd is not None:
            if self.held:
                try:
                    os.ftruncate(self.fd, 0)
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                self.held = False
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


class GetMediaApp:
    SORT_MODES: Tuple[Tuple[str, str], ...] = (
        ("mtime", "Date ↓"),
        ("size", "Size ↓"),
        ("name", "Name A-Z"),
    )

    def __init__(self, cfg: ReelConfig, py_cmd: str, theme: Optional[Theme] = None) -> None:
        self.cfg = cfg
        self.py_cmd = py_cmd or sys.executable
        self.theme = theme or Theme()
        self.videos: List[RemoteVideo] = []
        self.remote_err: str = ""
        self.sort_idx: int = 0
        self.filter_query: str = ""
        self.filter_active: bool = False
        self.list_state = ScrollableList()
        self.selected: Dict[str, RemoteVideo] = {}
        self.concurrency: int = 8

    def _refresh_videos(self, screen: TerminalScreen) -> None:
        res, err = run_with_spinner(
            screen,
            f"Querying Remote '{self.cfg.remote_name}'",
            "Listing available video files via rclone lsjson...",
            lambda: fetch_remote_videos(self.cfg),
            self.theme,
            banner_subtitle="CLOUD MEDIA DOWNLOADER",
        )
        if err:
            self.videos = []
            self.remote_err = str(err)
        else:
            self.videos, self.remote_err = res

    def _filtered_videos(self) -> List[RemoteVideo]:
        items = list(self.videos)
        if self.filter_query:
            q = self.filter_query.lower()
            items = [v for v in items if q in v.path.lower()]

        sk = self.SORT_MODES[self.sort_idx][0]
        if sk == "mtime":
            items.sort(key=lambda x: (-x.mtime, x.path.lower()))
        elif sk == "size":
            items.sort(key=lambda x: (-x.size, x.path.lower()))
        else:
            items.sort(key=lambda x: x.path.lower())
        return items

    def _choose_concurrency(self, screen: TerminalScreen) -> Optional[int]:
        t = self.theme
        conc = self.concurrency
        presets = [4, 8, 16, 24]

        while True:
            cols, rows = screen.size()
            box_w = min(max(52, cols - 8), 72)
            inner_w = box_w - 4

            bar = render_bar(conc / 32.0, 28, t, fill_color=t.cyan)
            preset_pills = "  ".join(
                t.paint(f" {p} ", t.bold, t.white, t.bg_selected) if conc == p else t.paint(f" {p} ", t.muted)
                for p in presets
            )

            lines = [
                "",
                t.paint("Parallel HTTP Range Streams (1–32):", t.bold, t.white),
                t.paint("Splits large video files across concurrent streams.", t.muted),
                "",
                f"  Streams: {t.paint(f'{conc:2d}', t.bold, t.cyan)}  {bar}  (max 32)",
                "",
                f"  Presets: {preset_pills}   {t.paint('(keys 1-4 or ←/→)', t.dim, t.muted)}",
                "",
            ]
            modal = draw_box(
                lines,
                width=box_w,
                title="Download Concurrency",
                border_color=t.sky,
                title_color=t.bold + t.sky,
            )
            banner = render_banner("CLOUD MEDIA DOWNLOADER", cols, rows, t, compact=True)
            footer = render_footer([("←/→", "Adjust"), ("1-4", "Presets"), ("Enter", "Start Download"), ("Esc", "Cancel")], cols, t)
            frame = list(banner) + [pad_ansi(m, cols, align="center") for m in modal]
            while len(frame) < rows - 1:
                frame.append("")
            screen.render(frame[: rows - 1] + [footer])

            key = screen.read_key(timeout=0.2)
            if key is None or key == "RESIZE":
                continue
            if key == "CTRL_C":
                raise KeyboardInterrupt
            if key in ("ESC", "q", "Q"):
                return None
            if key == "ENTER":
                self.concurrency = conc
                return conc
            if key in ("LEFT", "DOWN", "-"):
                conc = max(1, conc - 1)
            elif key in ("RIGHT", "UP", "+"):
                conc = min(32, conc + 1)
            elif key in ("1", "2", "3", "4"):
                conc = presets[int(key) - 1]

    def _download_queue(self, screen: TerminalScreen, queue: Sequence[RemoteVideo]) -> None:
        t = self.theme
        conc = self._choose_concurrency(screen)
        if conc is None:
            return

        lock = SyncLockGuard(self.cfg.lock_file)
        ok, holder_pid = lock.try_acquire()
        if not ok:
            wait_ok = modal_confirm(
                screen,
                "Active Sync Detected",
                [
                    t.paint(f"Another sync or download is active (PID: {holder_pid}).", t.amber),
                    "Wait for the active job to finish before downloading?",
                ],
                t,
                confirm_label="Wait & Download",
                cancel_label="Cancel",
            )
            if not wait_ok:
                lock.release()
                return
            _, wait_err = run_with_spinner(
                screen,
                "Waiting for Sync Lock",
                f"Waiting on PID {holder_pid}...",
                lock.wait_acquire,
                t,
            )
            if wait_err:
                lock.release()
                modal_message(screen, "Lock Error", [t.paint(str(wait_err), t.rose)], t, kind="danger")
                return

        rclone_pid_file = "/tmp/jellyfin_reel_sort_rclone.pid"
        completed: List[str] = []
        skipped: List[str] = []
        failed: List[str] = []

        try:
            multi_supported = False
            try:
                help_out = subprocess.check_output(
                    ["rclone", "copyto", "--help"], stderr=subprocess.STDOUT, text=True, timeout=5
                )
                multi_supported = "--multi-thread-streams" in help_out
            except Exception:
                pass

            with screen.suspend():
                for idx, vid in enumerate(queue, 1):
                    dest_file = os.path.join(self.cfg.downloads_dir, vid.path)
                    if not is_subpath(dest_file, self.cfg.downloads_dir):
                        failed.append(f"{vid.path} (unsafe path)")
                        continue
                    dest_dir = os.path.dirname(dest_file)
                    os.makedirs(dest_dir, exist_ok=True)

                    print(f"\n=== [{idx}/{len(queue)}] {vid.name} ===")
                    print(f"  Source:      {self.cfg.remote_name}:/{vid.path}")
                    print(f"  Destination: {dest_file}")
                    print(f"  Streams:     {conc}")

                    need_dl = True
                    if os.path.isfile(dest_file) and os.path.getsize(dest_file) > 1024 * 1024:
                        if vid.size > 0 and os.path.getsize(dest_file) == vid.size:
                            print("  ✓ Exact file size already exists locally; skipping download to sort.")
                            need_dl = False
                        else:
                            ans = input("  File already exists locally. Re-download anyway? [y/N]: ").strip()
                            if ans.lower() != "y":
                                need_dl = False

                    if need_dl:
                        cmd = [
                            "rclone",
                            "copyto",
                            f"{self.cfg.remote_name}:/{vid.path}",
                            dest_file,
                            "--size-only",
                            "--progress",
                            "--transfers",
                            str(conc),
                            "--checkers",
                            str(conc),
                            "--retries",
                            "10",
                            "--retries-sleep",
                            "5s",
                            "--low-level-retries",
                            "20",
                            "--timeout",
                            "15m",
                            "--contimeout",
                            "60s",
                        ]
                        if multi_supported:
                            cmd.extend(["--multi-thread-streams", str(conc)])

                        rc_env = _rclone_env(self.cfg)
                        proc = subprocess.Popen(cmd, env=rc_env)
                        try:
                            with open(rclone_pid_file, "w", encoding="ascii") as pf:
                                pf.write(f"{proc.pid}\n")
                        except OSError:
                            pass
                        rc = proc.wait()
                        try:
                            if os.path.exists(rclone_pid_file):
                                os.remove(rclone_pid_file)
                        except OSError:
                            pass

                        if rc != 0:
                            print(f"  [!] rclone failed with exit code {rc}")
                            failed.append(vid.name)
                            continue

                        # Fetch accompanying subtitles with escaped glob patterns
                        remote_dir = os.path.dirname(vid.path)
                        file_stem = os.path.splitext(vid.name)[0]
                        esc_stem = _escape_rclone_glob(file_stem)
                        if remote_dir and remote_dir != ".":
                            subprocess.run(
                                [
                                    "rclone",
                                    "copy",
                                    f"{self.cfg.remote_name}:/{remote_dir}",
                                    dest_dir,
                                    "--include",
                                    f"{esc_stem}*.srt",
                                    "--include",
                                    f"{esc_stem}*.vtt",
                                    "--include",
                                    "*[Ss][Uu][Bb][Ss]*/**",
                                ],
                                capture_output=True,
                                text=True,
                                env=rc_env,
                            )

                    # Align ownership when running as root
                    if os.geteuid() == 0 and os.path.isdir(self.cfg.downloads_dir):
                        try:
                            dl_stat = os.stat(self.cfg.downloads_dir)
                            if dl_stat.st_uid != 0:
                                for r, _, fs in os.walk(dest_dir):
                                    os.chown(r, dl_stat.st_uid, dl_stat.st_gid)
                                    for f in fs:
                                        os.chown(os.path.join(r, f), dl_stat.st_uid, dl_stat.st_gid)
                        except OSError:
                            pass

                    print("\n[+] Sorting & hardlinking into Jellyfin library...")
                    sorter_path = os.path.join(SCRIPT_DIR, "sorter.py")
                    subprocess.run([self.py_cmd, sorter_path, dest_file], check=False)
                    completed.append(vid.name)

                input("\nPress Enter to return to TUI...")
        finally:
            try:
                if os.path.exists(rclone_pid_file):
                    os.remove(rclone_pid_file)
            except OSError:
                pass
            lock.release()

        summary = [
            t.paint(f"Processed {len(queue)} queued item(s):", t.bold, t.white),
            f"  {t.paint('✓ Completed:', t.emerald)} {len(completed)}",
            f"  {t.paint('✗ Failed:', t.rose)}    {len(failed)}",
        ]
        modal_message(
            screen,
            "Download Queue Complete",
            summary,
            t,
            kind="warn" if failed else "ok",
        )
        self.selected.clear()
        self._refresh_videos(screen)

    def _manual_path_prompt(self, screen: TerminalScreen) -> None:
        raw = modal_input(
            screen,
            "Manual Remote Path Entry",
            f"Enter exact path on '{self.cfg.remote_name}':",
            self.theme,
            subtitle="Example: putflix/Dune (2024)/Dune.Part.Two.2024.1080p.mkv",
        )
        if not raw:
            return
        clean = raw.strip().lstrip("/")
        if not clean:
            return

        def _verify() -> Optional[RemoteVideo]:
            proc = subprocess.run(
                ["rclone", "lsjson", f"{self.cfg.remote_name}:/{clean}"],
                capture_output=True,
                text=True,
                timeout=20,
                env=_rclone_env(self.cfg),
            )
            if proc.returncode != 0:
                return None
            items = json.loads(proc.stdout or "[]")
            if not items:
                return None
            sz = int(items[0].get("Size", 0) or 0)
            return RemoteVideo(path=clean, name=os.path.basename(clean), size=sz, mtime=0.0)

        vid, err = run_with_spinner(
            screen,
            "Verifying Remote File",
            f"Checking {self.cfg.remote_name}:/{clean}...",
            _verify,
            self.theme,
        )
        if err or not vid:
            modal_message(
                screen,
                "Not Found",
                [self.theme.paint(f"Could not locate '{clean}' on {self.cfg.remote_name}.", self.theme.rose)],
                self.theme,
                kind="danger",
            )
            return
        self._download_queue(screen, [vid])

    def run(self) -> int:
        if not os.isatty(sys.stdin.fileno()) or not os.isatty(sys.stdout.fileno()):
            videos, err = fetch_remote_videos(self.cfg)
            if err:
                print(f"Error querying {self.cfg.remote_name}: {err}", file=sys.stderr)
                return 1
            print(f"Remote '{self.cfg.remote_name}' has {len(videos)} video file(s).")
            return 0

        with TerminalScreen() as screen:
            self._refresh_videos(screen)
            while True:
                t = self.theme
                cols, rows = screen.size()
                banner = render_banner("CLOUD MEDIA DOWNLOADER", cols, rows, t)

                status = pad_ansi(
                    f" {t.paint('Remote:', t.muted)} {t.paint(self.cfg.remote_name, t.bold, t.cyan)}  "
                    f"{t.paint('│', t.divider)}  "
                    f"{t.paint('Downloads:', t.muted)} {t.paint(truncate_ansi(self.cfg.downloads_dir, max(12, cols - 50)), t.white)}",
                    cols,
                )

                f_badge = (
                    t.paint(f" Filter: {self.filter_query}█ ", t.bold, t.amber, t.bg_selected)
                    if self.filter_active
                    else (
                        t.paint(f" Filter: {self.filter_query} ", t.amber)
                        if self.filter_query
                        else t.paint(" [/] Filter ", t.muted)
                    )
                )
                sort_badge = t.paint(f"Sort: {self.SORT_MODES[self.sort_idx][1]}", t.sky)
                sel_sz = sum(v.size for v in self.selected.values())
                sel_badge = (
                    t.paint(f"Queue: {len(self.selected)} ({format_bytes(sel_sz)})", t.bold, t.emerald)
                    if self.selected
                    else t.paint("Queue: 0", t.muted)
                )
                ctrl = pad_ansi(
                    f" {f_badge}  {t.paint('│', t.divider)}  {sort_badge}  {t.paint('│', t.divider)}  {sel_badge}",
                    cols,
                )

                items = self._filtered_videos()
                header = list(banner) + [status, ctrl]
                list_h = max(6, rows - len(header) - 1)
                inner_w = max(16, cols - 4)
                body_h = max(3, list_h - 2)
                self.list_state.clamp(len(items), body_h)

                list_rows: List[str] = []
                if self.remote_err:
                    list_rows.append("")
                    list_rows.append(t.paint(f"  ✗ Remote Error: {self.remote_err}", t.rose))
                    list_rows.append(t.paint("  Press [r] to retry or [m] to enter a path manually.", t.muted))
                elif not items:
                    list_rows.append("")
                    list_rows.append(t.paint("  No matching video files found on remote.", t.muted))
                else:
                    vis = items[self.list_state.offset : self.list_state.offset + body_h]
                    for idx_v, vid in enumerate(vis):
                        abs_i = self.list_state.offset + idx_v
                        is_cur = abs_i == self.list_state.cursor
                        is_sel = vid.path in self.selected
                        chk = t.paint("[✓]", t.bold, t.emerald) if is_sel else t.paint("[ ]", t.muted)
                        loc_badge = (
                            t.paint("★LIB", t.cyan)
                            if vid.in_library
                            else (t.paint("●LOC", t.emerald) if vid.is_local else t.paint("☁RMT", t.muted))
                        )
                        sz_col = pad_ansi(t.paint(format_bytes(vid.size), t.white if is_cur else t.muted), 9, align="right")
                        age_col = pad_ansi(t.paint(format_age(vid.mtime) if vid.mtime else "", t.muted), 8, align="right")
                        sb = t.paint(self.list_state.scrollbar_glyph(idx_v, body_h, len(items)), t.slate)
                        prefix = f"{'▸' if is_cur else ' '} {chk} {loc_badge} "
                        path_w = max(10, inner_w - display_width(prefix) - 21)
                        path_txt = pad_ansi(t.paint(vid.path, t.bold if is_cur else "", t.white), path_w)
                        row = f"{prefix}{path_txt} {age_col} {sz_col} {sb}"
                        if is_cur:
                            row = f"{t.bg_selected}{pad_ansi(row, inner_w)}{t.reset}"
                        list_rows.append(row)

                box = draw_box(
                    list_rows,
                    width=cols,
                    title=f"Remote Media ({self.cfg.remote_name}:/)",
                    subtitle=f"{len(items)} file(s)",
                    border_color=t.amber if self.filter_active else t.sky,
                    title_color=t.bold + (t.amber if self.filter_active else t.sky),
                    fill_height=list_h,
                )
                footer = render_footer(
                    [("↑↓", "Move"), ("Space", "Queue"), ("Enter", "Get"), ("/", "Filter"), ("s", "Sort"), ("m", "Path"), ("r", "Reload"), ("q", "Quit")],
                    cols,
                    t,
                )
                frame = header + box
                while len(frame) < rows - 1:
                    frame.append("")
                screen.render(frame[: rows - 1] + [footer])

                key = screen.read_key(timeout=0.25)
                if key is None or key == "RESIZE":
                    continue
                if key == "CTRL_C":
                    return 130

                if self.filter_active:
                    if key in ("ESC", "ENTER"):
                        self.filter_active = False
                    elif key == "BACKSPACE":
                        self.filter_query = self.filter_query[:-1]
                        self.list_state.cursor = 0
                        self.list_state.offset = 0
                    elif key == "CTRL_U":
                        self.filter_query = ""
                        self.list_state.cursor = 0
                        self.list_state.offset = 0
                    elif len(key) == 1 and key.isprintable():
                        self.filter_query += key
                        self.list_state.cursor = 0
                        self.list_state.offset = 0
                    continue

                if key in ("q", "Q"):
                    return 0
                if key == "ESC":
                    if self.filter_query:
                        self.filter_query = ""
                        self.list_state.cursor = 0
                        self.list_state.offset = 0
                    else:
                        return 0
                elif key in ("UP", "k"):
                    self.list_state.move(-1, len(items), body_h)
                elif key in ("DOWN", "j"):
                    self.list_state.move(1, len(items), body_h)
                elif key == "PGUP":
                    self.list_state.move(-10, len(items), body_h)
                elif key == "PGDN":
                    self.list_state.move(10, len(items), body_h)
                elif key == "/":
                    self.filter_active = True
                elif key in ("s", "S"):
                    self.sort_idx = (self.sort_idx + 1) % len(self.SORT_MODES)
                elif key in ("r", "R"):
                    self._refresh_videos(screen)
                elif key in ("m", "M"):
                    self._manual_path_prompt(screen)
                elif key == "SPACE" and items:
                    cur = items[self.list_state.cursor]
                    if cur.path in self.selected:
                        del self.selected[cur.path]
                    else:
                        self.selected[cur.path] = cur
                elif key == "ENTER":
                    if self.selected:
                        self._download_queue(screen, list(self.selected.values()))
                    elif items:
                        self._download_queue(screen, [items[self.list_state.cursor]])


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Jellyfin Reel Sort — Cloud Media Downloader TUI")
    parser.add_argument("--remote", help="Override rclone remote name")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    args = parser.parse_args(argv)

    overrides: Dict[str, Any] = {}
    if args.remote:
        overrides["REMOTE_NAME"] = args.remote

    cfg = load_config(cli_overrides=overrides, script_dir=SCRIPT_DIR)
    theme = Theme(no_color=args.no_color or None)
    py_cmd = os.environ.get("PY_CMD") or sys.executable
    app = GetMediaApp(cfg, py_cmd=py_cmd, theme=theme)
    try:
        return app.run()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
