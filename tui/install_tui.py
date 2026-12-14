#!/usr/bin/env python3
"""Jellyfin Reel Sort — Modern Interactive Installer & Configuration Wizard."""

from __future__ import annotations

import argparse
import os
import pwd
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from lib.config import (
    check_jellyfin_status,
    discover_directory,
    same_filesystem,
    save_config,
)
from lib.tui import (
    TerminalScreen,
    Theme,
    modal_confirm,
    modal_input,
    modal_message,
    select_menu,
)


def _run_as_target(cmd: List[str], target_user: str) -> subprocess.CompletedProcess:
    cur_user = pwd.getpwuid(os.geteuid()).pw_name if os.geteuid() != 0 else "root"
    if os.geteuid() == 0 and target_user and target_user != "root" and cur_user != target_user:
        return subprocess.run(["sudo", "-u", target_user, *cmd], capture_output=True, text=True)
    return subprocess.run(cmd, capture_output=True, text=True)


def _run_priv(cmd: List[str]) -> subprocess.CompletedProcess:
    if os.geteuid() == 0:
        return subprocess.run(cmd, check=False)
    if shutil.which("sudo"):
        return subprocess.run(["sudo", *cmd], check=False)
    return subprocess.run(cmd, check=False)


def install_python_dependencies(target_user: str, target_home: str, target_uid: int, target_gid: int) -> str:
    """Install guessit/subliminal cleanly across system python, apt, pip, or PEP 668 venv."""
    venv_dir = os.path.join(target_home, ".local", "share", "jellyfin-reel-sort", "venv")
    venv_py = os.path.join(venv_dir, "bin", "python3")
    req_file = os.path.join(SCRIPT_DIR, "requirements.txt")
    sys_py = shutil.which("python3") or sys.executable

    print("[+] Checking Python dependencies (guessit, subliminal)...")
    if os.path.isfile(venv_py):
        res = subprocess.run([venv_py, "-c", "import guessit, subliminal"], capture_output=True)
        if res.returncode == 0:
            print(f"[+] Dependencies already available in dedicated venv ({venv_py}).")
            return venv_py

    chk = _run_as_target([sys_py, "-c", "import guessit, subliminal"], target_user)
    if chk.returncode == 0:
        print(f"[+] All required Python dependencies are already available in {sys_py}.")
        return sys_py

    if shutil.which("apt-get"):
        print("[*] Attempting system package install via apt (python3-guessit, python3-subliminal)...")
        _run_priv(["apt-get", "update", "-y"])
        _run_priv(["apt-get", "install", "-y", "python3-pip", "python3-venv", "python3-guessit", "python3-subliminal"])
        chk2 = _run_as_target([sys_py, "-c", "import guessit, subliminal"], target_user)
        if chk2.returncode == 0:
            print("[+] Dependencies resolved via apt.")
            return sys_py

    pip_cmd = shutil.which("pip3") or shutil.which("pip")
    if pip_cmd:
        for extra in (["--user", "--break-system-packages"], ["--user"]):
            res = _run_as_target([pip_cmd, "install", *extra, "-r", req_file], target_user)
            if res.returncode == 0:
                chk3 = _run_as_target([sys_py, "-c", "import guessit, subliminal"], target_user)
                if chk3.returncode == 0:
                    print("[+] Dependencies installed via pip.")
                    return sys_py

    print(f"[*] Creating dedicated virtual environment at {venv_dir}...")
    _run_priv(["mkdir", "-p", os.path.dirname(venv_dir)])
    _run_priv(["chown", "-R", f"{target_uid}:{target_gid}", os.path.dirname(venv_dir)])
    mk_venv = _run_as_target([sys_py, "-m", "venv", venv_dir], target_user)
    if mk_venv.returncode != 0 and shutil.which("apt-get"):
        _run_priv(["apt-get", "install", "-y", "python3-venv"])
        mk_venv = _run_as_target([sys_py, "-m", "venv", venv_dir], target_user)
    if mk_venv.returncode != 0:
        print("[!] Warning: Failed to create venv; falling back to system python3.")
        return sys_py

    _run_as_target([os.path.join(venv_dir, "bin", "pip"), "install", "--upgrade", "pip"], target_user)
    _run_as_target([os.path.join(venv_dir, "bin", "pip"), "install", "-r", req_file], target_user)
    print(f"[+] Virtual environment configured at {venv_dir}.")
    return venv_py


def detect_rclone_remotes() -> List[str]:
    if not shutil.which("rclone"):
        return []
    try:
        out = subprocess.check_output(["rclone", "listremotes"], stderr=subprocess.DEVNULL, text=True, timeout=5)
        return [line.strip().rstrip(":") for line in out.splitlines() if line.strip()]
    except Exception:
        return []


def detect_render_gid() -> str:
    render_dev = "/dev/dri/renderD128"
    if os.path.exists(render_dev):
        try:
            return str(os.stat(render_dev).st_gid)
        except OSError:
            pass
    try:
        import grp
        return str(grp.getgrnam("render").gr_gid)
    except Exception:
        return "105"


def detect_timezone() -> str:
    try:
        if os.path.isfile("/etc/timezone"):
            tz = open("/etc/timezone", encoding="utf-8").read().strip()
            if tz:
                return tz
        if os.path.islink("/etc/localtime"):
            target = os.readlink("/etc/localtime")
            if "zoneinfo/" in target:
                return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "America/Chicago"


def _apply_installation(settings: Dict[str, Any]) -> None:
    target_uid = settings["target_uid"]
    target_gid = settings["target_gid"]
    downloads_dir = settings["downloads_dir"].rstrip("/")
    media_dir = settings["media_dir"].rstrip("/")
    shows_dir = f"{media_dir}/Shows"
    movies_dir = f"{media_dir}/Movies"
    archive_dir = settings["archive_dir"].rstrip("/") if settings["archive_dir"] else ""
    install_dir = settings["install_dir"].rstrip("/")
    conf_path = settings["conf_path"]
    target_home = settings["target_home"]
    state_dir = os.path.join(target_home, ".local", "state", "jellyfin-reel-sort")

    for d in (downloads_dir, shows_dir, movies_dir, install_dir, os.path.dirname(conf_path), state_dir):
        if d:
            os.makedirs(d, exist_ok=True)
    if archive_dir:
        os.makedirs(archive_dir, exist_ok=True)

    conf_updates = {
        "DOWNLOADS_DIR": downloads_dir,
        "MEDIA_DIR": media_dir,
        "SHOWS_DIR": shows_dir,
        "MOVIES_DIR": movies_dir,
        "CLEANUP_MODE": settings["cleanup_mode"],
        "ARCHIVE_DIR": archive_dir,
        "DOWNLOAD_SUBTITLES": settings["download_subtitles"],
        "SUBTITLE_LANGUAGES": settings["subtitle_languages"],
        "PYTHON_BIN": settings["python_bin"],
        "REMOTE_NAME": settings["remote_name"],
        "JELLYFIN_URL": settings["jellyfin_url"] or "http://localhost:8096",
        "JELLYFIN_API_KEY": settings["jellyfin_api_key"],
        "LOG_FILE": os.path.join(state_dir, "sync.log"),
        "LOCK_FILE": "/tmp/jellyfin_reel_sort.lock",
        "SORTER_PATH": os.path.join(install_dir, "sorter.py"),
        "SYNC_TRANSFERS": "1",
        "SYNC_STREAMS": "4",
        "MODEM_WARMUP": "true",
    }
    save_config(conf_path, conf_updates)

    if settings.get("sync_dotenv"):
        dotenv_path = os.path.join(SCRIPT_DIR, ".env")
        real_home = settings["real_home"]
        save_config(
            dotenv_path,
            {
                "PUID": str(target_uid),
                "PGID": str(target_gid),
                "RENDER_GID": settings["render_gid"],
                "TZ": settings["tz"],
                "JELLYFIN_CONFIG": os.path.join(real_home, "Jellyfin", "config"),
                "JELLYFIN_CACHE": os.path.join(real_home, "Jellyfin", "cache"),
                "MEDIA_DIR": media_dir,
            },
        )

    # Create symlinks into install_dir
    scripts = (
        "putsync.sh",
        "get_movie.sh",
        "sorter.py",
        "delete.sh",
        "initial-import.sh",
        "jellyfin-docker-setup.sh",
        "reel-sort.sh",
    )
    for s in scripts:
        src = os.path.join(SCRIPT_DIR, s)
        dst = os.path.join(install_dir, s)
        if os.path.isfile(src):
            os.chmod(src, os.stat(src).st_mode | 0o111)
            if os.path.lexists(dst):
                os.unlink(dst)
            os.symlink(src, dst)

    aliases = (
        ("get_movie.sh", "get_media.sh"),
        ("initial-import.sh", "import_media.sh"),
        ("jellyfin-docker-setup.sh", "docker-reinstall.sh"),
    )
    for target_s, alias_s in aliases:
        src = os.path.join(install_dir, target_s)
        dst = os.path.join(install_dir, alias_s)
        if os.path.lexists(src):
            if os.path.lexists(dst):
                os.unlink(dst)
            os.symlink(src, dst)

    if os.geteuid() == 0:
        for d in (media_dir, downloads_dir, os.path.dirname(conf_path), state_dir):
            if os.path.exists(d):
                try:
                    os.chown(d, target_uid, target_gid)
                except OSError:
                    pass
        try:
            os.chown(conf_path, target_uid, target_gid)
        except OSError:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Jellyfin Reel Sort — Setup & Installer Wizard")
    parser.add_argument("--non-interactive", "-y", "--yes", action="store_true", help="Accept defaults without TUI")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    args = parser.parse_args(argv)

    target_user = os.environ.get("TARGET_USER") or pwd.getpwuid(os.geteuid()).pw_name
    target_home = os.environ.get("TARGET_HOME") or os.path.expanduser(f"~{target_user}")
    real_home = os.path.realpath(target_home) if os.path.exists(target_home) else target_home
    target_uid = int(os.environ.get("TARGET_UID") or os.geteuid())
    target_gid = int(os.environ.get("TARGET_GID") or os.getegid())

    default_dl = (
        discover_directory(
            [
                os.path.join(real_home, "Jellyfin", "downloads"),
                os.path.join(target_home, "Jellyfin", "downloads"),
                os.path.join(target_home, "downloads"),
                f"/volume1/home/{target_user}/Jellyfin/downloads",
            ]
        )
        or os.path.join(real_home, "Jellyfin", "downloads")
    )
    default_media = (
        discover_directory(
            [
                os.path.join(real_home, "Jellyfin", "media"),
                os.path.join(real_home, "media"),
                os.path.join(target_home, "Jellyfin", "media"),
                os.path.join(target_home, "media"),
                f"/volume1/home/{target_user}/media",
            ]
        )
        or os.path.join(real_home, "Jellyfin", "media")
    )

    remotes = detect_rclone_remotes()
    default_remote = remotes[0] if remotes else "put.io"
    jf_status = check_jellyfin_status()
    render_gid = detect_render_gid()
    tz_val = detect_timezone()
    default_install_dir = os.path.join(target_home, ".local", "bin")
    default_conf_path = os.path.join(target_home, ".config", "jellyfin-reel-sort.conf")

    theme = Theme(no_color=args.no_color or None)
    is_tty = os.isatty(sys.stdin.fileno()) and os.isatty(sys.stdout.fileno())

    py_bin = install_python_dependencies(target_user, target_home, target_uid, target_gid)

    if args.non_interactive or not is_tty:
        settings = {
            "target_user": target_user,
            "target_home": target_home,
            "real_home": real_home,
            "target_uid": target_uid,
            "target_gid": target_gid,
            "downloads_dir": default_dl,
            "media_dir": default_media,
            "cleanup_mode": "none",
            "archive_dir": "",
            "download_subtitles": "true",
            "subtitle_languages": "en",
            "python_bin": py_bin,
            "remote_name": default_remote,
            "jellyfin_url": jf_status.url or "http://localhost:8096",
            "jellyfin_api_key": "",
            "install_dir": default_install_dir,
            "conf_path": default_conf_path,
            "render_gid": render_gid,
            "tz": tz_val,
            "sync_dotenv": True,
        }
        _apply_installation(settings)
        print(f"\n[+] Installation complete! Config written to {default_conf_path}")
        print(f"    Run '{default_install_dir}/reel-sort.sh' or '{default_install_dir}/delete.sh' to begin.")
        return 0

    with TerminalScreen() as screen:
        diag_lines = [
            f"{theme.paint('Target User:', theme.muted)}     {theme.paint(target_user, theme.bold, theme.emerald)} (UID {target_uid}, GID {target_gid})",
            f"{theme.paint('Real Home Path:', theme.muted)}  {real_home}",
            f"{theme.paint('Python Runtime:', theme.muted)}  {py_bin}",
            f"{theme.paint('Rclone Remotes:', theme.muted)}  {', '.join(remotes) if remotes else 'None detected'}",
            f"{theme.paint('Jellyfin Status:', theme.muted)} {theme.paint(jf_status.url + ' (Online)', theme.emerald) if jf_status.online else theme.paint('Not detected on localhost', theme.amber)}",
            f"{theme.paint('GPU Render GID:', theme.muted)}  {render_gid}  |  Timezone: {tz_val}",
        ]

        proceed = modal_confirm(
            screen,
            "Jellyfin Reel Sort — System Diagnostics & Setup",
            diag_lines + ["", "Ready to configure your media paths, remote, and Jellyfin integration?"],
            theme,
            confirm_label="Start Wizard",
            cancel_label="Exit",
            default_confirm=True,
        )
        if not proceed:
            return 0

        downloads_dir = modal_input(
            screen,
            "Step 1/6 — Downloads Directory",
            "Enter Downloads / Ingest Staging Directory:",
            theme,
            default=default_dl,
            subtitle="Raw cloud downloads land here before hardlinking.",
            validator=lambda v: "Directory path cannot be empty." if not v.strip() else None,
        )
        if downloads_dir is None:
            return 0
        downloads_dir = os.path.expanduser(downloads_dir.strip())

        media_dir = modal_input(
            screen,
            "Step 2/6 — Media Library Directory",
            "Enter Jellyfin Media Root Directory:",
            theme,
            default=default_media,
            subtitle="Must be on the SAME partition as Downloads for zero-space hardlinks.",
            validator=lambda v: "Directory path cannot be empty." if not v.strip() else None,
        )
        if media_dir is None:
            return 0
        media_dir = os.path.expanduser(media_dir.strip())

        fs_ok, fs_msg = same_filesystem(downloads_dir, media_dir)
        if not fs_ok:
            cont = modal_confirm(
                screen,
                "Cross-Filesystem Warning",
                [
                    theme.paint(f"⚠ {fs_msg}", theme.amber),
                    "Hardlinks will fail across different mount points unless you put both on the same partition.",
                ],
                theme,
                confirm_label="Continue Anyway",
                cancel_label="Abort Setup",
                danger=True,
            )
            if not cont:
                return 0

        cleanup_idx = select_menu(
            screen,
            "INSTALLER WIZARD",
            "Step 3/6 — Cleanup Mode After Linking",
            [
                ("none (Recommended)", "Keep original downloads intact for rclone --size-only & seeding."),
                ("delete", "Delete source downloads immediately after creating library hardlink."),
                ("move", "Move processed source files into a separate archive folder."),
            ],
            theme,
            selected_idx=0,
        )
        if cleanup_idx is None:
            return 0
        cleanup_mode = ("none", "delete", "move")[cleanup_idx]

        archive_dir = ""
        if cleanup_mode == "move":
            archive_dir = modal_input(
                screen,
                "Step 3b — Archive Directory",
                "Enter archive directory for processed files:",
                theme,
                default=os.path.join(real_home, "Jellyfin", "processed"),
            )
            if archive_dir is None:
                return 0
            archive_dir = os.path.expanduser(archive_dir.strip())

        sub_idx = select_menu(
            screen,
            "INSTALLER WIZARD",
            "Step 4/6 — Automatic Subtitle Downloads",
            [
                ("Enable Automatic Subtitles (Recommended)", "Fetch missing subtitles via Subliminal providers."),
                ("Disable Online Subtitles", "Fast mode: still links packaged .srt/.vtt subtitles."),
            ],
            theme,
            selected_idx=0,
        )
        if sub_idx is None:
            return 0
        download_subs = "true" if sub_idx == 0 else "false"
        sub_langs = "en"
        if sub_idx == 0:
            lang_in = modal_input(
                screen,
                "Subtitle Languages",
                "Enter comma-separated language codes:",
                theme,
                default="en",
                subtitle="Examples: en, es, fr",
            )
            if lang_in is None:
                return 0
            sub_langs = lang_in.strip() or "en"

        # Step 5: Rclone remote
        remote_opts = [(r, "Detected rclone remote") for r in remotes]
        remote_opts.append(("Custom Remote Name...", "Enter a different rclone remote name manually"))
        r_idx = select_menu(
            screen,
            "INSTALLER WIZARD",
            "Step 5/6 — Cloud Rclone Remote",
            remote_opts,
            theme,
            selected_idx=0,
        )
        if r_idx is None:
            return 0
        if r_idx == len(remote_opts) - 1:
            custom_rem = modal_input(
                screen,
                "Custom Remote Name",
                "Enter rclone remote name:",
                theme,
                default=default_remote,
            )
            if custom_rem is None:
                return 0
            remote_name = custom_rem.strip() or "put.io"
        else:
            remote_name = remotes[r_idx]

        # Step 6: Jellyfin API key & install paths
        jf_key = modal_input(
            screen,
            "Step 6/6 — Jellyfin API Key (Optional)",
            "Enter Jellyfin API key for auto-refresh (or leave blank):",
            theme,
            default="",
            subtitle=f"Server: {jf_status.url or 'http://localhost:8096'}  (Dashboard → API Keys)",
        )
        if jf_key is None:
            return 0

        summary_lines = [
            f"User:        {target_user} ({target_uid}:{target_gid})",
            f"Downloads:   {downloads_dir}",
            f"Media Root:  {media_dir}",
            f"Cleanup:     {cleanup_mode}",
            f"Subtitles:   {download_subs} ({sub_langs})",
            f"Remote:      {remote_name}",
            f"Config File: {default_conf_path}",
            f"Install Dir: {default_install_dir}",
            f"Docker .env: Update {os.path.join(SCRIPT_DIR, '.env')}",
        ]
        ok = modal_confirm(
            screen,
            "Confirm Installation",
            summary_lines,
            theme,
            confirm_label="Install & Write Config",
            cancel_label="Cancel",
            default_confirm=True,
        )
        if not ok:
            return 0

        _apply_installation(
            {
                "target_user": target_user,
                "target_home": target_home,
                "real_home": real_home,
                "target_uid": target_uid,
                "target_gid": target_gid,
                "downloads_dir": downloads_dir,
                "media_dir": media_dir,
                "cleanup_mode": cleanup_mode,
                "archive_dir": archive_dir,
                "download_subtitles": download_subs,
                "subtitle_languages": sub_langs,
                "python_bin": py_bin,
                "remote_name": remote_name,
                "jellyfin_url": jf_status.url or "http://localhost:8096",
                "jellyfin_api_key": jf_key.strip(),
                "install_dir": default_install_dir,
                "conf_path": default_conf_path,
                "render_gid": render_gid,
                "tz": tz_val,
                "sync_dotenv": True,
            }
        )

        done_lines = [
            theme.paint("Installation Complete!", theme.bold, theme.emerald),
            f"Config saved: {default_conf_path}",
            f"Symlinked in: {default_install_dir}",
            "",
            theme.paint("Quick Commands:", theme.bold, theme.cyan),
            "  reel-sort.sh          All-in-one control dashboard",
            "  delete.sh             Magic Janitor cleanup TUI",
            "  get_movie.sh          Cloud media downloader TUI",
            "  initial-import.sh     Bulk local hardlink wizard",
            "",
            theme.paint("Cron (every 5m):", theme.muted) + f" */5 * * * * {default_install_dir}/putsync.sh >/dev/null 2>&1",
        ]
        modal_message(screen, "Setup Complete", done_lines, theme, kind="ok")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
