#!/usr/bin/env bash
# update-models.sh — Sync modular model profiles & clean job outputs on a RunPod Network Volume.
#
# Usage:
#   bash /workspace/update-models.sh [options]
#
# Env:
#   HF_TOKEN         Hugging Face access token
#   GITHUB_TOKEN     GitHub access token
#   VOL_ROOT         Network volume mount point (auto-detected)
#   MODEL_PROFILES   Comma-separated profile list (default: core,mmh3)
#   MANIFEST_REPO    GitHub repo (default: marcoscmonteiro/runpod-forgehub)
#   MANIFEST_BRANCH  GitHub branch or tag (default: main)
set -uo pipefail
SCRIPT_START_TS=$(date +%s)

REPO="${MANIFEST_REPO:-marcoscmonteiro/runpod-forgehub}"
BRANCH="${MANIFEST_BRANCH:-main}"
MODEL_PROFILES_ARG=""
MODEL_PROFILES="${MODEL_PROFILES:-}"
SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DRY_RUN=0
MISSING_ONLY=0
USE_LOCAL=0
NO_INSTALL=0
SELF_UPDATE=0
PRUNE_MODELS=0
NO_GC=0
CLEAN_OUTPUTS=0
CLEAN_OUTPUTS_ONLY=0
CLEAN_CACHE=0
OLDER_THAN_DAYS=0
VOL_ROOT_ARG=""

usage() {
    cat <<'EOF'
Usage: bash update-models.sh [OPTIONS]

Model sync options:
  --profiles <csv>         Comma-separated model profiles (default: core,mmh3)
  --dry-run                Show what would be downloaded, updated, or removed
  --missing-only           Only download missing models (skip HEAD update checks)
  --local                  Use local manifests/<profile>.txt on the volume
  --branch <ref>           GitHub branch or tag (default: main)
  --repo <owner/repo>      GitHub repository (default: marcoscmonteiro/runpod-forgehub)
  --self-update            Update this script from GitHub before running
  --prune-models           Move obsolete models (not in manifest) to models/.trash/
  --no-gc                  Skip pre-download removal of models-deprecated.txt
  --no-install             Do not auto-install aria2/curl via apt-get

Output & cache cleanup options:
  --clean-outputs          Clean job output directories on the volume after sync
  --clean-outputs-only     Only clean job outputs (skip model sync)
  --older-than <days>      With --clean-outputs*, only delete files older than N days
  --clean-cache            Also remove models/.trash/, .xet_cache/, and .tmp_hf_* dirs

General options:
  --vol-root <path>        Override Network Volume mount path
  -h, --help               Show this help message
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --profiles)           shift; MODEL_PROFILES_ARG="${1:-}" ;;
        --dry-run)            DRY_RUN=1 ;;
        --missing-only)       MISSING_ONLY=1 ;;
        --local)              USE_LOCAL=1 ;;
        --no-install)         NO_INSTALL=1 ;;
        --self-update)        SELF_UPDATE=1 ;;
        --prune-models)       PRUNE_MODELS=1 ;;
        --no-gc)              NO_GC=1 ;;
        --clean-outputs)      CLEAN_OUTPUTS=1 ;;
        --clean-outputs-only) CLEAN_OUTPUTS=1; CLEAN_OUTPUTS_ONLY=1 ;;
        --clean-cache)        CLEAN_CACHE=1 ;;
        --older-than)
            shift
            OLDER_THAN_DAYS="${1:-0}"
            if ! [[ "$OLDER_THAN_DAYS" =~ ^[0-9]+$ ]]; then
                echo "error: --older-than requires a non-negative integer" >&2
                exit 2
            fi
            ;;
        --branch)             shift; BRANCH="${1:-main}" ;;
        --repo)               shift; REPO="${1:-$REPO}" ;;
        --vol-root)           shift; VOL_ROOT_ARG="${1:-}" ;;
        -h|--help)            usage; exit 0 ;;
        *)                    echo "error: unknown option '$1' (use --help)" >&2; exit 2 ;;
    esac
    shift
done

load_pid1_env() {
    local var="$1"
    [ -n "${!var:-}" ] && return 0
    [ -r /proc/1/environ ] || return 0
    local val
    val=$(tr '\0' '\n' < /proc/1/environ 2>/dev/null | awk -F= -v k="$var" '$1 == k { sub(/^[^=]*=/, ""); print; exit }')
    if [ -n "$val" ]; then
        printf -v "$var" '%s' "$val"
        export "${var?}"
    fi
}

for _v in HF_TOKEN HUGGINGFACE_TOKEN HUGGING_FACE_HUB_TOKEN GITHUB_TOKEN GH_TOKEN VOL_ROOT MODEL_PROFILES; do
    load_pid1_env "$_v"
done

[ -n "$MODEL_PROFILES_ARG" ] && MODEL_PROFILES="$MODEL_PROFILES_ARG"
MODEL_PROFILES="${MODEL_PROFILES:-core,mmh3}"

expand_profiles() {
    local raw_csv="$1"
    local out=()
    local seen=" "
    local raw_p p sub
    IFS=',' read -ra _parts <<< "$raw_csv"
    for raw_p in "${_parts[@]}"; do
        p="$(echo "$raw_p" | xargs)"
        [ -z "$p" ] && continue
        case "$p" in
            qwen-all) _expanded=("qwen21" "krea2" "pimpmypony") ;;
            *)        _expanded=("$p") ;;
        esac
        for sub in "${_expanded[@]}"; do
            if [[ "$seen" != *" $sub "* ]]; then
                seen="${seen}${sub} "
                out+=("$sub")
            fi
        done
    done
    local IFS=','
    echo "${out[*]}"
}

EXPANDED_PROFILES="$(expand_profiles "$MODEL_PROFILES")"
[ -n "$EXPANDED_PROFILES" ] || EXPANDED_PROFILES="$MODEL_PROFILES"

HF_TOKEN="${HF_TOKEN:-${HUGGINGFACE_TOKEN:-${HUGGING_FACE_HUB_TOKEN:-}}}"
GITHUB_TOKEN="${GITHUB_TOKEN:-${GH_TOKEN:-}}"

if [ -n "$VOL_ROOT_ARG" ]; then
    VOL_ROOT="$VOL_ROOT_ARG"
elif [ -n "${VOL_ROOT:-}" ] && [ -d "$VOL_ROOT" ]; then
    :
elif [ -d "$SCRIPT_DIR/models" ] || [ "$SCRIPT_DIR" = "/workspace" ] || [ "$SCRIPT_DIR" = "/runpod-volume" ]; then
    VOL_ROOT="$SCRIPT_DIR"
elif [ -d /workspace ]; then
    VOL_ROOT="/workspace"
elif [ -d /runpod-volume ]; then
    VOL_ROOT="/runpod-volume"
else
    VOL_ROOT="$SCRIPT_DIR"
fi

if [ ! -d "$VOL_ROOT" ]; then
    echo "error: volume root '$VOL_ROOT' does not exist" >&2
    exit 1
fi

M="$VOL_ROOT/models"
ETAG_DB="$M/.manifest.etags"

echo "=================================================================="
echo " runpod-forgehub — Network Volume Model Updater & Output Cleaner"
echo "=================================================================="
echo " Volume root : $VOL_ROOT"
echo " Profiles    : $EXPANDED_PROFILES"
echo " Free space  : $(df -h "$VOL_ROOT" | awk 'NR==2{print $4" free of "$2" ("$5" used)"}')"
echo " Mode        : $([ "$DRY_RUN" = 1 ] && echo "DRY-RUN" || echo "LIVE")$([ "$CLEAN_OUTPUTS_ONLY" = 1 ] && echo " (outputs-only)" || true)"
echo "=================================================================="

bootstrap_tools() {
    local need_pkgs=()
    command -v curl >/dev/null 2>&1 || need_pkgs+=(curl ca-certificates)
    if [ "$CLEAN_OUTPUTS_ONLY" = 0 ] && [ "$DRY_RUN" = 0 ]; then
        command -v aria2c >/dev/null 2>&1 || need_pkgs+=(aria2)
    fi
    [ "${#need_pkgs[@]}" -eq 0 ] && return 0
    [ "$NO_INSTALL" = 1 ] && return 0
    if [ "$(id -u)" = "0" ] && command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get update -qq && \
            DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${need_pkgs[@]}" || true
    fi
}

gh_fetch() {
    local url="$1" dest="$2"
    local hdr=()
    [ -n "$GITHUB_TOKEN" ] && hdr=(-H "Authorization: Bearer $GITHUB_TOKEN")
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --max-time 60 -H "User-Agent: runpod-forgehub-updater" "${hdr[@]}" -o "$dest" "$url"
    elif command -v wget >/dev/null 2>&1; then
        local whdr=()
        [ -n "$GITHUB_TOKEN" ] && whdr=(--header="Authorization: Bearer $GITHUB_TOKEN")
        wget -q --timeout=60 "${whdr[@]}" -O "$dest" "$url"
    else
        return 1
    fi
}

get_saved_etag() {
    local rel="$1"
    [ -f "$ETAG_DB" ] || return 0
    awk -F'\t' -v k="$rel" '$1 == k { print $2; exit }' "$ETAG_DB"
}

save_etag() {
    local rel="$1" etag="$2" size="$3"
    [ -z "$etag" ] && return 0
    mkdir -p "$M"
    local tmp="$ETAG_DB.tmp.$$"
    if [ -f "$ETAG_DB" ]; then
        awk -F'\t' -v k="$rel" '$1 != k' "$ETAG_DB" > "$tmp" 2>/dev/null || true
    else
        : > "$tmp"
    fi
    printf '%s\t%s\t%s\n' "$rel" "$etag" "$size" >> "$tmp"
    mv -f "$tmp" "$ETAG_DB"
}

probe_remote() {
    local url="$1"
    REMOTE_SIZE=""
    REMOTE_ETAG=""
    command -v curl >/dev/null 2>&1 || return 1
    local hdr=()
    if [[ "$url" =~ ^https://huggingface\.co/ ]] && [ -n "$HF_TOKEN" ]; then
        hdr=(-H "Authorization: Bearer $HF_TOKEN")
    fi
    local raw
    raw=$(curl -sS -IL --max-time 30 "${hdr[@]}" "$url" 2>/dev/null | tr -d '\r') || return 1
    REMOTE_SIZE=$(printf '%s\n' "$raw" | awk -F': *' 'tolower($1)=="x-linked-size" {val=$2} END{print val}')
    REMOTE_ETAG=$(printf '%s\n' "$raw" | awk -F': *' 'tolower($1)=="x-linked-etag" {gsub(/"/, "", $2); val=$2} END{print val}')
    [ -z "$REMOTE_SIZE" ] && REMOTE_SIZE=$(printf '%s\n' "$raw" | awk -F': *' 'tolower($1)=="content-length" {val=$2} END{print val}')
    [ -z "$REMOTE_ETAG" ] && REMOTE_ETAG=$(printf '%s\n' "$raw" | awk -F': *' 'tolower($1)=="etag" {gsub(/"/, "", $2); val=$2} END{print val}')
    [[ "$REMOTE_SIZE" =~ ^[0-9]+$ ]] && [ "$REMOTE_SIZE" -gt 0 ] || REMOTE_SIZE=""
    return 0
}

download_model() {
    local url="$1" dest="$2" expected_size="${3:-}"
    local dir name ok=0 dl_start_ts
    dl_start_ts=$(date +%s)
    dir="$(dirname "$dest")"
    name="$(basename "$dest")"
    mkdir -p "$dir"
    local is_hf=0
    [[ "$url" =~ ^https://huggingface\.co/ ]] && is_hf=1

    if command -v aria2c >/dev/null 2>&1; then
        local aria_hdr=()
        [ "$is_hf" = 1 ] && [ -n "$HF_TOKEN" ] && aria_hdr=(--header="Authorization: Bearer $HF_TOKEN")
        if aria2c -x 16 -s 16 -k 1M --continue=true --file-allocation=none \
            --allow-overwrite=true --auto-file-renaming=false --max-tries=5 --retry-wait=3 --timeout=60 \
            --summary-interval=15 --console-log-level=warn \
            "${aria_hdr[@]}" -d "$dir" -o "$name.tmp" "$url" && [ -f "$dest.tmp" ]; then
            ok=1
        fi
    fi
    if [ "$ok" = 0 ] && command -v curl >/dev/null 2>&1; then
        local curl_hdr=()
        [ "$is_hf" = 1 ] && [ -n "$HF_TOKEN" ] && curl_hdr=(-H "Authorization: Bearer $HF_TOKEN")
        if curl -fSL -C - --retry 5 --retry-delay 3 --connect-timeout 30 \
            "${curl_hdr[@]}" -o "$dest.tmp" "$url" && [ -f "$dest.tmp" ]; then
            ok=1
        fi
    fi
    if [ "$ok" = 0 ]; then
        local dl_elapsed=$(( $(date +%s) - dl_start_ts ))
        echo "  FAILED: $name (after $(format_duration "$dl_elapsed"))" >&2
        return 1
    fi
    if [ -n "$expected_size" ]; then
        local got_size
        got_size=$(stat -c%s "$dest.tmp" 2>/dev/null || echo 0)
        if [ "$got_size" != "$expected_size" ]; then
            local dl_elapsed=$(( $(date +%s) - dl_start_ts ))
            echo "  FAILED: $name size mismatch (got $got_size, expected $expected_size, after $(format_duration "$dl_elapsed"))" >&2
            return 1
        fi
    fi
    mv -f "$dest.tmp" "$dest"
    local dl_elapsed=$(( $(date +%s) - dl_start_ts ))
    local final_size
    final_size=$(stat -c%s "$dest" 2>/dev/null || echo 0)
    if [ "$dl_elapsed" -gt 0 ] && [ "$final_size" -gt 0 ]; then
        local avg_mbps
        avg_mbps=$(awk -v b="$final_size" -v s="$dl_elapsed" 'BEGIN { printf "%.2f", (b / 1048576) / s }')
        echo "  DONE: $name ($(human_bytes "$final_size")) in $(format_duration "$dl_elapsed") [avg ${avg_mbps} MB/s]"
    else
        echo "  DONE: $name ($(human_bytes "$final_size")) in $(format_duration "$dl_elapsed")"
    fi
    return 0
}

human_bytes() {
    awk -v b="${1:-0}" 'BEGIN {
        split("B KB MB GB TB", u, " "); i = 1
        while (b >= 1024 && i < 5) { b /= 1024; i++ }
        printf "%.2f %s", b, u[i]
    }'
}

format_duration() {
    local s="${1:-0}"
    local h=$((s / 3600))
    local m=$(((s % 3600) / 60))
    local sec=$((s % 60))
    if [ "$h" -gt 0 ]; then
        printf '%dh %02dm %02ds' "$h" "$m" "$sec"
    elif [ "$m" -gt 0 ]; then
        printf '%dm %02ds' "$m" "$sec"
    else
        printf '%ds' "$sec"
    fi
}

bootstrap_tools

sync_models() {
    local sync_start_ts
    sync_start_ts=$(date +%s)
    local manifest_raw="/tmp/runpod-forgehub-manifest-raw.$$.txt"
    local manifest_active="/tmp/runpod-forgehub-manifest.$$.txt"
    : > "$manifest_raw"
    : > "$manifest_active"
    mkdir -p "$VOL_ROOT/manifests"

    IFS=',' read -ra PROFILES <<< "$EXPANDED_PROFILES"
    for p in "${PROFILES[@]}"; do
        [ -z "$p" ] && continue
        local p_local="$VOL_ROOT/manifests/${p}.txt"
        local p_tmp="/tmp/manifest-${p}.$$.txt"
        local loaded=0
        if [ "$USE_LOCAL" = 0 ]; then
            local p_url="https://raw.githubusercontent.com/${REPO}/${BRANCH}/manifests/${p}.txt"
            if gh_fetch "$p_url" "$p_tmp" && [ -s "$p_tmp" ]; then
                sed -i 's/\r$//' "$p_tmp" 2>/dev/null || true
                cat "$p_tmp" >> "$manifest_raw"
                printf '\n' >> "$manifest_raw"
                [ "$DRY_RUN" = 0 ] && cp -f "$p_tmp" "$p_local" 2>/dev/null || true
                loaded=1
            fi
            rm -f "$p_tmp"
        fi
        if [ "$loaded" = 0 ] && [ -f "$p_local" ]; then
            cat "$p_local" >> "$manifest_raw"
            printf '\n' >> "$manifest_raw"
            loaded=1
        fi
        if [ "$loaded" = 0 ]; then
            echo "[manifest] warning: profile '$p' not found remotely or locally" >&2
        fi
    done

    awk -F'\t' '!/^[[:space:]]*(#|$)/ && !seen[$1 "\t" $2]++' "$manifest_raw" > "$manifest_active"
    rm -f "$manifest_raw"

    if [ ! -s "$manifest_active" ]; then
        rm -f "$manifest_active"
        echo "error: no active profile manifests resolved for '$EXPANDED_PROFILES'" >&2
        return 1
    fi

    if [ "$DRY_RUN" = 0 ] && command -v flock >/dev/null 2>&1; then
        exec 9>"$VOL_ROOT/.populate.lock"
        flock 9
    fi

    if [ "$NO_GC" = 0 ]; then
        local dep_file="$VOL_ROOT/models-deprecated.txt"
        local dep_tmp="/tmp/models-deprecated.$$.txt"
        if [ "$USE_LOCAL" = 0 ]; then
            local dep_url="https://raw.githubusercontent.com/${REPO}/${BRANCH}/models-deprecated.txt"
            if gh_fetch "$dep_url" "$dep_tmp" && [ -s "$dep_tmp" ]; then
                sed -i 's/\r$//' "$dep_tmp" 2>/dev/null || true
                [ "$DRY_RUN" = 0 ] && cp -f "$dep_tmp" "$dep_file" 2>/dev/null || true
                dep_file="$dep_tmp"
            else
                rm -f "$dep_tmp"
            fi
        fi
        if [ -f "$dep_file" ]; then
            while IFS=$'\t' read -r sub name; do
                case "$sub" in ''|\#*) continue;; esac
                local d_path="$M/$sub/$name"
                if [ -f "$d_path" ]; then
                    if [ "$DRY_RUN" = 1 ]; then
                        echo "[GC]     WOULD REMOVE deprecated $sub/$name"
                    else
                        local sz
                        sz=$(du -h "$d_path" | awk '{print $1}')
                        rm -f "$d_path"
                        echo "[GC]     removed deprecated $sub/$name (freed $sz)"
                    fi
                fi
            done < "$dep_file"
        fi
        rm -f "$dep_tmp"
    fi

    mkdir -p "$M"
    local total done_n=0 c_dl=0 c_upd=0 c_ok=0 c_fail=0
    total=$(grep -vc '^\s*\(#\|$\)' "$manifest_active" || true)

    while IFS=$'\t' read -r sub name url; do
        case "$sub" in ''|\#*) continue;; esac
        done_n=$((done_n + 1))
        local rel="$sub/$name"
        local dest="$M/$rel"
        if [ ! -f "$dest" ]; then
            echo "[$done_n/$total] MISSING  $rel"
            [ "$DRY_RUN" = 1 ] && { c_dl=$((c_dl + 1)); continue; }
            probe_remote "$url" || true
            if download_model "$url" "$dest" "$REMOTE_SIZE"; then
                save_etag "$rel" "$REMOTE_ETAG" "${REMOTE_SIZE:-$(stat -c%s "$dest" 2>/dev/null || echo 0)}"
                c_dl=$((c_dl + 1))
            else
                c_fail=$((c_fail + 1))
            fi
            continue
        fi
        if [ "$MISSING_ONLY" = 1 ]; then
            echo "[$done_n/$total] OK       $rel (present)"
            c_ok=$((c_ok + 1))
            continue
        fi
        local local_size saved_etag reason=""
        local_size=$(stat -c%s "$dest" 2>/dev/null || echo 0)
        saved_etag=$(get_saved_etag "$rel")
        if probe_remote "$url"; then
            if [ -n "$REMOTE_SIZE" ] && [ "$local_size" != "$REMOTE_SIZE" ]; then
                reason="size mismatch (local=${local_size}, remote=${REMOTE_SIZE})"
            elif [ -n "$REMOTE_ETAG" ] && [ -n "$saved_etag" ] && [ "$saved_etag" != "$REMOTE_ETAG" ]; then
                reason="remote etag changed"
            fi
            if [ -n "$reason" ]; then
                echo "[$done_n/$total] UPDATE   $rel — $reason"
                [ "$DRY_RUN" = 1 ] && { c_upd=$((c_upd + 1)); continue; }
                if download_model "$url" "$dest" "$REMOTE_SIZE"; then
                    save_etag "$rel" "$REMOTE_ETAG" "${REMOTE_SIZE:-$(stat -c%s "$dest" 2>/dev/null || echo 0)}"
                    c_upd=$((c_upd + 1))
                else
                    c_fail=$((c_fail + 1))
                fi
            else
                echo "[$done_n/$total] OK       $rel"
                c_ok=$((c_ok + 1))
            fi
        else
            echo "[$done_n/$total] WARN     $rel (HEAD check failed)"
            c_ok=$((c_ok + 1))
        fi
    done < "$manifest_active"

    if [ "$PRUNE_MODELS" = 1 ] && [ -d "$M" ]; then
        while IFS= read -r -d '' f; do
            local rel="${f#$M/}"
            case "$rel" in
                .trash/*|.manifest.etags|tensorrt/*|onnx/*|*.tmp|*/.tmp_hf_*/*|.tmp_hf_*/*) continue ;;
            esac
            if ! awk -F'\t' -v r="$rel" '($1 "/" $2) == r { found=1; exit } END { exit !found }' "$manifest_active"; then
                if [ "$DRY_RUN" = 1 ]; then
                    echo "[PRUNE]  WOULD MOVE $rel -> models/.trash/$rel"
                else
                    mkdir -p "$(dirname "$M/.trash/$rel")"
                    mv -f "$f" "$M/.trash/$rel"
                    echo "[PRUNE]  moved $rel -> models/.trash/$rel"
                fi
            fi
        done < <(find "$M" -type f -print0 2>/dev/null)
    fi

    rm -f "$manifest_active"
    local sync_elapsed=$(( $(date +%s) - sync_start_ts ))
    echo "── Summary: ok=$c_ok downloaded=$c_dl updated=$c_upd failed=$c_fail elapsed=$(format_duration "$sync_elapsed") ──"
    [ "$c_fail" -eq 0 ]
}

clean_cache() {
    for target in "$M/.trash" "$VOL_ROOT/.xet_cache"; do
        if [ -d "$target" ]; then
            if [ "$DRY_RUN" = 1 ]; then
                echo "[CACHE]  WOULD REMOVE $target"
            else
                rm -rf "$target"
                echo "[CACHE]  removed $target"
            fi
        fi
    done
    if [ -d "$M" ]; then
        while IFS= read -r -d '' d; do
            if [ "$DRY_RUN" = 1 ]; then
                echo "[CACHE]  WOULD REMOVE $d"
            else
                rm -rf "$d"
                echo "[CACHE]  removed $d"
            fi
        done < <(find "$M" -mindepth 2 -type d -name '.tmp_hf_*' -print0 2>/dev/null)
    fi
}

rc=0
if [ "$CLEAN_OUTPUTS_ONLY" = 0 ]; then
    sync_models || rc=$?
fi
if [ "$CLEAN_CACHE" = 1 ]; then
    clean_cache
fi
echo "=== update-models.sh finished (rc=${rc}) — total elapsed: $(format_duration $(( $(date +%s) - SCRIPT_START_TS ))) ==="
exit "$rc"
