#!/bin/bash
# ==============================================================================
# Jellyfin Reel Sort — Docker Clean Setup & Reinstall Tool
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

show_help() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Interactive Docker & QuickSync setup wizard for Jellyfin Reel Sort.

Options:
  --compose       Deploy using docker-compose.yml (non-interactive)
  --standalone    Deploy using standalone docker run (non-interactive)
  --no-color      Disable ANSI color output
  -h, --help      Show this help message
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

if [ "$(id -u)" -ne 0 ]; then
    echo "[!] Root privileges required to configure Docker and permissions. Elevating with sudo..."
    exec sudo bash "$0" "${ORIG_ARGS[@]}"
fi

# shellcheck source=lib/common.sh
source "$SCRIPT_DIR/lib/common.sh"

detect_target_user "$SCRIPT_DIR"
load_reel_config "$SCRIPT_DIR"
auto_symlink_scripts "$SCRIPT_DIR"
resolve_python_bin "$SCRIPT_DIR"

if ! command -v docker >/dev/null 2>&1; then
    echo "[!] Docker not found. Attempting to install..."
    if command -v apt-get >/dev/null 2>&1; then
        apt-get update && apt-get install -y docker.io
    else
        echo "[-] Please install Docker (or Container Manager on Synology/UGREEN) first." >&2
        exit 1
    fi
fi

if command -v systemctl >/dev/null 2>&1; then
    systemctl start docker 2>/dev/null || true
fi

export TARGET_USER TARGET_HOME TARGET_REAL_HOME TARGET_UID TARGET_GID TARGET_GROUP PY_CMD

exec "$PY_CMD" "$SCRIPT_DIR/tui/docker_setup_tui.py" "${TUI_ARGS[@]}"
