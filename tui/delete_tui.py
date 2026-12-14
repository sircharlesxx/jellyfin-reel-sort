#!/usr/bin/env python3
"""Jellyfin Reel Sort — Magic Janitor Media Cleanup Backend & Modern TUI."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from lib.config import (
    ReelConfig,
    format_age,
    format_bytes,
    get_disk_usage,
    is_subpath,
    is_video_file,
    load_config,
    trigger_jellyfin_refresh,
)
from lib.tui import (
    PALETTE,
    ScrollableList,
    TerminalScreen,
    Theme,
    display_width,
    draw_box,
    hstack,
    modal_confirm,
    modal_message,
    pad_ansi,
    render_banner,
    render_bar,
    render_footer,
    render_tabs,
    run_with_spinner,
    truncate_ansi,
)
import sorter as reel_sorter

InodeKey = Tuple[int, int]

_NOISE_TOKENS = {
    "1080p",
    "2160p",
    "720p",
    "480p",
    "4k",
    "uhd",
    "hdr",
    "hdr10",
    "dv",
    "x264",
    "x265",
    "h264",
    "h265",
    "hevc",
    "av1",
    "web",
    "webdl",
    "webrip",
    "bluray",
    "bdrip",
    "brrip",
    "remux",
    "proper",
    "repack",
    "extended",
    "unrated",
    "dts",
    "aac",
    "ac3",
    "eac3",
    "atmos",
    "truehd",
    "mkv",
    "mp4",
    "avi",
    "m4v",
    "mov",
}


@dataclass
class DownloadMatch:
    path: str
    size: int
    inode: Optional[InodeKey]
    nlink: int
    match_kind: str  # "inode" | "name"


@dataclass
class RemoteMatch:
    path: str
    size: int
    is_dir: bool


@dataclass
class EpisodeItem:
    id: str
    title: str
    season_num: Optional[int]
    episode_num: Optional[int]
    path: str
    size: int
    mtime: float
    inodes: Set[InodeKey]
    linked_downloads: List[str]
    nlink_max: int = 1


@dataclass
class SeasonItem:
    id: str
    title: str
    season_num: Optional[int]
    path: str
    size: int
    mtime: float
    episodes: List[EpisodeItem]
    linked_downloads: List[str]


@dataclass
class MediaItem:
    id: str
    title: str
    media_type: str  # "movie" | "show" | "season" | "episode" | "orphan"
    path: str
    size: int
    file_count: int
    mtime: float
    linked_downloads: List[str] = field(default_factory=list)
    hardlinked_files: int = 0
    total_video_files: int = 0
    seasons: List[SeasonItem] = field(default_factory=list)
    is_orphan: bool = False
    parent_folder: str = ""
    duplicate_library_paths: List[str] = field(default_factory=list)


@dataclass
class LibraryCatalog:
    movies: List[MediaItem]
    shows: List[MediaItem]
    orphans: List[MediaItem]
    downloads_inode_map: Dict[InodeKey, List[str]]
    total_movies_size: int
    total_shows_size: int
    total_orphans_size: int
    library_video_inode_map: Dict[InodeKey, List[str]] = field(default_factory=dict)
    duplicate_inode_groups: int = 0


@dataclass
class DeletionTarget:
    item_id: str
    title: str
    media_type: str
    path: str
    size: int
    is_dir: bool


@dataclass
class DeletionPlan:
    library_targets: List[DeletionTarget]
    download_matches: List[DownloadMatch]
    release_folder_cleanups: List[str]
    remote_matches: List[RemoteMatch]
    remote_checked: bool
    remote_error: str
    reclaimable_bytes: int
    remaining_link_warnings: List[str]
    inode_link_summary: Dict[InodeKey, Tuple[int, int, int]]  # inode -> (size, st_nlink, deleted_links)
    shared_library_paths: List[str] = field(default_factory=list)
    default_delete_downloads: bool = True


@dataclass
class ExecutionResult:
    deleted_library: List[str]
    deleted_downloads: List[str]
    deleted_folders: List[str]
    deleted_remote: List[str]
    errors: List[str]
    freed_bytes: int
    jellyfin_refreshed: bool
    jellyfin_message: str
    dry_run: bool


def _walk_files(root_dir: str) -> Iterable[Tuple[str, os.stat_result]]:
    """Fast recursive file walker yielding (filepath, lstat_or_stat_result)."""
    if not root_dir or not os.path.isdir(root_dir):
        return
    stack = [root_dir]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            yield entry.path, st
                    except OSError:
                        continue
        except OSError:
            continue


def build_downloads_inode_map(
    downloads_dir: str,
) -> Tuple[Dict[InodeKey, List[str]], List[Tuple[str, int, float, InodeKey, int]]]:
    """Scan downloads_dir once and index every file by (st_dev, st_ino)."""
    inode_map: Dict[InodeKey, List[str]] = {}
    video_entries: List[Tuple[str, int, float, InodeKey, int]] = []
    if not downloads_dir or not os.path.isdir(downloads_dir):
        return inode_map, video_entries

    for fpath, st in _walk_files(downloads_dir):
        ino_key: InodeKey = (st.st_dev, st.st_ino)
        inode_map.setdefault(ino_key, []).append(fpath)
        if is_video_file(os.path.basename(fpath)):
            video_entries.append((fpath, st.st_size, st.st_mtime, ino_key, st.st_nlink))

    for k in inode_map:
        inode_map[k].sort()
    return inode_map, video_entries


def _extract_season_num(name: str) -> Optional[int]:
    m = re.search(r"(\d+)", name)
    return int(m.group(1)) if m else None


def _extract_ep_num(name: str) -> Optional[int]:
    m = re.search(r"[sS]\d+[eE](\d+)", name)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)", name)
    return int(m.group(1)) if m else None


def _collect_library_video_inodes(shows_dir: str, movies_dir: str) -> Dict[InodeKey, List[str]]:
    """Map every video inode across Shows/ and Movies/ to all library file paths."""
    lib_map: Dict[InodeKey, List[str]] = {}
    for root_dir in (movies_dir, shows_dir):
        if not root_dir or not os.path.isdir(root_dir):
            continue
        for fpath, st in _walk_files(root_dir):
            if is_video_file(os.path.basename(fpath)):
                lib_map.setdefault((st.st_dev, st.st_ino), []).append(fpath)
    return lib_map


def scan_library(shows_dir: str, movies_dir: str, downloads_dir: str) -> LibraryCatalog:
    """Scan Shows, Movies, and Downloads to build a complete inode-aware media catalog."""
    dl_inode_map, dl_videos = build_downloads_inode_map(downloads_dir)
    library_inodes: Set[InodeKey] = set()
    library_video_inode_map: Dict[InodeKey, List[str]] = {}
    item_video_inodes: Dict[str, Set[InodeKey]] = {}

    movies: List[MediaItem] = []
    shows: List[MediaItem] = []
    all_movie_inodes: Set[InodeKey] = set()
    total_movies_bytes = 0
    all_show_inodes: Set[InodeKey] = set()
    total_shows_bytes = 0

    # 1. Scan Movies
    if movies_dir and os.path.isdir(movies_dir):
        try:
            entries = sorted(os.scandir(movies_dir), key=lambda e: e.name.lower())
        except OSError:
            entries = []

        for entry in entries:
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                is_file = entry.is_file(follow_symlinks=False)
            except OSError:
                continue

            if not is_dir and not (is_file and is_video_file(entry.name)):
                continue

            seen_inodes: Set[InodeKey] = set()
            total_size = 0
            file_count = 0
            latest_mtime = 0.0
            total_videos = 0
            hardlinked_videos = 0
            linked_dls: List[str] = []

            if is_dir:
                try:
                    latest_mtime = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    pass
                file_iter = _walk_files(entry.path)
            else:
                try:
                    st = entry.stat(follow_symlinks=False)
                    latest_mtime = st.st_mtime
                    file_iter = [(entry.path, st)]
                except OSError:
                    file_iter = []

            movie_vid_inodes: Set[InodeKey] = set()
            for fpath, st in file_iter:
                ino: InodeKey = (st.st_dev, st.st_ino)
                library_inodes.add(ino)
                file_count += 1
                latest_mtime = max(latest_mtime, st.st_mtime)
                if ino not in seen_inodes:
                    seen_inodes.add(ino)
                    total_size += st.st_size
                if ino not in all_movie_inodes:
                    all_movie_inodes.add(ino)
                    total_movies_bytes += st.st_size
                if is_video_file(os.path.basename(fpath)):
                    total_videos += 1
                    library_video_inode_map.setdefault(ino, []).append(fpath)
                    movie_vid_inodes.add(ino)
                    if ino in dl_inode_map:
                        hardlinked_videos += 1
                        linked_dls.extend(dl_inode_map[ino])

            dedup_dls = sorted(set(linked_dls))
            mov_id = f"movie:{entry.path}"
            item_video_inodes[mov_id] = movie_vid_inodes
            movies.append(
                MediaItem(
                    id=mov_id,
                    title=entry.name,
                    media_type="movie",
                    path=entry.path,
                    size=total_size,
                    file_count=file_count,
                    mtime=latest_mtime,
                    linked_downloads=dedup_dls,
                    hardlinked_files=hardlinked_videos,
                    total_video_files=total_videos,
                )
            )

    # 2. Scan TV Shows (Show -> Season -> Episode)
    if shows_dir and os.path.isdir(shows_dir):
        try:
            show_entries = sorted(
                (e for e in os.scandir(shows_dir) if e.is_dir(follow_symlinks=False)),
                key=lambda e: e.name.lower(),
            )
        except OSError:
            show_entries = []

        for show_entry in show_entries:
            seasons: List[SeasonItem] = []
            show_seen_inodes: Set[InodeKey] = set()
            show_vid_inodes: Set[InodeKey] = set()
            show_size = 0
            show_files = 0
            show_videos = 0
            show_hardlinked = 0
            show_dls: List[str] = []
            try:
                show_mtime = show_entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                show_mtime = 0.0

            try:
                children = sorted(os.scandir(show_entry.path), key=lambda e: e.name.lower())
            except OSError:
                children = []

            loose_episodes: List[EpisodeItem] = []

            for child in children:
                try:
                    is_dir = child.is_dir(follow_symlinks=False)
                    is_file = child.is_file(follow_symlinks=False)
                except OSError:
                    continue

                if is_dir:
                    s_num = _extract_season_num(child.name)
                    episodes: List[EpisodeItem] = []
                    season_size = 0
                    season_dls: List[str] = []
                    try:
                        season_mtime = child.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        season_mtime = 0.0

                    # Map files by stem so accompanying subtitles roll into episode inspection cleanly
                    all_files_in_season = list(_walk_files(child.path))
                    for fpath, st in sorted(all_files_in_season, key=lambda x: x[0].lower()):
                        ino = (st.st_dev, st.st_ino)
                        library_inodes.add(ino)
                        show_files += 1
                        season_mtime = max(season_mtime, st.st_mtime)
                        show_mtime = max(show_mtime, st.st_mtime)
                        if ino not in show_seen_inodes:
                            show_seen_inodes.add(ino)
                            show_size += st.st_size
                        if ino not in all_show_inodes:
                            all_show_inodes.add(ino)
                            total_shows_bytes += st.st_size
                        season_size += st.st_size

                        fname = os.path.basename(fpath)
                        if is_video_file(fname):
                            show_videos += 1
                            library_video_inode_map.setdefault(ino, []).append(fpath)
                            show_vid_inodes.add(ino)
                            ep_dls = sorted(dl_inode_map.get(ino, []))
                            if ep_dls:
                                show_hardlinked += 1
                                show_dls.extend(ep_dls)
                                season_dls.extend(ep_dls)
                            episodes.append(
                                EpisodeItem(
                                    id=f"episode:{fpath}",
                                    title=fname,
                                    season_num=s_num,
                                    episode_num=_extract_ep_num(fname),
                                    path=fpath,
                                    size=st.st_size,
                                    mtime=st.st_mtime,
                                    inodes={ino},
                                    linked_downloads=ep_dls,
                                    nlink_max=st.st_nlink,
                                )
                            )

                    seasons.append(
                        SeasonItem(
                            id=f"season:{child.path}",
                            title=child.name,
                            season_num=s_num,
                            path=child.path,
                            size=season_size,
                            mtime=season_mtime,
                            episodes=episodes,
                            linked_downloads=sorted(set(season_dls)),
                        )
                    )

                elif is_file:
                    try:
                        st = child.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    ino = (st.st_dev, st.st_ino)
                    library_inodes.add(ino)
                    show_files += 1
                    show_mtime = max(show_mtime, st.st_mtime)
                    if ino not in show_seen_inodes:
                        show_seen_inodes.add(ino)
                        show_size += st.st_size
                    if ino not in all_show_inodes:
                        all_show_inodes.add(ino)
                        total_shows_bytes += st.st_size
                    if is_video_file(child.name):
                        show_videos += 1
                        library_video_inode_map.setdefault(ino, []).append(child.path)
                        show_vid_inodes.add(ino)
                        ep_dls = sorted(dl_inode_map.get(ino, []))
                        if ep_dls:
                            show_hardlinked += 1
                            show_dls.extend(ep_dls)
                        loose_episodes.append(
                            EpisodeItem(
                                id=f"episode:{child.path}",
                                title=child.name,
                                season_num=None,
                                episode_num=_extract_ep_num(child.name),
                                path=child.path,
                                size=st.st_size,
                                mtime=st.st_mtime,
                                inodes={ino},
                                linked_downloads=ep_dls,
                                nlink_max=st.st_nlink,
                            )
                        )

            if loose_episodes:
                seasons.append(
                    SeasonItem(
                        id=f"season_loose:{show_entry.path}",
                        title="Unsorted Episodes",
                        season_num=0,
                        path=show_entry.path,
                        size=sum(e.size for e in loose_episodes),
                        mtime=max(e.mtime for e in loose_episodes),
                        episodes=loose_episodes,
                        linked_downloads=sorted(
                            {d for ep in loose_episodes for d in ep.linked_downloads}
                        ),
                    )
                )

            seasons.sort(key=lambda s: (s.season_num if s.season_num is not None else 9999, s.title.lower()))
            sh_id = f"show:{show_entry.path}"
            item_video_inodes[sh_id] = show_vid_inodes
            shows.append(
                MediaItem(
                    id=sh_id,
                    title=show_entry.name,
                    media_type="show",
                    path=show_entry.path,
                    size=show_size,
                    file_count=show_files,
                    mtime=show_mtime,
                    linked_downloads=sorted(set(show_dls)),
                    hardlinked_files=show_hardlinked,
                    total_video_files=show_videos,
                    seasons=seasons,
                )
            )

    # 3. Scan Orphans in Downloads
    orphans: List[MediaItem] = []
    real_dl = os.path.realpath(downloads_dir) if downloads_dir else ""
    for fpath, size, mtime, ino, nlink in dl_videos:
        if ino not in library_inodes and nlink == 1:
            parent_name = os.path.basename(os.path.dirname(fpath))
            if os.path.realpath(os.path.dirname(fpath)) == real_dl:
                parent_name = "(root downloads)"
            orphans.append(
                MediaItem(
                    id=f"orphan:{fpath}",
                    title=os.path.basename(fpath),
                    media_type="orphan",
                    path=fpath,
                    size=size,
                    file_count=1,
                    mtime=mtime,
                    linked_downloads=[fpath],
                    hardlinked_files=0,
                    total_video_files=1,
                    is_orphan=True,
                    parent_folder=parent_name,
                )
            )
    orphans.sort(key=lambda o: o.size, reverse=True)

    duplicate_inode_groups = sum(1 for paths in library_video_inode_map.values() if len(paths) >= 2)
    for item in (*movies, *shows):
        inodes_for_item = item_video_inodes.get(item.id, set())
        dup_dirs: Set[str] = set()
        real_item = os.path.realpath(item.path)
        for ino in inodes_for_item:
            for lp in library_video_inode_map.get(ino, []):
                real_lp = os.path.realpath(lp)
                if real_lp == real_item or is_subpath(lp, item.path):
                    continue
                dup_dirs.add(os.path.dirname(lp) if os.path.isfile(lp) else lp)
        item.duplicate_library_paths = sorted(dup_dirs)

    return LibraryCatalog(
        movies=movies,
        shows=shows,
        orphans=orphans,
        downloads_inode_map=dl_inode_map,
        total_movies_size=total_movies_bytes,
        total_shows_size=total_shows_bytes,
        total_orphans_size=sum(o.size for o in orphans),
        library_video_inode_map=library_video_inode_map,
        duplicate_inode_groups=duplicate_inode_groups,
    )


def _split_title_year(title: str) -> Tuple[str, Optional[str]]:
    m = re.match(r"^(.*?)\s*\((\d{4})\)\s*$", title.strip())
    if m:
        return m.group(1).strip(), m.group(2)
    return title.strip(), None


def _tokenize_name(text: str) -> List[str]:
    raw = re.findall(r"[A-Za-z0-9]+", text.lower())
    return [tok for tok in raw if tok]


def is_safe_name_match(media_title: str, candidate_path: str) -> bool:
    """
    Word-boundary token matcher for secondary fallback / remote matching.
    Prevents substring accidents like 'It (2017)' matching 'Gravity.2013.mkv'.
    """
    clean_title, year = _split_title_year(media_title)
    title_tokens = _tokenize_name(clean_title)
    if not title_tokens:
        return False

    cand_tokens = _tokenize_name(candidate_path)
    if not cand_tokens:
        return False

    joined_len = sum(len(t) for t in title_tokens)
    # Require year match when title is very short (<= 4 chars) to avoid false positives
    if joined_len <= 4:
        if year is None:
            return False
        if year not in cand_tokens:
            return False

    # Check if title_tokens appear as a contiguous subsequence in cand_tokens
    n = len(title_tokens)
    for idx in range(len(cand_tokens) - n + 1):
        if cand_tokens[idx : idx + n] == title_tokens:
            # If year is specified on media item and candidate also has a different 4-digit year right after, reject
            if year:
                cand_years = [t for t in cand_tokens if len(t) == 4 and t.isdigit() and 1900 <= int(t) <= 2099]
                if cand_years and year not in cand_years:
                    return False
            return True
    return False


def query_remote_entries(
    remote_name: str,
    timeout: int = 20,
    rclone_config: str = "",
) -> Tuple[List[RemoteMatch], str]:
    """Query top-level and putflix/ entries on rclone remote using structured lsjson."""
    if not remote_name:
        return [], "No remote configured"
    if not shutil.which("rclone"):
        return [], "rclone not installed"

    rc_env = dict(os.environ)
    if rclone_config:
        rc_env["RCLONE_CONFIG"] = rclone_config

    entries: List[RemoteMatch] = []
    seen_paths: Set[str] = set()
    errors: List[str] = []

    for subpath in ("", "putflix"):
        target = f"{remote_name}:/{subpath}" if subpath else f"{remote_name}:/"
        try:
            proc = subprocess.run(
                ["rclone", "lsjson", target],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=rc_env,
            )
            if proc.returncode != 0:
                if subpath == "":
                    err_txt = proc.stderr.strip() or f"rclone exited with {proc.returncode}"
                    errors.append(err_txt)
                continue
            items = json.loads(proc.stdout or "[]")
            for it in items:
                raw_p = str(it.get("Path") or it.get("Name") or "").lstrip("/")
                if not raw_p:
                    continue
                full_p = f"{subpath}/{raw_p}" if subpath else raw_p
                if full_p in seen_paths:
                    continue
                seen_paths.add(full_p)
                entries.append(
                    RemoteMatch(
                        path=full_p,
                        size=max(0, int(it.get("Size", 0) or 0)),
                        is_dir=bool(it.get("IsDir", False)),
                    )
                )
        except subprocess.TimeoutExpired:
            errors.append(f"Timed out querying {target}")
        except Exception as exc:
            if subpath == "":
                errors.append(str(exc))

    return entries, "; ".join(errors)


def _match_remote_entries(
    targets: Sequence[DeletionTarget],
    remote_entries: Sequence[RemoteMatch],
) -> List[RemoteMatch]:
    matched: List[RemoteMatch] = []
    seen: Set[str] = set()
    for t in targets:
        # Strip trailing SxxExx when checking show/episode remote folders if needed
        base_title = re.sub(r"\s*-\s*S\d+E\d+.*$", "", t.title, flags=re.IGNORECASE)
        base_title = re.sub(r"\.(mkv|mp4|avi|m4v|mov|ts|wmv|webm)$", "", base_title, flags=re.IGNORECASE)
        for entry in remote_entries:
            if entry.path in seen:
                continue
            if is_safe_name_match(base_title, entry.path):
                matched.append(entry)
                seen.add(entry.path)
    return matched


def _collect_item_files(path: str) -> List[Tuple[str, os.stat_result]]:
    if os.path.isdir(path):
        return list(_walk_files(path))
    if os.path.isfile(path):
        try:
            return [(path, os.stat(path, follow_symlinks=False))]
        except OSError:
            return []
    return []


def _find_release_folder_cleanups(
    matched_dl_paths: Sequence[str],
    downloads_dir: str,
) -> List[str]:
    """Identify release folders in downloads_dir that become video-empty after removing matches."""
    if not downloads_dir or not os.path.isdir(downloads_dir) or not matched_dl_paths:
        return []

    real_dl = os.path.realpath(downloads_dir)
    deleted_real_files = {os.path.realpath(p) for p in matched_dl_paths}

    candidate_roots: Set[str] = set()
    for p in matched_dl_paths:
        parent = os.path.dirname(os.path.realpath(p))
        if parent == real_dl or not is_subpath(parent, real_dl):
            continue
        # Walk up to top-level release directory directly under downloads_dir
        cur = parent
        while True:
            up = os.path.dirname(cur)
            if up == real_dl or not is_subpath(up, real_dl):
                break
            cur = up
        if is_subpath(cur, real_dl):
            candidate_roots.add(cur)

    cleanups: List[str] = []
    for folder in sorted(candidate_roots):
        has_remaining_video = False
        for fpath, _ in _walk_files(folder):
            if os.path.realpath(fpath) in deleted_real_files:
                continue
            if is_video_file(os.path.basename(fpath)):
                has_remaining_video = True
                break
        if not has_remaining_video:
            cleanups.append(folder)

    return cleanups


def build_deletion_plan(
    selected_items: Sequence[MediaItem],
    shows_dir: str,
    movies_dir: str,
    downloads_dir: str,
    remote_name: Optional[str] = None,
    query_remote: bool = False,
    include_name_fallback: bool = False,
    remote_entries: Optional[Sequence[RemoteMatch]] = None,
    dl_inode_map: Optional[Dict[InodeKey, List[str]]] = None,
    rclone_config: str = "",
    library_video_inode_map: Optional[Dict[InodeKey, List[str]]] = None,
) -> DeletionPlan:
    """Build a complete, inode-verified deletion plan with exact freed-byte accounting."""
    if dl_inode_map is None:
        dl_inode_map, _ = build_downloads_inode_map(downloads_dir)

    library_targets: List[DeletionTarget] = []
    direct_orphan_paths: List[DownloadMatch] = []
    seen_target_paths: Set[str] = set()

    for item in selected_items:
        real_p = os.path.realpath(item.path)
        if real_p in seen_target_paths:
            continue
        seen_target_paths.add(real_p)

        if item.media_type == "orphan" or is_subpath(item.path, downloads_dir):
            try:
                st = os.stat(item.path, follow_symlinks=False)
                direct_orphan_paths.append(
                    DownloadMatch(
                        path=item.path,
                        size=st.st_size,
                        inode=(st.st_dev, st.st_ino),
                        nlink=st.st_nlink,
                        match_kind="inode",
                    )
                )
            except OSError:
                pass
        else:
            library_targets.append(
                DeletionTarget(
                    item_id=item.id,
                    title=item.title,
                    media_type=item.media_type,
                    path=item.path,
                    size=item.size,
                    is_dir=os.path.isdir(item.path),
                )
            )

    # 1. Exact inode matching from library targets -> downloads_dir
    matched_dl_by_path: Dict[str, DownloadMatch] = {m.path: m for m in direct_orphan_paths}
    target_inodes_per_item: Dict[str, Set[InodeKey]] = {}
    all_library_files: List[Tuple[str, os.stat_result]] = []

    for tgt in library_targets:
        files = _collect_item_files(tgt.path)
        all_library_files.extend(files)
        t_inodes: Set[InodeKey] = set()
        found_inode_match = False
        for _, st in files:
            ino = (st.st_dev, st.st_ino)
            t_inodes.add(ino)
            for dl_path in dl_inode_map.get(ino, []):
                found_inode_match = True
                if dl_path not in matched_dl_by_path:
                    try:
                        dl_st = os.stat(dl_path, follow_symlinks=False)
                        matched_dl_by_path[dl_path] = DownloadMatch(
                            path=dl_path,
                            size=dl_st.st_size,
                            inode=(dl_st.st_dev, dl_st.st_ino),
                            nlink=dl_st.st_nlink,
                            match_kind="inode",
                        )
                    except OSError:
                        pass
        target_inodes_per_item[tgt.path] = t_inodes

        # 2. Secondary opt-in safe name fallback (only if 0 inode matches for this target)
        if not found_inode_match and include_name_fallback and downloads_dir and os.path.isdir(downloads_dir):
            clean_title = re.sub(r"\s*-\s*S\d+E\d+.*$", "", tgt.title, flags=re.IGNORECASE)
            clean_title = re.sub(r"\.(mkv|mp4|avi|m4v|mov|ts|wmv|webm)$", "", clean_title, flags=re.IGNORECASE)
            for fpath, st in _walk_files(downloads_dir):
                if not is_video_file(os.path.basename(fpath)):
                    continue
                rel = os.path.relpath(fpath, downloads_dir)
                if is_safe_name_match(clean_title, rel):
                    if fpath not in matched_dl_by_path:
                        matched_dl_by_path[fpath] = DownloadMatch(
                            path=fpath,
                            size=st.st_size,
                            inode=(st.st_dev, st.st_ino),
                            nlink=st.st_nlink,
                            match_kind="name",
                        )

    download_matches = sorted(matched_dl_by_path.values(), key=lambda m: m.path.lower())

    if library_targets and library_video_inode_map is None:
        library_video_inode_map = _collect_library_video_inodes(shows_dir, movies_dir)

    deleted_real_lib_paths = {os.path.realpath(p) for p, _ in all_library_files}
    shared_set: Set[str] = set()
    if library_video_inode_map:
        for fpath, st in all_library_files:
            if not is_video_file(os.path.basename(fpath)):
                continue
            ino = (st.st_dev, st.st_ino)
            for lp in library_video_inode_map.get(ino, []):
                if os.path.realpath(lp) not in deleted_real_lib_paths:
                    shared_set.add(lp)
    shared_library_paths = sorted(shared_set)
    default_delete_downloads = bool(download_matches) and not bool(shared_library_paths)

    # 3. Release folder cleanups (when removing matched downloads leaves video-empty dirs)
    release_folder_cleanups = _find_release_folder_cleanups(
        [m.path for m in download_matches],
        downloads_dir,
    )

    # 4. Remote lookup (optional or injected for tests)
    remote_checked = False
    remote_error = ""
    remote_matches: List[RemoteMatch] = []
    if remote_entries is not None:
        remote_checked = True
        remote_matches = _match_remote_entries(library_targets, remote_entries)
    elif query_remote and remote_name and library_targets:
        remote_checked = True
        r_entries, remote_error = query_remote_entries(remote_name, rclone_config=rclone_config)
        if r_entries:
            remote_matches = _match_remote_entries(library_targets, r_entries)

    # 5. Exact disk space reclaimed accounting
    inode_stats: Dict[InodeKey, Tuple[int, int, Set[str]]] = {}

    def _track_file(fpath: str, st: os.stat_result) -> None:
        ino = (st.st_dev, st.st_ino)
        real_f = os.path.realpath(fpath)
        if ino not in inode_stats:
            inode_stats[ino] = (st.st_size, st.st_nlink, {real_f})
        else:
            inode_stats[ino][2].add(real_f)

    for fpath, st in all_library_files:
        _track_file(fpath, st)

    for dm in download_matches:
        try:
            st = os.stat(dm.path, follow_symlinks=False)
            _track_file(dm.path, st)
        except OSError:
            pass

    for folder in release_folder_cleanups:
        for fpath, st in _walk_files(folder):
            _track_file(fpath, st)

    reclaimable_bytes = 0
    remaining_warnings: List[str] = []
    inode_link_summary: Dict[InodeKey, Tuple[int, int, int]] = {}

    for ino, (sz, nlink, del_paths) in inode_stats.items():
        del_count = len(del_paths)
        inode_link_summary[ino] = (sz, nlink, del_count)
        if del_count >= nlink:
            reclaimable_bytes += sz
        else:
            rem = nlink - del_count
            sample_name = os.path.basename(next(iter(del_paths)))
            remaining_warnings.append(
                f"{sample_name}: {rem} external hardlink(s) remain ({format_bytes(sz)} not freed)"
            )

    return DeletionPlan(
        library_targets=library_targets,
        download_matches=download_matches,
        release_folder_cleanups=release_folder_cleanups,
        remote_matches=remote_matches,
        remote_checked=remote_checked,
        remote_error=remote_error,
        reclaimable_bytes=reclaimable_bytes,
        remaining_link_warnings=remaining_warnings,
        inode_link_summary=inode_link_summary,
        shared_library_paths=shared_library_paths,
        default_delete_downloads=default_delete_downloads,
    )


def compute_scoped_reclaimable_bytes(
    plan: DeletionPlan,
    delete_library: bool,
    delete_downloads: bool,
) -> Tuple[int, List[str]]:
    """Compute exact bytes reclaimed for the currently toggled deletion scopes."""
    inode_stats: Dict[InodeKey, Tuple[int, int, Set[str]]] = {}

    def _track(fpath: str, st: os.stat_result) -> None:
        ino = (st.st_dev, st.st_ino)
        rf = os.path.realpath(fpath)
        if ino not in inode_stats:
            inode_stats[ino] = (st.st_size, st.st_nlink, {rf})
        else:
            inode_stats[ino][2].add(rf)

    if delete_library:
        for tgt in plan.library_targets:
            for fpath, st in _collect_item_files(tgt.path):
                _track(fpath, st)

    if delete_downloads:
        for dm in plan.download_matches:
            try:
                _track(dm.path, os.stat(dm.path, follow_symlinks=False))
            except OSError:
                pass
        for folder in plan.release_folder_cleanups:
            for fpath, st in _walk_files(folder):
                _track(fpath, st)

    freed = 0
    warnings: List[str] = []
    for _, (sz, nlink, del_paths) in inode_stats.items():
        if len(del_paths) >= nlink:
            freed += sz
        else:
            rem = nlink - len(del_paths)
            sample = os.path.basename(next(iter(del_paths)))
            warnings.append(f"{sample}: {rem} link(s) remain ({format_bytes(sz)} stays allocated)")
    return freed, warnings


def build_remote_delete_cmd(remote_name: str, entry: RemoteMatch) -> List[str]:
    """Construct safe rclone command for remote deletion (rejects empty/root paths)."""
    clean_p = entry.path.strip().lstrip("/")
    if not remote_name or not clean_p or clean_p in (".", ".."):
        raise ValueError(f"Refusing unsafe remote path: {entry.path!r}")
    verb = "purge" if entry.is_dir else "deletefile"
    return ["rclone", verb, f"{remote_name}:/{clean_p}"]


def _is_allowed_local_delete(path: str, shows_dir: str, movies_dir: str, downloads_dir: str) -> bool:
    return any(
        base and is_subpath(path, base)
        for base in (shows_dir, movies_dir, downloads_dir)
    )


def _prune_empty_parents(path: str, stop_roots: Sequence[str]) -> None:
    real_stops = {os.path.realpath(r) for r in stop_roots if r}
    cur = os.path.dirname(os.path.realpath(path))
    while cur and cur not in real_stops:
        if not any(is_subpath(cur, r) for r in stop_roots if r):
            break
        try:
            if os.path.isdir(cur) and not os.listdir(cur):
                os.rmdir(cur)
                cur = os.path.dirname(cur)
            else:
                break
        except OSError:
            break


def execute_deletion_plan(
    plan: DeletionPlan,
    shows_dir: str,
    movies_dir: str,
    downloads_dir: str,
    remote_name: Optional[str] = None,
    delete_library: bool = True,
    delete_downloads: bool = True,
    delete_remote: bool = False,
    refresh_jf: bool = True,
    jellyfin_url: str = "",
    jellyfin_api_key: str = "",
    dry_run: bool = False,
    progress_cb: Optional[Callable[[str], None]] = None,
    runner: Optional[Callable[[List[str]], subprocess.CompletedProcess]] = None,
    rclone_config: str = "",
) -> ExecutionResult:
    """Execute a DeletionPlan with strict path-containment guards and accurate accounting."""
    deleted_library: List[str] = []
    deleted_downloads: List[str] = []
    deleted_folders: List[str] = []
    deleted_remote: List[str] = []
    errors: List[str] = []

    scoped_freed, _ = compute_scoped_reclaimable_bytes(plan, delete_library, delete_downloads)

    def _emit(msg: str) -> None:
        if progress_cb:
            progress_cb(msg)

    # Track per-inode removals in dry-run vs real execution accurately
    actual_freed = scoped_freed if dry_run else 0
    removed_inodes_links: Dict[InodeKey, Tuple[int, int, Set[str]]] = {}

    def _delete_local_path(target_path: str, is_dir: bool) -> bool:
        nonlocal actual_freed
        if not _is_allowed_local_delete(target_path, shows_dir, movies_dir, downloads_dir):
            errors.append(f"Safety block: refused to delete path outside managed roots: {target_path}")
            return False
        if not os.path.lexists(target_path):
            return False

        # Snapshot inodes before deleting so we know exact freed bytes
        pre_files = _collect_item_files(target_path)
        for fp, st in pre_files:
            ino = (st.st_dev, st.st_ino)
            rf = os.path.realpath(fp)
            if ino not in removed_inodes_links:
                removed_inodes_links[ino] = (st.st_size, st.st_nlink, {rf})
            else:
                removed_inodes_links[ino][2].add(rf)

        if dry_run:
            return True

        try:
            if is_dir and os.path.isdir(target_path) and not os.path.islink(target_path):
                shutil.rmtree(target_path)
            else:
                os.remove(target_path)
            return True
        except OSError as exc:
            errors.append(f"Failed to delete {target_path}: {exc}")
            return False

    if delete_library:
        for tgt in plan.library_targets:
            if _delete_local_path(tgt.path, tgt.is_dir):
                deleted_library.append(tgt.path)
                _emit(f"Removed library item: {tgt.title}")
                if not dry_run and not tgt.is_dir:
                    _prune_empty_parents(tgt.path, (shows_dir, movies_dir))
                elif not dry_run and tgt.media_type == "season":
                    _prune_empty_parents(tgt.path, (shows_dir,))

    if delete_downloads:
        for dm in plan.download_matches:
            if not os.path.lexists(dm.path):
                continue
            if _delete_local_path(dm.path, os.path.isdir(dm.path)):
                deleted_downloads.append(dm.path)
                _emit(f"Removed download file: {os.path.basename(dm.path)}")

        for folder in plan.release_folder_cleanups:
            if not os.path.lexists(folder):
                continue
            if _delete_local_path(folder, True):
                deleted_folders.append(folder)
                _emit(f"Cleaned release folder: {os.path.basename(folder)}")

        if not dry_run:
            for dm in plan.download_matches:
                _prune_empty_parents(dm.path, (downloads_dir,))

    if not dry_run:
        for _, (sz, nlink, del_set) in removed_inodes_links.items():
            if len(del_set) >= nlink:
                actual_freed += sz

    if delete_remote and plan.remote_matches and remote_name:
        rc_env = dict(os.environ)
        if rclone_config:
            rc_env["RCLONE_CONFIG"] = rclone_config
        run_cmd = runner or (
            lambda cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=rc_env)
        )
        for rmatch in plan.remote_matches:
            try:
                cmd = build_remote_delete_cmd(remote_name, rmatch)
            except ValueError as exc:
                errors.append(str(exc))
                continue
            if dry_run:
                deleted_remote.append(rmatch.path)
                _emit(f"[dry-run] Would delete remote: {rmatch.path}")
                continue
            try:
                proc = run_cmd(cmd)
                if proc.returncode == 0:
                    deleted_remote.append(rmatch.path)
                    _emit(f"Purged from {remote_name}: {rmatch.path}")
                else:
                    err = (proc.stderr or "").strip() or f"exit {proc.returncode}"
                    errors.append(f"Remote delete failed for {rmatch.path}: {err}")
            except Exception as exc:
                errors.append(f"Remote delete failed for {rmatch.path}: {exc}")

    jf_ok = False
    jf_msg = ""
    if refresh_jf and not dry_run and deleted_library:
        jf_ok, jf_msg = trigger_jellyfin_refresh(jellyfin_url, jellyfin_api_key, quiet=True)
    elif dry_run and refresh_jf and deleted_library:
        jf_msg = "[dry-run] Would notify Jellyfin to refresh library"

    return ExecutionResult(
        deleted_library=deleted_library,
        deleted_downloads=deleted_downloads,
        deleted_folders=deleted_folders,
        deleted_remote=deleted_remote,
        errors=errors,
        freed_bytes=actual_freed,
        jellyfin_refreshed=jf_ok,
        jellyfin_message=jf_msg,
        dry_run=dry_run,
    )


# ==============================================================================
# Interactive TUI Application
# ==============================================================================


class DeleteJanitorApp:
    """Modern split-pane Magic Janitor TUI for Jellyfin Reel Sort."""

    TABS: Tuple[Tuple[str, str], ...] = (
        ("Movies", "movies"),
        ("TV Shows", "shows"),
        ("All Media", "all"),
        ("Orphans", "orphans"),
    )
    SORT_MODES: Tuple[Tuple[str, str], ...] = (
        ("size", "Size ↓"),
        ("name", "Name A-Z"),
        ("mtime", "Modified ↓"),
    )

    def __init__(self, cfg: ReelConfig, dry_run: bool = False, theme: Optional[Theme] = None) -> None:
        self.cfg = cfg
        self.dry_run = dry_run
        self.theme = theme or Theme()
        self.active_tab: int = 0
        self.sort_idx: int = 0
        self.filter_query: str = ""
        self.filter_active: bool = False
        self.list_state = ScrollableList()
        self.selected_items: Dict[str, MediaItem] = {}
        self.drill_stack: List[Tuple[str, str, List[MediaItem], int, int]] = []
        self.catalog: Optional[LibraryCatalog] = None
        self.status_banner: str = ""
        self._last_body_h: int = 15

    def _load_catalog(self, screen: TerminalScreen) -> None:
        cat, err = run_with_spinner(
            screen,
            "Scanning Media Library & Download Hardlinks",
            f"Indexing {self.cfg.media_dir} & {self.cfg.downloads_dir}...",
            lambda: scan_library(self.cfg.shows_dir, self.cfg.movies_dir, self.cfg.downloads_dir),
            self.theme,
            banner_subtitle="MAGIC JANITOR // MEDIA CLEANUP",
        )
        if err:
            raise err
        self.catalog = cat

    def _current_tab_items(self) -> List[MediaItem]:
        if self.drill_stack:
            return list(self.drill_stack[-1][2])
        assert self.catalog is not None
        tab_key = self.TABS[self.active_tab][1]
        if tab_key == "movies":
            items = list(self.catalog.movies)
        elif tab_key == "shows":
            items = list(self.catalog.shows)
        elif tab_key == "orphans":
            items = list(self.catalog.orphans)
        else:
            items = list(self.catalog.movies) + list(self.catalog.shows)

        if self.filter_query:
            q = self.filter_query.lower()
            items = [it for it in items if q in it.title.lower() or q in it.path.lower()]

        sort_key = self.SORT_MODES[self.sort_idx][0]
        if sort_key == "size":
            items.sort(key=lambda x: (-x.size, x.title.lower()))
        elif sort_key == "mtime":
            items.sort(key=lambda x: (-x.mtime, x.title.lower()))
        else:
            items.sort(key=lambda x: x.title.lower())
        return items

    def _push_show_drill(self, show: MediaItem) -> None:
        if not show.seasons:
            return
        drill_items: List[MediaItem] = [
            MediaItem(
                id=show.id,
                title=f"[Entire Show] {show.title}",
                media_type="show",
                path=show.path,
                size=show.size,
                file_count=show.file_count,
                mtime=show.mtime,
                linked_downloads=show.linked_downloads,
                hardlinked_files=show.hardlinked_files,
                total_video_files=show.total_video_files,
                seasons=show.seasons,
                duplicate_library_paths=show.duplicate_library_paths,
            )
        ]
        for s in show.seasons:
            drill_items.append(
                MediaItem(
                    id=s.id,
                    title=f"{s.title} ({len(s.episodes)} ep{'s' if len(s.episodes) != 1 else ''})",
                    media_type="season",
                    path=s.path,
                    size=s.size,
                    file_count=len(s.episodes),
                    mtime=s.mtime,
                    linked_downloads=s.linked_downloads,
                    hardlinked_files=sum(1 for e in s.episodes if e.linked_downloads),
                    total_video_files=len(s.episodes),
                    seasons=[s],
                )
            )
        self.drill_stack.append(
            ("show", show.title, drill_items, self.list_state.cursor, self.list_state.offset)
        )
        self.list_state.cursor = 0
        self.list_state.offset = 0

    def _push_season_drill(self, season_item: MediaItem) -> None:
        if not season_item.seasons:
            return
        s = season_item.seasons[0]
        if not s.episodes:
            return
        ep_items: List[MediaItem] = []
        for ep in s.episodes:
            ep_items.append(
                MediaItem(
                    id=ep.id,
                    title=ep.title,
                    media_type="episode",
                    path=ep.path,
                    size=ep.size,
                    file_count=1,
                    mtime=ep.mtime,
                    linked_downloads=ep.linked_downloads,
                    hardlinked_files=1 if ep.linked_downloads else 0,
                    total_video_files=1,
                )
            )
        self.drill_stack.append(
            ("season", f"{season_item.title}", ep_items, self.list_state.cursor, self.list_state.offset)
        )
        self.list_state.cursor = 0
        self.list_state.offset = 0

    def _pop_drill(self) -> bool:
        if not self.drill_stack:
            return False
        _, _, _, prev_cur, prev_off = self.drill_stack.pop()
        self.list_state.cursor = prev_cur
        self.list_state.offset = prev_off
        return True

    def _render_inspector(self, item: Optional[MediaItem], width: int, height: int) -> List[str]:
        t = self.theme
        inner_w = max(10, width - 4)
        if not item:
            return draw_box(
                ["", t.paint("No item highlighted.", t.muted)],
                width=width,
                title="Inspector",
                border_color=t.slate,
                title_color=t.muted,
                fill_height=height,
            )

        lines: List[str] = []
        badge_map = {
            "movie": ("MOVIE", t.cyan),
            "show": ("TV SHOW", t.purple),
            "season": ("SEASON", t.indigo),
            "episode": ("EPISODE", t.sky),
            "orphan": ("ORPHAN DOWNLOAD", t.amber),
        }
        badge_lbl, badge_col = badge_map.get(item.media_type, ("ITEM", t.white))
        lines.append(t.paint(f"◆ {badge_lbl}", t.bold, badge_col))
        lines.append(t.paint(truncate_ansi(item.title, inner_w), t.bold, t.white))
        lines.append(t.paint("─" * inner_w, t.divider))

        lines.append(f"{t.paint('Size:', t.muted)} {t.paint(format_bytes(item.size), t.bold, t.emerald)}")
        lines.append(f"{t.paint('Modified:', t.muted)} {t.paint(format_age(item.mtime), t.white)}")
        lines.append(f"{t.paint('Path:', t.muted)} {t.paint(truncate_ansi(item.path, max(10, inner_w - 6)), t.white)}")

        if item.media_type == "show" and item.seasons:
            lines.append(
                f"{t.paint('Structure:', t.muted)} {len(item.seasons)} season(s), {item.total_video_files} episode(s)"
            )
            lines.append(t.paint("  Tip: Press Enter/→ to drill into seasons", t.dim, t.sky))

        lines.append("")
        if item.is_orphan:
            lines.append(t.paint("● Unlinked Download (nlink=1)", t.bold, t.amber))
            lines.append(t.paint("  Not linked in Shows/ or Movies/.", t.muted))
            lines.append(t.paint("  Deleting frees full file size immediately.", t.emerald))
        elif item.linked_downloads:
            lines.append(
                t.paint(
                    f"● Hardlinked to {len(item.linked_downloads)} download file(s):",
                    t.bold,
                    t.emerald,
                )
            )
            reserve = 10 if item.duplicate_library_paths else 5
            max_show = max(1, height - len(lines) - reserve)
            for dp in item.linked_downloads[:max_show]:
                lines.append(f"  {t.paint('↳', t.cyan)} {t.paint(truncate_ansi(dp, inner_w - 4), t.white)}")
            if len(item.linked_downloads) > max_show:
                lines.append(t.paint(f"  ... +{len(item.linked_downloads) - max_show} more", t.muted))
        else:
            lines.append(t.paint("○ No inode match in downloads/", t.bold, t.muted))
            lines.append(t.paint("  Source download already removed or", t.muted))
            lines.append(t.paint("  located outside downloads directory.", t.muted))

        if item.duplicate_library_paths:
            lines.append("")
            lines.append(t.paint("◈ Duplicate hardlink also in library:", t.bold, t.amber))
            for dup_p in item.duplicate_library_paths[:2]:
                lines.append(f"  {t.paint('↳', t.amber)} {t.paint(truncate_ansi(dup_p, inner_w - 4), t.white)}")
            if len(item.duplicate_library_paths) > 2:
                lines.append(t.paint(f"  ... +{len(item.duplicate_library_paths) - 2} more", t.muted))
            lines.append(t.paint("  Deleting only this copy auto-protects downloads/.", t.muted))

        if item.id in self.selected_items:
            lines.append("")
            lines.append(t.paint("✓ Queued for deletion review", t.bold, t.rose))

        return draw_box(
            lines,
            width=width,
            title="Inspector",
            border_color=t.sky,
            title_color=t.bold + t.sky,
            fill_height=height,
        )

    def _render_list_pane(
        self,
        items: Sequence[MediaItem],
        width: int,
        height: int,
    ) -> List[str]:
        t = self.theme
        inner_w = max(14, width - 4)
        body_h = max(3, height - 2)
        self._last_body_h = body_h
        self.list_state.clamp(len(items), body_h)

        rows: List[str] = []
        if not items:
            msg = "No items match your filter." if self.filter_query else "Nothing found in this category."
            rows.append("")
            rows.append(t.paint(f"  {msg}", t.muted))
        else:
            visible = items[self.list_state.offset : self.list_state.offset + body_h]
            for idx_in_view, item in enumerate(visible):
                abs_idx = self.list_state.offset + idx_in_view
                is_cur = abs_idx == self.list_state.cursor
                is_sel = item.id in self.selected_items

                chk = t.paint("[✓]", t.bold, t.rose) if is_sel else t.paint("[ ]", t.muted)
                tag_map = {
                    "movie": t.paint("MOV", t.cyan),
                    "show": t.paint("TV ", t.purple),
                    "season": t.paint("SEA", t.indigo),
                    "episode": t.paint("EP ", t.sky),
                    "orphan": t.paint("ORP", t.amber),
                }
                tag = tag_map.get(item.media_type, t.paint("ITM", t.white))
                link_dot = (
                    t.paint("◈", t.amber)
                    if item.duplicate_library_paths
                    else (
                        t.paint("●", t.emerald)
                        if (item.linked_downloads or item.is_orphan)
                        else t.paint("○", t.muted)
                    )
                )
                size_txt = format_bytes(item.size)
                size_col = pad_ansi(t.paint(size_txt, t.bold if is_cur else "", t.white if is_cur else t.muted), 9, align="right")
                sb = t.paint(self.list_state.scrollbar_glyph(idx_in_view, body_h, len(items)), t.slate)

                prefix = f"{'▸' if is_cur else ' '} {chk} {tag} {link_dot} "
                # 1 space before size_col, 1 space before scrollbar
                name_w = max(8, inner_w - display_width(prefix) - 12)
                name_part = pad_ansi(
                    t.paint(item.title, t.bold, t.white) if is_cur else t.paint(item.title, t.white),
                    name_w,
                )
                line = f"{prefix}{name_part} {size_col} {sb}"
                if is_cur:
                    line = f"{t.bg_selected}{pad_ansi(line, inner_w)}{t.reset}"
                rows.append(line)

        title = "Library Items"
        if self.drill_stack:
            crumb = " / ".join(lvl[1] for lvl in self.drill_stack)
            title = f"TV Drill-Down: {crumb}"
        subtitle = f"{len(items)} item(s)"
        return draw_box(
            rows,
            width=width,
            title=title,
            subtitle=subtitle,
            border_color=t.sky if not self.filter_active else t.amber,
            title_color=t.bold + (t.amber if self.filter_active else t.sky),
            fill_height=height,
        )

    def _render_main(self, screen: TerminalScreen) -> List[str]:
        assert self.catalog is not None
        t = self.theme
        cols, rows = screen.size()

        banner = render_banner(
            "MAGIC JANITOR // DRY-RUN MODE" if self.dry_run else "MAGIC JANITOR // MEDIA CLEANUP",
            cols,
            rows,
            t,
        )

        # Disk usage & library stats bar
        try:
            du = get_disk_usage(self.cfg.media_dir)
            bar_col = t.rose if du.percent >= 90 else (t.amber if du.percent >= 75 else t.emerald)
            bar = render_bar(du.percent / 100.0, 16, t, fill_color=bar_col)
            disk_str = (
                f"Disk {bar} {t.paint(f'{du.percent:.1f}%', t.bold, bar_col)} "
                f"({t.paint(format_bytes(du.free), t.bold, t.emerald)} free)"
            )
        except OSError:
            disk_str = t.paint("Disk: unavailable", t.muted)

        stats_str = (
            f"{t.paint('Movies:', t.muted)} {t.paint(str(len(self.catalog.movies)), t.bold, t.cyan)} "
            f"({format_bytes(self.catalog.total_movies_size)})  "
            f"{t.paint('Shows:', t.muted)} {t.paint(str(len(self.catalog.shows)), t.bold, t.purple)} "
            f"({format_bytes(self.catalog.total_shows_size)})  "
            f"{t.paint('Orphans:', t.muted)} {t.paint(str(len(self.catalog.orphans)), t.bold, t.amber)}"
        )
        if self.catalog.duplicate_inode_groups > 0:
            stats_str += f"  {t.paint('Duplicates:', t.muted)} {t.paint(str(self.catalog.duplicate_inode_groups), t.bold, t.amber)}"
        status_line = pad_ansi(f" {disk_str}   {t.paint('│', t.divider)}   {stats_str}", cols)

        tabs_data = [
            ("Movies", str(len(self.catalog.movies))),
            ("TV Shows", str(len(self.catalog.shows))),
            ("All Media", str(len(self.catalog.movies) + len(self.catalog.shows))),
            ("Orphans", str(len(self.catalog.orphans))),
        ]
        tab_lines = render_tabs(tabs_data, self.active_tab, cols, t)

        # Filter + Sort + Selection Summary strip
        filter_badge = (
            t.paint(f" Filter: {self.filter_query}█ ", t.bold, t.amber, t.bg_selected)
            if self.filter_active
            else (
                t.paint(f" Filter: {self.filter_query} ", t.amber)
                if self.filter_query
                else t.paint(" [/] Filter ", t.muted)
            )
        )
        sort_badge = t.paint(f"Sort: {self.SORT_MODES[self.sort_idx][1]}", t.sky)
        sel_size = sum(it.size for it in self.selected_items.values())
        sel_badge = (
            t.paint(f"Selected: {len(self.selected_items)} ({format_bytes(sel_size)})", t.bold, t.rose)
            if self.selected_items
            else t.paint("Selected: 0", t.muted)
        )
        dry_badge = t.paint(" [DRY-RUN] ", t.bold, t.amber) if self.dry_run else ""
        ctrl_line = pad_ansi(
            f" {filter_badge}  {t.paint('│', t.divider)}  {sort_badge}  {t.paint('│', t.divider)}  {sel_badge}{dry_badge}",
            cols,
        )

        items = self._current_tab_items()
        self.list_state.clamp(len(items), max(3, rows - len(banner) - 8))
        highlighted = items[self.list_state.cursor] if items else None

        hints = [
            ("↑↓", "Move"),
            ("Space", "Select"),
            ("Enter", "Drill"),
            ("Tab", "Tabs"),
            ("/", "Filter"),
            ("s", "Sort"),
            ("d", "Delete"),
            ("q", "Quit"),
        ]
        if self.catalog.duplicate_inode_groups > 0:
            hints.insert(-1, ("u", "Dedupe"))
        if self.drill_stack:
            hints[2] = ("Esc/←", "Back")
        footer = render_footer(hints, cols, t)

        header_block = list(banner) + [status_line] + tab_lines + [ctrl_line]
        if self.status_banner:
            header_block.append(pad_ansi(f" {self.status_banner}", cols))
        avail_h = max(6, rows - len(header_block) - 1)

        body_lines: List[str]
        if cols >= 92:
            left_w = int(cols * 0.57)
            right_w = cols - left_w - 1
            left_box = self._render_list_pane(items, left_w, avail_h)
            right_box = self._render_inspector(highlighted, right_w, avail_h)
            body_lines = hstack(left_box, right_box, gap=1)
        else:
            inspect_h = min(8, max(5, avail_h // 3))
            list_h = max(5, avail_h - inspect_h)
            left_box = self._render_list_pane(items, cols, list_h)
            right_box = self._render_inspector(highlighted, cols, inspect_h)
            body_lines = left_box + right_box

        frame = header_block + body_lines
        while len(frame) < rows - 1:
            frame.append("")
        return frame[: rows - 1] + [footer]

    def _review_and_execute(self, screen: TerminalScreen, targets: Sequence[MediaItem]) -> None:
        t = self.theme
        has_library_targets = any(it.media_type != "orphan" for it in targets)
        name_fallback = False
        query_remote = has_library_targets and bool(self.cfg.remote_name) and bool(shutil.which("rclone"))

        def _build(use_name_fallback: bool, check_remote: bool) -> DeletionPlan:
            assert self.catalog is not None
            return build_deletion_plan(
                targets,
                self.cfg.shows_dir,
                self.cfg.movies_dir,
                self.cfg.downloads_dir,
                remote_name=self.cfg.remote_name,
                query_remote=check_remote,
                include_name_fallback=use_name_fallback,
                dl_inode_map=self.catalog.downloads_inode_map,
                rclone_config=self.cfg.rclone_config,
                library_video_inode_map=self.catalog.library_video_inode_map,
            )

        plan, err = run_with_spinner(
            screen,
            "Building Deletion Plan",
            f"Verifying hardlink inodes & checking remote '{self.cfg.remote_name}'...",
            lambda: _build(name_fallback, query_remote),
            t,
        )
        if err:
            modal_message(screen, "Plan Error", [t.paint(str(err), t.rose)], t, kind="danger")
            return

        delete_library = bool(plan.library_targets)
        delete_downloads = plan.default_delete_downloads
        delete_remote = False
        refresh_jf = bool(self.cfg.jellyfin_api_key and plan.library_targets)

        while True:
            cols, rows = screen.size()
            box_w = min(max(60, cols - 4), 104)
            inner_w = box_w - 4

            scoped_bytes, warnings = compute_scoped_reclaimable_bytes(
                plan, delete_library=delete_library, delete_downloads=delete_downloads
            )

            lines: List[str] = []
            if self.dry_run:
                lines.append(t.paint("  [DRY-RUN ACTIVE] No files or remote entries will actually be deleted.", t.bold, t.amber))
                lines.append("")

            # [1] Library section
            lines.append(t.paint(f"[1] Jellyfin Library Targets ({len(plan.library_targets)})", t.bold, t.cyan))
            for tgt in plan.library_targets[:5]:
                lines.append(f"    • {truncate_ansi(tgt.title, inner_w - 18)}  ({format_bytes(tgt.size)})")
            if len(plan.library_targets) > 5:
                lines.append(t.paint(f"    ... +{len(plan.library_targets) - 5} more", t.muted))
            if not plan.library_targets:
                lines.append(t.paint("    (None — orphan download selection)", t.muted))

            lines.append("")
            # [2] Downloads section
            lines.append(t.paint(f"[2] Downloads Matches ({len(plan.download_matches)})", t.bold, t.emerald))
            for dm in plan.download_matches[:5]:
                tag = t.paint("[INODE]", t.emerald) if dm.match_kind == "inode" else t.paint("[NAME ]", t.amber)
                lines.append(f"    {tag} {truncate_ansi(dm.path, inner_w - 24)} ({format_bytes(dm.size)})")
            if len(plan.download_matches) > 5:
                lines.append(t.paint(f"    ... +{len(plan.download_matches) - 5} more", t.muted))
            if not plan.download_matches:
                lines.append(t.paint("    No matching files in downloads/ (press [f] to try safe name fallback)", t.muted))

            if plan.release_folder_cleanups:
                lines.append(
                    t.paint(
                        f"    + {len(plan.release_folder_cleanups)} video-empty release folder(s) will also be pruned",
                        t.muted,
                    )
                )

            lines.append("")
            # [3] Cloud Remote section
            lines.append(t.paint(f"[3] Cloud Remote ({self.cfg.remote_name})", t.bold, t.purple))
            if plan.remote_error:
                lines.append(t.paint(f"    ! Remote check warning: {truncate_ansi(plan.remote_error, inner_w - 8)}", t.amber))
            elif plan.remote_matches:
                for rm in plan.remote_matches[:4]:
                    kind = "DIR " if rm.is_dir else "FILE"
                    sz_s = f" ({format_bytes(rm.size)})" if rm.size else ""
                    lines.append(f"    [{kind}] {truncate_ansi(rm.path, inner_w - 20)}{sz_s}")
                if len(plan.remote_matches) > 4:
                    lines.append(t.paint(f"    ... +{len(plan.remote_matches) - 4} more", t.muted))
            else:
                lines.append(t.paint("    No matching remote items found (or remote skipped)", t.muted))

            if warnings:
                lines.append("")
                for w in warnings[:2]:
                    lines.append(t.paint(f"  ⚠ {truncate_ansi(w, inner_w - 4)}", t.amber))

            if plan.shared_library_paths:
                first_dup_folder = os.path.basename(os.path.dirname(plan.shared_library_paths[0]))
                more_s = f" (+{len(plan.shared_library_paths) - 1} more)" if len(plan.shared_library_paths) > 1 else ""
                lines.append("")
                lines.append(
                    t.paint(
                        truncate_ansi(
                            f"  ⚠ Surviving library duplicate detected ({first_dup_folder}{more_s})",
                            inner_w - 2,
                        ),
                        t.bold,
                        t.amber,
                    )
                )
                lines.append(
                    t.paint(
                        "    [2] Delete from Downloads auto-unchecked to avoid re-download.",
                        t.amber,
                    )
                )

            lines.append("")
            lines.append(t.paint("─" * inner_w, t.divider))

            def _chk(val: bool, enabled: bool = True) -> str:
                if not enabled:
                    return t.paint("[—]", t.dim, t.muted)
                return t.paint("[✓]", t.bold, t.emerald) if val else t.paint("[ ]", t.muted)

            lines.append(
                f"  {t.paint('[1]', t.sky)} {_chk(delete_library, bool(plan.library_targets))} Delete from Library   "
                f"{t.paint('[2]', t.sky)} {_chk(delete_downloads, bool(plan.download_matches))} Delete from Downloads"
            )
            lines.append(
                f"  {t.paint('[3]', t.sky)} {_chk(delete_remote, bool(plan.remote_matches))} Purge Cloud Remote    "
                f"{t.paint('[4]', t.sky)} {_chk(refresh_jf, bool(plan.library_targets))} Refresh Jellyfin"
            )
            lines.append(
                f"  {t.paint('[f]', t.sky)} {_chk(name_fallback)} Safe Name Fallback (when 0 inode matches)"
            )
            lines.append("")
            lines.append(
                f"  {t.paint('True Space Reclaimed:', t.bold, t.white)} "
                f"{t.paint(format_bytes(scoped_bytes), t.bold, t.emerald)}"
            )

            modal = draw_box(
                lines,
                width=box_w,
                title="Deletion Review & Scope",
                border_color=t.rose if not self.dry_run else t.amber,
                title_color=t.bold + (t.rose if not self.dry_run else t.amber),
            )

            banner = render_banner("MAGIC JANITOR // DELETION REVIEW", cols, rows, t, compact=True)
            footer = render_footer(
                [("1-4/f", "Toggle Scope"), ("Enter/d", "Proceed to Confirm"), ("Esc/q", "Cancel")],
                cols,
                t,
            )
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
                return
            if key == "1" and plan.library_targets:
                delete_library = not delete_library
            elif key == "2" and plan.download_matches:
                delete_downloads = not delete_downloads
            elif key == "3" and plan.remote_matches:
                delete_remote = not delete_remote
            elif key == "4" and plan.library_targets:
                refresh_jf = not refresh_jf
            elif key in ("f", "F"):
                name_fallback = not name_fallback
                plan, err = run_with_spinner(
                    screen,
                    "Rebuilding Plan",
                    f"Name fallback={'ON' if name_fallback else 'OFF'}...",
                    lambda: _build(name_fallback, False),
                    t,
                )
                if not err and plan.download_matches:
                    delete_downloads = plan.default_delete_downloads
            elif key in ("ENTER", "d", "D"):
                if not (delete_library or delete_downloads or delete_remote):
                    modal_message(screen, "Nothing Selected", ["Enable at least one scope [1-3] to delete."], t, kind="warn")
                    continue

                total_count = (
                    (len(plan.library_targets) if delete_library else 0)
                    + (len(plan.download_matches) if delete_downloads else 0)
                    + (len(plan.remote_matches) if delete_remote else 0)
                )
                require_type = None
                if not self.dry_run and (len(plan.library_targets) >= 5 or scoped_bytes >= 100 * 1024**3):
                    require_type = "DELETE"

                confirm_body = [
                    t.paint(
                        f"About to {'preview deleting' if self.dry_run else 'PERMANENTLY DELETE'} {total_count} item(s).",
                        t.bold,
                        t.amber if self.dry_run else t.rose,
                    ),
                    f"Estimated disk space freed: {t.paint(format_bytes(scoped_bytes), t.bold, t.emerald)}",
                ]
                if delete_remote:
                    confirm_body.append(
                        t.paint(
                            f"Includes {len(plan.remote_matches)} cloud item(s) on {self.cfg.remote_name}!",
                            t.bold,
                            t.purple,
                        )
                    )

                ok = modal_confirm(
                    screen,
                    "Confirm Permanent Deletion" if not self.dry_run else "Confirm Dry-Run Preview",
                    confirm_body,
                    t,
                    confirm_label="Dry-Run" if self.dry_run else "Delete Permanently",
                    cancel_label="Cancel",
                    danger=not self.dry_run,
                    type_to_confirm=require_type,
                )
                if not ok:
                    continue

                exec_res, exec_err = run_with_spinner(
                    screen,
                    "Executing Cleanup" if not self.dry_run else "Running Dry-Run Simulation",
                    "Removing selected paths safely...",
                    lambda: execute_deletion_plan(
                        plan,
                        self.cfg.shows_dir,
                        self.cfg.movies_dir,
                        self.cfg.downloads_dir,
                        remote_name=self.cfg.remote_name,
                        delete_library=delete_library,
                        delete_downloads=delete_downloads,
                        delete_remote=delete_remote,
                        refresh_jf=refresh_jf,
                        jellyfin_url=self.cfg.jellyfin_url,
                        jellyfin_api_key=self.cfg.jellyfin_api_key,
                        dry_run=self.dry_run,
                        rclone_config=self.cfg.rclone_config,
                    ),
                    t,
                )
                if exec_err:
                    modal_message(screen, "Execution Error", [t.paint(str(exec_err), t.rose)], t, kind="danger")
                    return

                res_lines = [
                    t.paint(
                        "Dry-run completed (no files modified)." if exec_res.dry_run else "Cleanup completed!",
                        t.bold,
                        t.amber if exec_res.dry_run else t.emerald,
                    ),
                    f"Library targets:  {len(exec_res.deleted_library)}",
                    f"Download files:   {len(exec_res.deleted_downloads)}",
                    f"Release folders:  {len(exec_res.deleted_folders)}",
                    f"Cloud remote:     {len(exec_res.deleted_remote)}",
                    f"Disk freed:       {t.paint(format_bytes(exec_res.freed_bytes), t.bold, t.emerald)}",
                ]
                if exec_res.jellyfin_message:
                    res_lines.append(f"Jellyfin refresh: {exec_res.jellyfin_message}")
                if exec_res.errors:
                    res_lines.append("")
                    res_lines.append(t.paint(f"Errors ({len(exec_res.errors)}):", t.bold, t.rose))
                    for e in exec_res.errors[:3]:
                        res_lines.append(t.paint(f"  ✗ {e}", t.rose))

                modal_message(
                    screen,
                    "Cleanup Summary",
                    res_lines,
                    t,
                    kind="warn" if exec_res.errors else ("info" if exec_res.dry_run else "ok"),
                )

                if not exec_res.dry_run:
                    self.selected_items.clear()
                    self.drill_stack.clear()
                    self._load_catalog(screen)
                return

    def _run_dedupe_modal(self, screen: TerminalScreen) -> None:
        t = self.theme
        preview, err = run_with_spinner(
            screen,
            "Scanning Library Duplicates",
            "Comparing video inodes across Movies/ and Shows/...",
            lambda: reel_sorter.dedupe_library(cfg=self.cfg, dry_run=True, quiet=True),
            t,
        )
        if err:
            modal_message(screen, "Dedupe Error", [t.paint(str(err), t.rose)], t, kind="danger")
            return

        if not preview or preview.get("groups_found", 0) == 0:
            modal_message(
                screen,
                "No Duplicates Found",
                [t.paint("✓ No duplicate library hardlinks found.", t.bold, t.emerald)],
                t,
                kind="ok",
            )
            return

        kept = preview.get("kept_files", [])
        removed = preview.get("removed_files", [])
        lines: List[str] = [
            f"Found {preview['groups_found']} duplicate group(s) ({len(removed)} extra hardlink(s)):",
            "",
            t.paint("Kept (metadata/oldest):", t.bold, t.emerald),
        ]
        for kp in kept[:4]:
            k_rel = os.path.basename(os.path.dirname(kp)) + "/" + os.path.basename(kp)
            lines.append(f"  {t.paint('✓', t.emerald)} {truncate_ansi(k_rel, 64)}")
        if len(kept) > 4:
            lines.append(t.paint(f"  ... +{len(kept) - 4} more kept", t.muted))

        lines.extend(["", t.paint("Duplicates to remove from library:", t.bold, t.amber)])
        for rp in removed[:5]:
            r_rel = os.path.basename(os.path.dirname(rp)) + "/" + os.path.basename(rp)
            lines.append(f"  {t.paint('-', t.rose)} {truncate_ansi(r_rel, 64)}")
        if len(removed) > 5:
            lines.append(t.paint(f"  ... +{len(removed) - 5} more to remove", t.muted))

        lines.extend(
            [
                "",
                t.paint("✓ downloads/ and cloud remote are NEVER modified.", t.bold, t.emerald),
            ]
        )
        ok = modal_confirm(
            screen,
            "Deduplicate Library Hardlinks" if not self.dry_run else "Deduplicate Library (Dry-Run)",
            lines,
            t,
            confirm_label="Dry-Run Dedupe" if self.dry_run else "Remove Duplicates",
            cancel_label="Cancel",
            danger=not self.dry_run,
            default_confirm=True,
        )
        if not ok:
            return

        exec_res, run_err = run_with_spinner(
            screen,
            "Deduplicating Library" if not self.dry_run else "Running Dedupe Dry-Run",
            "Removing duplicate library hardlinks safely...",
            lambda: reel_sorter.dedupe_library(cfg=self.cfg, dry_run=self.dry_run, quiet=True),
            t,
        )
        if run_err:
            modal_message(screen, "Dedupe Error", [t.paint(str(run_err), t.rose)], t, kind="danger")
            return

        summary_lines = [
            t.paint(
                "Dry-run dedupe complete (no files modified)." if self.dry_run else "Library deduplication complete!",
                t.bold,
                t.amber if self.dry_run else t.emerald,
            ),
            f"Duplicate groups:      {exec_res.get('groups_found', 0)}",
            f"Links {'to remove' if self.dry_run else 'removed'}:       {len(exec_res.get('removed_files', []))}",
            f"Empty folders pruned:  {len(exec_res.get('pruned_dirs', []))}",
            t.paint("downloads/ untouched.", t.muted),
        ]
        modal_message(screen, "Dedupe Summary", summary_lines, t, kind="info" if self.dry_run else "ok")
        if not self.dry_run:
            self.selected_items.clear()
            self.drill_stack.clear()
            self._load_catalog(screen)

    def run(self) -> int:
        if not os.isatty(sys.stdin.fileno()) or not os.isatty(sys.stdout.fileno()):
            cat = scan_library(self.cfg.shows_dir, self.cfg.movies_dir, self.cfg.downloads_dir)
            print(
                f"Jellyfin Reel Sort Magic Janitor — Movies: {len(cat.movies)}, "
                f"Shows: {len(cat.shows)}, Orphans: {len(cat.orphans)}"
            )
            print("Interactive TUI requires a terminal (TTY).")
            return 0

        with TerminalScreen() as screen:
            self._load_catalog(screen)
            while True:
                items = self._current_tab_items()
                screen.render(self._render_main(screen))
                key = screen.read_key(timeout=0.25)
                if key is None or key == "RESIZE":
                    continue
                if key == "CTRL_C":
                    return 130

                # Filter input mode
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
                    if not self._pop_drill():
                        return 0
                elif key == "ESC":
                    if self.filter_query:
                        self.filter_query = ""
                        self.list_state.cursor = 0
                        self.list_state.offset = 0
                    elif not self._pop_drill():
                        return 0
                elif key in ("UP", "k"):
                    self.list_state.move(-1, len(items), self._last_body_h)
                elif key in ("DOWN", "j"):
                    self.list_state.move(1, len(items), self._last_body_h)
                elif key == "PGUP":
                    self.list_state.move(-max(1, self._last_body_h - 2), len(items), self._last_body_h)
                elif key == "PGDN":
                    self.list_state.move(max(1, self._last_body_h - 2), len(items), self._last_body_h)
                elif key == "HOME":
                    self.list_state.move(-len(items), len(items), self._last_body_h)
                elif key == "END":
                    self.list_state.move(len(items), len(items), self._last_body_h)
                elif key in ("a", "A") and items:
                    all_selected = all(it.id in self.selected_items for it in items)
                    if all_selected:
                        for it in items:
                            self.selected_items.pop(it.id, None)
                    else:
                        for it in items:
                            self.selected_items[it.id] = it
                elif key in ("c", "C"):
                    self.selected_items.clear()
                elif key == "TAB":
                    if not self.drill_stack:
                        self.active_tab = (self.active_tab + 1) % len(self.TABS)
                        self.list_state.cursor = 0
                        self.list_state.offset = 0
                elif key == "SHIFT_TAB":
                    if not self.drill_stack:
                        self.active_tab = (self.active_tab - 1) % len(self.TABS)
                        self.list_state.cursor = 0
                        self.list_state.offset = 0
                elif key in ("1", "2", "3", "4") and not self.drill_stack:
                    self.active_tab = int(key) - 1
                    self.list_state.cursor = 0
                    self.list_state.offset = 0
                elif key == "/":
                    self.filter_active = True
                elif key in ("s", "S"):
                    self.sort_idx = (self.sort_idx + 1) % len(self.SORT_MODES)
                elif key in ("r", "R"):
                    self._load_catalog(screen)
                elif key in ("u", "U"):
                    self._run_dedupe_modal(screen)
                elif key == "SPACE" and items:
                    cur = items[self.list_state.cursor]
                    if cur.id in self.selected_items:
                        del self.selected_items[cur.id]
                    else:
                        self.selected_items[cur.id] = cur
                elif key in ("LEFT", "BACKSPACE"):
                    if self._pop_drill():
                        pass
                    elif not self.drill_stack and key == "LEFT":
                        self.active_tab = (self.active_tab - 1) % len(self.TABS)
                        self.list_state.cursor = 0
                        self.list_state.offset = 0
                elif key in ("RIGHT", "ENTER") and items:
                    cur = items[self.list_state.cursor]
                    if cur.media_type == "show" and cur.seasons and not (
                        self.drill_stack and self.drill_stack[-1][0] == "show" and self.list_state.cursor == 0
                    ):
                        self._push_show_drill(cur)
                    elif cur.media_type == "season" and cur.seasons and cur.seasons[0].episodes:
                        self._push_season_drill(cur)
                    elif key == "RIGHT" and not self.drill_stack:
                        self.active_tab = (self.active_tab + 1) % len(self.TABS)
                        self.list_state.cursor = 0
                        self.list_state.offset = 0
                    elif key == "ENTER":
                        targets = list(self.selected_items.values()) if self.selected_items else [cur]
                        self._review_and_execute(screen, targets)
                elif key in ("d", "D", "DELETE"):
                    if self.selected_items:
                        targets = list(self.selected_items.values())
                    elif items:
                        targets = [items[self.list_state.cursor]]
                    else:
                        continue
                    self._review_and_execute(screen, targets)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Jellyfin Reel Sort — Magic Janitor TUI")
    parser.add_argument("--dry-run", action="store_true", help="Simulate deletions without removing files")
    parser.add_argument("--shows-dir", help="Override Shows library directory")
    parser.add_argument("--movies-dir", help="Override Movies library directory")
    parser.add_argument("--downloads-dir", help="Override Downloads directory")
    parser.add_argument("--remote", help="Override rclone remote name")
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI colors")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    overrides: Dict[str, Any] = {}
    if args.shows_dir:
        overrides["SHOWS_DIR"] = args.shows_dir
    if args.movies_dir:
        overrides["MOVIES_DIR"] = args.movies_dir
    if args.downloads_dir:
        overrides["DOWNLOADS_DIR"] = args.downloads_dir
    if args.remote:
        overrides["REMOTE_NAME"] = args.remote

    cfg = load_config(cli_overrides=overrides, script_dir=SCRIPT_DIR)
    theme = Theme(no_color=args.no_color or None)
    app = DeleteJanitorApp(cfg, dry_run=args.dry_run, theme=theme)
    try:
        return app.run()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
