#!/usr/bin/env python3
"""Jellyfin Reel Sort — Docker Setup & Reinstall Wizard TUI."""

from __future__ import annotations

import argparse
import os
import pwd
import shutil
import socket
import subprocess
import sys
from typing import Any, Dict, List, Optional

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from lib.config import load_config, save_config
from lib.tui import (
    TerminalScreen,
    Theme,
    modal_confirm,
    modal_message,
    select_menu,
)


def _detect_render_gid() -> Optional[str]:
    for dev in ("/dev/dri/renderD128", "/dev/dri/card0"):
        if os.path.exists(dev):
            try:
                return str(os.stat(dev).st_gid)
            except OSError:
                pass
    try:
        import grp
        return str(grp.getgrnam("render").gr_gid)
    except Exception:
        return None


def _detect_timezone() -> str:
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
    return "UTC"


def _detect_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            return s.getsockname()[0]
    except OSError:
        return "localhost"


def _has_docker_compose_v2() -> bool:
    if not shutil.which("docker"):
        return False
    res = subprocess.run(["docker", "compose", "version"], capture_output=True)
    return res.returncode == 0


def _container_exists(name: str = "jellyfin") -> bool:
    if not shutil.which("docker"):
        return False
    res = subprocess.run(
        ["docker", "ps", "-a", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
    )
    return name in res.stdout.splitlines()


def _apply_safe_perms(base_dir: str, uid: int, gid: int) -> None:
    if not os.path.exists(base_dir):
        return
    if os.geteuid() == 0:
        os.chown(base_dir, uid, gid)
    os.chmod(base_dir, 0o775)
    for r, dirs, files in os.walk(base_dir):
        for d in dirs:
            dp = os.path.join(r, d)
            if os.geteuid() == 0:
                try:
                    os.chown(dp, uid, gid)
                except OSError:
                    pass
            try:
                os.chmod(dp, 0o775)
            except OSError:
                pass
        for f in files:
            fp = os.path.join(r, f)
            if os.geteuid() == 0:
                try:
                    os.chown(fp, uid, gid)
                except OSError:
                    pass
            try:
                os.chmod(fp, 0o664)
            except OSError:
                pass


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Jellyfin Reel Sort — Docker Setup Wizard")
    parser.add_argument("--compose", action="store_true", help="Use docker compose")
    parser.add_argument("--standalone", action="store_true", help="Use standalone docker run")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    args = parser.parse_args(argv)

    target_user = os.environ.get("TARGET_USER") or pwd.getpwuid(os.geteuid()).pw_name
    target_home = os.environ.get("TARGET_HOME") or os.path.expanduser(f"~{target_user}")
    real_home = os.path.realpath(target_home) if os.path.exists(target_home) else target_home
    target_uid = int(os.environ.get("TARGET_UID") or os.geteuid())
    target_gid = int(os.environ.get("TARGET_GID") or os.getegid())

    cfg = load_config(script_dir=SCRIPT_DIR)
    jellyfin_base = os.path.join(real_home, "Jellyfin")
    downloads_dir = cfg.downloads_dir or os.path.join(jellyfin_base, "downloads")
    media_dir = cfg.media_dir or os.path.join(jellyfin_base, "media")
    shows_dir = cfg.shows_dir or os.path.join(media_dir, "Shows")
    movies_dir = cfg.movies_dir or os.path.join(media_dir, "Movies")
    config_dir = cfg.jellyfin_config or os.path.join(jellyfin_base, "config")
    cache_dir = cfg.jellyfin_cache or os.path.join(jellyfin_base, "cache")

    has_docker = bool(shutil.which("docker"))
    has_compose = _has_docker_compose_v2()
    compose_file = os.path.join(SCRIPT_DIR, "docker-compose.yml")
    has_compose_file = os.path.isfile(compose_file)
    has_dri = os.path.isdir("/dev/dri")
    render_gid = _detect_render_gid() or "105"
    tz_val = _detect_timezone()
    container_present = _container_exists("jellyfin")

    theme = Theme(no_color=args.no_color or None)
    is_tty = os.isatty(sys.stdin.fileno()) and os.isatty(sys.stdout.fileno())

    if not has_docker:
        print("[!] Docker is not installed. Please install Docker first.")
        return 1

    use_compose = args.compose or (not args.standalone and has_compose and has_compose_file)
    wipe_db = False

    if is_tty and not (args.compose or args.standalone):
        with TerminalScreen() as screen:
            diag = [
                f"{theme.paint('Target User:', theme.muted)}     {target_user} (UID {target_uid}, GID {target_gid})",
                f"{theme.paint('Real Home:', theme.muted)}       {real_home}",
                f"{theme.paint('Media Library:', theme.muted)}   {media_dir}",
                f"{theme.paint('Jellyfin Config:', theme.muted)} {config_dir}",
                f"{theme.paint('Docker Compose:', theme.muted)}  {'Available' if (has_compose and has_compose_file) else 'Not available'}",
                f"{theme.paint('GPU QuickSync:', theme.muted)}   {theme.paint('/dev/dri present (render GID ' + render_gid + ')', theme.emerald) if has_dri else theme.paint('No /dev/dri found', theme.amber)}",
                f"{theme.paint('Existing Container:', theme.muted)} {'jellyfin container found' if container_present else 'None'}",
            ]

            options = []
            if has_compose and has_compose_file:
                options.append(("Docker Compose (Recommended)", "Updates .env with real paths & numeric RENDER_GID and runs docker compose up -d."))
            options.append(("Standalone Docker Container", "Launches official jellyfin/jellyfin:latest via docker run with VAAPI & all ports."))

            mode_choice = select_menu(
                screen,
                "DOCKER JELLYFIN SETUP",
                "Select Deployment Method",
                options,
                theme,
                selected_idx=0,
                info_lines=diag,
            )
            if mode_choice is None:
                return 0
            use_compose = (has_compose and has_compose_file and mode_choice == 0)

            if os.path.exists(config_dir) or os.path.exists(cache_dir):
                wipe_db = modal_confirm(
                    screen,
                    "Database & Cache Reset",
                    [
                        theme.paint("Wipe existing Jellyfin database & cache?", theme.bold, theme.amber),
                        f"Config dir: {config_dir}",
                        f"Cache dir:  {cache_dir}",
                        "",
                        theme.paint("Your media files in Shows/ and Movies/ will NOT be touched.", theme.emerald),
                    ],
                    theme,
                    confirm_label="Wipe & Start Fresh",
                    cancel_label="Keep Existing Config",
                    danger=True,
                    default_confirm=False,
                )

            with screen.suspend():
                rc = _deploy_docker(
                    use_compose=use_compose,
                    wipe_db=wipe_db,
                    target_uid=target_uid,
                    target_gid=target_gid,
                    target_home=target_home,
                    downloads_dir=downloads_dir,
                    media_dir=media_dir,
                    shows_dir=shows_dir,
                    movies_dir=movies_dir,
                    config_dir=config_dir,
                    cache_dir=cache_dir,
                    render_gid=render_gid,
                    tz_val=tz_val,
                    has_dri=has_dri,
                    cfg=cfg,
                )
                input("\nPress Enter to continue...")

            if rc == 0:
                ip_addr = _detect_local_ip()
                modal_message(
                    screen,
                    "Jellyfin Deployed",
                    [
                        theme.paint("Jellyfin container is running!", theme.bold, theme.emerald),
                        f"Web UI:   {theme.paint(f'http://{ip_addr}:8096', theme.bold, theme.sky)}",
                        "Libraries to add in wizard:",
                        "  TV Shows → /media/Shows",
                        "  Movies   → /media/Movies",
                    ],
                    theme,
                    kind="ok",
                )
            return rc
    else:
        return _deploy_docker(
            use_compose=use_compose,
            wipe_db=wipe_db,
            target_uid=target_uid,
            target_gid=target_gid,
            target_home=target_home,
            downloads_dir=downloads_dir,
            media_dir=media_dir,
            shows_dir=shows_dir,
            movies_dir=movies_dir,
            config_dir=config_dir,
            cache_dir=cache_dir,
            render_gid=render_gid,
            tz_val=tz_val,
            has_dri=has_dri,
            cfg=cfg,
        )


def _deploy_docker(
    use_compose: bool,
    wipe_db: bool,
    target_uid: int,
    target_gid: int,
    target_home: str,
    downloads_dir: str,
    media_dir: str,
    shows_dir: str,
    movies_dir: str,
    config_dir: str,
    cache_dir: str,
    render_gid: str,
    tz_val: str,
    has_dri: bool,
    cfg: Any,
) -> int:
    if wipe_db:
        print("[*] Wiping existing Jellyfin config and cache...")
        shutil.rmtree(config_dir, ignore_errors=True)
        shutil.rmtree(cache_dir, ignore_errors=True)

    print("[+] Preparing hardlink-compatible directory layout...")
    for d in (downloads_dir, shows_dir, movies_dir, config_dir, cache_dir):
        os.makedirs(d, exist_ok=True)
    for d in (downloads_dir, media_dir, config_dir, cache_dir):
        _apply_safe_perms(d, target_uid, target_gid)

    if use_compose:
        dotenv_path = os.path.join(SCRIPT_DIR, ".env")
        print(f"[+] Updating {dotenv_path} with real NAS paths & numeric RENDER_GID={render_gid}...")
        save_config(
            dotenv_path,
            {
                "PUID": str(target_uid),
                "PGID": str(target_gid),
                "RENDER_GID": str(render_gid),
                "TZ": tz_val,
                "JELLYFIN_CONFIG": config_dir,
                "JELLYFIN_CACHE": cache_dir,
                "MEDIA_DIR": media_dir,
            },
        )
        if _container_exists("jellyfin"):
            subprocess.run(["docker", "stop", "jellyfin"], check=False)
            subprocess.run(["docker", "rm", "-f", "jellyfin"], check=False)
        print("[+] Starting Jellyfin via docker compose...")
        proc = subprocess.run(["docker", "compose", "-f", os.path.join(SCRIPT_DIR, "docker-compose.yml"), "up", "-d"])
        if proc.returncode != 0:
            print("[!] docker compose up failed.", file=sys.stderr)
            return proc.returncode
    else:
        if _container_exists("jellyfin"):
            print("[*] Removing existing 'jellyfin' container...")
            subprocess.run(["docker", "stop", "jellyfin"], check=False)
            subprocess.run(["docker", "rm", "-f", "jellyfin"], check=False)

        print("[+] Pulling jellyfin/jellyfin:latest...")
        subprocess.run(["docker", "pull", "jellyfin/jellyfin:latest"], check=True)

        cmd = [
            "docker",
            "run",
            "-d",
            "--name",
            "jellyfin",
            "--restart",
            "unless-stopped",
            "--user",
            f"{target_uid}:{target_gid}",
            "-p",
            "8096:8096",
            "-p",
            "8920:8920",
            "-p",
            "1900:1900/udp",
            "-p",
            "7359:7359/udp",
            "-v",
            f"{config_dir}:/config",
            "-v",
            f"{cache_dir}:/cache",
            "-v",
            f"{media_dir}:/media",
            "-e",
            f"PUID={target_uid}",
            "-e",
            f"PGID={target_gid}",
            "-e",
            f"TZ={tz_val}",
        ]
        if has_dri:
            cmd.extend(["--device", "/dev/dri:/dev/dri", "--group-add", str(render_gid)])
        cmd.append("jellyfin/jellyfin:latest")
        print("[+] Launching Jellyfin container...")
        proc = subprocess.run(cmd)
        if proc.returncode != 0:
            print("[!] docker run failed.", file=sys.stderr)
            return proc.returncode

    user_conf = cfg.config_file or os.path.join(target_home, ".config", "jellyfin-reel-sort.conf")
    save_config(
        user_conf,
        {
            "DOWNLOADS_DIR": downloads_dir,
            "MEDIA_DIR": media_dir,
            "SHOWS_DIR": shows_dir,
            "MOVIES_DIR": movies_dir,
            "JELLYFIN_URL": cfg.jellyfin_url or "http://localhost:8096",
        },
    )
    if os.geteuid() == 0 and os.path.isfile(user_conf):
        os.chown(user_conf, target_uid, target_gid)
    print(f"[+] Configuration aligned at {user_conf}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
