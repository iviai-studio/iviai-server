"""Unit tests for patch_qwenvl_gguf_models.py."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import patch_qwenvl_gguf_models as patcher  # noqa: E402


def test_patch_registers_model_and_is_idempotent(tmp_path: Path):
    cfg = tmp_path / "gguf_models.json"
    cfg.write_text(
        json.dumps(
            {
                "base_dir": "LLM/GGUF",
                "qwenVL_model": {
                    "Existing-Model": {"mmproj_file": "mmproj-BF16.gguf", "model_files": ["existing.gguf"]}
                },
            }
        ),
        encoding="utf-8",
    )

    assert patcher.patch_file(cfg) is True
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert "Existing-Model" in data["qwenVL_model"]
    assert data["qwenVL_model"][patcher.MODEL_KEY] == patcher.MODEL_ENTRY
    assert data["qwenVL_model"][patcher.MODEL_KEY]["mmproj_file"] == "mmproj-Qwen3.8-27B-BF16.gguf"
    assert "Qwen3.8-27B-Heretic-RVN-Q4_K_M.gguf" in data["qwenVL_model"][patcher.MODEL_KEY]["model_files"]

    # Second run is a no-op
    assert patcher.patch_file(cfg) is False
