#!/bin/bash
# ==============================================================================
# Jellyfin Reel Sort — Universal 1-Command Installer & Updater
#
# Works BOTH locally (`reel-update.sh` / `./update.sh`) AND piped remotely via:
#   curl -fsSL https://raw.githubusercontent.com/sircharlesxx/jellyfin-reel-sort/main/update.sh | bash
#
# Behavior:
#   - Finds your existing Jellyfin Reel Sort clone (anywhere on Linux or NAS),
#     safely backs up any locally edited tracked files (preserving .env/configs),
#     pulls the latest `main`, and runs `install.sh --cleanup` across $PATH.
#   - Or on a brand-new machine with no clone yet, clones the repo and launches
#     the interactive `install.sh` TUI wizard automatically.
# ==============================================================================

set -euo pipefail

REPO_URL="https://github.com/sircharlesxx/jellyfin-reel-sort.git"
DIR_OVERRIDE="${REEL_SORT_DIR:-}"
NO_COLOR_FLAG=0
NO_CLEANUP=0

show_help() {
    cat <<EOF
Usage: $(basename "${0:-update.sh}") [OPTIONS]

Update or install Jellyfin Reel Sort in one command:
  1. Locates an existing clone (or clones fresh if none exists)
  2. Backs up locally modified tracked files to ~/.local/state/jellyfin-reel-sort/backups/
  3. Fast-forwards the repository (git pull --ff-only)
  4. Runs install.sh --cleanup to refresh PATH symlinks and replace stale copies

Options:
  --dir PATH      Explicit path to existing jellyfin-reel-sort checkout
  --no-color      Disable ANSI color output
  --no-cleanup    Skip running install.sh --cleanup after updating git
  -h, --help      Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help)
            show_help
            exit 0
            ;;
        --dir)
            [ "$#" -ge 2 ] || { echo "[-] Error: --dir requires a path." >&2; exit 1; }
            DIR_OVERRIDE="$2"
            shift 2
            ;;
        --dir=*)
            DIR_OVERRIDE="${1#--dir=}"
            shift
            ;;
        --no-color)
            NO_COLOR_FLAG=1
            shift
            ;;
        --no-cleanup)
            NO_CLEANUP=1
            shift
            ;;
        *)
            shift
            ;;
    esac
done

# Fast local path when invoked directly or via symlink (`reel-update.sh`) inside a repo
SOURCE_FILE="${BASH_SOURCE[0]:-}"
if [ -z "$DIR_OVERRIDE" ] && [ "$NO_CLEANUP" -eq 0 ] && [ -n "$SOURCE_FILE" ] \
   && [ -f "$SOURCE_FILE" ] && [ "$SOURCE_FILE" != "/dev/stdin" ]; then
    while [ -L "$SOURCE_FILE" ]; do
        _DIR="$(cd -P "$(dirname "$SOURCE_FILE")" && pwd)"
        SOURCE_FILE="$(readlink "$SOURCE_FILE")"
        [[ "$SOURCE_FILE" != /* ]] && SOURCE_FILE="$_DIR/$SOURCE_FILE"
    done
    SCRIPT_DIR="$(cd -P "$(dirname "$SOURCE_FILE")" && pwd)"
    if [ -f "$SCRIPT_DIR/install.sh" ] && [ -e "$SCRIPT_DIR/.git" ]; then
        EXEC_ARGS=(--update)
        [ "$NO_COLOR_FLAG" -eq 1 ] && EXEC_ARGS+=(--no-color)
        exec "$SCRIPT_DIR/install.sh" "${EXEC_ARGS[@]}"
    fi
fi

if ! command -v git >/dev/null 2>&1; then
    echo "[-] Error: 'git' is required to install or update Jellyfin Reel Sort." >&2
    if command -v apt-get >/dev/null 2>&1; then
        echo "    Install git with: sudo apt-get update && sudo apt-get install -y git" >&2
    fi
    exit 1
fi

resolve_real() {
    local p="${1:-}"
    [ -z "$p" ] && return 0
    if command -v readlink >/dev/null 2>&1; then
        local rp
        rp="$(readlink -f "$p" 2>/dev/null || true)"
        if [ -n "$rp" ]; then
            printf '%s\n' "$rp"
            return 0
        fi
    fi
    printf '%s\n' "$p"
}

detect_owner_user_and_home() {
    OWNER_USER="${TARGET_USER:-${SUDO_USER:-}}"
    if [ -z "$OWNER_USER" ] && [ "${USER:-}" != "root" ] && [ -n "${USER:-}" ]; then
        OWNER_USER="$USER"
    fi
    if [ -z "$OWNER_USER" ] && [ "$(id -u)" -ne 0 ]; then
        OWNER_USER="$(id -un 2>/dev/null || true)"
    fi
    if [ -z "$OWNER_USER" ] || [ "$OWNER_USER" = "root" ]; then
        local c u
        for c in /volume*/home/*/.config/jellyfin-reel-sort.conf /home/*/.config/jellyfin-reel-sort.conf; do
            if [ -f "$c" ]; then
                u="$(basename "$(dirname "$(dirname "$c")")")"
                if id "$u" >/dev/null 2>&1; then
                    OWNER_USER="$u"
                    break
                fi
            fi
        done
    fi
    if [ -z "$OWNER_USER" ] || [ "$OWNER_USER" = "root" ]; then
        local h u
        for h in /volume*/home/* /home/*; do
            if [ -d "$h" ]; then
                u="$(basename "$h")"
                if [ "$u" != "lost+found" ] && id "$u" >/dev/null 2>&1; then
                    OWNER_USER="$u"
                    break
                fi
            fi
        done
    fi
    if [ -z "$OWNER_USER" ] || [ "$OWNER_USER" = "root" ]; then
        OWNER_USER="$(awk -F: '$3 >= 1000 && $1 != "nobody" {print $1; exit}' /etc/passwd 2>/dev/null || true)"
    fi
    [ -z "$OWNER_USER" ] && OWNER_USER="$(id -un 2>/dev/null || echo root)"

    if [ -n "${TARGET_HOME:-}" ]; then
        OWNER_HOME="$TARGET_HOME"
    else
        OWNER_HOME="$(getent passwd "$OWNER_USER" 2>/dev/null | cut -d: -f6 || true)"
        if [ -z "$OWNER_HOME" ]; then
            if [ "$OWNER_USER" = "root" ]; then
                OWNER_HOME="/root"
            else
                OWNER_HOME="/home/$OWNER_USER"
            fi
        fi
    fi
    OWNER_REAL_HOME="$(resolve_real "$OWNER_HOME")"
    OWNER_UID="$(id -u "$OWNER_USER" 2>/dev/null || id -u)"
    OWNER_GID="$(id -g "$OWNER_USER" 2>/dev/null || id -g)"
}

is_valid_repo() {
    local d="${1:-}"
    [ -n "$d" ] && [ -d "$d" ] && [ -e "$d/.git" ] && [ -f "$d/sorter.py" ]
}

find_existing_repo() {
    # 1. Explicit --dir or REEL_SORT_DIR override
    if [ -n "$DIR_OVERRIDE" ]; then
        if is_valid_repo "$DIR_OVERRIDE"; then
            printf '%s\n' "$(resolve_real "$DIR_OVERRIDE")"
            return 0
        fi
        echo "[-] Error: '$DIR_OVERRIDE' is not a jellyfin-reel-sort git clone." >&2
        return 2
    fi

    # 2. Current working directory
    if is_valid_repo "$PWD"; then
        printf '%s\n' "$(resolve_real "$PWD")"
        return 0
    fi

    # 3. Resolved symlinks in $PATH
    local cmd resolved parent
    for cmd in reel-sort.sh delete.sh putsync.sh install.sh; do
        resolved="$(command -v "$cmd" 2>/dev/null || true)"
        [ -n "$resolved" ] || continue
        resolved="$(resolve_real "$resolved")"
        parent="$(dirname "$resolved")"
        if is_valid_repo "$parent"; then
            printf '%s\n' "$parent"
            return 0
        fi
    done

    # 4. Active crontab entries referencing putsync.sh
    local cron_out cron_path
    cron_out="$(crontab -l 2>/dev/null || true)"
    if [ -z "$cron_out" ] && [ "$(id -u)" -eq 0 ] && [ "$OWNER_USER" != "root" ]; then
        cron_out="$(crontab -u "$OWNER_USER" -l 2>/dev/null || true)"
    fi
    while IFS= read -r cron_path; do
        [ -n "$cron_path" ] || continue
        cron_path="$(resolve_real "$cron_path")"
        parent="$(dirname "$cron_path")"
        if is_valid_repo "$parent"; then
            printf '%s\n' "$parent"
            return 0
        fi
    done < <(printf '%s\n' "$cron_out" | grep -oE '/[^[:space:]"'\'']*putsync\.sh' 2>/dev/null || true)

    # 5. Standard home/volume clone locations
    local cand
    for cand in \
        "$OWNER_HOME/jellyfin-reel-sort" \
        "$OWNER_REAL_HOME/jellyfin-reel-sort" \
        /home/*/jellyfin-reel-sort \
        /volume*/home/*/jellyfin-reel-sort; do
        if is_valid_repo "$cand"; then
            printf '%s\n' "$(resolve_real "$cand")"
            return 0
        fi
    done

    # 6. Shallow filesystem search across home + mounted storage volumes
    if command -v find >/dev/null 2>&1; then
        local -a roots=()
        local -A seen=()
        local r rp match
        for r in "$OWNER_HOME" "$OWNER_REAL_HOME" /volume* /mnt/* /media/* /data* /srv/*; do
            [ -d "$r" ] || continue
            rp="$(resolve_real "$r")"
            [ -n "${seen[$rp]:-}" ] && continue
            seen["$rp"]=1
            roots+=("$r")
        done
        if [ "${#roots[@]}" -gt 0 ]; then
            while IFS= read -r match; do
                [ -n "$match" ] || continue
                parent="$(dirname "$match")"
                if is_valid_repo "$parent" && [ -f "$parent/putsync.sh" ]; then
                    printf '%s\n' "$(resolve_real "$parent")"
                    return 0
                fi
            done < <(find "${roots[@]}" -maxdepth 3 \
                \( -name '.*' -o -name node_modules -o -name '@eaDir' -o -name '#recycle' \) -prune \
                -o -type f -name 'sorter.py' -print 2>/dev/null || true)
        fi
    fi

    return 1
}

update_existing_repo() {
    local repo_dir="$1"
    local backup_dir="$OWNER_HOME/.local/state/jellyfin-reel-sort/backups"
    echo "[+] Found Jellyfin Reel Sort at: $repo_dir"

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
        local ts safe_name bak_dest cnt
        ts="$(date '+%Y%m%d_%H%M%S')"
        mkdir -p "$backup_dir"
        echo "[*] Backing up ${#modified_files[@]} locally modified tracked file(s) to $backup_dir..."
        for rel in "${modified_files[@]}"; do
            if [ -f "$repo_dir/$rel" ]; then
                safe_name="${rel//\//_}"
                bak_dest="$backup_dir/${safe_name}.bak.${ts}"
                cnt=1
                while [ -e "$bak_dest" ]; do
                    bak_dest="$backup_dir/${safe_name}.bak.${ts}_${cnt}"
                    cnt=$((cnt + 1))
                done
                cp -p "$repo_dir/$rel" "$bak_dest"
                echo "    Saved: $bak_dest"
            fi
        done
        if [ "$(id -u)" -eq 0 ] && [ "$OWNER_UID" -ne 0 ]; then
            chown -R "$OWNER_UID:$OWNER_GID" "$backup_dir" 2>/dev/null || true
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

    if [ "$NO_CLEANUP" -eq 0 ] && [ -f "$repo_dir/install.sh" ]; then
        local -a cleanup_args=(--cleanup)
        [ "$NO_COLOR_FLAG" -eq 1 ] && cleanup_args+=(--no-color)
        TARGET_USER="$OWNER_USER" TARGET_HOME="$OWNER_HOME" bash "$repo_dir/install.sh" "${cleanup_args[@]}"
    fi
}

detect_owner_user_and_home

REPO_DIR=""
set +e
REPO_DIR="$(find_existing_repo)"
FIND_RC=$?
set -e

if [ "$FIND_RC" -eq 2 ]; then
    exit 1
elif [ "$FIND_RC" -eq 0 ] && [ -n "$REPO_DIR" ]; then
    update_existing_repo "$REPO_DIR"
else
    CLONE_DIR="${OWNER_REAL_HOME:-$OWNER_HOME}/jellyfin-reel-sort"
    echo "[+] No existing installation found. Installing fresh into: $CLONE_DIR"
    mkdir -p "$(dirname "$CLONE_DIR")"
    git clone "$REPO_URL" "$CLONE_DIR"
    if [ "$(id -u)" -eq 0 ] && [ "$OWNER_UID" -ne 0 ]; then
        chown -R "$OWNER_UID:$OWNER_GID" "$CLONE_DIR" 2>/dev/null || true
    fi
    chmod +x "$CLONE_DIR"/*.sh "$CLONE_DIR/sorter.py" 2>/dev/null || true

    local_args=()
    [ "$NO_COLOR_FLAG" -eq 1 ] && local_args+=(--no-color)
    if [ -r /dev/tty ] && [ -t 1 ]; then
        TARGET_USER="$OWNER_USER" TARGET_HOME="$OWNER_HOME" bash "$CLONE_DIR/install.sh" "${local_args[@]}" </dev/tty
    else
        TARGET_USER="$OWNER_USER" TARGET_HOME="$OWNER_HOME" bash "$CLONE_DIR/install.sh" -y "${local_args[@]}"
    fi
fi
