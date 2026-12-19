import asyncio
import sys
import time
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pod_server  # noqa: E402


@pytest.fixture
def clean_pod_server(monkeypatch):
    pod_server._JOBS.clear()
    monkeypatch.setattr(pod_server, "POD_API_KEY", "")
    yield
    pod_server._JOBS.clear()


def test_cancel_in_progress_calls_interrupt_comfy(clean_pod_server, monkeypatch):
    calls = []

    def fake_interrupt():
        calls.append(1)
        return True

    monkeypatch.setattr(pod_server.worker, "interrupt_comfy", fake_interrupt)

    async def _run():
        rec = {
            "id": "job-prog",
            "status": "IN_PROGRESS",
            "created_at": time.time() - 2,
            "started_at": time.time() - 1,
            "completed_at": None,
            "completed_iso": None,
            "output": None,
            "error": None,
            "task": None,
            "runner_task": None,
            "done": asyncio.Event(),
            "job": {"id": "job-prog", "input": {}},
        }
        pod_server._JOBS["job-prog"] = rec

        async with TestClient(TestServer(pod_server.create_app())) as client:
            resp = await client.post("/cancel/job-prog")
            assert resp.status == 200
            data = await resp.json()
            assert data["status"] == "CANCELLED"
            assert data["gpu_interrupted"] is True
            assert len(calls) == 1
            assert rec["done"].is_set()

    asyncio.run(_run())


def test_cancel_in_queue_skips_interrupt_comfy(clean_pod_server, monkeypatch):
    calls = []

    def fake_interrupt():
        calls.append(1)
        return True

    monkeypatch.setattr(pod_server.worker, "interrupt_comfy", fake_interrupt)

    async def _run():
        rec = {
            "id": "job-queued",
            "status": "IN_QUEUE",
            "created_at": time.time() - 1,
            "started_at": None,
            "completed_at": None,
            "completed_iso": None,
            "output": None,
            "error": None,
            "task": None,
            "runner_task": None,
            "done": asyncio.Event(),
            "job": {"id": "job-queued", "input": {}},
        }
        pod_server._JOBS["job-queued"] = rec

        async with TestClient(TestServer(pod_server.create_app())) as client:
            resp = await client.post("/cancel/job-queued")
            assert resp.status == 200
            data = await resp.json()
            assert data["status"] == "CANCELLED"
            assert data["gpu_interrupted"] is False
            assert calls == []
            assert rec["done"].is_set()

    asyncio.run(_run())


def test_cancel_in_progress_handles_interrupt_failure(clean_pod_server, monkeypatch):
    def failing_interrupt():
        raise RuntimeError("comfy unreachable")

    monkeypatch.setattr(pod_server.worker, "interrupt_comfy", failing_interrupt)

    async def _run():
        rec = {
            "id": "job-fail-int",
            "status": "IN_PROGRESS",
            "created_at": time.time() - 2,
            "started_at": time.time() - 1,
            "completed_at": None,
            "completed_iso": None,
            "output": None,
            "error": None,
            "task": None,
            "runner_task": None,
            "done": asyncio.Event(),
            "job": {"id": "job-fail-int", "input": {}},
        }
        pod_server._JOBS["job-fail-int"] = rec

        async with TestClient(TestServer(pod_server.create_app())) as client:
            resp = await client.post("/cancel/job-fail-int")
            assert resp.status == 200
            data = await resp.json()
            assert data["status"] == "CANCELLED"
            assert data["gpu_interrupted"] is False
            assert rec["done"].is_set()

    asyncio.run(_run())
