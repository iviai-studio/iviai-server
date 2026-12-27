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


def test_ws_kj_preview_override_and_executed_intermediate(monkeypatch):
    import base64
    import json
    import aiohttp

    submitted = []
    progress_events = []

    class FakeReporter:
        def submit(self, data, mime_type="image/jpeg", media_type="image", meta=None):
            submitted.append((data, mime_type, media_type, meta))

    class FakeMsg:
        def __init__(self, payload):
            self.type = aiohttp.WSMsgType.TEXT
            self.data = json.dumps(payload)

    class FakeWS:
        def __init__(self, msgs):
            self._msgs = list(msgs)

        async def receive(self):
            return self._msgs.pop(0)

        async def close(self):
            pass

    class FakeSession:
        def __init__(self, **kwargs):
            pass

        async def ws_connect(self, url, **kwargs):
            return FakeWS([
                FakeMsg({
                    "type": "kj_preview_override",
                    "data": {
                        "prompt_id": "pid-1",
                        "b64": base64.b64encode(b"VIDEOBYTES").decode(),
                        "mime_type": "video/mp4",
                    },
                }),
                FakeMsg({
                    "type": "executed",
                    "data": {
                        "prompt_id": "pid-1",
                        "node": "20",
                        "output": {
                            "text": ["Expanded prompt"],
                            "images": [{"filename": "inter.png", "subfolder": "", "type": "output"}],
                        },
                    },
                }),
                FakeMsg({
                    "type": "executing",
                    "data": {"prompt_id": "pid-1", "node": None},
                }),
            ])

        async def close(self):
            pass

    def fake_http(path, payload=None, timeout=30):
        if path == "/prompt":
            return json.dumps({"prompt_id": "pid-1"}).encode()
        if path == "/history/pid-1":
            return json.dumps({"pid-1": {"status": {"completed": True}, "outputs": {}}}).encode()
        if path.startswith("/view?"):
            return b"INTERPNG"
        return b"{}"

    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)
    monkeypatch.setattr(worker, "_http", fake_http)

    prompt = {
        "20": {"class_type": "PreviewImage", "inputs": {}},
    }
    res = asyncio.run(
        worker._queue_and_wait(
            prompt,
            on_progress=lambda p, force=False: progress_events.append(p),
            preview_reporter=FakeReporter(),
            live_preview_cfg={"enabled": True, "intermediate_nodes": ["20"]},
        )
    )
    assert res["status"]["completed"] is True
    assert len(submitted) == 2
    assert submitted[0][0] == b"VIDEOBYTES"
    assert submitted[0][2] == "video"
    assert submitted[1][0] == b"INTERPNG"
    assert any(ev.get("early_texts") == {"Final prompt": "Expanded prompt"} for ev in progress_events)


def test_parse_comfy_binary_preview_type1_and_type4_webp():
    import json
    import struct

    webp_bytes = b"RIFF\x00\x00\x00\x00WEBPVP8 "
    frame_t1 = struct.pack(">II", 1, 3) + webp_bytes
    parsed1 = worker._parse_comfy_binary_preview(frame_t1)
    assert parsed1 is not None
    assert parsed1[0] == webp_bytes
    assert parsed1[1] == "image/webp"
    assert parsed1[2] == "image"

    meta_bytes = json.dumps({"node_id": "36", "prompt_id": "p1"}).encode("utf-8")
    frame_t4 = struct.pack(">II", 4, len(meta_bytes)) + meta_bytes + webp_bytes
    parsed4 = worker._parse_comfy_binary_preview(frame_t4)
    assert parsed4 is not None
    assert parsed4[0] == webp_bytes
    assert parsed4[1] == "image/webp"
    assert parsed4[3]["node_id"] == "36"


def test_inject_live_preview_auto_mode_sampler_custom_advanced():
    graph = {
        "8": {"class_type": "UNETLoader", "inputs": {"unet_name": "PRISM_DMAD_PDMD_int8.safetensors"}},
        "33": {"class_type": "CFGGuider", "inputs": {"model": ["8", 0]}},
        "36": {"class_type": "SamplerCustomAdvanced", "inputs": {"guider": ["33", 0]}},
    }
    snapshot = copy.deepcopy(graph)
    obj_info = {
        "ModelPreviewOverrideKJ": {
            "input": {
                "required": {
                    "model": ["MODEL"],
                    "taehv_model": [["taeltx2_3.safetensors", "taeh3.safetensors"]],
                }
            }
        }
    }
    res = worker._inject_live_preview(graph, None, obj_info)
    assert graph == snapshot
    assert "_fh_preview_kj" in res
    assert res["_fh_preview_kj"]["inputs"]["model"] == ["8", 0]
    assert res["_fh_preview_kj"]["inputs"]["taehv_model"] == "taeh3.safetensors"
    assert res["33"]["inputs"]["model"] == ["_fh_preview_kj", 0]


def test_build_contact_sheet_single_frame_returns_none():
    assert worker._build_contact_sheet(b"not-an-image") is None


def test_inject_live_preview_sets_kjnodes_multiframe_inputs():
    graph = {
        "8": {"class_type": "UNETLoader", "inputs": {"unet_name": "PRISM_DMAD_PDMD_int8.safetensors"}},
        "33": {"class_type": "CFGGuider", "inputs": {"model": ["8", 0]}},
        "36": {"class_type": "SamplerCustomAdvanced", "inputs": {"guider": ["33", 0]}},
    }
    obj_info = {
        "ModelPreviewOverrideKJ": {
            "input": {
                "required": {
                    "model": ["MODEL"],
                    "max_resolution": ["INT", {"default": 1024}],
                    "jpeg_quality": ["INT", {"default": 80}],
                    "suppress_default_preview": ["BOOLEAN", {"default": True}],
                    "preview_frames": ["INT", {"default": 1}],
                    "preview_fps": ["INT", {"default": 12}],
                },
                "optional": {
                    "tiny_vae": [["none", "taeh3.safetensors"]],
                },
            }
        }
    }
    res = worker._inject_live_preview(graph, None, obj_info)
    kj_in = res["_fh_preview_kj"]["inputs"]
    assert kj_in["preview_frames"] == 240
    assert kj_in["preview_fps"] == 7
    assert kj_in["max_resolution"] == 512
    assert kj_in["suppress_default_preview"] is True
    assert kj_in["tiny_vae"] == "taeh3.safetensors"
    assert "taehv_model" not in kj_in


def test_inject_live_preview_autowires_audio_vae_and_ltx_taeltx():
    h3_graph = {
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": "minimax_h3_audio_vae_fp32.safetensors"}},
        "8": {"class_type": "UNETLoader", "inputs": {"unet_name": "PRISM_DMAD_PDMD_int8.safetensors"}},
        "33": {"class_type": "BasicGuider", "inputs": {"model": ["8", 0]}},
        "36": {"class_type": "SamplerCustomAdvanced", "inputs": {"guider": ["33", 0]}},
        "51": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["36", 1], "vae": ["4", 0]}},
    }
    obj_info = {
        "ModelPreviewOverrideKJ": {
            "input": {
                "required": {
                    "model": ["MODEL"],
                    "preview_frames": ["INT", {"default": 1}],
                    "preview_fps": ["INT", {"default": 12}],
                },
                "optional": {
                    "vae": ["VAE"],
                    "tiny_vae": [["none", "taeh3.safetensors"]],
                    "audio_vae": ["VAE"],
                },
            }
        },
        "VAELoader": {
            "input": {
                "required": {
                    "vae_name": [["taeltx2_3.safetensors", "minimax_h3_audio_vae_fp32.safetensors"]],
                }
            }
        },
    }
    res_h3 = worker._inject_live_preview(h3_graph, None, obj_info)
    assert res_h3["_fh_preview_kj"]["inputs"]["audio_vae"] == ["4", 0]
    assert res_h3["_fh_preview_kj"]["inputs"]["preview_frames"] == 240
    assert res_h3["_fh_preview_kj"]["inputs"]["preview_fps"] == 7

    ltx_graph = {
        "8": {"class_type": "UNETLoader", "inputs": {"unet_name": "ltx-2.3-dev.safetensors"}},
        "10": {"class_type": "KSampler", "inputs": {"model": ["8", 0]}},
    }
    res_ltx = worker._inject_live_preview(ltx_graph, None, obj_info)
    assert "_fh_preview_taeltx" in res_ltx
    assert res_ltx["_fh_preview_kj"]["inputs"]["vae"] == ["_fh_preview_taeltx", 0]
    assert res_ltx["_fh_preview_kj"]["inputs"]["preview_fps"] == 25


def test_inject_live_preview_ltx_taeltx_in_tiny_vae_uses_25fps():
    ltx_graph = {
        "8": {"class_type": "UNETLoader", "inputs": {"unet_name": "ltx-2.5-22b-distilled.safetensors"}},
        "10": {"class_type": "KSampler", "inputs": {"model": ["8", 0]}},
    }
    obj_info = {
        "ModelPreviewOverrideKJ": {
            "input": {
                "required": {
                    "model": ["MODEL"],
                    "preview_frames": ["INT", {"default": 1}],
                    "preview_fps": ["INT", {"default": 12}],
                },
                "optional": {
                    "tiny_vae": [["none", "taeltx2_3.safetensors", "taeh3.safetensors"]],
                },
            }
        },
        "VAELoader": {
            "input": {
                "required": {
                    "vae_name": [["ltx-2.5-video-vae-bf16.safetensors"]],
                }
            }
        },
    }
    res = worker._inject_live_preview(ltx_graph, None, obj_info)
    kj_in = res["_fh_preview_kj"]["inputs"]
    assert kj_in["tiny_vae"] == "taeltx2_3.safetensors"
    assert kj_in["preview_fps"] == 25


def test_inject_live_preview_wires_all_samplers_in_twopass():
    graph = {
        "8": {"class_type": "UNETLoader", "inputs": {"unet_name": "PRISM.safetensors"}},
        "33": {"class_type": "BasicGuider", "inputs": {"model": ["8", 0]}},
        "36": {"class_type": "SamplerCustomAdvanced", "inputs": {"guider": ["33", 0]}},
        "43": {"class_type": "BasicGuider", "inputs": {"model": ["8", 0]}},
        "46": {"class_type": "SamplerCustomAdvanced", "inputs": {"guider": ["43", 0]}},
    }
    obj_info = {"ModelPreviewOverrideKJ": {"input": {"required": {"model": ["MODEL"]}}}}
    res = worker._inject_live_preview(graph, None, obj_info)
    assert res["33"]["inputs"]["model"] == ["_fh_preview_kj", 0]
    assert res["43"]["inputs"]["model"] == ["_fh_preview_kj", 0]
    assert res["_fh_preview_kj"]["inputs"]["model"] == ["8", 0]


def test_parse_comfy_binary_preview_rejects_invalid_magic():
    import struct

    bad_type1 = struct.pack(">II", 1, 1) + b"not-an-image-payload"
    assert worker._parse_comfy_binary_preview(bad_type1) is None

    good_type1 = struct.pack(">II", 1, 1) + b"\xff\xd8\xff\xe0\x00\x10JFIF"
    parsed = worker._parse_comfy_binary_preview(good_type1)
    assert parsed is not None
    assert parsed[1] == "image/jpeg"


def test_live_preview_disabled_bypass_and_extra_data_none(monkeypatch):
    import json
    from unittest.mock import AsyncMock

    graph = {
        "10": {"class_type": "UNETLoader", "inputs": {"unet_name": "model.safetensors"}},
        "14": {"class_type": "KSampler", "inputs": {"model": ["10", 0], "steps": 20}},
    }
    obj_info = {"ModelPreviewOverrideKJ": {"input": {"required": {"model": ["MODEL"]}}}}

    res_false = worker._inject_live_preview(graph, False, obj_info)
    res_dict_false = worker._inject_live_preview(graph, {"enabled": False}, obj_info)
    assert "_fh_preview_kj" not in res_false
    assert "_fh_preview_kj" not in res_dict_false
    assert res_false["14"]["inputs"]["model"] == ["10", 0]

    captured_prompts = []

    def fake_http(path, payload=None, timeout=60):
        if path == "/prompt":
            captured_prompts.append(payload)
            return json.dumps({"prompt_id": "p-1"})
        if path == "/history/p-1":
            return json.dumps({"p-1": {"status": {"completed": True}, "outputs": {}}})
        return "{}"

    monkeypatch.setattr(worker, "_http", fake_http)
    import aiohttp
    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", AsyncMock(side_effect=RuntimeError("no ws")))

    asyncio.run(worker._queue_and_wait(graph, live_preview_cfg={"enabled": False}))
    assert len(captured_prompts) == 1
    assert captured_prompts[0].get("extra_data") == {"preview_method": "none"}

    captured_prompts.clear()
    asyncio.run(worker._queue_and_wait(graph, live_preview_cfg=None))
    assert len(captured_prompts) == 1
    assert "extra_data" not in captured_prompts[0]


def test_handle_v2_live_preview_disabled_skips_injection(monkeypatch):
    from unittest.mock import AsyncMock
    captured = {}

    async def fake_queue_and_wait(prompt, **kwargs):
        captured["prompt"] = prompt
        captured["preview_ctx"] = worker._PREVIEW_CTX
        captured["cfg_ctx"] = worker._LIVE_PREVIEW_CFG_CTX
        return {"outputs": {}}

    monkeypatch.setattr(worker, "_get_cached_object_info", AsyncMock(return_value={
        "ModelPreviewOverrideKJ": {"input": {"required": {"model": ["MODEL"]}}},
        "UNETLoader": {"input": {"required": {"unet_name": [["m.safetensors"]]}}},
        "KSampler": {"input": {"required": {"model": ["MODEL"], "steps": ["INT", {"default": 20}]}}},
    }))
    monkeypatch.setattr(worker, "_preflight_validate", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_queue_and_wait", fake_queue_and_wait)
    monkeypatch.setattr(worker, "_collect_outputs", lambda *a, **kw: ([], {}))
    monkeypatch.setattr(worker, "_ensure_comfy", AsyncMock(return_value=None))
    monkeypatch.setattr(worker, "_prune_volume_outputs", lambda *a, **kw: None)
    monkeypatch.setattr(worker, "_collect_new_files", lambda *a, **kw: [])

    base_graph = {
        "10": {"class_type": "UNETLoader", "inputs": {"unet_name": "m.safetensors"}},
        "14": {"class_type": "KSampler", "inputs": {"model": ["10", 0], "steps": 20}},
    }
    for lp_val in (False, {"enabled": False}):
        captured.clear()
        asyncio.run(worker.handler(
            {"id": "job-v2-lp-off", "input": {"prompt_graph": base_graph, "live_preview": lp_val}},
        ))
        assert "_fh_preview_kj" not in captured["prompt"]
        assert captured["preview_ctx"] is None
        assert captured["cfg_ctx"] == {"enabled": False}
