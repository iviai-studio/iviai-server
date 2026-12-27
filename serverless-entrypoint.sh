#!/bin/bash
# Dual-mode entrypoint (Serverless + Pod) for iviai-server (IVIAI Studio, V2-only).
set -e

MODE="${RUN_MODE:-auto}"
if [ "$MODE" = "auto" ]; then
    if [ -n "${RUNPOD_ENDPOINT_ID:-}" ]; then
        MODE="serverless"
    elif [ -n "${RUNPOD_POD_ID:-}" ]; then
        MODE="pod"
    else
        MODE="serverless"
    fi
fi

if [ -z "${VOL_ROOT:-}" ]; then
    if [ -d /runpod-volume ]; then
        VOL_ROOT="/runpod-volume"
    else
        VOL_ROOT="/workspace"
    fi
fi
export VOL_ROOT

VOLUME_READ_ONLY="${VOLUME_READ_ONLY:-true}"
export VOLUME_READ_ONLY
GLOBAL_STAGE_LOCAL="${GLOBAL_STAGE_LOCAL:-false}"
export GLOBAL_STAGE_LOCAL
GLOBAL_VOL_ROOT="${GLOBAL_VOL_ROOT:-/mnt/global-volume}"
export GLOBAL_VOL_ROOT
LOCAL_MODELS_DIR="${LOCAL_MODELS_DIR:-/opt/local-models}"
export LOCAL_MODELS_DIR
_is_truthy() {
    case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in
        1|true|yes|on) return 0 ;;
        *) return 1 ;;
    esac
}

COMFYUI_DIR="${COMFYUI_DIR:-/opt/comfyui-baked}"
export COMFYUI_DIR
export PATH="${COMFYUI_DIR}/.venv-${VENV_SUFFIX:-cu130}/bin:$PATH"

echo "entrypoint: mode=${MODE} vol_root=${VOL_ROOT} comfy_dir=${COMFYUI_DIR} volume_read_only=${VOLUME_READ_ONLY} global_stage_local=${GLOBAL_STAGE_LOCAL} profiles=${MODEL_PROFILES:-core,mmh3}"

export PREP_DONE="${PREP_DONE:-/tmp/comfy-prep.done}"
export PREP_STATUS="${PREP_STATUS:-/tmp/comfy-prep.status.json}"
rm -f "$PREP_DONE" "$PREP_STATUS"

(
    set -e
    trap 'touch "$PREP_DONE"' EXIT

    BAKED="/opt/comfyui-baked"

    if [ ! -f "$COMFYUI_DIR/main.py" ]; then
        echo "Materializing baked ComfyUI into workspace..."
        mkdir -p "$COMFYUI_DIR"
        cp -rP --preserve=mode --no-preserve=timestamps,ownership "$BAKED/." "$COMFYUI_DIR/"
    fi

    if [ -f "$COMFYUI_DIR/custom_nodes/ComfyUI-Upscaler-TensorRT-Auto/utilities.py" ]; then
        python3 /opt/serverless/patch_upscaler_aspect.py "$COMFYUI_DIR/custom_nodes/ComfyUI-Upscaler-TensorRT-Auto/utilities.py" || true
    fi
    if [ -f "$COMFYUI_DIR/custom_nodes/ComfyUI-QwenVL-Mod/gguf_models.json" ]; then
        python3 /opt/serverless/patch_qwenvl_gguf_models.py "$COMFYUI_DIR/custom_nodes/ComfyUI-QwenVL-Mod/gguf_models.json" || true
    fi

    MODELS_BASE_PATH="${VOL_ROOT}/models"
    if _is_truthy "$GLOBAL_STAGE_LOCAL" && [ -d "$GLOBAL_VOL_ROOT" ]; then
        MODELS_BASE_PATH="$LOCAL_MODELS_DIR"
        mkdir -p "$LOCAL_MODELS_DIR"
    fi

    cat > "$COMFYUI_DIR/extra_model_paths.yaml" << YAML
runpod_volume:
  base_path: ${MODELS_BASE_PATH}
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
YAML

    if ! _is_truthy "$VOLUME_READ_ONLY" && [ -d "$VOL_ROOT" ]; then
        cp -f --no-preserve=timestamps,ownership /opt/serverless/update-models.sh "${VOL_ROOT}/update-models.sh" 2>/dev/null || true
        cp -f --no-preserve=timestamps,ownership /opt/serverless/models-deprecated.txt "${VOL_ROOT}/models-deprecated.txt" 2>/dev/null || true
        mkdir -p "${VOL_ROOT}/manifests" 2>/dev/null || true
        cp -rf --no-preserve=timestamps,ownership /opt/serverless/manifests/. "${VOL_ROOT}/manifests/" 2>/dev/null || true
        chmod +x "${VOL_ROOT}/update-models.sh" 2>/dev/null || true
    fi

    if _is_truthy "$GLOBAL_STAGE_LOCAL" && [ -d "$GLOBAL_VOL_ROOT" ]; then
        python3 /opt/serverless/stage_global_models.py || echo "entrypoint: global model staging failed — jobs may error on missing models" >&2
    elif _is_truthy "$VOLUME_READ_ONLY"; then
        printf '{"status":"readonly","vol_root":"%s","error":null}\n' "$VOL_ROOT" > "$PREP_STATUS" 2>/dev/null || true
    elif _is_truthy "${VOLUME_AUTOPOPULATE:-false}"; then
        MANIFESTS_DIR=/opt/serverless/manifests /opt/serverless/update-models.sh --missing-only --local --no-install || echo "entrypoint: volume populate failed — jobs may error on missing models" >&2
    else
        printf '{"status":"disabled","vol_root":"%s","error":null}\n' "$VOL_ROOT" > "$PREP_STATUS" 2>/dev/null || true
    fi

    if _is_truthy "$GLOBAL_STAGE_LOCAL" && [ -d "$GLOBAL_VOL_ROOT" ]; then
        mkdir -p "$COMFYUI_DIR/models/tensorrt" "$COMFYUI_DIR/models/onnx"
        for sub in tensorrt onnx; do
            if [ -d "${LOCAL_MODELS_DIR}/$sub" ]; then
                dest="$COMFYUI_DIR/models/$sub"
                [ -d "$dest" ] && [ ! -L "$dest" ] && rm -rf "$dest"
                ln -sfn "${LOCAL_MODELS_DIR}/$sub" "$dest"
            fi
        done
    elif _is_truthy "$VOLUME_READ_ONLY"; then
        mkdir -p "$COMFYUI_DIR/models/tensorrt" "$COMFYUI_DIR/models/onnx"
    elif [ -d "$VOL_ROOT" ]; then
        mkdir -p "${VOL_ROOT}/models/tensorrt" "${VOL_ROOT}/models/onnx" "$COMFYUI_DIR/models"
        for sub in tensorrt onnx; do
            dest="$COMFYUI_DIR/models/$sub"
            [ -d "$dest" ] && [ ! -L "$dest" ] && rm -rf "$dest"
            ln -sfn "${VOL_ROOT}/models/$sub" "$dest"
        done
    fi
) &

if [ "$MODE" = "pod" ]; then
    if [ "${START_SSH:-true}" = "true" ] && command -v sshd >/dev/null 2>&1; then
        mkdir -p /var/run/sshd /root/.ssh
        chmod 700 /root/.ssh
        if [ -n "${PUBLIC_KEY:-}" ]; then
            echo "$PUBLIC_KEY" >> /root/.ssh/authorized_keys
            chmod 600 /root/.ssh/authorized_keys
        fi
        ssh-keygen -A >/dev/null 2>&1 || true
        /usr/sbin/sshd || echo "entrypoint: sshd failed to start (continuing)" >&2
    fi

    export COMFYUI_LISTEN="${COMFYUI_LISTEN:-0.0.0.0}"
    export COMFYUI_PORT="${COMFYUI_PORT:-8188}"

    exec python3 /opt/serverless/pod_server.py
fi

exec python3 /opt/serverless/handler.py
