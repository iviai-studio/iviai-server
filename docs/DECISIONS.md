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
