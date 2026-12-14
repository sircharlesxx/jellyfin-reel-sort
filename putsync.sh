#!/bin/bash
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:$PATH"

# ==============================================================================
# Jellyfin Reel Sort — Main Cloud Ingest & Sort Pipeline
#
# Automated Pipeline:
#   1. Lock & Concurrency: Race-free non-truncating flock + live rclone PID guard.
#   2. User & Config: Auto-targets NAS user, loads ~/.config & .env cleanly.
#   3. Cloud Ingest: rclone copy from cloud remote with cellular/flaky resilience.
#   4. Ownership Management: Aligns TARGET_UID:TARGET_GID on root cron runs.
#   5. Media Hardlink & Sort: Runs sorter.py to link into Shows/ and Movies/.
#   6. Library Notification: Triggers Jellyfin library refresh via API.
# ==============================================================================

set -o pipefail

ORIG_ARGS=("$@")

SOURCE_FILE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE_FILE" ]; do
    DIR="$(cd -P "$(dirname "$SOURCE_FILE")" && pwd)"
    SOURCE_FILE="$(readlink "$SOURCE_FILE")"
    [[ "$SOURCE_FILE" != /* ]] && SOURCE_FILE="$DIR/$SOURCE_FILE"
done
SCRIPT_DIR="$(cd -P "$(dirname "$SOURCE_FILE")" && pwd)"

# shellcheck source=lib/common.sh
source "$SCRIPT_DIR/lib/common.sh"

show_help() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Automated cloud-to-Jellyfin ingest, hardlink, and refresh pipeline.

Options:
  --skip-warmup   Skip the 5s network warm-up and 15s cool-off
  --dry-run       Preview rclone & sorter operations without modifying files
  --status        Show current lock, rclone, and log status without syncing
  -h, --help      Show this help message
EOF
}

SKIP_WARMUP=0
DRY_RUN=0
STATUS_ONLY=0

for arg in "${ORIG_ARGS[@]}"; do
    case "$arg" in
        --skip-warmup) SKIP_WARMUP=1 ;;
        --dry-run)     DRY_RUN=1 ;;
        --status)      STATUS_ONLY=1 ;;
        -h|--help)
            show_help
            exit 0
            ;;
        *)
            echo "Unknown option: $arg (run '$0 --help' for usage)" >&2
            exit 1
            ;;
    esac
done

detect_target_user "$SCRIPT_DIR"
load_reel_config "$SCRIPT_DIR"
auto_symlink_scripts "$SCRIPT_DIR"
resolve_python_bin "$SCRIPT_DIR"
detect_rclone_config

LOG_FILE="${LOG_FILE:-/var/log/jellyfin-reel-sort.log}"
if ! mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || ! touch "$LOG_FILE" 2>/dev/null; then
    LOG_FILE="$TARGET_HOME/Jellyfin/sync.log"
    mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true
fi

RCLONE_PID_FILE="/tmp/jellyfin_reel_sort_rclone.pid"

if [ "$STATUS_ONLY" -eq 1 ]; then
    echo "=== Jellyfin Reel Sort Pipeline Status ==="
    echo "  Config File:   ${CONFIG_FILE:-Defaults}"
    echo "  Remote:        $REMOTE_NAME"
    echo "  Rclone Config: ${RCLONE_CONFIG:-default}"
    echo "  Downloads Dir: $DOWNLOADS_DIR"
    echo "  Media Dir:     $MEDIA_DIR"
    echo "  Lock File:     $LOCK_FILE"
    echo "  Log File:      $LOG_FILE"
    if check_active_rclone_pid "$RCLONE_PID_FILE"; then
        echo "  Active rclone: YES (PID $ACTIVE_RCLONE_PID)"
    elif pgrep -x "rclone" >/dev/null 2>&1; then
        echo "  Active rclone: YES (PID $(pgrep -x rclone | tr '\n' ' '))"
    else
        echo "  Active rclone: Idle"
    fi
    exit 0
fi

# 1. Acquire non-truncating kernel-level flock
if ! acquire_sync_lock nonblock; then
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] Sync or download already in progress (PID: ${RUNNING_PID:-unknown}). Exiting cleanly without interrupting."
    exit 0
fi
trap 'release_sync_lock' EXIT INT TERM

# Basic log rotation (copytruncate) — keep log under 50MB without breaking open cron/tail FDs
LOG_MAX_BYTES=52428800
if [ -f "$LOG_FILE" ] && [ "$(stat -c%s "$LOG_FILE" 2>/dev/null || echo 0)" -gt "$LOG_MAX_BYTES" ]; then
    cp "$LOG_FILE" "${LOG_FILE}.1" 2>/dev/null && : > "$LOG_FILE" 2>/dev/null || true
fi

log() {
    local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
    echo "$msg" >> "$LOG_FILE" 2>/dev/null || true
    if [ -t 1 ]; then
        echo "$msg"
    fi
}

# 2. Guard against orphaned rclone processes via PID file + process name verification
if check_active_rclone_pid "$RCLONE_PID_FILE"; then
    log "[!] Active rclone download still running from a previous session (PID: $ACTIVE_RCLONE_PID). Exiting to protect it."
    exit 0
fi

if pgrep -x "rclone" >/dev/null 2>&1; then
    log "[!] An rclone process is running (no PID file, may be from get_movie.sh). Exiting to be safe."
    exit 0
fi

# 3. Optional network warm-up (configurable via MODEM_WARMUP or --skip-warmup)
if [ "$SKIP_WARMUP" -eq 0 ] && [ "$DRY_RUN" -eq 0 ] && [ "${MODEM_WARMUP,,}" = "true" ]; then
    log "=== Running 5-second network warm-up / speed test ==="
    SPEED_BPS="$(curl -fsSL -o /dev/null -w "%{speed_download}" -m 5 https://speedtest.chicago.linode.com/100MB-chicago.bin 2>/dev/null || echo "0")"
    SPEED_MBPS="$(awk -v bps="${SPEED_BPS:-0}" 'BEGIN { printf "%.2f", (bps * 8) / 1000000 }')"
    log "Warm-up speed: ${SPEED_MBPS} Mbps"
    log "=== Cooling off modem for 15 seconds to prevent thermal throttling ==="
    sleep 15
fi

# 4. Ingest new downloads from cloud with Checkpointing & Resilience
log "=== Starting $REMOTE_NAME sync to $DOWNLOADS_DIR ==="
[ "$DRY_RUN" -eq 0 ] && mkdir -p "$DOWNLOADS_DIR"

SYNC_TRANSFERS="${SYNC_TRANSFERS:-1}"
SYNC_STREAMS="${SYNC_STREAMS:-4}"
SYNC_RETRIES="${SYNC_RETRIES:-50}"
SYNC_LOW_LEVEL_RETRIES="${SYNC_LOW_LEVEL_RETRIES:-30}"

RCLONE_RESILIENCE_FLAGS=(
    --size-only
    --ignore-errors
    --transfers "$SYNC_TRANSFERS"
    --retries "$SYNC_RETRIES"
    --retries-sleep 30s
    --low-level-retries "$SYNC_LOW_LEVEL_RETRIES"
    --timeout 0
    --contimeout 2m
)
[ "$DRY_RUN" -eq 1 ] && RCLONE_RESILIENCE_FLAGS+=(--dry-run)

RCLONE_HELP="$(rclone copy --help 2>&1 || true)"
if echo "$RCLONE_HELP" | grep -q -- '--order-by'; then
    RCLONE_RESILIENCE_FLAGS+=(--check-first --order-by "size,ascending")
fi
if echo "$RCLONE_HELP" | grep -q -- '--multi-thread-streams'; then
    RCLONE_RESILIENCE_FLAGS+=(--multi-thread-streams "$SYNC_STREAMS")
fi
if echo "$RCLONE_HELP" | grep -q -- '--max-backoff'; then
    RCLONE_RESILIENCE_FLAGS+=(--max-backoff 5m)
fi

if command -v rclone >/dev/null 2>&1; then
    if [ -t 1 ]; then
        rclone copy "$REMOTE_NAME:/" "$DOWNLOADS_DIR" \
            "${RCLONE_RESILIENCE_FLAGS[@]}" \
            --progress --stats 15s &
    else
        rclone copy "$REMOTE_NAME:/" "$DOWNLOADS_DIR" \
            "${RCLONE_RESILIENCE_FLAGS[@]}" \
            -v --stats 1m --log-file="$LOG_FILE" &
    fi
    RCLONE_PID=$!
    echo "$RCLONE_PID" > "$RCLONE_PID_FILE"
    log "rclone started (PID: $RCLONE_PID). Monitoring transfer..."
    set +e
    wait "$RCLONE_PID"
    RCLONE_EXIT=$?
    set -e
    rm -f "$RCLONE_PID_FILE"
    if [ "$RCLONE_EXIT" -ne 0 ]; then
        log "[!] rclone exited with code $RCLONE_EXIT (partial failures expected with --ignore-errors)."
    fi
else
    log "Error: rclone not found in PATH. Skipping remote copy."
fi

# Align ownership using exact TARGET_UID:TARGET_GID when run via sudo / root cron
if [ "$DRY_RUN" -eq 0 ] && [ "$(id -u)" -eq 0 ] && [ -n "${TARGET_UID:-}" ] && [ -n "${TARGET_GID:-}" ]; then
    chown -R "$TARGET_UID:$TARGET_GID" "$DOWNLOADS_DIR" 2>/dev/null || true
fi

# 5. Sort, hardlink, and refresh Jellyfin
log "=== Sorting and hardlinking media into Jellyfin ==="
SORTER_ARGS=()
[ "$DRY_RUN" -eq 1 ] && SORTER_ARGS+=(--dry-run)

if [ -z "${PY_CMD:-}" ] || [ ! -x "$PY_CMD" ]; then
    log "Error: python3 executable not found."
    exit 1
fi

if [ -t 1 ]; then
    "$PY_CMD" "$SORTER_SCRIPT" "${SORTER_ARGS[@]}" 2>&1 | tee -a "$LOG_FILE"
else
    "$PY_CMD" "$SORTER_SCRIPT" "${SORTER_ARGS[@]}" >> "$LOG_FILE" 2>&1
fi

log "=== Finished sync and sort pipeline ==="
