# runpod-forgehub — V2-only multi-model ComfyUI dual-mode worker (Serverless + Pod, CUDA 13.0)
FROM marcoscmonteiro/runpod-forgehub-base:cu130-pt210

ENV GIT_TERMINAL_PROMPT=0

# ──────────────────────────────────────────────────────────────────────────────
# Custom nodes — Core / Universal layer
# ──────────────────────────────────────────────────────────────────────────────
ARG NODES_BUST=0
RUN echo "nodes bust: ${NODES_BUST}" && dl() { \
    local user="$1" repo="$2" branch="${3:-main}" dir="$4"; \
    echo "Cloning $user/$repo ($branch) -> $dir"; \
    git clone --depth 1 --branch "$branch" "https://github.com/$user/$repo.git" "/opt/comfyui-baked/custom_nodes/$dir"; \
  } && \
    cd /opt/comfyui-baked/custom_nodes && \
    dl Kosinkadink ComfyUI-VideoHelperSuite main ComfyUI-VideoHelperSuite && \
    dl yolain ComfyUI-Easy-Use main ComfyUI-Easy-Use && \
    dl huchukato ComfyUI-QwenVL-Mod main ComfyUI-QwenVL-Mod && \
    dl huchukato ComfyUI-RIFE-TensorRT-Auto master ComfyUI-RIFE-TensorRT-Auto && \
    dl huchukato ComfyUI-Upscaler-TensorRT-Auto master ComfyUI-Upscaler-TensorRT-Auto && \
    dl huchukato ComfyUI-TagForge v2.3.0 ComfyUI-TagForge && \
    dl huchukato ComfyUI-PerfectVideoResolution master ComfyUI-PerfectVideoResolution && \
    dl huchukato ComfyUI-MiniMaxH3-Director-Enhanced main ComfyUI-MiniMaxH3-Director-Enhanced && \
    rm -rf /opt/comfyui-baked/custom_nodes/ComfyUI-LTX-Director-Enhanced && \
    dl huchukato ComfyUI-LTX-Director-Enhanced main ComfyUI-LTX-Director-Enhanced && \
    dl pixaroma ComfyUI-Pixaroma main ComfyUI-Pixaroma && \
    rm -rf /opt/comfyui-baked/custom_nodes/ComfyUI-KJNodes && \
    dl kijai ComfyUI-KJNodes main ComfyUI-KJNodes && \
    dl ltdrdata ComfyUI-Impact-Pack Main ComfyUI-Impact-Pack && \
    dl ltdrdata ComfyUI-Impact-Subpack main ComfyUI-Impact-Subpack && \
    dl rgthree rgthree-comfy main rgthree-comfy && \
    dl huchukato ComfyUI-HuggingFace main ComfyUI-HuggingFace && \
    dl lbouaraba comfyui-krea2edit main comfyui-krea2edit && \
    rm -rf /opt/comfyui-baked/custom_nodes/*/.git

# Custom nodes — MiniMax H3 Two-Pass (2D Latent Upscaler + FilmGrainLTXV; no extra pip requirements)
RUN cd /opt/comfyui-baked/custom_nodes && \
    git clone --depth 1 --branch main "https://github.com/LBH-123-AI/Comfyui_Minimax_h3_latent_Upscaler.git" "/opt/comfyui-baked/custom_nodes/Comfyui_Minimax_h3_latent_Upscaler" && \
    git clone --depth 1 --branch main "https://github.com/boobkake22/ComfyUI-FilmGrainLTXV.git" "/opt/comfyui-baked/custom_nodes/ComfyUI-FilmGrainLTXV" && \
    rm -rf /opt/comfyui-baked/custom_nodes/Comfyui_Minimax_h3_latent_Upscaler/.git /opt/comfyui-baked/custom_nodes/ComfyUI-FilmGrainLTXV/.git

# ──────────────────────────────────────────────────────────────────────────────
# Requirements + RunPod serverless SDK
# ──────────────────────────────────────────────────────────────────────────────
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 aria2 \
    && rm -rf /var/lib/apt/lists/*

RUN bash -c 'cd /opt/comfyui-baked/custom_nodes && for node_dir in */; do \
        if [ -f "$node_dir/requirements.txt" ]; then \
            echo "Installing requirements for $node_dir..." && \
            pip install --no-cache-dir -c /opt/comfyui-runtime-constraints.txt -r "$node_dir/requirements.txt" || echo "Failed to install requirements for $node_dir"; \
        fi; \
    done' && \
    pip install --no-cache-dir --no-deps "transformers>=5.2.0" && \
    pip install --no-cache-dir -c /opt/comfyui-runtime-constraints.txt 'runpod>=1.12' aiohttp requests boto3 "huggingface_hub[cli]" hf_transfer && \
    pip cache purge && \
    find /usr /opt -name build_sam.py -exec sed -i 's|torch\.load(f)|torch.load(f, weights_only=False)|' {} + 2>/dev/null || true

# ──────────────────────────────────────────────────────────────────────────────
# Model dirs (populated on network volume via extra_model_paths.yaml)
# ──────────────────────────────────────────────────────────────────────────────
RUN mkdir -p /opt/comfyui-baked/models/{vae,vae_approx,diffusion_models,unet,text_encoders,clip_projections,loras,checkpoints,latent_upscale_models,upscale_models,LLM,clip,clip_vision,ultralytics/bbox,sams}

# ──────────────────────────────────────────────────────────────────────────────
# Dual-mode entrypoint (Serverless + Pod) + V2-only handler + Pod API server
# ──────────────────────────────────────────────────────────────────────────────
COPY handler.py /opt/serverless/handler.py
COPY pod_server.py /opt/serverless/pod_server.py
COPY patch_upscaler_aspect.py /opt/serverless/patch_upscaler_aspect.py
COPY patch_qwenvl_gguf_models.py /opt/serverless/patch_qwenvl_gguf_models.py
COPY serverless-entrypoint.sh /opt/serverless/entrypoint.sh
COPY populate-volume.sh /opt/serverless/populate-volume.sh
COPY update-models.sh /opt/serverless/update-models.sh
COPY manifests /opt/serverless/manifests
COPY models-deprecated.txt /opt/serverless/models-deprecated.txt
RUN sed -i 's/\r$//' /opt/serverless/entrypoint.sh /opt/serverless/populate-volume.sh /opt/serverless/update-models.sh /opt/serverless/patch_upscaler_aspect.py /opt/serverless/patch_qwenvl_gguf_models.py /opt/serverless/manifests/*.txt /opt/serverless/models-deprecated.txt && \
    chmod +x /opt/serverless/entrypoint.sh /opt/serverless/populate-volume.sh /opt/serverless/update-models.sh && \
    python3 /opt/serverless/patch_upscaler_aspect.py /opt/comfyui-baked/custom_nodes/ComfyUI-Upscaler-TensorRT-Auto/utilities.py && \
    python3 /opt/serverless/patch_qwenvl_gguf_models.py /opt/comfyui-baked/custom_nodes/ComfyUI-QwenVL-Mod/gguf_models.json

ARG MODEL_PROFILES="core,mmh3"

ENV COMFYUI_DIR="/opt/comfyui-baked" \
    COMFY_LOG_PATH="/tmp/comfy.log" \
    VOLUME_READ_ONLY="true" \
    VOLUME_AUTOPOPULATE="false" \
    JOB_TIMEOUT_S="1800" \
    VENV_SUFFIX="cu130" \
    RUN_MODE="auto" \
    POD_API_PORT="8000" \
    MODEL_PROFILES="${MODEL_PROFILES}"

EXPOSE 8188 8000

ARG PROJECT_NAME="runpod-forgehub"
ARG APP_VERSION="v0.1.0"
ARG BUILD_NUMBER="0"

LABEL org.opencontainers.image.title="${PROJECT_NAME}" \
      org.opencontainers.image.version="${APP_VERSION}-build.${BUILD_NUMBER}" \
      org.opencontainers.image.description="${PROJECT_NAME} (${APP_VERSION}-build.${BUILD_NUMBER}) — V2-only multi-model ComfyUI dual-mode worker (Serverless + Pod)"

ENTRYPOINT ["/opt/serverless/entrypoint.sh"]
