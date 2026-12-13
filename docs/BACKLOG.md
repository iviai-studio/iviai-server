# Backlog

- **Additional model profiles:** Add `manifests/ltx25.txt`, `manifests/qwen21.txt`, and `manifests/pimpmypony.txt` along with any required custom-node layers in `Dockerfile`.
- **ForgeHub Phase A integration (Deliveries 3 & 4):** Wire `workflow_v1_transpiler.py` and Workflow Studio UX guardrails in `ForgeHub` so cloned V1 workflows target `runpod-forgehub` natively.
- **Live RunPod Pod & Serverless E2E verification:** Build `ghcr.io/marcoscmonteiro/runpod-forgehub:pod` via GitHub Actions and run an end-to-end smoke test (health, `/object_info`, and a V2 `prompt_graph` job) on a live GPU Pod.
- **RunPod Hub publication:** Add media assets (`media/icon.png`) and publish `.runpod/hub.json` if desired.
