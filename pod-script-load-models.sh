#!/usr/bin/env bash
# pod-script-load-models.sh — Bootstrap initial model population on a RunPod Global/Network Volume
# from a fresh Ubuntu CPU Pod using a chosen runpod-forgehub branch (default: main).
#
# Usage (inside an Ubuntu CPU Pod):
#   bash pod-script-load-models.sh [OPTIONS]
#
# One-liner from GitHub (replace <branch> if not using main):
#   curl -fsSL https://raw.githubusercontent.com/marcoscmonteiro/runpod-forgehub/main/pod-script-load-models.sh | bash -s -- --branch main --profiles core,mmh3
#
# Env:
#   MANIFEST_REPO    GitHub repo (default: marcoscmonteiro/runpod-forgehub)
#   MANIFEST_BRANCH  GitHub branch or tag (default: main)
#   MODEL_PROFILES   Comma-separated profile list (default: core,mmh3)
#   VOL_ROOT         Volume mount path (auto: /runpod-volume if present, else /workspace)
#   LOG_FILE         Log file path (default: /tmp/update-models.log)
#   HF_TOKEN         Optional Hugging Face token
#   GITHUB_TOKEN     Optional GitHub token (or GH_TOKEN)
set -euo pipefail

MANIFEST_REPO="${MANIFEST_REPO:-marcoscmonteiro/runpod-forgehub}"
MANIFEST_BRANCH="${MANIFEST_BRANCH:-main}"
MODEL_PROFILES="${MODEL_PROFILES:-core,mmh3}"
VOL_ROOT="${VOL_ROOT:-}"
LOG_FILE="${LOG_FILE:-/tmp/update-models.log}"
BACKGROUND=0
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
  --background             Run sync in background and exec /start.sh (or sleep infinity)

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
        --background)
            BACKGROUND=1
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

run_sync() {
    ensure_curl

    local tok="${GITHUB_TOKEN:-${GH_TOKEN:-}}"
    local hdr=()
    if [ -n "$tok" ]; then
        hdr=(-H "Authorization: Bearer $tok")
    fi

    local script_url="https://raw.githubusercontent.com/${MANIFEST_REPO}/${MANIFEST_BRANCH}/update-models.sh"
    local tmp_script="/tmp/update-models.sh"

    echo "=== pod-script-load-models ==="
    echo "repo=${MANIFEST_REPO} branch=${MANIFEST_BRANCH} profiles=${MODEL_PROFILES} vol_root=${VOL_ROOT} log=${LOG_FILE}"

    curl -fsSL "${hdr[@]}" "$script_url" -o "${tmp_script}.tmp"
    mv -f "${tmp_script}.tmp" "$tmp_script"
    chmod +x "$tmp_script"

    export MANIFEST_REPO MANIFEST_BRANCH MODEL_PROFILES VOL_ROOT
    bash "$tmp_script" \
        --repo "$MANIFEST_REPO" \
        --branch "$MANIFEST_BRANCH" \
        --profiles "$MODEL_PROFILES" \
        --vol-root "$VOL_ROOT" \
        "${EXTRA_ARGS[@]}" 2>&1 | tee -a "$LOG_FILE"
}

if [ "$BACKGROUND" -eq 1 ]; then
    run_sync &
    if [ -x /start.sh ]; then
        exec /start.sh
    else
        exec sleep infinity
    fi
else
    run_sync
fi
