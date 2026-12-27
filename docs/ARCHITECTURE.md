# Architecture

`runpod-forgehub` is a V2-only, multi-model ComfyUI dual-mode worker (RunPod **Serverless** + **Pod**) designed to execute pre-resolved API-format `prompt_graph` payloads submitted by ForgeHub.

## System Flow

```mermaid
flowchart TD
    FH["ForgeHub Backend"] -->|"POST /run or /runsync (V2 prompt_graph + media_targets)"| MODE{"RUN_MODE"}
    MODE -->|"Serverless"| H["handler.py (runpod.serverless)"]
    MODE -->|"Pod (port 8000)"| PS["pod_server.py (aiohttp)"]
    PS -->|"executes"| H
    H -->|"upload media + /prompt + /history"| COMFY["ComfyUI (8188)"]
    H -->|"action: object_info / GET /object_info"| COMFY
    COMFY -->|"extra_model_paths.yaml"| VOL["Network Volume (/runpod-volume or /workspace)"]
    VOL -->|"MODEL_PROFILES (manifests/*.txt)"| POP["populate-volume.sh / update-models.sh"]
    H -->|">10MB outputs"| OFFLOAD["S3 or Pod /files/{job_id}/{filename}"]
```

## V2 Job Contract

- **Execution (`handler.py`):**
  - Requires `input.prompt_graph` as a non-empty ComfyUI API-format dict.
  - Rejects legacy V1 `workflow` templates and UI-canvas graphs (`nodes` list without `class_type`).
  - Runs preflight validation against `/object_info` (`_preflight_validate`): rejects missing custom nodes before media upload, and rejects missing `COMBO`-listed models/assets after parameter overrides (attaching `PREP_STATUS` failure details when available).
  - Uploads `images` (list), `video`, and `audio` to ComfyUI and patches them via `media_targets` (`{"images": ["<node_id>:<widget>"], "video": [...], "audio": [...]}`) or sequential loader fallback.
  - Substitutes generic `{{media:images[i]}}`, `{{media:video}}`, and `{{media:audio}}` placeholders inside any string/JSON widget (e.g. `LTXDirector.timeline_data`).
  - Prunes unfed `LoadImage`, `LoadVideo`, and `LoadAudio` nodes (cascading emptied consumers) and expands `%date:...%` tokens.
  - Applies optional `input.params` (`{"<node_id>:<widget>": value}`) overrides.
- **Introspection:**
  - `action: "health"` / `GET /health`: returns `api_version: 2`, `capabilities: ["v2_only", "media_targets", "object_info"]`, `profiles`, ComfyUI boot state, volume status, and `prep` (`PREP_STATUS` download summary).
  - `action: "object_info"` / `GET /object_info` (or `GET /object_info/{node_class}`): proxies ComfyUI `/object_info` for dynamic model and widget discovery.

## Dual-Mode Entrypoint

- `serverless-entrypoint.sh` auto-detects **Serverless** (`RUNPOD_ENDPOINT_ID` set) vs **Pod** (`RUNPOD_POD_ID` set without `RUNPOD_ENDPOINT_ID`), or honors explicit `RUN_MODE=pod|serverless`.
- In **Pod** mode, ComfyUI runs from `/opt/comfyui-baked` on local container disk (avoiding FUSE import hangs) while reading models from `/workspace/models`, exposing ComfyUI UI on port `8188` and the RunPod-compatible V2 API on port `8000`.
- **Pod Auth & Subprocess Secret Isolation:** `pod_server.py` reads `POD_API_KEY` strictly from `os.environ.get("POD_API_KEY")` with no fallback to `RUNPOD_API_KEY`. In `handler.py`, `_boot_comfy()` sanitizes ComfyUI's child process via `_comfy_subprocess_env()` (stripping `POD_API_KEY`, `RUNPOD_API_KEY`, and `S3_*` credentials while preserving `HF_TOKEN`), and `redact_secrets()` masks `iviai_pod_*` tokens and `S3_ACCESS_SECRET` in logs.

## Modular Model Profiles

- Controlled via `MODEL_PROFILES` (default `core,mmh3`), selecting atomic manifests under `manifests/<profile>.txt` (`core`, `mmh3`, `qwen21`, `krea2`, `pimpmypony`, `ltx25`) plus the `qwen-all` shortcut (`qwen21,krea2,pimpmypony`).
- `populate-volume.sh`, `update-models.sh`, and `handler.py` expand aliases and deduplicate profile names and `<subdir>\t<filename>` manifest entries.
- `update-models.sh` supports `models-deprecated.txt` pre-download GC, `--prune-models` (moving unreferenced models to `models/.trash/`), and `--clean-cache`.

## Base Image & Runtime Stack

- Built on top of the self-maintained sibling image `marcoscmonteiro/runpod-forgehub-base:cu130-pt210` (Ubuntu `24.04`, Python `3.12`, `cuda-minimal-build-13-0`, PyTorch `2.10.0+cu130`, ComfyUI `v0.49.3` baked at `/opt/comfyui-baked`, `sageattention==1.0.6`, `tensorrt_cu13==10.15.1.29`, `polygraphy==0.49.14`, and prebuilt `JamePeng/llama-cpp-python` `0.4.11+cu130`).
- `/opt/comfyui-runtime-constraints.txt` pins `torch`, `torchvision`, and `torchaudio` and is enforced via `-c` during custom-node and SDK `pip install` steps in `Dockerfile`.
- Runtime libraries (`torch`, `nvidia-*`, `tensorrt_cu13_libs`, `cuda-minimal-build-13-0`) stay baked in the container image on local disk rather than on the Network Volume to avoid FUSE import hangs and ABI drift; only model weights (`.safetensors`, `.gguf`, `.onnx`) live on the Network Volume.


## Global Volume Local Staging (`GLOBAL_STAGE_LOCAL=true`)
When `GLOBAL_STAGE_LOCAL=true` and `GLOBAL_VOL_ROOT` (`/mnt/global-volume`) is mounted, `serverless-entrypoint.sh` runs `/opt/serverless/stage_global_models.py` in the prep subshell before releasing `PREP_DONE`, configures `extra_model_paths.yaml` to read from `LOCAL_MODELS_DIR` (`/opt/local-models`), and symlinks `tensorrt`/`onnx` locally.
