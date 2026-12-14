#!/bin/bash
# ==============================================================================
# Jellyfin Reel Sort — 1-Command Self-Updater (update.sh / reel-update.sh)
#
# Backs up any local script edits, fast-forwards the git repository, and runs
# `install.sh --cleanup` to refresh symlinks and remove stale copies in $PATH.
# ==============================================================================

set -euo pipefail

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

Update Jellyfin Reel Sort in place:
  1. Backs up any locally modified tracked scripts into ~/.local/state/jellyfin-reel-sort/backups/
  2. Runs git pull --ff-only from the repository
  3. Runs install.sh --cleanup to refresh PATH symlinks and remove stale copies

Options:
  --no-color    Disable ANSI color output
  -h, --help    Show this help message
EOF
}

for arg in "$@"; do
    case "$arg" in
        -h|--help)
            show_help
            exit 0
            ;;
    esac
done

exec "$SCRIPT_DIR/install.sh" --update "$@"
