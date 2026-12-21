#!/usr/bin/env bash
# pod-script-load-models.sh — Bootstrap initial model population on a RunPod Global/Network Volume
# from a fresh Ubuntu CPU Pod using a chosen runpod-forgehub branch (default: main).
#
# Usage (inside an Ubuntu CPU Pod):
#   bash pod-script-load-models.sh [OPTIONS]
#
# 1) Interactive SSH (survives SSH disconnect via --detach):
#   curl -fsSL https://raw.githubusercontent.com/marcoscmonteiro/runpod-forgehub/main/pod-script-load-models.sh \
#     | bash -s -- --branch main --profiles core,mmh3 --detach
#   tail -f /tmp/update-models.log
#
# 2) RunPod Pod "Container Start Command" (auto-terminates Pod when done; requires RUNPOD_API_KEY env):
#   bash -c 'curl -fsSL https://raw.githubusercontent.com/marcoscmonteiro/runpod-forgehub/main/pod-script-load-models.sh | bash -s -- --branch main --profiles core,mmh3 --background --terminate-pod'
#
# Env:
#   MANIFEST_REPO    GitHub repo (default: marcoscmonteiro/runpod-forgehub)
#   MANIFEST_BRANCH  GitHub branch or tag (default: main)
#   MODEL_PROFILES   Comma-separated profile list (default: core,mmh3)
#   VOL_ROOT         Volume mount path (auto: /runpod-volume if present, else /workspace)
#   LOG_FILE         Log file path (default: /tmp/update-models.log)
#   POD_ACTION       Post-sync Pod action: "" | "stop" | "terminate" (default: "")
#   RUNPOD_API_KEY   Required for --stop-pod / --terminate-pod (unless runpodctl is installed)
#   HF_TOKEN         Optional Hugging Face token
#   GITHUB_TOKEN     Optional GitHub token (or GH_TOKEN)
set -euo pipefail

MANIFEST_REPO="${MANIFEST_REPO:-marcoscmonteiro/runpod-forgehub}"
MANIFEST_BRANCH="${MANIFEST_BRANCH:-main}"
MODEL_PROFILES="${MODEL_PROFILES:-core,mmh3}"
VOL_ROOT="${VOL_ROOT:-}"
LOG_FILE="${LOG_FILE:-/tmp/update-models.log}"
POD_ACTION="${POD_ACTION:-}"
ALWAYS_SHUTDOWN=0
BACKGROUND=0
DETACH=0
EXTRA_ARGS=()

usage() {
    cat <<'EOF'
Usage: bash pod-script-load-models.sh [OPTIONS]

Options:
  --branch <ref>           GitHub branch or tag to pull manifests/script from (default: main)
  --repo <owner/repo>      GitHub repository (default: marcoscmonteiro/runpod-forgehub)
  --profiles <csv>         Comma-separated model profiles (default: core,mmh3)
  --vol-root <path>        Override volume mount path (default: /runpod-volume or /workspace)
  --log-file <path>        Log file path (default: /tmp/update-models.log)
  --detach                 Run detached with nohup (survives SSH disconnect) and print PID
  --background             Run sync in background and exec /start.sh (or sleep infinity)
  --stop-pod               Stop the current RunPod Pod (RUNPOD_POD_ID) after sync succeeds
  --terminate-pod          Terminate the current RunPod Pod (RUNPOD_POD_ID) after sync succeeds
  --always-shutdown        Also run --stop-pod/--terminate-pod if update-models.sh fails

Pass-through options for update-models.sh:
  --dry-run                Show what would be downloaded, updated, or removed
  --missing-only           Only download missing models (skip HEAD update checks)
  --prune-models           Move obsolete models (not in manifest) to models/.trash/
  --clean-cache            Remove models/.trash/, .xet_cache/, and .tmp_hf_* dirs
  --clean-outputs          Clean job output directories on the volume after sync
  --older-than <days>      With --clean-outputs, only delete files older than N days
  --no-gc                  Skip pre-download removal of models-deprecated.txt
  --no-install             Do not auto-install aria2/curl via apt-get
  -h, --help               Show this help message
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --branch)
            shift
            MANIFEST_BRANCH="${1:-main}"
            ;;
        --repo)
            shift
            MANIFEST_REPO="${1:-$MANIFEST_REPO}"
            ;;
        --profiles)
            shift
            MODEL_PROFILES="${1:-$MODEL_PROFILES}"
            ;;
        --vol-root)
            shift
            VOL_ROOT="${1:-}"
            ;;
        --log-file)
            shift
            LOG_FILE="${1:-$LOG_FILE}"
            ;;
        --detach)
            DETACH=1
            ;;
        --background)
            BACKGROUND=1
            ;;
        --stop-pod)
            POD_ACTION="stop"
            ;;
        --terminate-pod)
            POD_ACTION="terminate"
            ;;
        --always-shutdown)
            ALWAYS_SHUTDOWN=1
            ;;
        --dry-run|--missing-only|--prune-models|--clean-cache|--clean-outputs|--no-gc|--no-install)
            EXTRA_ARGS+=("$1")
            ;;
        --older-than)
            shift
            EXTRA_ARGS+=("--older-than" "${1:-0}")
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "error: unknown option '$1' (use --help)" >&2
            exit 2
            ;;
    esac
    shift
done

if [ -z "$VOL_ROOT" ]; then
    if [ -d /runpod-volume ]; then
        VOL_ROOT="/runpod-volume"
    else
        VOL_ROOT="/workspace"
    fi
fi

if [ ! -d "$VOL_ROOT" ] || [ ! -w "$VOL_ROOT" ]; then
    echo "error: volume root '$VOL_ROOT' does not exist or is not writable. Mount your Global/Network Volume or pass --vol-root." >&2
    exit 1
fi

ensure_curl() {
    if command -v curl >/dev/null 2>&1; then
        return 0
    fi
    local sudo_cmd=()
    if [ "${EUID:-$(id -u)}" -ne 0 ] && command -v sudo >/dev/null 2>&1; then
        sudo_cmd=(sudo)
    fi
    echo "Installing curl and ca-certificates..."
    "${sudo_cmd[@]}" apt-get update -qq
    "${sudo_cmd[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends curl ca-certificates
}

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

for _v in RUNPOD_POD_ID RUNPOD_API_KEY HF_TOKEN GITHUB_TOKEN GH_TOKEN; do
    load_pid1_env "$_v"
done

shutdown_pod() {
    local action="$1"
    load_pid1_env RUNPOD_POD_ID
    load_pid1_env RUNPOD_API_KEY
    local pod_id="${RUNPOD_POD_ID:-}"
    if [ -z "$pod_id" ]; then
        echo "warning: RUNPOD_POD_ID is not set; skipping Pod ${action}." >&2
        return 0
    fi
    echo "=== pod-script-load-models: ${action} pod ${pod_id} ==="
    local api_key="${RUNPOD_API_KEY:-}"
    local attempt

    for attempt in 1 2 3; do
        if [ -n "$api_key" ]; then
            # 1) Prefer RunPod REST API v2 (returns real HTTP status codes)
            local rest_resp="" rest_code=""
            rest_resp=$(curl -sS -w '\n%{http_code}' -X POST "https://api.runpod.io/v2/pods/${pod_id}/action" \
                -H "Authorization: Bearer ${api_key}" \
                -H "Content-Type: application/json" \
                -d "{\"action\":\"${action}\"}" 2>&1) || true
            rest_code="${rest_resp##*$'\n'}"
            rest_resp="${rest_resp%$'\n'*}"
            if [[ "$rest_code" =~ ^2[0-9][0-9]$ ]]; then
                echo "Pod ${pod_id} ${action} succeeded via REST v2 (HTTP ${rest_code})."
                return 0
            fi
            echo "warning: REST v2 ${action} attempt ${attempt} failed (HTTP ${rest_code:-err}): ${rest_resp}" >&2

            # 2) Fallback: GraphQL (check both HTTP status and JSON errors)
            local query="" gql_resp="" gql_code=""
            if [ "$action" = "terminate" ]; then
                query="mutation { podTerminate(input: { podId: \\\"${pod_id}\\\" }) }"
            else
                query="mutation { podStop(input: { podId: \\\"${pod_id}\\\" }) { id desiredStatus } }"
            fi
            gql_resp=$(curl -sS -w '\n%{http_code}' -X POST "https://api.runpod.io/graphql" \
                -H "Authorization: Bearer ${api_key}" \
                -H "Content-Type: application/json" \
                -d "{\"query\":\"${query}\"}" 2>&1) || true
            gql_code="${gql_resp##*$'\n'}"
            gql_resp="${gql_resp%$'\n'*}"
            if [[ "$gql_code" =~ ^2[0-9][0-9]$ ]] && ! printf '%s' "$gql_resp" | grep -q '"errors"'; then
                echo "Pod ${pod_id} ${action} succeeded via GraphQL (HTTP ${gql_code})."
                return 0
            fi
            echo "warning: GraphQL ${action} attempt ${attempt} failed (HTTP ${gql_code:-err}): ${gql_resp}" >&2
        fi

        # 3) Fallback: runpodctl
        if command -v runpodctl >/dev/null 2>&1; then
            local ctl_out="" ctl_rc=0
            if [ "$action" = "terminate" ]; then
                ctl_out=$(runpodctl remove pod "$pod_id" 2>&1) || ctl_rc=$?
            else
                ctl_out=$(runpodctl stop pod "$pod_id" 2>&1) || ctl_rc=$?
            fi
            if [ "$ctl_rc" -eq 0 ]; then
                echo "Pod ${pod_id} ${action} succeeded via runpodctl."
                return 0
            fi
            echo "warning: runpodctl ${action} attempt ${attempt} failed (rc=${ctl_rc}): ${ctl_out}" >&2
        fi

        if [ "$attempt" -lt 3 ]; then
            sleep 5
        fi
    done

    echo "error: all attempts to ${action} Pod ${pod_id} failed." >&2
    return 1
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

run_sync() {
    local run_start_ts
    run_start_ts=$(date +%s)
    ensure_curl

    local tok="${GITHUB_TOKEN:-${GH_TOKEN:-}}"
    local hdr=()
    if [ -n "$tok" ]; then
        hdr=(-H "Authorization: Bearer $tok")
    fi

    local script_url="https://raw.githubusercontent.com/${MANIFEST_REPO}/${MANIFEST_BRANCH}/update-models.sh"
    local tmp_script="/tmp/update-models.sh"

    local banner="=== pod-script-load-models ===
repo=${MANIFEST_REPO} branch=${MANIFEST_BRANCH} profiles=${MODEL_PROFILES} vol_root=${VOL_ROOT} log=${LOG_FILE} pod_action=${POD_ACTION:-none}"
    if [ "$DETACH" -eq 1 ] || [ "$BACKGROUND" -eq 1 ]; then
        printf '%s\n' "$banner" >>"$LOG_FILE"
    else
        printf '%s\n' "$banner" | tee -a "$LOG_FILE"
    fi

    curl -fsSL "${hdr[@]}" "$script_url" -o "${tmp_script}.tmp"
    mv -f "${tmp_script}.tmp" "$tmp_script"
    chmod +x "$tmp_script"

    export MANIFEST_REPO MANIFEST_BRANCH MODEL_PROFILES VOL_ROOT
    local rc=0
    if [ "$DETACH" -eq 1 ] || [ "$BACKGROUND" -eq 1 ]; then
        bash "$tmp_script" \
            --repo "$MANIFEST_REPO" \
            --branch "$MANIFEST_BRANCH" \
            --profiles "$MODEL_PROFILES" \
            --vol-root "$VOL_ROOT" \
            "${EXTRA_ARGS[@]}" >>"$LOG_FILE" 2>&1 || rc=$?
    else
        bash "$tmp_script" \
            --repo "$MANIFEST_REPO" \
            --branch "$MANIFEST_BRANCH" \
            --profiles "$MODEL_PROFILES" \
            --vol-root "$VOL_ROOT" \
            "${EXTRA_ARGS[@]}" 2>&1 | tee -a "$LOG_FILE" || rc=$?
    fi

    local total_elapsed=$(( $(date +%s) - run_start_ts ))
    local finish_msg="=== pod-script-load-models finished (rc=${rc}) — total elapsed: $(format_duration "$total_elapsed") ==="
    if [ "$DETACH" -eq 1 ] || [ "$BACKGROUND" -eq 1 ]; then
        printf '%s\n' "$finish_msg" >>"$LOG_FILE"
    else
        printf '%s\n' "$finish_msg" | tee -a "$LOG_FILE"
    fi

    if [ "$rc" -ne 0 ]; then
        if [ -n "$POD_ACTION" ] && [ "$ALWAYS_SHUTDOWN" -eq 1 ]; then
            shutdown_pod "$POD_ACTION" || true
        fi
        return "$rc"
    fi

    if [ -n "$POD_ACTION" ]; then
        shutdown_pod "$POD_ACTION"
    fi
}

if [ "$DETACH" -eq 1 ]; then
    ensure_curl
    nohup bash -c '
        set -euo pipefail
        '"$(declare -f load_pid1_env format_duration ensure_curl shutdown_pod run_sync)"'
        MANIFEST_REPO="$1"
        MANIFEST_BRANCH="$2"
        MODEL_PROFILES="$3"
        VOL_ROOT="$4"
        LOG_FILE="$5"
        POD_ACTION="$6"
        ALWAYS_SHUTDOWN="$7"
        DETACH=1
        BACKGROUND=0
        shift 7
        EXTRA_ARGS=("$@")
        run_sync
    ' _ "$MANIFEST_REPO" "$MANIFEST_BRANCH" "$MODEL_PROFILES" "$VOL_ROOT" "$LOG_FILE" "$POD_ACTION" "$ALWAYS_SHUTDOWN" "${EXTRA_ARGS[@]}" </dev/null >>"$LOG_FILE" 2>&1 &
    PID=$!
    disown "$PID" 2>/dev/null || true
    echo "Detached model sync started (PID=${PID})."
    echo "Monitor with: tail -f ${LOG_FILE}"
elif [ "$BACKGROUND" -eq 1 ]; then
    run_sync </dev/null >>"$LOG_FILE" 2>&1 &
    if [ -x /start.sh ]; then
        exec /start.sh
    else
        exec sleep infinity
    fi
else
    run_sync
fi
