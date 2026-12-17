"""Patch ComfyUI-QwenVL-Mod/gguf_models.json to register Qwen3.8-27B-Heretic-RVN-GGUF.

Registers `0bserverx/Qwen3.8-27B-Heretic-Abliterated-Uncensored-GGUF` (RVN Q4_K_M)
paired with `mmproj-Qwen3.8-27B-BF16.gguf` (Unsloth official Qwen3.8-27B mmproj) so
both `QwenVL_Unified*` (without `[local]` prefix) and `LTXDirector` (`enhancer_model`)
resolve the pre-populated files in `models/LLM/GGUF/` cleanly.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

MODEL_KEY = "Qwen3.8-27B-Heretic-RVN-GGUF"

MODEL_ENTRY = {
    "author": "0bserverx",
    "repo_name": "Qwen3.8-27B-Heretic-Abliterated-Uncensored-GGUF",
    "repo_id": "0bserverx/Qwen3.8-27B-Heretic-Abliterated-Uncensored-GGUF",
    "mmproj_file": "mmproj-Qwen3.8-27B-BF16.gguf",
    "model_files": [
        "Qwen3.8-27B-Heretic-RVN-Q4_K_M.gguf",
    ],
    "defaults": {
        "context_length": 65536,
        "image_max_tokens": 4096,
        "n_batch": 512,
        "gpu_layers": -1,
        "top_k": 0,
        "pool_size": 4194304,
    },
}


def patch_file(path: Path) -> bool:
    """Register Qwen3.8-27B-Heretic-RVN-GGUF in `gguf_models.json`.

    Returns True if modified, False if already up to date.
    """
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"Expected JSON object in {path}")
    models = data.setdefault("qwenVL_model", {})
    if not isinstance(models, dict):
        raise RuntimeError(f"Expected 'qwenVL_model' object in {path}")
    if models.get(MODEL_KEY) == MODEL_ENTRY:
        return False

    models[MODEL_KEY] = MODEL_ENTRY
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) != 1:
        print(f"Usage: {sys.argv[0]} <path/to/gguf_models.json>", file=sys.stderr)
        return 2
    target = Path(args[0])
    if not target.is_file():
        print(f"File not found: {target}", file=sys.stderr)
        return 1
    changed = patch_file(target)
    status = "patched" if changed else "already patched"
    print(f"patch_qwenvl_gguf_models: {status} ({target})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
