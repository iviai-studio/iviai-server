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
#   MANIFEST_REPO    GitHub repo (default: iviai-studio/iviai-server)
#   MANIFEST_BRANCH  GitHub branch or tag (default: main)
set -uo pipefail
SCRIPT_START_TS=$(date +%s)

REPO="${MANIFEST_REPO:-iviai-studio/iviai-server}"
BRANCH="${MANIFEST_BRANCH:-main}"
MODEL_PROFILES_ARG=""
MODEL_PROFILES="${MODEL_PROFILES:-}"
SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

OLD_MODEL_PROFILES_SET=0
[ -n "${MODEL_PROFILES:-}" ] && OLD_MODEL_PROFILES_SET=1
INCLUDE_FILES_ARG=""
INCLUDE_FILES="${INCLUDE_FILES:-}"
SKIP_TRT_MODE="${SKIP_TRT:-0}"
TRT_COMPAT_SM="${TRT_COMPAT_SM:-12.0}"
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
  --profiles <csv>         Comma-separated model profiles (default: core,mmh3; supports qwen-all, all)
  --include-files <arg>    File path or comma-separated <subdir>/<filename> entries to sync selectively
  --skip-trt               Skip prebuilt TensorRT (.trt / tensorrt/*) entries
  --skip-trt-auto          Skip .trt entries when detected GPU compute_cap is not in TRT_COMPAT_SM (default: 12.0)
  --dry-run                Show what would be downloaded, updated, or removed
  --missing-only           Only download missing models (skip HEAD update checks)
  --local                  Use local manifests/<profile>.txt on the volume
  --branch <ref>           GitHub branch or tag (default: main)
  --repo <owner/repo>      GitHub repository (default: iviai-studio/iviai-server)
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
  --vol-root <path>        Override Network Volume / storage root path
  -h, --help               Show this help message
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --profiles)           shift; MODEL_PROFILES_ARG="${1:-}" ;;
        --include-files)      shift; INCLUDE_FILES_ARG="${1:-}" ;;
        --skip-trt)           SKIP_TRT_MODE="1" ;;
        --skip-trt-auto)      SKIP_TRT_MODE="auto" ;;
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

PID1_VOL_ROOT_BEFORE="${VOL_ROOT:-}"
for _v in HF_TOKEN HUGGINGFACE_TOKEN HUGGING_FACE_HUB_TOKEN GITHUB_TOKEN GH_TOKEN VOL_ROOT MODEL_PROFILES INCLUDE_FILES SKIP_TRT; do
    load_pid1_env "$_v"
done
[ -n "${MODEL_PROFILES:-}" ] && OLD_MODEL_PROFILES_SET=1
[ -n "$INCLUDE_FILES_ARG" ] && INCLUDE_FILES="$INCLUDE_FILES_ARG"
[ "$SKIP_TRT_MODE" = "0" ] && [ -n "${SKIP_TRT:-}" ] && SKIP_TRT_MODE="$SKIP_TRT"

[ -n "$MODEL_PROFILES_ARG" ] && MODEL_PROFILES="$MODEL_PROFILES_ARG"
if [ -n "$INCLUDE_FILES" ] && [ -z "$MODEL_PROFILES_ARG" ] && [ "$OLD_MODEL_PROFILES_SET" = 0 ]; then
    MODEL_PROFILES="all"
else
    MODEL_PROFILES="${MODEL_PROFILES:-core,mmh3}"
fi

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
            all)      _expanded=("core" "mmh3" "qwen21" "krea2" "pimpmypony" "ltx25") ;;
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

EXPLICIT_VOL_ROOT=0
if [ -n "$VOL_ROOT_ARG" ]; then
    VOL_ROOT="$VOL_ROOT_ARG"
    EXPLICIT_VOL_ROOT=1
elif [ -n "$PID1_VOL_ROOT_BEFORE" ] || [ -n "${VOL_ROOT:-}" ]; then
    EXPLICIT_VOL_ROOT=1
elif [ -d "$SCRIPT_DIR/models" ] || [ "$SCRIPT_DIR" = "/workspace" ] || [ "$SCRIPT_DIR" = "/runpod-volume" ]; then
    VOL_ROOT="$SCRIPT_DIR"
elif [ -d /workspace ]; then
    VOL_ROOT="/workspace"
elif [ -d /runpod-volume ]; then
    VOL_ROOT="/runpod-volume"
elif [ -d /content/iviai ]; then
    VOL_ROOT="/content/iviai"
else
    VOL_ROOT="$SCRIPT_DIR"
fi

if [ ! -d "$VOL_ROOT" ]; then
    if [ "$EXPLICIT_VOL_ROOT" = 1 ] && [ "$DRY_RUN" = 0 ]; then
        mkdir -p "$VOL_ROOT" || {
            echo "error: failed to create volume root '$VOL_ROOT'" >&2
            exit 1
        }
    else
        echo "error: volume root '$VOL_ROOT' does not exist" >&2
        exit 1
    fi
fi

M="$VOL_ROOT/models"
ETAG_DB="$M/.manifest.etags"
PREP_STATUS="${PREP_STATUS:-}"

write_prep_status() {
    [ -n "$PREP_STATUS" ] || return 0
    local status="$1"
    local err_msg="${2:-}"
    local total_n="${3:-0}"
    local ok_n="${4:-0}"
    local skip_n="${5:-0}"
    local fail_n="${6:-0}"
    local failed_list="${7:-}"
    local stage="${8:-models_download}"
    local current_file="${9:-}"
    local file_index="${10:-0}"
    local dl_bytes="${11:-0}"
    local tot_bytes="${12:-0}"
    if command -v python3 >/dev/null 2>&1; then
        python3 - "$PREP_STATUS" "$status" "$VOL_ROOT" "$EXPANDED_PROFILES" "$total_n" "$ok_n" "$skip_n" "$fail_n" "$err_msg" "$failed_list" "$stage" "$current_file" "$file_index" "$dl_bytes" "$tot_bytes" << 'PY' || true
import json, os, sys, time
(
    path, status, vol_root, profiles, total_n, ok_n, skip_n, fail_n,
    err_msg, failed_raw, stage, current_file, file_index, dl_bytes, tot_bytes,
) = sys.argv[1:16]
failed_models = [x for x in failed_raw.split("\n") if x.strip()]
payload = {
    "status": status,
    "stage": stage,
    "vol_root": vol_root,
    "profiles": [p.strip() for p in profiles.split(",") if p.strip()],
    "total": int(total_n),
    "downloaded": int(ok_n),
    "skipped": int(skip_n),
    "failed": int(fail_n),
    "failed_models": failed_models,
    "current_file": current_file or None,
    "file_index": int(file_index),
    "file_count": int(total_n),
    "downloaded_bytes": int(dl_bytes),
    "total_bytes": int(tot_bytes),
    "error": err_msg or None,
    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f)
os.replace(tmp, path)
PY
    fi
}

echo "=================================================================="
echo " iviai-server — Network Volume Model Updater & Output Cleaner"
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
        curl -fsSL --max-time 60 -H "User-Agent: iviai-server-updater" "${hdr[@]}" -o "$dest" "$url"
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

_json_escape() {
    local s="${1:-}"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//$'\n'/ }"
    s="${s//$'\r'/ }"
    printf '%s' "$s"
}

emit_event() {
    printf '[IVIAI_EVENT] %s\n' "$1"
}

_classify_dl_error() {
    local err_file="$1"
    local raw=""
    [ -f "$err_file" ] && raw=$(cat "$err_file" 2>/dev/null || true)
    if printf '%s' "$raw" | grep -qiE "No space left on device|ENOSPC|disk full|not enough space"; then
        printf 'Disco cheio no volume (No space left on device)'
    elif printf '%s' "$raw" | grep -qiE "status=401|HTTP/[0-9.]+ 401|error: 401|returned error: 401"; then
        printf 'HTTP 401 Unauthorized — verifique HF_TOKEN nas Configurações'
    elif printf '%s' "$raw" | grep -qiE "status=403|HTTP/[0-9.]+ 403|error: 403|returned error: 403"; then
        printf 'HTTP 403 Forbidden — verifique HF_TOKEN ou aceite a licença do modelo'
    elif printf '%s' "$raw" | grep -qiE "status=404|HTTP/[0-9.]+ 404|error: 404|returned error: 404"; then
        printf 'HTTP 404 Not Found — URL ou manifest desatualizado'
    elif printf '%s' "$raw" | grep -qiE "status=429|HTTP/[0-9.]+ 429|error: 429|Too Many Requests"; then
        printf 'HTTP 429 Rate Limit — configure HF_TOKEN nas Configurações'
    elif printf '%s' "$raw" | grep -qiE "timed out|Timeout|Operation too slow|Connection reset"; then
        printf 'Timeout / queda de conexão durante o download'
    elif printf '%s' "$raw" | grep -qiE "Could not resolve|Name or service not known"; then
        printf 'Erro de DNS / rede ao acessar o servidor'
    else
        local last_line
        last_line=$(printf '%s\n' "$raw" | grep -v '^[[:space:]]*$' | tail -n 1 | cut -c1-140)
        if [ -n "$last_line" ]; then
            printf '%s' "$last_line"
        else
            printf 'Falha desconhecida no download'
        fi
    fi
}

LAST_DL_ERROR=""

download_model() {
    local url="$1" dest="$2" expected_size="${3:-}"
    local dir name ok=0 dl_start_ts err_file="/tmp/iviai-dl-err.$$"
    LAST_DL_ERROR=""
    dl_start_ts=$(date +%s)
    dir="$(dirname "$dest")"
    name="$(basename "$dest")"
    mkdir -p "$dir"
    local is_hf=0
    [[ "$url" =~ ^https://huggingface\.co/ ]] && is_hf=1
    : > "$err_file"

    if command -v aria2c >/dev/null 2>&1; then
        local aria_hdr=()
        [ "$is_hf" = 1 ] && [ -n "$HF_TOKEN" ] && aria_hdr=(--header="Authorization: Bearer $HF_TOKEN")
        if aria2c -x 16 -s 16 -k 1M --continue=true --file-allocation=none \
            --allow-overwrite=true --auto-file-renaming=false --max-tries=5 --retry-wait=3 --timeout=60 \
            --summary-interval=15 --download-result=hide --console-log-level=error \
            "${aria_hdr[@]}" -d "$dir" -o "$name.tmp" "$url" 2>"$err_file" && [ -f "$dest.tmp" ]; then
            ok=1
        fi
    fi
    if [ "$ok" = 0 ] && command -v curl >/dev/null 2>&1; then
        local curl_hdr=()
        [ "$is_hf" = 1 ] && [ -n "$HF_TOKEN" ] && curl_hdr=(-H "Authorization: Bearer $HF_TOKEN")
        if curl -fsSL -C - --retry 5 --retry-delay 3 --connect-timeout 30 \
            "${curl_hdr[@]}" -o "$dest.tmp" "$url" 2>>"$err_file" && [ -f "$dest.tmp" ]; then
            ok=1
        fi
    fi
    if [ "$ok" = 0 ]; then
        local dl_elapsed=$(( $(date +%s) - dl_start_ts ))
        LAST_DL_ERROR="$(_classify_dl_error "$err_file")"
        rm -f "$err_file"
        echo "  FAILED: $name — ${LAST_DL_ERROR} (after $(format_duration "$dl_elapsed"))" >&2
        return 1
    fi
    rm -f "$err_file"
    if [ -n "$expected_size" ]; then
        local got_size
        got_size=$(stat -c%s "$dest.tmp" 2>/dev/null || echo 0)
        if [ "$got_size" != "$expected_size" ]; then
            local dl_elapsed=$(( $(date +%s) - dl_start_ts ))
            LAST_DL_ERROR="Tamanho incompleto (recebido $(human_bytes "$got_size"), esperado $(human_bytes "$expected_size"))"
            echo "  FAILED: $name — ${LAST_DL_ERROR} (after $(format_duration "$dl_elapsed"))" >&2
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
    local manifest_raw="/tmp/iviai-server-manifest-raw.$$.txt"
    local manifest_active="/tmp/iviai-server-manifest.$$.txt"
    : > "$manifest_raw"
    : > "$manifest_active"
    [ "$DRY_RUN" = 0 ] && mkdir -p "$VOL_ROOT/manifests" || true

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
        if [ "$loaded" = 0 ]; then
            for cand in "$p_local" "${MANIFESTS_DIR:-}/$p.txt" "$SCRIPT_DIR/manifests/$p.txt" "/opt/serverless/manifests/$p.txt"; do
                if [ -n "$cand" ] && [ -f "$cand" ]; then
                    cat "$cand" >> "$manifest_raw"
                    printf '\n' >> "$manifest_raw"
                    loaded=1
                    break
                fi
            done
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
        write_prep_status "error" "no active profile manifests resolved for '$EXPANDED_PROFILES'" 0 0 0 0 "" "error"
        return 1
    fi

    # Optional TensorRT skip filtering (default SKIP_TRT=0 preserves Blackwell Pod/Maintenance behavior).
    local effective_skip_trt=0
    case "$(printf '%s' "$SKIP_TRT_MODE" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on)
            effective_skip_trt=1
            echo "[SKIP-TRT] skipping prebuilt TensorRT (.trt / tensorrt/*) entries (--skip-trt)"
            ;;
        auto)
            if command -v nvidia-smi >/dev/null 2>&1; then
                local gpu_cc=""
                gpu_cc=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -n1 | tr -d '[:space:]' || true)
                if [ -n "$gpu_cc" ]; then
                    local cc_match=0
                    local _c
                    IFS=',' read -ra _compat_sms <<< "$TRT_COMPAT_SM"
                    for _c in "${_compat_sms[@]}"; do
                        _c="$(echo "$_c" | xargs)"
                        if [ -n "$_c" ] && [ "$gpu_cc" = "$_c" ]; then
                            cc_match=1
                            break
                        fi
                    done
                    if [ "$cc_match" = 0 ]; then
                        effective_skip_trt=1
                        echo "[SKIP-TRT] GPU compute_cap=${gpu_cc} not in TRT_COMPAT_SM=${TRT_COMPAT_SM} — skipping .trt entries"
                    else
                        echo "[SKIP-TRT] GPU compute_cap=${gpu_cc} matches TRT_COMPAT_SM=${TRT_COMPAT_SM} — keeping .trt entries"
                    fi
                fi
            fi
            ;;
    esac

    if [ "$effective_skip_trt" = 1 ]; then
        local manifest_notrt="/tmp/iviai-server-manifest-notrt.$$.txt"
        while IFS=$'\t' read -r sub name url; do
            case "$sub" in ''|\#*) continue;; esac
            if [[ "$sub" == "tensorrt" || "$sub" == tensorrt/* || "$name" == *.trt ]]; then
                echo "[SKIP-TRT] skipped ${sub}/${name}"
            else
                printf '%s\t%s\t%s\n' "$sub" "$name" "$url" >> "$manifest_notrt"
            fi
        done < "$manifest_active"
        if [ -f "$manifest_notrt" ]; then
            mv -f "$manifest_notrt" "$manifest_active"
        else
            : > "$manifest_active"
        fi
    fi

    # Optional granular file inclusion filter (--include-files <file_or_csv>).
    if [ -n "$INCLUDE_FILES" ]; then
        local manifest_filt="/tmp/iviai-server-manifest-filt.$$.txt"
        python3 - "$INCLUDE_FILES" "$manifest_active" "$manifest_filt" << 'PY' || true
import os, sys

spec, src_path, dst_path = sys.argv[1:4]
wanted = []
seen_w = set()
if os.path.isfile(spec):
    with open(spec, "r", encoding="utf-8") as f:
        raw_items = f.read().splitlines()
else:
    raw_items = spec.split(",")

for raw in raw_items:
    item = raw.strip()
    if not item or item.startswith("#"):
        continue
    if "\t" in item:
        parts = [p.strip() for p in item.split("\t") if p.strip()]
        norm = "/".join(parts[:2]) if len(parts) >= 2 else parts[0]
    else:
        norm = item.replace("\\", "/").lstrip("/")
    norm = "/".join(seg for seg in norm.split("/") if seg)
    if norm and norm not in seen_w:
        seen_w.add(norm)
        wanted.append(norm)

wanted_set = set(wanted)
matched = set()
with open(src_path, "r", encoding="utf-8") as src, open(dst_path, "w", encoding="utf-8") as dst:
    for line in src:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = line.rstrip("\r\n").split("\t")
        if len(parts) < 3:
            continue
        rel = f"{parts[0]}/{parts[1]}"
        if rel in wanted_set:
            dst.write("\t".join(parts[:3]) + "\n")
            matched.add(rel)

for missing in wanted:
    if missing not in matched:
        print(f"[include-files] warning: requested entry '{missing}' not found in active manifests", file=sys.stderr)
PY
        if [ -f "$manifest_filt" ]; then
            mv -f "$manifest_filt" "$manifest_active"
        else
            rm -f "$manifest_filt"
            : > "$manifest_active"
        fi
        if [ ! -s "$manifest_active" ]; then
            rm -f "$manifest_active"
            echo "error: no manifest entries matched --include-files '${INCLUDE_FILES}'" >&2
            write_prep_status "error" "no manifest entries matched --include-files '${INCLUDE_FILES}'" 0 0 0 0 "" "error"
            return 1
        fi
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
        if [ ! -f "$dep_file" ] && [ -f "$SCRIPT_DIR/models-deprecated.txt" ]; then
            dep_file="$SCRIPT_DIR/models-deprecated.txt"
        elif [ ! -f "$dep_file" ] && [ -f "/opt/serverless/models-deprecated.txt" ]; then
            dep_file="/opt/serverless/models-deprecated.txt"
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

    [ "$DRY_RUN" = 0 ] && mkdir -p "$M" || true
    local total done_n=0 c_dl=0 c_upd=0 c_ok=0 c_fail=0 failed_list=""
    local dl_bytes=0 tot_bytes=0
    total=$(grep -vc '^\s*\(#\|$\)' "$manifest_active" || true)
    total="${total:-0}"
    emit_event "{\"event\":\"start\",\"total\":${total},\"profiles\":\"$(_json_escape "$EXPANDED_PROFILES")\"}"
    [ "$DRY_RUN" = 0 ] && write_prep_status "downloading" "" "$total" 0 0 0 "" "models_download" "" 0 0 0

    while IFS=$'\t' read -r sub name url; do
        case "$sub" in ''|\#*) continue;; esac
        done_n=$((done_n + 1))
        local rel="$sub/$name"
        local dest="$M/$rel"
        if [ ! -f "$dest" ]; then
            local resuming=false
            [ -f "$dest.tmp" ] && resuming=true
            if [ "$resuming" = true ]; then
                echo "[$done_n/$total] RESUMING $rel"
            else
                echo "[$done_n/$total] MISSING  $rel"
            fi
            [ "$DRY_RUN" = 1 ] && { c_dl=$((c_dl + 1)); continue; }
            emit_event "{\"event\":\"downloading\",\"index\":${done_n},\"total\":${total},\"downloaded\":$((c_dl + c_upd)),\"skipped\":${c_ok},\"failed\":${c_fail},\"file\":\"$(_json_escape "$rel")\",\"resuming\":${resuming}}"
            probe_remote "$url" || true
            if [ -n "${REMOTE_SIZE:-}" ]; then
                tot_bytes=$((tot_bytes + REMOTE_SIZE))
            fi
            write_prep_status "downloading" "" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "models_download" "$rel" "$done_n" "$dl_bytes" "$tot_bytes"
            if download_model "$url" "$dest" "$REMOTE_SIZE"; then
                local got_sz
                got_sz=$(stat -c%s "$dest" 2>/dev/null || echo 0)
                dl_bytes=$((dl_bytes + got_sz))
                [ -z "${REMOTE_SIZE:-}" ] && tot_bytes=$((tot_bytes + got_sz))
                save_etag "$rel" "$REMOTE_ETAG" "${REMOTE_SIZE:-$got_sz}"
                c_dl=$((c_dl + 1))
                emit_event "{\"event\":\"progress\",\"index\":${done_n},\"total\":${total},\"downloaded\":$((c_dl + c_upd)),\"skipped\":${c_ok},\"failed\":${c_fail},\"file\":\"$(_json_escape "$rel")\"}"
                write_prep_status "downloading" "" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "models_download" "$rel" "$done_n" "$dl_bytes" "$tot_bytes"
            else
                c_fail=$((c_fail + 1))
                failed_list="${failed_list}${rel} — ${LAST_DL_ERROR}"$'\n'
                emit_event "{\"event\":\"fail\",\"index\":${done_n},\"total\":${total},\"downloaded\":$((c_dl + c_upd)),\"skipped\":${c_ok},\"failed\":${c_fail},\"file\":\"$(_json_escape "$rel")\",\"reason\":\"$(_json_escape "$LAST_DL_ERROR")\"}"
                write_prep_status "downloading" "" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "models_download" "$rel" "$done_n" "$dl_bytes" "$tot_bytes"
            fi
            continue
        fi
        local local_size
        local_size=$(stat -c%s "$dest" 2>/dev/null || echo 0)
        if [ "$MISSING_ONLY" = 1 ]; then
            echo "[$done_n/$total] OK       $rel (present)"
            c_ok=$((c_ok + 1))
            dl_bytes=$((dl_bytes + local_size))
            tot_bytes=$((tot_bytes + local_size))
            emit_event "{\"event\":\"progress\",\"index\":${done_n},\"total\":${total},\"downloaded\":$((c_dl + c_upd)),\"skipped\":${c_ok},\"failed\":${c_fail},\"file\":\"$(_json_escape "$rel")\"}"
            [ "$DRY_RUN" = 0 ] && write_prep_status "downloading" "" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "models_download" "$rel" "$done_n" "$dl_bytes" "$tot_bytes"
            continue
        fi
        local saved_etag reason=""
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
                if [ -n "${REMOTE_SIZE:-}" ]; then
                    tot_bytes=$((tot_bytes + REMOTE_SIZE))
                fi
                emit_event "{\"event\":\"downloading\",\"index\":${done_n},\"total\":${total},\"downloaded\":$((c_dl + c_upd)),\"skipped\":${c_ok},\"failed\":${c_fail},\"file\":\"$(_json_escape "$rel")\",\"resuming\":false}"
                write_prep_status "downloading" "" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "models_download" "$rel" "$done_n" "$dl_bytes" "$tot_bytes"
                if download_model "$url" "$dest" "$REMOTE_SIZE"; then
                    local upd_sz
                    upd_sz=$(stat -c%s "$dest" 2>/dev/null || echo 0)
                    dl_bytes=$((dl_bytes + upd_sz))
                    [ -z "${REMOTE_SIZE:-}" ] && tot_bytes=$((tot_bytes + upd_sz))
                    save_etag "$rel" "$REMOTE_ETAG" "${REMOTE_SIZE:-$upd_sz}"
                    c_upd=$((c_upd + 1))
                    emit_event "{\"event\":\"progress\",\"index\":${done_n},\"total\":${total},\"downloaded\":$((c_dl + c_upd)),\"skipped\":${c_ok},\"failed\":${c_fail},\"file\":\"$(_json_escape "$rel")\"}"
                    write_prep_status "downloading" "" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "models_download" "$rel" "$done_n" "$dl_bytes" "$tot_bytes"
                else
                    c_fail=$((c_fail + 1))
                    failed_list="${failed_list}${rel} — ${LAST_DL_ERROR}"$'\n'
                    emit_event "{\"event\":\"fail\",\"index\":${done_n},\"total\":${total},\"downloaded\":$((c_dl + c_upd)),\"skipped\":${c_ok},\"failed\":${c_fail},\"file\":\"$(_json_escape "$rel")\",\"reason\":\"$(_json_escape "$LAST_DL_ERROR")\"}"
                    write_prep_status "downloading" "" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "models_download" "$rel" "$done_n" "$dl_bytes" "$tot_bytes"
                fi
            else
                echo "[$done_n/$total] OK       $rel"
                c_ok=$((c_ok + 1))
                dl_bytes=$((dl_bytes + local_size))
                tot_bytes=$((tot_bytes + local_size))
                emit_event "{\"event\":\"progress\",\"index\":${done_n},\"total\":${total},\"downloaded\":$((c_dl + c_upd)),\"skipped\":${c_ok},\"failed\":${c_fail},\"file\":\"$(_json_escape "$rel")\"}"
                [ "$DRY_RUN" = 0 ] && write_prep_status "downloading" "" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "models_download" "$rel" "$done_n" "$dl_bytes" "$tot_bytes"
            fi
        else
            echo "[$done_n/$total] WARN     $rel (HEAD check failed)"
            c_ok=$((c_ok + 1))
            dl_bytes=$((dl_bytes + local_size))
            tot_bytes=$((tot_bytes + local_size))
            emit_event "{\"event\":\"progress\",\"index\":${done_n},\"total\":${total},\"downloaded\":$((c_dl + c_upd)),\"skipped\":${c_ok},\"failed\":${c_fail},\"file\":\"$(_json_escape "$rel")\"}"
            [ "$DRY_RUN" = 0 ] && write_prep_status "downloading" "" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "models_download" "$rel" "$done_n" "$dl_bytes" "$tot_bytes"
        fi
    done < "$manifest_active"

    if [ "$PRUNE_MODELS" = 1 ] && [ -n "$INCLUDE_FILES" ]; then
        echo "[PRUNE]  warning: skipping --prune-models because --include-files is active (partial sync guard)" >&2
    elif [ "$PRUNE_MODELS" = 1 ] && [ -d "$M" ]; then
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
    if [ "$c_fail" -gt 0 ]; then
        write_prep_status "partial" "Failed to download ${c_fail} model(s) onto ${VOL_ROOT}" "$total" "$((c_dl + c_upd))" "$c_ok" "$c_fail" "$failed_list" "partial" "" "$done_n" "$dl_bytes" "$tot_bytes"
    else
        write_prep_status "ok" "" "$total" "$((c_dl + c_upd))" "$c_ok" "0" "" "ready" "" "$done_n" "$dl_bytes" "$tot_bytes"
        if [ "$DRY_RUN" = 0 ] && command -v python3 >/dev/null 2>&1; then
            python3 - "$M/.iviai-profiles.json" "$EXPANDED_PROFILES" "$total" "$((c_dl + c_upd))" "$c_ok" "$PRUNE_MODELS" << 'PY' || true
import json, os, sys, time
path, profiles_csv, total_n, dl_n, ok_n, pruned = sys.argv[1:7]
new_profiles = [p.strip() for p in profiles_csv.split(",") if p.strip()]
existing = []
if pruned != "1" and os.path.isfile(path):
    try:
        prev = json.load(open(path, "r", encoding="utf-8"))
        if isinstance(prev, dict) and isinstance(prev.get("profiles"), list):
            existing = [str(p).strip() for p in prev["profiles"] if str(p).strip()]
    except Exception:
        pass
merged = list(dict.fromkeys(existing + new_profiles))
payload = {
    "profiles": merged,
    "last_synced_profiles": new_profiles,
    "total": int(total_n),
    "downloaded": int(dl_n),
    "skipped": int(ok_n),
    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f, indent=2)
os.replace(tmp, path)
PY
        fi
    fi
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
