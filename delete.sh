#!/bin/bash
# ==============================================================================
# Jellyfin Reel Sort — Magic Janitor Interactive Media Cleanup Tool
#
# Launches the modern split-pane TUI (tui/delete_tui.py) to safely inspect and
# purge media across Jellyfin Library, hardlinked Downloads, and Cloud Remote.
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

Interactive Magic Janitor TUI for safely cleaning Jellyfin media & downloads.

Options:
  --dry-run              Preview deletions without modifying local or remote files
  --shows-dir PATH       Override TV Shows library directory
  --movies-dir PATH      Override Movies library directory
  --downloads-dir PATH   Override Downloads directory
  --remote NAME          Override rclone remote name
  --no-color             Disable ANSI color output
  -h, --help             Show this help message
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

if [ -z "${PY_CMD:-}" ] || [ ! -x "$PY_CMD" ]; then
    echo "Error: python3 is required to run delete.sh." >&2
    exit 1
fi

export DOWNLOADS_DIR MEDIA_DIR SHOWS_DIR MOVIES_DIR REMOTE_NAME JELLYFIN_URL JELLYFIN_API_KEY

exec "$PY_CMD" "$SCRIPT_DIR/tui/delete_tui.py" "${TUI_ARGS[@]}"
