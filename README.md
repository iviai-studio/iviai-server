# iviau-server

V2-only, multi-model ComfyUI server (RunPod **Serverless** + **Pod**, designed to expand to **Vast.ai** and self-hosted GPU servers) for **[IVIAU AI Studio](https://github.com/iviau-ai-studio/iviau-ai-studio)** ([iviau.org](https://iviau.org)).

Built on top of [iviau-server-base](https://github.com/iviau-ai-studio/iviau-server-base). See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/BUSINESS.md](docs/BUSINESS.md), [docs/DECISIONS.md](docs/DECISIONS.md), and [docs/BACKLOG.md](docs/BACKLOG.md) for design details.

## V2 Contract

- **Execution:** Requires `input.prompt_graph` in ComfyUI API format (legacy V1 `workflow` templates and UI-canvas graphs are rejected).
- **Media:** Accepts `images` (list), `video`, `audio`, and optional `media_targets` (`{"images": ["<id>:<widget>"], "video": [...], "audio": [...]}`). Unfed `LoadImage`/`LoadVideo`/`LoadAudio` nodes are pruned automatically.
- **Introspection:**
  - `action: "health"` / `GET /health` → returns `api_version: 2`, `capabilities`, and active `profiles`.
  - `action: "object_info"` / `GET /object_info` (or `GET /object_info/{node_class}`) → proxies ComfyUI `/object_info`.
- **Model Profiles:** Controlled via `MODEL_PROFILES` (default `core,mmh3`), reading `manifests/<profile>.txt`. Available profiles: `core` (~16.8 GiB), `mmh3` (~84.7 GiB), `qwen21` (~17.7 GiB), `krea2` (~20.7 GiB), `pimpmypony` (~13.1 GiB), `ltx25` (~43.4 GiB), plus shortcut `qwen-all` (`qwen21,krea2,pimpmypony`, ~51.5 GiB).

## Deploy as a RunPod Pod

1. **Image:** `marcoscmonteiro/iviau-server:pod` (Docker Hub — fastest pull on RunPod) or `ghcr.io/iviau-ai-studio/iviau-server:pod` (or `:latest`).
2. **Ports:** Expose HTTP **`8188`** (ComfyUI Web UI) and **`8000`** (IVIAU AI Studio / RunPod-compatible V2 API).
3. **Storage:** Attach a Network Volume at `/workspace` (recommended ≥160GB) and Container Disk ≥30GB.
4. **Environment variables:**
   - `POD_API_KEY` (recommended): Bearer token for `/run`, `/runsync`, `/status/{id}`, `/cancel/{id}`, `/object_info`.
   - `MODEL_PROFILES` (default `core,mmh3`): comma-separated profiles from `manifests/`.
   - `VOLUME_READ_ONLY` (`true` by default; runs ComfyUI from `/opt/comfyui-baked`, writes logs/temp outputs to `/tmp`, and skips all writes to `/runpod-volume` or `/workspace` — required for Global Volumes).
   - `VOLUME_AUTOPOPULATE` (`false` by default; only runs when `VOLUME_READ_ONLY=false`).
   - **Model maintenance:** deploy a temporary RunPod **CPU Pod** with the Global/Network Volume attached and run `bash /opt/serverless/update-models.sh --profiles <profiles>`, or use `pod-script-load-models.sh` on a fresh Ubuntu CPU Pod:
     - **SSH (survives disconnect via `--detach`):**
       `curl -fsSL https://raw.githubusercontent.com/iviau-ai-studio/iviau-server/main/pod-script-load-models.sh | bash -s -- --branch main --profiles core,mmh3 --detach` (then `tail -f /tmp/update-models.log`).
     - **Pod Container Start Command (auto-terminates Pod when done; requires `RUNPOD_API_KEY`):**
       `bash -c 'curl -fsSL https://raw.githubusercontent.com/iviau-ai-studio/iviau-server/main/pod-script-load-models.sh | bash -s -- --branch main --profiles core,mmh3 --background --terminate-pod'`
   - **Cloudflare R2 (Serverless large-file offload):** configure `S3_ENDPOINT_URL`, `S3_BUCKET_NAME`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, and `S3_REGION=auto` (or pass `s3Config` from IVIAU AI Studio).

## Deploy as RunPod Serverless

Import `iviau-ai-studio/iviau-server` (`main`, `Dockerfile`) or use `marcoscmonteiro/iviau-server:latest` / `ghcr.io/iviau-ai-studio/iviau-server:latest` with a Network Volume attached at `/runpod-volume` and `MODEL_PROFILES=core,mmh3`.

> **Note (CUDA versions):** `.runpod/hub.json` and `.runpod/tests.json` list `allowedCudaVersions` (`13.0`–`13.4`) for RunPod Hub deployments. When deploying via a RunPod Template or Endpoint configuration, RunPod's template/endpoint CUDA version settings take precedence over these repository files.

## Updating Models via CPU Pod

```bash
bash /workspace/update-models.sh --dry-run
bash /workspace/update-models.sh --profiles core,mmh3
```

## Automated Builds (GitHub Actions)

`.github/workflows/docker-publish.yml` runs `pytest -v` and publishes to both **GHCR** (`ghcr.io/iviau-ai-studio/iviau-server`) and **Docker Hub** (`marcoscmonteiro/iviau-server`) with `latest`, `pod`, `sha-*`, and `v*` tags. Manual `workflow_dispatch` supports custom `model_profiles` and `extra_tag` inputs.

## Local Tests

```bash
pytest -v
```

## License

Licensed under the [Apache License, Version 2.0](LICENSE) (`© 2026 Marcos C. Monteiro / IVIAU AI Studio`). See [NOTICE](NOTICE) for third-party ComfyUI custom node attributions.
