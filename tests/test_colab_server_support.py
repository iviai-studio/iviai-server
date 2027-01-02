"""Tests for Phase 1 Google Colab server support in handler.py and pod_server.py."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import handler as worker  # noqa: E402
import pod_server  # noqa: E402


def test_build_comfy_cmd_python_and_triton_modes(monkeypatch) -> None:
    monkeypatch.setenv("COMFYUI_PYTHON", "/content/iviai/.venv/bin/python")
    monkeypatch.delenv("COMFYUI_EXTRA_ARGS", raising=False)

    monkeypatch.setenv("COMFYUI_ENABLE_TRITON", "true")
    cmd_on = worker._build_comfy_cmd()
    assert cmd_on[0] == "/content/iviai/.venv/bin/python"
    assert "--enable-triton-backend" in cmd_on

    monkeypatch.setenv("COMFYUI_ENABLE_TRITON", "false")
    cmd_off = worker._build_comfy_cmd()
    assert "--enable-triton-backend" not in cmd_off

    monkeypatch.setenv("COMFYUI_ENABLE_TRITON", "auto")
    monkeypatch.setattr(worker, "_python_has_module", lambda py, mod: True)
    assert "--enable-triton-backend" in worker._build_comfy_cmd()

    monkeypatch.setattr(worker, "_python_has_module", lambda py, mod: False)
    assert "--enable-triton-backend" not in worker._build_comfy_cmd()


def test_detect_provider(monkeypatch) -> None:
    for k in ("IVIAI_PROVIDER", "RUNPOD_POD_ID", "RUNPOD_ENDPOINT_ID", "COLAB_RELEASE_TAG", "COLAB_GPU"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(worker.os.path, "isdir", lambda _p: False)
    assert worker._detect_provider() == "self_hosted"

    monkeypatch.setenv("RUNPOD_POD_ID", "pod123")
    assert worker._detect_provider() == "runpod"

    monkeypatch.setenv("IVIAI_PROVIDER", "colab")
    assert worker._detect_provider() == "colab"

    monkeypatch.delenv("IVIAI_PROVIDER", raising=False)
    monkeypatch.delenv("RUNPOD_POD_ID", raising=False)
    monkeypatch.setenv("COLAB_RELEASE_TAG", "release-colab-20261201")
    assert worker._detect_provider() == "colab"


def test_system_telemetry_nvidia_smi_fallback(monkeypatch) -> None:
    worker._SYSTEM_TELEMETRY_CACHE = None

    def fail_http(path, payload=None, timeout=30):
        raise ConnectionError("ComfyUI still booting")

    def fake_run(cmd, capture_output=True, text=True, timeout=2):
        assert cmd[0] == "nvidia-smi"
        return subprocess.CompletedProcess(cmd, 0, stdout="NVIDIA L4, 23034, 22500\n", stderr="")

    monkeypatch.setattr(worker, "_http", fail_http)
    monkeypatch.setattr(worker.subprocess, "run", fake_run)

    tel = worker.system_telemetry()
    assert tel["gpu_name"] == "NVIDIA L4"
    assert tel["vram_total_mb"] == 23034
    assert tel["vram_free_mb"] == 22500


def test_resolve_public_url_handles_dynamic_loopback_tunnel(monkeypatch) -> None:
    monkeypatch.delenv("RUNPOD_POD_ID", raising=False)

    # Loopback POD_PUBLIC_URL adapts to request's active forwarded loopback port
    monkeypatch.setattr(pod_server, "POD_PUBLIC_URL", "http://127.0.0.1:18000")
    req_local = make_mocked_request("POST", "/run", headers={"Host": "127.0.0.1:28000"})
    assert pod_server._resolve_public_url(req_local) == "http://127.0.0.1:28000"

    # auto mode also uses incoming Host header
    monkeypatch.setattr(pod_server, "POD_PUBLIC_URL", "auto")
    assert pod_server._resolve_public_url(req_local) == "http://127.0.0.1:28000"

    # Explicit non-loopback public URL is preserved verbatim
    monkeypatch.setattr(pod_server, "POD_PUBLIC_URL", "https://custom.example.com")
    assert pod_server._resolve_public_url(req_local) == "https://custom.example.com"


def test_health_exposes_provider_uptime_disk_and_gpu(monkeypatch) -> None:
    monkeypatch.setattr(pod_server, "POD_API_KEY", "")
    monkeypatch.setenv("IVIAI_PROVIDER", "colab")
    monkeypatch.setattr(
        worker,
        "system_telemetry",
        lambda: {
            "gpu_name": "NVIDIA L4",
            "disk_vol_free_gb": 207.8,
            "disk_vol_total_gb": 235.6,
        },
    )

    async def _run() -> None:
        async with TestClient(TestServer(pod_server.create_app())) as client:
            resp = await client.get("/health")
            assert resp.status == 200
            data = await resp.json()
            assert data["provider"] == "colab"
            assert isinstance(data["uptime_s"], (int, float)) and data["uptime_s"] >= 0
            assert data["disk_free_gb"] == 207.8
            assert data["disk_total_gb"] == 235.6
            assert data["gpu_name"] == "NVIDIA L4"

    asyncio.run(_run())


def test_maintenance_update_models_forwards_include_files_and_skip_trt_and_clears_cache(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pod_server, "POD_API_KEY", "")
    monkeypatch.setattr(worker, "VOLUME_READ_ONLY", False)
    monkeypatch.setenv("UPDATE_MODELS_LOG", str(tmp_path / "update.log"))
    pod_server._MAINTENANCE_STATE["status"] = "idle"
    captured_cmds: list[list[str]] = []

    async def fake_run(cmd: list[str], log_path: Path) -> None:
        captured_cmds.append(list(cmd))
        pod_server._MAINTENANCE_STATE["status"] = "completed"
        pod_server._MAINTENANCE_STATE["returncode"] = 0

    monkeypatch.setattr(pod_server, "_run_update_models", fake_run)

    async def _run() -> None:
        async with TestClient(TestServer(pod_server.create_app())) as client:
            # Reject traversal entry
            r_bad = await client.post(
                "/maintenance/update-models",
                json={"include_files": ["../secret.txt"]},
            )
            assert r_bad.status == 400

            # Accept valid include_files + skip_trt=true
            r_ok = await client.post(
                "/maintenance/update-models",
                json={
                    "profiles": "qwen21",
                    "include_files": ["vae/qwen_image_2.1_vae_bf16.safetensors"],
                    "skip_trt": True,
                    "missing_only": True,
                },
            )
            assert r_ok.status == 200
            await asyncio.sleep(0)

            assert captured_cmds
            cmd = captured_cmds[0]
            assert "--include-files" in cmd
            assert "vae/qwen_image_2.1_vae_bf16.safetensors" in cmd
            assert "--skip-trt" in cmd

            # skip_trt="auto"
            pod_server._MAINTENANCE_STATE["status"] = "idle"
            r_auto = await client.post(
                "/maintenance/update-models",
                json={"skip_trt": "auto"},
            )
            assert r_auto.status == 200
            await asyncio.sleep(0)
            assert "--skip-trt-auto" in captured_cmds[1]

    asyncio.run(_run())


def test_run_update_models_clears_object_info_cache_on_success(tmp_path: Path, monkeypatch) -> None:
    worker._OBJECT_INFO_CACHE = {"DummyNode": {}}
    log_path = tmp_path / "update.log"
    pod_server._MAINTENANCE_STATE["status"] = "running"

    async def _run() -> None:
        await pod_server._run_update_models([sys.executable, "-c", "print('ok')"], log_path)
        assert pod_server._MAINTENANCE_STATE["status"] == "completed"
        assert pod_server._MAINTENANCE_STATE["returncode"] == 0
        assert worker._OBJECT_INFO_CACHE is None

    asyncio.run(_run())
