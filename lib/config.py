"""Shared configuration, path discovery, Jellyfin API, and media helper utilities."""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

VIDEO_EXTENSIONS: Tuple[str, ...] = (
    ".mkv",
    ".mp4",
    ".avi",
    ".m4v",
    ".mov",
    ".ts",
    ".wmv",
    ".webm",
)
SUBTITLE_EXTENSIONS: Tuple[str, ...] = (".srt", ".vtt", ".ass", ".ssa", ".sub", ".idx")
INCOMPLETE_EXTENSIONS: Tuple[str, ...] = (".partial", ".crdownload", ".tmp", ".part")

SAMPLE_DIR_NAMES = {
    "sample",
    "samples",
    "trailer",
    "trailers",
    "extras",
    "extra",
    "featurettes",
    "featurette",
    "bonus",
    "deleted scenes",
    "behind the scenes",
}

ACRONYMS = {
    "FBI",
    "CIA",
    "NCIS",
    "CSI",
    "SWAT",
    "NYC",
    "USA",
    "UK",
    "TV",
    "II",
    "III",
    "IV",
    "VI",
    "VII",
    "VIII",
    "IX",
    "X",
    "XI",
    "XII",
    "NASA",
    "UFO",
    "HBO",
    "BBC",
    "FX",
    "AI",
    "VR",
    "DNA",
    "ER",
    "LA",
    "SF",
    "PD",
    "MD",
    "DJ",
    "MC",
    "OK",
    "VIP",
    "MVP",
    "2D",
    "3D",
    "4K",
}

MINOR_WORDS = {
    "a",
    "an",
    "and",
    "as",
    "at",
    "but",
    "by",
    "for",
    "in",
    "nor",
    "of",
    "on",
    "or",
    "the",
    "to",
    "vs",
    "v",
}

_DISCOVERED_JELLYFIN_URL: Optional[str] = None


@dataclass
class DiskUsage:
    total: int
    used: int
    free: int
    percent: float
    path: str


@dataclass
class JellyfinStatus:
    online: bool
    url: str = ""
    server_name: str = ""
    version: str = ""
    error: str = ""


@dataclass
class ReelConfig:
    downloads_dir: str
    media_dir: str
    shows_dir: str
    movies_dir: str
    cleanup_mode: str = "none"
    archive_dir: str = ""
    download_subtitles: str = "true"
    subtitle_languages: str = "en"
    subtitle_providers: str = ""
    subtitle_delay: float = 2.0
    enable_subtitles: bool = True
    jellyfin_url: str = ""
    jellyfin_api_key: str = ""
    remote_name: str = "put.io"
    rclone_config: str = ""
    log_file: str = ""
    lock_file: str = "/tmp/jellyfin_reel_sort.lock"
    sync_transfers: int = 1
    sync_streams: int = 4
    modem_warmup: str = "true"
    puid: str = ""
    pgid: str = ""
    render_gid: str = ""
    tz: str = ""
    jellyfin_config: str = ""
    jellyfin_cache: str = ""
    config_file: Optional[str] = None
    script_dir: str = ""


def _clean_dir_path(path: str) -> str:
    if not path:
        return ""
    expanded = os.path.expanduser(path.strip())
    if expanded == "/":
        return "/"
    return expanded.rstrip("/")


def _expand_shell_vars(val: str) -> str:
    home = os.path.expanduser("~")
    val = val.replace("${HOME}", home).replace("$HOME", home)
    if val.startswith("~"):
        val = os.path.expanduser(val)
    return val


def parse_shell_kv_file(path: str) -> Dict[str, str]:
    """Parse a shell-style .conf or .env file safely into a dict."""
    result: Dict[str, str] = {}
    if not path or not os.path.isfile(path):
        return result

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue

            key, val = line.split("=", 1)
            key = key.strip()
            if not key or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
                continue

            val = val.strip()
            m_dq = re.match(r'^"((?:[^"\\]|\\.)*)"(?:\s+#.*|\s*#.*)?$', val)
            m_sq = re.match(r"^'([^']*)'(?:\s+#.*|\s*#.*)?$", val)
            if m_dq:
                inner = m_dq.group(1)
                inner = inner.replace('\\"', '"').replace("\\\\", "\\")
                parsed = _expand_shell_vars(inner)
            elif m_sq:
                parsed = m_sq.group(1)
            else:
                # Strip inline comment on unquoted value
                m = re.match(r"^(.*?)(?:\s+#.*)?$", val)
                clean_unquoted = m.group(1).strip() if m else val
                parsed = _expand_shell_vars(clean_unquoted)

            result[key] = parsed
    return result


def backup_file(path: str) -> Optional[str]:
    """Create a timestamped backup copy of path before modifying it; returns backup path or None."""
    if not path or not os.path.isfile(path):
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    bak_path = f"{path}.bak.{stamp}"
    counter = 1
    while os.path.exists(bak_path):
        bak_path = f"{path}.bak.{stamp}.{counter}"
        counter += 1
    shutil.copy2(path, bak_path)
    return bak_path


def save_config(path: str, updates: Dict[str, Any]) -> None:
    """Safely update or append key=value entries in a config/.env file."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    existing_lines: List[str] = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            existing_lines = f.read().splitlines()

    def _format_kv(k: str, v: Any) -> str:
        s = str(v)
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'{k}="{escaped}"'

    remaining = dict(updates)
    out_lines: List[str] = []
    key_pattern = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")

    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            m = key_pattern.match(line)
            if m and m.group(1) in remaining:
                k = m.group(1)
                prefix = "export " if stripped.startswith("export ") else ""
                out_lines.append(f"{prefix}{_format_kv(k, remaining.pop(k))}")
                continue
        out_lines.append(line)

    if remaining:
        if out_lines and out_lines[-1].strip():
            out_lines.append("")
        for k, v in remaining.items():
            out_lines.append(_format_kv(k, v))

    content = "\n".join(out_lines) + "\n"
    fd, tmp_path = tempfile.mkstemp(prefix=".cfg_", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
            tmp_f.write(content)
        if os.path.isfile(path):
            try:
                st = os.stat(path)
                os.chmod(tmp_path, st.st_mode & 0o777)
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def find_config_file(explicit_path: Optional[str] = None) -> Optional[str]:
    """Locate jellyfin-reel-sort.conf across explicit path, env, user homes, NAS volumes, and /etc."""
    candidates: List[Optional[str]] = [
        explicit_path,
        os.environ.get("JELLYFIN_SORT_CONFIG"),
    ]
    for env_home in (os.environ.get("TARGET_HOME"), os.environ.get("TARGET_REAL_HOME")):
        if env_home:
            candidates.append(os.path.join(env_home, ".config", "jellyfin-reel-sort.conf"))
    candidates.extend(
        [
            os.path.expanduser("~/.config/jellyfin-reel-sort.conf"),
            "/etc/jellyfin-reel-sort.conf",
            "/root/.config/jellyfin-reel-sort.conf",
        ]
    )
    for h in sorted(glob.glob("/home/*/.config/jellyfin-reel-sort.conf")):
        candidates.append(h)
    for h in sorted(glob.glob("/volume*/home/*/.config/jellyfin-reel-sort.conf")):
        candidates.append(h)

    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def discover_directory(candidates: List[str]) -> Optional[str]:
    """Return the first existing directory from a list of literal or glob patterns."""
    for item in candidates:
        if not item:
            continue
        expanded = os.path.expanduser(item)
        for match in sorted(glob.glob(expanded)):
            if os.path.isdir(match):
                return os.path.realpath(match)
    return None


def find_subfolder_ci(parent_dir: str, target_name: str) -> Optional[str]:
    """Case-insensitive search for a subfolder inside parent_dir."""
    if not parent_dir or not os.path.isdir(parent_dir):
        return None
    try:
        for entry in os.listdir(parent_dir):
            full = os.path.join(parent_dir, entry)
            if os.path.isdir(full) and entry.lower() == target_name.lower():
                return full
    except OSError:
        pass
    return None


def _default_real_home() -> str:
    for env_home in (os.environ.get("TARGET_REAL_HOME"), os.environ.get("TARGET_HOME")):
        if env_home and os.path.exists(env_home):
            return os.path.realpath(env_home)
    home = os.path.expanduser("~")
    if home and os.path.exists(home):
        return os.path.realpath(home)
    return home or "/tmp"


def load_config(
    cli_overrides: Optional[Dict[str, Any]] = None,
    script_dir: Optional[str] = None,
    config_file: Optional[str] = None,
    auto_discover: bool = True,
) -> ReelConfig:
    """
    Load configuration with unified precedence:
      1. CLI overrides
      2. Environment variables
      3. Config file (jellyfin-reel-sort.conf)
      4. Repo .env file
      5. Smart auto-discovery / dynamic defaults (zero hardcoded usernames)
    """
    cli = dict(cli_overrides or {})
    repo_dir = script_dir or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    cfg_path = find_config_file(config_file) if auto_discover or config_file else None
    if config_file and os.path.isfile(config_file):
        cfg_path = config_file

    conf_vals = parse_shell_kv_file(cfg_path) if cfg_path else {}

    env_file = os.path.join(repo_dir, ".env")
    dotenv_vals = parse_shell_kv_file(env_file) if os.path.isfile(env_file) else {}

    def get_val(key: str, default: str = "") -> str:
        if key in cli and cli[key] is not None and str(cli[key]) != "":
            return str(cli[key])
        env_v = os.environ.get(key)
        if env_v is not None and env_v != "":
            return env_v
        if key in conf_vals and conf_vals[key] != "":
            return conf_vals[key]
        if key in dotenv_vals and dotenv_vals[key] != "":
            return dotenv_vals[key]
        return default

    real_home = _default_real_home()

    downloads_dir = _clean_dir_path(get_val("DOWNLOADS_DIR"))
    media_dir = _clean_dir_path(get_val("MEDIA_DIR") or get_val("MEDIA_BASE"))
    shows_dir = _clean_dir_path(get_val("SHOWS_DIR"))
    movies_dir = _clean_dir_path(get_val("MOVIES_DIR"))

    # Auto-discover ONLY when paths were not explicitly configured
    if not downloads_dir:
        if auto_discover:
            found_dl = discover_directory([
                os.path.join(real_home, "Jellyfin", "downloads"),
                os.path.expanduser("~/Jellyfin/downloads"),
                os.path.expanduser("~/downloads"),
                os.path.expanduser("~/Downloads"),
                "/volume*/home/*/Jellyfin/downloads",
                "/volume*/jellyfin/upload",
                "/volume*/Jellyfin/upload",
                "/volume*/upload",
                "/volume*/jellyfin/downloads",
                "/volume*/Jellyfin/downloads",
                "/volume*/*/downloads",
                "/volume*/downloads",
                "/volume*/Downloads",
                "/mnt/*/jellyfin/*",
                "/mnt/*/downloads",
                "/srv/*/jellyfin/*",
                "/media/downloads",
                "/data/downloads",
                "/downloads",
            ])
            downloads_dir = found_dl or os.path.join(real_home, "Jellyfin", "downloads")
        else:
            downloads_dir = os.path.join(real_home, "Jellyfin", "downloads")

    if not media_dir:
        if auto_discover:
            found_media = discover_directory([
                os.path.join(real_home, "Jellyfin", "media"),
                os.path.expanduser("~/Jellyfin/media"),
                os.path.expanduser("~/media"),
                os.path.expanduser("~/Media"),
                "/volume*/home/*/Jellyfin/media",
                "/volume*/Jellyfin/media",
                "/volume*/jellyfin/media",
                "/volume*/*/media",
                "/volume*/media",
                "/volume*/Media",
                "/volume*/video",
                "/mnt/*/media",
                "/mnt/*/Media",
                "/srv/*/media",
                "/media",
                "/data/media",
            ])
            media_dir = found_media or os.path.join(real_home, "Jellyfin", "media")
        else:
            media_dir = os.path.join(real_home, "Jellyfin", "media")

    if not shows_dir:
        for name in ("Shows", "TV Shows", "TV", "Series"):
            sub = find_subfolder_ci(media_dir, name)
            if sub:
                shows_dir = sub
                break
        if not shows_dir:
            shows_dir = os.path.join(media_dir, "Shows")

    if not movies_dir:
        for name in ("Movies", "Films"):
            sub = find_subfolder_ci(media_dir, name)
            if sub:
                movies_dir = sub
                break
        if not movies_dir:
            movies_dir = os.path.join(media_dir, "Movies")

    cleanup_mode = get_val("CLEANUP_MODE", "none").lower()
    if cleanup_mode not in ("none", "delete", "move"):
        cleanup_mode = "none"

    archive_dir = _clean_dir_path(get_val("ARCHIVE_DIR")) or os.path.join(real_home, "Jellyfin", "processed")

    download_subtitles = get_val("DOWNLOAD_SUBTITLES", "true").lower()
    if "ENABLE_SUBTITLES" in cli and cli["ENABLE_SUBTITLES"] is not None:
        enable_subs = str(cli["ENABLE_SUBTITLES"]).strip().lower() in ("1", "true", "yes", "on")
        download_subtitles = "true" if enable_subs else "false"
    elif "ENABLE_SUBTITLES" in os.environ and os.environ["ENABLE_SUBTITLES"] != "":
        enable_subs = os.environ["ENABLE_SUBTITLES"].strip().lower() in ("1", "true", "yes", "on")
        download_subtitles = "true" if enable_subs else "false"
    else:
        enable_subs = download_subtitles in ("1", "true", "yes", "on")

    subtitle_languages = get_val("SUBTITLE_LANGUAGES", "en")
    subtitle_providers = get_val("SUBTITLE_PROVIDERS", "")
    try:
        subtitle_delay = float(get_val("SUBTITLE_DELAY", "2.0"))
    except ValueError:
        subtitle_delay = 2.0

    jellyfin_url = get_val("JELLYFIN_URL", "").rstrip("/")
    jellyfin_api_key = get_val("JELLYFIN_API_KEY", "")
    remote_name = get_val("REMOTE_NAME", "put.io")
    rclone_config = get_val("RCLONE_CONFIG", "")
    log_file = get_val("LOG_FILE", "")
    lock_file = get_val("LOCK_FILE", "/tmp/jellyfin_reel_sort.lock")
    modem_warmup = get_val("MODEM_WARMUP", "true")

    try:
        sync_transfers = int(get_val("SYNC_TRANSFERS", "1"))
    except ValueError:
        sync_transfers = 1
    try:
        sync_streams = int(get_val("SYNC_STREAMS", "4"))
    except ValueError:
        sync_streams = 4

    return ReelConfig(
        downloads_dir=downloads_dir,
        media_dir=media_dir,
        shows_dir=shows_dir,
        movies_dir=movies_dir,
        cleanup_mode=cleanup_mode,
        archive_dir=archive_dir,
        download_subtitles=download_subtitles,
        subtitle_languages=subtitle_languages,
        subtitle_providers=subtitle_providers,
        subtitle_delay=subtitle_delay,
        enable_subtitles=enable_subs,
        jellyfin_url=jellyfin_url,
        jellyfin_api_key=jellyfin_api_key,
        remote_name=remote_name,
        rclone_config=rclone_config,
        log_file=log_file,
        lock_file=lock_file,
        sync_transfers=sync_transfers,
        sync_streams=sync_streams,
        modem_warmup=modem_warmup,
        puid=get_val("PUID", ""),
        pgid=get_val("PGID", ""),
        render_gid=get_val("RENDER_GID", ""),
        tz=get_val("TZ", ""),
        jellyfin_config=_clean_dir_path(get_val("JELLYFIN_CONFIG")),
        jellyfin_cache=_clean_dir_path(get_val("JELLYFIN_CACHE")),
        config_file=cfg_path,
        script_dir=repo_dir,
    )


def discover_jellyfin_url(configured_url: str = "", use_cache: bool = True) -> str:
    """Probe localhost and Docker port mappings to find a running Jellyfin instance."""
    global _DISCOVERED_JELLYFIN_URL
    if configured_url:
        return configured_url.rstrip("/")
    if use_cache and _DISCOVERED_JELLYFIN_URL is not None:
        return _DISCOVERED_JELLYFIN_URL

    candidate_ports: List[int] = [8096, 8920, 8080, 80]
    try:
        docker_out = subprocess.check_output(
            ["docker", "ps", "--format", "{{.Image}} {{.Ports}}"],
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).decode("utf-8", errors="replace")
        for line in docker_out.splitlines():
            if "jellyfin" in line.lower():
                for port_str in re.findall(r"0\.0\.0\.0:(\d+)->", line):
                    candidate_ports.insert(0, int(port_str))
    except Exception:
        pass

    seen = set()
    ports_to_check: List[int] = []
    for p in candidate_ports:
        if p not in seen:
            seen.add(p)
            ports_to_check.append(p)

    for port in ports_to_check:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.3)
                if s.connect_ex(("127.0.0.1", port)) != 0:
                    continue
            url = f"http://127.0.0.1:{port}/System/Info/Public"
            req = urllib.request.Request(url, headers={"User-Agent": "jellyfin-reel-sort"})
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if "Jellyfin" in data.get("ProductName", ""):
                        _DISCOVERED_JELLYFIN_URL = f"http://127.0.0.1:{port}"
                        return _DISCOVERED_JELLYFIN_URL
        except Exception:
            continue

    _DISCOVERED_JELLYFIN_URL = ""
    return ""


def check_jellyfin_status(configured_url: str = "", timeout: float = 1.2) -> JellyfinStatus:
    """Query Jellyfin public server info for dashboard status displays."""
    url = configured_url.rstrip("/") if configured_url else discover_jellyfin_url("", use_cache=False)
    if not url:
        return JellyfinStatus(online=False, error="Not detected on localhost")

    try:
        req = urllib.request.Request(
            f"{url}/System/Info/Public",
            headers={"User-Agent": "jellyfin-reel-sort"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                return JellyfinStatus(
                    online=True,
                    url=url,
                    server_name=data.get("ServerName") or data.get("ProductName", "Jellyfin"),
                    version=data.get("Version", ""),
                )
            return JellyfinStatus(online=False, url=url, error=f"HTTP {resp.status}")
    except Exception as exc:
        return JellyfinStatus(online=False, url=url, error=str(exc))


def trigger_jellyfin_refresh(url: str, api_key: str, quiet: bool = False) -> Tuple[bool, str]:
    """Trigger a Jellyfin library scan using modern MediaBrowser Authorization + X-Emby-Token."""
    resolved_url = (url or "").rstrip("/") or discover_jellyfin_url()
    if not resolved_url:
        return False, "Jellyfin server not found"
    if not api_key:
        msg = f"Jellyfin detected at {resolved_url} (no API key configured)"
        if not quiet:
            print(f"[i] {msg}")
        return False, msg

    if not quiet:
        print(f"[+] Notifying Jellyfin server at {resolved_url} to scan media libraries...")
    try:
        refresh_url = f"{resolved_url}/Library/Refresh"
        headers = {
            "User-Agent": "jellyfin-reel-sort",
            "Authorization": f'MediaBrowser Token="{api_key}"',
            "X-Emby-Token": api_key,
            "Content-Length": "0",
        }
        req = urllib.request.Request(refresh_url, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            if resp.status in (200, 204):
                if not quiet:
                    print("  [✓] Jellyfin library scan triggered successfully.")
                return True, f"Refresh triggered ({resp.status})"
            msg = f"Jellyfin responded with HTTP status {resp.status}"
            if not quiet:
                print(f"  [!] {msg}")
            return False, msg
    except Exception as exc:
        msg = f"Failed to trigger Jellyfin library refresh: {exc}"
        if not quiet:
            print(f"  [!] {msg}")
        return False, msg


def _nearest_existing_dir(path: str) -> str:
    cur = os.path.abspath(os.path.expanduser(path or "."))
    while cur and not os.path.exists(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return cur if os.path.exists(cur) else "/"


def get_disk_usage(path: str) -> DiskUsage:
    """Return total, used, free bytes and percentage for the filesystem holding path."""
    target = _nearest_existing_dir(path)
    usage = shutil.disk_usage(target)
    pct = (usage.used / usage.total * 100.0) if usage.total > 0 else 0.0
    return DiskUsage(
        total=usage.total,
        used=usage.used,
        free=usage.free,
        percent=pct,
        path=target,
    )


def same_filesystem(path_a: str, path_b: str) -> Tuple[bool, Optional[str]]:
    """Verify two paths live on the same filesystem device so hardlinks succeed."""
    a = os.path.realpath(_nearest_existing_dir(path_a))
    b = os.path.realpath(_nearest_existing_dir(path_b))
    try:
        st_a = os.stat(a)
        st_b = os.stat(b)
    except OSError as exc:
        return False, f"Cannot stat filesystem: {exc}"

    if st_a.st_dev != st_b.st_dev:
        return False, (
            f"Different filesystems detected ({a} dev={st_a.st_dev} vs {b} dev={st_b.st_dev}); "
            "hardlinks require both directories on the same partition"
        )
    return True, None


def is_subpath(child: str, parent: str) -> bool:
    """Strict containment check: True iff realpath(child) is strictly inside realpath(parent)."""
    if not child or not parent:
        return False
    real_parent = os.path.realpath(parent)
    real_child = os.path.realpath(child)
    if real_parent in ("", "/") or real_child == real_parent:
        return False
    try:
        return os.path.commonpath([real_child, real_parent]) == real_parent
    except ValueError:
        return False


def format_bytes(num_bytes: int) -> str:
    """Format byte count into a clean human-readable string (e.g. 14.2 GB)."""
    size = float(max(0, num_bytes))
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    idx = 0
    while size >= 1024.0 and idx < len(units) - 1:
        size /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(size)} B"
    if size >= 100:
        return f"{size:.0f} {units[idx]}"
    if size >= 10:
        return f"{size:.1f} {units[idx]}"
    return f"{size:.2f} {units[idx]}"


def format_age(mtime: float, now: Optional[float] = None) -> str:
    """Format a modification timestamp as a concise relative age string."""
    ref = now if now is not None else time.time()
    delta = max(0, int(ref - mtime))
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    days = delta // 86400
    if days < 30:
        return f"{days}d ago"
    months = days // 30
    if months < 12:
        return f"{months}mo ago"
    return f"{days // 365}y ago"


def is_video_file(filename: str) -> bool:
    lower = filename.lower()
    if lower.endswith(INCOMPLETE_EXTENSIONS):
        return False
    return lower.endswith(VIDEO_EXTENSIONS)


def is_sample_or_extra(filepath: str, size_bytes: Optional[int] = None) -> bool:
    """Detect sample, trailer, or extra clips so they don't overwrite real features."""
    norm = filepath.replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return False

    # Check parent directory names (ignore drive/root folders; inspect relative/local dirs)
    dir_parts = parts[:-1]
    for d in dir_parts:
        if d.strip().lower() in SAMPLE_DIR_NAMES:
            return True

    filename = parts[-1].lower()
    stem = os.path.splitext(filename)[0]

    # Known torrent sample/promo junk
    if filename in ("rarbg.com.mp4", "rarbg_do_not_mirror.exe", "etrg.mp4"):
        return True

    # Explicit sample token in filename stem
    if re.search(r"(?:^|[._\-\s\[\(])sample(?:[._\-\s\]\)]|$)", stem):
        if size_bytes is None or size_bytes < 250 * 1024 * 1024:
            return True

    # Trailing -trailer / .trailer / featurette suffix
    if re.search(r"(?:^|[._\-\s])(trailer|featurette)(?:[._\-\s]*\d*)?$", stem):
        if size_bytes is None or size_bytes < 250 * 1024 * 1024:
            return True

    return False


def _title_word(word: str, is_edge: bool) -> str:
    if not word:
        return word

    # Preserve dotted initialisms like S.H.I.E.L.D. or U.S.
    if "." in word and re.fullmatch(r"(?:[A-Za-z]\.){2,}[A-Za-z]?", word):
        return word.upper()

    # Handle hyphenated parts recursively (e.g. Spider-Man, X-Men)
    if "-" in word:
        parts = word.split("-")
        return "-".join(_title_word(p, is_edge or idx == 0) for idx, p in enumerate(parts))

    # Strip leading/trailing punctuation while preserving core
    m = re.match(r"^([^A-Za-z0-9]*)(.*?)([^A-Za-z0-9]*)$", word)
    if not m:
        return word
    lead, core, trail = m.groups()
    if not core:
        return word

    upper_core = core.upper()
    if upper_core in ACRONYMS:
        return f"{lead}{upper_core}{trail}"

    lower_core = core.lower()
    if not is_edge and lower_core in MINOR_WORDS:
        return f"{lead}{lower_core}{trail}"

    # Handle apostrophes cleanly: Bob's, It's, O'Brien, Don't
    if "'" in core or "’" in core:
        sep = "'" if "'" in core else "’"
        sub = core.split(sep)
        rebuilt: List[str] = []
        for i, seg in enumerate(sub):
            if i == 0:
                rebuilt.append(seg[:1].upper() + seg[1:].lower() if seg else "")
            elif seg.lower() in ("s", "t", "re", "ve", "ll", "d", "m"):
                rebuilt.append(seg.lower())
            else:
                rebuilt.append(seg[:1].upper() + seg[1:].lower() if seg else "")
        return f"{lead}{sep.join(rebuilt)}{trail}"

    # Keep mixed alphanumeric codes like 2049 or M16 readable
    if core.isdigit():
        return f"{lead}{core}{trail}"

    return f"{lead}{core[:1].upper()}{core[1:].lower()}{trail}"


def smart_title(text: str) -> str:
    """Title-case media names cleanly without Python .title() apostrophe bugs."""
    if not text:
        return ""
    words = re.split(r"\s+", str(text).strip())
    if not words:
        return ""
    last_idx = len(words) - 1
    out = []
    for idx, w in enumerate(words):
        out.append(_title_word(w, is_edge=(idx == 0 or idx == last_idx)))
    return " ".join(out)


def sanitize_filename(name: str) -> str:
    """Remove filesystem-unsafe characters from a movie/show title."""
    if not name:
        return ""
    cleaned = str(name)
    cleaned = cleaned.replace(":", " -")
    cleaned = re.sub(r'[\\/*?"<>|]', " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = cleaned.strip(". ")
    return cleaned
