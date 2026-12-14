#!/bin/bash
# ==============================================================================
# Jellyfin Reel Sort — Single Movie & Queue Media Downloader
#
# Launches the modern TUI (tui/get_media_tui.py) to search/queue files from the
# cloud rclone remote, configure concurrency, download via multi-threaded streams,
# and sort/hardlink directly into your Jellyfin library.
# ==============================================================================

set -euo pipefail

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

Interactive cloud media browser & multi-stream downloader for Jellyfin Reel Sort.

Options:
  --remote NAME     Override rclone remote name
  --no-color        Disable ANSI color output
  -h, --help        Show this help message
EOF
}

TUI_ARGS=()
for arg in "${ORIG_ARGS[@]}"; do
    case "$arg" in
        -h|--help)
            show_help
            exit 0
            ;;
        *)
            TUI_ARGS+=("$arg")
            ;;
    esac
done

detect_target_user "$SCRIPT_DIR"
load_reel_config "$SCRIPT_DIR"
auto_symlink_scripts "$SCRIPT_DIR"
resolve_python_bin "$SCRIPT_DIR"
detect_rclone_config

if ! command -v rclone >/dev/null 2>&1; then
    echo "Error: 'rclone' command not found in PATH." >&2
    exit 1
fi

if ! rclone listremotes 2>/dev/null | grep -q "^${REMOTE_NAME}:"; then
    if [ -f "/root/.config/rclone/rclone.conf" ] && [ "$(id -u)" -ne 0 ]; then
        echo "[!] Note: rclone.conf is owned by root. Re-running with sudo..."
        exec sudo bash "$0" "${ORIG_ARGS[@]}"
    fi
fi

export DOWNLOADS_DIR MEDIA_DIR SHOWS_DIR MOVIES_DIR REMOTE_NAME LOCK_FILE JELLYFIN_URL JELLYFIN_API_KEY PY_CMD

exec "$PY_CMD" "$SCRIPT_DIR/tui/get_media_tui.py" "${TUI_ARGS[@]}"
