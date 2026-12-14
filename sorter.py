#!/usr/bin/env python3
"""Jellyfin Reel Sort — Media Sorter, Hardlinker & Subtitle Fetcher."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import errno
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Set, Tuple

# Ensure repository root (following symlinks) is importable
SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from guessit import guessit

from lib.config import (
    INCOMPLETE_EXTENSIONS,
    ReelConfig,
    VIDEO_EXTENSIONS,
    discover_jellyfin_url,
    find_subfolder_ci,
    is_sample_or_extra,
    is_subpath,
    is_video_file,
    load_config,
    same_filesystem,
    sanitize_filename,
    smart_title,
    trigger_jellyfin_refresh,
)

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:128.0) Gecko/20100101 Firefox/128.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14.5; rv:128.0) Gecko/20100101 Firefox/128.0",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
]

# Subliminal subtitle downloading imports & Session Patching
try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util import Retry

    _orig_session_init = requests.Session.__init__

    def _patched_session_init(self, *args, **kwargs):
        _orig_session_init(self, *args, **kwargs)
        self.headers["User-Agent"] = random.choice(USER_AGENTS)
        retries = Retry(
            total=3,
            backoff_factor=1.5,
            status_forcelist=[429, 500, 502, 503, 504],
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retries)
        self.mount("https://", adapter)
        self.mount("http://", adapter)

    requests.Session.__init__ = _patched_session_init

    from babelfish import Language
    from subliminal import Episode, Movie, download_best_subtitles, save_subtitles, scan_video
    from subliminal.cache import region as _subliminal_region

    if not _subliminal_region.is_configured:
        try:
            _cache_dir = os.path.expanduser("~/.cache/jellyfin-reel-sort")
            os.makedirs(_cache_dir, exist_ok=True)
            _subliminal_region.configure(
                "dogpile.cache.dbm",
                expiration_time=3600,
                arguments={"filename": os.path.join(_cache_dir, "subliminal.dbm")},
            )
        except Exception:
            # Configure the actual subliminal cache region in-memory on fallback
            _subliminal_region.configure("dogpile.cache.memory")

    logging.getLogger("subliminal").setLevel(logging.CRITICAL)
    SUBLIMINAL_AVAILABLE = True
except ImportError:
    SUBLIMINAL_AVAILABLE = False

_RESOLVED_PROVIDERS: Optional[List[str]] = None
_ACTIVE_CFG: Optional[ReelConfig] = None

# Subtitle language detection patterns from packaged subtitle filenames
_LANG_SUFFIX_MAP = {
    "eng": "en",
    "english": "en",
    "en": "en",
    "spa": "es",
    "spanish": "es",
    "es": "es",
    "fre": "fr",
    "fra": "fr",
    "french": "fr",
    "fr": "fr",
    "ger": "de",
    "deu": "de",
    "german": "de",
    "de": "de",
    "ita": "it",
    "italian": "it",
    "it": "it",
    "por": "pt",
    "portuguese": "pt",
    "pt": "pt",
    "jpn": "ja",
    "japanese": "ja",
    "ja": "ja",
    "chi": "zh",
    "zho": "zh",
    "chinese": "zh",
    "zh": "zh",
    "rus": "ru",
    "russian": "ru",
    "ru": "ru",
    "kor": "ko",
    "korean": "ko",
    "ko": "ko",
    "ara": "ar",
    "arabic": "ar",
    "ar": "ar",
    "dut": "nl",
    "nld": "nl",
    "dutch": "nl",
    "nl": "nl",
}


def _get_cfg(cfg: Optional[ReelConfig] = None) -> ReelConfig:
    global _ACTIVE_CFG
    if cfg is not None:
        _ACTIVE_CFG = cfg
        return cfg
    if _ACTIVE_CFG is None:
        _ACTIVE_CFG = load_config(script_dir=SCRIPT_DIR)
    return _ACTIVE_CFG


def parse_language(code: str) -> Optional[Any]:
    """Robustly parse a 2-letter, 3-letter, or IETF language code into a babelfish Language."""
    if not SUBLIMINAL_AVAILABLE:
        return None
    code = code.strip()
    if not code:
        return None
    for method in (Language.fromietf, Language.fromalpha2, Language.fromalpha3b, Language.fromalpha3t, Language):
        try:
            return method(code)
        except Exception:
            pass
    return None


def get_active_providers(subtitle_providers: str = "", quiet: bool = False) -> List[str]:
    """Resolve operational subtitle providers concurrently, filtering unreachable domains."""
    global _RESOLVED_PROVIDERS
    if _RESOLVED_PROVIDERS is not None:
        return _RESOLVED_PROVIDERS

    if not SUBLIMINAL_AVAILABLE:
        _RESOLVED_PROVIDERS = []
        return _RESOLVED_PROVIDERS

    import requests
    from requests.adapters import HTTPAdapter
    import subliminal.core
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    default_pool = [
        "addic7ed",
        "gestdown",
        "napiprojekt",
        "opensubtitles",
        "opensubtitlescom",
        "subtis",
        "subtitulamos",
        "tvsubtitles",
    ]
    available_names = list(subliminal.core.provider_manager.names())

    if subtitle_providers:
        candidates = [p.strip() for p in subtitle_providers.split(",") if p.strip() in available_names]
    else:
        candidates = [p for p in default_pool if p in available_names and p != "podnapisi"]

    def _probe(p_name: str) -> Tuple[str, bool, str]:
        try:
            cls = subliminal.core.provider_manager[p_name].plugin
            url = getattr(cls, "server_url", None)
            if url:
                with requests.Session() as test_session:
                    no_retry = HTTPAdapter(max_retries=0)
                    test_session.mount("http://", no_retry)
                    test_session.mount("https://", no_retry)
                    test_session.head(url, timeout=2.5, verify=False, allow_redirects=True)
            return p_name, True, ""
        except Exception as exc:
            return p_name, False, type(exc).__name__

    active_set: Set[str] = set()
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(candidates)))) as pool:
        futures = [pool.submit(_probe, p) for p in candidates]
        for fut in as_completed(futures):
            p_name, ok, err_name = fut.result()
            if ok:
                active_set.add(p_name)
            elif not quiet:
                print(f"  [!] Provider '{p_name}' unreachable (skipping): {err_name}")

    _RESOLVED_PROVIDERS = [p for p in candidates if p in active_set]
    return _RESOLVED_PROVIDERS


def cleanup_source(source_path: str, cfg: Optional[ReelConfig] = None, dry_run: bool = False) -> None:
    """Safely remove or archive source_path according to cfg.cleanup_mode."""
    c = _get_cfg(cfg)
    if c.cleanup_mode == "delete":
        if dry_run:
            print(f"  -> [dry-run] Would delete source: {source_path}")
            return
        try:
            if os.path.exists(source_path):
                os.remove(source_path)
                print(f"  -> Deleted source: {source_path}")
                if c.downloads_dir and os.path.isdir(c.downloads_dir):
                    clean_downloads = os.path.realpath(c.downloads_dir)
                    parent = os.path.dirname(source_path)
                    while parent and os.path.realpath(parent) != clean_downloads:
                        if not is_subpath(parent, clean_downloads):
                            break
                        try:
                            if os.path.isdir(parent) and not os.listdir(parent):
                                os.rmdir(parent)
                                print(f"  -> Pruned empty folder: {parent}")
                                parent = os.path.dirname(parent)
                            else:
                                break
                        except OSError:
                            break
        except Exception as exc:
            print(f"  -> Warning: Failed to delete {source_path}: {exc}")

    elif c.cleanup_mode == "move":
        if dry_run:
            print(f"  -> [dry-run] Would move source to archive ({c.archive_dir}): {source_path}")
            return
        try:
            if os.path.exists(source_path):
                os.makedirs(c.archive_dir, exist_ok=True)
                base_name = os.path.basename(source_path)
                dest_archive = os.path.join(c.archive_dir, base_name)
                if os.path.exists(dest_archive):
                    stem, ext = os.path.splitext(base_name)
                    counter = 1
                    while os.path.exists(dest_archive):
                        dest_archive = os.path.join(c.archive_dir, f"{stem} ({counter}){ext}")
                        counter += 1
                shutil.move(source_path, dest_archive)
                print(f"  -> Moved source to archive: {dest_archive}")
        except Exception as exc:
            print(f"  -> Warning: Failed to move {source_path}: {exc}")


def prune_downloads_directory(cfg: Optional[ReelConfig] = None, dry_run: bool = False) -> None:
    """When CLEANUP_MODE is 'delete', remove leftover clutter files and empty folders."""
    c = _get_cfg(cfg)
    if c.cleanup_mode != "delete" or not c.downloads_dir or not os.path.isdir(c.downloads_dir):
        return

    clutter_exts = (
        ".txt",
        ".nfo",
        ".url",
        ".website",
        ".html",
        ".htm",
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".sfv",
        ".md",
        ".idx",
        ".sub",
        ".srt",
        ".vtt",
    )

    clean_dl = os.path.realpath(c.downloads_dir)

    for root, _, files in os.walk(c.downloads_dir, topdown=False):
        if os.path.realpath(root) == clean_dl:
            continue

        has_media = False
        for _, _, fs in os.walk(root):
            if any(is_video_file(f) for f in fs):
                has_media = True
                break

        if not has_media:
            for f in files:
                if f.lower().endswith(clutter_exts):
                    file_path = os.path.join(root, f)
                    if dry_run:
                        print(f"  -> [dry-run] Would delete leftover file: {f}")
                    else:
                        try:
                            os.remove(file_path)
                            print(f"  -> Deleted leftover file: {f}")
                        except OSError:
                            pass

            if not dry_run:
                try:
                    if not os.listdir(root):
                        os.rmdir(root)
                        print(f"  -> Pruned empty folder: {root}")
                except OSError:
                    pass


def sanitize_srt_file(filepath: str) -> bool:
    """
    Clean and standardize an SRT file: strip UTF-8/UTF-16 BOM, normalize CRLF, ensure 0644.
    Uses copy-on-write (atomic temp file replace) when st_nlink > 1 so hardlinked
    source files in downloads/ are NEVER mutated!
    """
    try:
        if not os.path.isfile(filepath):
            return False

        st = os.stat(filepath)
        with open(filepath, "rb") as f:
            raw = f.read()

        if not raw:
            return False

        needs_fix = False

        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
            needs_fix = True
        elif raw.startswith(b"\xff\xfe"):
            raw = raw.decode("utf-16-le", errors="replace").encode("utf-8")
            needs_fix = True
        elif raw.startswith(b"\xfe\xff"):
            raw = raw.decode("utf-16-be", errors="replace").encode("utf-8")
            needs_fix = True

        text = None
        for enc in ("utf-8", "cp1252", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue

        if text is None:
            text = raw.decode("utf-8", errors="replace")
            needs_fix = True

        if text.startswith("\ufeff"):
            text = text.lstrip("\ufeff")
            needs_fix = True

        if "\r\n" not in text and "\n" in text:
            needs_fix = True

        if not needs_fix:
            try:
                if st.st_nlink == 1:
                    os.chmod(filepath, 0o644)
            except OSError:
                pass
            return False

        lines = [line.rstrip("\r\n") for line in text.split("\n")]
        clean_content = "\r\n".join(lines).strip() + "\r\n"
        encoded = clean_content.encode("utf-8")

        parent = os.path.dirname(os.path.abspath(filepath))
        fd, tmp_path = tempfile.mkstemp(prefix=".srt_", dir=parent or ".")
        try:
            with os.fdopen(fd, "wb") as tmp_f:
                tmp_f.write(encoded)
            os.chmod(tmp_path, 0o644)
            # Atomic replace breaks any hardlink safely (copy-on-write)
            os.replace(tmp_path, filepath)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

        return True
    except Exception as exc:
        print(f"  [!] Failed to sanitize SRT {filepath}: {exc}")
        return False


def sanitize_all_existing_subtitles(cfg: Optional[ReelConfig] = None, quiet: bool = False) -> None:
    """Scan SHOWS_DIR and MOVIES_DIR to repair existing .srt files cleanly."""
    c = _get_cfg(cfg)
    dirs_to_check = [d for d in (c.shows_dir, c.movies_dir) if d and os.path.isdir(d)]
    if not dirs_to_check:
        return

    fixed = 0
    for base_dir in dirs_to_check:
        for root, _, files in os.walk(base_dir):
            for f in files:
                if f.lower().endswith(".srt"):
                    if sanitize_srt_file(os.path.join(root, f)):
                        fixed += 1

    if fixed > 0 and not quiet:
        print(f"[+] Subtitle sanitizer: Repaired {fixed} existing subtitle file(s) (BOM/CRLF).")


def _detect_subtitle_lang(filename: str) -> str:
    stem = os.path.splitext(filename)[0].lower()
    tokens = [t for t in re.split(r"[._\-\s\[\]()]+", stem) if t]
    for tok in reversed(tokens):
        if tok in _LANG_SUFFIX_MAP:
            return _LANG_SUFFIX_MAP[tok]
    return "en"


def find_accompanying_subtitles(
    root: str,
    video_file: str,
    s_num: Optional[int] = None,
    e_num: Optional[int] = None,
) -> Optional[str]:
    """Find subtitle files packaged with the download in root or a Subs/ subfolder."""
    base_name = os.path.splitext(video_file)[0]

    for ext in (".srt", ".en.srt", ".eng.srt", ".vtt", ".ass"):
        candidate = os.path.join(root, f"{base_name}{ext}")
        if os.path.isfile(candidate):
            return candidate

    search_dirs = [root]
    for sub in ("Subs", "subs", "Subtitles", "subtitles"):
        sub_dir = os.path.join(root, sub)
        if os.path.isdir(sub_dir):
            search_dirs.append(sub_dir)

    all_subs: List[str] = []
    for d in search_dirs:
        try:
            for f in sorted(os.listdir(d)):
                if f.lower().endswith((".srt", ".vtt", ".ass")):
                    all_subs.append(os.path.join(d, f))
        except OSError:
            pass

    if s_num is not None and e_num is not None:
        patterns = [
            rf"[sS]{s_num:02d}[eE]{e_num:02d}",
            rf"{s_num}x{e_num:02d}",
            rf"{s_num}x{e_num}",
        ]
        for sub_path in all_subs:
            filename = os.path.basename(sub_path)
            if any(re.search(p, filename) for p in patterns):
                lang = _detect_subtitle_lang(filename)
                if lang == "en":
                    return sub_path
        for sub_path in all_subs:
            filename = os.path.basename(sub_path)
            if any(re.search(p, filename) for p in patterns):
                return sub_path
        return None

    for sub_path in all_subs:
        fn = os.path.basename(sub_path).lower()
        if any(w in fn for w in ("eng", "english", ".en.")):
            return sub_path

    if len(all_subs) == 1:
        return all_subs[0]

    return None


def _get_missing_languages(dest_dir: str, base_stem: str, languages: Set[Any]) -> Set[Any]:
    missing = set()
    for lang in languages:
        code_2 = lang.alpha2
        code_3 = lang.alpha3
        existing = [
            f"{base_stem}.{code_2}.srt",
            f"{base_stem}.{code_3}.srt",
            f"{base_stem}.{code_2}.sub",
            f"{base_stem}.{code_3}.sub",
            f"{base_stem}.{code_2}.vtt",
            f"{base_stem}.{code_3}.vtt",
            f"{base_stem}.{code_2}.ass",
            f"{base_stem}.{code_3}.ass",
            f"{base_stem}.srt",
        ]
        if not any(os.path.exists(os.path.join(dest_dir, c)) for c in existing):
            missing.add(lang)
    return missing


def _build_video_object(
    dest_path: str,
    media_type: str,
    info: Dict[str, Any],
    show_name: Optional[str] = None,
    s_num: Optional[int] = None,
    e_num: Optional[int] = None,
    movie_name: Optional[str] = None,
    year: Any = None,
    original_filename: Optional[str] = None,
) -> Any:
    video = None
    try:
        video = scan_video(dest_path, name=original_filename)
    except Exception:
        pass

    if media_type == "episode":
        if not isinstance(video, Episode):
            guess = dict(info) if info else {}
            guess.update({"title": show_name, "season": s_num, "episode": e_num, "type": "episode"})
            if year:
                guess["year"] = int(year) if str(year).isdigit() else year
            video = Episode.fromguess(dest_path, guess)
    else:
        if not isinstance(video, Movie):
            guess = dict(info) if info else {}
            guess.update({"title": movie_name, "type": "movie"})
            if year:
                guess["year"] = int(year) if str(year).isdigit() else year
            video = Movie.fromguess(dest_path, guess)

    return video


def batch_fetch_subtitles(
    pending: List[Dict[str, Any]],
    cfg: Optional[ReelConfig] = None,
    dry_run: bool = False,
    quiet: bool = False,
) -> int:
    """Download subtitles for a batch of media files using a shared Subliminal session."""
    c = _get_cfg(cfg)
    if not c.enable_subtitles or not SUBLIMINAL_AVAILABLE or not pending:
        return 0
    if dry_run:
        if not quiet:
            print(f"\n[dry-run] Would check online subtitles for {len(pending)} file(s).")
        return 0

    languages: Set[Any] = set()
    for code in c.subtitle_languages.split(","):
        parsed = parse_language(code)
        if parsed:
            languages.add(parsed)
    if not languages:
        return 0

    queue = []
    for item in pending:
        dest_path = item["dest_path"]
        dest_dir = os.path.dirname(dest_path)
        base_stem = os.path.splitext(os.path.basename(dest_path))[0]
        nosubs_marker = os.path.join(dest_dir, f"{base_stem}.nosubs")

        missing = _get_missing_languages(dest_dir, base_stem, languages)
        if not missing:
            if os.path.exists(nosubs_marker):
                try:
                    os.remove(nosubs_marker)
                except OSError:
                    pass
            if not quiet:
                print(f"  -> Subtitles already exist for: {base_stem}")
            continue

        if os.path.exists(nosubs_marker):
            mtime = os.path.getmtime(nosubs_marker)
            if time.time() - mtime > 86400 * 3:
                try:
                    os.remove(nosubs_marker)
                except OSError:
                    pass
            else:
                if not quiet:
                    print(f"  -> Skipping (marked .nosubs from previous run): {base_stem}")
                continue

        try:
            video = _build_video_object(
                dest_path,
                item["media_type"],
                item["info"],
                show_name=item.get("show_name"),
                s_num=item.get("s_num"),
                e_num=item.get("e_num"),
                movie_name=item.get("movie_name"),
                year=item.get("year"),
                original_filename=item.get("original_filename"),
            )
        except Exception as exc:
            if not quiet:
                print(f"  [!] Could not build video object for {base_stem}: {exc}")
            continue

        queue.append((video, dest_dir, base_stem, nosubs_marker))

    if not queue:
        return 0

    active_providers = get_active_providers(c.subtitle_providers, quiet=quiet)
    if not active_providers:
        if not quiet:
            print("  [!] No reachable subtitle providers available; skipping subtitle downloads.")
        return 0

    chunk_size = 10
    total_saved = 0

    if not quiet:
        print(f"\n[+] Querying subtitle providers for {len(queue)} file(s) in chunks of {chunk_size}...")
        print(f"    Providers: {', '.join(active_providers)}")

    for i in range(0, len(queue), chunk_size):
        chunk = queue[i : i + chunk_size]
        video_objects = [entry[0] for entry in chunk]
        if not quiet:
            total_chunks = (len(queue) + chunk_size - 1) // chunk_size
            print(f"\n  -> Processing chunk {i // chunk_size + 1}/{total_chunks} ({len(chunk)} files)...")

        chunk_subtitles: Dict[Any, Any] = {}
        query_succeeded = False
        try:
            chunk_subtitles = download_best_subtitles(
                video_objects,
                languages,
                providers=active_providers,
            )
            query_succeeded = True
        except Exception as exc:
            if not quiet:
                print(f"  [!] Chunk subtitle query error: {exc}")

        for video, dest_dir, base_stem, nosubs_marker in chunk:
            subs = chunk_subtitles.get(video, [])
            if subs:
                try:
                    saved = save_subtitles(video, subs, directory=dest_dir, encoding="utf-8", language_format="alpha2")
                    for s in saved:
                        sub_name = f"{base_stem}.{s.language.alpha2}.srt"
                        sub_path = os.path.join(dest_dir, sub_name)
                        if os.path.exists(sub_path):
                            sanitize_srt_file(sub_path)
                        if not quiet:
                            print(f"    [✓] Saved: {sub_name}")
                    total_saved += len(saved)
                    if os.path.exists(nosubs_marker):
                        try:
                            os.remove(nosubs_marker)
                        except OSError:
                            pass
                except Exception as exc:
                    if not quiet:
                        print(f"    [!] Failed to save subtitle for {base_stem}: {exc}")
            elif query_succeeded:
                if not quiet:
                    print(f"    [-] No subtitles found for: {base_stem}")
                try:
                    with open(nosubs_marker, "w", encoding="utf-8") as _f:
                        _f.write(f"No subtitles found: {datetime.datetime.now().isoformat()}\n")
                except OSError:
                    pass
            else:
                if not quiet:
                    print(f"    [?] Subtitle status unknown (query error) for: {base_stem}")

        if i + chunk_size < len(queue):
            time.sleep(max(0.0, c.subtitle_delay))

    return total_saved


def normalize_title(t: Any) -> str:
    """Normalize a media title for robust comparison (strips punctuation and articles)."""
    if not t:
        return ""
    s = str(t).lower()
    s = re.sub(r"\b(and|the|a|an)\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def _coerce_episode_numbers(raw_ep: Any) -> Optional[List[int]]:
    if raw_ep is None:
        return None
    items = raw_ep if isinstance(raw_ep, (list, tuple)) else [raw_ep]
    nums: List[int] = []
    for x in items:
        try:
            nums.append(int(x))
        except (ValueError, TypeError):
            continue
    return sorted(set(nums)) if nums else None


def _coerce_season_number(raw_season: Any) -> Optional[int]:
    if raw_season is None:
        return None
    val = raw_season[0] if isinstance(raw_season, (list, tuple)) and raw_season else raw_season
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def build_library_index(cfg: Optional[ReelConfig] = None) -> Tuple[Dict[Tuple[str, int, int], str], Dict[Any, Any]]:
    """Build an in-memory index of all existing shows and movies in Jellyfin library."""
    c = _get_cfg(cfg)
    shows_index: Dict[Tuple[str, int, int], str] = {}
    movies_index: Dict[Any, Any] = {}

    if c.shows_dir and os.path.isdir(c.shows_dir):
        for root, _, files in os.walk(c.shows_dir):
            for f in files:
                if is_video_file(f):
                    info = guessit(f)
                    if "title" in info and "season" in info and "episode" in info:
                        nt = normalize_title(info["title"])
                        s = _coerce_season_number(info["season"])
                        eps = _coerce_episode_numbers(info["episode"])
                        if s is not None and eps:
                            full_p = os.path.join(root, f)
                            for e in eps:
                                shows_index[(nt, s, e)] = full_p

    if c.movies_dir and os.path.isdir(c.movies_dir):
        for root, _, files in os.walk(c.movies_dir):
            for f in files:
                if is_video_file(f):
                    info = guessit(f)
                    if "title" in info and info.get("type") == "movie":
                        nt = normalize_title(info["title"])
                        yr = None
                        if "year" in info and str(info["year"]).isdigit():
                            yr = int(info["year"])
                        full_p = os.path.join(root, f)
                        if yr:
                            movies_index[(nt, yr)] = full_p
                        movies_index.setdefault(("__any__", nt), (yr, full_p))

    return shows_index, movies_index


def find_existing_library_match(
    rel_path: str,
    shows_index: Dict[Tuple[str, int, int], str],
    movies_index: Dict[Any, Any],
) -> Optional[str]:
    """Check if a remote relative file path matches an existing item in the Jellyfin library."""
    filename = os.path.basename(rel_path)
    info = guessit(filename)
    if "title" not in info or ("season" not in info and "episode" not in info and info.get("type") != "movie"):
        rel_info = guessit(rel_path)
        if "title" in rel_info:
            info = rel_info

    if "title" in info and "season" in info and "episode" in info:
        nt = normalize_title(info["title"])
        s = _coerce_season_number(info["season"])
        eps = _coerce_episode_numbers(info["episode"])
        if s is not None and eps:
            for e in eps:
                if (nt, s, e) in shows_index:
                    return shows_index[(nt, s, e)]

    elif "title" in info and info.get("type") == "movie":
        nt = normalize_title(info["title"])
        yr = None
        if "year" in info and str(info["year"]).isdigit():
            yr = int(info["year"])
        if yr and (nt, yr) in movies_index:
            return movies_index[(nt, yr)]
        any_entry = movies_index.get(("__any__", nt))
        if any_entry:
            lib_yr, lib_path = any_entry
            # Never treat different-year remakes (e.g. Dune 1984 vs Dune 2021) as duplicates!
            if yr is not None and lib_yr is not None and yr != lib_yr:
                return None
            return lib_path
        if nt in movies_index:
            return movies_index[nt]

    return None


def pre_sync_check(
    exclude_file: Optional[str] = None,
    remote_name: Optional[str] = None,
    cfg: Optional[ReelConfig] = None,
    dry_run: bool = False,
) -> int:
    """Scan remote files via rclone lsf and prevent re-downloading media already in Jellyfin."""
    c = _get_cfg(cfg)
    remote = remote_name or c.remote_name or "put.io"

    print(f"[*] Running smart pre-sync check on remote '{remote}:/'...")
    try:
        rclone_bin = shutil.which("rclone") or "rclone"
        rc_env = dict(os.environ)
        if c.rclone_config:
            rc_env["RCLONE_CONFIG"] = c.rclone_config
        res = subprocess.run(
            [rclone_bin, "lsf", f"{remote}:/", "--recursive", "--files-only"],
            capture_output=True,
            text=True,
            timeout=45,
            env=rc_env,
        )
        if res.returncode != 0:
            print(f"  [!] Notice: rclone lsf returned code {res.returncode}. Skipping pre-sync filter.")
            return 0
        remote_files = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except Exception as exc:
        print(f"  [!] Notice: Pre-sync rclone check skipped: {exc}")
        return 0

    if not remote_files:
        print("  [i] No files detected on remote.")
        return 0

    print(f"[*] Indexing Jellyfin library to match against {len(remote_files)} remote file(s)...")
    shows_index, movies_index = build_library_index(c)

    excluded_entries: List[str] = []
    restored_hardlinks = 0

    for rel_path in remote_files:
        if not is_video_file(rel_path) or is_sample_or_extra(rel_path):
            continue

        filename = os.path.basename(rel_path)
        if filename.startswith("."):
            continue

        local_dl_path = os.path.join(c.downloads_dir, rel_path) if c.downloads_dir else None
        if local_dl_path and c.downloads_dir and not is_subpath(local_dl_path, c.downloads_dir):
            continue

        already_in_downloads = (
            bool(local_dl_path)
            and os.path.isfile(local_dl_path)
            and os.path.getsize(local_dl_path) > 1024 * 1024
        )

        existing_match = find_existing_library_match(rel_path, shows_index, movies_index)
        if existing_match:
            clean_rel = rel_path.replace("\\", "/")
            esc_path = clean_rel.replace("[", "\\[").replace("]", "\\]")
            esc_base = filename.replace("[", "\\[").replace("]", "\\]")

            excluded_entries.append(f"/{esc_path}")
            if esc_base != esc_path:
                excluded_entries.append(f"/{esc_base}")

            print(
                f"  [✓] Skipping remote file (already in Jellyfin library): {clean_rel} -> {os.path.basename(existing_match)}"
            )

            if local_dl_path and not already_in_downloads and not dry_run:
                try:
                    os.makedirs(os.path.dirname(local_dl_path), exist_ok=True)
                    if not os.path.exists(local_dl_path):
                        os.link(existing_match, local_dl_path)
                        restored_hardlinks += 1
                except OSError:
                    pass

    if excluded_entries:
        unique_excludes = list(dict.fromkeys(excluded_entries))
        print(f"[+] Smart pre-sync: Found {len(unique_excludes)} already-existing item(s) to skip.")
        if restored_hardlinks > 0:
            print(f"[+] Smart pre-sync: Reconstructed {restored_hardlinks} zero-space hardlink(s) in downloads folder.")

        if exclude_file and not dry_run:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(exclude_file)), exist_ok=True)
                with open(exclude_file, "w", encoding="utf-8") as f:
                    for entry in unique_excludes:
                        f.write(f"{entry}\n")
            except OSError as exc:
                print(f"  [!] Warning: Failed to write exclude file: {exc}")
    else:
        print("[+] Smart pre-sync: No duplicate media detected. All remote files are new.")

    return len(excluded_entries)


def _link_or_copy(
    source_path: str,
    dest_path: str,
    copy_fallback: bool = False,
) -> Tuple[bool, str]:
    """Create hardlink (with optional copy fallback on EXDEV)."""
    try:
        os.link(source_path, dest_path)
        return True, "linked"
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            if copy_fallback:
                shutil.copy2(source_path, dest_path)
                return True, "copied"
            return (
                False,
                "Cross-device link error (EXDEV): source and destination are on different filesystems/mounts. "
                "Keep downloads and media on the same partition or pass --copy-fallback.",
            )
        return False, str(exc)


def _link_accompanying_subtitle(
    inc_sub: str,
    dest_dir: str,
    dest_stem: str,
    cfg: ReelConfig,
    dry_run: bool,
    quiet: bool,
) -> None:
    sub_ext = os.path.splitext(inc_sub)[1].lower()
    lang_code = _detect_subtitle_lang(os.path.basename(inc_sub))
    dest_sub = os.path.join(dest_dir, f"{dest_stem}.{lang_code}{sub_ext}")

    if dry_run:
        if not quiet:
            print(f"  [dry-run] Would link included subtitle: {os.path.basename(dest_sub)}")
        return

    if not os.path.exists(dest_sub):
        try:
            try:
                os.link(inc_sub, dest_sub)
            except OSError:
                shutil.copy2(inc_sub, dest_sub)
            if sub_ext == ".srt":
                sanitize_srt_file(dest_sub)
            if not quiet:
                print(f"  [✓] Linked included subtitle: {os.path.basename(dest_sub)}")
            cleanup_source(inc_sub, cfg=cfg, dry_run=dry_run)
        except Exception as exc:
            if not quiet:
                print(f"  [!] Failed to link included subtitle: {exc}")
    else:
        try:
            if not os.path.samefile(inc_sub, dest_sub):
                if os.path.getsize(inc_sub) > os.path.getsize(dest_sub):
                    os.remove(dest_sub)
                    try:
                        os.link(inc_sub, dest_sub)
                    except OSError:
                        shutil.copy2(inc_sub, dest_sub)
                    if sub_ext == ".srt":
                        sanitize_srt_file(dest_sub)
        except OSError:
            pass
        if cfg.cleanup_mode in ("delete", "move"):
            cleanup_source(inc_sub, cfg=cfg, dry_run=dry_run)


_METADATA_EXTS = (".nfo", ".jpg", ".jpeg", ".png", ".webp", ".bif", ".tbn")
_SUB_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".sub", ".idx")


def _score_library_keeper(video_path: str) -> Tuple[int, int, int, float, int]:
    """
    Score a library video path to decide which duplicate hardlink folder to keep.
    Higher score wins: prefers folders with Jellyfin metadata (.nfo/artwork),
    more companion files/episodes, older directory creation/modification time, and cleaner paths.
    """
    parent = os.path.dirname(video_path)
    meta_count = 0
    sub_count = 0
    other_videos = 0

    try:
        parent_mtime = os.stat(parent, follow_symlinks=False).st_mtime
    except OSError:
        parent_mtime = 0.0

    try:
        with os.scandir(parent) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    lname = entry.name.lower()
                    if lname.endswith(_METADATA_EXTS):
                        meta_count += 1
                    elif lname.endswith(_SUB_EXTS):
                        sub_count += 1
                    elif entry.path != video_path and is_video_file(entry.name):
                        other_videos += 1
                except OSError:
                    continue
    except OSError:
        pass

    # For TV Season folders, include metadata/seasons from show root as tie-supporting signal
    parent_base = os.path.basename(parent)
    if re.match(r"^(season|specials)\b", parent_base, flags=re.IGNORECASE):
        show_root = os.path.dirname(parent)
        try:
            with os.scandir(show_root) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            if entry.name.lower().endswith(_METADATA_EXTS):
                                meta_count += 1
                        elif entry.is_dir(follow_symlinks=False) and entry.path != parent:
                            other_videos += 1
                    except OSError:
                        continue
        except OSError:
            pass

    return (1 if meta_count > 0 else 0, meta_count + sub_count, other_videos, -parent_mtime, -len(video_path))


def _index_library_inodes(shows_dir: str, movies_dir: str) -> Dict[Tuple[int, int], str]:
    """Index all existing library video inodes -> preferred file path to prevent duplicate links."""
    inodes: Dict[Tuple[int, int], str] = {}
    scores: Dict[Tuple[int, int], Tuple[int, int, int, float, int]] = {}
    for root_dir in (movies_dir, shows_dir):
        if not root_dir or not os.path.isdir(root_dir):
            continue
        for cur, _, files in os.walk(root_dir):
            for fname in sorted(files):
                if not is_video_file(fname):
                    continue
                fpath = os.path.join(cur, fname)
                try:
                    st = os.stat(fpath, follow_symlinks=False)
                except OSError:
                    continue
                ino = (st.st_dev, st.st_ino)
                sc = _score_library_keeper(fpath)
                if ino not in inodes or sc > scores[ino]:
                    inodes[ino] = fpath
                    scores[ino] = sc
    return inodes


def _find_existing_video_ci(dest_dir: str, stem: str, ext: str) -> Optional[str]:
    """Find an existing video matching stem case-insensitively inside dest_dir."""
    if not dest_dir or not os.path.isdir(dest_dir):
        return None
    exact = os.path.join(dest_dir, f"{stem}{ext}")
    if os.path.exists(exact):
        return exact
    target_stem = stem.lower()
    target_ext = ext.lower()
    fallback: Optional[str] = None
    try:
        for entry in sorted(os.scandir(dest_dir), key=lambda e: e.name.lower()):
            if not entry.is_file() or not is_video_file(entry.name):
                continue
            cur_stem, cur_ext = os.path.splitext(entry.name)
            if cur_stem.lower() == target_stem:
                if cur_ext.lower() == target_ext:
                    return entry.path
                if fallback is None:
                    fallback = entry.path
    except OSError:
        pass
    return fallback


def dedupe_library(
    cfg: Optional[ReelConfig] = None,
    dry_run: bool = False,
    quiet: bool = False,
    json_output: bool = False,
) -> Dict[str, Any]:
    """
    Safely remove duplicate hardlinks inside Shows/ and Movies/ sharing the exact same inode.
    Never modifies downloads_dir, keeps metadata-rich/older folders, and preserves unique subtitles.
    """
    c = _get_cfg(cfg)
    inode_groups: Dict[Tuple[int, int], List[str]] = {}

    for root_dir in (c.movies_dir, c.shows_dir):
        if not root_dir or not os.path.isdir(root_dir):
            continue
        for cur, _, files in os.walk(root_dir):
            for fname in sorted(files):
                if not is_video_file(fname):
                    continue
                fpath = os.path.join(cur, fname)
                try:
                    st = os.stat(fpath, follow_symlinks=False)
                except OSError:
                    continue
                inode_groups.setdefault((st.st_dev, st.st_ino), []).append(fpath)

    dup_groups = [(ino, sorted(paths)) for ino, paths in inode_groups.items() if len(paths) >= 2]
    removed_files: List[str] = []
    kept_files: List[str] = []
    pruned_dirs: List[str] = []
    real_roots = {os.path.realpath(r) for r in (c.movies_dir, c.shows_dir) if r}

    if not json_output and not quiet:
        mode_lbl = "[dry-run] " if dry_run else ""
        print(f"[+] {mode_lbl}Scanning {c.movies_dir} & {c.shows_dir} for duplicate hardlinks...")
        print(f"[+] Found {len(dup_groups)} duplicate inode group(s).")

    for _, paths in dup_groups:
        ranked = sorted(paths, key=_score_library_keeper, reverse=True)
        keeper = ranked[0]
        duplicates = ranked[1:]
        kept_files.append(keeper)
        keeper_dir = os.path.dirname(keeper)
        keeper_stem = os.path.splitext(os.path.basename(keeper))[0]

        if not json_output and not quiet:
            print(f"\n  [KEEP] {keeper}")

        for dup_path in duplicates:
            if not (os.path.exists(keeper) and os.path.exists(dup_path)):
                continue
            try:
                if not os.path.samefile(keeper, dup_path) or os.path.realpath(keeper) == os.path.realpath(dup_path):
                    continue
            except OSError:
                continue

            if not (
                (c.movies_dir and is_subpath(dup_path, c.movies_dir))
                or (c.shows_dir and is_subpath(dup_path, c.shows_dir))
            ):
                continue

            if dry_run:
                removed_files.append(dup_path)
                if not json_output and not quiet:
                    print(f"  [dry-run] REMOVE DUPLICATE: {dup_path}")
                continue

            dup_dir = os.path.dirname(dup_path)
            dup_stem = os.path.splitext(os.path.basename(dup_path))[0]
            try:
                os.unlink(dup_path)
                removed_files.append(dup_path)
                if not json_output and not quiet:
                    print(f"  [-] Removed duplicate hardlink: {dup_path}")
            except OSError as exc:
                if not json_output and not quiet:
                    print(f"  [!] Failed removing {dup_path}: {exc}")
                continue

            nosubs_marker = f"{dup_path}.nosubs"
            if os.path.isfile(nosubs_marker):
                try:
                    os.unlink(nosubs_marker)
                except OSError:
                    pass

            # Clean or preserve companion subtitles before pruning dup_dir
            try:
                keeper_subs = [
                    os.path.join(keeper_dir, f)
                    for f in os.listdir(keeper_dir)
                    if f.lower().endswith(_SUB_EXTS)
                ]
            except OSError:
                keeper_subs = []

            try:
                dup_entries = list(os.listdir(dup_dir))
            except OSError:
                dup_entries = []

            for entry_name in dup_entries:
                if not entry_name.lower().endswith(_SUB_EXTS):
                    continue
                if not entry_name.lower().startswith(dup_stem.lower()):
                    continue
                sub_path = os.path.join(dup_dir, entry_name)
                if not os.path.isfile(sub_path):
                    continue
                suffix = entry_name[len(dup_stem):]
                target_sub = os.path.join(keeper_dir, f"{keeper_stem}{suffix}")
                same_as_keeper = False
                for ks in keeper_subs:
                    try:
                        if os.path.samefile(sub_path, ks):
                            same_as_keeper = True
                            break
                    except OSError:
                        continue
                if same_as_keeper or os.path.exists(target_sub):
                    try:
                        os.unlink(sub_path)
                    except OSError:
                        pass
                else:
                    try:
                        shutil.move(sub_path, target_sub)
                        keeper_subs.append(target_sub)
                    except OSError:
                        pass

            # Prune strictly empty duplicate directories stopping before Movies/ & Shows/ roots
            cur = dup_dir
            while cur:
                real_cur = os.path.realpath(cur)
                if real_cur in real_roots:
                    break
                if not (
                    (c.movies_dir and is_subpath(cur, c.movies_dir))
                    or (c.shows_dir and is_subpath(cur, c.shows_dir))
                ):
                    break
                try:
                    if not os.listdir(cur):
                        os.rmdir(cur)
                        pruned_dirs.append(cur)
                        if not json_output and not quiet:
                            print(f"  [-] Pruned empty duplicate folder: {cur}")
                        cur = os.path.dirname(cur)
                    else:
                        break
                except OSError:
                    break

    if not dry_run and removed_files:
        jf_url = discover_jellyfin_url(c.jellyfin_url)
        trigger_jellyfin_refresh(jf_url, c.jellyfin_api_key, quiet=quiet or json_output)

    summary: Dict[str, Any] = {
        "dry_run": dry_run,
        "groups_found": len(dup_groups),
        "removed_files": removed_files,
        "pruned_dirs": pruned_dirs,
        "kept_files": kept_files,
    }
    if json_output:
        print(json.dumps(summary, indent=2))
    elif not quiet:
        prefix = "[dry-run] " if dry_run else ""
        print(
            f"\n[+] {prefix}Dedupe complete: {len(dup_groups)} group(s), "
            f"{len(removed_files)} duplicate file(s) {'to remove' if dry_run else 'removed'}, "
            f"{len(pruned_dirs)} folder(s) pruned."
        )
    return summary


def process_files(
    target: Optional[str] = None,
    cfg: Optional[ReelConfig] = None,
    dry_run: bool = False,
    copy_fallback: bool = False,
    verbose: bool = False,
    quiet: bool = False,
    json_output: bool = False,
) -> Dict[str, Any]:
    """Scan downloads (or target) and hardlink organized Shows/Movies into Jellyfin library."""
    c = _get_cfg(cfg)

    if quiet or json_output:
        verbose = False

    if not json_output and not quiet:
        print(f"[+] Ingest downloads directory: {c.downloads_dir}")
        print(f"[+] TV Shows directory:         {c.shows_dir}")
        print(f"[+] Movies directory:           {c.movies_dir}")
        print(f"[+] Cleanup mode:               {c.cleanup_mode}")
        if c.cleanup_mode == "move":
            print(f"[+] Archive directory:          {c.archive_dir}")
        print(f"[+] Download subtitles:         {c.download_subtitles} ({c.subtitle_languages})")

        if c.enable_subtitles and SUBLIMINAL_AVAILABLE:
            providers = get_active_providers(c.subtitle_providers, quiet=quiet)
            print(f"[+] Subtitle providers:         {', '.join(providers) if providers else 'None'}")
        elif not c.enable_subtitles:
            print("[+] Subtitle providers:         Disabled (fast mode)")
        else:
            print("[+] Subtitle providers:         Unavailable (subliminal not installed)")

        discovered_jf = discover_jellyfin_url(c.jellyfin_url)
        if discovered_jf:
            status_note = f"{discovered_jf} (API auto-refresh {'enabled' if c.jellyfin_api_key else 'idle - no API key set'})"
        else:
            status_note = "Not detected on localhost"
        print(f"[+] Jellyfin instance:          {status_note}")

        fs_ok, fs_msg = same_filesystem(c.downloads_dir, c.media_dir)
        if not fs_ok and fs_msg:
            print(f"[!] Warning: {fs_msg}")

    if target and os.path.isfile(target):
        walk_items = [(os.path.dirname(target), [], [os.path.basename(target)])]
    elif target and os.path.isdir(target):
        walk_items = os.walk(target)
    elif target:
        msg = f"Target path does not exist: {target}"
        if not json_output:
            print(f"[!] {msg}")
        return {"error": msg, "linked": 0, "relinked": 0, "existing": 0, "skipped": 0, "subtitles": 0}
    else:
        if not os.path.exists(c.downloads_dir):
            msg = f"Downloads directory does not exist: {c.downloads_dir}"
            if not json_output:
                print(msg)
            return {"error": msg, "linked": 0, "relinked": 0, "existing": 0, "skipped": 0, "subtitles": 0}
        walk_items = os.walk(c.downloads_dir)

    if not dry_run:
        os.makedirs(c.shows_dir, exist_ok=True)
        os.makedirs(c.movies_dir, exist_ok=True)

    library_inodes = _index_library_inodes(c.shows_dir, c.movies_dir)

    if c.enable_subtitles and not dry_run:
        sanitize_all_existing_subtitles(c, quiet=quiet or json_output)

    new_media_linked = 0
    relinked_count = 0
    existing_count = 0
    skipped_count = 0
    error_count = 0
    subtitle_pending: List[Dict[str, Any]] = []
    events: List[Dict[str, Any]] = []

    for root, _, files in walk_items:
        for file in sorted(files):
            lower_name = file.lower()
            if lower_name.endswith(INCOMPLETE_EXTENSIONS):
                continue
            if not is_video_file(file):
                continue

            source_path = os.path.join(root, file)

            try:
                st = os.stat(source_path)
            except OSError:
                continue

            if is_sample_or_extra(source_path, st.st_size):
                skipped_count += 1
                if verbose:
                    print(f"  [-] Skipping sample/extra file: {file}")
                continue

            if st.st_size < 1024 * 1024:
                skipped_count += 1
                if not quiet and not json_output:
                    print(f"  [!] Skipping incomplete/truncated file (<1MB): {file}")
                continue

            if time.time() - st.st_mtime < 10:
                skipped_count += 1
                if not quiet and not json_output:
                    print(f"  [~] Skipping active download (modified <10s ago): {file}")
                continue

            info = guessit(file)
            if "title" not in info or (
                "season" not in info and "episode" not in info and info.get("type") != "movie"
            ):
                if c.downloads_dir and is_subpath(source_path, c.downloads_dir):
                    rel_path = os.path.relpath(source_path, c.downloads_dir)
                else:
                    rel_path = os.path.join(os.path.basename(root), file)
                rel_info = guessit(rel_path)
                if "title" in rel_info:
                    info = rel_info

            is_episode = "title" in info and "episode" in info and (
                "season" in info or info.get("type") == "episode"
            )
            is_movie = "title" in info and info.get("type") == "movie" and not is_episode

            if is_episode:
                show_name = sanitize_filename(smart_title(str(info["title"])))
                s_num = _coerce_season_number(info.get("season"))
                if s_num is None:
                    s_num = 1
                ep_nums = _coerce_episode_numbers(info.get("episode"))
                if not show_name or not ep_nums:
                    skipped_count += 1
                    if not quiet and not json_output:
                        print(f"Skipped (malformed episode metadata): {file}")
                    continue

                e_first = ep_nums[0]
                e_last = ep_nums[-1]
                ep_tag = (
                    f"S{s_num:02d}E{e_first:02d}-E{e_last:02d}"
                    if len(ep_nums) > 1
                    else f"S{s_num:02d}E{e_first:02d}"
                )
                year = info.get("year")
                season_folder = f"Season {s_num:02d}"
                ext = os.path.splitext(file)[1].lower()
                src_ino = (st.st_dev, st.st_ino)
                action = "none"

                if src_ino in library_inodes and os.path.exists(library_inodes[src_ino]):
                    dest_path = library_inodes[src_ino]
                    dest_dir = os.path.dirname(dest_path)
                    clean_stem = os.path.splitext(os.path.basename(dest_path))[0]
                    action = "existing"
                    existing_count += 1
                    if verbose:
                        print(f"Existing Show (inode match): {os.path.basename(dest_path)}")
                    if c.cleanup_mode in ("delete", "move"):
                        cleanup_source(source_path, cfg=c, dry_run=dry_run)
                else:
                    existing_show = find_subfolder_ci(c.shows_dir, show_name)
                    if existing_show:
                        show_root = existing_show
                        show_name = os.path.basename(existing_show)
                    else:
                        show_root = os.path.join(c.shows_dir, show_name)

                    clean_stem = f"{show_name} - {ep_tag}"
                    clean_name = f"{clean_stem}{ext}"
                    existing_season = find_subfolder_ci(show_root, season_folder)
                    dest_dir = existing_season or os.path.join(show_root, season_folder)
                    existing_vid = _find_existing_video_ci(dest_dir, clean_stem, ext)
                    dest_path = existing_vid or os.path.join(dest_dir, clean_name)

                    if not os.path.exists(dest_path):
                        if dry_run:
                            action = "would_link"
                            new_media_linked += 1
                            if not quiet and not json_output:
                                print(f"[dry-run] Would link Show: {clean_name}")
                        else:
                            os.makedirs(dest_dir, exist_ok=True)
                            ok, detail = _link_or_copy(source_path, dest_path, copy_fallback=copy_fallback)
                            if ok:
                                action = detail
                                new_media_linked += 1
                                library_inodes[src_ino] = dest_path
                                if not quiet and not json_output:
                                    print(f"Linked Show: {clean_name}")
                                cleanup_source(source_path, cfg=c, dry_run=dry_run)
                            else:
                                error_count += 1
                                if not quiet and not json_output:
                                    print(f"Error linking {file}: {detail}")
                                continue
                    else:
                        try:
                            if os.path.samefile(source_path, dest_path):
                                action = "existing"
                                existing_count += 1
                                library_inodes[src_ino] = dest_path
                                if verbose:
                                    print(f"Existing Show: {os.path.basename(dest_path)}")
                                if c.cleanup_mode in ("delete", "move"):
                                    cleanup_source(source_path, cfg=c, dry_run=dry_run)
                            else:
                                existing_size = os.path.getsize(dest_path)
                                if st.st_size > existing_size:
                                    upgrade_dest = os.path.join(dest_dir, clean_name)
                                    if dry_run:
                                        action = "would_relink"
                                        new_media_linked += 1
                                        relinked_count += 1
                                        if not quiet and not json_output:
                                            print(f"[dry-run] Would upgrade Show: {clean_name}")
                                    else:
                                        os.remove(dest_path)
                                        ok, detail = _link_or_copy(source_path, upgrade_dest, copy_fallback=copy_fallback)
                                        if ok:
                                            dest_path = upgrade_dest
                                            action = f"re{detail}"
                                            new_media_linked += 1
                                            relinked_count += 1
                                            library_inodes[src_ino] = dest_path
                                            if not quiet and not json_output:
                                                print(f"Re-linked Show (larger upgrade): {clean_name}")
                                            cleanup_source(source_path, cfg=c, dry_run=dry_run)
                                        else:
                                            error_count += 1
                                            if not quiet and not json_output:
                                                print(f"Error re-linking {file}: {detail}")
                                            continue
                                else:
                                    action = "collision_kept_existing"
                                    existing_count += 1
                                    if not quiet and not json_output:
                                        print(
                                            f"  [!] Skipping {file}: destination {os.path.basename(dest_path)} already exists "
                                            f"with larger or equal size ({existing_size} >= {st.st_size} bytes)"
                                        )
                        except OSError:
                            existing_count += 1

                inc_sub = find_accompanying_subtitles(root, file, s_num=s_num, e_num=e_first)
                if inc_sub:
                    _link_accompanying_subtitle(inc_sub, dest_dir, clean_stem, c, dry_run, quiet or json_output)

                subtitle_pending.append(
                    {
                        "dest_path": dest_path,
                        "media_type": "episode",
                        "info": info,
                        "show_name": show_name,
                        "s_num": s_num,
                        "e_num": e_first,
                        "year": year,
                        "original_filename": file,
                    }
                )
                events.append({"type": "episode", "source": source_path, "dest": dest_path, "action": action})

            elif is_movie:
                movie_name = sanitize_filename(smart_title(str(info["title"])))
                year = info.get("year", "")
                if not movie_name:
                    skipped_count += 1
                    continue
                folder_name = f"{movie_name} ({year})" if year else movie_name
                ext = os.path.splitext(file)[1].lower()
                src_ino = (st.st_dev, st.st_ino)
                action = "none"

                if src_ino in library_inodes and os.path.exists(library_inodes[src_ino]):
                    dest_path = library_inodes[src_ino]
                    dest_dir = os.path.dirname(dest_path)
                    folder_name = os.path.splitext(os.path.basename(dest_path))[0]
                    action = "existing"
                    existing_count += 1
                    if verbose:
                        print(f"Existing Movie (inode match): {os.path.basename(dest_path)}")
                    if c.cleanup_mode in ("delete", "move"):
                        cleanup_source(source_path, cfg=c, dry_run=dry_run)
                else:
                    existing_movie = find_subfolder_ci(c.movies_dir, folder_name)
                    if existing_movie:
                        dest_dir = existing_movie
                        folder_name = os.path.basename(existing_movie)
                    else:
                        dest_dir = os.path.join(c.movies_dir, folder_name)

                    clean_name = f"{folder_name}{ext}"
                    existing_vid = _find_existing_video_ci(dest_dir, folder_name, ext)
                    dest_path = existing_vid or os.path.join(dest_dir, clean_name)

                    if not os.path.exists(dest_path):
                        if dry_run:
                            action = "would_link"
                            new_media_linked += 1
                            if not quiet and not json_output:
                                print(f"[dry-run] Would link Movie: {clean_name}")
                        else:
                            os.makedirs(dest_dir, exist_ok=True)
                            ok, detail = _link_or_copy(source_path, dest_path, copy_fallback=copy_fallback)
                            if ok:
                                action = detail
                                new_media_linked += 1
                                library_inodes[src_ino] = dest_path
                                if not quiet and not json_output:
                                    print(f"Linked Movie: {clean_name}")
                                cleanup_source(source_path, cfg=c, dry_run=dry_run)
                            else:
                                error_count += 1
                                if not quiet and not json_output:
                                    print(f"Error linking {file}: {detail}")
                                continue
                    else:
                        try:
                            if os.path.samefile(source_path, dest_path):
                                action = "existing"
                                existing_count += 1
                                library_inodes[src_ino] = dest_path
                                if verbose:
                                    print(f"Existing Movie: {os.path.basename(dest_path)}")
                                if c.cleanup_mode in ("delete", "move"):
                                    cleanup_source(source_path, cfg=c, dry_run=dry_run)
                            else:
                                existing_size = os.path.getsize(dest_path)
                                if st.st_size > existing_size:
                                    upgrade_dest = os.path.join(dest_dir, clean_name)
                                    if dry_run:
                                        action = "would_relink"
                                        new_media_linked += 1
                                        relinked_count += 1
                                        if not quiet and not json_output:
                                            print(f"[dry-run] Would upgrade Movie: {clean_name}")
                                    else:
                                        os.remove(dest_path)
                                        ok, detail = _link_or_copy(source_path, upgrade_dest, copy_fallback=copy_fallback)
                                        if ok:
                                            dest_path = upgrade_dest
                                            action = f"re{detail}"
                                            new_media_linked += 1
                                            relinked_count += 1
                                            library_inodes[src_ino] = dest_path
                                            if not quiet and not json_output:
                                                print(f"Re-linked Movie (larger upgrade): {clean_name}")
                                            cleanup_source(source_path, cfg=c, dry_run=dry_run)
                                        else:
                                            error_count += 1
                                            if not quiet and not json_output:
                                                print(f"Error re-linking {file}: {detail}")
                                            continue
                                else:
                                    action = "collision_kept_existing"
                                    existing_count += 1
                                    if not quiet and not json_output:
                                        print(
                                            f"  [!] Skipping {file}: destination {os.path.basename(dest_path)} already exists "
                                            f"with larger or equal size ({existing_size} >= {st.st_size} bytes)"
                                        )
                        except OSError:
                            existing_count += 1

                inc_sub = find_accompanying_subtitles(root, file)
                if inc_sub:
                    _link_accompanying_subtitle(inc_sub, dest_dir, folder_name, c, dry_run, quiet or json_output)

                subtitle_pending.append(
                    {
                        "dest_path": dest_path,
                        "media_type": "movie",
                        "info": info,
                        "movie_name": movie_name,
                        "year": year,
                        "original_filename": file,
                    }
                )
                events.append({"type": "movie", "source": source_path, "dest": dest_path, "action": action})

            else:
                skipped_count += 1
                if not quiet and not json_output:
                    print(f"Skipped (unrecognized format): {file}")

    new_subs_downloaded = batch_fetch_subtitles(
        subtitle_pending,
        cfg=c,
        dry_run=dry_run,
        quiet=quiet or json_output,
    )

    prune_downloads_directory(cfg=c, dry_run=dry_run)

    if not dry_run and (new_media_linked > 0 or new_subs_downloaded > 0):
        if not json_output and not quiet:
            print(
                f"\n[+] Sort summary: {new_media_linked} new media linked, "
                f"{new_subs_downloaded} new subtitles downloaded."
            )
        jf_url = discover_jellyfin_url(c.jellyfin_url)
        trigger_jellyfin_refresh(jf_url, c.jellyfin_api_key, quiet=quiet or json_output)
    elif not json_output and not quiet:
        prefix = "[dry-run] " if dry_run else ""
        print(
            f"\n[+] {prefix}Sort summary: {new_media_linked} linked/planned, "
            f"{existing_count} existing, {skipped_count} skipped, {new_subs_downloaded} subtitles."
        )

    summary = {
        "dry_run": dry_run,
        "linked": new_media_linked,
        "relinked": relinked_count,
        "existing": existing_count,
        "skipped": skipped_count,
        "errors": error_count,
        "subtitles": new_subs_downloaded,
        "events": events,
    }
    if json_output:
        print(json.dumps(summary, indent=2))
    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Jellyfin Reel Sort — Media Sorter, Hardlinker & Subtitle Fetcher"
    )
    parser.add_argument("target", nargs="?", help="Optional file or directory to process")
    parser.add_argument("extra", nargs="*", help="Legacy positional arguments for --pre-sync")
    parser.add_argument("--pre-sync", action="store_true", help="Check remote vs library duplicates")
    parser.add_argument(
        "--dedupe",
        action="store_true",
        help="Safely remove duplicate library hardlinks (same inode), preserving original metadata folders",
    )
    parser.add_argument("--exclude-file", help="Path to write rclone exclude list (--pre-sync)")
    parser.add_argument("--remote", help="Override rclone remote name")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying disk")
    parser.add_argument("--no-subs", "--fast", action="store_true", help="Disable online subtitle downloads")
    parser.add_argument("--with-subs", "--subs", action="store_true", help="Force enable online subtitles")
    parser.add_argument("--copy-fallback", action="store_true", help="Copy files if hardlinks fail with EXDEV")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show existing/skipped details")
    parser.add_argument("-q", "--quiet", action="store_true", help="Minimal output")
    parser.add_argument("--json", action="store_true", help="Output summary as JSON")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    overrides: Dict[str, Any] = {}
    if args.no_subs:
        overrides["ENABLE_SUBTITLES"] = "0"
    elif args.with_subs:
        overrides["ENABLE_SUBTITLES"] = "1"
    if args.remote:
        overrides["REMOTE_NAME"] = args.remote

    cfg = load_config(cli_overrides=overrides, script_dir=SCRIPT_DIR)

    if args.pre_sync:
        ex_file = args.exclude_file or args.target
        rem_name = args.remote or (args.extra[0] if args.extra else None)
        pre_sync_check(exclude_file=ex_file, remote_name=rem_name, cfg=cfg, dry_run=args.dry_run)
        return 0

    if args.dedupe:
        dedupe_library(cfg=cfg, dry_run=args.dry_run, quiet=args.quiet, json_output=args.json)
        return 0

    res = process_files(
        target=args.target,
        cfg=cfg,
        dry_run=args.dry_run,
        copy_fallback=args.copy_fallback,
        verbose=args.verbose,
        quiet=args.quiet,
        json_output=args.json,
    )
    return 1 if res.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
