#!/usr/bin/env bash
# colab-bootstrap.sh — Production Google Colab bare-metal bootstrap for iviai-server (IVIai Studio).
#
# Idempotent, resumable bootstrap with structured PREP_STATUS stages:
#   env_check -> runtime_setup -> models_download -> comfy_boot -> ready (or error)
#
# Supports:
#   - Optional prebuilt iviai-colab-bundle.tar.gz (+ optional SHA256 check) with transparent git fallback
#   - Fast uv package installs reusing Colab CUDA 13.0/PyTorch (or optional Python 3.12 venv)
#   - Targeted custom nodes (custom-nodes.json + fetch_custom_nodes.py) & models (update-models.sh)
#   - Optional Google Drive model cache (symlink or copy + optional sync-back)
#   - Localhost-bound pod_server.py (:8000, POD_API_KEY) + ComfyUI (:8188)
set -euo pipefail

IVIAI_ROOT="${VOL_ROOT:-${IVIAI_ROOT:-/content/iviai}}"
REPO="${MANIFEST_REPO:-iviai-studio/iviai-server}"
BRANCH="${MANIFEST_BRANCH:-main}"
BASE_REPO="${SERVER_BASE_REPO:-iviai-studio/iviai-server-base}"
BASE_BRANCH="${SERVER_BASE_BRANCH:-main}"
MODEL_PROFILES="${MODEL_PROFILES:-core}"
INCLUDE_FILES="${INCLUDE_FILES:-}"
NODES_FILTER="${NODES_FILTER:-}"
USE_PREBUILT_BUNDLE="${USE_PREBUILT_BUNDLE:-true}"
BUNDLE_URL="${IVIAI_BUNDLE_URL:-}"
BUNDLE_SHA256="${IVIAI_BUNDLE_SHA256:-}"
USE_UV="${USE_UV:-true}"
PYTHON_MODE="${PYTHON_MODE:-auto}" # auto | system | venv312
WITH_ENHANCER="${WITH_ENHANCER:-auto}" # auto | true | false
WITH_TENSORRT="${WITH_TENSORRT:-false}" # true | false
SKIP_TRT_MODE="${SKIP_TRT:-}" # empty -> derived from WITH_TENSORRT
DRIVE_CACHE_DIR="${DRIVE_CACHE_DIR:-}"
DRIVE_CACHE_MODE="${DRIVE_CACHE_MODE:-symlink}" # symlink | copy
DRIVE_CACHE_SYNC_BACK="${DRIVE_CACHE_SYNC_BACK:-false}"
USE_LOCAL="${USE_LOCAL:-false}"
SKIP_COMFY_START="${SKIP_COMFY_START:-false}"
POD_API_KEY="${POD_API_KEY:-}"
POD_API_PORT="${POD_API_PORT:-8000}"
COMFYUI_PORT="${COMFYUI_PORT:-8188}"
POD_PUBLIC_URL="${POD_PUBLIC_URL:-auto}"
HF_TOKEN="${HF_TOKEN:-${HUGGINGFACE_TOKEN:-${HUGGING_FACE_HUB_TOKEN:-}}}"
GITHUB_TOKEN="${GITHUB_TOKEN:-${GH_TOKEN:-}}"
PREP_STATUS="${PREP_STATUS:-/tmp/comfy-prep.status.json}"
PREP_DONE="${PREP_DONE:-/tmp/comfy-prep.done}"
COMFY_LOG_PATH="${COMFY_LOG_PATH:-/tmp/comfy.log}"
POD_SERVER_LOG="${POD_SERVER_LOG:-/tmp/pod_server.log}"
COMFYUI_ENABLE_TRITON="${COMFYUI_ENABLE_TRITON:-auto}"

usage() {
    cat <<'EOF'
Usage: bash colab-bootstrap.sh [OPTIONS]

Options:
  --profiles <csv>          Model profiles to prepare (default: core)
  --include-files <arg>     File path or CSV of exact <subdir>/<filename> entries
  --nodes-filter <csv>      Explicit custom node directory names to install
  --skip-trt                Skip prebuilt TensorRT (.trt) downloads (Colab default)
  --skip-trt-auto           Skip .trt when GPU compute_cap is not Blackwell (sm_120)
  --with-tensorrt           Include TensorRT auto-nodes and allow .trt downloads
  --no-tensorrt             Exclude TensorRT auto-nodes and skip .trt downloads
  --with-enhancer           Include ComfyUI-QwenVL-Mod + llama-cpp-python wheel
  --no-enhancer             Exclude ComfyUI-QwenVL-Mod / llama-cpp-python
  --use-bundle              Download prebuilt iviai-colab-bundle.tar.gz (default)
  --no-bundle               Skip prebuilt bundle and clone directly from GitHub
  --bundle-url <url>        Override prebuilt bundle URL
  --drive-cache-dir <path>  Optional Google Drive cache directory for models
  --drive-cache-mode <m>    symlink (default) | copy
  --drive-sync-back         Copy newly downloaded models back into --drive-cache-dir
  --python-mode <mode>      auto (default) | system | venv312
  --vol-root <path>         Override root directory (default: /content/iviai)
  --repo <owner/repo>       Server repo (default: iviai-studio/iviai-server)
  --branch <ref>            Server branch or tag (default: main)
  --local                   Prefer local manifests in server/ or vol-root/
  --skip-comfy-start        Prepare runtime and models without starting pod_server/ComfyUI
  -h, --help                Show this help message
EOF
}

_is_truthy() {
    case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on) return 0 ;;
        *) return 1 ;;
    esac
}

while [ $# -gt 0 ]; do
    case "$1" in
        --profiles)        shift; MODEL_PROFILES="${1:-}" ;;
        --include-files)   shift; INCLUDE_FILES="${1:-}" ;;
        --nodes-filter)    shift; NODES_FILTER="${1:-}" ;;
        --skip-trt)        SKIP_TRT_MODE="1" ;;
        --skip-trt-auto)   SKIP_TRT_MODE="auto" ;;
        --with-tensorrt)   WITH_TENSORRT="true"; SKIP_TRT_MODE="0" ;;
        --no-tensorrt)     WITH_TENSORRT="false"; SKIP_TRT_MODE="1" ;;
        --with-enhancer)   WITH_ENHANCER="true" ;;
        --no-enhancer)     WITH_ENHANCER="false" ;;
        --use-bundle)      USE_PREBUILT_BUNDLE="true" ;;
        --no-bundle)       USE_PREBUILT_BUNDLE="false" ;;
        --bundle-url)      shift; BUNDLE_URL="${1:-}" ;;
        --drive-cache-dir) shift; DRIVE_CACHE_DIR="${1:-}" ;;
        --drive-cache-mode) shift; DRIVE_CACHE_MODE="${1:-symlink}" ;;
        --drive-sync-back) DRIVE_CACHE_SYNC_BACK="true" ;;
        --python-mode)     shift; PYTHON_MODE="${1:-auto}" ;;
        --vol-root)        shift; IVIAI_ROOT="${1:-/content/iviai}" ;;
        --repo)            shift; REPO="${1:-$REPO}" ;;
        --branch)          shift; BRANCH="${1:-main}" ;;
        --local)           USE_LOCAL="true" ;;
        --skip-comfy-start) SKIP_COMFY_START="true" ;;
        -h|--help)         usage; exit 0 ;;
        *)                 echo "error: unknown option '$1' (use --help)" >&2; exit 2 ;;
    esac
    shift
done

COMFYUI_DIR="${IVIAI_ROOT}/ComfyUI"
MODELS_DIR="${IVIAI_ROOT}/models"
SERVER_DIR="${IVIAI_ROOT}/server"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RAW_BASE="https://raw.githubusercontent.com/${REPO}/${BRANCH}"
BASE_RAW_BASE="https://raw.githubusercontent.com/${BASE_REPO}/${BASE_BRANCH}"

if [ -z "$SKIP_TRT_MODE" ]; then
    if _is_truthy "$WITH_TENSORRT"; then
        SKIP_TRT_MODE="auto"
    else
        SKIP_TRT_MODE="1"
    fi
fi

if [ -z "$BUNDLE_URL" ]; then
    if [ "$BRANCH" = "main" ]; then
        BUNDLE_URL="https://github.com/${REPO}/releases/latest/download/iviai-colab-bundle.tar.gz"
    else
        BUNDLE_URL="https://github.com/${REPO}/releases/download/${BRANCH}/iviai-colab-bundle.tar.gz"
    fi
fi

now_s() { date +%s; }
T_START=$(now_s)
CURRENT_STAGE="env_check"
BOOTSTRAP_FINISHED=0

write_bootstrap_status() {
    local status="$1"
    local stage="$2"
    local err_msg="${3:-}"
    local extra_json="${4:-}"
    [ -n "$PREP_STATUS" ] || return 0
    mkdir -p "$(dirname "$PREP_STATUS")" 2>/dev/null || true
    python3 - "$PREP_STATUS" "$status" "$stage" "$IVIAI_ROOT" "$MODEL_PROFILES" "$err_msg" "$extra_json" << 'PY' || true
import json, os, sys, time
path, status, stage, vol_root, profiles, err_msg, extra_raw = sys.argv[1:8]
payload = {
    "status": status,
    "stage": stage,
    "provider": "colab",
    "vol_root": vol_root,
    "profiles": [p.strip() for p in profiles.split(",") if p.strip()],
    "error": err_msg or None,
    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
if extra_raw:
    try:
        extra = json.loads(extra_raw)
        if isinstance(extra, dict):
            payload.update(extra)
    except Exception:
        pass
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f)
os.replace(tmp, path)
PY
}

_on_exit() {
    local rc=$?
    if [ "$rc" -ne 0 ] && [ "$BOOTSTRAP_FINISHED" -eq 0 ]; then
        write_bootstrap_status "error" "$CURRENT_STAGE" "colab-bootstrap.sh failed in stage '${CURRENT_STAGE}' (exit ${rc})"
    fi
}
trap _on_exit EXIT

mkdir -p "$IVIAI_ROOT" "$MODELS_DIR" "$SERVER_DIR"
rm -f "$PREP_DONE"

gh_fetch() {
    local url="$1" dest="$2"
    local hdr=()
    [ -n "$GITHUB_TOKEN" ] && hdr=(-H "Authorization: Bearer $GITHUB_TOKEN")
    curl -fsSL --max-time 60 -H "User-Agent: iviai-colab-bootstrap" "${hdr[@]}" -o "$dest" "$url"
}

echo "=================================================================="
echo " IVIai Studio — Google Colab Bootstrap"
echo " Root: ${IVIAI_ROOT} | Profiles: ${MODEL_PROFILES} | Bundle: ${USE_PREBUILT_BUNDLE}"
echo "=================================================================="

# ── Stage 1: env_check ────────────────────────────────────────────────────────
CURRENT_STAGE="env_check"
write_bootstrap_status "bootstrapping" "$CURRENT_STAGE"
T_ENV_START=$(now_s)

GPU_NAME=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n1 || echo "NONE")
GPU_VRAM_MB=$(nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>/dev/null | head -n1 || echo "0")
GPU_CC=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -n1 || echo "0.0")
DISK_FREE_KB=$(df -k "$IVIAI_ROOT" 2>/dev/null | awk 'NR==2{print $4}' || echo "0")
DISK_TOTAL_KB=$(df -k "$IVIAI_ROOT" 2>/dev/null | awk 'NR==2{print $2}' || echo "0")
DISK_FREE_GB=$(awk -v kb="$DISK_FREE_KB" 'BEGIN{printf "%.1f", kb/1048576}')
DISK_TOTAL_GB=$(awk -v kb="$DISK_TOTAL_KB" 'BEGIN{printf "%.1f", kb/1048576}')
SYS_PY_VER=$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || echo "unknown")
SYS_TORCH_INFO=$(python3 -c 'import torch; print(f"{torch.__version__}|cuda={torch.version.cuda}|avail={torch.cuda.is_available()}")' 2>/dev/null || echo "MISSING")

echo "[env] GPU       : ${GPU_NAME} (${GPU_VRAM_MB} MiB, sm_${GPU_CC//./})"
echo "[env] Disk free : ${DISK_FREE_GB} GiB / ${DISK_TOTAL_GB} GiB on ${IVIAI_ROOT}"
echo "[env] Python    : ${SYS_PY_VER}"
echo "[env] PyTorch   : ${SYS_TORCH_INFO}"
T_ENV_END=$(now_s)

# ── Stage 2: runtime_setup ────────────────────────────────────────────────────
CURRENT_STAGE="runtime_setup"
write_bootstrap_status "bootstrapping" "$CURRENT_STAGE"
T_RT_START=$(now_s)

if ! command -v aria2c >/dev/null 2>&1; then
    echo "[tools] Installing aria2..."
    if [ "$(id -u)" = "0" ] && command -v apt-get >/dev/null 2>&1; then
        DEBIAN_FRONTEND=noninteractive apt-get update -qq && \
            DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends aria2 curl ca-certificates || true
    fi
fi

if _is_truthy "$USE_UV" && ! command -v uv >/dev/null 2>&1; then
    echo "[tools] Installing uv..."
    python3 -m pip install -q uv 2>/dev/null || \
        (curl -LsSf https://astral.sh/uv/install.sh | sh && export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}") || true
fi

# Fetch runtime-versions.env from sibling base repo when available (used for venv312 mode).
RUNTIME_VERSIONS_FILE="/tmp/iviai-runtime-versions.env"
if [ ! -f "$RUNTIME_VERSIONS_FILE" ]; then
    gh_fetch "${BASE_RAW_BASE}/runtime-versions.env" "$RUNTIME_VERSIONS_FILE" 2>/dev/null || true
fi

# Decide Python interpreter: reuse Colab's preinstalled CUDA PyTorch by default,
# or build a Python 3.12 venv via uv when requested or when system torch lacks CUDA.
COMFYUI_PYTHON="$(command -v python3)"
CONSTRAINTS_FILE="/tmp/colab-torch-constraints.txt"
NEED_VENV312=0
if [ "$PYTHON_MODE" = "venv312" ]; then
    NEED_VENV312=1
elif [ "$PYTHON_MODE" = "auto" ] && [[ "$SYS_TORCH_INFO" == "MISSING" || "$SYS_TORCH_INFO" == *"avail=False"* ]]; then
    if [ "$GPU_NAME" != "NONE" ]; then
        echo "[python] System Python lacks CUDA PyTorch (${SYS_TORCH_INFO}); switching to uv Python 3.12 venv"
        NEED_VENV312=1
    fi
fi

if [ "$NEED_VENV312" = "1" ] && command -v uv >/dev/null 2>&1; then
    VENV_DIR="${IVIAI_ROOT}/.venv"
    if [ ! -x "${VENV_DIR}/bin/python" ]; then
        echo "[python] Creating Python 3.12 venv at ${VENV_DIR}..."
        uv venv --python 3.12 "$VENV_DIR"
    fi
    COMFYUI_PYTHON="${VENV_DIR}/bin/python"
    if [ -f "$RUNTIME_VERSIONS_FILE" ]; then
        # shellcheck disable=SC1090
        source "$RUNTIME_VERSIONS_FILE"
    fi
    _TORCH_VER="${TORCH_VERSION:-2.10.0+cu130}"
    _TV_VER="${TORCHVISION_VERSION:-0.25.0+cu130}"
    _TA_VER="${TORCHAUDIO_VERSION:-2.10.0+cu130}"
    _CU_IDX="${CUDA_INDEX:-cu130}"
    if ! "$COMFYUI_PYTHON" -c 'import torch; assert torch.cuda.is_available()' 2>/dev/null; then
        echo "[python] Installing PyTorch ${_TORCH_VER} (${_CU_IDX}) into venv..."
        uv pip install --python "$COMFYUI_PYTHON" \
            "torch==${_TORCH_VER}" "torchvision==${_TV_VER}" "torchaudio==${_TA_VER}" \
            --index-url "https://download.pytorch.org/whl/${_CU_IDX}"
    fi
fi

# Pin ONLY torch/torchvision/torchaudio — leave numpy flexible so llama-cpp-python
# wheels (e.g. numpy<=2.3.2 on cp313/cu130) install cleanly without conflict.
"$COMFYUI_PYTHON" - << 'PY' > "$CONSTRAINTS_FILE" || : > "$CONSTRAINTS_FILE"
for pkg in ("torch", "torchvision", "torchaudio"):
    try:
        mod = __import__(pkg)
        ver = getattr(mod, "__version__", "")
        if ver:
            print(f"{pkg}=={ver}")
    except Exception:
        pass
PY
echo "[python] Interpreter: ${COMFYUI_PYTHON}"
echo "[python] Constraints:"
cat "$CONSTRAINTS_FILE" || true

pip_install() {
    local c_args=()
    [ -s "$CONSTRAINTS_FILE" ] && c_args=(-c "$CONSTRAINTS_FILE")
    if _is_truthy "$USE_UV" && command -v uv >/dev/null 2>&1; then
        if [ "$COMFYUI_PYTHON" = "$(command -v python3)" ]; then
            uv pip install --system "${c_args[@]}" "$@"
        else
            uv pip install --python "$COMFYUI_PYTHON" "${c_args[@]}" "$@"
        fi
    else
        "$COMFYUI_PYTHON" -m pip install -q "${c_args[@]}" "$@"
    fi
}

# Prebuilt bundle path (optional, falls back transparently to git clone).
BUNDLE_USED=0
if _is_truthy "$USE_PREBUILT_BUNDLE" && [ ! -f "${COMFYUI_DIR}/main.py" ]; then
    BUNDLE_TMP="/tmp/iviai-colab-bundle.tar.gz"
    echo "[bundle] Checking prebuilt bundle: ${BUNDLE_URL}"
    if curl -fsSL --max-time 180 -H "User-Agent: iviai-colab-bootstrap" -o "$BUNDLE_TMP" "$BUNDLE_URL"; then
        SHA_OK=1
        if [ -n "$BUNDLE_SHA256" ] && command -v sha256sum >/dev/null 2>&1; then
            GOT_SHA=$(sha256sum "$BUNDLE_TMP" | awk '{print $1}')
            if [ "$GOT_SHA" != "$BUNDLE_SHA256" ]; then
                echo "[bundle] WARN: SHA256 mismatch (got ${GOT_SHA}, expected ${BUNDLE_SHA256}) — falling back to git" >&2
                SHA_OK=0
            fi
        fi
        if [ "$SHA_OK" = "1" ]; then
            echo "[bundle] Extracting prebuilt bundle into ${IVIAI_ROOT}..."
            if tar -xzf "$BUNDLE_TMP" -C "$IVIAI_ROOT"; then
                if [ -f "${COMFYUI_DIR}/main.py" ]; then
                    BUNDLE_USED=1
                    echo "[bundle] Prebuilt bundle extracted successfully."
                fi
            else
                echo "[bundle] WARN: extraction failed — falling back to git" >&2
            fi
        fi
        rm -f "$BUNDLE_TMP"
    else
        echo "[bundle] Prebuilt bundle unavailable — falling back to git clone."
    fi
fi

# Ensure server files (custom-nodes.json, fetch_custom_nodes.py, update-models.sh, handler.py, pod_server.py, etc.)
SERVER_FILES=(
    custom-nodes.json
    fetch_custom_nodes.py
    handler.py
    pod_server.py
    update-models.sh
    patch_upscaler_aspect.py
    models-deprecated.txt
)
for sf in "${SERVER_FILES[@]}"; do
    if [ ! -f "${SERVER_DIR}/${sf}" ]; then
        if [ -f "${SCRIPT_DIR}/${sf}" ]; then
            cp -f "${SCRIPT_DIR}/${sf}" "${SERVER_DIR}/${sf}"
        else
            echo "[server] Fetching ${sf} from ${REPO}@${BRANCH}..."
            gh_fetch "${RAW_BASE}/${sf}" "${SERVER_DIR}/${sf}"
        fi
    fi
done
chmod +x "${SERVER_DIR}/update-models.sh" "${SERVER_DIR}/fetch_custom_nodes.py" 2>/dev/null || true

# Resolve effective enhancer flag (auto = include unless explicitly excluded or include-files omits GGUF).
EFFECTIVE_ENHANCER=1
case "$(printf '%s' "$WITH_ENHANCER" | tr '[:upper:]' '[:lower:]')" in
    0|false|no|off) EFFECTIVE_ENHANCER=0 ;;
    1|true|yes|on)  EFFECTIVE_ENHANCER=1 ;;
    auto)
        EFFECTIVE_ENHANCER=1
        if [ -n "$INCLUDE_FILES" ] && [ -f "$INCLUDE_FILES" ]; then
            if ! grep -qiE 'gguf|qwen35' "$INCLUDE_FILES"; then
                EFFECTIVE_ENHANCER=0
            fi
        elif [ -n "$INCLUDE_FILES" ] && ! printf '%s' "$INCLUDE_FILES" | grep -qiE 'gguf|qwen35'; then
            EFFECTIVE_ENHANCER=0
        fi
        ;;
esac

NODE_ARGS=(--manifest "${SERVER_DIR}/custom-nodes.json" --profiles "$MODEL_PROFILES")
[ -n "$NODES_FILTER" ] && NODE_ARGS+=(--nodes-filter "$NODES_FILTER")
[ "$EFFECTIVE_ENHANCER" = "0" ] && NODE_ARGS+=(--no-enhancer)
_is_truthy "$WITH_TENSORRT" || NODE_ARGS+=(--no-tensorrt)

COMFYUI_REF=$(python3 "${SERVER_DIR}/fetch_custom_nodes.py" --manifest "${SERVER_DIR}/custom-nodes.json" --print-comfyui-ref)
COMFYUI_REF="${COMFYUI_REF:-v0.49.3}"

if [ ! -f "${COMFYUI_DIR}/main.py" ]; then
    echo "[comfy] Cloning ComfyUI ${COMFYUI_REF}..."
    git clone --depth 1 --branch "$COMFYUI_REF" https://github.com/comfyanonymous/ComfyUI.git "$COMFYUI_DIR"
fi

if [ "$BUNDLE_USED" = "0" ]; then
    echo "[nodes] Fetching targeted custom nodes from custom-nodes.json..."
    python3 "${SERVER_DIR}/fetch_custom_nodes.py" "${NODE_ARGS[@]}" \
        --dest "${COMFYUI_DIR}/custom_nodes" --skip-existing
fi

# Install ComfyUI + server + selected custom node Python requirements.
echo "[deps] Installing ComfyUI + server Python requirements..."
pip_install -r "${COMFYUI_DIR}/requirements.txt" aiohttp requests boto3 "huggingface_hub[cli]" hf_transfer pyyaml

SELECTED_NODE_DIRS=()
while IFS= read -r nd; do
    [ -n "$nd" ] && SELECTED_NODE_DIRS+=("$nd")
done < <(python3 "${SERVER_DIR}/fetch_custom_nodes.py" "${NODE_ARGS[@]}" --list-dirs)

HAS_QWENVL=0
for nd in "${SELECTED_NODE_DIRS[@]}"; do
    [ "$nd" = "ComfyUI-QwenVL-Mod" ] && HAS_QWENVL=1
    req="${COMFYUI_DIR}/custom_nodes/${nd}/requirements.txt"
    if [ -f "$req" ]; then
        echo "[deps] Installing ${nd} requirements..."
        pip_install -r "$req" || echo "[deps] WARN: partial requirement failure in ${nd} (continuing)"
    fi
done

if [ "$HAS_QWENVL" = "1" ]; then
    pip_install --no-deps "transformers>=5.2.0" || true
    if ! "$COMFYUI_PYTHON" -c 'import llama_cpp' 2>/dev/null; then
        if [ -f "${COMFYUI_DIR}/custom_nodes/ComfyUI-QwenVL-Mod/install_gguf_backend.py" ]; then
            echo "[deps] Installing prebuilt CUDA llama-cpp-python wheel for ComfyUI-QwenVL-Mod..."
            "$COMFYUI_PYTHON" "${COMFYUI_DIR}/custom_nodes/ComfyUI-QwenVL-Mod/install_gguf_backend.py" || \
                echo "[deps] WARN: llama-cpp-python wheel install failed (continuing without GGUF enhancer)"
        fi
    fi
fi

# Patch Upscaler aspect ratio & build_sam.py weights_only=False (matching Dockerfile).
if [ -f "${COMFYUI_DIR}/custom_nodes/ComfyUI-Upscaler-TensorRT-Auto/utilities.py" ] && [ -f "${SERVER_DIR}/patch_upscaler_aspect.py" ]; then
    "$COMFYUI_PYTHON" "${SERVER_DIR}/patch_upscaler_aspect.py" "${COMFYUI_DIR}/custom_nodes/ComfyUI-Upscaler-TensorRT-Auto/utilities.py" || true
fi
find "${COMFYUI_DIR}/custom_nodes" /usr/local/lib -name build_sam.py \
    -exec sed -i 's|torch\.load(f)|torch.load(f, weights_only=False)|' {} + 2>/dev/null || true

T_RT_END=$(now_s)

# ── Stage 3: models_download ──────────────────────────────────────────────────
CURRENT_STAGE="models_download"
write_bootstrap_status "bootstrapping" "$CURRENT_STAGE"
T_DL_START=$(now_s)

# Optional Google Drive model cache restore (before update-models.sh --missing-only).
if [ -n "$DRIVE_CACHE_DIR" ] && [ -d "$DRIVE_CACHE_DIR" ]; then
    echo "[drive-cache] Restoring cached models from ${DRIVE_CACHE_DIR} (mode=${DRIVE_CACHE_MODE})..."
    while IFS= read -r -d '' cf; do
        rel="${cf#${DRIVE_CACHE_DIR}/}"
        dest="${MODELS_DIR}/${rel}"
        [ -e "$dest" ] && continue
        mkdir -p "$(dirname "$dest")"
        if [ "$DRIVE_CACHE_MODE" = "copy" ]; then
            cp -f "$cf" "${dest}.tmp" && mv -f "${dest}.tmp" "$dest"
        else
            ln -sfn "$cf" "$dest"
        fi
    done < <(find "$DRIVE_CACHE_DIR" -type f -print0 2>/dev/null)
fi

UM_ARGS=(
    --vol-root "$IVIAI_ROOT"
    --profiles "$MODEL_PROFILES"
    --missing-only
    --no-install
    --repo "$REPO"
    --branch "$BRANCH"
)
[ -n "$INCLUDE_FILES" ] && UM_ARGS+=(--include-files "$INCLUDE_FILES")
if _is_truthy "$USE_LOCAL"; then
    UM_ARGS+=(--local)
fi
case "$(printf '%s' "$SKIP_TRT_MODE" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on) UM_ARGS+=(--skip-trt) ;;
    auto)          UM_ARGS+=(--skip-trt-auto) ;;
esac

echo "[models] Running update-models.sh ${UM_ARGS[*]}"
PREP_STATUS="$PREP_STATUS" HF_TOKEN="$HF_TOKEN" GITHUB_TOKEN="$GITHUB_TOKEN" \
    bash "${SERVER_DIR}/update-models.sh" "${UM_ARGS[@]}"

# Optional sync-back of newly downloaded non-symlink models to Google Drive cache.
if [ -n "$DRIVE_CACHE_DIR" ] && [ -d "$DRIVE_CACHE_DIR" ] && _is_truthy "$DRIVE_CACHE_SYNC_BACK"; then
    echo "[drive-cache] Syncing newly downloaded models back to ${DRIVE_CACHE_DIR}..."
    while IFS= read -r -d '' mf; do
        rel="${mf#${MODELS_DIR}/}"
        case "$rel" in
            .trash/*|.manifest.etags|.iviai-profiles.json|*.tmp|*.part|*/.tmp_hf_*/*|.tmp_hf_*/*) continue ;;
        esac
        dest="${DRIVE_CACHE_DIR}/${rel}"
        [ -e "$dest" ] && continue
        mkdir -p "$(dirname "$dest")"
        cp -f "$mf" "${dest}.tmp" && mv -f "${dest}.tmp" "$dest"
    done < <(find "$MODELS_DIR" -type f -print0 2>/dev/null)
fi

T_DL_END=$(now_s)

# ── Stage 4: comfy_boot ───────────────────────────────────────────────────────
CURRENT_STAGE="comfy_boot"
write_bootstrap_status "bootstrapping" "$CURRENT_STAGE"
T_BOOT_START=$(now_s)

cat > "${COMFYUI_DIR}/extra_model_paths.yaml" << YAML
iviai_colab:
  base_path: ${MODELS_DIR}
  checkpoints: checkpoints
  diffusion_models: diffusion_models
  unet: unet
  loras: loras
  vae: vae
  text_encoders: text_encoders
  clip_projections: clip_projections
  latent_upscale_models: latent_upscale_models
  LLM: LLM
  clip: clip
  clip_vision: clip_vision
  vae_approx: vae_approx
  ultralytics_bbox: ultralytics/bbox
  ultralytics_segm: ultralytics/segm
  sams: sams
  upscale_models: upscale_models
  frame_interpolation: frame_interpolation
YAML

mkdir -p "${MODELS_DIR}/tensorrt" "${MODELS_DIR}/onnx" "${COMFYUI_DIR}/models"
for sub in tensorrt onnx; do
    dest="${COMFYUI_DIR}/models/${sub}"
    [ -d "$dest" ] && [ ! -L "$dest" ] && rm -rf "$dest"
    ln -sfn "${MODELS_DIR}/${sub}" "$dest"
done

touch "$PREP_DONE"

if ! _is_truthy "$SKIP_COMFY_START"; then
    pkill -f "${SERVER_DIR}/pod_server.py" 2>/dev/null || true
    pkill -f "${COMFYUI_DIR}/main.py" 2>/dev/null || true
    sleep 1

    echo "[server] Launching pod_server.py (127.0.0.1:${POD_API_PORT}) + ComfyUI (127.0.0.1:${COMFYUI_PORT})..."
    nohup env \
        PYTHONPATH="${SERVER_DIR}" \
        IVIAI_PROVIDER="colab" \
        RUN_MODE="pod" \
        VOL_ROOT="${IVIAI_ROOT}" \
        COMFYUI_DIR="${COMFYUI_DIR}" \
        COMFYUI_PYTHON="${COMFYUI_PYTHON}" \
        COMFYUI_ENABLE_TRITON="${COMFYUI_ENABLE_TRITON}" \
        COMFY_LOG_PATH="${COMFY_LOG_PATH}" \
        UPDATE_MODELS_SCRIPT="${SERVER_DIR}/update-models.sh" \
        VOLUME_READ_ONLY="false" \
        MODEL_PROFILES="${MODEL_PROFILES}" \
        POD_API_HOST="127.0.0.1" \
        POD_API_PORT="${POD_API_PORT}" \
        COMFYUI_LISTEN="127.0.0.1" \
        COMFYUI_PORT="${COMFYUI_PORT}" \
        POD_API_KEY="${POD_API_KEY}" \
        POD_PUBLIC_URL="${POD_PUBLIC_URL}" \
        PREP_DONE="${PREP_DONE}" \
        PREP_STATUS="${PREP_STATUS}" \
        "$COMFYUI_PYTHON" "${SERVER_DIR}/pod_server.py" > "$POD_SERVER_LOG" 2>&1 < /dev/null &

    echo "[server] Waiting for ComfyUI + pod_server /health readiness..."
    READY=0
    for _ in $(seq 1 150); do
        HEALTH_STATE=$(curl -fsS "http://127.0.0.1:${POD_API_PORT}/health" 2>/dev/null | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
    st = str(d.get("comfyui") or "")
    if st == "failed":
        print("failed:" + str(d.get("comfyui_error") or "unknown"))
    else:
        print(st)
except Exception:
    print("")
' 2>/dev/null || true)
        if [ "$HEALTH_STATE" = "ready" ]; then
            READY=1
            echo "[server] ComfyUI + pod_server /health READY."
            break
        elif [[ "$HEALTH_STATE" == failed:* ]]; then
            echo "[server] ERROR: ComfyUI failed to boot: ${HEALTH_STATE#failed:}" >&2
            break
        fi
        sleep 2
    done
    if [ "$READY" != "1" ]; then
        echo "[server] ERROR: pod_server/ComfyUI did not become ready" >&2
        echo "=== ${POD_SERVER_LOG} ===" >&2
        tail -n 40 "$POD_SERVER_LOG" >&2 || true
        echo "=== ${COMFY_LOG_PATH} ===" >&2
        tail -n 40 "$COMFY_LOG_PATH" >&2 || true
        exit 1
    fi
fi

T_BOOT_END=$(now_s)
DISK_AFTER_KB=$(df -k "$IVIAI_ROOT" 2>/dev/null | awk 'NR==2{print $4}' || echo "0")
DISK_AFTER_GB=$(awk -v kb="$DISK_AFTER_KB" 'BEGIN{printf "%.1f", kb/1048576}')

# ── Stage 5: ready ────────────────────────────────────────────────────────────
CURRENT_STAGE="ready"
SUMMARY_JSON=$(python3 - "$GPU_NAME" "$GPU_VRAM_MB" "$GPU_CC" "$DISK_FREE_GB" "$DISK_AFTER_GB" \
    "$SYS_PY_VER" "$COMFYUI_PYTHON" "$SYS_TORCH_INFO" "$MODEL_PROFILES" "$BUNDLE_USED" \
    "$(( T_ENV_END - T_ENV_START ))" "$(( T_RT_END - T_RT_START ))" \
    "$(( T_DL_END - T_DL_START ))" "$(( T_BOOT_END - T_BOOT_START ))" \
    "$(( T_BOOT_END - T_START ))" << 'PY'
import json, sys
(
    gpu_name, vram_mb, gpu_cc, disk_before, disk_after,
    sys_py, comfy_py, torch_info, profiles, bundle_used,
    env_s, rt_s, dl_s, boot_s, total_s,
) = sys.argv[1:16]
print(json.dumps({
    "gpu_name": gpu_name,
    "gpu_vram_mb": int(float(vram_mb or 0)),
    "gpu_compute_cap": gpu_cc,
    "disk_free_before_gb": float(disk_before),
    "disk_free_after_gb": float(disk_after),
    "system_python": sys_py,
    "comfyui_python": comfy_py,
    "torch_info": torch_info,
    "profiles": [p.strip() for p in profiles.split(",") if p.strip()],
    "bundle_used": bundle_used == "1",
    "env_check_s": int(env_s),
    "runtime_setup_s": int(rt_s),
    "models_download_s": int(dl_s),
    "comfy_boot_s": int(boot_s),
    "total_s": int(total_s),
}))
PY
)
write_bootstrap_status "ready" "ready" "" "$SUMMARY_JSON"
BOOTSTRAP_FINISHED=1
echo "__IVIAI_COLAB_READY__:${SUMMARY_JSON}"
