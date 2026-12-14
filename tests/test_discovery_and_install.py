"""Tests for lib/discovery.py, multi-volume discovery, Put.io token helpers, and zero-downtime setup."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest

from lib.config import load_config, parse_shell_kv_file
from lib.discovery import (
    MountedVolume,
    SymlinkInfo,
    backup_and_update_git_repo,
    cleanup_stale_installations,
    detect_existing_hardlinks,
    detect_existing_symlinks,
    discover_mounted_volumes,
    discover_rclone_configs,
    extract_putio_access_token,
    format_preflight_report,
    inspect_git_repo,
    run_preflight_audit,
    scan_for_media_directories,
    write_rclone_putio_remote,
)
import sorter
from tui import install_tui
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestDiscoveryAndInstall(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="jrs_disc_")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_discover_mounted_volumes_filters_pseudo_mounts(self) -> None:
        vol1 = os.path.join(self.tmp, "volume1")
        vol2 = os.path.join(self.tmp, "volume2")
        os.makedirs(vol1, exist_ok=True)
        os.makedirs(vol2, exist_ok=True)

        mounts_path = os.path.join(self.tmp, "mounts")
        with open(mounts_path, "w", encoding="utf-8") as f:
            f.write(
                f"proc /proc proc rw 0 0\n"
                f"tmpfs /run tmpfs rw 0 0\n"
                f"overlay /var/lib/docker/overlay2/abc/merged overlay rw 0 0\n"
                f"/dev/sda1 {vol1} btrfs rw 0 0\n"
                f"/dev/sdb1 {vol2} ext4 rw 0 0\n"
                f"/dev/nvme0n1p2 / ext4 rw 0 0\n"
            )

        vols = discover_mounted_volumes(mounts_file=mounts_path)
        mps = [v.mount_point for v in vols]
        self.assertIn(vol1, mps)
        self.assertIn(vol2, mps)
        self.assertIn("/", mps)
        self.assertNotIn("/proc", mps)
        self.assertNotIn("/run", mps)

    def test_scan_multi_volume_and_hardlinks(self) -> None:
        vol2 = os.path.join(self.tmp, "volume2")
        upload_dir = os.path.join(vol2, "jellyfin", "upload")
        media_dir = os.path.join(vol2, "media")
        movies_dir = os.path.join(media_dir, "Movies", "Inception (2010)")
        shows_dir = os.path.join(media_dir, "Shows")
        os.makedirs(upload_dir, exist_ok=True)
        os.makedirs(movies_dir, exist_ok=True)
        os.makedirs(shows_dir, exist_ok=True)

        src_vid = os.path.join(upload_dir, "Inception.2010.2160p.mkv")
        with open(src_vid, "wb") as f:
            f.truncate(2 * 1024 * 1024)
        dst_vid = os.path.join(movies_dir, "Inception (2010).mkv")
        os.link(src_vid, dst_vid)

        media_cands, dl_cands, _ = scan_for_media_directories(search_roots=[vol2], max_depth=4)
        self.assertIn(media_dir, [d.path for d in media_cands])
        self.assertIn(upload_dir, [d.path for d in dl_cands])

        pairs = detect_existing_hardlinks([upload_dir, media_dir])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0].shared_count, 1)
        self.assertEqual({pairs[0].dir_a, pairs[0].dir_b}, {upload_dir, media_dir})

    def test_putio_token_parse_discover_and_write(self) -> None:
        tok1, norm1 = extract_putio_access_token("MYSECRETTOKEN12345")
        self.assertEqual(tok1, "MYSECRETTOKEN12345")
        self.assertIn('"access_token":"MYSECRETTOKEN12345"', norm1)

        pasted_block = (
            "Paste the following into your remote machine\n--->\n"
            '{"access_token":"TOK_FROM_JSON_9999","expiry":"0001-01-01T00:00:00Z"}\n<---\n'
        )
        tok2, norm2 = extract_putio_access_token(pasted_block)
        self.assertEqual(tok2, "TOK_FROM_JSON_9999")
        self.assertIn('"access_token":"TOK_FROM_JSON_9999"', norm2)

        with self.assertRaises(ValueError):
            extract_putio_access_token("")

        rclone_conf = os.path.join(self.tmp, "rclone", "rclone.conf")
        os.makedirs(os.path.dirname(rclone_conf), exist_ok=True)
        with open(rclone_conf, "w", encoding="utf-8") as f:
            f.write("[gdrive]\ntype = drive\n\n")

        write_rclone_putio_remote(rclone_conf, "put.io", norm2)
        mode = stat.S_IMODE(os.stat(rclone_conf).st_mode)
        self.assertEqual(mode, 0o600)

        old_rc = os.environ.get("RCLONE_CONFIG")
        os.environ["RCLONE_CONFIG"] = rclone_conf
        try:
            remotes = discover_rclone_configs(target_home=self.tmp, real_home=self.tmp)
        finally:
            if old_rc is None:
                os.environ.pop("RCLONE_CONFIG", None)
            else:
                os.environ["RCLONE_CONFIG"] = old_rc

        putio_r = [r for r in remotes if r.name == "put.io"]
        self.assertEqual(len(putio_r), 1)
        self.assertEqual(putio_r[0].remote_type, "putio")
        self.assertTrue(putio_r[0].has_token)
        self.assertEqual(putio_r[0].token_hint, "****9999")
        self.assertEqual(putio_r[0].access_token, "TOK_FROM_JSON_9999")
        self.assertTrue(any(r.name == "gdrive" for r in remotes))

    def test_zero_downtime_rerun_preserves_existing_conf_and_volume2_flow(self) -> None:
        fake_home = os.path.join(self.tmp, "home", "nasuser")
        vol2_upload = os.path.join(self.tmp, "volume2", "jellyfin", "upload")
        vol2_media = os.path.join(self.tmp, "volume2", "media")
        install_dir = os.path.join(fake_home, ".local", "bin")
        conf_path = os.path.join(fake_home, ".config", "jellyfin-reel-sort.conf")
        rclone_conf = os.path.join(self.tmp, "rclone.conf")
        os.makedirs(vol2_upload, exist_ok=True)
        os.makedirs(vol2_media, exist_ok=True)
        os.makedirs(os.path.dirname(conf_path), exist_ok=True)

        with open(rclone_conf, "w", encoding="utf-8") as f:
            f.write('[put.io]\ntype = putio\ntoken = {"access_token":"TESTTOK1234"}\n')

        with open(conf_path, "w", encoding="utf-8") as f:
            f.write(
                'JELLYFIN_API_KEY="existing-secret-key"\n'
                'LOG_FILE="/var/log/jellyfin-reel-sort.log"\n'
                'SYNC_STREAMS="8"\n'
                'MODEM_WARMUP="false"\n'
            )

        settings = {
            "target_user": "nasuser",
            "target_home": fake_home,
            "real_home": fake_home,
            "target_uid": os.getuid(),
            "target_gid": os.getgid(),
            "downloads_dir": vol2_upload,
            "media_dir": vol2_media,
            "shows_dir": os.path.join(vol2_media, "Shows"),
            "movies_dir": os.path.join(vol2_media, "Movies"),
            "cleanup_mode": "none",
            "archive_dir": "",
            "download_subtitles": "false",
            "subtitle_languages": "en",
            "python_bin": os.path.realpath(shutil.which("python3") or "python3"),
            "remote_name": "put.io",
            "rclone_config": rclone_conf,
            "jellyfin_url": "http://localhost:8096",
            "jellyfin_api_key": "existing-secret-key",
            "log_file": "/var/log/jellyfin-reel-sort.log",
            "install_dir": install_dir,
            "conf_path": conf_path,
            "render_gid": "105",
            "tz": "America/Chicago",
            "sync_dotenv": False,
        }
        conf_bak, env_bak = install_tui._apply_installation(settings)
        self.assertIsNotNone(conf_bak)
        self.assertTrue(os.path.isfile(conf_bak))
        self.assertIsNone(env_bak)

        saved = parse_shell_kv_file(conf_path)
        self.assertEqual(saved["JELLYFIN_API_KEY"], "existing-secret-key")
        self.assertEqual(saved["LOG_FILE"], "/var/log/jellyfin-reel-sort.log")
        self.assertEqual(saved["SYNC_STREAMS"], "8")
        self.assertEqual(saved["MODEM_WARMUP"], "false")
        self.assertEqual(saved["DOWNLOADS_DIR"], vol2_upload)
        self.assertEqual(saved["RCLONE_CONFIG"], rclone_conf)
        self.assertTrue(os.path.islink(os.path.join(install_dir, "setup.sh")))
        self.assertTrue(os.path.islink(os.path.join(install_dir, "reel-sort.sh")))

        # Verify custom /volume2/jellyfin/upload flows cleanly through lib/common.sh -> sorter.py
        vid = os.path.join(vol2_upload, "Arrival.2016.1080p.mkv")
        with open(vid, "wb") as f:
            f.truncate(2 * 1024 * 1024)
        old_ts = time.time() - 120
        os.utime(vid, (old_ts, old_ts))

        common_sh = os.path.join(REPO_ROOT, "lib", "common.sh")
        cmd = (
            f'export JELLYFIN_SORT_CONFIG="{conf_path}"; '
            f'source "{common_sh}"; '
            f'detect_target_user "{REPO_ROOT}"; '
            f'load_reel_config "{REPO_ROOT}"; '
            f'python3 "{os.path.join(REPO_ROOT, "sorter.py")}" --no-subs --quiet'
        )
        proc = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        dest_mov = os.path.join(vol2_media, "Movies", "Arrival (2016)", "Arrival (2016).mkv")
        self.assertTrue(os.path.isfile(dest_mov))
        self.assertTrue(os.path.samefile(vid, dest_mov))

    def test_preflight_report_format(self) -> None:
        report = run_preflight_audit("testuser", self.tmp, REPO_ROOT, scan_volumes=False)
        txt = format_preflight_report(report)
        self.assertIn("Read-Only Preflight Audit", txt)
        self.assertIn("Active Hardlink Pairs Detected", txt)
        self.assertIn("Rclone / Put.io Remotes", txt)

    def test_detect_and_replace_stale_shadowing_copies(self) -> None:
        fake_home = os.path.join(self.tmp, "home", "nasuser")
        local_bin = os.path.join(fake_home, ".local", "bin")
        shadow_bin = os.path.join(self.tmp, "usr_local_bin")
        os.makedirs(local_bin, exist_ok=True)
        os.makedirs(shadow_bin, exist_ok=True)

        stale_del = os.path.join(shadow_bin, "delete.sh")
        with open(stale_del, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\necho 'Jellyfin Reel Sort — Media Cleanup Tool'\n")

        broken_sync = os.path.join(shadow_bin, "putsync.sh")
        os.symlink("/old/clone/putsync.sh", broken_sync)

        unrelated_install = os.path.join(shadow_bin, "install.sh")
        with open(unrelated_install, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho unrelated\n")

        detected = detect_existing_symlinks(fake_home, REPO_ROOT, extra_bin_dirs=[shadow_bin])
        by_path = {s.link_path: s for s in detected}

        self.assertIn(stale_del, by_path)
        self.assertFalse(by_path[stale_del].is_symlink)
        self.assertFalse(by_path[stale_del].points_to_repo)

        self.assertIn(broken_sync, by_path)
        self.assertTrue(by_path[broken_sync].is_symlink)
        self.assertFalse(by_path[broken_sync].points_to_repo)

        self.assertNotIn(unrelated_install, by_path)

        report = run_preflight_audit("nasuser", fake_home, REPO_ROOT, scan_volumes=False)
        report.symlinks.append(by_path[stale_del])
        report_txt = format_preflight_report(report)
        self.assertIn("[STALE COPY]", report_txt)
        self.assertIn(stale_del, report_txt)

        dl_dir = os.path.join(self.tmp, "downloads")
        media_dir = os.path.join(self.tmp, "media")
        conf_path = os.path.join(fake_home, ".config", "jellyfin-reel-sort.conf")
        settings = {
            "target_user": "nasuser",
            "target_home": fake_home,
            "real_home": fake_home,
            "target_uid": os.getuid(),
            "target_gid": os.getgid(),
            "downloads_dir": dl_dir,
            "media_dir": media_dir,
            "shows_dir": os.path.join(media_dir, "Shows"),
            "movies_dir": os.path.join(media_dir, "Movies"),
            "cleanup_mode": "none",
            "archive_dir": "",
            "download_subtitles": "false",
            "subtitle_languages": "en",
            "python_bin": os.path.realpath(shutil.which("python3") or "python3"),
            "remote_name": "put.io",
            "rclone_config": "",
            "jellyfin_url": "http://localhost:8096",
            "jellyfin_api_key": "",
            "log_file": os.path.join(self.tmp, "sync.log"),
            "install_dir": local_bin,
            "conf_path": conf_path,
            "render_gid": "105",
            "tz": "America/Chicago",
            "sync_dotenv": False,
            "shadow_dirs": [shadow_bin],
        }
        install_tui._apply_installation(settings)

        self.assertTrue(os.path.islink(stale_del))
        self.assertEqual(os.path.realpath(stale_del), os.path.realpath(os.path.join(REPO_ROOT, "delete.sh")))
        self.assertTrue(os.path.islink(broken_sync))
        self.assertEqual(os.path.realpath(broken_sync), os.path.realpath(os.path.join(REPO_ROOT, "putsync.sh")))
        self.assertFalse(os.path.islink(unrelated_install))
        with open(unrelated_install, "r", encoding="utf-8") as f:
            self.assertIn("echo unrelated", f.read())

    def test_find_based_scan_discovers_arbitrary_mount_and_target_home(self) -> None:
        custom_hdd = os.path.join(self.tmp, "custom_hdd")
        cinema = os.path.join(custom_hdd, "cinema")
        ingest = os.path.join(custom_hdd, "ingest")
        fake_home = os.path.join(self.tmp, "home", "alice")
        home_media = os.path.join(fake_home, "MyMedia")
        os.makedirs(os.path.join(cinema, "Movies"), exist_ok=True)
        os.makedirs(os.path.join(cinema, "Shows"), exist_ok=True)
        os.makedirs(ingest, exist_ok=True)
        os.makedirs(os.path.join(home_media, "Shows"), exist_ok=True)

        fake_vol = MountedVolume(
            mount_point=custom_hdd,
            device="/dev/sdz1",
            fstype="ext4",
            st_dev=9999,
            total=10**12,
            used=10**11,
            free=9 * 10**11,
            percent=10.0,
            is_nas_volume=False,
        )
        with (
            mock.patch("lib.discovery.discover_mounted_volumes", return_value=[fake_vol]),
            mock.patch("lib.discovery.glob.glob", return_value=[]),
        ):
            media_cands, dl_cands, _ = scan_for_media_directories(
                search_roots=None,
                max_depth=4,
                target_home=fake_home,
            )

        media_paths = {os.path.realpath(d.path) for d in media_cands}
        dl_paths = {os.path.realpath(d.path) for d in dl_cands}
        self.assertIn(os.path.realpath(cinema), media_paths)
        self.assertIn(os.path.realpath(home_media), media_paths)
        self.assertIn(os.path.realpath(ingest), dl_paths)

    def test_cleanup_stale_installations_backs_up_and_replaces_and_links_system_bin(self) -> None:
        fake_home = os.path.join(self.tmp, "home", "nasuser")
        local_bin = os.path.join(fake_home, ".local", "bin")
        shadow_bin = os.path.join(self.tmp, "shadow_bin")
        sys_bin = os.path.join(self.tmp, "usr_local_bin")
        backup_dir = os.path.join(fake_home, ".local", "state", "jellyfin-reel-sort", "backups")
        for d in (local_bin, shadow_bin, sys_bin):
            os.makedirs(d, exist_ok=True)

        stale_del = os.path.join(shadow_bin, "delete.sh")
        with open(stale_del, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\n# legacy\necho 'Jellyfin Reel Sort — Media Cleanup Tool'\n")

        broken_sync = os.path.join(shadow_bin, "putsync.sh")
        os.symlink("/old/clone/putsync.sh", broken_sync)

        unrelated_install = os.path.join(shadow_bin, "install.sh")
        with open(unrelated_install, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho keep-me\n")

        res = cleanup_stale_installations(
            target_home=fake_home,
            script_dir=REPO_ROOT,
            install_dir=local_bin,
            backup_dir=backup_dir,
            shadow_dirs=[shadow_bin],
            system_bin_dir=sys_bin,
            include_env_path=False,
        )

        self.assertEqual(len(res.backed_up), 1)
        self.assertTrue(res.backed_up[0].startswith(backup_dir + os.sep))
        self.assertTrue(os.path.isfile(res.backed_up[0]))
        with open(res.backed_up[0], "r", encoding="utf-8") as bf:
            self.assertIn("Media Cleanup Tool", bf.read())
        self.assertEqual([n for n in os.listdir(shadow_bin) if ".bak" in n], [])

        self.assertTrue(os.path.islink(stale_del))
        self.assertEqual(os.path.realpath(stale_del), os.path.realpath(os.path.join(REPO_ROOT, "delete.sh")))
        self.assertTrue(os.path.islink(broken_sync))
        self.assertEqual(os.path.realpath(broken_sync), os.path.realpath(os.path.join(REPO_ROOT, "putsync.sh")))
        self.assertFalse(os.path.islink(unrelated_install))
        with open(unrelated_install, "r", encoding="utf-8") as uf:
            self.assertIn("echo keep-me", uf.read())

        self.assertTrue(os.path.islink(os.path.join(sys_bin, "delete.sh")))
        self.assertTrue(os.path.islink(os.path.join(sys_bin, "reel-sort.sh")))
        self.assertTrue(os.path.islink(os.path.join(sys_bin, "reel-update.sh")))
        self.assertTrue(os.path.islink(os.path.join(sys_bin, "putsync.sh")))
        self.assertFalse(os.path.lexists(os.path.join(sys_bin, "install.sh")))
        self.assertFalse(os.path.lexists(os.path.join(sys_bin, "setup.sh")))
        self.assertFalse(os.path.lexists(os.path.join(sys_bin, "update.sh")))

    def test_git_inspect_and_backup_update(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not installed")

        bare_repo = os.path.join(self.tmp, "origin.git")
        seed_clone = os.path.join(self.tmp, "seed")
        user_clone = os.path.join(self.tmp, "user_clone")
        backup_dir = os.path.join(self.tmp, "backups")
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        subprocess.run(["git", "init", "--bare", bare_repo], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "clone", bare_repo, seed_clone], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", seed_clone, "checkout", "-B", "main"], check=True, capture_output=True, env=git_env)

        with open(os.path.join(seed_clone, "delete.sh"), "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\necho v1\n")
        with open(os.path.join(seed_clone, "putsync.sh"), "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\necho sync1\n")
        subprocess.run(["git", "-C", seed_clone, "add", "."], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", seed_clone, "commit", "-m", "v1"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", seed_clone, "push", "-u", "origin", "main"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", bare_repo, "symbolic-ref", "HEAD", "refs/heads/main"], check=True, capture_output=True, env=git_env)

        subprocess.run(["git", "clone", bare_repo, user_clone], check=True, capture_output=True, env=git_env)

        # Upstream advances to v2
        with open(os.path.join(seed_clone, "delete.sh"), "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\necho v2_modern_tui\n")
        subprocess.run(["git", "-C", seed_clone, "commit", "-am", "v2"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", seed_clone, "push"], check=True, capture_output=True, env=git_env)

        # User has local hardcoded NAS edit in user_clone/delete.sh
        with open(os.path.join(user_clone, "delete.sh"), "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\necho local_nas_edit\n")

        status = inspect_git_repo(user_clone)
        self.assertTrue(status.is_git_repo)
        self.assertEqual(status.modified_scripts, ["delete.sh"])

        ok, backed_up, msg = backup_and_update_git_repo(user_clone, backup_dir)
        self.assertTrue(ok, msg=msg)
        self.assertEqual(len(backed_up), 1)
        with open(backed_up[0], "r", encoding="utf-8") as bf:
            self.assertIn("local_nas_edit", bf.read())
        with open(os.path.join(user_clone, "delete.sh"), "r", encoding="utf-8") as df:
            self.assertIn("v2_modern_tui", df.read())
        self.assertEqual(inspect_git_repo(user_clone).modified_scripts, [])

    def test_common_sh_dynamic_find_fallback_without_config(self) -> None:
        fake_home = os.path.join(self.tmp, "home", "dynuser")
        dl_dir = os.path.join(fake_home, "downloads")
        media_dir = os.path.join(fake_home, "media")
        os.makedirs(dl_dir, exist_ok=True)
        os.makedirs(os.path.join(media_dir, "Movies"), exist_ok=True)
        os.makedirs(os.path.join(media_dir, "Shows"), exist_ok=True)

        common_sh = os.path.join(REPO_ROOT, "lib", "common.sh")
        fake_script_dir = os.path.join(self.tmp, "empty_repo")
        os.makedirs(fake_script_dir, exist_ok=True)

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": fake_home,
            "USER": "dynuser",
            "TARGET_USER": "dynuser",
            "TARGET_HOME": fake_home,
            "TARGET_REAL_HOME": fake_home,
            "JELLYFIN_SORT_CONFIG": "",
        }
        cmd = (
            f'source "{common_sh}"; '
            f'load_reel_config "{fake_script_dir}"; '
            f'printf "DL=%s\\nMED=%s\\nSH=%s\\nMV=%s\\n" "$DOWNLOADS_DIR" "$MEDIA_DIR" "$SHOWS_DIR" "$MOVIES_DIR"'
        )
        proc = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        out = dict(line.split("=", 1) for line in proc.stdout.strip().splitlines() if "=" in line)
        self.assertEqual(out.get("DL"), dl_dir)
        self.assertEqual(out.get("MED"), media_dir)
        self.assertEqual(out.get("SH"), os.path.join(media_dir, "Shows"))
        self.assertEqual(out.get("MV"), os.path.join(media_dir, "Movies"))

        # Explicit env override still takes precedence over discovery
        env_override = dict(env)
        env_override["MEDIA_DIR"] = "/tmp/explicit_override"
        proc2 = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env_override)
        self.assertEqual(proc2.returncode, 0, msg=proc2.stderr)
        out2 = dict(line.split("=", 1) for line in proc2.stdout.strip().splitlines() if "=" in line)
        self.assertEqual(out2.get("MED"), "/tmp/explicit_override")

    def test_update_sh_and_reel_sort_update_help(self) -> None:
        update_sh = os.path.join(REPO_ROOT, "update.sh")
        reel_sort_sh = os.path.join(REPO_ROOT, "reel-sort.sh")

        proc_upd = subprocess.run([update_sh, "--help"], capture_output=True, text=True)
        self.assertEqual(proc_upd.returncode, 0, msg=proc_upd.stderr)
        self.assertIn("--cleanup", proc_upd.stdout)
        self.assertIn("git pull", proc_upd.stdout)

        proc_hub = subprocess.run([reel_sort_sh, "--help"], capture_output=True, text=True)
        self.assertEqual(proc_hub.returncode, 0, msg=proc_hub.stderr)
        self.assertIn("--update", proc_hub.stdout)

    def test_update_sh_piped_via_stdin_backs_up_all_modified_files_and_updates(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not installed")

        bare_repo = os.path.join(self.tmp, "origin.git")
        seed_clone = os.path.join(self.tmp, "seed")
        user_clone = os.path.join(self.tmp, "user_clone")
        fake_home = os.path.join(self.tmp, "home", "nasuser")
        os.makedirs(fake_home, exist_ok=True)

        git_env = {
            **os.environ,
            "HOME": fake_home,
            "TARGET_USER": "nasuser",
            "TARGET_HOME": fake_home,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        subprocess.run(["git", "init", "--bare", bare_repo], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "clone", bare_repo, seed_clone], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", seed_clone, "checkout", "-B", "main"], check=True, capture_output=True, env=git_env)

        for fname, content in (
            ("delete.sh", "#!/bin/bash\necho v1\n"),
            ("sorter.py", "# sorter v1\n"),
            ("putsync.sh", "#!/bin/bash\necho sync1\n"),
            ("docker-compose.yml", "services:\n  jellyfin:\n    image: v1\n"),
        ):
            fpath = os.path.join(seed_clone, fname)
            with open(fpath, "w", encoding="utf-8") as f:
                f.write(content)
            if fname.endswith((".sh", ".py")):
                os.chmod(fpath, 0o755)

        subprocess.run(["git", "-C", seed_clone, "add", "."], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", seed_clone, "commit", "-m", "v1"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", seed_clone, "push", "-u", "origin", "main"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", bare_repo, "symbolic-ref", "HEAD", "refs/heads/main"], check=True, capture_output=True, env=git_env)

        subprocess.run(["git", "clone", bare_repo, user_clone], check=True, capture_output=True, env=git_env)

        # Advance upstream to v2
        with open(os.path.join(seed_clone, "delete.sh"), "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\necho v2_tui\n")
        with open(os.path.join(seed_clone, "docker-compose.yml"), "w", encoding="utf-8") as f:
            f.write("services:\n  jellyfin:\n    image: v2\n")
        subprocess.run(["git", "-C", seed_clone, "commit", "-am", "v2"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", seed_clone, "push"], check=True, capture_output=True, env=git_env)

        # User has local edits in delete.sh + docker-compose.yml AND an untracked .env
        with open(os.path.join(user_clone, "delete.sh"), "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\necho local_del_edit\n")
        with open(os.path.join(user_clone, "docker-compose.yml"), "w", encoding="utf-8") as f:
            f.write("services:\n  jellyfin:\n    image: local_edit\n")
        dotenv_path = os.path.join(user_clone, ".env")
        with open(dotenv_path, "w", encoding="utf-8") as f:
            f.write("PUID=1000\n")

        with open(os.path.join(REPO_ROOT, "update.sh"), "r", encoding="utf-8") as uf:
            update_sh_src = uf.read()

        proc = subprocess.run(
            ["bash", "-s", "--", "--dir", user_clone, "--no-cleanup"],
            input=update_sh_src,
            capture_output=True,
            text=True,
            env=git_env,
        )
        self.assertEqual(proc.returncode, 0, msg=f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("Updated:", proc.stdout)

        backup_dir = os.path.join(fake_home, ".local", "state", "jellyfin-reel-sort", "backups")
        bak_files = sorted(os.listdir(backup_dir))
        self.assertTrue(any(f.startswith("delete.sh.bak.") for f in bak_files), msg=bak_files)
        self.assertTrue(any(f.startswith("docker-compose.yml.bak.") for f in bak_files), msg=bak_files)

        with open(os.path.join(user_clone, "delete.sh"), "r", encoding="utf-8") as df:
            self.assertIn("v2_tui", df.read())
        with open(os.path.join(user_clone, "docker-compose.yml"), "r", encoding="utf-8") as dc:
            self.assertIn("image: v2", dc.read())
        with open(dotenv_path, "r", encoding="utf-8") as ef:
            self.assertEqual(ef.read(), "PUID=1000\n")
        self.assertEqual(inspect_git_repo(user_clone).modified_scripts, [])


if __name__ == "__main__":
    unittest.main()
