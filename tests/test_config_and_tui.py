"""Tests for lib/config.py, lib/tui.py, and shell script integration."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest

from lib.config import load_config, parse_shell_kv_file, save_config
from lib.tui import (
    Theme,
    decode_escape_sequence,
    display_width,
    draw_box,
    hstack,
    render_banner,
    render_footer,
    render_tabs,
    truncate_ansi,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestConfigAndTui(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="jrs_cfg_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_config_precedence_and_remote_name_fix(self) -> None:
        conf_path = os.path.join(self.tmp, "reel.conf")
        with open(conf_path, "w", encoding="utf-8") as f:
            f.write(
                '# comment\n'
                'REMOTE_NAME="mycloud" # inline\n'
                'DOWNLOAD_SUBTITLES="false"\n'
                'DOWNLOADS_DIR="/tmp/custom_dl/"\n'
                'MEDIA_DIR="/tmp/custom_media/"\n'
            )

        dotenv_dir = os.path.join(self.tmp, "repo")
        os.makedirs(dotenv_dir, exist_ok=True)
        with open(os.path.join(dotenv_dir, ".env"), "w", encoding="utf-8") as f:
            f.write('TZ="America/New_York"\nMEDIA_DIR="/tmp/dotenv_media"\n')

        cfg = load_config(script_dir=dotenv_dir, config_file=conf_path, auto_discover=False)
        self.assertEqual(cfg.remote_name, "mycloud")
        self.assertFalse(cfg.enable_subtitles)
        self.assertEqual(cfg.downloads_dir, "/tmp/custom_dl")
        self.assertEqual(cfg.media_dir, "/tmp/custom_media")
        self.assertEqual(cfg.tz, "America/New_York")

        # save_config round-trip preserves comments & updates keys
        save_config(conf_path, {"REMOTE_NAME": "nextcloud", "NEW_KEY": "val#1"})
        parsed = parse_shell_kv_file(conf_path)
        self.assertEqual(parsed["REMOTE_NAME"], "nextcloud")
        self.assertEqual(parsed["NEW_KEY"], "val#1")
        with open(conf_path, encoding="utf-8") as cf:
            raw_txt = cf.read()
        self.assertIn("# comment", raw_txt)

    def test_tui_exact_width_invariants(self) -> None:
        theme = Theme(no_color=False)
        theme_plain = Theme(no_color=True)

        for t in (theme, theme_plain):
            for width in (60, 80, 100, 140):
                box = draw_box(
                    [
                        t.paint("Hello Movie (2024)", t.bold, t.cyan),
                        "A very long line " * 10,
                        "Short",
                    ],
                    width=width,
                    title="Inspector",
                    subtitle="3 items",
                    border_color=t.sky,
                    title_color=t.bold + t.sky,
                    fill_height=7,
                )
                self.assertEqual(len(box), 7)
                for line in box:
                    self.assertEqual(display_width(line), width)

                tabs = render_tabs([("Movies", "12"), ("TV Shows", "5"), ("Orphans", "0")], 1, width, t)
                for tl in tabs:
                    self.assertEqual(display_width(tl), width)

                footer = render_footer([("↑↓", "Move"), ("Space", "Select"), ("q", "Quit")], width, t)
                self.assertEqual(display_width(footer), width)

                banner = render_banner("MAGIC JANITOR", width, 28, t)
                for bl in banner:
                    self.assertEqual(display_width(bl), width)

        # Split pane hstack invariant
        left = draw_box(["L1", "L2"], width=45, fill_height=6)
        right = draw_box(["R1"], width=34, fill_height=6)
        combined = hstack(left, right, gap=1)
        for row in combined:
            self.assertEqual(display_width(row), 80)

        # Truncate preserves width
        styled = theme.paint("Super Long Movie Title With Extra Words", theme.bold, theme.emerald)
        trunc = truncate_ansi(styled, 15)
        self.assertLessEqual(display_width(trunc), 15)

    def test_escape_key_decoder(self) -> None:
        self.assertEqual(decode_escape_sequence(b""), "ESC")
        self.assertEqual(decode_escape_sequence(b"[A"), "UP")
        self.assertEqual(decode_escape_sequence(b"[B"), "DOWN")
        self.assertEqual(decode_escape_sequence(b"[C"), "RIGHT")
        self.assertEqual(decode_escape_sequence(b"[D"), "LEFT")
        self.assertEqual(decode_escape_sequence(b"[Z"), "SHIFT_TAB")
        self.assertEqual(decode_escape_sequence(b"[5~"), "PGUP")
        self.assertEqual(decode_escape_sequence(b"[6~"), "PGDN")

    def test_shell_symlink_invocation_and_flock_non_truncating(self) -> None:
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        sym_del = os.path.join(bin_dir, "delete.sh")
        os.symlink(os.path.join(REPO_ROOT, "delete.sh"), sym_del)
        res = subprocess.run([sym_del, "--help"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn("Magic Janitor", res.stdout)

        # Non-truncating flock verification: child holds lock, second process sees child's PID!
        lock_file = os.path.join(self.tmp, "test.lock")
        common_sh = os.path.join(REPO_ROOT, "lib", "common.sh")
        holder_script = (
            f'source "{common_sh}"; LOCK_FILE="{lock_file}"; '
            'acquire_sync_lock nonblock || exit 2; sleep 2'
        )
        holder = subprocess.Popen(["bash", "-c", holder_script])
        try:
            # Wait briefly for holder to write PID
            deadline = time.time() + 2.0
            while time.time() < deadline:
                if os.path.isfile(lock_file):
                    with open(lock_file, encoding="utf-8") as lf:
                        if lf.read().strip().isdigit():
                            break
                time.sleep(0.05)

            contender_script = (
                f'source "{common_sh}"; LOCK_FILE="{lock_file}"; '
                'if acquire_sync_lock nonblock; then echo "UNEXPECTED_ACQUIRE"; exit 1; '
                'else echo "BLOCKED_BY:$RUNNING_PID"; exit 0; fi'
            )
            contender = subprocess.run(["bash", "-c", contender_script], capture_output=True, text=True)
            self.assertEqual(contender.returncode, 0)
            self.assertEqual(contender.stdout.strip(), f"BLOCKED_BY:{holder.pid}")
        finally:
            holder.terminate()
            holder.wait(timeout=5)

    def test_initial_import_dry_run_with_spaces(self) -> None:
        dl = os.path.join(self.tmp, "dl spaces")
        media = os.path.join(self.tmp, "media spaces")
        os.makedirs(dl, exist_ok=True)
        os.makedirs(media, exist_ok=True)
        vid = os.path.join(dl, "My Favorite Movie (2024)", "My Favorite Movie 2024 1080p.mkv")
        os.makedirs(os.path.dirname(vid), exist_ok=True)
        with open(vid, "wb") as f:
            f.truncate(2 * 1024 * 1024)
        old = time.time() - 120
        os.utime(vid, (old, old))

        env = dict(os.environ)
        env["REEL_SORT_NO_SYMLINK"] = "1"
        env["DOWNLOADS_DIR"] = dl
        env["MEDIA_DIR"] = media
        env["SHOWS_DIR"] = os.path.join(media, "Shows")
        env["MOVIES_DIR"] = os.path.join(media, "Movies")

        proc = subprocess.run(
            [os.path.join(REPO_ROOT, "initial-import.sh"), dl, "--fast", "--dry-run", "--yes", "--no-color"],
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("1 video file(s)", proc.stdout)
        self.assertIn("My Favorite Movie (2024).mkv", proc.stdout)


if __name__ == "__main__":
    unittest.main()
