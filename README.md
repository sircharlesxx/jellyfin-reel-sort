<div align="center">
  <h1>🎬 Jellyfin Reel Sort</h1>
  <p><b>Your personal, automated media butler for Jellyfin!</b></p>

  <p>
    <img src="https://img.shields.io/badge/Bash-4EAA25?style=for-the-badge&logo=gnu-bash&logoColor=white" alt="Bash" />
    <img src="https://img.shields.io/badge/Python-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
    <img src="https://img.shields.io/badge/Jellyfin-00A4DC?style=for-the-badge&logo=jellyfin&logoColor=white" alt="Jellyfin" />
  </p>
</div>

---

## 👋 Welcome to Jellyfin Reel Sort!

Imagine having a magic assistant that constantly checks your cloud storage, downloads new movies and TV shows at lightning speed, organizes them perfectly for Jellyfin, and cleans up the mess—all without using up double the space on your hard drive! 

That's exactly what **Jellyfin Reel Sort** does. 🍿

---

## 🚀 How It Works (The Simple Version)

Here is the journey of your media, from the cloud directly to your TV screen:

```text
☁️ Cloud Storage / Remote Server
       │
       ▼  (1. Downloads)
       │
📥 Downloads Folder
       │
       ▼  (2. Sorts & Links)
       │
🪄 Reel Sort Magic
       ├──► 📺 TV Shows Folder ──► 🍿 Jellyfin Server
       └──► 🎬 Movies Folder   ──► 🍿 Jellyfin Server
```

1. **Downloads:** We securely pull your files from the cloud to your local `downloads` folder.
2. **Sorts & Links:** We magically link the files into beautiful, organized folders for Jellyfin (`Movies/` and `Shows/`). 
3. **Enjoy:** We tap Jellyfin on the shoulder to let it know new stuff is ready to watch!

---

## 🤯 Hardlinking: The Backbone of Large Libraries

When managing a massive media library, you often run into a direct conflict between your ingest pipeline and your media server:
1. **Ingest clients** (cloud sync tools or torrent clients) need files to remain in their original, messy release formats (e.g., `Movie.2024.1080p.WEB-DL.x264-GRP.mkv`) in the `downloads/` directory to continue seeding or to prevent re-downloading.
2. **Jellyfin** requires pristine, standardized folder structures (e.g., `Movies/My Movie (2024)/My Movie (2024).mkv`) to reliably scrape metadata, fetch subtitles, and organize cast information.

Reel Sort bridges this gap natively using filesystem **Hardlinks**.

```text
                  [ Your Hard Drive ]
                 📀 Target Video Inode
                      ▲       ▲
         (Points to)  │       │  (Points to)
                      │       │
📂 downloads/Release_Name.mkv     📂 Movies/Clean Name (2024).mkv
```

- 🤝 **Preserves Sync & Seed State:** The original file remains untouched in the `downloads/` directory. Auto-sync scripts and torrent clients instantly recognize the file is present and intact.
- ✨ **Pristine Library Metadata:** Jellyfin receives a perfectly named and sorted file structure, guaranteeing accurate metadata matching and a beautiful UI, without ever altering the raw download.
- ⚡ **Instantaneous & I/O Free:** Creating a hardlink happens at the filesystem level in milliseconds. There is zero disk I/O overhead, allowing you to ingest massive 4K libraries instantly.

---

## ⚡ Supercharged Downloading (Built for Modern Networks)

Why download files normally when you can download them *faster* and *safer*? We've engineered the sync pipeline to maximize throughput on any connection—whether you are on gigabit fiber, a flaky cellular network, or standard home broadband.

- **The Need for Speed (Parallel Multi-Streaming):** Standard downloads pull a file sequentially over a single TCP connection, which often fails to saturate high-bandwidth links due to window sizing limits or carrier-level traffic shaping. To solve this, we utilize **concurrent HTTP Range requests**. By splitting large media files and opening 4 parallel streams simultaneously, we force network load balancers and carriers to allocate maximum available bandwidth, allowing you to easily saturate gigabit fiber or 5G Ultra Wideband links.
- **The Need for Safety (Checkpointing):** Have you ever downloaded 99% of a huge 4K movie, only for the internet to drop and lose everything? We designed Reel Sort to download exactly **1 file at a time**. Once a file finishes, it is permanently locked in. If the power goes out or the connection drops, the script simply resumes from the next file. No wasted bandwidth, no lost progress.

---

## 🛠️ Your Magic Wand Toolkit

Once installed, these easy commands are available to use from anywhere on your server!

| Command | What it does |
| :--- | :--- |
| 🎛️ `reel-sort.sh` | **The Control Dashboard:** Modern TUI hub with live Jellyfin/disk status, logs, built-in updater, and launcher for every tool! Supports `--update` from anywhere. |
| 🔄 `reel-update.sh` (`update.sh`) | **The 1-Command Updater:** Works from anywhere or via `curl \| bash` — backs up local edits, pulls latest, and cleans up `PATH` links. |
| ⚡ `putsync.sh` | **The Auto-Sync:** Checks the cloud, downloads new stuff, sorts it, and tells Jellyfin. Supports `--skip-warmup`, `--dry-run`, `--status`. |
| 🎯 `get_movie.sh` | **The Quick Grab:** Interactive TUI to browse/search your cloud remote, queue multiple files, pick stream concurrency, and download now. |
| 📦 `initial-import.sh` | **The Organizer:** Guided TUI wizard to sort & hardlink existing downloads into Jellyfin (`--fast`, `--with-subs`, `--dry-run`, `--yes`). |
| 🗑️ `delete.sh` | **The Magic Janitor:** Split-pane TUI with ASCII art, tabs (`Movies`, `TV Shows`, `All Media`, `Orphans`), exact inode matching, duplicate auto-protection + `[u]` Dedupe, Season/Episode drill-down, live filter, disk bar, and `--dry-run`! |
| 🐳 `jellyfin-docker-setup.sh` | **The Installer:** Guided TUI to setup or repair a Jellyfin container with Intel QuickSync & real NAS paths. |
| ⚙️ `install.sh` (`setup.sh`) | **The Setup Wizard & Updater:** Zero-downtime TUI setup with `find`-based multi-volume discovery, hardlink/Docker detection, Put.io token helper, and `--check` / `--update` / `--cleanup` modes. |

> 💡 **Tip:** Scripts are automatically symlinked into `~/.local/bin/` (and `/usr/local/bin/` when run as `root`), so you can run `reel-sort.sh`, `delete.sh`, or `get_movie.sh` from anywhere!

---

## 🚀 Quick Start: Install & Update

### Fresh Install (1 Command)

```bash
curl -fsSL https://raw.githubusercontent.com/sircharlesxx/jellyfin-reel-sort/main/update.sh | bash
```

*Prefer to clone manually?*
```bash
git clone https://github.com/sircharlesxx/jellyfin-reel-sort.git && cd jellyfin-reel-sort && ./install.sh
```

The interactive setup wizard automatically:
- Searches all mounted volumes (`/volume1`, `/volume2`, `/mnt`, `/media`, custom drives) and user homes via `find` to suggest your existing media & upload directories
- Detects active hardlinks, Docker Jellyfin mounts, and existing `.conf` / `.env` files
- Finds existing Put.io / rclone configs or walks you through headless token setup (`rclone authorize "putio"`)
- Installs Python dependencies (`guessit`, `subliminal`) safely (apt / pip / isolated venv) and creates clean `PATH` symlinks without interrupting running Docker containers or cron jobs

**Optional next steps:**
- Deploy or repair Jellyfin with Intel QuickSync: `jellyfin-docker-setup.sh`
- Schedule automatic cloud ingest via cron (`crontab -e` or `sudo crontab -e`):
  ```cron
  */15 * * * * /path/to/jellyfin-reel-sort/putsync.sh >> /var/log/jellyfin-reel-sort.log 2>&1
  ```

### Updating (1 Command for Everyone)

**Already on a recent version (run from anywhere):**

```bash
reel-update.sh
```
*(Or run `reel-sort.sh --update`, or pick **`8) Update Jellyfin Reel Sort`** inside the `reel-sort.sh` dashboard.)*

**Upgrading from an older / legacy version** *(auto-finds your install anywhere on your system, backs up local edits, pulls latest, and replaces stale `PATH` copies)*:

```bash
curl -fsSL https://raw.githubusercontent.com/sircharlesxx/jellyfin-reel-sort/main/update.sh | bash
```

> 💡 **Zero-downtime guarantee:** Existing `.env`, configs, Docker containers, and cron jobs are untouched, and any modified files or stale copies are backed up in `~/.local/state/jellyfin-reel-sort/backups/`. *(If you run `update.sh` via `curl | bash` from an already-open shell that previously ran `delete.sh`, run `hash -r` once.)*

### Setup Script Flags

| Command | What it does |
| :--- | :--- |
| `./install.sh` | Guided zero-downtime TUI setup wizard (safe to re-run anytime) |
| `./install.sh --check` | Read-only preflight audit of volumes, hardlinks, Docker, cron, rclone, and `PATH` links |
| `./install.sh --update` | Backs up all locally modified tracked files, pulls latest `main`, and runs `--cleanup` |
| `./install.sh --cleanup` | Backs up & replaces stale/shadowing Reel Sort copies across `$PATH` with fresh repo symlinks |
| `./install.sh -y` | Non-interactive update preserving existing/auto-detected configuration |

---

## 🐳 Optional: Docker & Intel QuickSync Setup

The easiest way to deploy or repair Jellyfin with Intel QuickSync is the interactive TUI wizard:

```bash
jellyfin-docker-setup.sh
```

Or deploy manually with the included [`docker-compose.yml`](docker-compose.yml):

1. **Create `.env` and set your UID, GID, and timezone (`id "$USER"`):**
   ```bash
   cd jellyfin-reel-sort && cp .env.example .env && nano .env
   ```
   ```env
   PUID=1000
   PGID=1000
   TZ=America/Chicago
   ```
2. **Install Intel QuickSync VAAPI drivers (skip if you don't have an Intel iGPU):**
   ```bash
   sudo apt install intel-media-va-driver-non-free
   ls -la /dev/dri/   # confirm renderD128 exists
   ```
3. **Start Jellyfin and add libraries at `http://<your-nas-ip>:8096`:**
   ```bash
   docker compose up -d
   ```
   | Library | Container Path |
   | :--- | :--- |
   | Movies | `/media/Movies` |
   | TV Shows | `/media/Shows` |
4. **Enable QuickSync in Jellyfin:** **Dashboard → Playback → Transcoding** → **VAAPI**, Device `/dev/dri/renderD128`, check **Enable hardware encoding**.

<details>
<summary>Expected host layout & render group troubleshooting</summary>

```text
~/media/                    ← mounted as /media
  ├── Movies/
  └── Shows/

~/Jellyfin/
  ├── config/               ← Jellyfin database & settings
  ├── cache/                ← Thumbnails & transcode cache
  └── downloads/            ← Raw cloud downloads (sorter.py hardlinks to ~/media)
```

> Both `~/media` and `~/Jellyfin/downloads` must reside on the **same filesystem/volume** so `sorter.py` can create zero-space hardlinks. On Synology/UGREEN NAS systems, pass real volume paths (e.g. `/volume1/home/youruser/...`) in `.env` — `./install.sh` resolves these automatically.

If Jellyfin logs permission errors on `/dev/dri/renderD128`, check its GID (`stat -c %g /dev/dri/renderD128`) and set `RENDER_GID` in `.env` (or `group_add` in `docker-compose.yml`).

</details>

---

## 📖 Everyday Cheat Sheet

Here are the most common things you might want to do:

### 1. "I want to download a specific movie right now!"
Just type this and follow the prompts:
```bash
get_movie.sh
```

### 2. "I want it to automatically sync every 5 minutes!"
You can tell your server to run the sync automatically using a `cron` schedule. 

Type `crontab -e` in your terminal, and add this line at the bottom:
```cron
*/5 * * * * ~/.local/bin/putsync.sh >/dev/null 2>&1
```

### 3. "My hard drive is full, I need to delete some stuff!"
Run the **Magic Janitor TUI** to safely clean media across Jellyfin, downloads, and cloud storage:
```bash
delete.sh              # Full interactive TUI
delete.sh --dry-run    # Preview deletions & true freed space without touching files
```
> **What the Magic Janitor does behind the scenes:**  
> If you just delete a movie inside the Jellyfin app, the original massive file is still hiding in your `downloads/` folder eating space, and your cloud sync might redownload it! `delete.sh` fixes this with:
> 1. **Modern Split-Pane TUI & ASCII Art:** Live search filter (`/`), sorting (`s`), disk usage bar, and 4 tabs (`Movies`, `TV Shows`, `All Media`, `Orphans`).
> 2. **Exact Inode Matching:** Traces filesystem inodes `(st_dev, st_ino)` to find the exact source download file even when release filenames look completely different.
> 3. **TV Show Season/Episode Drill-Down:** Delete an entire show, specific seasons, or single episodes.
> 4. **Orphan Scanner:** Detects unlinked download files (`nlink=1`) wasting space outside Jellyfin.
> 5. **True Reclaimable Space Math:** Accounts for remaining hardlinks so you know the exact bytes freed before confirming.
> 6. **Automatic Jellyfin Refresh:** Pings Jellyfin so removed items vanish from your library immediately.

### 4. "I want an all-in-one control dashboard!"
```bash
reel-sort.sh
```

### 5. "I already have a bunch of downloads, organize them!"
```bash
initial-import.sh --fast
```

---

## 🛡️ Long Downloads & Reliability

Reel Sort is designed to handle very large files and long overnight downloads without supervision. Here's exactly how it protects you.

---

### 🔒 The Lock File: No Two Downloads at Once

Every time `putsync.sh` or `get_movie.sh` starts a download, it acquires an **exclusive kernel-level lock** at `/tmp/jellyfin_reel_sort.lock` using `flock`.

```text
putsync.sh (cron)          get_movie.sh (you)
      │                          │
      ▼                          ▼
 Tries to acquire          Tries to acquire
 /tmp/jellyfin_reel_sort.lock
      │                          │
  ✅ Gets lock               ❌ Lock is busy
  Starts download            Exits cleanly or waits
```

- **If the cron fires while you're already downloading:** It immediately sees the lock is held and logs `"Sync already in progress. Exiting cleanly."` No competing download starts. No bandwidth is wasted.
- **If rclone is already running:** Even before checking the lock, `putsync.sh` checks `pgrep rclone`. If any `rclone` process is active, it exits immediately.
- **The lock file is never deleted:** This prevents a subtle race condition where a departing process could wipe the lock file and allow a new process to steal it mid-download.

---

### ♻️ How Big Downloads Resume Automatically

If your connection drops mid-download, **nothing is lost.** The next time `putsync.sh` runs:

1. `--size-only` compares the byte count of every local file against the remote.
2. Files already fully downloaded (exact size match) are **skipped instantly** — no re-checking, no re-downloading.
3. The file that was interrupted has a smaller size than the remote → rclone **resumes it from the beginning** of that file automatically.
4. All retries are handled internally before giving up on a file: **50 retries** with a **30-second gap** between each, giving cellular and flaky connections plenty of time to recover.

---

### ⏱️ How It Handles Cellular & Flaky Networks

| Problem | Protection |
|:---|:---|
| Modem pauses data flow during band switching | `--timeout 0` — the IO idle timer is fully disabled. rclone waits indefinitely for data to resume. |
| Connection drops entirely | `--retries 50` + `--retries-sleep 30s` — 50 chances to reconnect, each after a 30-second wait. |
| Exponential backoff growing out of control | `--max-backoff 5m` — retry waits are capped at 5 minutes maximum. |
| One bad file blocks the whole queue | `--ignore-errors` — permanently failed files are skipped and the rest of the queue continues. |
| Modem needs time to acquire UW band at start | 5-second warm-up download + 15-second cool-off before sync begins. |

---

### 📋 Watching an Active Download in Real Time

If `putsync.sh` is running from cron in the background, you can follow all active transfer progress live:

```bash
tail -f /var/log/jellyfin-reel-sort.log
```

Every **1 minute**, rclone logs a stats block like this:
```text
Transferred:   12.345 GiB / 45.678 GiB, 27%, 28.4 MiB/s, ETA 20m15s
Transferred:            0 / 1, 0%
Elapsed time:      7m30.0s
Transferring:
 * Show.Name.S04E09.2160p.mkv: 27% /45.68G, 28.4M/s, 20m15s
```

The log is automatically rotated when it reaches **50MB**, keeping the last run in `.log.1`.

---

## ⚙️ Advanced Settings

Want to peek under the hood? You can edit `~/.config/jellyfin-reel-sort.conf` to customize exactly how things work. 

| Setting | What it means | Default |
| :--- | :--- | :--- |
| `DOWNLOADS_DIR` | Where raw downloads land | `~/Jellyfin/downloads/` |
| `MEDIA_DIR` | Where Jellyfin looks for media | `~/Jellyfin/media/` |
| `SYNC_STREAMS` | Number of concurrent HTTP Range streams per file (higher = saturates more bandwidth) | `4` |
| `CLEANUP_MODE` | Should we delete the raw download after linking? (`none`, `delete`, or `move`) | `none` (saves the file for seeding) |
| `DOWNLOAD_SUBTITLES` | Automatically fetch subtitles for your media? | `true` |
| `MODEM_WARMUP` | Run 5s speed warm-up + 15s cool-off before `putsync.sh`? (`true`/`false`) | `true` |
| `RCLONE_CONFIG` | Explicit path to `rclone.conf` (auto-detected if omitted) | auto-detected |

---

## 🤝 The Team

Built with ❤️ by movie nerds, for movie nerds.

- **Charles Peters** ([@sircharlesxx](https://github.com/sircharlesxx)) — Creator & Main Developer
- **Kyle Keller** ([@kellerk563](https://github.com/kellerk563)) — Core Contributor (Cleanup Pipeline & Magic Janitor)
