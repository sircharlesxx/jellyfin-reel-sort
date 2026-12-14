#!/bin/bash
# ==============================================================================
# Jellyfin Reel Sort — Initial Media Import Utility
#
# Scans existing downloads (or a custom folder), identifies TV shows & Movies
# using guessit, creates zero-space hardlinks into Jellyfin Shows/ & Movies/,
# aligns safe permissions, and triggers a Jellyfin library refresh.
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
Usage: $(basename "$0") [DIRECTORY] [OPTIONS]

Bulk import and organize existing media downloads into your Jellyfin library.

Options:
  DIRECTORY             Folder to import from (default: DOWNLOADS_DIR)
  --fast, --no-subs     Skip online subtitle downloads (fastest initial import)
  --with-subs, --subs   Download online subtitles for all imported media
  --dry-run             Preview planned links without modifying files
  -y, --yes             Run non-interactively without TUI prompts
  --no-color            Disable ANSI color output
  -h, --help            Show this help message
EOF
}

SCAN_DIR=""
TUI_ARGS=()

for arg in "${ORIG_ARGS[@]}"; do
    case "$arg" in
        -h|--help)
            show_help
            exit 0
            ;;
        --fast|--no-subs|--skip-subs|--with-subs|--subs|--dry-run|-y|--yes|--no-color)
            TUI_ARGS+=("$arg")
            ;;
        -*)
            echo "Error: Unknown option '$arg'. Run '$0 --help' for usage." >&2
            exit 1
            ;;
        *)
            if [ -n "$SCAN_DIR" ]; then
                echo "Error: Multiple directories specified ('$SCAN_DIR' and '$arg')." >&2
                exit 1
            fi
            if [ ! -d "$arg" ]; then
                echo "Error: Ingest directory does not exist: $arg" >&2
                exit 1
            fi
            SCAN_DIR="$(cd "$arg" && pwd)"
            ;;
    esac
done

detect_target_user "$SCRIPT_DIR"
load_reel_config "$SCRIPT_DIR"
auto_symlink_scripts "$SCRIPT_DIR"
resolve_python_bin "$SCRIPT_DIR"

export DOWNLOADS_DIR MEDIA_DIR SHOWS_DIR MOVIES_DIR JELLYFIN_URL JELLYFIN_API_KEY
export TARGET_USER TARGET_UID TARGET_GID TARGET_GROUP PY_CMD

if [ -n "$SCAN_DIR" ]; then
    TUI_ARGS=("$SCAN_DIR" "${TUI_ARGS[@]}")
fi

exec "$PY_CMD" "$SCRIPT_DIR/tui/import_tui.py" "${TUI_ARGS[@]}"
