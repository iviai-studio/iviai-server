# Business Overview

`runpod-forgehub` is the V2-only, model-agnostic successor to the legacy `runpod-minimax-h3` worker.

## Purpose & Scope

- **Decouple worker from model heuristics:** Legacy V1 workers embedded model-specific presets, prompt-building, and node-rewiring logic. `runpod-forgehub` moves all workflow compilation to ForgeHub and acts strictly as a generic V2 `prompt_graph` executor.
- **Multi-model readiness:** Uses modular `MODEL_PROFILES` (`manifests/<profile>.txt`) so a single Docker image can provision MiniMax H3 today and expand to LTX 2.5, Qwen 2.1, Pony, and future families without rewriting the worker.
- **Dual-mode deployment:** Supports both **RunPod Pods** (interactive ComfyUI UI on `8188` + ForgeHub API on `8000`) and **RunPod Serverless** endpoints from the same container image (`ghcr.io/marcoscmonteiro/runpod-forgehub`).
