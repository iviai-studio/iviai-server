# Changelog

All notable changes to `runpod-forgehub` are documented in this file.

## [Unreleased]

### Added
- Project skill `.agents/skills/manifest-storage-sync/` (`SKILL.md` + `scripts/sync_manifest_storage.py`) to compute exact GiB/GB storage requirements via HTTP `HEAD` (with 1-byte `Range` fallback) for all `manifests/*.txt`, keep `# Estimated storage:` header comments and `README.md` profile estimates in sync (`--update` / `--check`).
- Modular model manifests `manifests/qwen21.txt`, `manifests/krea2.txt`, `manifests/pimpmypony.txt`, and `manifests/ltx25.txt`, plus `qwen-all` profile shortcut (`qwen21,krea2,pimpmypony`).
- Custom nodes `rgthree-comfy`, `ComfyUI-HuggingFace`, `comfyui-krea2edit`, and `ComfyUI-LTX-Director-Enhanced` + `hf_transfer` + `NODES_BUST` build arg in `Dockerfile`, and `latent_upscale_models` in `serverless-entrypoint.sh`.
- `tests/test_manifests.py` validating manifest TSV format, URLs, and `qwen-all` alias expansion; updated CI workflow to run `pytest -v`.
- Generic `{{media:images[i]}}`, `{{media:video}}`, and `{{media:audio}}` placeholder substitution in `handler.py` (`_patch_v2`) for JSON/string widgets.
- Added `ComfyUI-MiniMaxH3-Director-Enhanced` custom node to `Dockerfile`.
- Unit test coverage for media placeholder substitution in `tests/test_handler_v2.py`.
- Preflight validation in `handler.py` (`_preflight_validate`) checking `/object_info` for missing custom nodes (before media upload) and missing `COMBO`-listed models/assets (with a single cache refresh fallback), plus readable ComfyUI `/prompt` `node_errors` formatting (`_format_prompt_error`).
- Explicit volume preparation status tracking (`PREP_STATUS`, default `/tmp/comfy-prep.status.json`) in `populate-volume.sh` and `serverless-entrypoint.sh`, surfaced via `health_payload()` (`prep` field) and referenced in missing-model preflight errors.
- Unit test coverage for `patch_upscaler_aspect.py` in `tests/test_patch_upscaler_aspect.py`.

### Changed
- Replaced QwenVL enhancer GGUF in `manifests/core.txt` (`Qwen3.5-9B-The-Defiant-Fable-Uncnr-Heretic-NEO-MAX-Q6_K.gguf` + `mmproj-BF16.gguf`) with `0bserverx/Qwen3.8-27B-Heretic-Abliterated-Uncensored-GGUF` (`Qwen3.8-27B-Heretic-RVN-Q4_K_M.gguf`) paired with Unsloth's official `mmproj-Qwen3.8-27B-BF16.gguf`, moved legacy files to `models-deprecated.txt` for automatic volume GC, and added `patch_qwenvl_gguf_models.py` (with unit tests) to register the model in `ComfyUI-QwenVL-Mod/gguf_models.json` for both `QwenVL_Unified*` and `LTXDirector`.
- Updated `.github/workflows/docker-publish.yml` to dual-publish images to both Docker Hub (`marcoscmonteiro/runpod-forgehub`, configurable via `DOCKERHUB_USERNAME` variable) and GHCR (`ghcr.io/marcoscmonteiro/runpod-forgehub`) in a single build, keeping registry `buildcache` on GHCR.
- Updated `README.md` with Docker Hub image references alongside GHCR, and added a note that RunPod Template/Endpoint CUDA settings take precedence over `.runpod/hub.json` and `.runpod/tests.json`.
- Expanded `allowedCudaVersions` in `.runpod/hub.json` and `.runpod/tests.json` from `["13.0", "13.1", "13.2"]` to `["13.0", "13.1", "13.2", "13.3", "13.4"]`.

### Fixed
- `_clamp_seed_inputs()` in `handler.py`: deterministically folds out-of-range integer seed inputs (`seed`, `noise_seed`, `*_seed`, `*.seed`) into each node's `/object_info` `INT` `[min, max]` bounds before queueing (e.g. `QwenVL_Unified_PromptEnhancer` `uint32` `1..4294967295`), with unit/e2e tests in `tests/test_handler_v2.py`.
- `_sync_pixaroma_seed_state()` in `handler.py`: keeps `PixaromaSeed.SeedState.runSeed` synchronized with `inputs["seed"]` after `params` injection and seed clamping, with unit/e2e tests in `tests/test_handler_v2.py`.
- `update-models.sh`: fixed `MODEL_PROFILES` PID 1 env precedence (`--profiles` > shell env > `/proc/1/environ` > `core,mmh3`), added `qwen-all` expansion, manifest entry deduplication, `models-deprecated.txt` GC, `--prune-models`, and `--clean-cache`.
- `populate-volume.sh`: added `qwen-all` expansion, manifest entry deduplication, orphan `.tmp`/`.tmp_hf_*` GC, and `HF_HUB_ENABLE_HF_TRANSFER=1 HF_HUB_DISABLE_XET=1` for `hf download` fallback.
- `_wait_prep()` in `handler.py` now raises `TimeoutError` if `PREP_DONE` is not created within `PREP_TIMEOUT_S`, and `populate-volume.sh` exits non-zero when any manifest download fails instead of silently continuing.
- `_preflight_validate()` in `handler.py` now restricts missing-model checks to model/asset COMBO widgets (`_is_model_asset_combo`), preventing false positives on dynamic/config COMBO widgets such as `ComfyUI-PerfectVideoResolution.resolution='864x1184'`.
- Added `patch_upscaler_aspect.py` (run at Docker build time in `Dockerfile` and idempotently on boot in `serverless-entrypoint.sh`) to patch `ComfyUI-Upscaler-TensorRT-Auto/utilities.py` (`get_final_resolutions`) so preset targets (`HD`, `FHD`, `1080p`, `2k`, `2K`, `4k`, `4K`) preserve input orientation and aspect ratio with even pixel dimensions for `yuv420p` encoding.

## [0.1.0] - 2026-12-13

### Added
- Initial V2-only multi-model dual-mode (Serverless + Pod) worker for ForgeHub.
- Modular manifests (`manifests/core.txt`, `manifests/mmh3.txt`) controlled by `MODEL_PROFILES`.
- `object_info` introspection (`action: "object_info"` and `GET /object_info`).
- GitHub Actions workflow (`docker-publish.yml`) with gated unit tests and `latest` / `pod` GHCR image publishing.
- Living documentation under `docs/` (`ARCHITECTURE.md`, `BUSINESS.md`, `DECISIONS.md`, `BACKLOG.md`).
