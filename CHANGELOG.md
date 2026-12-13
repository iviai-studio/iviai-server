# Changelog

All notable changes to `runpod-forgehub` are documented in this file.

## [Unreleased]

### Added
- Generic `{{media:images[i]}}`, `{{media:video}}`, and `{{media:audio}}` placeholder substitution in `handler.py` (`_patch_v2`) for JSON/string widgets.
- Added `ComfyUI-MiniMaxH3-Director-Enhanced` custom node to `Dockerfile`.
- Unit test coverage for media placeholder substitution in `tests/test_handler_v2.py`.

## [0.1.0] - 2026-12-13

### Added
- Initial V2-only multi-model dual-mode (Serverless + Pod) worker for ForgeHub.
- Modular manifests (`manifests/core.txt`, `manifests/mmh3.txt`) controlled by `MODEL_PROFILES`.
- `object_info` introspection (`action: "object_info"` and `GET /object_info`).
- GitHub Actions workflow (`docker-publish.yml`) with gated unit tests and `latest` / `pod` GHCR image publishing.
- Living documentation under `docs/` (`ARCHITECTURE.md`, `BUSINESS.md`, `DECISIONS.md`, `BACKLOG.md`).
