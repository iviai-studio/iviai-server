"""RunPod API v2-compatible HTTP server for Pod mode (V2-only worker).

Exposes /run, /runsync, /status/{id}, /cancel/{id}, /health, /object_info,
and /files/{job_id}/{filename} for ForgeHub.
"""

import asyncio
import datetime as dt
import hashlib
import hmac
import os
import secrets
import shutil
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from aiohttp import web

import handler as worker

POD_HOST = os.environ.get("POD_API_HOST", "0.0.0.0")
POD_PORT = int(os.environ.get("POD_API_PORT", "8000"))
POD_API_KEY = (os.environ.get("POD_API_KEY") or os.environ.get("RUNPOD_API_KEY") or "").strip()
POD_PUBLIC_URL = os.environ.get("POD_PUBLIC_URL", "").strip().rstrip("/")
POD_MAX_BODY_MB = int(os.environ.get("POD_MAX_BODY_MB", "256"))
POD_FILES_DIR = Path(os.environ.get("POD_FILES_DIR") or (Path(worker.VOL_ROOT) / "pod_outputs"))
POD_FILES_TTL_S = int(os.environ.get("POD_FILES_TTL_S", "86400"))
MAX_JOB_HISTORY = int(os.environ.get("POD_MAX_JOB_HISTORY", "500"))
TERMINAL_STATES = {"COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"}
_BYPASS_QUEUE_ACTIONS = {"health", "object_info"}

_FILE_SIGN_KEY = (POD_API_KEY or secrets.token_hex(32)).encode()

_JOBS: dict[str, dict[str, Any]] = {}
_QUEUE: asyncio.Queue[str] | None = None


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _sign_file(job_id: str, filename: str) -> str:
    msg = f"{job_id}/{filename}".encode()
    return hmac.new(_FILE_SIGN_KEY, msg, hashlib.sha256).hexdigest()[:32]


def _resolve_public_url(request: web.Request) -> str:
    if POD_PUBLIC_URL:
        return POD_PUBLIC_URL
    pod_id = os.environ.get("RUNPOD_POD_ID", "").strip()
    if pod_id:
        return f"https://{pod_id}-{POD_PORT}.proxy.runpod.net"
    proto = request.headers.get("X-Forwarded-Proto", request.scheme or "http").split(",")[0].strip()
    host = request.headers.get("X-Forwarded-Host", request.host).split(",")[0].strip()
    return f"{proto}://{host}" if host else ""


def _prune_jobs() -> None:
    if len(_JOBS) <= MAX_JOB_HISTORY:
        return
    finished = [
        (jid, rec["created_at"])
        for jid, rec in _JOBS.items()
        if rec["status"] in TERMINAL_STATES
    ]
    finished.sort(key=lambda x: x[1])
    to_drop = len(_JOBS) - MAX_JOB_HISTORY
    for jid, _ in finished[:to_drop]:
        _JOBS.pop(jid, None)


def _prune_pod_files() -> None:
    cutoff = time.time() - POD_FILES_TTL_S
    try:
        if not POD_FILES_DIR.is_dir():
            return
        for d in POD_FILES_DIR.iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


def _format_status(rec: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    created = rec["created_at"]
    started = rec["started_at"]
    completed = rec["completed_at"]

    if started is None:
        delay_ms = int((now - created) * 1000)
        exec_ms = 0
    elif completed is None:
        delay_ms = int((started - created) * 1000)
        exec_ms = int((now - started) * 1000)
    else:
        delay_ms = int((started - created) * 1000)
        exec_ms = int((completed - started) * 1000)

    payload: dict[str, Any] = {
        "id": rec["id"],
        "status": rec["status"],
        "delayTime": max(0, delay_ms),
        "executionTime": max(0, exec_ms),
    }
    if rec.get("completed_iso"):
        payload["completedTime"] = rec["completed_iso"]
    if rec.get("output") is not None:
        payload["output"] = rec["output"]
    if rec.get("error"):
        payload["error"] = rec["error"]
    return payload


def _build_job_payload(job_id: str, body: dict[str, Any], public_url: str) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": job_id,
        "input": body.get("input") or {},
    }
    if isinstance(body.get("s3Config"), dict):
        job["s3Config"] = body["s3Config"]
    if public_url:
        job["_pod_files_dir"] = str(POD_FILES_DIR)
        job["_pod_public_url"] = public_url
        job["_pod_sign_fn"] = _sign_file
    return job


async def _execute_job(rec: dict[str, Any]) -> None:
    if rec["status"] == "CANCELLED":
        rec["done"].set()
        return

    rec["status"] = "IN_PROGRESS"
    rec["started_at"] = time.time()
    _prune_pod_files()

    task = asyncio.current_task()
    rec["task"] = task
    try:
        result = await worker.handler(rec["job"])
        if rec["status"] == "CANCELLED":
            return
        rec["output"] = result
        rec["status"] = "COMPLETED"
    except asyncio.CancelledError:
        rec["status"] = "CANCELLED"
        rec["error"] = "Job cancelled"
    except TimeoutError as exc:
        rec["status"] = "TIMED_OUT"
        rec["error"] = str(exc)
    except Exception as exc:
        rec["status"] = "FAILED"
        rec["error"] = str(exc)
    finally:
        rec["task"] = None
        rec["completed_at"] = time.time()
        rec["completed_iso"] = _now_iso()
        rec["done"].set()
        _prune_jobs()


async def _worker_loop() -> None:
    assert _QUEUE is not None
    while True:
        job_id = await _QUEUE.get()
        rec = _JOBS.get(job_id)
        try:
            if rec is None or rec["status"] == "CANCELLED":
                if rec is not None:
                    rec["done"].set()
                continue
            task = asyncio.create_task(_execute_job(rec))
            rec["runner_task"] = task
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[pod_server] worker loop error for {job_id}: {exc}", flush=True)
        finally:
            if rec is not None:
                rec["runner_task"] = None
            _QUEUE.task_done()


def _create_job(body: dict[str, Any], public_url: str) -> dict[str, Any]:
    job_id = uuid.uuid4().hex
    rec = {
        "id": job_id,
        "status": "IN_QUEUE",
        "created_at": time.time(),
        "started_at": None,
        "completed_at": None,
        "completed_iso": None,
        "output": None,
        "error": None,
        "task": None,
        "runner_task": None,
        "done": asyncio.Event(),
        "job": _build_job_payload(job_id, body, public_url),
    }
    _JOBS[job_id] = rec
    return rec


def _check_auth(request: web.Request) -> bool:
    if not POD_API_KEY:
        return True
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        return hmac.compare_digest(token, POD_API_KEY)
    return False


@web.middleware
async def _cors_and_auth_middleware(request: web.Request, handler):
    cors_headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type",
    }
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=cors_headers)

    public_paths = (request.path == "/health" or request.path.startswith("/files/"))
    if not public_paths and not _check_auth(request):
        return web.json_response(
            {"error": "Unauthorized — provide Authorization: Bearer <POD_API_KEY>"},
            status=401,
            headers=cors_headers,
        )

    resp = await handler(request)
    resp.headers.update(cors_headers)
    return resp


async def _parse_json_body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception as exc:
        raise web.HTTPBadRequest(text=f"Invalid JSON body: {exc}")
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")
    return data


async def handle_run(request: web.Request) -> web.Response:
    body = await _parse_json_body(request)
    public_url = _resolve_public_url(request)
    rec = _create_job(body, public_url)

    action = (rec["job"].get("input") or {}).get("action")
    if action in _BYPASS_QUEUE_ACTIONS:
        asyncio.create_task(_execute_job(rec))
    else:
        assert _QUEUE is not None
        await _QUEUE.put(rec["id"])

    return web.json_response({"id": rec["id"], "status": rec["status"]})


async def handle_runsync(request: web.Request) -> web.Response:
    body = await _parse_json_body(request)
    public_url = _resolve_public_url(request)
    rec = _create_job(body, public_url)

    action = (rec["job"].get("input") or {}).get("action")
    if action in _BYPASS_QUEUE_ACTIONS:
        await _execute_job(rec)
    else:
        assert _QUEUE is not None
        await _QUEUE.put(rec["id"])
        wait_s = min(int(request.query.get("wait", worker.JOB_TIMEOUT_S)), worker.JOB_TIMEOUT_S)
        try:
            await asyncio.wait_for(rec["done"].wait(), timeout=wait_s)
        except asyncio.TimeoutError:
            pass

    return web.json_response(_format_status(rec))


async def handle_status(request: web.Request) -> web.Response:
    job_id = request.match_info["job_id"]
    rec = _JOBS.get(job_id)
    if rec is None:
        return web.json_response({"error": f"Job {job_id} not found"}, status=404)
    return web.json_response(_format_status(rec))


async def handle_cancel(request: web.Request) -> web.Response:
    job_id = request.match_info["job_id"]
    rec = _JOBS.get(job_id)
    if rec is None:
        return web.json_response({"error": f"Job {job_id} not found"}, status=404)

    if rec["status"] not in TERMINAL_STATES:
        rec["status"] = "CANCELLED"
        rec["error"] = "Job cancelled"
        rec["completed_at"] = time.time()
        rec["completed_iso"] = _now_iso()
        runner = rec.get("runner_task") or rec.get("task")
        if runner and not runner.done():
            runner.cancel()
        rec["done"].set()

    return web.json_response(_format_status(rec))


async def handle_health(request: web.Request) -> web.Response:
    counts = {"inQueue": 0, "inProgress": 0, "completed": 0, "failed": 0}
    for rec in _JOBS.values():
        st = rec["status"]
        if st == "IN_QUEUE":
            counts["inQueue"] += 1
        elif st == "IN_PROGRESS":
            counts["inProgress"] += 1
        elif st == "COMPLETED":
            counts["completed"] += 1
        elif st in ("FAILED", "TIMED_OUT"):
            counts["failed"] += 1

    payload = worker.health_payload()
    payload.update({
        "mode": "pod",
        "auth_required": bool(POD_API_KEY),
        "jobs": counts,
        "workers": {"idle": 0 if counts["inProgress"] else 1, "running": counts["inProgress"]},
    })
    return web.json_response(payload)


async def handle_object_info(request: web.Request) -> web.Response:
    node_class = request.match_info.get("node_class")
    try:
        info = await worker.get_object_info(node_class)
        return web.json_response(info)
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=503)


async def handle_file(request: web.Request) -> web.StreamResponse:
    job_id = request.match_info["job_id"]
    filename = urllib.parse.unquote(request.match_info["filename"])
    token = request.query.get("token", "")
    expected = _sign_file(job_id, filename)
    if not token or not hmac.compare_digest(token, expected):
        return web.json_response({"error": "Invalid or missing file token"}, status=403)

    base = POD_FILES_DIR.resolve()
    target = (base / job_id / filename).resolve()
    if not str(target).startswith(str(base) + os.sep) or not target.is_file():
        return web.json_response({"error": "File not found"}, status=404)

    return web.FileResponse(path=target)


async def _on_startup(app: web.Application) -> None:
    global _QUEUE
    _QUEUE = asyncio.Queue()
    app["worker_task"] = asyncio.create_task(_worker_loop())


async def _on_cleanup(app: web.Application) -> None:
    task = app.get("worker_task")
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def create_app() -> web.Application:
    app = web.Application(
        middlewares=[_cors_and_auth_middleware],
        client_max_size=POD_MAX_BODY_MB * 1024 * 1024,
    )
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    app.router.add_post("/run", handle_run)
    app.router.add_post("/runsync", handle_runsync)
    app.router.add_get("/status/{job_id}", handle_status)
    app.router.add_post("/cancel/{job_id}", handle_cancel)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/object_info", handle_object_info)
    app.router.add_get("/object_info/{node_class}", handle_object_info)
    app.router.add_get("/files/{job_id}/{filename}", handle_file)
    return app


def main() -> None:
    if not POD_API_KEY:
        print(
            "[pod_server] WARNING: POD_API_KEY / RUNPOD_API_KEY is empty — "
            "API endpoints are unauthenticated! Set POD_API_KEY in Pod env vars.",
            flush=True,
        )
    print(
        f"[pod_server] starting RunPod-compatible V2 API on {POD_HOST}:{POD_PORT} "
        f"(vol={worker.VOL_ROOT}, comfy={worker.COMFY_LISTEN}:{worker.COMFY_PORT})",
        flush=True,
    )
    threading.Thread(target=worker._boot_in_bg, daemon=True).start()
    web.run_app(create_app(), host=POD_HOST, port=POD_PORT, access_log=None)


if __name__ == "__main__":
    main()
