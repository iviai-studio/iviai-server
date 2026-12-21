"""Unit tests for runpod-forgehub V2-only handler and pod_server."""

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import handler as worker  # noqa: E402
import pod_server  # noqa: E402


def test_health_action():
    res = asyncio.run(worker.handler({"id": "h1", "input": {"action": "health"}}))
    assert res["status"] == "ok"
    assert res["api_version"] == 2
    assert "v2_only" in res["capabilities"]
    assert "object_info" in res["capabilities"]
    assert res["profiles"] == ["core", "mmh3"]


def test_object_info_action():
    async def fake_ensure():
        return None

    with patch.object(worker, "_ensure_comfy", side_effect=fake_ensure), \
         patch.object(worker, "_http", return_value=json.dumps({"KSampler": {"input": {}}}).encode()) as mock_http:
        res = asyncio.run(worker.handler({"id": "o1", "input": {"action": "object_info"}}))
        assert "KSampler" in res["object_info"]
        mock_http.assert_called_with("/object_info", None, 60)

        res2 = asyncio.run(worker.handler({"id": "o2", "input": {"action": "object_info", "node_class": "KSampler"}}))
        assert "KSampler" in res2["object_info"]
        mock_http.assert_called_with("/object_info/KSampler", None, 60)


def test_v1_payload_rejected():
    with pytest.raises(ValueError, match="V2 jobs"):
        asyncio.run(worker.handler({"id": "v1", "input": {"workflow": "MiniMaxH3-Turbo-T2VA.json", "prompt": "hi"}}))

    with pytest.raises(ValueError, match="API format"):
        asyncio.run(worker.handler({"id": "ui", "input": {"prompt_graph": {"nodes": [], "links": []}}}))


def test_patch_v2_explicit_targets_and_immutability():
    graph = {
        "1": {
            "class_type": "LoadImage",
            "inputs": {
                "image": "default.png",
                "LoadImageMiniState": "default.png",
                "LoadImagePixState": json.dumps({"orig_name": "default.png"}),
            },
        },
        "2": {"class_type": "LoadVideo", "inputs": {"file": "default.mp4"}},
        "3": {"class_type": "VHS_LoadVideo", "inputs": {"video": "default2.mp4"}},
        "4": {"class_type": "LoadAudio", "inputs": {"audio": "default.wav"}},
        "5": {"class_type": "SaveVideo", "inputs": {"filename_prefix": "out_%date:yyyy-MM-dd%"}},
    }
    original = json.dumps(graph, sort_keys=True)
    uploaded = []

    def fake_upload(fname, _data):
        uploaded.append(fname)
        return f"up_{fname}"

    job = {
        "job_name": "test-job",
        "images": ["AAAA"],
        "video": "BBBB",
        "audio": "CCCC",
        "media_targets": {
            "images": ["1:image"],
            "video": ["2:file"],
            "audio": ["4:audio"],
        },
    }
    with patch.object(worker, "_upload", side_effect=fake_upload), \
         patch.object(worker, "_media_bytes", return_value=b"bytes"):
        patched = worker._patch_v2(graph, job)

    assert json.dumps(graph, sort_keys=True) == original
    assert patched["1"]["inputs"]["image"] == "up_test-job_0.png"
    assert patched["1"]["inputs"]["LoadImageMiniState"] == "up_test-job_0.png"
    assert json.loads(patched["1"]["inputs"]["LoadImagePixState"])["orig_name"] == "up_test-job_0.png"
    assert patched["2"]["inputs"]["file"] == "up_test-job.mp4"
    assert patched["4"]["inputs"]["audio"] == "up_test-job.wav"
    assert "%date:" not in patched["5"]["inputs"]["filename_prefix"]


def test_patch_v2_sequential_fallback_and_prune_cascade():
    graph = {
        "10": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
        "11": {"class_type": "LoadImage", "inputs": {"image": "unused.png"}},
        "12": {"class_type": "ImageResize", "inputs": {"image": ["11", 0]}},
        "13": {"class_type": "LoadAudio", "inputs": {"audio": "unused.wav"}},
        "14": {"class_type": "SaveImage", "inputs": {"images": ["10", 0]}},
    }
    with patch.object(worker, "_upload", return_value="uploaded_0.png"), \
         patch.object(worker, "_media_bytes", return_value=b"x"):
        patched = worker._patch_v2(graph, {"job_name": "seq", "images": ["AAAA"]})

    assert patched["10"]["inputs"]["image"] == "uploaded_0.png"
    assert "11" not in patched
    assert "12" not in patched
    assert "13" not in patched
    assert "14" in patched


def test_handler_end_to_end_mocked():
    graph = {
        "1": {"class_type": "CLIPTextEncode", "inputs": {"text": "old"}},
        "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}},
    }
    fake_history = {
        "outputs": {
            "2": {"images": [{"filename": "res.png", "subfolder": "", "type": "output"}]}
        }
    }

    async def fake_ensure():
        return None

    async def fake_wait(_prompt):
        return fake_history

    async def fake_object_info(force_refresh: bool = False):
        return {
            "CLIPTextEncode": {"input": {"required": {"text": ["STRING", {}]}}},
            "SaveImage": {"input": {"required": {"images": ["IMAGE"]}}},
        }

    with patch.object(worker, "_ensure_comfy", side_effect=fake_ensure), \
         patch.object(worker, "_get_cached_object_info", side_effect=fake_object_info), \
         patch.object(worker, "_queue_and_wait", side_effect=fake_wait), \
         patch.object(worker, "_http", return_value=b"PNGDATA"):
        res = asyncio.run(worker.handler({
            "id": "e2e",
            "input": {"prompt_graph": graph, "params": {"1:text": "new prompt"}},
        }))

    assert len(res["outputs"]) == 1
    assert res["outputs"][0]["filename"] == "res.png"
    assert "b64" in res["outputs"][0]


def test_pod_server_routes():
    async def run_checks():
        async def fake_ensure():
            return None

        app = pod_server.create_app()
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/health")
            assert resp.status == 200
            data = await resp.json()
            assert data["api_version"] == 2
            assert data["mode"] == "pod"

            with patch.object(worker, "_ensure_comfy", side_effect=fake_ensure), \
                 patch.object(worker, "_http", return_value=json.dumps({"LoadImage": {}}).encode()):
                oi = await client.get("/object_info")
                assert oi.status == 200
                assert "LoadImage" in (await oi.json())

            hs = await client.post("/runsync", json={"input": {"action": "health"}})
            assert hs.status == 200
            assert (await hs.json())["status"] == "COMPLETED"

            v1 = await client.post("/runsync", json={"input": {"workflow": "MiniMaxH3-Turbo-T2VA.json"}})
            assert v1.status == 200
            v1_json = await v1.json()
            assert v1_json["status"] == "FAILED"
            assert "V2 jobs" in v1_json["error"]

    asyncio.run(run_checks())


def test_patch_v2_media_placeholders_in_json_widget():
    timeline = json.dumps({
        "segments": [
            {"id": "1", "imageFile": "{{media:images[0]}}"},
            {"id": "2", "imageFile": "{{media:images[1]}}"},
        ],
        "video": "{{media:video}}",
        "audio": "{{media:audio}}",
    })
    graph = {
        "724": {
            "class_type": "LTXDirector",
            "inputs": {"timeline_data": timeline},
        }
    }
    original = json.dumps(graph, sort_keys=True)
    with patch.object(worker, "_upload", side_effect=lambda fname, _d: f"up_{fname}"), \
         patch.object(worker, "_media_bytes", return_value=b"x"):
        patched = worker._patch_v2(graph, {
            "job_name": "dir",
            "images": ["A", "B"],
            "video": "V",
            "audio": "AU",
        })

    assert json.dumps(graph, sort_keys=True) == original
    parsed = json.loads(patched["724"]["inputs"]["timeline_data"])
    assert parsed["segments"][0]["imageFile"] == "up_dir_0.png"
    assert parsed["segments"][1]["imageFile"] == "up_dir_1.png"
    assert parsed["video"] == "up_dir.mp4"
    assert parsed["audio"] == "up_dir.wav"


def test_preflight_rejects_missing_custom_node_before_media_upload():
    graph = {
        "1": {"class_type": "LoadImage", "inputs": {"image": "a.png"}},
        "2": {"class_type": "LTXDirector", "inputs": {"timeline_data": "{}"}},
    }

    async def fake_ensure():
        return None

    async def fake_object_info(force_refresh: bool = False):
        return {"LoadImage": {"input": {"required": {"image": [["a.png"], {}]}}}}

    with patch.object(worker, "_ensure_comfy", side_effect=fake_ensure), \
         patch.object(worker, "_get_cached_object_info", side_effect=fake_object_info), \
         patch.object(worker, "_patch_v2") as mock_patch:
        with pytest.raises(ValueError, match="missing custom node.*LTXDirector"):
            asyncio.run(worker.handler({
                "id": "missing-node",
                "input": {"prompt_graph": graph, "images": ["AAAA"]},
            }))
        mock_patch.assert_not_called()


def test_preflight_rejects_missing_model_with_prep_status(tmp_path: Path):
    status_file = tmp_path / "prep.status.json"
    status_file.write_text(json.dumps({
        "status": "partial",
        "failed": 1,
        "failed_models": ["diffusion_models/ltx-2.5.safetensors"],
        "error": "Failed to download 1 model(s)",
    }), encoding="utf-8")

    graph = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": "ltx-2.5.safetensors"}},
    }

    async def fake_ensure():
        return None

    async def fake_object_info(force_refresh: bool = False):
        return {
            "UNETLoader": {"input": {"required": {"unet_name": [["PRISM_DMAD_PDMD_int8.safetensors"], {}]}}},
        }

    with patch.object(worker, "PREP_STATUS", str(status_file)), \
         patch.object(worker, "_ensure_comfy", side_effect=fake_ensure), \
         patch.object(worker, "_get_cached_object_info", side_effect=fake_object_info):
        with pytest.raises(ValueError, match="ltx-2.5.safetensors.*failed downloads: diffusion_models/ltx-2.5.safetensors"):
            asyncio.run(worker.handler({"id": "missing-model", "input": {"prompt_graph": graph}}))

        hp = worker.health_payload()
        assert hp["prep"]["status"] == "partial"
        assert hp["prep"]["failed_models"] == ["diffusion_models/ltx-2.5.safetensors"]


def test_wait_prep_raises_on_timeout(tmp_path: Path):
    missing_done = tmp_path / "never-created.done"
    with patch.object(worker, "PREP_DONE", str(missing_done)), \
         patch.object(worker, "PREP_TIMEOUT_S", 0):
        with pytest.raises(TimeoutError, match="populate-volume.sh"):
            worker._wait_prep()


def test_format_prompt_error_parses_node_errors():
    body = json.dumps({
        "error": {"type": "prompt_outputs_failed_validation", "message": "Prompt outputs failed validation"},
        "node_errors": {
            "12": {
                "class_type": "UNETLoader",
                "errors": [{"message": "Value not in list", "details": "unet_name: 'foo.safetensors' not in []"}],
            }
        },
    })
    summary = worker._format_prompt_error(body)
    assert summary is not None
    assert "Prompt outputs failed validation" in summary
    assert "UNETLoader (#12)" in summary
    assert "foo.safetensors" in summary


def test_preflight_ignores_non_model_dynamic_combo_widgets():
    prompt = {
        "205": {
            "class_type": "ComfyUI-PerfectVideoResolution",
            "inputs": {
                "model": "MiniMax H3",
                "aspect_ratio": "16:9",
                "resolution": "864x1184",
                "use_image_aspect": False,
            },
        },
        "10": {
            "class_type": "UNETLoader",
            "inputs": {"unet_name": "PRISM_DMAD_PDMD_int8.safetensors"},
        },
    }
    object_info = {
        "ComfyUI-PerfectVideoResolution": {
            "input": {
                "required": {
                    "model": [["MiniMax H3", "LTX"], {}],
                    "aspect_ratio": [["16:9", "3:4"], {}],
                    "resolution": [["Native — 1344×768", "Fast Draft — 672×384"], {}],
                }
            }
        },
        "UNETLoader": {
            "input": {
                "required": {
                    "unet_name": [["PRISM_DMAD_PDMD_int8.safetensors"], {}],
                }
            }
        },
    }
    # Should not raise for dynamic WxH resolution values on non-model COMBO widgets.
    worker._preflight_validate(prompt, object_info, check_models=True)


def test_clamp_seed_inputs_respects_object_info_bounds():
    object_info = {
        "QwenVL_Unified_PromptEnhancer": {
            "input": {
                "required": {
                    "seed": ["INT", {"default": 1, "min": 1, "max": 4294967295}],
                    "max_tokens": ["INT", {"default": 8192, "min": 1, "max": 8192}],
                }
            }
        },
        "RandomNoise": {
            "input": {
                "required": {
                    "noise_seed": ["INT", {"default": 0, "min": 0, "max": 2**64 - 1}],
                }
            }
        },
    }
    prompt = {
        "544:549": {
            "class_type": "QwenVL_Unified_PromptEnhancer",
            "inputs": {"seed": 2717924796164703, "max_tokens": 99999},
        },
        "544:550": {
            "class_type": "QwenVL_Unified_PromptEnhancer",
            "inputs": {"seed": 0},
        },
        "544:551": {
            "class_type": "QwenVL_Unified_PromptEnhancer",
            "inputs": {"seed": 1111229977},
        },
        "544:555": {
            "class_type": "RandomNoise",
            "inputs": {"noise_seed": ["548", 0]},
        },
    }

    worker._clamp_seed_inputs(prompt, object_info)

    s_clamped = prompt["544:549"]["inputs"]["seed"]
    assert 1 <= s_clamped <= 4294967295
    assert prompt["544:549"]["inputs"]["max_tokens"] == 99999
    assert 1 <= prompt["544:550"]["inputs"]["seed"] <= 4294967295
    assert prompt["544:551"]["inputs"]["seed"] == 1111229977
    assert prompt["544:555"]["inputs"]["noise_seed"] == ["548", 0]


def test_handler_clamps_out_of_range_seed_before_queueing():
    graph = {
        "544:549": {
            "class_type": "QwenVL_Unified_PromptEnhancer",
            "inputs": {"seed": 2717924796164703},
        },
        "2": {"class_type": "SaveImage", "inputs": {"images": ["544:549", 0]}},
    }
    queued_prompts = []

    async def fake_ensure():
        return None

    async def fake_object_info(force_refresh: bool = False):
        return {
            "QwenVL_Unified_PromptEnhancer": {
                "input": {"required": {"seed": ["INT", {"default": 1, "min": 1, "max": 4294967295}]}}
            },
            "SaveImage": {"input": {"required": {"images": ["IMAGE"]}}},
        }

    async def fake_wait(prompt):
        queued_prompts.append(prompt)
        return {"outputs": {}}

    with patch.object(worker, "_ensure_comfy", side_effect=fake_ensure), \
         patch.object(worker, "_get_cached_object_info", side_effect=fake_object_info), \
         patch.object(worker, "_queue_and_wait", side_effect=fake_wait):
        asyncio.run(worker.handler({"id": "clamp-e2e", "input": {"prompt_graph": graph}}))

    assert len(queued_prompts) == 1
    assert 1 <= queued_prompts[0]["544:549"]["inputs"]["seed"] <= 4294967295


def test_sync_pixaroma_seed_state_updates_run_seed_and_preserves_keys():
    prompt = {
        "548": {
            "class_type": "PixaromaSeed",
            "inputs": {
                "SeedState": json.dumps({"runSeed": 7460733854779319, "mode": "random"}),
                "seed": 424242,
            },
        },
        "549": {
            "class_type": "PixaromaSeed",
            "inputs": {"SeedState": "not-json", "seed": 777},
        },
    }
    worker._sync_pixaroma_seed_state(prompt)
    assert json.loads(prompt["548"]["inputs"]["SeedState"]) == {"runSeed": 424242, "mode": "random"}
    assert json.loads(prompt["549"]["inputs"]["SeedState"]) == {"runSeed": 777}


def test_handler_syncs_pixaroma_seed_state_after_params_and_clamping():
    graph = {
        "548": {
            "class_type": "PixaromaSeed",
            "inputs": {
                "SeedState": json.dumps({"runSeed": 7460733854779319}),
                "seed": 7460733854779319,
            },
        },
        "2": {"class_type": "SaveImage", "inputs": {"images": ["548", 0]}},
    }
    queued_prompts = []

    async def fake_ensure():
        return None

    async def fake_object_info(force_refresh: bool = False):
        return {
            "PixaromaSeed": {
                "input": {"required": {"seed": ["INT", {"default": 1, "min": 1, "max": 4294967295}]}}
            },
            "SaveImage": {"input": {"required": {"images": ["IMAGE"]}}},
        }

    async def fake_wait(prompt):
        queued_prompts.append(prompt)
        return {"outputs": {}}

    with patch.object(worker, "_ensure_comfy", side_effect=fake_ensure), \
         patch.object(worker, "_get_cached_object_info", side_effect=fake_object_info), \
         patch.object(worker, "_queue_and_wait", side_effect=fake_wait):
        asyncio.run(worker.handler({
            "id": "pix-seed-e2e",
            "input": {"prompt_graph": graph, "params": {"548:seed": 2717924796164703}},
        }))

    assert len(queued_prompts) == 1
    node_548 = queued_prompts[0]["548"]["inputs"]
    assert 1 <= node_548["seed"] <= 4294967295
    assert json.loads(node_548["SeedState"])["runSeed"] == node_548["seed"]


def test_s3_client_cloudflare_r2_and_runpod_s3():
    import types

    calls = []

    class FakeConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeBoto3:
        @staticmethod
        def client(service, **kwargs):
            calls.append((service, kwargs))
            return "fake-client"

    fake_botocore_config = types.ModuleType("botocore.config")
    fake_botocore_config.Config = FakeConfig
    fake_botocore = types.ModuleType("botocore")
    fake_botocore.config = fake_botocore_config

    with patch.dict(sys.modules, {
        "boto3": FakeBoto3,
        "botocore": fake_botocore,
        "botocore.config": fake_botocore_config,
    }):
        r2_res = worker._s3_client({
            "endpointUrl": "https://abc123.r2.cloudflarestorage.com",
            "accessId": "ak",
            "accessSecret": "sk",
            "bucketName": "forgehub-temp",
        })
        assert r2_res == "fake-client"
        assert calls[-1][1]["region_name"] == "auto"
        cfg_kwargs = calls[-1][1]["config"].kwargs
        assert cfg_kwargs["signature_version"] == "s3v4"
        assert cfg_kwargs["s3"] == {"addressing_style": "path"}
        assert cfg_kwargs["request_checksum_calculation"] == "when_required"
        assert cfg_kwargs["response_checksum_validation"] == "when_required"

        rp_res = worker._s3_client({
            "endpointUrl": "https://s3api-us-ne-1.runpod.io/",
            "accessId": "ak2",
            "accessSecret": "sk2",
            "bucketName": "vol123",
        })
        assert rp_res == "fake-client"
        assert calls[-1][1]["region_name"] == "us-ne-1"


def test_prune_volume_outputs_respects_readonly_and_external_s3(tmp_path):
    import os

    outputs_root = tmp_path / worker.S3_PREFIX
    stale_dir = outputs_root / "old_job"
    stale_dir.mkdir(parents=True)
    old_ts = 1000.0
    os.utime(stale_dir, (old_ts, old_ts))

    with patch.object(worker, "VOL_ROOT", str(tmp_path)):
        with patch.object(worker, "VOLUME_READ_ONLY", True):
            worker._prune_volume_outputs(max_age_s=60, s3_cfg={"endpointUrl": "https://s3api-us-ne-1.runpod.io/"})
            assert stale_dir.exists()

        with patch.object(worker, "VOLUME_READ_ONLY", False):
            worker._prune_volume_outputs(max_age_s=60, s3_cfg={"endpointUrl": "https://abc123.r2.cloudflarestorage.com"})
            assert stale_dir.exists()

            worker._prune_volume_outputs(max_age_s=60, s3_cfg={"endpointUrl": "https://s3api-us-ne-1.runpod.io/"})
            assert not stale_dir.exists()


def test_health_payload_exposes_volume_read_only_and_comfy_log_path():
    res = worker.health_payload()
    assert "volume_read_only" in res
    assert isinstance(res["volume_read_only"], bool)
    assert res["comfy_log_path"] == worker.COMFY_LOG_PATH


def test_pod_server_files_dir_defaults_to_tmp(monkeypatch):
    import importlib

    monkeypatch.delenv("POD_FILES_DIR", raising=False)
    reloaded = importlib.reload(pod_server)
    assert str(reloaded.POD_FILES_DIR).replace("\\", "/") == "/tmp/pod_outputs"


def test_prune_s3_outputs_deletes_only_expired_runpod_objects():
    import datetime as dt
    from unittest.mock import MagicMock

    now = dt.datetime.now(dt.timezone.utc)
    old_dt = now - dt.timedelta(hours=25)
    fresh_dt = now - dt.timedelta(hours=1)

    fake_client = MagicMock()
    fake_client.list_objects_v2.return_value = {
        "IsTruncated": False,
        "Contents": [
            {"Key": "outputs/job1/old.mp4", "LastModified": old_dt},
            {"Key": "outputs/job2/fresh.mp4", "LastModified": fresh_dt},
        ],
    }

    s3_cfg = {
        "endpointUrl": "https://s3api-eu-ro-1.runpod.io/",
        "bucketName": "vol123",
        "accessId": "user_1",
        "accessSecret": "rps_1",
    }

    with patch.object(worker, "_s3_client", return_value=fake_client):
        with patch.object(worker, "VOLUME_READ_ONLY", True):
            worker._prune_volume_outputs(max_age_s=86400, s3_cfg=s3_cfg)

    fake_client.delete_objects.assert_called_once_with(
        Bucket="vol123",
        Delete={"Objects": [{"Key": "outputs/job1/old.mp4"}]},
    )


def test_prune_volume_outputs_skips_s3_gc_for_r2():
    r2_cfg = {
        "endpointUrl": "https://acc123.r2.cloudflarestorage.com",
        "bucketName": "my-r2-bucket",
        "accessId": "key",
        "accessSecret": "secret",
    }
    with patch.object(worker, "_s3_client") as mock_client:
        worker._prune_volume_outputs(max_age_s=86400, s3_cfg=r2_cfg)
    mock_client.assert_not_called()


def test_emit_file_uploads_to_external_runpod_s3_and_r2():
    from unittest.mock import MagicMock

    fake_client = MagicMock()
    fake_client.generate_presigned_url.return_value = "https://s3api-eu-ro-1.runpod.io/vol123/outputs/j1/video.mp4"

    job_runpod = {
        "id": "j1",
        "s3Config": {
            "endpointUrl": "https://s3api-eu-ro-1.runpod.io/",
            "bucketName": "vol123",
            "accessId": "user_1",
            "accessSecret": "rps_1",
        },
    }
    big_data = b"x" * (worker.INLINE_MAX + 1024)
    with patch.object(worker, "_s3_client", return_value=fake_client):
        res = worker._emit_file("video.mp4", big_data, job_runpod, [0])
    assert res["filename"] == "video.mp4"
    assert res["url"].startswith("https://s3api-eu-ro-1.runpod.io/")
    fake_client.put_object.assert_called_once()


def test_set_loader_image_preserves_load_image_mini_state_json():
    inp = {
        "image": "old.jpg",
        "LoadImageMiniState": json.dumps({"version": 1, "mode": "off", "orig_name": "old.jpg"}),
    }
    worker._set_loader_image(inp, "new_0.png")
    assert inp["image"] == "new_0.png"
    parsed = json.loads(inp["LoadImageMiniState"])
    assert parsed["version"] == 1
    assert parsed["mode"] == "off"
    assert parsed["orig_name"] == "new_0.png"

    plain_inp = {"image": "old.jpg", "LoadImageMiniState": "old.jpg"}
    worker._set_loader_image(plain_inp, "new_1.png")
    assert plain_inp["LoadImageMiniState"] == "new_1.png"


def test_fill_missing_required_defaults_populates_scalar_widgets_only():
    prompt = {
        "1": {
            "class_type": "QwenVL_Unified",
            "inputs": {"prompt": "hello", "image": ["2", 0]},
        }
    }
    object_info = {
        "QwenVL_Unified": {
            "input": {
                "required": {
                    "prompt": ["STRING", {"default": ""}],
                    "style_tag": [["None", "[ANIME]"], {"default": "None"}],
                    "camera_tag": [["None", "closeup"]],
                    "image": ["IMAGE", {}],
                }
            }
        }
    }
    worker._fill_missing_required_defaults(prompt, object_info)
    assert prompt["1"]["inputs"]["prompt"] == "hello"
    assert prompt["1"]["inputs"]["style_tag"] == "None"
    assert prompt["1"]["inputs"]["camera_tag"] == "None"
    assert prompt["1"]["inputs"]["image"] == ["2", 0]


def test_queue_and_wait_raises_on_http_200_node_errors():
    import asyncio
    from unittest.mock import patch

    fake_resp = json.dumps({
        "prompt_id": "p-123",
        "node_errors": {
            "515:547": {
                "class_type": "QwenVL_Unified",
                "errors": [{"message": "Required input is missing", "details": "style_tag"}],
            }
        },
    }).encode()

    with patch.object(worker, "_http", return_value=fake_resp):
        try:
            asyncio.run(worker._queue_and_wait({"515:547": {"class_type": "QwenVL_Unified", "inputs": {}}}))
            assert False, "Expected RuntimeError on node_errors"
        except RuntimeError as exc:
            assert "style_tag" in str(exc)
