# Decision Log

## ADR-001: Sibling Repository Decoupled from Legacy `runpod-minimax-h3`
- **Date:** 2026-12-13
- **Status:** Accepted
- **Context:** `runpod-minimax-h3` serves legacy V1 workflows and is tied to MiniMax H3. Modifying it in-place risked breaking existing V1 endpoints and coupling future models to legacy code.
- **Decision:** Create `runpod-forgehub` as a clean sibling repository while keeping `runpod-minimax-h3` frozen as legacy.
- **Consequences:** Zero regression risk on legacy endpoints, clean RunPod Hub compatibility, and independent CI/CD.

## ADR-002: Strict V2-Only `prompt_graph` Contract
- **Date:** 2026-12-13
- **Status:** Accepted
- **Context:** Supporting both V1 `workflow` templates and V2 `prompt_graph` payloads in the same worker perpetuates model-specific `_patch()` heuristics.
- **Decision:** Require `input.prompt_graph` in ComfyUI API format and fail fast on V1 `workflow` or UI-canvas payloads.
- **Consequences:** Worker code stays small and model-agnostic; ForgeHub owns V1→V2 transpilation and parameter resolution.

## ADR-003: Modular `MODEL_PROFILES` Manifests
- **Date:** 2026-12-13
- **Status:** Accepted
- **Context:** A monolithic `models-manifest.txt` cannot scale cleanly across multiple model families without forcing every volume to download every model.
- **Decision:** Split manifests into `manifests/<profile>.txt` (`core.txt`, `mmh3.txt`, etc.) selected via `MODEL_PROFILES` (default `core,mmh3`).
- **Consequences:** One image serves both dedicated single-family endpoints and multi-model Pods.

## ADR-004: ComfyUI `/object_info` Introspection on Pod and Serverless
- **Date:** 2026-12-13
- **Status:** Accepted
- **Context:** ForgeHub's Workflow Studio and V1→V2 transpiler need to discover available models and node widget schemas on the remote worker, matching Comfy Cloud capabilities.
- **Decision:** Expose `action: "object_info"` in `handler.py` and `GET /object_info` (plus `/object_info/{node_class}`) in `pod_server.py`.
- **Consequences:** ForgeHub can introspect RunPod workers dynamically without hardcoding model filenames.

## ADR-005: Dual-Mode Docker Image Automated via GitHub Actions
- **Date:** 2026-12-13
- **Status:** Accepted
- **Context:** Users deploy the same stack on RunPod Pods (for interactive ComfyUI + ForgeHub API) and RunPod Serverless.
- **Decision:** Automate gated unit tests + Docker build/push to `ghcr.io/marcoscmonteiro/runpod-forgehub` on `main` and `v*` tags, publishing both `latest` and `pod` tags (plus `workflow_dispatch` overrides for `model_profiles` and `extra_tag`).
- **Consequences:** Ready-to-use Pod and Serverless images are built automatically on every verified push.

## ADR-006: Generic Media Placeholders (`{{media:...}}`) in V2 Prompt Graphs
- **Date:** 2026-12-13
- **Status:** Accepted
- **Context:** Multi-scene Director nodes (such as `LTXDirector`) and future composite nodes reference uploaded media filenames inside JSON string widgets (`timeline_data`) rather than dedicated `LoadImage`/`LoadVideo`/`LoadAudio` nodes.
- **Decision:** Support `{{media:images[i]}}`, `{{media:video}}`, and `{{media:audio}}` placeholder substitution across all string inputs in `_patch_v2()`, and include `ComfyUI-MiniMaxH3-Director-Enhanced` in the image.
- **Consequences:** ForgeHub can compile complex multi-scene timelines referencing uploaded media without adding model-specific logic to `handler.py`.

## ADR-007: Preflight Node/Model Validation and Explicit Volume Prep Status
- **Date:** 2026-12-13
- **Status:** Accepted
- **Context:** When a V2 job targeted a worker missing required custom nodes or models (including when `populate-volume.sh` failed or was still running), failures were either obscured by raw ComfyUI HTTP 400 dumps after wasted media uploads, or silently bypassed by `_wait_prep()` timeouts and `populate-volume.sh` returning exit code `0`.
- **Decision:**
  1. Validate `prompt_graph` against cached ComfyUI `/object_info` in `handler.py` (`_preflight_validate`): fail fast on missing `class_type` nodes **before** uploading media, and validate `COMBO`-listed model/asset inputs after `_apply_node_params` (refreshing `/object_info` once on mismatch).
  2. Parse ComfyUI `/prompt` JSON `node_errors` (`_format_prompt_error`) into concise human-readable errors.
  3. Write atomic preparation telemetry (`PREP_STATUS` JSON) from `populate-volume.sh` and `serverless-entrypoint.sh`, return exit code `1` on failed downloads, raise `TimeoutError` in `_wait_prep()` on timeout, and expose `prep` in `health_payload()`.
- **Consequences:** Unprepared workers fail fast with actionable node/model diagnostics and expose download failures via `/health`, without adding on-demand model downloads or model-specific logic.

## ADR-008: Dual-Registry Image Publishing (Docker Hub + GHCR)
- **Date:** 2026-12-13
- **Status:** Accepted
- **Context:** RunPod templates and public consumers often expect images on Docker Hub, while existing references and build caching already use GHCR (`ghcr.io/marcoscmonteiro/runpod-forgehub`). Switching exclusively to Docker Hub would break existing GHCR references and expose a `:buildcache` tag publicly on Docker Hub.
- **Decision:** Update `.github/workflows/docker-publish.yml` to authenticate to both GHCR (`GITHUB_TOKEN`) and Docker Hub (`vars.DOCKERHUB_USERNAME` with fallback `marcoscmonteiro` + `secrets.DOCKERHUB_TOKEN`), pass both image repositories to `docker/metadata-action`, and keep `cache-from`/`cache-to` on GHCR.
- **Consequences:** A single `docker/build-push-action` run publishes identical tags to both registries without duplicating builds or polluting Docker Hub with `:buildcache`. Repository public visibility on Docker Hub must be ensured in Docker Hub settings.

## ADR-009: Keep `cu130` Base Image and Expand RunPod CUDA Allowlist to `13.4`
- **Date:** 2026-12-14
- **Status:** Accepted
- **Context:** Evaluated whether `runpod-forgehub` should downgrade from `huchukato/comfyui-base:cu130` to CUDA 12.x (`cu128` is available on Docker Hub; `cu124`/`cu126` are not) and whether host drivers newer than CUDA 13.2 pose compatibility risks. Going below CUDA 12.8 drops native Blackwell (`sm_100`/`sm_120`) and `NVFP4` (`qwen3vl_32b_heretic_minimax_h3_nvfp4.safetensors`) support, while `cu130` containers remain backward-compatible with newer NVIDIA host drivers (CUDA 13.3, 13.4+). Additionally, omitting `allowedCudaVersions` in `.runpod/hub.json` would allow RunPod Hub to schedule the `cu130` image onto CUDA 12.x hosts, causing driver mismatches.
- **Decision:** Keep `huchukato/comfyui-base:cu130` in `Dockerfile`, expand `allowedCudaVersions` in `.runpod/hub.json` and `.runpod/tests.json` to `["13.0", "13.1", "13.2", "13.3", "13.4"]`, and document in `README.md` that RunPod Template/Endpoint CUDA settings take precedence over `.runpod/` metadata.
- **Consequences:** RunPod Hub deployments can schedule onto CUDA 13.3 and 13.4 hosts without exposing `cu130` to incompatible CUDA 12.x hosts, while Template/Endpoint deployments remain governed by their own RunPod UI settings. Any future downgrade to `cu128` requires verifying `int8_convrot`/`nvfp4` support, custom-node wheels, and TensorRT engine rebuilds.

## ADR-010: Patch `ComfyUI-Upscaler-TensorRT-Auto` Aspect Ratio at Build and Boot Time
- **Date:** 2026-12-14
- **Status:** Accepted
- **Context:** Upstream `huchukato/ComfyUI-Upscaler-TensorRT-Auto/utilities.py` (`get_final_resolutions`) excluded preset targets (`HD`, `FHD`, `1080p`, `2k`, `2K`, `4k`, `4K`) from portrait dimension swapping, distorting portrait videos (e.g. `1152×2048` stretched to `2560×1440`) and forcing non-16:9 ratios into 16:9.
- **Decision:** Add an idempotent stdlib-only patch script (`patch_upscaler_aspect.py`) that replaces `get_final_resolutions` with an orientation-aware bounding-box fit rounded to even dimensions (`yuv420p`-safe), run it at build time in `Dockerfile` (fail-fast if upstream changes) and idempotently on boot in `serverless-entrypoint.sh` (for pre-existing persistent workspaces), backed by unit tests in `tests/test_patch_upscaler_aspect.py`.
- **Consequences:** Portrait, square, and non-16:9 videos upscale without distortion under fixed resolution presets while scale multipliers (`2x`, `3x`, `4x`, `none`) remain unchanged; requires rebuilding/publishing the Docker image for live RunPod workers.

## ADR-011: Unified ComfyUI Image with Atomic Model Profiles & `qwen-all` Alias
- **Date:** 2026-12-15
- **Status:** Accepted
- **Context:** Incorporating `huchukato/runpod-qwen21` (Qwen Image 2.1, Krea 2, Pony/Illustrious) and `huchukato/runpod-ltx-25` (LTX 2.5) into `runpod-forgehub` without bloating every Network Volume (~60 GB+ per family). Meanwhile, `huchukato/runpod-audiobook` is a standalone Python/TTS service (`python:3.12-slim` + `cu128` + baked Qwen3-TTS/Kokoro), not a ComfyUI worker.
- **Decision:**
  1. Keep a single ComfyUI Docker image (`runpod-forgehub`) with all required custom nodes baked in (`rgthree-comfy`, `ComfyUI-HuggingFace`, `comfyui-krea2edit`, `ComfyUI-LTX-Director-Enhanced`), while keeping `runpod-audiobook` as a separate non-ComfyUI image.
  2. Split `runpod-qwen21` into atomic manifests (`manifests/qwen21.txt`, `manifests/krea2.txt`, `manifests/pimpmypony.txt`) and add `manifests/ltx25.txt`, keeping `MODEL_PROFILES` default as `core,mmh3`.
  3. Support the `qwen-all` shortcut alias (`qwen21,krea2,pimpmypony`) and profile/entry deduplication across `handler.py`, `populate-volume.sh`, and `update-models.sh`, plus `update-models.sh` `--prune-models` / `--clean-cache` / deprecated GC and `MODEL_PROFILES` PID 1 env precedence fix.
- **Consequences:** Operators can provision only the exact model families needed per RunPod endpoint/pod while sharing one CI/CD image.

## ADR-012: Replace `Qwen3.5-9B` GGUF with `Qwen3.8-27B-Heretic-RVN-Q4_K_M` + Unsloth `mmproj`
- **Date:** 2026-12-17
- **Status:** Accepted
- **Context:** `manifests/core.txt` shipped `Qwen3.5-9B-The-Defiant-Fable-Uncnr-Heretic-NEO-MAX-Q6_K.gguf` paired with a generic `mmproj-BF16.gguf`. Live validation on a 23 GB GPU RunPod Pod showed that `0bserverx/Qwen3.8-27B-Heretic-Abliterated-Uncensored-GGUF` (`RVN-Q4_K_M.gguf`, 15.41 GB) paired with Unsloth's official `mmproj-BF16.gguf` (0.87 GB) runs natively on the existing `cu130` `llama-cpp-python` build, produces clean single-paragraph visual prompts with zero `<think>` leakage and minimal refusals (KL ≈ 0.0085), and fully unloads VRAM (`236 MiB / 23034 MiB`) when `keep_model_loaded: false`. Two migration hazards were identified: (1) `populate-volume.sh` skips existing filenames, so reusing `mmproj-BF16.gguf` would leave the stale `Qwen3.5-9B` projector on existing Network Volumes; (2) unregistered GGUF files get a `[local]` prefix in `QwenVL_Unified` and are invisible to `LTXDirector.enhancer_model`.
- **Decision:**
  1. Update `manifests/core.txt` to download `Qwen3.8-27B-Heretic-RVN-Q4_K_M.gguf` (`0bserverx` RVN `Q4_K_M`) and save Unsloth's `mmproj-BF16.gguf` under the explicit filename `mmproj-Qwen3.8-27B-BF16.gguf`.
  2. Add both legacy files (`LLM/GGUF/Qwen3.5-9B-The-Defiant-Fable-Uncnr-Heretic-NEO-MAX-Q6_K.gguf` and `LLM/GGUF/mmproj-BF16.gguf`) to `models-deprecated.txt` so `populate-volume.sh` / `update-models.sh` garbage-collect them before downloading the new pair, and enforce zero active/deprecated overlap in `tests/test_manifests.py`.
  3. Add an idempotent patch script `patch_qwenvl_gguf_models.py` (run in `Dockerfile` and `serverless-entrypoint.sh`, tested in `tests/test_patch_qwenvl_gguf_models.py`) to register `Qwen3.8-27B-Heretic-RVN-GGUF` in `ComfyUI-QwenVL-Mod/gguf_models.json`.
- **Consequences:** Both `QwenVL_Unified*` (`GGUF: Qwen3.8-27B-Heretic-RVN-Q4_K_M.gguf`) and `LTXDirector` (`Qwen3.8-27B-Heretic-RVN-GGUF :: Qwen3.8-27B-Heretic-RVN-Q4_K_M.gguf`) resolve the pre-populated files cleanly without `[local]` prefixes or stale `mmproj` collisions; `core` profile disk footprint increases from ~7.2 GB to ~17 GB.

## ADR-013: Manifest Storage Estimation via HTTP `HEAD` and `manifest-storage-sync` Project Skill
- **Date:** 2026-12-17
- **Status:** Accepted
- **Context:** Model profile size estimates in `README.md` were hand-maintained approximations that drifted from actual Hugging Face weights (e.g., `qwen21` listed as ~30 GB vs. 17.69 GiB actual, `krea2` as ~15 GB vs. 20.71 GiB actual), and individual `manifests/*.txt` files had no per-manifest storage headers for operators provisioning RunPod Network Volumes.
- **Decision:**
  1. Compute exact remote file sizes via HTTP `HEAD` (with 1-byte `Range` `GET` fallback) using a stdlib-only script (`runpod-forgehub/.agents/skills/manifest-storage-sync/scripts/sync_manifest_storage.py`), reporting both binary **GiB** (`1024³`) and decimal **GB** (`1000³`).
  2. Store `# Estimated storage: <GiB> GiB (<GB> GB) — <N> files (verified YYYY-MM-DD)` in each `manifests/*.txt` header (ignored by `populate-volume.sh` and `test_manifests.py`) and keep `README.md` profile estimates synchronized.
  3. Enforce this workflow via the `manifest-storage-sync` project skill (`.agents/skills/manifest-storage-sync/SKILL.md`, mirrored at workspace root for parent-folder discovery).
- **Consequences:** Operators get verified storage requirements per profile (`core`: 16.78 GiB, `mmh3`: 84.37 GiB, `qwen21`: 17.69 GiB, `krea2`: 20.71 GiB, `pimpmypony`: 13.14 GiB, `ltx25`: 43.36 GiB; 191.13 GiB / 205.22 GB deduplicated across all 38 unique files) without downloading weights, and future manifest edits automatically trigger header/doc updates.

## ADR-014: Unified Application-Level Read-Only Volume Mode & Cloudflare R2 Compatibility
- **Date:** 2026-12-18
- **Status:** Accepted
- **Context:** RunPod Global Volumes provide region-independent GPU availability and a 100 GB free tier, but do not expose a native RunPod S3 API for >10 MB output offload, and RunPod containers lack `CAP_SYS_ADMIN` (preventing `mount -o remount,ro`) and have no `:ro` mount toggle.
- **Decision:**
  1. Enforce strict application-level read-only by default (`VOLUME_READ_ONLY=true`, `VOLUME_AUTOPOPULATE=false`) for both Serverless and Pod modes: run ComfyUI from `/opt/comfyui-baked`, log to `/tmp/comfy.log`, store Pod outputs in `/tmp/pod_outputs`, keep `tensorrt`/`onnx` on local container disk, and skip all writes to `${VOL_ROOT}`.
  2. Perform model population/updates via a low-cost RunPod CPU Pod running `/opt/serverless/update-models.sh --profiles ...`.
  3. Update `_s3_client()` in `handler.py` to support Cloudflare R2 (`s3v4`, `region_name="auto"` for `*.r2.cloudflarestorage.com`, `when_required` checksums) while preserving full compatibility with `s3api-<dc>.runpod.io`.
- **Consequences:** Global Volumes work safely in both Serverless and Pod modes with zero volume writes, and operators can still opt into legacy writable volumes on Pods via `VOLUME_READ_ONLY=false`.

## ADR-015: Real-Time ComfyUI WebSocket Progress, Hybrid Live Preview, and Read-Only-Safe Pod Maintenance

- **Status:** Accepted
- **Date:** 2026-12-19
- **Context:** Pod and Serverless jobs lacked real-time step progress, GPU cancellation on `/cancel`, live previews, and safe log/maintenance endpoints.
- **Decision:**
  1. Call `POST /interrupt` on ComfyUI in best-effort mode only when cancelling `IN_PROGRESS` jobs (never for `IN_QUEUE`).
  2. Connect `_queue_and_wait()` to ComfyUI `/ws` before `POST /prompt`, falling back silently to `/history/{prompt_id}` polling if WS disconnects.
  3. Use a keep-latest `_PreviewReporter` with a 512 KB hybrid cutoff (inline `b64` vs S3/Pod `/files` offload) and non-destructive in-memory `ModelPreviewOverrideKJ` injection.
  4. Redact secret env vars and token patterns in `/logs` and `/logs/stream`, and block `POST /maintenance/update-models` with HTTP `409` when `VOLUME_READ_ONLY=true`.

## ADR-016: Self-Maintained Base Image (`runpod-forgehub-base:cu130-pt210`) & Runtime Upgrade Risk Analysis

- **Date:** 2026-12-20
- **Status:** Accepted
- **Context:** `runpod-forgehub` previously depended on the third-party rolling tag `huchukato/comfyui-base:cu130` (Ubuntu 24.04, Python 3.12, CUDA 13.0, PyTorch `2.10.0+cu130`, ComfyUI `v0.49.3`), which bundled unused Pod tools (JupyterLab, `jupyterlab_nvdashboard`, FileBrowser, `/start.sh`) and coupled ComfyUI/PyTorch/CUDA lifecycle and supply-chain stability to an external repository. Additionally, we evaluated image size reduction options (`tensorrt_cu13_libs`, `cuda-minimal-build-13-0`, Two-Pass Latent Upscaling vs. TensorRT nodes) and upgrading PyTorch/CUDA (`2.14.1+cu130`, `2.15.0+cu132`, `2.16.0+cu132`).
- **Decision:**
  1. **Self-maintained base image:** Create a sibling repository `marcoscmonteiro/runpod-forgehub-base` (dual-published to Docker Hub and GHCR, ~7.8 GB) with 1:1 runtime parity (`Ubuntu 24.04`, `Python 3.12`, `cuda-minimal-build-13-0`, `torch==2.10.0+cu130`, `torchvision==0.25.0+cu130`, `torchaudio==2.10.0+cu130`, `ComfyUI v0.49.3`, `sageattention==1.0.6`, `tensorrt_cu13==10.15.1.29`, `polygraphy==0.49.14`, and prebuilt `JamePeng/llama-cpp-python` `0.4.11+cu130`), stripping JupyterLab and FileBrowser.
  2. **Switch `runpod-forgehub` base & enforce constraints:** Update `Dockerfile` to `FROM marcoscmonteiro/runpod-forgehub-base:cu130-pt210` and pass `-c /opt/comfyui-runtime-constraints.txt` to custom-node and SDK `pip install` calls to prevent accidental PyTorch upgrades.
  3. **Keep `tensorrt_cu13_libs` and `cuda-minimal-build-13-0` in the image (not Network Storage):**
     - Moving `tensorrt_cu13_libs` (~1.5–2 GB) to Network Storage is rejected due to FUSE import latency/hangs and strict ABI/version coupling with the container runtime.
     - While MiniMax H3 Two-Pass (2D Latent Upscaler + 2nd DiT pass) supersedes `ComfyUI-Upscaler-TensorRT-Auto` for spatial quality within generation, it does **not** replace `ComfyUI-RIFE-TensorRT-Auto` (temporal FPS interpolation); because both nodes share identical TensorRT/CUDA dependencies, removing only the upscaler saves `< 1 MB`.
     - Removing `cuda-minimal-build-13-0` saves only ~250–350 MB compressed while breaking explicit system CUDA toolkit requirements of the TensorRT auto-nodes and JIT C++/CUDA extensions.
  4. **Defer PyTorch/CUDA upgrades with clear risk tiers:**
     - `cu130-pt214` (`torch==2.14.1+cu130`, `torchvision==0.29.1+cu130`, no `torchaudio` wheel on `cu130` after `2.11.0`): **Low risk** — preserves RunPod `13.0`–`13.4` host compatibility and `torch.jit`, while adding FlashAttention-4 and NVGEMM/CuTeDSL for Blackwell/NVFP4. Recommended next step when ready.
     - `cu132-pt215` (`torch==2.15.0+cu132`): **Medium risk** — drops RunPod `13.0`/`13.1` hosts and `torchaudio` wheels, but keeps `torch.jit` (`FutureWarning`) and improves Blackwell NVFP4 decode.
     - `cu132-pt216` (`torch==2.16.0+cu132`): **High risk** — removes `torch.jit` (`script`, `trace`, `load`, `save`, `freeze`) and TorchScript `torch.load`, risking runtime breaks in legacy custom nodes (`Impact-Pack`/SAM/Ultralytics, `Easy-Use`, `kornia`, `spandrel`).
- **Consequences:** Full ownership of the base runtime lifecycle, fewer dependency conflicts and CVEs without JupyterLab/FileBrowser, protection against silent PyTorch overwrites, and a parameterized `workflow_dispatch` path in `runpod-forgehub-base` for future parallel testing (`cu130-pt214`).


## ADR-017: Dual-Storage Serverless S3 Offload & Required-Input Auto-Fill
- **Date:** 2026-12-21
- **Status:** Accepted
- **Context:** RunPod Serverless Queue-based endpoints enforce a 10 MB `/run` payload limit, and Global Volumes (which provide region-independent GPU availability and read-only safety) do not expose a native RunPod S3 API. Holding Serverless GPU workers alive to serve direct downloads + `ACK` is blocked by NAT (no public worker port) and wastes GPU credits during client network I/O; streaming large binary/base64 chunks via `/stream/{job_id}` is unpaginated, drains destructively on poll (no safe retry), and lacks documented size SLAs. Meanwhile, upstream custom node updates (e.g., `ComfyUI-QwenVL-Mod` adding required `style_tag`) caused ComfyUI `/prompt` to return HTTP `200` with `node_errors` and `0` outputs.
- **Decision:**
  1. Pair a read-only Global/Network Volume (models) with an unmounted, small (10 GB) S3-capable RunPod Network Volume (or optional Cloudflare R2) as a temporary output buffer, and add `_prune_s3_outputs()` in `handler.py` to garbage-collect expired (`>24h`) objects on `*.runpod.io` S3 volumes even when `VOLUME_READ_ONLY=true`.
  2. Auto-fill missing scalar `required` widget inputs from `/object_info` defaults via `_fill_missing_required_defaults()` before queueing, and raise `RuntimeError` in `_queue_and_wait()` whenever `/prompt` returns non-empty `node_errors`.
- **Consequences:** Serverless deployments can stay 100% within RunPod using Global Volumes without second-provider lock-in, and upstream node schema additions no longer fail silently with 0 outputs.

## ADR-018: Unify All Volume Model Loading on `update-models.sh` and Remove `populate-volume.sh`
- **Date:** 2026-12-23
- **Status:** Accepted
- **Context:** Maintaining two separate scripts (`populate-volume.sh` and `update-models.sh`) caused confusion and regressions: `populate-volume.sh` sent `HF_TOKEN` to non-HuggingFace hosts, ran `aria2c -q` with zero progress feedback, fell back to `wget` (absent on minimal `runpod/base` CPU images), and skipped size/ETag verification.
- **Decision:**
  1. Port `PREP_STATUS` atomic JSON telemetry and local `MANIFESTS_DIR` fallback into `update-models.sh`, switch `serverless-entrypoint.sh` to invoke `update-models.sh --missing-only --local --no-install`, and remove `populate-volume.sh` from the repository and `Dockerfile`.
  2. Add `--download-result=hide --console-log-level=error` to `aria2c`, `_classify_dl_error()` error classification, structured `[IVIAI_EVENT]` JSON progress/failure lines (with `.tmp` resume detection), and atomic `$VOL_ROOT/models/.iviai-profiles.json` profile tracking.
- **Consequences:** Single, reliable model-sync engine across CPU populate Pods, `iviai-server` Pods, and manual SSH runs, with clear error causes and machine-readable progress for IVIAI Studio.

## ADR-019: Per-Job Live Preview Bypass via `extra_data.preview_method = "none"`

- **Date:** 2026-12-25
- **Status:** Accepted
- **Context:** When IVIAI Studio submitted `live_preview: False` or `{"enabled": False}`, `handler()` converted non-dict `False` into `None` and still injected `ModelPreviewOverrideKJ` (`taeh3`/`taeltx2_3`/`audio_vae` + MP4/WebP encoding), and ComfyUI's `--preview-method taesd` boot flag continued decoding latents on every sampler step. On multi-frame video workflows (`preview_frames=240`), this added ~5–25s and ~0.5–1.5 GB VRAM overhead even when the user disabled Live Preview.
- **Decision:**
  1. Skip `_inject_live_preview()` and set `_PREVIEW_CTX = None` whenever `inputs["live_preview"]` is `False` or `{"enabled": False}`, normalizing `_LIVE_PREVIEW_CFG_CTX` to `{"enabled": False}`.
  2. In `_queue_and_wait()`, include `"extra_data": {"preview_method": "none"}` in the `POST /prompt` payload when preview is disabled; ComfyUI `v0.49.3` (`PromptExecutor.execute_async`) applies `set_preview_method("none")` for that prompt and automatically restores `default_preview_method` (`"taesd"`) on subsequent prompts that omit `extra_data.preview_method`.
- **Consequences:** Zero GPU/CPU preview overhead when Live Preview is disabled, with full isolation between consecutive jobs and zero impact on existing `/prompt` payloads when preview is enabled.

## ADR-020: Optional Lite Pod `/status?lite=1` Mode to Avoid Redundant Inline Preview Payloads

- **Date:** 2026-12-25
- **Status:** Accepted
- **Context:** When clients stream live previews via Pod SSE (`GET /events/{job_id}`), polling `GET /status/{job_id}` redundantly re-transmitted up to ~680 KB of inline `progress.preview.b64` on every poll, increasing proxy bandwidth and triggering stalled keep-alive sockets under `*.proxy.runpod.net`.
- **Decision:** Add an optional `?lite=1` query parameter to `GET /status/{job_id}` (`_format_status(rec, lite=True)`) that strips `progress.preview.b64` from a shallow copy while preserving `seq`, `step`, `media_type`, and authoritative `delayTime`/`executionTime`. Default `GET /status/{job_id}` behavior remains unchanged for backward compatibility.
- **Consequences:** Keeps Pod status polling lightweight alongside active SSE streams with zero breaking changes for older clients or pods.

## ADR-021: Pod 512 KB `/files` Output Offload & Lean SSE `event: done` Payloads

- **Date:** 2026-12-26
- **Status:** Accepted
- **Context:** On Pods, outputs under the Serverless `10 MB` `INLINE_MAX` threshold (such as ~4–9 MB MP4 videos) were still base64-encoded inline into `job["output"]` and also emitted inside Pod SSE `event: done` frames (~7.9–8.3 MB single SSE `data:` lines). Multi-megabyte JSON and SSE lines strained `*.proxy.runpod.net` keep-alive connections and risked exceeding client SSE line-buffer thresholds, even though Pods already serve authenticated binary downloads directly via `/files/{job_id}/{filename}?token=...`.
- **Decision:**
  1. Introduce `POD_INLINE_MAX` (`512 KB`, configurable via `POD_INLINE_MAX_BYTES`) in `handler.py` (`_emit_file`) so Pod outputs larger than `512 KB` offload to signed `/files/{job_id}/{filename}?token=...` binary URLs, while preserving the `10 MB` `INLINE_MAX` threshold for Serverless endpoints.
  2. Add `include_output: bool = True` to `_format_status()` in `pod_server.py` and pass `lite=True, include_output=False` on all Pod SSE `event: done` emissions (`_execute_job`, `handle_cancel`, `handle_events`), keeping `GET /status/{job_id}` and `POST /runsync` responses unchanged with `output` included.
- **Consequences:** Pod SSE `event: done` frames stay ~180 bytes regardless of output size, multi-MB Pod videos stream as clean binary HTTP downloads via `/files/`, and Serverless inline behavior remains untouched.


## ADR-022: Parallel Chunked Staging for RunPod Global Volumes
- **Status:** Accepted (2026-12-27)
- **Context:** Direct ComfyUI `DynamicVRAM` / `comfy-aimdo` execution over RunPod Global Volumes (`fuse.geesefs`) deadlocks during `0/8 [Model Initializing ...]`.
- **Decision:** Add `stage_global_models.py` (`GLOBAL_STAGE_LOCAL=true`) to copy manifest-filtered `MODEL_PROFILES` from `GLOBAL_VOL_ROOT/models` to `LOCAL_MODELS_DIR` (`/opt/local-models`) using 8-worker 64 MB `os.pread`/`os.pwrite` slices before ComfyUI starts.
- **Consequences:** Achieves ~205–339 MB/s staging throughput and full local NVMe POSIX performance for ComfyUI without FUSE deadlocks.


## ADR-013: Revert `Qwen3.8-27B-Heretic-RVN-Q4_K_M.gguf` to `Qwen3.5-9B-Heretic-Forge` & Align ForgePack/TagForge (2026-12-27)
- **Status:** Accepted (supersedes ADR-012)
- **Context:** `Qwen3.8-27B-Heretic-RVN-Q4_K_M.gguf` caused compatibility and latency/VRAM issues in IVIai Studio workflows, which are heavily tuned for Huchukato's `Qwen3.5-9B-Heretic-Forge` (wildcard syntax `{a|b}`, strict JSON `response_format` for Director). Upstream `ComfyUI-QwenVL-Mod` now registers `Qwen3.5-9B-Heretic-Forge-GGUF` natively in `gguf_models.json`.
- **Decision:**
  1. Revert `manifests/core.txt` to `LLM/GGUF/qwen35-9b-heretic-forge-Q6_K.gguf` and `LLM/GGUF/mmproj-BF16.gguf` from `huchukato/qwen35-9b-heretic-forge-GGUF`.
  2. Deprecate `Qwen3.8-27B-Heretic-RVN-Q4_K_M.gguf`, `mmproj-Qwen3.8-27B-BF16.gguf`, and `vae/taeltx2_3.safetensors` in `models-deprecated.txt` (and remove `mmproj-BF16.gguf` from deprecated).
  3. Move `taeltx2_3.safetensors` to `vae_approx/` in `manifests/ltx25.txt`.
  4. Pin `ComfyUI-QwenVL-Mod` to `37fe39a44bed789d0ea8c497a2ec69400c0e9fc3`, update `ComfyUI-TagForge` to `v2.5.9`, add `ComfyUI-ForgePack` (`3e716f1869a75c3035b0d460a581e79a28eebfba`), and remove `patch_qwenvl_gguf_models.py` from `Dockerfile` and `serverless-entrypoint.sh`.
