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

Interactive setup wizard, path/legacy cleanup, & updater for Jellyfin Reel Sort.

Options:
  --check, --audit               Run read-only preflight audit (zero changes, zero downtime)
  --cleanup                      Scan \$PATH & bin dirs for stale/shadowing Reel Sort copies,
                                 back them up, and replace them with fresh repo symlinks
  --update                       Back up local script edits, fast-forward git repo, then
                                 automatically run --cleanup across \$PATH
  -y, --yes, --non-interactive   Accept auto-detected/existing values without TUI prompts
  --no-color                     Disable ANSI color output
  -h, --help                     Show this help message
EOF
}

DO_UPDATE=0
NO_COLOR_FLAG=0
TUI_ARGS=()
for arg in "${ORIG_ARGS[@]}"; do
    case "$arg" in
        -h|--help)
            show_help
            exit 0
            ;;
        --update)
            DO_UPDATE=1
            ;;
        --no-color)
            NO_COLOR_FLAG=1
            TUI_ARGS+=("$arg")
            ;;
        *)
            TUI_ARGS+=("$arg")
            ;;
    esac
done

detect_target_user "$SCRIPT_DIR"
detect_rclone_config
export TARGET_USER TARGET_HOME TARGET_REAL_HOME TARGET_UID TARGET_GID TARGET_GROUP RCLONE_CONFIG

self_update_repo() {
    local repo_dir="$1"
    local backup_dir="$TARGET_HOME/.local/state/jellyfin-reel-sort/backups"
    if [ ! -e "$repo_dir/.git" ]; then
        echo "[!] Warning: $repo_dir is not a git clone; skipping git pull and running cleanup only."
        return 0
    fi
    if ! command -v git >/dev/null 2>&1; then
        echo "[-] Error: 'git' is required for --update." >&2
        return 1
    fi

    echo "[+] Inspecting repository at $repo_dir..."
    local -a modified_files=()
    local line rel
    while IFS= read -r line; do
        [ "${#line}" -ge 4 ] || continue
        rel="${line:3}"
        if [[ "$rel" == *" -> "* ]]; then
            rel="${rel##* -> }"
        fi
        rel="${rel#\"}"
        rel="${rel%\"}"
        [ -n "$rel" ] && modified_files+=("$rel")
    done < <(git -c safe.directory="$repo_dir" -C "$repo_dir" status --porcelain --untracked-files=no 2>/dev/null || true)

    if [ "${#modified_files[@]}" -gt 0 ]; then
        local ts safe_name bak_dest
        ts="$(date '+%Y%m%d_%H%M%S')"
        mkdir -p "$backup_dir"
        echo "[*] Backing up ${#modified_files[@]} locally modified tracked file(s) to $backup_dir..."
        for rel in "${modified_files[@]}"; do
            if [ -f "$repo_dir/$rel" ]; then
                safe_name="${rel//\//_}"
                bak_dest="$backup_dir/${safe_name}.bak.${ts}"
                cp -p "$repo_dir/$rel" "$bak_dest"
                echo "    Saved: $bak_dest"
            fi
        done
        if [ "$(id -u)" -eq 0 ] && [ -n "${TARGET_UID:-}" ] && [ -n "${TARGET_GID:-}" ]; then
            chown -R "$TARGET_UID:$TARGET_GID" "$backup_dir" 2>/dev/null || true
        fi
        git -c safe.directory="$repo_dir" -C "$repo_dir" checkout -- "${modified_files[@]}"
    fi

    local before_sha after_sha after_msg
    before_sha="$(git -c safe.directory="$repo_dir" -C "$repo_dir" rev-parse --short HEAD 2>/dev/null || true)"

    echo "[+] Pulling latest updates (git pull --ff-only)..."
    if ! git -c safe.directory="$repo_dir" -C "$repo_dir" pull --ff-only; then
        echo "[-] Could not fast-forward automatically (your local branch may have custom commits)." >&2
        echo "    To inspect local commits: git -C \"$repo_dir\" log origin/main..HEAD --oneline" >&2
        return 1
    fi

    after_sha="$(git -c safe.directory="$repo_dir" -C "$repo_dir" rev-parse --short HEAD 2>/dev/null || true)"
    after_msg="$(git -c safe.directory="$repo_dir" -C "$repo_dir" log -n 1 --pretty='%s' 2>/dev/null || true)"
    local _f
    for _f in "$repo_dir"/*.sh "$repo_dir/sorter.py"; do
        [ -f "$_f" ] && [ ! -x "$_f" ] && chmod +x "$_f" 2>/dev/null || true
    done
    if [ -n "$before_sha" ] && [ -n "$after_sha" ] && [ "$before_sha" != "$after_sha" ]; then
        echo "[+] Updated: ${before_sha} -> ${after_sha} (${after_msg})"
    elif [ -n "$after_sha" ]; then
        echo "[+] Already up to date (${after_sha}: ${after_msg})."
    fi
}

if [ "$DO_UPDATE" -eq 1 ]; then
    self_update_repo "$SCRIPT_DIR"
    CLEANUP_ARGS=(--cleanup)
    [ "$NO_COLOR_FLAG" -eq 1 ] && CLEANUP_ARGS+=(--no-color)
    exec python3 "$SCRIPT_DIR/tui/install_tui.py" "${CLEANUP_ARGS[@]}"
fi

exec python3 "$SCRIPT_DIR/tui/install_tui.py" "${TUI_ARGS[@]}"
