#!/bin/bash
# ==============================================================================
# Jellyfin Reel Sort — Shared Bash Helpers (lib/common.sh)
#
# Provides consistent, NAS-safe symlink resolution, user/group detection,
# config/.env loading, Python/rclone discovery, script symlinking, and
# race-free kernel flock + rclone PID guard helpers.
# ==============================================================================

# Resolve the real directory containing a script, following symlinks.
# Usage: SCRIPT_DIR="$(resolve_script_dir "${BASH_SOURCE[0]}")"
resolve_script_dir() {
    local source_file="${1:-${BASH_SOURCE[0]}}"
    local dir
    if command -v readlink >/dev/null 2>&1; then
        local resolved
        resolved="$(readlink -f "$source_file" 2>/dev/null || true)"
        if [ -n "$resolved" ]; then
            dirname "$resolved"
            return 0
        fi
    fi
    while [ -L "$source_file" ]; do
        dir="$(cd -P "$(dirname "$source_file")" && pwd)"
        source_file="$(readlink "$source_file")"
        [[ "$source_file" != /* ]] && source_file="$dir/$source_file"
    done
    cd -P "$(dirname "$source_file")" && pwd
}

# Resolve a directory or file path to its real canonical filesystem path if possible.
resolve_real_path() {
    local p="${1:-}"
    [ -z "$p" ] && return 0
    if command -v readlink >/dev/null 2>&1; then
        local real
        real="$(readlink -f "$p" 2>/dev/null || true)"
        if [ -n "$real" ]; then
            printf '%s\n' "$real"
            return 0
        fi
    fi
    printf '%s\n' "$p"
}

# Detect the non-root target user, home, real NAS home, UID, GID, and primary group name.
# Populates: TARGET_USER, TARGET_HOME, TARGET_REAL_HOME, TARGET_UID, TARGET_GID, TARGET_GROUP
detect_target_user() {
    local script_dir="${1:-${SCRIPT_DIR:-}}"
    TARGET_USER="${TARGET_USER:-${SUDO_USER:-}}"

    if [ -z "$TARGET_USER" ] && [ "${USER:-}" != "root" ] && [ -n "${USER:-}" ]; then
        TARGET_USER="$USER"
    fi

    if [ -z "$TARGET_USER" ] && [ "$(id -u)" -ne 0 ]; then
        TARGET_USER="$(id -un 2>/dev/null || true)"
    fi

    if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
        if [ -n "$script_dir" ] && [[ "$script_dir" =~ ^(/volume[^/]+)?/home/([^/]+) ]]; then
            local path_user="${BASH_REMATCH[2]}"
            if [ -n "$path_user" ] && [ "$path_user" != "root" ] && id "$path_user" >/dev/null 2>&1; then
                TARGET_USER="$path_user"
            fi
        fi
    fi

    if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
        local conf cand
        for conf in /home/*/.config/jellyfin-reel-sort.conf /volume*/home/*/.config/jellyfin-reel-sort.conf; do
            if [ -f "$conf" ]; then
                cand="$(basename "$(dirname "$(dirname "$conf")")")"
                if id "$cand" >/dev/null 2>&1; then
                    TARGET_USER="$cand"
                    break
                fi
            fi
        done
    fi

    if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
        if [ -n "$script_dir" ] && [ -e "$script_dir" ]; then
            local repo_owner
            repo_owner="$(stat -c '%U' "$script_dir" 2>/dev/null || true)"
            if [ -n "$repo_owner" ] && [ "$repo_owner" != "root" ] && [ "$repo_owner" != "UNKNOWN" ] && id "$repo_owner" >/dev/null 2>&1; then
                TARGET_USER="$repo_owner"
            fi
        fi
    fi

    if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
        local h u
        for h in /home/*; do
            if [ -d "$h" ]; then
                u="$(basename "$h")"
                if [ "$u" != "lost+found" ] && id "$u" >/dev/null 2>&1; then
                    TARGET_USER="$u"
                    break
                fi
            fi
        done
    fi

    if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
        TARGET_USER="$(awk -F: '$3 >= 1000 && $1 != "nobody" {print $1; exit}' /etc/passwd 2>/dev/null || true)"
    fi

    if [ -z "$TARGET_USER" ]; then
        TARGET_USER="$(id -un 2>/dev/null || echo "${USER:-root}")"
    fi

    TARGET_HOME="$(getent passwd "$TARGET_USER" 2>/dev/null | cut -d: -f6 || true)"
    if [ -z "$TARGET_HOME" ]; then
        if [ "$TARGET_USER" = "root" ]; then
            TARGET_HOME="/root"
        else
            TARGET_HOME="/home/$TARGET_USER"
        fi
    fi
    TARGET_REAL_HOME="$(resolve_real_path "$TARGET_HOME")"
    TARGET_UID="$(id -u "$TARGET_USER" 2>/dev/null || echo 1000)"
    TARGET_GID="$(id -g "$TARGET_USER" 2>/dev/null || echo 1000)"
    TARGET_GROUP="$(id -gn "$TARGET_USER" 2>/dev/null || echo "$TARGET_USER")"
}

# Locate and load jellyfin-reel-sort.conf and repo .env with proper precedence:
#   1. Pre-existing environment variables
#   2. Config file ($JELLYFIN_SORT_CONFIG, $TARGET_HOME/.config, /etc, /home/*/.config)
#   3. Repo .env file (fills unset variables only)
#   4. Dynamic defaults anchored to TARGET_REAL_HOME (zero hardcoded usernames)
load_reel_config() {
    local script_dir="${1:-${SCRIPT_DIR:-}}"
    [ -z "${TARGET_USER:-}" ] && detect_target_user "$script_dir"

    # Snapshot any caller-provided environment overrides so sourcing config/.env won't clobber them
    local -a _override_keys=(
        DOWNLOADS_DIR MEDIA_DIR SHOWS_DIR MOVIES_DIR CLEANUP_MODE ARCHIVE_DIR
        DOWNLOAD_SUBTITLES SUBTITLE_LANGUAGES SUBTITLE_PROVIDERS SUBTITLE_DELAY
        ENABLE_SUBTITLES PYTHON_BIN REMOTE_NAME RCLONE_CONFIG JELLYFIN_URL JELLYFIN_API_KEY
        LOG_FILE LOCK_FILE SORTER_PATH SYNC_TRANSFERS SYNC_STREAMS
        SYNC_RETRIES SYNC_LOW_LEVEL_RETRIES MODEM_WARMUP
        PUID PGID RENDER_GID TZ JELLYFIN_CONFIG JELLYFIN_CACHE
    )
    local -A _saved_env=()
    local _k
    for _k in "${_override_keys[@]}"; do
        if [ -n "${!_k+x}" ] && [ -n "${!_k}" ]; then
            _saved_env["$_k"]="${!_k}"
        fi
    done

    # Discover CONFIG_FILE cleanly
    local found_cfg=""
    if [ -n "${JELLYFIN_SORT_CONFIG:-}" ] && [ -f "$JELLYFIN_SORT_CONFIG" ]; then
        found_cfg="$JELLYFIN_SORT_CONFIG"
    elif [ -f "$TARGET_HOME/.config/jellyfin-reel-sort.conf" ]; then
        found_cfg="$TARGET_HOME/.config/jellyfin-reel-sort.conf"
    elif [ -n "${TARGET_REAL_HOME:-}" ] && [ -f "$TARGET_REAL_HOME/.config/jellyfin-reel-sort.conf" ]; then
        found_cfg="$TARGET_REAL_HOME/.config/jellyfin-reel-sort.conf"
    elif [ -f "/etc/jellyfin-reel-sort.conf" ]; then
        found_cfg="/etc/jellyfin-reel-sort.conf"
    else
        local candidate
        for candidate in /home/*/.config/jellyfin-reel-sort.conf /volume*/home/*/.config/jellyfin-reel-sort.conf; do
            if [ -f "$candidate" ]; then
                found_cfg="$candidate"
                break
            fi
        done
    fi

    CONFIG_FILE="$found_cfg"
    if [ -n "$CONFIG_FILE" ] && [ -f "$CONFIG_FILE" ]; then
        export JELLYFIN_SORT_CONFIG="$CONFIG_FILE"
        set -a
        # shellcheck source=/dev/null
        source "$CONFIG_FILE"
        set +a
        if [[ "$CONFIG_FILE" == */.config/jellyfin-reel-sort.conf ]]; then
            CONFIG_OWNER_HOME="$(dirname "$(dirname "$CONFIG_FILE")")"
        else
            CONFIG_OWNER_HOME="$TARGET_HOME"
        fi
    else
        CONFIG_OWNER_HOME="$TARGET_HOME"
    fi

    # Load repo .env as secondary fallback (does not override config file values)
    local env_file=""
    if [ -n "$script_dir" ] && [ -f "$script_dir/.env" ]; then
        env_file="$script_dir/.env"
    fi
    if [ -n "$env_file" ]; then
        local _line _ek _ev
        while IFS= read -r _line || [ -n "$_line" ]; do
            _line="${_line#"${_line%%[![:space:]]*}"}"
            [[ -z "$_line" || "$_line" == \#* || "$_line" != *=* ]] && continue
            _ek="${_line%%=*}"
            _ek="${_ek#export }"
            _ek="${_ek//[[:space:]]/}"
            _ev="${_line#*=}"
            _ev="${_ev#"${_ev%%[![:space:]]*}"}"
            _ev="${_ev%"${_ev##*[![:space:]]}"}"
            if [[ "$_ev" =~ ^\"(.*)\"$ ]]; then
                _ev="${BASH_REMATCH[1]}"
            elif [[ "$_ev" =~ ^\'(.*)\'$ ]]; then
                _ev="${BASH_REMATCH[1]}"
            else
                _ev="${_ev%%[[:space:]]#*}"
                _ev="${_ev%"${_ev##*[![:space:]]}"}"
            fi
            if [ -n "$_ek" ] && [ -z "${!_ek:-}" ]; then
                printf -v "$_ek" '%s' "$_ev"
                export "${_ek?}"
            fi
        done < "$env_file"
    fi

    # Restore caller-provided environment overrides
    for _k in "${!_saved_env[@]}"; do
        printf -v "$_k" '%s' "${_saved_env[$_k]}"
        export "${_k?}"
    done

    # Dynamically search common mount points / real home with `find` when unconfigured
    _discover_dir_with_find() {
        local kind="$1"
        command -v find >/dev/null 2>&1 || return 0
        local base_h="${TARGET_REAL_HOME:-$TARGET_HOME}"
        local -a roots=()
        local -A seen_roots=()
        local g rp
        for g in "$base_h" /volume* /mnt/* /media/* /data* /srv/* /pool* /tank* /storage*; do
            [ -d "$g" ] || continue
            rp="$(resolve_real_path "$g")"
            [ -n "${seen_roots[$rp]:-}" ] && continue
            seen_roots["$rp"]=1
            roots+=("$g")
        done
        [ "${#roots[@]}" -eq 0 ] && return 0

        local cand best="" best_score=-1 score parent base_l
        if [ "$kind" = "media" ]; then
            while IFS= read -r cand; do
                [ -n "$cand" ] && [ -d "$cand" ] || continue
                parent="$(dirname "$cand")"
                [ -d "$parent" ] || continue
                score=1
                [ -n "$base_h" ] && [[ "$parent" == "$base_h"* ]] && score=$((score + 2))
                case "$parent" in *jellyfin*|*Jellyfin*) score=$((score + 2)) ;; esac
                if { [ -d "$parent/Movies" ] || [ -d "$parent/movies" ]; } && \
                   { [ -d "$parent/Shows" ] || [ -d "$parent/shows" ]; }; then
                    score=$((score + 3))
                fi
                if [ "$score" -gt "$best_score" ]; then
                    best_score="$score"
                    best="$parent"
                fi
            done < <(find "${roots[@]}" -maxdepth 3 \
                \( -name '.*' -o -name node_modules -o -name '@eaDir' -o -name '#recycle' \) -prune \
                -o -type d \( -iname "Movies" -o -iname "Shows" -o -iname "TV Shows" -o -iname "Series" \) -print 2>/dev/null || true)
        elif [ "$kind" = "downloads" ]; then
            while IFS= read -r cand; do
                [ -n "$cand" ] && [ -d "$cand" ] || continue
                score=1
                base_l="$(basename "$cand" | tr '[:upper:]' '[:lower:]')"
                case "$cand" in *jellyfin*|*Jellyfin*|*putio*|*put.io*) score=$((score + 4)) ;; esac
                [ -n "$base_h" ] && [[ "$cand" == "$base_h"* ]] && score=$((score + 2))
                if [ "$base_l" = "upload" ] || [ "$base_l" = "uploads" ] || [ "$base_l" = "ingest" ]; then
                    score=$((score + 2))
                fi
                if [ "$score" -gt "$best_score" ]; then
                    best_score="$score"
                    best="$cand"
                fi
            done < <(find "${roots[@]}" -maxdepth 3 \
                \( -name '.*' -o -name node_modules -o -name '@eaDir' -o -name '#recycle' \) -prune \
                -o -type d \( -iname "downloads" -o -iname "upload" -o -iname "uploads" -o -iname "ingest" \) -print 2>/dev/null || true)
        fi
        [ -n "$best" ] && printf '%s\n' "$best"
        return 0
    }

    # Derive normalized defaults (trailing slash stripped unless root '/')
    local base_home="${TARGET_REAL_HOME:-$TARGET_HOME}"
    JELLYFIN_BASE="${JELLYFIN_BASE:-$base_home/Jellyfin}"
    JELLYFIN_BASE="${JELLYFIN_BASE%/}"

    if [ -z "${DOWNLOADS_DIR:-}" ] && [ ! -d "$JELLYFIN_BASE/downloads" ]; then
        DOWNLOADS_DIR="$(_discover_dir_with_find downloads || true)"
    fi
    if [ -z "${MEDIA_DIR:-}" ] && [ -z "${MEDIA_BASE:-}" ] && [ ! -d "$JELLYFIN_BASE/media" ]; then
        if [ -z "${SHOWS_DIR:-}" ] || [ -z "${MOVIES_DIR:-}" ]; then
            MEDIA_DIR="$(_discover_dir_with_find media || true)"
        fi
    fi

    DOWNLOADS_DIR="${DOWNLOADS_DIR:-$JELLYFIN_BASE/downloads}"
    MEDIA_DIR="${MEDIA_DIR:-${MEDIA_BASE:-$JELLYFIN_BASE/media}}"
    DOWNLOADS_DIR="${DOWNLOADS_DIR%/}"
    MEDIA_DIR="${MEDIA_DIR%/}"
    [ -z "$DOWNLOADS_DIR" ] && DOWNLOADS_DIR="/"
    [ -z "$MEDIA_DIR" ] && MEDIA_DIR="/"

    SHOWS_DIR="${SHOWS_DIR:-$MEDIA_DIR/Shows}"
    MOVIES_DIR="${MOVIES_DIR:-$MEDIA_DIR/Movies}"
    SHOWS_DIR="${SHOWS_DIR%/}"
    MOVIES_DIR="${MOVIES_DIR%/}"

    REMOTE_NAME="${REMOTE_NAME:-put.io}"
    JELLYFIN_URL="${JELLYFIN_URL:-http://localhost:8096}"
    JELLYFIN_API_KEY="${JELLYFIN_API_KEY:-}"
    CLEANUP_MODE="${CLEANUP_MODE:-none}"
    DOWNLOAD_SUBTITLES="${DOWNLOAD_SUBTITLES:-true}"
    SUBTITLE_LANGUAGES="${SUBTITLE_LANGUAGES:-en}"
    LOCK_FILE="${LOCK_FILE:-/tmp/jellyfin_reel_sort.lock}"
    MODEM_WARMUP="${MODEM_WARMUP:-true}"

    if [ -n "$script_dir" ] && [ -f "$script_dir/sorter.py" ]; then
        SORTER_SCRIPT="$script_dir/sorter.py"
    else
        SORTER_SCRIPT="${SORTER_PATH:-sorter.py}"
    fi

    export DOWNLOADS_DIR MEDIA_DIR SHOWS_DIR MOVIES_DIR
    export ARCHIVE_DIR="${ARCHIVE_DIR:-}"
    export CLEANUP_MODE DOWNLOAD_SUBTITLES SUBTITLE_LANGUAGES
    export REMOTE_NAME JELLYFIN_URL JELLYFIN_API_KEY
    export LOCK_FILE MODEM_WARMUP
    export LOG_FILE="${LOG_FILE:-}"
    export RCLONE_CONFIG="${RCLONE_CONFIG:-}"
    export JELLYFIN_CONFIG="${JELLYFIN_CONFIG:-}"
    export JELLYFIN_CACHE="${JELLYFIN_CACHE:-}"
    export PUID="${PUID:-}"
    export PGID="${PGID:-}"
    export RENDER_GID="${RENDER_GID:-}"
    export TZ="${TZ:-}"
}

# Resolve Python interpreter (explicit PYTHON_BIN -> app venv -> repo .venv -> system python3).
resolve_python_bin() {
    local script_dir="${1:-${SCRIPT_DIR:-}}"
    local owner_home="${CONFIG_OWNER_HOME:-${TARGET_HOME:-$HOME}}"

    if [ -n "${PYTHON_BIN:-}" ] && [ -x "$PYTHON_BIN" ]; then
        PY_CMD="$PYTHON_BIN"
    elif [ -x "$owner_home/.local/share/jellyfin-reel-sort/venv/bin/python3" ]; then
        PY_CMD="$owner_home/.local/share/jellyfin-reel-sort/venv/bin/python3"
    elif [ -n "$script_dir" ] && [ -x "$script_dir/.venv/bin/python3" ]; then
        PY_CMD="$script_dir/.venv/bin/python3"
    else
        PY_CMD="$(command -v python3 2>/dev/null || true)"
    fi
    export PY_CMD
}

# Discover readable rclone.conf if RCLONE_CONFIG is not already set.
detect_rclone_config() {
    if [ -n "${RCLONE_CONFIG:-}" ] && [ -f "$RCLONE_CONFIG" ]; then
        export RCLONE_CONFIG
        return 0
    fi

    local owner_home="${CONFIG_OWNER_HOME:-${TARGET_HOME:-$HOME}}"
    local -a candidates=(
        "/root/.config/rclone/rclone.conf"
        "$HOME/.config/rclone/rclone.conf"
        "$owner_home/.config/rclone/rclone.conf"
        "${TARGET_REAL_HOME:-$owner_home}/.config/rclone/rclone.conf"
        "/etc/rclone/rclone.conf"
    )
    local glob_c
    for glob_c in /home/*/.config/rclone/rclone.conf /volume*/home/*/.config/rclone/rclone.conf; do
        [ -f "$glob_c" ] && candidates+=("$glob_c")
    done
    local c
    for c in "${candidates[@]}"; do
        if [ -f "$c" ] && [ -r "$c" ]; then
            export RCLONE_CONFIG="$c"
            return 0
        fi
    done
    return 0
}

# Ensure ~/.local/bin/ symlinks stay synced with the repository scripts.
auto_symlink_scripts() {
    [ "${REEL_SORT_NO_SYMLINK:-0}" = "1" ] && return 0
    local script_dir="${1:-${SCRIPT_DIR:-}}"
    local owner_home="${TARGET_HOME:-${CONFIG_OWNER_HOME:-$HOME}}"
    local bin_dir="$owner_home/.local/bin"

    [ -z "$script_dir" ] && return 0
    [ "$script_dir" = "$bin_dir" ] && return 0
    mkdir -p "$bin_dir" 2>/dev/null || return 0

    local -a scripts=(
        "putsync.sh" "get_movie.sh" "sorter.py" "delete.sh"
        "initial-import.sh" "jellyfin-docker-setup.sh" "reel-sort.sh"
        "install.sh" "update.sh"
    )
    local s src dst real_src
    for s in "${scripts[@]}"; do
        src="$script_dir/$s"
        real_src="$(resolve_real_path "$src")"
        dst="$bin_dir/$s"
        if [ -f "$src" ]; then
            if [ ! -L "$dst" ] || [ "$(resolve_real_path "$dst")" != "$real_src" ]; then
                ln -sf "$src" "$dst" 2>/dev/null || true
            fi
        fi
    done

    [ -f "$script_dir/get_movie.sh" ] && ln -sf "$script_dir/get_movie.sh" "$bin_dir/get_media.sh" 2>/dev/null || true
    [ -f "$script_dir/initial-import.sh" ] && ln -sf "$script_dir/initial-import.sh" "$bin_dir/import_media.sh" 2>/dev/null || true
    [ -f "$script_dir/jellyfin-docker-setup.sh" ] && ln -sf "$script_dir/jellyfin-docker-setup.sh" "$bin_dir/docker-reinstall.sh" 2>/dev/null || true
    [ -f "$script_dir/install.sh" ] && ln -sf "$script_dir/install.sh" "$bin_dir/setup.sh" 2>/dev/null || true
    [ -f "$script_dir/update.sh" ] && ln -sf "$script_dir/update.sh" "$bin_dir/reel-update.sh" 2>/dev/null || true

    if [ "$(id -u)" -eq 0 ] && [ -n "${TARGET_UID:-}" ] && [ -n "${TARGET_GID:-}" ]; then
        chown -h "$TARGET_UID:$TARGET_GID" "$bin_dir"/*.sh "$bin_dir/sorter.py" 2>/dev/null || true
    fi

    # Update any writable directories in $PATH (plus /usr/local/bin and /root/.local/bin when root)
    # that contain stale shadowing Reel Sort copies or outdated symlinks.
    local real_script_dir real_bin_dir extra_dir real_extra name target_s cand raw_tgt
    real_script_dir="$(resolve_real_path "$script_dir")"
    real_bin_dir="$(resolve_real_path "$bin_dir")"
    local -a all_pairs=()
    for s in "${scripts[@]}"; do
        all_pairs+=("$s:$s")
    done
    all_pairs+=(
        "get_media.sh:get_movie.sh"
        "import_media.sh:initial-import.sh"
        "docker-reinstall.sh:jellyfin-docker-setup.sh"
        "setup.sh:install.sh"
        "reel-update.sh:update.sh"
    )
    local -a candidate_extra_dirs=()
    local -A seen_extra_dirs=()
    local pdir
    IFS=':' read -ra _path_parts <<< "${PATH:-}"
    for pdir in "${_path_parts[@]}"; do
        [ -n "$pdir" ] && candidate_extra_dirs+=("$pdir")
    done
    if [ "$(id -u)" -eq 0 ]; then
        candidate_extra_dirs+=("/usr/local/bin" "/root/.local/bin")
    fi

    local pair
    for extra_dir in "${candidate_extra_dirs[@]}"; do
        [ -d "$extra_dir" ] && [ -w "$extra_dir" ] || continue
        real_extra="$(resolve_real_path "$extra_dir")"
        [ -n "${seen_extra_dirs[$real_extra]:-}" ] && continue
        seen_extra_dirs["$real_extra"]=1
        if [ "$real_extra" = "$real_script_dir" ] || [ "$real_extra" = "$real_bin_dir" ]; then
            continue
        fi
        for pair in "${all_pairs[@]}"; do
            name="${pair%%:*}"
            target_s="${pair#*:}"
            src="$script_dir/$target_s"
            [ -f "$src" ] || continue
            cand="$extra_dir/$name"
            [ -L "$cand" ] || [ -f "$cand" ] || continue
            real_src="$(resolve_real_path "$src")"
            if [ -L "$cand" ]; then
                if [ "$(resolve_real_path "$cand")" != "$real_src" ]; then
                    if [ "$name" = "install.sh" ] || [ "$name" = "setup.sh" ] || [ "$name" = "update.sh" ]; then
                        raw_tgt="$(readlink "$cand" 2>/dev/null || true)"
                        if ! printf '%s' "$raw_tgt" | grep -qi 'jellyfin-reel-sort' && \
                           ! grep -qiE 'jellyfin[-_ ]reel[-_ ]sort|media cleanup tool|magic janitor|putsync\.sh' "$cand" 2>/dev/null; then
                            continue
                        fi
                    fi
                    ln -sf "$src" "$cand" 2>/dev/null || true
                fi
            elif [ -f "$cand" ]; then
                if grep -qiE 'jellyfin[-_ ]reel[-_ ]sort|media cleanup tool|magic janitor|putsync\.sh' "$cand" 2>/dev/null; then
                    ln -sf "$src" "$cand" 2>/dev/null || true
                fi
            fi
        done
    done
}

# Acquire kernel-level flock on LOCK_FILE WITHOUT truncating an active lock holder's PID.
# Usage: acquire_sync_lock [nonblock|wait]
# Sets RUNNING_PID if locked by another process. Sets __REEL_LOCK_HELD=1 on success.
__REEL_LOCK_HELD=0
acquire_sync_lock() {
    local mode="${1:-nonblock}"
    local lock_file="${LOCK_FILE:-/tmp/jellyfin_reel_sort.lock}"
    touch "$lock_file" 2>/dev/null || true
    chmod 666 "$lock_file" 2>/dev/null || true

    # Open read-write (<>) instead of truncating (>) so another holder's PID stays intact!
    exec 200<>"$lock_file" || return 2

    if ! flock -n 200; then
        RUNNING_PID="$(head -n 1 "$lock_file" 2>/dev/null | tr -dc '0-9' || true)"
        if [ "$mode" = "wait" ]; then
            flock 200 || return 1
        else
            exec 200>&- 2>/dev/null || true
            return 1
        fi
    fi

    __REEL_LOCK_HELD=1
    : > "$lock_file" 2>/dev/null || true
    printf '%s\n' "$$" >&200 2>/dev/null || printf '%s\n' "$$" > "$lock_file" 2>/dev/null || true
    return 0
}

# Release lock only if this process acquired it.
release_sync_lock() {
    local lock_file="${LOCK_FILE:-/tmp/jellyfin_reel_sort.lock}"
    if [ "${__REEL_LOCK_HELD:-0}" -eq 1 ]; then
        : > "$lock_file" 2>/dev/null || true
        flock -u 200 2>/dev/null || true
        __REEL_LOCK_HELD=0
    fi
    exec 200>&- 2>/dev/null || true
}

# Check whether RCLONE_PID_FILE points to a live rclone process (protects against PID reuse).
# Returns 0 if a live rclone process is found (sets ACTIVE_RCLONE_PID), 1 otherwise.
check_active_rclone_pid() {
    local pid_file="${1:-/tmp/jellyfin_reel_sort_rclone.pid}"
    ACTIVE_RCLONE_PID=""
    [ -f "$pid_file" ] || return 1

    local saved_pid
    saved_pid="$(tr -dc '0-9' < "$pid_file" 2>/dev/null || true)"
    if [ -n "$saved_pid" ] && kill -0 "$saved_pid" 2>/dev/null; then
        local proc_comm
        proc_comm="$(ps -p "$saved_pid" -o comm= 2>/dev/null || true)"
        if [[ "$proc_comm" == *rclone* ]]; then
            ACTIVE_RCLONE_PID="$saved_pid"
            return 0
        fi
    fi

    rm -f "$pid_file" 2>/dev/null || true
    return 1
}
