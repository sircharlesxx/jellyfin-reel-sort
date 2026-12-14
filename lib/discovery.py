"""Dynamic NAS discovery for mounted volumes, Docker Jellyfin, hardlinks, symlinks, cron, and Put.io tokens."""

from __future__ import annotations

import configparser
from dataclasses import dataclass, field
import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from lib.config import (
    ReelConfig,
    format_bytes,
    get_disk_usage,
    is_video_file,
    load_config,
    parse_shell_kv_file,
    same_filesystem,
)

_SKIP_FSTYPES = {
    "proc",
    "sysfs",
    "tmpfs",
    "devtmpfs",
    "devpts",
    "cgroup",
    "cgroup2",
    "overlay",
    "squashfs",
    "autofs",
    "pstore",
    "securityfs",
    "debugfs",
    "tracefs",
    "fusectl",
    "configfs",
    "mqueue",
    "hugetlbfs",
    "rpc_pipefs",
    "nsfs",
    "fuse.portal",
    "binfmt_misc",
    "efivarfs",
    "ramfs",
    "bpf",
    "selinuxfs",
}

_SKIP_MOUNT_PREFIXES = (
    "/afs",
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/lib64",
    "/opt",
    "/proc",
    "/root",
    "/run",
    "/sbin",
    "/snap",
    "/sys",
    "/usr",
    "/var",
)

_SKIP_SCAN_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "@eadir",
    "#recycle",
    "lost+found",
    "cache",
    "transcodes",
    "metadata",
    "immich",
    "proc",
    "sys",
    "dev",
    "docker",
    "overlay2",
    "__pycache__",
    ".venv",
    "venv",
    ".cache",
}

_DOWNLOAD_DIR_NAMES = {
    "downloads",
    "download",
    "upload",
    "uploads",
    "ingest",
    "incoming",
    "complete",
    "completed",
    "torrents",
    "putio",
    "put.io",
}

_MEDIA_SUBFOLDER_NAMES = {"movies", "shows", "tv shows", "tv", "series", "films"}


@dataclass
class MountedVolume:
    mount_point: str
    device: str
    fstype: str
    st_dev: int
    total: int
    used: int
    free: int
    percent: float
    is_nas_volume: bool = False


@dataclass
class DockerJellyfinInfo:
    container_name: str
    image: str
    status: str
    running: bool
    user: str
    media_host_path: str = ""
    config_host_path: str = ""
    cache_host_path: str = ""
    has_dri: bool = False
    mounts: List[Tuple[str, str, bool]] = field(default_factory=list)  # (src, dst, rw)


@dataclass
class DiscoveredDir:
    path: str
    realpath: str
    st_dev: int
    video_count: int
    role: str  # "media" | "downloads" | "jellyfin_config"
    reason: str


@dataclass
class HardlinkPair:
    dir_a: str
    dir_b: str
    shared_count: int
    st_dev: int


@dataclass
class SymlinkInfo:
    link_path: str
    target: str
    exists: bool
    points_to_repo: bool
    is_symlink: bool = True


@dataclass
class RcloneRemoteInfo:
    name: str
    remote_type: str
    config_path: str
    has_token: bool
    token_hint: str
    access_token: str = ""  # Kept in memory for validation only; never printed


@dataclass
class PreflightReport:
    target_user: str
    target_home: str
    real_home: str
    home_is_symlink: bool
    script_dir: str
    config_file: Optional[str]
    dotenv_file: Optional[str]
    dotenv_vars: Dict[str, str]
    cfg: ReelConfig
    docker_jf: Optional[DockerJellyfinInfo]
    volumes: List[MountedVolume]
    media_candidates: List[DiscoveredDir]
    downloads_candidates: List[DiscoveredDir]
    jellyfin_config_candidates: List[DiscoveredDir]
    hardlink_pairs: List[HardlinkPair]
    symlinks: List[SymlinkInfo]
    cron_entries: List[str]
    rclone_remotes: List[RcloneRemoteInfo]
    active_lock_pid: str
    python_ok: bool
    same_fs_ok: bool
    same_fs_msg: str


def _is_nas_volume_path(mount_point: str) -> bool:
    return bool(
        re.match(
            r"^/(volume\d+|mnt/[^/]+|media/[^/]+|data\d*|srv/[^/]+|pool[^/]*|tank[^/]*|storage[^/]*)$",
            mount_point,
        )
    )


def discover_mounted_volumes(mounts_file: str = "/proc/mounts") -> List[MountedVolume]:
    """Parse /proc/mounts and return unique real storage volumes sorted with NAS volumes first."""
    volumes: List[MountedVolume] = []
    seen_mounts: Set[str] = set()

    if not os.path.isfile(mounts_file):
        return volumes

    try:
        with open(mounts_file, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return volumes

    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        device, raw_mp, fstype = parts[0], parts[1], parts[2]
        mp = raw_mp.replace("\\040", " ")

        if fstype in _SKIP_FSTYPES or fstype.startswith("cgroup"):
            continue
        if any(mp == pref or mp.startswith(pref + "/") for pref in _SKIP_MOUNT_PREFIXES):
            continue
        # Skip nested dotdir/cache bind mounts under /home
        if not _is_nas_volume_path(mp) and "/." in mp:
            continue
        if mp in seen_mounts:
            continue
        if not os.path.isdir(mp):
            continue

        seen_mounts.add(mp)
        try:
            st = os.stat(mp)
            du = get_disk_usage(mp)
        except OSError:
            continue

        if du.total <= 0:
            continue

        volumes.append(
            MountedVolume(
                mount_point=mp,
                device=device,
                fstype=fstype,
                st_dev=st.st_dev,
                total=du.total,
                used=du.used,
                free=du.free,
                percent=du.percent,
                is_nas_volume=_is_nas_volume_path(mp),
            )
        )

    volumes.sort(key=lambda v: (0 if v.is_nas_volume else (1 if v.mount_point != "/" else 2), v.mount_point))
    return volumes


def inspect_jellyfin_docker() -> Optional[DockerJellyfinInfo]:
    """Inspect an existing Jellyfin Docker container for live bind mounts and user settings."""
    if not shutil.which("docker"):
        return None
    try:
        ps = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.Image}}\t{{.State}}"],
            capture_output=True,
            text=True,
            timeout=4,
        )
        if ps.returncode != 0:
            return None
    except Exception:
        return None

    target_name = ""
    target_image = ""
    target_state = ""
    for line in ps.stdout.splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        cname, cimg = cols[0].strip(), cols[1].strip()
        cstate = cols[2].strip() if len(cols) > 2 else ""
        if cname.lower() == "jellyfin" or "jellyfin" in cimg.lower():
            target_name, target_image, target_state = cname, cimg, cstate
            if cname.lower() == "jellyfin":
                break

    if not target_name:
        return None

    try:
        insp = subprocess.run(
            ["docker", "inspect", target_name],
            capture_output=True,
            text=True,
            timeout=4,
        )
        if insp.returncode != 0:
            return None
        data = json.loads(insp.stdout or "[]")
        if not data:
            return None
        obj = data[0]
    except Exception:
        return None

    state_obj = obj.get("State", {})
    running = bool(state_obj.get("Running", target_state.lower() == "running"))
    cfg_obj = obj.get("Config", {})
    host_cfg = obj.get("HostConfig", {})
    user_str = str(cfg_obj.get("User", "") or "")
    devices = host_cfg.get("Devices") or []
    has_dri = any("/dev/dri" in str(d.get("PathOnHost", "")) for d in devices)

    mounts_list: List[Tuple[str, str, bool]] = []
    media_host = ""
    config_host = ""
    cache_host = ""
    for m in obj.get("Mounts") or []:
        src = str(m.get("Source", ""))
        dst = str(m.get("Destination", ""))
        rw = bool(m.get("RW", True))
        if not src or not dst:
            continue
        mounts_list.append((src, dst, rw))
        if dst == "/media":
            media_host = src
        elif dst == "/config":
            config_host = src
        elif dst == "/cache":
            cache_host = src

    return DockerJellyfinInfo(
        container_name=target_name,
        image=target_image,
        status=str(state_obj.get("Status", target_state)),
        running=running,
        user=user_str,
        media_host_path=media_host,
        config_host_path=config_host,
        cache_host_path=cache_host,
        has_dri=has_dri,
        mounts=mounts_list,
    )


def _count_videos_shallow(path: str, max_depth: int = 2, max_count: int = 250) -> int:
    count = 0
    stack: List[Tuple[str, int]] = [(path, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            if is_video_file(entry.name):
                                count += 1
                                if count >= max_count:
                                    return count
                        elif entry.is_dir(follow_symlinks=False) and depth < max_depth:
                            if entry.name.lower() not in _SKIP_SCAN_DIRS:
                                stack.append((entry.path, depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return count


def scan_for_media_directories(
    search_roots: Optional[Sequence[str]] = None,
    max_depth: int = 4,
    time_budget: float = 10.0,
) -> Tuple[List[DiscoveredDir], List[DiscoveredDir], List[DiscoveredDir]]:
    """
    Search mounted volumes and NAS paths for Media, Downloads/Upload, and Jellyfin config dirs.
    Returns (media_candidates, downloads_candidates, jellyfin_config_candidates).
    """
    if search_roots is None:
        roots: List[str] = []
        for vol in discover_mounted_volumes():
            if vol.is_nas_volume:
                roots.append(vol.mount_point)
        for pat in ("/volume*", "/mnt/*", "/media/*", "/data*", "/srv/*"):
            for m in sorted(glob.glob(pat)):
                if os.path.isdir(m):
                    roots.append(m)
        home_real = os.path.realpath(os.path.expanduser("~"))
        if os.path.isdir(home_real):
            roots.append(home_real)
        search_roots = list(dict.fromkeys(roots))

    deadline = time.monotonic() + max(1.0, time_budget)
    seen_real: Set[str] = set()
    media_dirs: List[DiscoveredDir] = []
    dl_dirs: List[DiscoveredDir] = []
    jf_dirs: List[DiscoveredDir] = []

    stack: List[Tuple[str, int]] = []
    for r in search_roots:
        if r and os.path.isdir(r):
            stack.append((os.path.abspath(r), 0))

    while stack and time.monotonic() < deadline:
        cur, depth = stack.pop(0)
        real_cur = os.path.realpath(cur)
        if real_cur in seen_real:
            continue
        seen_real.add(real_cur)

        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue

        child_dir_names: Dict[str, str] = {}
        direct_videos = 0
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    lname = e.name.lower()
                    if lname not in _SKIP_SCAN_DIRS and not lname.startswith("."):
                        child_dir_names[lname] = e.path
                        if depth + 1 <= max_depth:
                            stack.append((e.path, depth + 1))
                elif e.is_file(follow_symlinks=False) and is_video_file(e.name):
                    direct_videos += 1
            except OSError:
                continue

        try:
            st_dev = os.stat(cur).st_dev
        except OSError:
            continue

        base_lower = os.path.basename(cur).lower()

        # Check Jellyfin config directory signature
        if (
            os.path.isfile(os.path.join(cur, "data", "jellyfin.db"))
            or os.path.isfile(os.path.join(cur, "config", "system.xml"))
        ):
            jf_dirs.append(
                DiscoveredDir(
                    path=cur,
                    realpath=real_cur,
                    st_dev=st_dev,
                    video_count=0,
                    role="jellyfin_config",
                    reason="contains jellyfin.db / system.xml",
                )
            )

        # Check Media root signature (contains Movies/ and/or Shows/)
        has_movies = any(k in child_dir_names for k in ("movies", "films"))
        has_shows = any(k in child_dir_names for k in ("shows", "tv shows", "tv", "series"))
        if has_movies or has_shows:
            vcount = _count_videos_shallow(cur, max_depth=3, max_count=200)
            parts = []
            if has_movies:
                parts.append("Movies")
            if has_shows:
                parts.append("Shows")
            media_dirs.append(
                DiscoveredDir(
                    path=cur,
                    realpath=real_cur,
                    st_dev=st_dev,
                    video_count=vcount,
                    role="media",
                    reason=f"contains {' & '.join(parts)} ({vcount} video(s))",
                )
            )

        # Check Downloads / Upload / Ingest directory signature
        if base_lower in _DOWNLOAD_DIR_NAMES or (
            base_lower in ("jellyfin", "putio", "media") and direct_videos > 0
        ):
            vcount = direct_videos or _count_videos_shallow(cur, max_depth=2, max_count=200)
            reason = f"name '{os.path.basename(cur)}' ({vcount} video(s))"
            if base_lower not in _MEDIA_SUBFOLDER_NAMES:
                dl_dirs.append(
                    DiscoveredDir(
                        path=cur,
                        realpath=real_cur,
                        st_dev=st_dev,
                        video_count=vcount,
                        role="downloads",
                        reason=reason,
                    )
                )

    media_dirs.sort(key=lambda d: (-d.video_count, d.path.lower()))
    dl_dirs.sort(key=lambda d: (-d.video_count, d.path.lower()))
    jf_dirs.sort(key=lambda d: d.path.lower())
    return media_dirs, dl_dirs, jf_dirs


def detect_existing_hardlinks(
    candidate_dirs: Sequence[str],
    max_files_per_dir: int = 400,
) -> List[HardlinkPair]:
    """Discover pairs of directories sharing hardlinked video inodes (st_nlink > 1)."""
    inode_to_dirs: Dict[Tuple[int, int], Set[str]] = {}
    unique_dirs = []
    seen_real: Set[str] = set()
    for d in candidate_dirs:
        if d and os.path.isdir(d):
            rp = os.path.realpath(d)
            if rp not in seen_real:
                seen_real.add(rp)
                unique_dirs.append(d)

    for root_dir in unique_dirs:
        sampled = 0
        stack = [root_dir]
        while stack and sampled < max_files_per_dir:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name.lower() not in _SKIP_SCAN_DIRS:
                                    stack.append(entry.path)
                            elif entry.is_file(follow_symlinks=False) and is_video_file(entry.name):
                                st = entry.stat(follow_symlinks=False)
                                sampled += 1
                                if st.st_nlink > 1:
                                    inode_to_dirs.setdefault((st.st_dev, st.st_ino), set()).add(root_dir)
                                if sampled >= max_files_per_dir:
                                    break
                        except OSError:
                            continue
            except OSError:
                continue

    pair_counts: Dict[Tuple[str, str, int], int] = {}
    for (st_dev, _), dirs in inode_to_dirs.items():
        if len(dirs) < 2:
            continue
        sorted_dirs = sorted(dirs)
        for i in range(len(sorted_dirs)):
            for j in range(i + 1, len(sorted_dirs)):
                da, db = sorted_dirs[i], sorted_dirs[j]
                # Skip parent/child overlap
                if os.path.realpath(da) == os.path.realpath(db):
                    continue
                if os.path.commonpath([os.path.realpath(da), os.path.realpath(db)]) in (
                    os.path.realpath(da),
                    os.path.realpath(db),
                ):
                    continue
                key = (da, db, st_dev)
                pair_counts[key] = pair_counts.get(key, 0) + 1

    pairs = [
        HardlinkPair(dir_a=da, dir_b=db, shared_count=cnt, st_dev=dev)
        for (da, db, dev), cnt in pair_counts.items()
    ]
    pairs.sort(key=lambda p: -p.shared_count)
    return pairs


_REEL_SORT_SCRIPT_MARKERS = (
    "jellyfin reel sort",
    "jellyfin-reel-sort",
    "jellyfin_reel_sort",
    "magic janitor",
    "media cleanup tool",
    "putsync.sh",
    "sorter.py",
    "reel-sort",
    "tui/delete_tui.py",
    "tui/install_tui.py",
)


def is_reel_sort_script(path: str) -> bool:
    """Return True if a regular file looks like a Reel Sort script (not an unrelated tool)."""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            head = f.read(4096)
    except OSError:
        return False
    low = head.lower()
    return any(marker in low for marker in _REEL_SORT_SCRIPT_MARKERS)


def detect_existing_symlinks(
    target_home: str,
    script_dir: str,
    extra_bin_dirs: Optional[Sequence[str]] = None,
) -> List[SymlinkInfo]:
    """Inspect ~/.local/bin, /root/.local/bin, and /usr/local/bin for Reel Sort links or stale copies."""
    names = (
        "putsync.sh",
        "get_movie.sh",
        "get_media.sh",
        "initial-import.sh",
        "import_media.sh",
        "delete.sh",
        "jellyfin-docker-setup.sh",
        "docker-reinstall.sh",
        "sorter.py",
        "reel-sort.sh",
        "install.sh",
        "setup.sh",
    )
    real_repo = os.path.realpath(script_dir)
    raw_bin_dirs: List[str] = [os.path.join(target_home, ".local", "bin")]
    if os.path.exists(target_home):
        raw_bin_dirs.append(os.path.join(os.path.realpath(target_home), ".local", "bin"))
    raw_bin_dirs.extend(["/root/.local/bin", "/usr/local/bin"])
    if extra_bin_dirs:
        raw_bin_dirs.extend(extra_bin_dirs)

    bin_dirs: List[str] = []
    seen_dirs: Set[str] = set()
    for bdir in raw_bin_dirs:
        if not bdir or not os.path.isdir(bdir):
            continue
        real_bdir = os.path.realpath(bdir)
        if real_bdir == real_repo or real_bdir in seen_dirs:
            continue
        seen_dirs.add(real_bdir)
        bin_dirs.append(bdir)

    found: List[SymlinkInfo] = []
    seen_paths: Set[str] = set()

    for bdir in bin_dirs:
        for name in names:
            lp = os.path.join(bdir, name)
            if lp in seen_paths:
                continue
            if os.path.islink(lp):
                seen_paths.add(lp)
                raw_tgt = os.readlink(lp)
                real_tgt = os.path.realpath(lp)
                exists = os.path.exists(lp)
                in_repo = real_tgt.startswith(real_repo + os.sep) or real_tgt == real_repo
                found.append(
                    SymlinkInfo(
                        link_path=lp,
                        target=raw_tgt,
                        exists=exists,
                        points_to_repo=in_repo,
                        is_symlink=True,
                    )
                )
            elif os.path.isfile(lp) and is_reel_sort_script(lp):
                seen_paths.add(lp)
                found.append(
                    SymlinkInfo(
                        link_path=lp,
                        target="(regular file — shadows repo)",
                        exists=True,
                        points_to_repo=False,
                        is_symlink=False,
                    )
                )
    return found


def detect_existing_cron(target_user: str = "") -> List[str]:
    """Read-only check of root and target user crontabs for putsync/jellyfin-reel-sort entries."""
    entries: List[str] = []
    seen: Set[str] = set()

    cmds: List[Tuple[str, List[str]]] = [("current", ["crontab", "-l"])]
    if os.geteuid() == 0 and target_user and target_user != "root":
        cmds.append((target_user, ["crontab", "-u", target_user, "-l"]))

    for label, cmd in cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
            if proc.returncode != 0:
                continue
            for line in proc.stdout.splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if "putsync" in s or "jellyfin-reel-sort" in s:
                    entry = f"[{label}] {s}"
                    if entry not in seen:
                        seen.add(entry)
                        entries.append(entry)
        except Exception:
            continue
    return entries


def _mask_token(tok: str) -> str:
    if not tok:
        return ""
    if len(tok) <= 6:
        return "****"
    return f"****{tok[-4:]}"


def extract_putio_access_token(raw_input: str) -> Tuple[str, str]:
    """
    Parse either a JSON blob (`{"access_token":"..."}` from `rclone authorize "putio"`)
    or a plain Put.io OAuth token string into (access_token, normalized_json_str).
    """
    txt = (raw_input or "").strip()
    if not txt:
        raise ValueError("Token input cannot be empty.")

    # Extract embedded JSON object if user pasted full rclone authorize output block
    json_match = re.search(r"\{.*?\}", txt, flags=re.DOTALL)
    if json_match:
        try:
            obj = json.loads(json_match.group(0))
            tok = str(obj.get("access_token") or obj.get("token") or "").strip()
            if not tok:
                raise ValueError("JSON does not contain 'access_token'.")
            expiry = str(obj.get("expiry") or "0001-01-01T00:00:00Z")
            normalized = json.dumps({"access_token": tok, "expiry": expiry}, separators=(",", ":"))
            return tok, normalized
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON token block: {exc}") from exc

    # Treat whitespace-free string as raw access token
    cleaned = txt.strip("\"' \t\r\n")
    if any(ch.isspace() for ch in cleaned) or len(cleaned) < 8:
        raise ValueError("Enter either a valid Put.io token string or the JSON block from 'rclone authorize \"putio\"'.")
    normalized = json.dumps(
        {"access_token": cleaned, "expiry": "0001-01-01T00:00:00Z"},
        separators=(",", ":"),
    )
    return cleaned, normalized


def verify_putio_token(access_token: str, timeout: float = 6.0) -> Tuple[bool, str, int, int, str]:
    """Verify a Put.io OAuth access token via https://api.put.io/v2/account/info."""
    tok = (access_token or "").strip()
    if not tok:
        return False, "", 0, 0, "Empty access token"
    req = urllib.request.Request(
        "https://api.put.io/v2/account/info",
        headers={
            "Authorization": f"Bearer {tok}",
            "Accept": "application/json",
            "User-Agent": "jellyfin-reel-sort",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            info = data.get("info", {})
            disk = info.get("disk", {})
            username = str(info.get("username") or "unknown")
            avail = int(disk.get("avail", 0) or 0)
            size = int(disk.get("size", 0) or 0)
            return True, username, avail, size, ""
    except urllib.error.HTTPError as exc:
        return False, "", 0, 0, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return False, "", 0, 0, str(exc)


def discover_rclone_configs(
    target_home: str = "",
    real_home: str = "",
) -> List[RcloneRemoteInfo]:
    """Find and parse all readable rclone.conf files, masking token secrets cleanly."""
    candidates: List[str] = []
    env_rc = os.environ.get("RCLONE_CONFIG", "")
    if env_rc:
        candidates.append(env_rc)
    candidates.extend(
        [
            "/root/.config/rclone/rclone.conf",
            os.path.expanduser("~/.config/rclone/rclone.conf"),
        ]
    )
    if target_home:
        candidates.append(os.path.join(target_home, ".config", "rclone", "rclone.conf"))
    if real_home:
        candidates.append(os.path.join(real_home, ".config", "rclone", "rclone.conf"))
    candidates.extend(sorted(glob.glob("/home/*/.config/rclone/rclone.conf")))
    candidates.extend(sorted(glob.glob("/volume*/home/*/.config/rclone/rclone.conf")))
    candidates.append("/etc/rclone/rclone.conf")

    if shutil.which("rclone"):
        try:
            out = subprocess.check_output(
                ["rclone", "config", "file"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            )
            for line in out.splitlines():
                s = line.strip()
                if s.startswith("/") and s.endswith(".conf"):
                    candidates.append(s)
        except Exception:
            pass

    seen_files: Set[str] = set()
    remotes: List[RcloneRemoteInfo] = []

    for path in candidates:
        if not path or not os.path.isfile(path) or not os.access(path, os.R_OK):
            continue
        real_p = os.path.realpath(path)
        if real_p in seen_files:
            continue
        seen_files.add(real_p)

        cp = configparser.RawConfigParser(interpolation=None)
        try:
            cp.read(path, encoding="utf-8")
        except Exception:
            continue

        for section in cp.sections():
            rtype = cp.get(section, "type", fallback="unknown").strip()
            raw_tok = cp.get(section, "token", fallback="").strip()
            access_tok = ""
            if raw_tok:
                try:
                    access_tok, _ = extract_putio_access_token(raw_tok)
                except ValueError:
                    access_tok = raw_tok
            hint = _mask_token(access_tok) if access_tok else ("configured" if cp.has_option(section, "pass") else "")
            remotes.append(
                RcloneRemoteInfo(
                    name=section,
                    remote_type=rtype,
                    config_path=path,
                    has_token=bool(raw_tok),
                    token_hint=hint,
                    access_token=access_tok,
                )
            )

    return remotes


def write_rclone_putio_remote(
    conf_path: str,
    remote_name: str,
    token_json: str,
    uid: int = -1,
    gid: int = -1,
) -> None:
    """Safely write/update a [remote_name] putio section in rclone.conf with 0600 permissions."""
    clean_name = remote_name.strip().rstrip(":")
    if not clean_name:
        raise ValueError("Remote name cannot be empty.")

    parent = os.path.dirname(os.path.abspath(conf_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
        if os.geteuid() == 0 and uid >= 0 and gid >= 0:
            try:
                os.chown(parent, uid, gid)
            except OSError:
                pass

    cp = configparser.RawConfigParser(interpolation=None)
    if os.path.isfile(conf_path):
        cp.read(conf_path, encoding="utf-8")

    if not cp.has_section(clean_name):
        cp.add_section(clean_name)
    cp.set(clean_name, "type", "putio")
    cp.set(clean_name, "token", token_json)

    fd, tmp_path = tempfile.mkstemp(prefix=".rclone_", dir=parent or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
            cp.write(tmp_f)
        os.chmod(tmp_path, 0o600)
        if os.geteuid() == 0 and uid >= 0 and gid >= 0:
            os.chown(tmp_path, uid, gid)
        os.replace(tmp_path, conf_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_active_lock(lock_file: str) -> str:
    if not lock_file or not os.path.isfile(lock_file):
        return ""
    try:
        raw = open(lock_file, encoding="utf-8", errors="ignore").read().strip()
        if raw.isdigit():
            pid = int(raw)
            os.kill(pid, 0)
            return str(pid)
    except OSError:
        pass
    return ""


def run_preflight_audit(
    target_user: str,
    target_home: str,
    script_dir: str,
    scan_volumes: bool = True,
) -> PreflightReport:
    """Run a completely read-only preflight audit of an existing NAS/Linux setup."""
    real_home = os.path.realpath(target_home) if target_home and os.path.exists(target_home) else target_home
    home_is_symlink = bool(target_home and os.path.islink(target_home))

    cfg = load_config(script_dir=script_dir)
    dotenv_candidate = os.path.join(script_dir, ".env")
    dotenv_file = dotenv_candidate if os.path.isfile(dotenv_candidate) else None
    dotenv_vars = parse_shell_kv_file(dotenv_file) if dotenv_file else {}

    docker_jf = inspect_jellyfin_docker()
    volumes = discover_mounted_volumes()

    if scan_volumes:
        media_cands, dl_cands, jf_cands = scan_for_media_directories()
    else:
        media_cands, dl_cands, jf_cands = [], [], []

    candidate_paths_for_hl: List[str] = [
        cfg.downloads_dir,
        cfg.media_dir,
        *(d.path for d in dl_cands),
        *(d.path for d in media_cands),
    ]
    if docker_jf and docker_jf.media_host_path:
        candidate_paths_for_hl.append(docker_jf.media_host_path)
    hardlink_pairs = detect_existing_hardlinks(candidate_paths_for_hl)

    symlinks = detect_existing_symlinks(target_home, script_dir)
    cron_entries = detect_existing_cron(target_user)
    rclone_remotes = discover_rclone_configs(target_home=target_home, real_home=real_home)
    active_lock_pid = _read_active_lock(cfg.lock_file)

    py_ok = True
    try:
        import guessit  # noqa: F401
        import subliminal  # noqa: F401
    except ImportError:
        py_ok = False

    same_fs_ok, same_fs_msg = same_filesystem(cfg.downloads_dir, cfg.media_dir)

    return PreflightReport(
        target_user=target_user,
        target_home=target_home,
        real_home=real_home,
        home_is_symlink=home_is_symlink,
        script_dir=script_dir,
        config_file=cfg.config_file,
        dotenv_file=dotenv_file,
        dotenv_vars=dotenv_vars,
        cfg=cfg,
        docker_jf=docker_jf,
        volumes=volumes,
        media_candidates=media_cands,
        downloads_candidates=dl_cands,
        jellyfin_config_candidates=jf_cands,
        hardlink_pairs=hardlink_pairs,
        symlinks=symlinks,
        cron_entries=cron_entries,
        rclone_remotes=rclone_remotes,
        active_lock_pid=active_lock_pid,
        python_ok=py_ok,
        same_fs_ok=same_fs_ok,
        same_fs_msg=same_fs_msg or "Same partition (hardlinks supported)",
    )


def format_preflight_report(report: PreflightReport) -> str:
    """Format a PreflightReport cleanly for terminal output."""
    lines: List[str] = [
        "======================================================================",
        "  Jellyfin Reel Sort — Read-Only Preflight Audit",
        "======================================================================",
        f"  Target User:       {report.target_user}",
        f"  Home Path:         {report.target_home}"
        + (f" -> {report.real_home} (symlink)" if report.home_is_symlink else ""),
        f"  Repo Directory:    {report.script_dir}",
        f"  Existing Config:   {report.config_file or 'None (will create on setup)'}",
        f"  Existing .env:     {report.dotenv_file or 'None'}",
        f"  Python Deps:       {'OK (guessit + subliminal)' if report.python_ok else 'Missing'}",
        f"  Active Sync Lock:  {'PID ' + report.active_lock_pid if report.active_lock_pid else 'Idle (no lock held)'}",
        "",
        "[1] Current Effective Paths & Hardlink Check:",
        f"  Downloads Dir:     {report.cfg.downloads_dir}",
        f"  Media Dir:         {report.cfg.media_dir}",
        f"  Shows Dir:         {report.cfg.shows_dir}",
        f"  Movies Dir:        {report.cfg.movies_dir}",
        f"  Same Filesystem:   {'YES' if report.same_fs_ok else 'NO — ' + report.same_fs_msg}",
        f"  Log File:          {report.cfg.log_file or '/var/log/jellyfin-reel-sort.log'}",
        f"  Jellyfin API Key:  {'Configured (' + _mask_token(report.cfg.jellyfin_api_key) + ')' if report.cfg.jellyfin_api_key else 'Not set'}",
    ]

    if report.docker_jf:
        dj = report.docker_jf
        lines.extend(
            [
                "",
                f"[2] Live Jellyfin Docker Container ({dj.container_name}):",
                f"  Status / Image:    {dj.status} ({dj.image})",
                f"  Container User:    {dj.user or 'default'}  |  GPU /dev/dri: {'Yes' if dj.has_dri else 'No'}",
                f"  /media mount:      {dj.media_host_path or 'N/A'}",
                f"  /config mount:     {dj.config_host_path or 'N/A'}",
                f"  /cache mount:      {dj.cache_host_path or 'N/A'}",
            ]
        )
    else:
        lines.extend(["", "[2] Live Jellyfin Docker Container: Not detected"])

    lines.append("")
    lines.append(f"[3] Mounted Storage Volumes ({len(report.volumes)}):")
    for v in report.volumes:
        tag = " [NAS]" if v.is_nas_volume else ""
        lines.append(
            f"  - {v.mount_point}{tag} ({v.fstype}, dev={v.st_dev}): "
            f"{format_bytes(v.free)} free / {format_bytes(v.total)} ({v.percent:.1f}% used)"
        )

    lines.append("")
    lines.append(f"[4] Discovered Media & Upload/Download Directories:")
    if report.downloads_candidates:
        for d in report.downloads_candidates[:8]:
            lines.append(f"  - [Upload/DL]  {d.path} (dev={d.st_dev}) — {d.reason}")
    else:
        lines.append("  - [Upload/DL]  None auto-discovered outside current path")
    if report.media_candidates:
        for d in report.media_candidates[:8]:
            lines.append(f"  - [Media Root] {d.path} (dev={d.st_dev}) — {d.reason}")
    else:
        lines.append("  - [Media Root] None auto-discovered outside current path")

    lines.append("")
    lines.append(f"[5] Active Hardlink Pairs Detected ({len(report.hardlink_pairs)}):")
    if report.hardlink_pairs:
        for hp in report.hardlink_pairs:
            lines.append(f"  - {hp.dir_a}  <==>  {hp.dir_b}  ({hp.shared_count} shared video inode(s), dev={hp.st_dev})")
    else:
        lines.append("  - None sampled yet")

    lines.append("")
    lines.append(f"[6] Existing Symlinks / PATH Entries ({len(report.symlinks)}) & Cron Entries ({len(report.cron_entries)}):")
    for s in report.symlinks:
        if not s.is_symlink:
            lines.append(f"  - [STALE COPY] {s.link_path} — regular file shadowing repo! (re-run ./install.sh to replace)")
        else:
            st_lbl = "OK" if (s.exists and s.points_to_repo) else ("EXTERNAL" if s.exists else "BROKEN")
            lines.append(f"  - [{st_lbl}] {s.link_path} -> {s.target}")
    for c in report.cron_entries:
        lines.append(f"  - [CRON] {c}")
    if not report.cron_entries:
        lines.append("  - No active putsync.sh cron entries found in current/target user crontab")

    lines.append("")
    lines.append(f"[7] Rclone / Put.io Remotes ({len(report.rclone_remotes)}):")
    if report.rclone_remotes:
        for rr in report.rclone_remotes:
            tok_txt = f"token={rr.token_hint}" if rr.has_token else "no token"
            lines.append(f"  - [{rr.name}] type={rr.remote_type} ({tok_txt}) in {rr.config_path}")
    else:
        lines.append("  - No rclone.conf remotes found")

    lines.append("======================================================================")
    return "\n".join(lines)
