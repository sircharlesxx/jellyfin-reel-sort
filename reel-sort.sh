#!/bin/bash
# ==============================================================================
# Jellyfin Reel Sort — Unified Interactive Control Dashboard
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

Launch the unified Jellyfin Reel Sort control dashboard TUI.

Options:
  --update, update   Back up local edits, pull latest updates, & refresh PATH links
  --dry-run          Pass --dry-run to launched cleanup/import/sync tools
  --no-color         Disable ANSI color output
  -h, --help         Show this help message
EOF
}

DO_UPDATE=0
UPDATE_ARGS=(--update)
TUI_ARGS=()
for arg in "${ORIG_ARGS[@]}"; do
    case "$arg" in
        -h|--help)
            show_help
            exit 0
            ;;
        --update|update)
            DO_UPDATE=1
            ;;
        --no-color)
            UPDATE_ARGS+=("--no-color")
            TUI_ARGS+=("$arg")
            ;;
        *)
            TUI_ARGS+=("$arg")
            ;;
    esac
done

if [ "$DO_UPDATE" -eq 1 ]; then
    exec "$SCRIPT_DIR/install.sh" "${UPDATE_ARGS[@]}"
fi

detect_target_user "$SCRIPT_DIR"
load_reel_config "$SCRIPT_DIR"
auto_symlink_scripts "$SCRIPT_DIR"
resolve_python_bin "$SCRIPT_DIR"
detect_rclone_config

if [ -z "${PY_CMD:-}" ] || [ ! -x "$PY_CMD" ]; then
    echo "Error: python3 is required to run reel-sort.sh." >&2
    exit 1
fi

export DOWNLOADS_DIR MEDIA_DIR SHOWS_DIR MOVIES_DIR REMOTE_NAME LOCK_FILE LOG_FILE JELLYFIN_URL JELLYFIN_API_KEY PY_CMD

exec "$PY_CMD" "$SCRIPT_DIR/tui/hub_tui.py" "${TUI_ARGS[@]}"
