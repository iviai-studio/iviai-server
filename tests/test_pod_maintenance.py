import asyncio
import sys
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import handler as worker  # noqa: E402
import pod_server  # noqa: E402


def test_post_free_and_get_logs_redaction(tmp_path, monkeypatch):
    monkeypatch.setattr(pod_server, "POD_API_KEY", "")
    monkeypatch.setenv("HF_TOKEN", "hf_super_secret_value_123")

    log_file = tmp_path / "comfy.log"
    log_file.write_text(
        "Starting ComfyUI\nUsing token hf_super_secret_value_123 and Bearer rpa_abc123\nReady\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(worker, "COMFY_LOG_PATH", str(log_file))

    called = []

    def fake_http(path, payload=None, timeout=30):
        called.append((path, payload))
        return b"{}"

    monkeypatch.setattr(worker, "_http", fake_http)
    monkeypatch.setattr(worker, "system_telemetry", lambda: {"vram_free_mb": 48000})

    async def _run():
        async with TestClient(TestServer(pod_server.create_app())) as client:
            r_free = await client.post("/free", json={"unload_models": True, "free_memory": True})
            assert r_free.status == 200
            d_free = await r_free.json()
            assert d_free["freed"] is True
            assert d_free["system"]["vram_free_mb"] == 48000
            assert called[0][0] == "/free"

            r_logs = await client.get("/logs?tail=10")
            assert r_logs.status == 200
            d_logs = await r_logs.json()
            joined = "\n".join(d_logs["lines"])
            assert "hf_super_secret_value_123" not in joined
            assert "rpa_abc123" not in joined
            assert "***REDACTED***" in joined

    asyncio.run(_run())


def test_maintenance_update_models_respects_volume_read_only(tmp_path, monkeypatch):
    monkeypatch.setattr(pod_server, "POD_API_KEY", "")
    pod_server._MAINTENANCE_STATE["status"] = "idle"

    async def _run():
        monkeypatch.setattr(worker, "VOLUME_READ_ONLY", True)
        async with TestClient(TestServer(pod_server.create_app())) as client:
            r_ro = await client.post("/maintenance/update-models", json={"missing_only": True})
            assert r_ro.status == 409

        monkeypatch.setattr(worker, "VOLUME_READ_ONLY", False)
        monkeypatch.setenv("UPDATE_MODELS_LOG", str(tmp_path / "update.log"))

        async def fake_run(cmd, log_path):
            pod_server._MAINTENANCE_STATE["status"] = "completed"
            pod_server._MAINTENANCE_STATE["returncode"] = 0

        monkeypatch.setattr(pod_server, "_run_update_models", fake_run)

        async with TestClient(TestServer(pod_server.create_app())) as client:
            r_ok = await client.post("/maintenance/update-models", json={"missing_only": True, "dry_run": True})
            assert r_ok.status == 200
            d_ok = await r_ok.json()
            assert d_ok["started"] is True

            r_st = await client.get("/maintenance/status")
            assert r_st.status == 200
            d_st = await r_st.json()
            assert d_st["status"] in ("running", "completed")

    asyncio.run(_run())
