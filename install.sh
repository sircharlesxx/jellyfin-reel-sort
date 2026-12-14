#!/bin/bash
# ==============================================================================
# Jellyfin Reel Sort — Modern Installer & Setup Launcher
# ==============================================================================

set -euo pipefail

ORIG_ARGS=("$@")

if ! command -v python3 >/dev/null 2>&1; then
    echo "[-] Error: python3 is required but not installed." >&2
    if command -v apt-get >/dev/null 2>&1; then
        echo "    Run: sudo apt-get update && sudo apt-get install -y python3 python3-pip python3-venv" >&2
    fi
    exit 1
fi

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

Interactive setup wizard & dependency installer for Jellyfin Reel Sort.

Options:
  --check, --audit               Run read-only preflight audit (zero changes, zero downtime)
  -y, --yes, --non-interactive   Accept auto-detected/existing values without TUI prompts
  --no-color                     Disable ANSI color output
  -h, --help                     Show this help message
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
detect_rclone_config
export TARGET_USER TARGET_HOME TARGET_REAL_HOME TARGET_UID TARGET_GID TARGET_GROUP RCLONE_CONFIG

exec python3 "$SCRIPT_DIR/tui/install_tui.py" "${TUI_ARGS[@]}"
