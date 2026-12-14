"""Comprehensive tests for sorter.py sorting, hardlinking, subtitles, and pre-sync."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import unittest

from lib.config import load_config, sanitize_filename, smart_title
import sorter


def _make_video(path: str, size: int = 2 * 1024 * 1024, age_sec: float = 120.0) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)
    ts = time.time() - age_sec
    os.utime(path, (ts, ts))
    return path


class TestSorter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="jrs_sorter_")
        self.dl = os.path.join(self.tmp, "downloads")
        self.media = os.path.join(self.tmp, "media")
        self.shows = os.path.join(self.media, "Shows")
        self.movies = os.path.join(self.media, "Movies")
        self.archive = os.path.join(self.tmp, "processed")
        os.makedirs(self.dl, exist_ok=True)
        os.makedirs(self.shows, exist_ok=True)
        os.makedirs(self.movies, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cfg(self, **extra):
        overrides = {
            "DOWNLOADS_DIR": self.dl,
            "MEDIA_DIR": self.media,
            "SHOWS_DIR": self.shows,
            "MOVIES_DIR": self.movies,
            "ARCHIVE_DIR": self.archive,
            "ENABLE_SUBTITLES": "0",
            "CLEANUP_MODE": "none",
            "JELLYFIN_URL": "http://127.0.0.1:1",
            "JELLYFIN_API_KEY": "",
        }
        overrides.update(extra)
        return load_config(cli_overrides=overrides, auto_discover=False)

    def test_smart_title_and_sanitize(self) -> None:
        self.assertEqual(smart_title("bob's burgers"), "Bob's Burgers")
        self.assertEqual(smart_title("it's always sunny in philadelphia"), "It's Always Sunny in Philadelphia")
        self.assertEqual(smart_title("fbi international"), "FBI International")
        self.assertEqual(smart_title("agents of s.h.i.e.l.d."), "Agents of S.H.I.E.L.D.")
        self.assertEqual(sanitize_filename("Mission: Impossible"), "Mission - Impossible")
        self.assertEqual(sanitize_filename("Face/Off"), "Face Off")

    def test_tv_movie_multi_ep_and_extensions(self) -> None:
        ep1 = _make_video(os.path.join(self.dl, "Bob's.Burgers.S04E02.1080p.WEB-DL.MKV"))
        ep_multi = _make_video(os.path.join(self.dl, "Breaking.Bad.S01E01E02.720p.m4v"))
        ep_folder = _make_video(os.path.join(self.dl, "Severance.2022", "S01E03.mov"))
        mov = _make_video(os.path.join(self.dl, "The.Matrix.1999.2160p.mkv"))

        res = sorter.process_files(cfg=self._cfg(), quiet=True)
        self.assertEqual(res["linked"], 4)

        dest_bobs = os.path.join(self.shows, "Bob's Burgers", "Season 04", "Bob's Burgers - S04E02.mkv")
        dest_multi = os.path.join(self.shows, "Breaking Bad", "Season 01", "Breaking Bad - S01E01-E02.m4v")
        dest_sev = os.path.join(self.shows, "Severance", "Season 01", "Severance - S01E03.mov")
        dest_mov = os.path.join(self.movies, "The Matrix (1999)", "The Matrix (1999).mkv")

        self.assertTrue(os.path.samefile(ep1, dest_bobs))
        self.assertTrue(os.path.samefile(ep_multi, dest_multi))
        self.assertTrue(os.path.samefile(ep_folder, dest_sev))
        self.assertTrue(os.path.samefile(mov, dest_mov))

    def test_samples_and_trailers_skipped(self) -> None:
        _make_video(os.path.join(self.dl, "Movie.2024.1080p", "Sample", "sample.mkv"))
        _make_video(os.path.join(self.dl, "Movie.2024.1080p", "movie-trailer.mp4"))
        _make_video(os.path.join(self.dl, "Movie.2024.1080p", "Movie.2024.1080p.mkv"), size=5 * 1024 * 1024)

        res = sorter.process_files(cfg=self._cfg(), quiet=True)
        self.assertEqual(res["linked"], 1)
        dest_mov = os.path.join(self.movies, "Movie (2024)", "Movie (2024).mkv")
        self.assertEqual(os.path.getsize(dest_mov), 5 * 1024 * 1024)

    def test_collision_protection_keeps_larger_existing(self) -> None:
        big_dest = _make_video(
            os.path.join(self.movies, "Inception (2010)", "Inception (2010).mkv"),
            size=8 * 1024 * 1024,
        )
        small_src = _make_video(
            os.path.join(self.dl, "Inception.2010.720p.mkv"),
            size=2 * 1024 * 1024,
        )

        sorter.process_files(cfg=self._cfg(), quiet=True)
        self.assertFalse(os.path.samefile(small_src, big_dest))
        self.assertEqual(os.path.getsize(big_dest), 8 * 1024 * 1024)

        # Now provide a larger upgrade file -> should replace
        upgrade_src = _make_video(
            os.path.join(self.dl, "Inception.2010.2160p.mkv"),
            size=12 * 1024 * 1024,
        )
        sorter.process_files(cfg=self._cfg(), quiet=True)
        self.assertTrue(os.path.samefile(upgrade_src, big_dest))
        self.assertEqual(os.path.getsize(big_dest), 12 * 1024 * 1024)

    def test_copy_on_write_srt_sanitization_and_vtt_preserved(self) -> None:
        _make_video(os.path.join(self.dl, "Arrival.2016", "Arrival.2016.1080p.mkv"))
        raw_srt = os.path.join(self.dl, "Arrival.2016", "Arrival.2016.1080p.srt")
        bom_bytes = b"\xef\xbb\xbf1\n00:00:01,000 --> 00:00:02,000\nHello\n"
        with open(raw_srt, "wb") as f:
            f.write(bom_bytes)

        _make_video(os.path.join(self.dl, "Show.S01E01", "Show.S01E01.mkv"))
        raw_vtt = os.path.join(self.dl, "Show.S01E01", "Show.S01E01.eng.vtt")
        with open(raw_vtt, "w", encoding="utf-8") as f:
            f.write("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHi\n")

        sorter.process_files(cfg=self._cfg(), quiet=True)

        dest_srt = os.path.join(self.movies, "Arrival (2016)", "Arrival (2016).en.srt")
        dest_vtt = os.path.join(self.shows, "Show", "Season 01", "Show - S01E01.en.vtt")
        self.assertTrue(os.path.isfile(dest_srt))
        self.assertTrue(os.path.isfile(dest_vtt))

        # Library SRT has BOM stripped & CRLF normalized
        with open(dest_srt, "rb") as f:
            lib_data = f.read()
        self.assertFalse(lib_data.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", lib_data)

        # Original download SRT MUST retain exact original bytes (copy-on-write preserved!)
        with open(raw_srt, "rb") as f:
            orig_data = f.read()
        self.assertEqual(orig_data, bom_bytes)

    def test_pre_sync_movie_year_disambiguation(self) -> None:
        _make_video(os.path.join(self.movies, "Dune (1984)", "Dune (1984).mkv"))
        shows_idx, movies_idx = sorter.build_library_index(self._cfg())

        self.assertIsNotNone(sorter.find_existing_library_match("Dune.1984.1080p.mkv", shows_idx, movies_idx))
        self.assertIsNone(sorter.find_existing_library_match("Dune.2021.1080p.mkv", shows_idx, movies_idx))

    def test_cleanup_move_collision_and_delete_clutter_and_dry_run(self) -> None:
        # Dry run leaves everything untouched
        src_dry = _make_video(os.path.join(self.dl, "Alien.1979.mkv"))
        res_dry = sorter.process_files(cfg=self._cfg(CLEANUP_MODE="delete"), dry_run=True, quiet=True)
        self.assertEqual(res_dry["linked"], 1)
        self.assertTrue(os.path.exists(src_dry))
        self.assertFalse(os.path.exists(os.path.join(self.movies, "Alien (1979)")))

        # Move collision handling
        os.makedirs(self.archive, exist_ok=True)
        with open(os.path.join(self.archive, "Alien.1979.mkv"), "wb") as f:
            f.write(b"existing")
        sorter.process_files(cfg=self._cfg(CLEANUP_MODE="move"), quiet=True)
        self.assertFalse(os.path.exists(src_dry))
        self.assertTrue(os.path.isfile(os.path.join(self.archive, "Alien.1979 (1).mkv")))

        # Delete mode prunes release folder clutter
        rel_dir = os.path.join(self.dl, "Blade.Runner.1982")
        _make_video(os.path.join(rel_dir, "Blade.Runner.1982.mkv"))
        with open(os.path.join(rel_dir, "release.nfo"), "w", encoding="utf-8") as f:
            f.write("info")
        sorter.process_files(cfg=self._cfg(CLEANUP_MODE="delete"), quiet=True)
        self.assertFalse(os.path.exists(rel_dir))
        self.assertTrue(os.path.isfile(os.path.join(self.movies, "Blade Runner (1982)", "Blade Runner (1982).mkv")))

    def test_no_duplicate_on_existing_inode_or_case_variant_folders(self) -> None:
        dl_mov = _make_video(os.path.join(self.dl, "V.for.Vendetta.2005.2160p.mkv"))
        legacy_mov_dir = os.path.join(self.movies, "V For Vendetta (2005)")
        os.makedirs(legacy_mov_dir, exist_ok=True)
        legacy_mov = os.path.join(legacy_mov_dir, "V For Vendetta (2005).mkv")
        os.link(dl_mov, legacy_mov)
        with open(os.path.join(legacy_mov_dir, "movie.nfo"), "w", encoding="utf-8") as f:
            f.write("<movie><title>V for Vendetta</title></movie>")

        res_mov = sorter.process_files(cfg=self._cfg(), quiet=True)
        self.assertEqual(res_mov["linked"], 0)
        self.assertEqual(res_mov["existing"], 1)
        self.assertEqual(os.listdir(self.movies), ["V For Vendetta (2005)"])

        # Legacy-cased show folder should also reuse existing casing for brand-new episodes
        legacy_season = os.path.join(self.shows, "Game Of Thrones", "Season 01")
        _make_video(os.path.join(legacy_season, "Game Of Thrones - S01E01.mkv"))
        _make_video(os.path.join(self.dl, "Game.of.Thrones.S01E02.1080p.mkv"))

        res_ep = sorter.process_files(cfg=self._cfg(), quiet=True)
        self.assertEqual(res_ep["linked"], 1)
        self.assertEqual(os.listdir(self.shows), ["Game Of Thrones"])
        self.assertTrue(os.path.isfile(os.path.join(legacy_season, "Game Of Thrones - S01E02.mkv")))

    def test_dedupe_library_keeps_metadata_folder_and_preserves_downloads(self) -> None:
        from tui.delete_tui import scan_library

        dl_mov = _make_video(os.path.join(self.dl, "Manchester.by.the.Sea.2016.mkv"))
        keep_dir = os.path.join(self.movies, "Manchester By The Sea (2016)")
        dup_dir = os.path.join(self.movies, "Manchester by the Sea (2016)")
        os.makedirs(keep_dir, exist_ok=True)
        os.makedirs(dup_dir, exist_ok=True)

        keep_mov = os.path.join(keep_dir, "Manchester By The Sea (2016).mkv")
        dup_mov = os.path.join(dup_dir, "Manchester by the Sea (2016).mkv")
        os.link(dl_mov, keep_mov)
        os.link(dl_mov, dup_mov)
        nfo_txt = "<movie><title>Manchester by the Sea</title></movie>"
        with open(os.path.join(keep_dir, "movie.nfo"), "w", encoding="utf-8") as f:
            f.write(nfo_txt)
        with open(os.path.join(keep_dir, "folder.jpg"), "wb") as f:
            f.write(b"jpg")

        # scan_library header totals count unique video inodes once (+ metadata files)
        cat = scan_library(self.shows, self.movies, self.dl)
        self.assertEqual(len(cat.movies), 2)
        self.assertEqual(cat.total_movies_size, (2 * 1024 * 1024) + len(nfo_txt.encode("utf-8")) + 3)

        dry_res = sorter.dedupe_library(cfg=self._cfg(), dry_run=True, quiet=True)
        self.assertEqual(dry_res["groups_found"], 1)
        self.assertEqual(len(dry_res["removed_files"]), 1)
        self.assertEqual(dry_res["removed_files"][0], dup_mov)
        self.assertTrue(os.path.exists(keep_mov))
        self.assertTrue(os.path.exists(dup_mov))

        real_res = sorter.dedupe_library(cfg=self._cfg(), dry_run=False, quiet=True)
        self.assertEqual(real_res["groups_found"], 1)
        self.assertEqual(real_res["removed_files"], [dup_mov])
        self.assertTrue(os.path.isfile(keep_mov))
        self.assertTrue(os.path.isfile(os.path.join(keep_dir, "movie.nfo")))
        self.assertTrue(os.path.isfile(os.path.join(keep_dir, "folder.jpg")))
        self.assertFalse(os.path.exists(dup_dir))
        self.assertTrue(os.path.isfile(dl_mov))
        self.assertTrue(os.path.samefile(dl_mov, keep_mov))


if __name__ == "__main__":
    unittest.main()
