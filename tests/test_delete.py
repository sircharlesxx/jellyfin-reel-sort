"""Tests for delete.sh Magic Janitor backend: inode matching, safety, and space math."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest

from tui.delete_tui import (
    MediaItem,
    RemoteMatch,
    build_deletion_plan,
    build_remote_delete_cmd,
    compute_scoped_reclaimable_bytes,
    execute_deletion_plan,
    is_safe_name_match,
    scan_library,
)


def _write_sized(path: str, size: int) -> str:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)
    return path


class TestDeleteJanitor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="jrs_del_")
        self.dl = os.path.join(self.tmp, "downloads")
        self.shows = os.path.join(self.tmp, "media", "Shows")
        self.movies = os.path.join(self.tmp, "media", "Movies")
        os.makedirs(self.dl, exist_ok=True)
        os.makedirs(self.shows, exist_ok=True)
        os.makedirs(self.movies, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_exact_inode_match_cryptic_filename(self) -> None:
        dl_file = _write_sized(os.path.join(self.dl, "rel_grp", "tt0133093.x265.mkv"), 5_000_000)
        with open(os.path.join(self.dl, "rel_grp", "readme.nfo"), "w", encoding="utf-8") as f:
            f.write("nfo")
        mov_dir = os.path.join(self.movies, "The Matrix (1999)")
        os.makedirs(mov_dir, exist_ok=True)
        mov_file = os.path.join(mov_dir, "The Matrix (1999).mkv")
        os.link(dl_file, mov_file)

        cat = scan_library(self.shows, self.movies, self.dl)
        self.assertEqual(len(cat.movies), 1)
        self.assertEqual(cat.movies[0].linked_downloads, [dl_file])

        plan = build_deletion_plan(
            [cat.movies[0]],
            self.shows,
            self.movies,
            self.dl,
        )
        self.assertEqual(len(plan.download_matches), 1)
        self.assertEqual(plan.download_matches[0].path, dl_file)
        self.assertEqual(plan.download_matches[0].match_kind, "inode")
        self.assertEqual(plan.release_folder_cleanups, [os.path.join(self.dl, "rel_grp")])
        # 5,000,000 video + 3 byte readme.nfo inside rel_grp cleanup
        self.assertEqual(plan.reclaimable_bytes, 5_000_003)

    def test_short_title_safety_no_false_matches(self) -> None:
        self.assertFalse(is_safe_name_match("It (2017)", "Gravity.2013.1080p.mkv"))
        self.assertFalse(is_safe_name_match("It (2017)", "Split.2016.1080p.mkv"))
        self.assertFalse(is_safe_name_match("Up (2009)", "Pickup.2020.mkv"))
        self.assertTrue(is_safe_name_match("It (2017)", "It.2017.1080p.BluRay.mkv"))
        self.assertFalse(is_safe_name_match("It (2017)", "It.1990.1080p.mkv"))

    def test_true_space_reclaimed_math_with_external_hardlinks(self) -> None:
        dl_file = _write_sized(os.path.join(self.dl, "Movie.2024.mkv"), 10_000_000)
        mov_dir = os.path.join(self.movies, "Movie (2024)")
        os.makedirs(mov_dir, exist_ok=True)
        mov_file = os.path.join(mov_dir, "Movie (2024).mkv")
        os.link(dl_file, mov_file)

        # Extra 3rd link outside managed directories
        extra_dir = os.path.join(self.tmp, "backup")
        os.makedirs(extra_dir, exist_ok=True)
        extra_link = os.path.join(extra_dir, "Movie_backup.mkv")
        os.link(dl_file, extra_link)

        cat = scan_library(self.shows, self.movies, self.dl)
        plan = build_deletion_plan([cat.movies[0]], self.shows, self.movies, self.dl)

        # Deleting library only -> 0 freed
        lib_only_bytes, lib_warn = compute_scoped_reclaimable_bytes(plan, delete_library=True, delete_downloads=False)
        self.assertEqual(lib_only_bytes, 0)
        self.assertTrue(lib_warn)

        # Deleting library + download -> still 0 freed because 3rd backup link exists!
        both_bytes, both_warn = compute_scoped_reclaimable_bytes(plan, delete_library=True, delete_downloads=True)
        self.assertEqual(both_bytes, 0)
        self.assertTrue(both_warn)

        # Remove external link -> now deleting library + download frees 10_000_000
        os.remove(extra_link)
        freed_bytes, warn2 = compute_scoped_reclaimable_bytes(plan, delete_library=True, delete_downloads=True)
        self.assertEqual(freed_bytes, 10_000_000)
        self.assertEqual(warn2, [])

    def test_show_season_episode_drill_down_and_orphan_scanner(self) -> None:
        dl_s1e1 = _write_sized(os.path.join(self.dl, "TestShow", "S01E01.mkv"), 3_000_000)
        dl_s1e2 = _write_sized(os.path.join(self.dl, "TestShow", "S01E02.mkv"), 4_000_000)
        orphan = _write_sized(os.path.join(self.dl, "Orphan.Movie.2023.mkv"), 9_000_000)

        s1_dir = os.path.join(self.shows, "Test Show", "Season 01")
        os.makedirs(s1_dir, exist_ok=True)
        ep1 = os.path.join(s1_dir, "Test Show - S01E01.mkv")
        ep2 = os.path.join(s1_dir, "Test Show - S01E02.mkv")
        os.link(dl_s1e1, ep1)
        os.link(dl_s1e2, ep2)

        cat = scan_library(self.shows, self.movies, self.dl)
        self.assertEqual(len(cat.shows), 1)
        self.assertEqual(len(cat.shows[0].seasons), 1)
        self.assertEqual(len(cat.shows[0].seasons[0].episodes), 2)
        self.assertEqual([o.path for o in cat.orphans], [orphan])

        # Delete ONLY episode 1; folder TestShow must remain because S01E02 is still inside!
        ep1_obj = cat.shows[0].seasons[0].episodes[0]
        ep1_item = MediaItem(
            id=ep1_obj.id,
            title=ep1_obj.title,
            media_type="episode",
            path=ep1_obj.path,
            size=ep1_obj.size,
            file_count=1,
            mtime=ep1_obj.mtime,
            linked_downloads=ep1_obj.linked_downloads,
        )
        plan = build_deletion_plan([ep1_item], self.shows, self.movies, self.dl)
        self.assertEqual(plan.release_folder_cleanups, [])
        res = execute_deletion_plan(
            plan,
            self.shows,
            self.movies,
            self.dl,
            delete_library=True,
            delete_downloads=True,
            refresh_jf=False,
        )
        self.assertEqual(res.freed_bytes, 3_000_000)
        self.assertFalse(os.path.exists(ep1))
        self.assertFalse(os.path.exists(dl_s1e1))
        self.assertTrue(os.path.exists(ep2))
        self.assertTrue(os.path.exists(dl_s1e2))

    def test_dry_run_and_path_traversal_guard(self) -> None:
        dl_file = _write_sized(os.path.join(self.dl, "Safe.2024.mkv"), 2_000_000)
        mov_dir = os.path.join(self.movies, "Safe (2024)")
        os.makedirs(mov_dir, exist_ok=True)
        mov_file = os.path.join(mov_dir, "Safe (2024).mkv")
        os.link(dl_file, mov_file)

        cat = scan_library(self.shows, self.movies, self.dl)
        plan = build_deletion_plan([cat.movies[0]], self.shows, self.movies, self.dl)
        dry_res = execute_deletion_plan(
            plan, self.shows, self.movies, self.dl, dry_run=True, refresh_jf=False
        )
        self.assertEqual(dry_res.freed_bytes, 2_000_000)
        self.assertTrue(os.path.exists(mov_file))
        self.assertTrue(os.path.exists(dl_file))

        # Safety guard refuses deleting root / downloads_dir / outside paths
        outside = _write_sized(os.path.join(self.tmp, "precious.mkv"), 1_000_000)
        bad_item = MediaItem(
            id="bad",
            title="Bad",
            media_type="movie",
            path=outside,
            size=1_000_000,
            file_count=1,
            mtime=0.0,
        )
        bad_plan = build_deletion_plan([bad_item], self.shows, self.movies, self.dl)
        bad_res = execute_deletion_plan(bad_plan, self.shows, self.movies, self.dl, refresh_jf=False)
        self.assertTrue(os.path.exists(outside))
        self.assertTrue(any("Safety block" in e for e in bad_res.errors))

    def test_remote_delete_commands(self) -> None:
        self.assertEqual(
            build_remote_delete_cmd("put.io", RemoteMatch("putflix/Movie (2024)", 100, True)),
            ["rclone", "purge", "put.io:/putflix/Movie (2024)"],
        )
        self.assertEqual(
            build_remote_delete_cmd("put.io", RemoteMatch("Movie.2024.mkv", 100, False)),
            ["rclone", "deletefile", "put.io:/Movie.2024.mkv"],
        )
        with self.assertRaises(ValueError):
            build_remote_delete_cmd("put.io", RemoteMatch("/", 0, True))
        with self.assertRaises(ValueError):
            build_remote_delete_cmd("put.io", RemoteMatch("", 0, False))

        # Verify remote deletion via mock runner
        plan = build_deletion_plan(
            [MediaItem(id="m1", title="Matrix (1999)", media_type="movie", path=os.path.join(self.movies, "Matrix (1999)"), size=100, file_count=1, mtime=0)],
            self.shows,
            self.movies,
            self.dl,
            remote_name="put.io",
            remote_entries=[RemoteMatch("Matrix.1999.mkv", 100, False)],
        )
        seen_cmds = []

        def fake_runner(cmd):
            seen_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        res = execute_deletion_plan(
            plan,
            self.shows,
            self.movies,
            self.dl,
            remote_name="put.io",
            delete_library=False,
            delete_downloads=False,
            delete_remote=True,
            refresh_jf=False,
            runner=fake_runner,
        )
        self.assertEqual(seen_cmds, [["rclone", "deletefile", "put.io:/Matrix.1999.mkv"]])
        self.assertEqual(res.deleted_remote, ["Matrix.1999.mkv"])

    def test_duplicate_library_hardlink_protects_downloads_by_default(self) -> None:
        dl_file = _write_sized(os.path.join(self.dl, "V.for.Vendetta.2005.mkv"), 5_000_000)
        dir_a = os.path.join(self.movies, "V For Vendetta (2005)")
        dir_b = os.path.join(self.movies, "V for Vendetta (2005)")
        os.makedirs(dir_a, exist_ok=True)
        os.makedirs(dir_b, exist_ok=True)
        mov_a = os.path.join(dir_a, "V For Vendetta (2005).mkv")
        mov_b = os.path.join(dir_b, "V for Vendetta (2005).mkv")
        os.link(dl_file, mov_a)
        os.link(dl_file, mov_b)

        cat = scan_library(self.shows, self.movies, self.dl)
        self.assertEqual(cat.duplicate_inode_groups, 1)
        self.assertEqual(len(cat.movies), 2)
        self.assertTrue(all(m.duplicate_library_paths for m in cat.movies))

        # Deleting ONLY one duplicate copy must auto-protect downloads/
        item_b = next(m for m in cat.movies if m.path == dir_b)
        plan_single = build_deletion_plan(
            [item_b],
            self.shows,
            self.movies,
            self.dl,
            library_video_inode_map=cat.library_video_inode_map,
        )
        self.assertEqual(plan_single.shared_library_paths, [mov_a])
        self.assertFalse(plan_single.default_delete_downloads)

        execute_deletion_plan(
            plan_single,
            self.shows,
            self.movies,
            self.dl,
            delete_library=True,
            delete_downloads=plan_single.default_delete_downloads,
            refresh_jf=False,
        )
        self.assertFalse(os.path.exists(dir_b))
        self.assertTrue(os.path.isfile(mov_a))
        self.assertTrue(os.path.isfile(dl_file))

        # Selecting BOTH copies leaves zero surviving library copies -> downloads auto-enabled
        os.makedirs(dir_b, exist_ok=True)
        os.link(dl_file, mov_b)
        cat2 = scan_library(self.shows, self.movies, self.dl)
        plan_both = build_deletion_plan(
            cat2.movies,
            self.shows,
            self.movies,
            self.dl,
            library_video_inode_map=cat2.library_video_inode_map,
        )
        self.assertEqual(plan_both.shared_library_paths, [])
        self.assertTrue(plan_both.default_delete_downloads)


if __name__ == "__main__":
    unittest.main()
