# Backlog

- **Additional model profiles:** Add future ComfyUI model family manifests under `manifests/` as new `huchukato/runpod-*` stacks are onboarded (`ltx25`, `qwen21`, `krea2`, and `pimpmypony` are now included).
- **ForgeHub Phase A integration (Deliveries 3 & 4):** Wire `workflow_v1_transpiler.py` and Workflow Studio UX guardrails in `ForgeHub` so cloned V1 workflows target `runpod-forgehub` natively.
- **Live RunPod Pod & Serverless E2E verification:** Trigger `.github/workflows/docker-publish.yml` to verify dual-publish to Docker Hub (`marcoscmonteiro/runpod-forgehub:pod`, confirming public visibility on Docker Hub) and GHCR (`ghcr.io/marcoscmonteiro/runpod-forgehub:pod`), then run an end-to-end smoke test (health, `/object_info`, and a V2 `prompt_graph` job) on a live GPU Pod.
- **RunPod Hub publication:** Add media assets (`media/icon.png`) and publish `.runpod/hub.json` if desired.
- **Optional `cu128` (CUDA 12.8+) base image evaluation:** If broader RunPod GPU availability on CUDA 12.8/12.9 hosts is needed, test building `Dockerfile` against `huchukato/comfyui-base:cu128` (the minimum CUDA version supporting Blackwell `sm_100`/`sm_120` and `NVFP4`), verifying `comfy_kitchen` / ComfyUI support for `int8_convrot` and `nvfp4`, custom-node CUDA wheel installs, and auto-rebuild behavior for prebuilt TensorRT `10.15.1.29` engines (`manifests/core.txt`).
