# Changelog

All notable changes to `runpod-forgehub` are documented in this file.

## [Unreleased]

### Added
- Generic `{{media:images[i]}}`, `{{media:video}}`, and `{{media:audio}}` placeholder substitution in `handler.py` (`_patch_v2`) for JSON/string widgets.
- Added `ComfyUI-MiniMaxH3-Director-Enhanced` custom node to `Dockerfile`.
- Unit test coverage for media placeholder substitution in `tests/test_handler_v2.py`.
- Preflight validation in `handler.py` (`_preflight_validate`) checking `/object_info` for missing custom nodes (before media upload) and missing `COMBO`-listed models/assets (with a single cache refresh fallback), plus readable ComfyUI `/prompt` `node_errors` formatting (`_format_prompt_error`).
- Explicit volume preparation status tracking (`PREP_STATUS`, default `/tmp/comfy-prep.status.json`) in `populate-volume.sh` and `serverless-entrypoint.sh`, surfaced via `health_payload()` (`prep` field) and referenced in missing-model preflight errors.

### Changed
- Updated `.github/workflows/docker-publish.yml` to dual-publish images to both Docker Hub (`marcoscmonteiro/runpod-forgehub`, configurable via `DOCKERHUB_USERNAME` variable) and GHCR (`ghcr.io/marcoscmonteiro/runpod-forgehub`) in a single build, keeping registry `buildcache` on GHCR.
- Updated `README.md` with Docker Hub image references alongside GHCR.

### Fixed
- `_wait_prep()` in `handler.py` now raises `TimeoutError` if `PREP_DONE` is not created within `PREP_TIMEOUT_S`, and `populate-volume.sh` exits non-zero when any manifest download fails instead of silently continuing.
- `_preflight_validate()` in `handler.py` now restricts missing-model checks to model/asset COMBO widgets (`_is_model_asset_combo`), preventing false positives on dynamic/config COMBO widgets such as `ComfyUI-PerfectVideoResolution.resolution='864x1184'`.

## [0.1.0] - 2026-12-13

### Added
- Initial V2-only multi-model dual-mode (Serverless + Pod) worker for ForgeHub.
- Modular manifests (`manifests/core.txt`, `manifests/mmh3.txt`) controlled by `MODEL_PROFILES`.
- `object_info` introspection (`action: "object_info"` and `GET /object_info`).
- GitHub Actions workflow (`docker-publish.yml`) with gated unit tests and `latest` / `pod` GHCR image publishing.
- Living documentation under `docs/` (`ARCHITECTURE.md`, `BUSINESS.md`, `DECISIONS.md`, `BACKLOG.md`).
