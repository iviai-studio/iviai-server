---
name: manifest-storage-sync
description: >-
  Calculates exact required storage (GiB/GB) from HTTP Content-Length for every
  manifest in `runpod-forgehub/manifests/*.txt` and updates each manifest's
  `# Estimated storage:` header comment (plus `README.md` profile estimates).
  MUST be triggered whenever any file in `runpod-forgehub/manifests/*.txt` is
  edited, added, or removed.
---

# Manifest Storage Sync (`runpod-forgehub`)

Keep the `# Estimated storage:` header comment in every `runpod-forgehub/manifests/*.txt` file accurate whenever manifest entries change.

## When to Run

- Immediately after adding, removing, or changing any model URL/entry in `runpod-forgehub/manifests/*.txt`.
- Before committing or opening a PR that touches `runpod-forgehub/manifests/`.

## Workflow

1. **Calculate and update manifest headers** (from `runpod-forgehub/` or workspace root):
   ```bash
   python runpod-forgehub/.agents/skills/manifest-storage-sync/scripts/sync_manifest_storage.py --update
   ```
   *(Use `--check` in verification/CI to confirm headers match remote `Content-Length` without modifying files.)*

2. **Sync `README.md` profile summary** (if any profile size changed meaningfully):
   - Check the `Available profiles:` line in `runpod-forgehub/README.md` and update the rounded GB/GiB estimate for modified profiles.

3. **Run manifest tests**:
   ```bash
   pytest -v runpod-forgehub/tests/test_manifests.py
   ```
