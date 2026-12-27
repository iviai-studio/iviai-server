"""Security hardening tests for pod_server.py and handler.py."""

import asyncio
import importlib
import sys
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import handler as worker  # noqa: E402
import pod_server  # noqa: E402


def test_pod_server_ignores_runpod_api_key_fallback(monkeypatch):
    monkeypatch.delenv("POD_API_KEY", raising=False)
    monkeypatch.setenv("RUNPOD_API_KEY", "rpa_should_never_be_pod_auth")
    try:
        reloaded = importlib.reload(pod_server)
        assert reloaded.POD_API_KEY == ""

        async def _run():
            async with TestClient(TestServer(reloaded.create_app())) as client:
                r = await client.get("/health")
                assert r.status == 200
                data = await r.json()
                assert data["auth_required"] is False

        asyncio.run(_run())
    finally:
        monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
        importlib.reload(pod_server)


def test_pod_server_enforces_dedicated_pod_api_key(monkeypatch):
    monkeypatch.setenv("POD_API_KEY", "iviai_pod_dedicated_secret_123")
    monkeypatch.setenv("RUNPOD_API_KEY", "rpa_account_secret_should_fail")
    try:
        reloaded = importlib.reload(pod_server)
        assert reloaded.POD_API_KEY == "iviai_pod_dedicated_secret_123"

        async def _run():
            async with TestClient(TestServer(reloaded.create_app())) as client:
                # No auth -> 401
                r_none = await client.get("/logs")
                assert r_none.status == 401

                # Account RUNPOD_API_KEY -> 401
                r_wrong = await client.get(
                    "/logs",
                    headers={"Authorization": "Bearer rpa_account_secret_should_fail"},
                )
                assert r_wrong.status == 401

                # Dedicated POD_API_KEY -> 200
                r_ok = await client.get(
                    "/logs",
                    headers={"Authorization": "Bearer iviai_pod_dedicated_secret_123"},
                )
                assert r_ok.status == 200

        asyncio.run(_run())
    finally:
        monkeypatch.delenv("POD_API_KEY", raising=False)
        monkeypatch.delenv("RUNPOD_API_KEY", raising=False)
        importlib.reload(pod_server)


def test_comfy_subprocess_env_strips_pod_runpod_and_s3_secrets(monkeypatch, tmp_path):
    sample_env = {
        "PATH": "/usr/bin",
        "COMFYUI_DIR": "/opt/comfyui-baked",
        "HF_TOKEN": "hf_keep_for_hf_nodes",
        "POD_API_KEY": "iviai_pod_secret_abc",
        "RUNPOD_API_KEY": "rpa_secret_xyz",
        "S3_ACCESS_KEY_ID": "user_123",
        "S3_SECRET_ACCESS_KEY": "rps_secret_1",
        "S3_ACCESS_ID": "user_456",
        "S3_ACCESS_SECRET": "rps_secret_2",
    }
    sanitized = worker._comfy_subprocess_env(sample_env)
    assert sanitized["PATH"] == "/usr/bin"
    assert sanitized["COMFYUI_DIR"] == "/opt/comfyui-baked"
    assert sanitized["HF_TOKEN"] == "hf_keep_for_hf_nodes"
    for forbidden in (
        "POD_API_KEY",
        "RUNPOD_API_KEY",
        "S3_ACCESS_KEY_ID",
        "S3_SECRET_ACCESS_KEY",
        "S3_ACCESS_ID",
        "S3_ACCESS_SECRET",
    ):
        assert forbidden not in sanitized

    # Verify _boot_comfy passes sanitized env to subprocess.Popen
    captured = {}

    class _FakeProc:
        def poll(self):
            return None

    def fake_popen(cmd, **kwargs):
        captured["env"] = kwargs.get("env")
        return _FakeProc()

    calls = {"n": 0}

    def fake_http(path, payload=None, timeout=30):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("not up yet")
        return b"{}"

    monkeypatch.setenv("POD_API_KEY", "iviai_pod_boot_secret")
    monkeypatch.setenv("RUNPOD_API_KEY", "rpa_boot_secret")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "rps_boot_secret")
    monkeypatch.setattr(worker, "COMFY_LOG_PATH", str(tmp_path / "comfy.log"))
    monkeypatch.setattr(worker, "_http", fake_http)
    monkeypatch.setattr(worker.subprocess, "Popen", fake_popen)

    worker._boot_comfy()
    assert isinstance(captured["env"], dict)
    assert "POD_API_KEY" not in captured["env"]
    assert "RUNPOD_API_KEY" not in captured["env"]
    assert "S3_SECRET_ACCESS_KEY" not in captured["env"]


def test_redact_secrets_masks_iviai_pod_tokens():
    line = "Auth failed for iviai_pod_AbCdEf1234567890_- and rpa_xyz987 and Bearer secret_tok"
    redacted = worker.redact_secrets(line)
    assert "iviai_pod_AbCdEf1234567890_-" not in redacted
    assert "rpa_xyz987" not in redacted
    assert "secret_tok" not in redacted
    assert redacted.count("***REDACTED***") == 3


def test_emit_file_prioritizes_native_pod_offload_over_s3(tmp_path, monkeypatch):
    def fail_s3(_cfg):
        raise AssertionError("Pod mode must prioritize native /files offload over S3")

    monkeypatch.setattr(worker, "_s3_client", fail_s3)
    big_data = b"x" * (worker.INLINE_MAX + 1024)
    job = {
        "id": "job_pod_1",
        "_pod_files_dir": str(tmp_path),
        "_pod_public_url": "https://pod123-8000.proxy.runpod.net",
        "_pod_sign_fn": lambda jid, fn: "signed_tok",
        "s3Config": {
            "endpointUrl": "https://s3api-eu-ro-1.runpod.io/",
            "bucketName": "vol_1",
            "accessId": "user_1",
            "accessSecret": "rps_secret_1",
        },
    }
    res = worker._emit_file("video.mp4", big_data, job, [0])
    assert res["filename"] == "video.mp4"
    assert res["url"] == "https://pod123-8000.proxy.runpod.net/files/job_pod_1/video.mp4?token=signed_tok"
    assert (tmp_path / "job_pod_1" / "video.mp4").read_bytes() == big_data

