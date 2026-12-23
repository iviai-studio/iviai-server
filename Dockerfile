# iviau-server — V2-only multi-model ComfyUI server (Serverless + Pod + self-hosted, CUDA 13.0)
ARG BASE_IMAGE=marcoscmonteiro/iviau-server-base:cu130-pt210
FROM ${BASE_IMAGE}

ENV GIT_TERMINAL_PROMPT=0

# ──────────────────────────────────────────────────────────────────────────────
# Custom nodes — Core / Universal layer (pinned by commit SHA / release tag)
# ──────────────────────────────────────────────────────────────────────────────
ARG NODES_BUST=0
RUN echo "nodes bust: ${NODES_BUST}" && dl() { \
    local user="$1" repo="$2" ref="$3" dir="$4"; \
    local dest="/opt/comfyui-baked/custom_nodes/$dir"; \
    echo "Fetching $user/$repo ($ref) -> $dir"; \
    rm -rf "$dest" && mkdir -p "$dest" && \
    git -C "$dest" init -q && \
    git -C "$dest" fetch --depth 1 "https://github.com/$user/$repo.git" "$ref" && \
    git -C "$dest" checkout -q FETCH_HEAD; \
  } && \
    cd /opt/comfyui-baked/custom_nodes && \
    dl Kosinkadink ComfyUI-VideoHelperSuite 079c7abc852394afeec2f516696b13372e23fb35 ComfyUI-VideoHelperSuite && \
    dl yolain ComfyUI-Easy-Use f552f400d00bd4d5f9b87fde72ec5759a7626a10 ComfyUI-Easy-Use && \
    dl huchukato ComfyUI-QwenVL-Mod 1062274f3278b093c8916b76b53331931ee92966 ComfyUI-QwenVL-Mod && \
    dl huchukato ComfyUI-RIFE-TensorRT-Auto 613508ec49689b7075bccbeb39dbb816478cefd6 ComfyUI-RIFE-TensorRT-Auto && \
    dl huchukato ComfyUI-Upscaler-TensorRT-Auto 7cb04186a7e06333f49e6227f4af584a386ac9fd ComfyUI-Upscaler-TensorRT-Auto && \
    dl huchukato ComfyUI-TagForge v2.3.0 ComfyUI-TagForge && \
    dl huchukato ComfyUI-PerfectVideoResolution f687a3bda12a905fab313e08152d57e04f60c8c6 ComfyUI-PerfectVideoResolution && \
    dl huchukato ComfyUI-MiniMaxH3-Director-Enhanced cb9ecf29698b86ff5515d0dcf39878941c42c2b5 ComfyUI-MiniMaxH3-Director-Enhanced && \
    dl huchukato ComfyUI-LTX-Director-Enhanced 054dfbf74f33b6d89e8a391009eb8489fdb3848d ComfyUI-LTX-Director-Enhanced && \
    dl pixaroma ComfyUI-Pixaroma 9f1c6f0eae109f89b7c2f751fe25e81d5a0ad1db ComfyUI-Pixaroma && \
    dl kijai ComfyUI-KJNodes 01cec8f4519e35fdbd4f3e40c8e72bcf3fe692db ComfyUI-KJNodes && \
    dl ltdrdata ComfyUI-Impact-Pack 662a650a1242881b6f364bb8c23a34e7fe5686a8 ComfyUI-Impact-Pack && \
    dl ltdrdata ComfyUI-Impact-Subpack b4bf952cde06df01eb3deff27d6dc6a9fc9d464a ComfyUI-Impact-Subpack && \
    dl rgthree rgthree-comfy 274be266c91a00b99123230ba6b7cba210e48fd5 rgthree-comfy && \
    dl huchukato ComfyUI-HuggingFace 406c2bb4312e6b03901c1634b4312eccbf3b5432 ComfyUI-HuggingFace && \
    dl lbouaraba comfyui-krea2edit 13ef60f20828949becada815d3cbc371eb5ccaab comfyui-krea2edit && \
    rm -rf /opt/comfyui-baked/custom_nodes/*/.git

# Custom nodes — MiniMax H3 Two-Pass (2D Latent Upscaler + FilmGrainLTXV; no extra pip requirements)
RUN dl() { \
    local user="$1" repo="$2" ref="$3" dir="$4"; \
    local dest="/opt/comfyui-baked/custom_nodes/$dir"; \
    rm -rf "$dest" && mkdir -p "$dest" && \
    git -C "$dest" init -q && \
    git -C "$dest" fetch --depth 1 "https://github.com/$user/$repo.git" "$ref" && \
    git -C "$dest" checkout -q FETCH_HEAD; \
  } && \
    dl LBH-123-AI Comfyui_Minimax_h3_latent_Upscaler f34cadb19f10fee7e36091b690cac39b4eb40573 Comfyui_Minimax_h3_latent_Upscaler && \
    dl boobkake22 ComfyUI-FilmGrainLTXV 93266a0efcf093cbf197f89ff51a2892a0f4cc1b ComfyUI-FilmGrainLTXV && \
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
