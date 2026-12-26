import asyncio
import json
import sys
import time
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import handler as worker  # noqa: E402
import pod_server  # noqa: E402


def test_system_telemetry_reads_comfy_stats_and_disk(monkeypatch):
    worker._SYSTEM_TELEMETRY_CACHE = None

    def fake_http(path, payload=None, timeout=30):
        assert path == "/system_stats"
        return json.dumps({
            "system": {
                "comfyui_version": "0.3.10",
                "pytorch_version": "2.6.0",
                "ram_total": 64 * 1024 * 1024 * 1024,
                "ram_free": 48 * 1024 * 1024 * 1024,
            },
            "devices": [
                {
                    "name": "NVIDIA RTX PRO 6000",
                    "vram_total": 96 * 1024 * 1024 * 1024,
                    "vram_free": 80 * 1024 * 1024 * 1024,
                }
            ],
        }).encode()

    monkeypatch.setattr(worker, "_http", fake_http)
    tel = worker.system_telemetry()
    assert tel["gpu_name"] == "NVIDIA RTX PRO 6000"
    assert tel["vram_total_mb"] == 96 * 1024
    assert tel["vram_free_mb"] == 80 * 1024
    assert tel["comfyui_version"] == "0.3.10"

    hp = worker.health_payload()
    assert "system" in hp
    assert hp["system"]["gpu_name"] == "NVIDIA RTX PRO 6000"


def test_make_progress_emitter_throttles_same_stage_node():
    events = []
    job = {"_pod_progress_fn": lambda p: events.append(p)}
    emit = worker._make_progress_emitter(job)

    emit({"stage": "sampling", "node_id": "14", "step": 1})
    emit({"stage": "sampling", "node_id": "14", "step": 2})  # throttled
    emit({"stage": "sampling", "node_id": "15", "step": 1})  # new node -> immediate
    assert len(events) == 2
    assert events[0]["step"] == 1
    assert events[1]["node_id"] == "15"


def test_pod_server_sse_events_route(monkeypatch):
    pod_server._JOBS.clear()
    monkeypatch.setattr(pod_server, "POD_API_KEY", "")

    async def _run():
        rec = {
            "id": "job-sse",
            "status": "COMPLETED",
            "created_at": time.time() - 2,
            "started_at": time.time() - 1,
            "completed_at": time.time(),
            "completed_iso": "2026-12-19T12:00:00+00:00",
            "output": {"outputs": []},
            "error": None,
            "progress": {"stage": "sampling", "step": 10, "total_steps": 10, "progress_pct": 100},
            "subscribers": set(),
            "task": None,
            "runner_task": None,
            "done": asyncio.Event(),
            "job": {"id": "job-sse", "input": {}},
        }
        rec["done"].set()
        pod_server._JOBS["job-sse"] = rec

        async with TestClient(TestServer(pod_server.create_app())) as client:
            resp = await client.get("/events/job-sse")
            assert resp.status == 200
            assert "text/event-stream" in resp.headers.get("Content-Type", "")
            text = await resp.text()
            assert "event: progress" in text
            assert "event: done" in text
            assert '"progress_pct": 100' in text

    asyncio.run(_run())


def test_pod_server_status_lite_omits_inline_preview_b64():
    import pod_server

    rec = {
        "id": "job-lite",
        "status": "IN_PROGRESS",
        "created_at": 100.0,
        "started_at": 100.0,
        "completed_at": None,
        "completed_iso": None,
        "output": None,
        "error": None,
        "progress": {
            "stage": "sampling",
            "step": 5,
            "total_steps": 10,
            "preview": {
                "seq": 3,
                "media_type": "image",
                "mime_type": "image/jpeg",
                "b64": "AAAA" * 1000,
                "url": None,
            },
        },
    }
    full = pod_server._format_status(rec, lite=False)
    lite = pod_server._format_status(rec, lite=True)
    assert full["progress"]["preview"]["b64"] == "AAAA" * 1000
    assert lite["progress"]["preview"]["b64"] is None
    assert lite["progress"]["preview"]["seq"] == 3
    # Original rec must remain unmutated
    assert rec["progress"]["preview"]["b64"] == "AAAA" * 1000

    rec_done = {**rec, "status": "COMPLETED", "completed_at": 110.0, "output": {"outputs": [{"filename": "v.mp4", "b64": "BBBB" * 1000}]}}
    sse_done = pod_server._format_status(rec_done, lite=True, include_output=False)
    assert "output" not in sse_done
    assert "output" in pod_server._format_status(rec_done, lite=True, include_output=True)


def test_pod_emit_file_offloads_videos_over_512kb_to_pod_url(tmp_path):
    job = {
        "id": "job-pod-vid",
        "_pod_files_dir": str(tmp_path),
        "_pod_public_url": "https://pod-8000.proxy.runpod.net",
        "_pod_sign_fn": lambda jid, fname: f"tok_{jid}_{fname}",
    }
    # 1 MB video (over 512 KB POD_INLINE_MAX, under 10 MB Serverless INLINE_MAX)
    vid_bytes = b"\x00\x00\x00\x18ftypmp42" + b"v" * (1024 * 1024)
    emitted = worker._emit_file("clip.mp4", vid_bytes, job, [0])
    assert "url" in emitted and "b64" not in emitted
    assert emitted["url"].startswith("https://pod-8000.proxy.runpod.net/files/job-pod-vid/clip.mp4?token=")
    assert (tmp_path / "job-pod-vid" / "clip.mp4").read_bytes() == vid_bytes
