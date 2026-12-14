#!/usr/bin/env python3
"""Jellyfin Reel Sort — Dynamic Multi-Volume & Zero-Downtime Setup Wizard."""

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
    backup_file,
    check_jellyfin_status,
    format_bytes,
    load_config,
    parse_shell_kv_file,
    same_filesystem,
    save_config,
)
from lib.discovery import (
    CleanupResult,
    GitRepoStatus,
    PreflightReport,
    RcloneRemoteInfo,
    backup_and_update_git_repo,
    cleanup_stale_installations,
    detect_existing_hardlinks,
    discover_rclone_configs,
    extract_putio_access_token,
    format_preflight_report,
    inspect_git_repo,
    run_preflight_audit,
    scan_for_media_directories,
    verify_putio_token,
    write_rclone_putio_remote,
)
from lib.tui import (
    TerminalScreen,
    Theme,
    modal_confirm,
    modal_input,
    modal_message,
    run_with_spinner,
    select_menu,
    truncate_ansi,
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


def _mask_secret(val: str) -> str:
    if not val:
        return "(none)"
    if len(val) <= 6:
        return "****"
    return f"****{val[-4:]}"


def _resolve_default_log_file(existing_conf: Dict[str, str], state_dir: str) -> str:
    if existing_conf.get("LOG_FILE"):
        return existing_conf["LOG_FILE"]
    if os.path.isfile("/var/log/jellyfin-reel-sort.log") or (os.geteuid() == 0 and os.access("/var/log", os.W_OK)):
        return "/var/log/jellyfin-reel-sort.log"
    return os.path.join(state_dir, "sync.log")


_INSTALL_SCRIPTS = (
    "putsync.sh",
    "get_movie.sh",
    "sorter.py",
    "delete.sh",
    "initial-import.sh",
    "jellyfin-docker-setup.sh",
    "reel-sort.sh",
    "install.sh",
    "update.sh",
)

_INSTALL_ALIASES = (
    ("get_movie.sh", "get_media.sh"),
    ("initial-import.sh", "import_media.sh"),
    ("jellyfin-docker-setup.sh", "docker-reinstall.sh"),
    ("install.sh", "setup.sh"),
    ("update.sh", "reel-update.sh"),
)


def _ensure_install_dir_links(install_dir: str, target_uid: int, target_gid: int) -> None:
    """Create/refresh symlinks & compatibility aliases inside install_dir (~/.local/bin)."""
    os.makedirs(install_dir, exist_ok=True)
    for s in _INSTALL_SCRIPTS:
        src = os.path.join(SCRIPT_DIR, s)
        dst = os.path.join(install_dir, s)
        if os.path.isfile(src):
            os.chmod(src, os.stat(src).st_mode | 0o111)
            if os.path.lexists(dst):
                os.unlink(dst)
            os.symlink(src, dst)

    for target_s, alias_s in _INSTALL_ALIASES:
        src = os.path.join(install_dir, target_s)
        dst = os.path.join(install_dir, alias_s)
        if os.path.lexists(src):
            if os.path.lexists(dst):
                os.unlink(dst)
            os.symlink(src, dst)

    if os.geteuid() == 0:
        for s in (*_INSTALL_SCRIPTS, *(a[1] for a in _INSTALL_ALIASES)):
            lp = os.path.join(install_dir, s)
            if os.path.islink(lp):
                try:
                    os.lchown(lp, target_uid, target_gid)
                except OSError:
                    pass


def _format_cleanup_lines(
    cleanup_res: CleanupResult,
    git_status: Optional[GitRepoStatus] = None,
) -> List[str]:
    """Build concise status lines summarizing PATH cleanup, backups, and delete.sh resolution."""
    lines: List[str] = []
    if cleanup_res.replaced:
        lines.append(f"Replaced {len(cleanup_res.replaced)} stale/shadowing PATH entry(s):")
        for old_p, _ in cleanup_res.replaced[:6]:
            lines.append(f"  - {old_p} -> symlink to repo")
        if len(cleanup_res.replaced) > 6:
            lines.append(f"  ... +{len(cleanup_res.replaced) - 6} more")
    if cleanup_res.backed_up:
        bak_dir = os.path.dirname(cleanup_res.backed_up[0])
        lines.append(f"Backed up {len(cleanup_res.backed_up)} old file(s) to: {bak_dir}")
    if cleanup_res.linked_system:
        lines.append(f"Linked {len(cleanup_res.linked_system)} CLI command(s) in {os.path.dirname(cleanup_res.linked_system[0])}")
    if cleanup_res.active_delete_path:
        if cleanup_res.delete_points_to_repo:
            lines.append(f"Active delete.sh verified: {cleanup_res.active_delete_path}")
        else:
            lines.append(f"Warning: delete.sh in PATH resolves to {cleanup_res.active_delete_path} (not repo!)")
    if cleanup_res.unwritable:
        lines.append(f"Warning: {len(cleanup_res.unwritable)} shadowing file(s) need root to replace:")
        for up, _ in cleanup_res.unwritable[:4]:
            lines.append(f"  - {up}")
        lines.append(f"  Fix with: sudo \"{os.path.join(SCRIPT_DIR, 'install.sh')}\" --cleanup")
    if git_status and git_status.modified_scripts:
        lines.append(
            f"Note: local git modifications detected ({', '.join(git_status.modified_scripts)}) — "
            f"run ./install.sh --update to back up & pull latest"
        )
    if cleanup_res.replaced or cleanup_res.linked_system:
        lines.append("Tip: run 'hash -r' in already-open shells if an old script path was cached.")
    return lines


def _apply_installation(settings: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """
    Apply config, directory preparation, symlinks, and $PATH stale-copy cleanup without touching running services.
    Creates timestamped .bak.* backups before modifying existing config, .env, or stale script copies.
    """
    target_uid = settings["target_uid"]
    target_gid = settings["target_gid"]
    downloads_dir = settings["downloads_dir"].rstrip("/") or "/"
    media_dir = settings["media_dir"].rstrip("/") or "/"
    shows_dir = settings.get("shows_dir", "").rstrip("/") or f"{media_dir.rstrip('/')}/Shows"
    movies_dir = settings.get("movies_dir", "").rstrip("/") or f"{media_dir.rstrip('/')}/Movies"
    archive_dir = settings.get("archive_dir", "").rstrip("/") if settings.get("archive_dir") else ""
    install_dir = settings["install_dir"].rstrip("/")
    conf_path = settings["conf_path"]
    target_home = settings["target_home"]
    state_dir = os.path.join(target_home, ".local", "state", "jellyfin-reel-sort")
    backup_dir = os.path.join(state_dir, "backups")

    existing_conf = parse_shell_kv_file(conf_path)

    for d in (downloads_dir, shows_dir, movies_dir, install_dir, os.path.dirname(conf_path), state_dir):
        if d:
            os.makedirs(d, exist_ok=True)
    if archive_dir:
        os.makedirs(archive_dir, exist_ok=True)

    conf_backup = backup_file(conf_path)

    log_file = settings.get("log_file") or _resolve_default_log_file(existing_conf, state_dir)

    conf_updates: Dict[str, Any] = {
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
        "JELLYFIN_URL": settings["jellyfin_url"] or existing_conf.get("JELLYFIN_URL", "") or "http://localhost:8096",
        "JELLYFIN_API_KEY": settings["jellyfin_api_key"],
        "LOG_FILE": log_file,
        "LOCK_FILE": existing_conf.get("LOCK_FILE") or "/tmp/jellyfin_reel_sort.lock",
        "SORTER_PATH": os.path.join(install_dir, "sorter.py"),
        "SYNC_TRANSFERS": existing_conf.get("SYNC_TRANSFERS") or "1",
        "SYNC_STREAMS": existing_conf.get("SYNC_STREAMS") or "4",
        "MODEM_WARMUP": existing_conf.get("MODEM_WARMUP") or "true",
    }
    if settings.get("rclone_config"):
        conf_updates["RCLONE_CONFIG"] = settings["rclone_config"]

    save_config(conf_path, conf_updates)

    dotenv_backup: Optional[str] = None
    if settings.get("sync_dotenv"):
        dotenv_path = os.path.join(SCRIPT_DIR, ".env")
        existing_dotenv = parse_shell_kv_file(dotenv_path)
        dotenv_backup = backup_file(dotenv_path)
        real_home = settings["real_home"]
        save_config(
            dotenv_path,
            {
                "PUID": existing_dotenv.get("PUID") or str(target_uid),
                "PGID": existing_dotenv.get("PGID") or str(target_gid),
                "RENDER_GID": existing_dotenv.get("RENDER_GID") or settings["render_gid"],
                "TZ": existing_dotenv.get("TZ") or settings["tz"],
                "JELLYFIN_CONFIG": existing_dotenv.get("JELLYFIN_CONFIG")
                or settings.get("jellyfin_config")
                or os.path.join(real_home, "Jellyfin", "config"),
                "JELLYFIN_CACHE": existing_dotenv.get("JELLYFIN_CACHE")
                or settings.get("jellyfin_cache")
                or os.path.join(real_home, "Jellyfin", "cache"),
                "MEDIA_DIR": media_dir,
            },
        )

    _ensure_install_dir_links(install_dir, target_uid, target_gid)

    sys_bin = settings.get("system_bin_dir")
    if sys_bin is None:
        sys_bin = "/usr/local/bin" if os.geteuid() == 0 else ""

    cleanup_res = cleanup_stale_installations(
        target_home=target_home,
        script_dir=SCRIPT_DIR,
        install_dir=install_dir,
        backup_dir=backup_dir,
        shadow_dirs=settings.get("shadow_dirs"),
        system_bin_dir=sys_bin,
        include_env_path=settings.get("shadow_dirs") is None,
    )
    settings["_cleanup_result"] = cleanup_res

    if os.geteuid() == 0:
        for d in (os.path.dirname(conf_path), state_dir, backup_dir):
            if os.path.exists(d):
                try:
                    os.chown(d, target_uid, target_gid)
                except OSError:
                    pass
        try:
            os.chown(conf_path, target_uid, target_gid)
        except OSError:
            pass
        for bkf in cleanup_res.backed_up:
            if os.path.exists(bkf):
                try:
                    os.chown(bkf, target_uid, target_gid)
                except OSError:
                    pass

    return conf_backup, dotenv_backup


def _volume_free_hint(path: str, volumes: List[Any]) -> str:
    best = None
    for v in volumes:
        mp = v.mount_point.rstrip("/") or "/"
        if mp == "/" or path == mp or path.startswith(mp + "/"):
            if best is None or len(mp) > len(best.mount_point):
                best = v
    if best:
        return f"on {best.mount_point} ({format_bytes(best.free)} free)"
    return ""


def _pick_directory_step(
    screen: TerminalScreen,
    theme: Theme,
    step_title: str,
    role: str,  # "downloads" | "media"
    current_path: str,
    report: PreflightReport,
) -> Optional[str]:
    """Multi-volume directory picker with live filesystem search & manual override."""
    while True:
        options: List[Tuple[str, str]] = []
        paths_map: List[Optional[str]] = []
        seen: set[str] = set()

        def _add(p: str, desc: str) -> None:
            clean = p.rstrip("/") or "/"
            if clean in seen:
                return
            seen.add(clean)
            vol_note = _volume_free_hint(clean, report.volumes)
            full_desc = f"{desc}  •  {vol_note}" if vol_note else desc
            options.append((clean, full_desc))
            paths_map.append(clean)

        if current_path:
            _add(current_path, "[Current / Default] Existing configuration or auto-detected path")

        if role == "media" and report.docker_jf and report.docker_jf.media_host_path:
            _add(report.docker_jf.media_host_path, "[Docker /media mount] Live Jellyfin container bind mount")

        for hp in report.hardlink_pairs:
            # Suggest whichever side fits role or both
            if role == "media":
                if any(
                    os.path.isdir(os.path.join(cand, sub))
                    for cand in (hp.dir_a, hp.dir_b)
                    for sub in ("Movies", "Shows")
                ):
                    for cand in (hp.dir_a, hp.dir_b):
                        if os.path.isdir(os.path.join(cand, "Movies")) or os.path.isdir(os.path.join(cand, "Shows")):
                            _add(cand, f"[✓ {hp.shared_count} hardlinks] Verified hardlink media root")
                else:
                    _add(hp.dir_a, f"[✓ {hp.shared_count} hardlinks] Active hardlink folder")
                    _add(hp.dir_b, f"[✓ {hp.shared_count} hardlinks] Active hardlink folder")
            else:
                for cand in (hp.dir_a, hp.dir_b):
                    if not (os.path.isdir(os.path.join(cand, "Movies")) or os.path.isdir(os.path.join(cand, "Shows"))):
                        _add(cand, f"[✓ {hp.shared_count} hardlinks] Verified hardlink upload/download folder")

        cands = report.downloads_candidates if role == "downloads" else report.media_candidates
        for d in cands:
            _add(d.path, f"[Discovered] {d.reason}")

        # Always offer quick paths on additional mounted NAS volumes
        for v in report.volumes:
            if v.is_nas_volume:
                if role == "downloads":
                    for sub in ("jellyfin/upload", "jellyfin/downloads", "Jellyfin/downloads"):
                        cand = os.path.join(v.mount_point, sub)
                        if os.path.isdir(cand):
                            _add(cand, f"[Volume {v.mount_point}] Existing directory")
                else:
                    for sub in ("media", "jellyfin/media", "Jellyfin/media"):
                        cand = os.path.join(v.mount_point, sub)
                        if os.path.isdir(cand):
                            _add(cand, f"[Volume {v.mount_point}] Existing directory")

        scan_idx = len(options)
        options.append(
            ("Search all mounted volumes for directories...", "Scans /volume*, /mnt/*, /media/*, /data/* for media & upload folders")
        )
        paths_map.append(None)

        manual_idx = len(options)
        options.append(
            ("Enter custom path manually...", "Type any directory path (e.g. /volume2/jellyfin/upload)")
        )
        paths_map.append(None)

        vol_summary = [
            f"{theme.paint('Mounted Volumes:', theme.muted)} "
            + ", ".join(f"{v.mount_point} ({format_bytes(v.free)} free)" for v in report.volumes[:4])
        ]
        if report.hardlink_pairs:
            hp0 = report.hardlink_pairs[0]
            vol_summary.append(
                f"{theme.paint('Hardlink Pair:', theme.emerald)} {hp0.dir_a} ↔ {hp0.dir_b} ({hp0.shared_count} file(s))"
            )

        choice = select_menu(
            screen,
            "SETUP WIZARD",
            step_title,
            options,
            theme,
            selected_idx=0,
            info_lines=vol_summary,
        )
        if choice is None:
            return None

        if choice == scan_idx:
            def _rescan():
                roots = [v.mount_point for v in report.volumes if v.mount_point != "/"]
                if report.real_home and os.path.isdir(report.real_home):
                    roots.append(report.real_home)
                m_dirs, d_dirs, j_dirs = scan_for_media_directories(
                    search_roots=roots or None,
                    max_depth=4,
                    time_budget=10.0,
                    target_home=report.target_home,
                )
                hl = detect_existing_hardlinks(
                    [*(d.path for d in d_dirs), *(m.path for m in m_dirs), current_path],
                )
                return m_dirs, d_dirs, j_dirs, hl

            res, err = run_with_spinner(
                screen,
                "Searching Mounted Volumes",
                "Scanning NAS volumes for Movies, Shows, downloads & upload folders...",
                _rescan,
                theme,
                banner_subtitle="SETUP WIZARD",
            )
            if not err and res:
                report.media_candidates, report.downloads_candidates, report.jellyfin_config_candidates, report.hardlink_pairs = res
            continue

        if choice == manual_idx:
            entered = modal_input(
                screen,
                step_title,
                "Enter full directory path:",
                theme,
                default=current_path,
                subtitle="Supports any volume path (e.g. /volume2/jellyfin/upload)",
                validator=lambda v: "Directory path cannot be empty." if not v.strip() else None,
            )
            if entered is None:
                continue
            return os.path.expanduser(entered.strip())

        return paths_map[choice]


def _setup_putio_headless_token(
    screen: TerminalScreen,
    theme: Theme,
    default_remote: str,
    default_conf_path: str,
    target_uid: int,
    target_gid: int,
) -> Optional[Tuple[str, str]]:
    """Guided headless Put.io OAuth token setup, live API check, and rclone.conf write."""
    modal_message(
        screen,
        "Generate a Put.io Token (Headless / NAS)",
        [
            theme.paint("On any computer with a web browser & rclone installed, run:", theme.bold, theme.white),
            theme.paint('  rclone authorize "putio"', theme.bold, theme.cyan),
            "",
            "1. Log into Put.io in your browser and click Authorize.",
            "2. Copy the JSON block (or the access_token string) printed in your terminal.",
            "3. Paste it in the next screen — Reel Sort will verify it live!",
        ],
        theme,
        kind="info",
        button_label="Next: Paste Token",
    )

    raw_tok = modal_input(
        screen,
        "Paste Put.io Token",
        "Paste JSON block or access_token string:",
        theme,
        subtitle='Example: {"access_token":"...","expiry":"0001-01-01T00:00:00Z"}',
    )
    if raw_tok is None:
        return None

    try:
        access_tok, normalized_json = extract_putio_access_token(raw_tok)
    except ValueError as exc:
        modal_message(screen, "Invalid Token Format", [theme.paint(str(exc), theme.rose)], theme, kind="danger")
        return None

    ver, err = run_with_spinner(
        screen,
        "Verifying Put.io Token",
        "Checking account with https://api.put.io/v2/account/info...",
        lambda: verify_putio_token(access_tok),
        theme,
    )
    if err:
        modal_message(screen, "Verification Error", [theme.paint(str(err), theme.rose)], theme, kind="danger")
        return None

    ok, username, avail, total, err_msg = ver
    if not ok:
        cont = modal_confirm(
            screen,
            "Put.io Verification Failed",
            [
                theme.paint(f"API check returned: {err_msg}", theme.rose),
                "Save token to rclone.conf anyway?",
            ],
            theme,
            confirm_label="Save Anyway",
            cancel_label="Cancel",
            danger=True,
        )
        if not cont:
            return None
    else:
        modal_message(
            screen,
            "Put.io Token Verified!",
            [
                theme.paint(f"✓ Authenticated as: {username}", theme.bold, theme.emerald),
                f"Cloud Space: {format_bytes(avail)} free / {format_bytes(total)} total",
            ],
            theme,
            kind="ok",
        )

    rem_name = modal_input(
        screen,
        "Rclone Remote Name",
        "Enter remote name to save in rclone.conf:",
        theme,
        default=default_remote or "put.io",
        validator=lambda v: "Remote name cannot be empty." if not v.strip() else None,
    )
    if rem_name is None:
        return None

    conf_dest = modal_input(
        screen,
        "rclone.conf Path",
        "Path to write rclone configuration:",
        theme,
        default=default_conf_path,
        validator=lambda v: "Path cannot be empty." if not v.strip() else None,
    )
    if conf_dest is None:
        return None

    write_rclone_putio_remote(conf_dest.strip(), rem_name.strip(), normalized_json, uid=target_uid, gid=target_gid)
    return rem_name.strip(), conf_dest.strip()


def _pick_or_setup_remote(
    screen: TerminalScreen,
    theme: Theme,
    report: PreflightReport,
    target_uid: int,
    target_gid: int,
) -> Optional[Tuple[str, str]]:
    """Step 5: Dynamic rclone / Put.io remote selector, live verifier, and token generator."""
    remotes = list(report.rclone_remotes)
    cur_remote = report.cfg.remote_name or "put.io"
    default_rc = (
        report.cfg.rclone_config
        or (remotes[0].config_path if remotes else "")
        or ("/root/.config/rclone/rclone.conf" if os.geteuid() == 0 else os.path.join(report.target_home, ".config", "rclone", "rclone.conf"))
    )

    while True:
        opts: List[Tuple[str, str]] = []
        default_idx = 0
        for idx, rr in enumerate(remotes):
            tok_desc = f"token {rr.token_hint}" if rr.has_token else "no token"
            cur_tag = " [Current]" if rr.name == cur_remote else ""
            opts.append(
                (f"{rr.name} ({rr.remote_type}){cur_tag}", f"{tok_desc}  •  {rr.config_path}")
            )
            if rr.name == cur_remote:
                default_idx = idx

        test_idx = len(opts)
        opts.append(("Test an existing Put.io token live", "Verifies token against api.put.io/v2/account/info"))

        gen_idx = len(opts)
        opts.append(("Generate / paste a Put.io token (Headless NAS helper)", "Walks through `rclone authorize \"putio\"` and writes rclone.conf"))

        rclone_cfg_idx = len(opts)
        opts.append(("Run interactive `rclone config` shell", "Opens rclone's built-in configuration wizard"))

        custom_idx = len(opts)
        opts.append(("Enter custom remote name manually", f"Keep or type a remote name (current: {cur_remote})"))

        sel = select_menu(
            screen,
            "SETUP WIZARD",
            "Step 5/6 — Put.io & Cloud Rclone Remote",
            opts,
            theme,
            selected_idx=default_idx,
        )
        if sel is None:
            return None

        if sel < len(remotes):
            chosen = remotes[sel]
            return chosen.name, chosen.config_path

        if sel == test_idx:
            putio_cands = [r for r in remotes if r.access_token]
            if not putio_cands:
                modal_message(
                    screen,
                    "No Token Found",
                    ["No readable rclone remotes with an access_token were found."],
                    theme,
                    kind="warn",
                )
                continue
            r_to_test = next((r for r in putio_cands if r.name == cur_remote), putio_cands[0])
            ver, err = run_with_spinner(
                screen,
                f"Testing Put.io Remote '{r_to_test.name}'",
                "Querying https://api.put.io/v2/account/info...",
                lambda: verify_putio_token(r_to_test.access_token),
                theme,
            )
            if err:
                modal_message(screen, "Error", [theme.paint(str(err), theme.rose)], theme, kind="danger")
            else:
                ok, uname, avail, total, msg = ver
                if ok:
                    modal_message(
                        screen,
                        f"Put.io Remote '{r_to_test.name}' Valid",
                        [
                            theme.paint(f"✓ Account: {uname}", theme.bold, theme.emerald),
                            f"Space:     {format_bytes(avail)} free / {format_bytes(total)}",
                            f"Config:    {r_to_test.config_path}",
                        ],
                        theme,
                        kind="ok",
                    )
                else:
                    modal_message(
                        screen,
                        f"Put.io Remote '{r_to_test.name}' Failed",
                        [theme.paint(f"✗ {msg}", theme.rose), f"Config: {r_to_test.config_path}"],
                        theme,
                        kind="danger",
                    )
            continue

        if sel == gen_idx:
            res = _setup_putio_headless_token(screen, theme, cur_remote, default_rc, target_uid, target_gid)
            if res:
                cur_remote, default_rc = res
                remotes = discover_rclone_configs(target_home=report.target_home, real_home=report.real_home)
                report.rclone_remotes = remotes
                return cur_remote, default_rc
            continue

        if sel == rclone_cfg_idx:
            if not shutil.which("rclone"):
                modal_message(screen, "rclone Not Found", ["Install rclone first to run rclone config."], theme, kind="warn")
                continue
            with screen.suspend():
                rc_env = dict(os.environ)
                if default_rc:
                    rc_env["RCLONE_CONFIG"] = default_rc
                subprocess.run(["rclone", "config"], env=rc_env)
            remotes = discover_rclone_configs(target_home=report.target_home, real_home=report.real_home)
            report.rclone_remotes = remotes
            continue

        if sel == custom_idx:
            custom_rem = modal_input(
                screen,
                "Custom Remote Name",
                "Enter rclone remote name:",
                theme,
                default=cur_remote,
                validator=lambda v: "Remote name cannot be empty." if not v.strip() else None,
            )
            if custom_rem is not None:
                return custom_rem.strip(), report.cfg.rclone_config


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Jellyfin Reel Sort — Setup & Installer Wizard")
    parser.add_argument("--check", "--audit", action="store_true", help="Read-only preflight audit (zero changes)")
    parser.add_argument("--cleanup", action="store_true", help="Clean up stale/shadowing Reel Sort copies across PATH and refresh symlinks")
    parser.add_argument("--non-interactive", "-y", "--yes", action="store_true", help="Preserve/apply defaults without TUI")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    args = parser.parse_args(argv)

    target_user = os.environ.get("TARGET_USER") or pwd.getpwuid(os.geteuid()).pw_name
    target_home = os.environ.get("TARGET_HOME") or os.path.expanduser(f"~{target_user}")
    real_home = os.path.realpath(target_home) if os.path.exists(target_home) else target_home
    target_uid = int(os.environ.get("TARGET_UID") or os.geteuid())
    target_gid = int(os.environ.get("TARGET_GID") or os.getegid())

    default_install_dir = os.path.join(target_home, ".local", "bin")
    default_conf_path = os.path.join(target_home, ".config", "jellyfin-reel-sort.conf")
    state_dir = os.path.join(target_home, ".local", "state", "jellyfin-reel-sort")
    backup_dir = os.path.join(state_dir, "backups")

    if args.check:
        report = run_preflight_audit(target_user, target_home, SCRIPT_DIR, scan_volumes=True)
        print(format_preflight_report(report))
        return 0

    if args.cleanup:
        _ensure_install_dir_links(default_install_dir, target_uid, target_gid)
        sys_bin = "/usr/local/bin" if os.geteuid() == 0 else ""
        cleanup_res = cleanup_stale_installations(
            target_home=target_home,
            script_dir=SCRIPT_DIR,
            install_dir=default_install_dir,
            backup_dir=backup_dir,
            system_bin_dir=sys_bin,
            include_env_path=True,
        )
        if os.geteuid() == 0 and cleanup_res.backed_up:
            for d in (state_dir, backup_dir):
                if os.path.exists(d):
                    try:
                        os.chown(d, target_uid, target_gid)
                    except OSError:
                        pass
            for bkf in cleanup_res.backed_up:
                try:
                    os.chown(bkf, target_uid, target_gid)
                except OSError:
                    pass
        git_status = inspect_git_repo(SCRIPT_DIR)
        print("======================================================================")
        print("  Jellyfin Reel Sort — PATH & Legacy Script Cleanup")
        print("======================================================================")
        print(f"  Repo Directory:    {SCRIPT_DIR}")
        print(f"  User Bin Links:    {default_install_dir}")
        for line in _format_cleanup_lines(cleanup_res, git_status):
            print(f"  {line}")
        if not cleanup_res.replaced and not cleanup_res.unwritable:
            print("  No stale or shadowing Reel Sort copies found in PATH.")
        print("======================================================================")
        return 0

    render_gid = detect_render_gid()
    tz_val = detect_timezone()

    theme = Theme(no_color=args.no_color or None)
    is_tty = os.isatty(sys.stdin.fileno()) and os.isatty(sys.stdout.fileno())

    py_bin = install_python_dependencies(target_user, target_home, target_uid, target_gid)

    if args.non_interactive or not is_tty:
        report = run_preflight_audit(target_user, target_home, SCRIPT_DIR, scan_volumes=False)
        cfg = report.cfg
        conf_path = cfg.config_file or default_conf_path
        jf_status = check_jellyfin_status(cfg.jellyfin_url)
        dotenv_exists = bool(report.dotenv_file)

        settings: Dict[str, Any] = {
            "target_user": target_user,
            "target_home": target_home,
            "real_home": real_home,
            "target_uid": target_uid,
            "target_gid": target_gid,
            "downloads_dir": cfg.downloads_dir,
            "media_dir": cfg.media_dir,
            "shows_dir": cfg.shows_dir,
            "movies_dir": cfg.movies_dir,
            "cleanup_mode": cfg.cleanup_mode,
            "archive_dir": cfg.archive_dir if cfg.cleanup_mode == "move" else "",
            "download_subtitles": cfg.download_subtitles,
            "subtitle_languages": cfg.subtitle_languages,
            "python_bin": py_bin,
            "remote_name": cfg.remote_name,
            "rclone_config": cfg.rclone_config,
            "jellyfin_url": jf_status.url or cfg.jellyfin_url or "http://localhost:8096",
            "jellyfin_api_key": cfg.jellyfin_api_key,
            "log_file": cfg.log_file,
            "install_dir": default_install_dir,
            "conf_path": conf_path,
            "render_gid": render_gid,
            "tz": tz_val,
            "sync_dotenv": not dotenv_exists,
        }
        conf_bak, _ = _apply_installation(settings)
        print(f"\n[+] Installation complete! Config saved to {conf_path}")
        if conf_bak:
            print(f"    Backup created: {conf_bak}")
        cleanup_res = settings.get("_cleanup_result")
        if isinstance(cleanup_res, CleanupResult):
            for line in _format_cleanup_lines(cleanup_res, report.git_status):
                print(f"    {line}")
        print(f"    Run '{default_install_dir}/reel-sort.sh' or '{default_install_dir}/delete.sh' to begin.")
        return 0

    with TerminalScreen() as screen:
        report, err = run_with_spinner(
            screen,
            "Discovering Existing NAS Setup",
            "Scanning volumes, Docker mounts, hardlinks, symlinks, cron & rclone...",
            lambda: run_preflight_audit(target_user, target_home, SCRIPT_DIR, scan_volumes=True),
            theme,
            banner_subtitle="SETUP WIZARD",
        )
        if err:
            modal_message(screen, "Discovery Error", [theme.paint(str(err), theme.rose)], theme, kind="danger")
            return 1

        cfg = report.cfg
        conf_path = cfg.config_file or default_conf_path
        jf_status = check_jellyfin_status(cfg.jellyfin_url)

        home_note = f"{target_home} → {real_home} (NAS symlink)" if report.home_is_symlink else real_home
        diag_lines = [
            f"{theme.paint('Target User:', theme.muted)}     {theme.paint(target_user, theme.bold, theme.emerald)} (UID {target_uid}, GID {target_gid})",
            f"{theme.paint('Home Path:', theme.muted)}       {home_note}",
            f"{theme.paint('Existing Config:', theme.muted)} {conf_path if report.config_file else 'None (new install)'}",
            f"{theme.paint('Docker Jellyfin:', theme.muted)} {theme.paint(report.docker_jf.status + ' (' + (report.docker_jf.media_host_path or '/media') + ')', theme.emerald) if report.docker_jf else 'Not detected'}",
            f"{theme.paint('Volumes Found:', theme.muted)}   {len(report.volumes)} mounted  |  Hardlink pairs: {len(report.hardlink_pairs)}",
            f"{theme.paint('Symlinks / Cron:', theme.muted)} {len(report.symlinks)} PATH link(s)  |  {len(report.cron_entries)} cron job(s)",
            f"{theme.paint('Rclone Remotes:', theme.muted)}  {', '.join(r.name for r in report.rclone_remotes) if report.rclone_remotes else 'None detected'}",
            f"{theme.paint('Active Sync:', theme.muted)}     {theme.paint('PID ' + report.active_lock_pid + ' running (safe, will not interrupt)', theme.amber) if report.active_lock_pid else theme.paint('Idle', theme.emerald)}",
        ]
        stale_entries = [s for s in report.symlinks if not s.points_to_repo]
        if stale_entries:
            diag_lines.append(
                f"{theme.paint('PATH Warning:', theme.amber)}    {len(stale_entries)} stale/external script(s) shadowing repo (will be cleaned & backed up)"
            )
        if report.git_status and report.git_status.modified_scripts:
            diag_lines.append(
                f"{theme.paint('Git Edits:', theme.amber)}       {len(report.git_status.modified_scripts)} locally edited script(s): {', '.join(report.git_status.modified_scripts[:3])}"
            )

        proceed = modal_confirm(
            screen,
            "Jellyfin Reel Sort — Zero-Downtime Setup & Discovery",
            diag_lines + ["", "Existing config, API keys, Docker containers & active cron jobs will be preserved."],
            theme,
            confirm_label="Start Wizard",
            cancel_label="Exit",
            default_confirm=True,
        )
        if not proceed:
            return 0

        if report.git_status and report.git_status.modified_scripts:
            upd_ok = modal_confirm(
                screen,
                "Back Up Local Script Edits & Update Repo?",
                [
                    theme.paint("Detected local edits in tracked repo script(s):", theme.amber),
                    *(f"  • {m}" for m in report.git_status.modified_scripts[:5]),
                    "",
                    f"Back up edited files into {backup_dir}, restore clean repo copies, and run git pull?",
                ],
                theme,
                confirm_label="Back Up & Update",
                cancel_label="Skip Git Update",
                default_confirm=True,
            )
            if upd_ok:
                res, g_err = run_with_spinner(
                    screen,
                    "Updating Repository",
                    "Backing up local edits & pulling latest updates...",
                    lambda: backup_and_update_git_repo(SCRIPT_DIR, backup_dir),
                    theme,
                )
                if g_err:
                    modal_message(screen, "Git Update Warning", [theme.paint(str(g_err), theme.amber)], theme, kind="warn")
                else:
                    ok_pull, baks, pull_msg = res
                    if ok_pull:
                        msg_lines = [theme.paint("✓ Repository updated cleanly!", theme.bold, theme.emerald), pull_msg]
                        if baks:
                            msg_lines.append(f"Backed up local edits to: {backup_dir}")
                        modal_message(screen, "Repository Updated", msg_lines, theme, kind="ok")
                    else:
                        modal_message(
                            screen,
                            "Git Update Issue",
                            [theme.paint(pull_msg, theme.amber), "Continuing wizard with current repo files."],
                            theme,
                            kind="warn",
                        )

        downloads_dir = _pick_directory_step(
            screen,
            theme,
            "Step 1/6 — Downloads / Upload Ingest Directory",
            "downloads",
            cfg.downloads_dir,
            report,
        )
        if downloads_dir is None:
            return 0

        default_media = cfg.media_dir
        if not report.config_file and report.docker_jf and report.docker_jf.media_host_path:
            default_media = report.docker_jf.media_host_path

        media_dir = _pick_directory_step(
            screen,
            theme,
            "Step 2/6 — Jellyfin Media Root Directory",
            "media",
            default_media,
            report,
        )
        if media_dir is None:
            return 0

        fs_ok, fs_msg = same_filesystem(downloads_dir, media_dir)
        if not fs_ok:
            cont = modal_confirm(
                screen,
                "Cross-Filesystem Warning",
                [
                    theme.paint(f"⚠ {fs_msg}", theme.amber),
                    "Hardlinks require both folders on the same volume/partition (e.g. both on /volume1 or both on /volume2).",
                ],
                theme,
                confirm_label="Continue Anyway",
                cancel_label="Abort Setup",
                danger=True,
            )
            if not cont:
                return 0

        cleanup_modes = ("none", "delete", "move")
        cleanup_idx_default = cleanup_modes.index(cfg.cleanup_mode) if cfg.cleanup_mode in cleanup_modes else 0
        cleanup_idx = select_menu(
            screen,
            "SETUP WIZARD",
            "Step 3/6 — Cleanup Mode After Linking",
            [
                ("none (Recommended)", "Keep original downloads intact for rclone --size-only & seeding."),
                ("delete", "Delete source downloads immediately after creating library hardlink."),
                ("move", "Move processed source files into a separate archive folder."),
            ],
            theme,
            selected_idx=cleanup_idx_default,
        )
        if cleanup_idx is None:
            return 0
        cleanup_mode = cleanup_modes[cleanup_idx]

        archive_dir = ""
        if cleanup_mode == "move":
            archive_in = modal_input(
                screen,
                "Step 3b — Archive Directory",
                "Enter archive directory for processed files:",
                theme,
                default=cfg.archive_dir or os.path.join(real_home, "Jellyfin", "processed"),
            )
            if archive_in is None:
                return 0
            archive_dir = os.path.expanduser(archive_in.strip())

        sub_idx = select_menu(
            screen,
            "SETUP WIZARD",
            "Step 4/6 — Automatic Subtitle Downloads",
            [
                ("Enable Automatic Subtitles (Recommended)", "Fetch missing subtitles via Subliminal providers."),
                ("Disable Online Subtitles", "Fast mode: still links packaged .srt/.vtt subtitles."),
            ],
            theme,
            selected_idx=0 if cfg.enable_subtitles else 1,
        )
        if sub_idx is None:
            return 0
        download_subs = "true" if sub_idx == 0 else "false"
        sub_langs = cfg.subtitle_languages or "en"
        if sub_idx == 0:
            lang_in = modal_input(
                screen,
                "Subtitle Languages",
                "Enter comma-separated language codes:",
                theme,
                default=sub_langs,
                subtitle="Examples: en, es, fr",
            )
            if lang_in is None:
                return 0
            sub_langs = lang_in.strip() or "en"

        remote_res = _pick_or_setup_remote(screen, theme, report, target_uid, target_gid)
        if remote_res is None:
            return 0
        remote_name, rclone_conf_path = remote_res

        jf_key = modal_input(
            screen,
            "Step 6/6 — Jellyfin API Key (Optional)",
            "Enter Jellyfin API key for auto-refresh (or leave blank):",
            theme,
            default=cfg.jellyfin_api_key,
            subtitle=f"Server: {jf_status.url or cfg.jellyfin_url or 'http://localhost:8096'}  (Dashboard → API Keys)",
        )
        if jf_key is None:
            return 0

        sync_dotenv = True
        if report.dotenv_file:
            env_choice = select_menu(
                screen,
                "SETUP WIZARD",
                "Existing Docker .env Detected",
                [
                    ("Keep existing .env untouched (Recommended)", f"Preserves {report.dotenv_file} (PUID/PGID, paths, zero Docker changes)"),
                    ("Update .env MEDIA_DIR (creates .bak backup)", "Updates MEDIA_DIR while keeping existing PUID/PGID/CONFIG/CACHE"),
                ],
                theme,
                selected_idx=0,
            )
            if env_choice is None:
                return 0
            sync_dotenv = env_choice == 1

        # Preserve Shows/Movies subfolder names if customized & existing under media_dir
        shows_dir = cfg.shows_dir if (cfg.shows_dir and cfg.media_dir == media_dir) else os.path.join(media_dir, "Shows")
        movies_dir = cfg.movies_dir if (cfg.movies_dir and cfg.media_dir == media_dir) else os.path.join(media_dir, "Movies")

        existing_conf_map = parse_shell_kv_file(conf_path)
        state_dir = os.path.join(target_home, ".local", "state", "jellyfin-reel-sort")
        log_file = cfg.log_file or _resolve_default_log_file(existing_conf_map, state_dir)

        summary_lines = [
            f"User:        {target_user} ({target_uid}:{target_gid})",
            f"Downloads:   {downloads_dir}",
            f"Media Root:  {media_dir}",
            f"Same FS:     {'Yes (hardlinks OK)' if fs_ok else 'No (cross-device warning)'}",
            f"Cleanup:     {cleanup_mode}",
            f"Subtitles:   {download_subs} ({sub_langs})",
            f"Remote:      {remote_name}" + (f" ({rclone_conf_path})" if rclone_conf_path else ""),
            f"API Key:     {_mask_secret(jf_key.strip())}",
            f"Log File:    {log_file}",
            f"Config File: {conf_path}",
            f"Docker .env: {'Update (with backup)' if sync_dotenv else 'Keep untouched'}",
        ]
        ok = modal_confirm(
            screen,
            "Confirm Configuration",
            summary_lines,
            theme,
            confirm_label="Save Config & Symlinks",
            cancel_label="Cancel",
            default_confirm=True,
        )
        if not ok:
            return 0

        install_settings: Dict[str, Any] = {
            "target_user": target_user,
            "target_home": target_home,
            "real_home": real_home,
            "target_uid": target_uid,
            "target_gid": target_gid,
            "downloads_dir": downloads_dir,
            "media_dir": media_dir,
            "shows_dir": shows_dir,
            "movies_dir": movies_dir,
            "cleanup_mode": cleanup_mode,
            "archive_dir": archive_dir,
            "download_subtitles": download_subs,
            "subtitle_languages": sub_langs,
            "python_bin": py_bin,
            "remote_name": remote_name,
            "rclone_config": rclone_conf_path,
            "jellyfin_url": jf_status.url or cfg.jellyfin_url or "http://localhost:8096",
            "jellyfin_api_key": jf_key.strip(),
            "log_file": log_file,
            "install_dir": default_install_dir,
            "conf_path": conf_path,
            "render_gid": render_gid,
            "tz": tz_val,
            "jellyfin_config": report.docker_jf.config_host_path if report.docker_jf else "",
            "jellyfin_cache": report.docker_jf.cache_host_path if report.docker_jf else "",
            "sync_dotenv": sync_dotenv,
        }
        conf_bak, env_bak = _apply_installation(install_settings)

        done_lines = [
            theme.paint("Setup Complete (Zero Downtime)!", theme.bold, theme.emerald),
            f"Config saved: {conf_path}",
            f"Symlinked in: {default_install_dir}",
        ]
        if conf_bak:
            done_lines.append(f"Config backup: {truncate_ansi(conf_bak, 62)}")
        if env_bak:
            done_lines.append(f".env backup:   {truncate_ansi(env_bak, 62)}")
        cleanup_res = install_settings.get("_cleanup_result")
        if isinstance(cleanup_res, CleanupResult):
            for cl in _format_cleanup_lines(cleanup_res):
                done_lines.append(truncate_ansi(cl, 74))
        done_lines.extend(
            [
                "",
                theme.paint("Quick Commands:", theme.bold, theme.cyan),
                "  reel-sort.sh   |  delete.sh   |  get_movie.sh   |  initial-import.sh",
            ]
        )
        if report.cron_entries:
            done_lines.append(theme.paint(f"Active cron preserved: {len(report.cron_entries)} job(s)", theme.emerald))
        else:
            done_lines.append(
                theme.paint("Cron (every 15m):", theme.muted)
                + f" */15 * * * * {SCRIPT_DIR}/putsync.sh >> {log_file} 2>&1"
            )
        modal_message(screen, "Setup Complete", done_lines, theme, kind="ok")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
