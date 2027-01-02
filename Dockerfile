# iviai-server — V2-only multi-model ComfyUI server (Serverless + Pod + self-hosted, CUDA 13.0)
ARG BASE_IMAGE=marcoscmonteiro/iviai-server-base:cu130-pt210
FROM ${BASE_IMAGE}

ENV GIT_TERMINAL_PROMPT=0

# ──────────────────────────────────────────────────────────────────────────────
# Custom nodes — SSoT driven by custom-nodes.json (pinned commit SHA / release tag)
# ──────────────────────────────────────────────────────────────────────────────
COPY custom-nodes.json /opt/serverless/custom-nodes.json
COPY fetch_custom_nodes.py /opt/serverless/fetch_custom_nodes.py
RUN sed -i 's/\r$//' /opt/serverless/custom-nodes.json /opt/serverless/fetch_custom_nodes.py

ARG NODES_BUST=0
RUN echo "nodes bust: ${NODES_BUST}" && \
    python3 /opt/serverless/fetch_custom_nodes.py \
        --manifest /opt/serverless/custom-nodes.json \
        --dest /opt/comfyui-baked/custom_nodes \
        --layer core

# Custom nodes — MiniMax H3 Two-Pass (2D Latent Upscaler + FilmGrainLTXV; no extra pip requirements)
RUN python3 /opt/serverless/fetch_custom_nodes.py \
        --manifest /opt/serverless/custom-nodes.json \
        --dest /opt/comfyui-baked/custom_nodes \
        --layer mmh3_twopass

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
RUN mkdir -p /opt/comfyui-baked/models/{vae,vae_approx,diffusion_models,unet,text_encoders,clip_projections,loras,checkpoints,latent_upscale_models,upscale_models,frame_interpolation,LLM,clip,clip_vision,ultralytics/bbox,sams}

# ──────────────────────────────────────────────────────────────────────────────
# Dual-mode entrypoint (Serverless + Pod) + V2-only handler + Pod API server
# ──────────────────────────────────────────────────────────────────────────────
COPY handler.py /opt/serverless/handler.py
COPY pod_server.py /opt/serverless/pod_server.py
COPY stage_global_models.py /opt/serverless/stage_global_models.py
COPY patch_upscaler_aspect.py /opt/serverless/patch_upscaler_aspect.py
COPY serverless-entrypoint.sh /opt/serverless/entrypoint.sh
COPY update-models.sh /opt/serverless/update-models.sh
COPY colab-bootstrap.sh /opt/serverless/colab-bootstrap.sh
COPY manifests /opt/serverless/manifests
COPY models-deprecated.txt /opt/serverless/models-deprecated.txt
RUN sed -i 's/\r$//' /opt/serverless/entrypoint.sh /opt/serverless/update-models.sh /opt/serverless/colab-bootstrap.sh /opt/serverless/patch_upscaler_aspect.py /opt/serverless/manifests/*.txt /opt/serverless/models-deprecated.txt && \
    chmod +x /opt/serverless/entrypoint.sh /opt/serverless/update-models.sh /opt/serverless/colab-bootstrap.sh && \
    python3 /opt/serverless/patch_upscaler_aspect.py /opt/comfyui-baked/custom_nodes/ComfyUI-Upscaler-TensorRT-Auto/utilities.py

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

ARG PROJECT_NAME="iviai-server"
ARG APP_VERSION="v1.5.1"
ARG BUILD_NUMBER="0"

LABEL org.opencontainers.image.title="${PROJECT_NAME}" \
      org.opencontainers.image.version="${APP_VERSION}-build.${BUILD_NUMBER}" \
      org.opencontainers.image.description="${PROJECT_NAME} (${APP_VERSION}-build.${BUILD_NUMBER}) — V2-only multi-model ComfyUI dual-mode worker (Serverless + Pod)"

ENTRYPOINT ["/opt/serverless/entrypoint.sh"]
