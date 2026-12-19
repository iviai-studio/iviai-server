import asyncio
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import handler as worker  # noqa: E402


def test_inject_live_preview_non_destructive_and_fallback():
    base_prompt = {
        "10": {"class_type": "UNETLoader", "inputs": {"unet_name": "model.safetensors"}},
        "14": {"class_type": "KSampler", "inputs": {"model": ["10", 0], "steps": 20}},
    }
    snapshot = copy.deepcopy(base_prompt)

    cfg = {
        "enabled": True,
        "mode": "video_kj",
        "target_node_id": "14",
        "model_input": "model",
        "taehv_model": "taeh3.safetensors",
    }

    # Missing ModelPreviewOverrideKJ in object_info -> graceful fallback, no mutation
    res_fallback = worker._inject_live_preview(base_prompt, cfg, {"KSampler": {}})
    assert base_prompt == snapshot
    assert "_fh_preview_kj" not in res_fallback
    assert res_fallback["14"]["inputs"]["model"] == ["10", 0]

    # Present in object_info -> injects in-memory without mutating original
    res_injected = worker._inject_live_preview(
        base_prompt,
        cfg,
        {"ModelPreviewOverrideKJ": {}, "KSampler": {}},
    )
    assert base_prompt == snapshot
    assert "_fh_preview_kj" in res_injected
    assert res_injected["_fh_preview_kj"]["inputs"]["model"] == ["10", 0]
    assert res_injected["_fh_preview_kj"]["inputs"]["taehv_model"] == "taeh3.safetensors"
    assert res_injected["14"]["inputs"]["model"] == ["_fh_preview_kj", 0]

    # Disabled -> no injection
    res_disabled = worker._inject_live_preview(
        base_prompt,
        {"enabled": False, "mode": "video_kj", "target_node_id": "14"},
        {"ModelPreviewOverrideKJ": {}},
    )
    assert "_fh_preview_kj" not in res_disabled


def test_preview_reporter_512kb_cutoff_and_monotonic_seq(monkeypatch):
    async def _run():
        emitted = []
        job = {"id": "job-prev"}

        def fake_emit_file(filename, data, j, inline_used):
            return {"filename": filename, "url": f"https://s3.example/{filename}"}

        monkeypatch.setattr(worker, "_emit_file", fake_emit_file)

        reporter = worker._PreviewReporter(
            job,
            lambda p, force=False: emitted.append(p),
            inline_max=512 * 1024,
            min_interval=0.0,
        )

        # Small preview (<= 512 KB) -> inline b64
        reporter.submit(b"small-jpeg", mime_type="image/jpeg", media_type="image", meta={"step": 1})
        await reporter.drain()
        assert len(emitted) == 1
        assert emitted[0]["preview"]["seq"] == 1
        assert emitted[0]["preview"]["b64"] is not None
        assert emitted[0]["preview"]["url"] is None

        # Large preview (> 512 KB) -> offloaded URL
        reporter.submit(b"x" * (512 * 1024 + 10), mime_type="video/mp4", media_type="video", meta={"step": 2})
        await reporter.drain()
        assert len(emitted) == 2
        assert emitted[1]["preview"]["seq"] == 2
        assert emitted[1]["preview"]["b64"] is None
        assert emitted[1]["preview"]["url"] == "https://s3.example/preview_2.mp4"

    asyncio.run(_run())
