"""RunPod API v2-compatible HTTP server for Pod mode (V2-only worker).

Exposes /run, /runsync, /status/{id}, /cancel/{id}, /health, /object_info,
and /files/{job_id}/{filename} for IVIAI Studio.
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
POD_API_KEY = (os.environ.get("POD_API_KEY") or "").strip()
POD_PUBLIC_URL = os.environ.get("POD_PUBLIC_URL", "").strip().rstrip("/")
POD_MAX_BODY_MB = int(os.environ.get("POD_MAX_BODY_MB", "256"))
POD_FILES_DIR = Path(os.environ.get("POD_FILES_DIR") or "/tmp/pod_outputs")
POD_FILES_TTL_S = int(os.environ.get("POD_FILES_TTL_S", "86400"))
MAX_JOB_HISTORY = int(os.environ.get("POD_MAX_JOB_HISTORY", "500"))
TERMINAL_STATES = {"COMPLETED", "FAILED", "CANCELLED", "TIMED_OUT"}
_BYPASS_QUEUE_ACTIONS = {"health", "object_info"}

_FILE_SIGN_KEY = (POD_API_KEY or secrets.token_hex(32)).encode()
_STARTED_AT = time.monotonic()

_JOBS: dict[str, dict[str, Any]] = {}
_QUEUE: asyncio.Queue[str] | None = None


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _sign_file(job_id: str, filename: str) -> str:
    msg = f"{job_id}/{filename}".encode()
    return hmac.new(_FILE_SIGN_KEY, msg, hashlib.sha256).hexdigest()[:32]


def _is_loopback_host(host_or_url: str) -> bool:
    raw = (host_or_url or "").strip()
    if not raw:
        return False
    parsed = urllib.parse.urlparse(raw if "://" in raw else f"http://{raw}")
    host = (parsed.hostname or "").strip().lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _resolve_public_url(request: web.Request) -> str:
    proto = request.headers.get("X-Forwarded-Proto", request.scheme or "http").split(",")[0].strip()
    req_host = request.headers.get("X-Forwarded-Host", request.host).split(",")[0].strip()
    if POD_PUBLIC_URL and POD_PUBLIC_URL.lower() != "auto":
        # When running behind a local SSH tunnel, prefer the request's loopback port so
        # reconnections on a new forwarded port never emit stale file download URLs.
        if _is_loopback_host(POD_PUBLIC_URL) and _is_loopback_host(req_host):
            return f"{proto}://{req_host}"
        return POD_PUBLIC_URL
    pod_id = os.environ.get("RUNPOD_POD_ID", "").strip()
    if pod_id:
        return f"https://{pod_id}-{POD_PORT}.proxy.runpod.net"
    return f"{proto}://{req_host}" if req_host else ""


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


def _format_status(rec: dict[str, Any], *, lite: bool = False, include_output: bool = True) -> dict[str, Any]:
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
    if rec.get("progress") is not None:
        prog = rec["progress"]
        if lite and isinstance(prog, dict) and isinstance(prog.get("preview"), dict) and "b64" in prog["preview"]:
            prog = dict(prog)
            prev = dict(prog["preview"])
            prev["b64"] = None
            prog["preview"] = prev
        payload["progress"] = prog
    if rec.get("completed_iso"):
        payload["completedTime"] = rec["completed_iso"]
    if include_output and rec.get("output") is not None:
        payload["output"] = rec["output"]
    if rec.get("error"):
        payload["error"] = rec["error"]
    return payload


def _cleanup_pod_previews(job_id: str) -> None:
    try:
        job_dir = POD_FILES_DIR / job_id
        if job_dir.is_dir():
            for p in job_dir.glob("preview_*"):
                p.unlink(missing_ok=True)
    except Exception:
        pass


def _notify_subscribers(rec: dict[str, Any], event_type: str, data: Any) -> None:
    subs = list(rec.get("subscribers") or ())
    for q in subs:
        try:
            q.put_nowait((event_type, data))
        except Exception:
            pass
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
        if rec["status"] == "CANCELLED":
            return
        rec["status"] = "TIMED_OUT"
        rec["error"] = str(exc)
    except Exception as exc:
        if rec["status"] == "CANCELLED":
            return
        rec["status"] = "FAILED"
        rec["error"] = str(exc)
    finally:
        rec["task"] = None
        rec["completed_at"] = time.time()
        rec["completed_iso"] = _now_iso()
        _notify_subscribers(rec, "done", _format_status(rec, lite=True, include_output=False))
        _cleanup_pod_previews(rec["id"])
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
    rec: dict[str, Any] = {
        "id": job_id,
        "status": "IN_QUEUE",
        "created_at": time.time(),
        "started_at": None,
        "completed_at": None,
        "completed_iso": None,
        "output": None,
        "error": None,
        "progress": None,
        "subscribers": set(),
        "task": None,
        "runner_task": None,
        "done": asyncio.Event(),
        "job": _build_job_payload(job_id, body, public_url),
    }

    def _on_progress(payload: dict[str, Any]) -> None:
        rec["progress"] = payload
        _notify_subscribers(rec, "progress", payload)

    rec["job"]["_pod_progress_fn"] = _on_progress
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
    lite = request.query.get("lite", "").strip().lower() in ("1", "true", "yes")
    return web.json_response(_format_status(rec, lite=lite))


async def handle_cancel(request: web.Request) -> web.Response:
    job_id = request.match_info["job_id"]
    rec = _JOBS.get(job_id)
    if rec is None:
        return web.json_response({"error": f"Job {job_id} not found"}, status=404)

    prev_status = rec["status"]
    gpu_interrupted = False
    if prev_status not in TERMINAL_STATES:
        rec["status"] = "CANCELLED"
        rec["error"] = "Job cancelled"
        rec["completed_at"] = time.time()
        rec["completed_iso"] = _now_iso()
        if prev_status == "IN_PROGRESS":
            try:
                gpu_interrupted = bool(await asyncio.to_thread(worker.interrupt_comfy))
            except Exception:
                gpu_interrupted = False
        runner = rec.get("runner_task") or rec.get("task")
        if runner and not runner.done():
            runner.cancel()
        _notify_subscribers(rec, "done", _format_status(rec, lite=True, include_output=False))
        _cleanup_pod_previews(job_id)
        rec["done"].set()

    return web.json_response({**_format_status(rec), "gpu_interrupted": gpu_interrupted})


async def handle_events(request: web.Request) -> web.StreamResponse:
    import json as _json
    job_id = request.match_info["job_id"]
    rec = _JOBS.get(job_id)
    if rec is None:
        return web.json_response({"error": f"Job {job_id} not found"}, status=404)

    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )
    await resp.prepare(request)

    q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    rec["subscribers"].add(q)
    try:
        if rec.get("progress") is not None:
            await resp.write(f"event: progress\ndata: {_json.dumps(rec['progress'])}\n\n".encode())
        if rec["status"] in TERMINAL_STATES:
            await resp.write(f"event: done\ndata: {_json.dumps(_format_status(rec, lite=True, include_output=False))}\n\n".encode())
            return resp

        while True:
            try:
                ev_type, data = await asyncio.wait_for(q.get(), timeout=15.0)
                await resp.write(f"event: {ev_type}\ndata: {_json.dumps(data)}\n\n".encode())
                if ev_type == "done":
                    break
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
                if rec["status"] in TERMINAL_STATES:
                    await resp.write(f"event: done\ndata: {_json.dumps(_format_status(rec, lite=True, include_output=False))}\n\n".encode())
                    break
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        rec["subscribers"].discard(q)
    return resp


_MAINTENANCE_STATE: dict[str, Any] = {
    "status": "idle",
    "pid": None,
    "returncode": None,
    "started_at": None,
    "finished_at": None,
    "log_path": "/tmp/update-models.log",
    "error": None,
}
_MAINTENANCE_PROC: asyncio.subprocess.Process | None = None


async def handle_free(request: web.Request) -> web.Response:
    try:
        body = await _parse_json_body(request)
    except Exception:
        body = {}
    unload = bool(body.get("unload_models", True))
    free_mem = bool(body.get("free_memory", True))
    try:
        res = await asyncio.to_thread(worker.free_comfy_vram, unload, free_mem)
        return web.json_response(res)
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=503)


async def handle_logs(request: web.Request) -> web.Response:
    try:
        tail = int(request.query.get("tail", "200"))
    except ValueError:
        tail = 200
    lines = await asyncio.to_thread(worker.read_log_tail, tail)
    return web.json_response({"lines": lines, "prep": worker._read_prep_status()})


async def handle_logs_stream(request: web.Request) -> web.StreamResponse:
    import json as _json
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )
    await resp.prepare(request)
    log_path = Path(worker.COMFY_LOG_PATH)
    offset = log_path.stat().st_size if log_path.is_file() else 0
    try:
        last_ping = time.time()
        while True:
            if log_path.is_file():
                size = log_path.stat().st_size
                if size < offset:
                    offset = 0
                if size > offset:
                    with log_path.open("r", encoding="utf-8", errors="replace") as f:
                        f.seek(offset)
                        chunk = f.read()
                        offset = f.tell()
                    for line in chunk.splitlines():
                        safe = worker.redact_secrets(line)
                        await resp.write(f"event: log\ndata: {_json.dumps({'line': safe})}\n\n".encode())
            if time.time() - last_ping >= 15.0:
                await resp.write(b": ping\n\n")
                last_ping = time.time()
            await asyncio.sleep(0.5)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    return resp


async def _run_update_models(cmd: list[str], log_path: Path) -> None:
    global _MAINTENANCE_PROC
    try:
        with log_path.open("wb") as log_f:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=log_f,
                stderr=asyncio.subprocess.STDOUT,
            )
            _MAINTENANCE_PROC = proc
            _MAINTENANCE_STATE["pid"] = proc.pid
            rc = await proc.wait()
            _MAINTENANCE_STATE["returncode"] = rc
            _MAINTENANCE_STATE["status"] = "completed" if rc == 0 else "failed"
            if rc == 0:
                worker._OBJECT_INFO_CACHE = None
            else:
                _MAINTENANCE_STATE["error"] = f"exit code {rc}"
    except Exception as exc:
        _MAINTENANCE_STATE["status"] = "failed"
        _MAINTENANCE_STATE["error"] = str(exc)
    finally:
        _MAINTENANCE_STATE["finished_at"] = time.time()
        _MAINTENANCE_PROC = None


def _resolve_update_models_script() -> str:
    explicit = (os.environ.get("UPDATE_MODELS_SCRIPT") or "").strip()
    if explicit:
        return explicit
    baked = "/opt/serverless/update-models.sh"
    if os.path.isfile(baked):
        return baked
    return str(Path(__file__).resolve().parent / "update-models.sh")


def _validate_include_files(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",")]
    elif isinstance(raw, list):
        items = []
        for x in raw:
            if not isinstance(x, str):
                raise ValueError("include_files entries must be strings")
            items.append(x.strip())
    else:
        raise ValueError("include_files must be a list of strings or comma-separated string")

    clean: list[str] = []
    for entry in items:
        if not entry:
            continue
        if any(ord(ch) < 32 for ch in entry) or "\x00" in entry:
            raise ValueError(f"Invalid control character in include_files entry: {entry!r}")
        norm = entry.replace("\\", "/")
        if norm.startswith("/") or ".." in norm.split("/") or "/" not in norm:
            raise ValueError(f"Invalid include_files entry (expected '<subdir>/<filename>'): {entry!r}")
        clean.append(norm)
    return clean


async def handle_maintenance_update_models(request: web.Request) -> web.Response:
    if worker.VOLUME_READ_ONLY:
        return web.json_response(
            {"error": "Volume is mounted read-only (VOLUME_READ_ONLY=true). Use a CPU Maintenance Pod."},
            status=409,
        )
    if _MAINTENANCE_STATE["status"] == "running":
        return web.json_response({"error": "Model update already in progress"}, status=409)

    try:
        body = await _parse_json_body(request)
    except Exception:
        body = {}

    try:
        include_files = _validate_include_files(body.get("include_files"))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    script = _resolve_update_models_script()
    cmd = [script]
    if body.get("profiles"):
        cmd.extend(["--profiles", str(body["profiles"])])
    if include_files:
        cmd.extend(["--include-files", ",".join(include_files)])
    skip_trt = body.get("skip_trt")
    if skip_trt is True or (isinstance(skip_trt, str) and skip_trt.strip().lower() in ("1", "true", "yes")):
        cmd.append("--skip-trt")
    elif isinstance(skip_trt, str) and skip_trt.strip().lower() == "auto":
        cmd.append("--skip-trt-auto")
    if body.get("missing_only"):
        cmd.append("--missing-only")
    if body.get("dry_run"):
        cmd.append("--dry-run")
    if body.get("prune_models"):
        cmd.append("--prune-models")
    if body.get("clean_cache"):
        cmd.append("--clean-cache")

    log_path = Path(os.environ.get("UPDATE_MODELS_LOG", "/tmp/update-models.log"))
    _MAINTENANCE_STATE.update({
        "status": "running",
        "pid": None,
        "returncode": None,
        "started_at": time.time(),
        "finished_at": None,
        "log_path": str(log_path),
        "error": None,
    })
    asyncio.create_task(_run_update_models(cmd, log_path))
    return web.json_response({"started": True, "state": dict(_MAINTENANCE_STATE)})


async def handle_maintenance_status(request: web.Request) -> web.Response:
    return web.json_response(dict(_MAINTENANCE_STATE))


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
    sys_info = payload.get("system") if isinstance(payload.get("system"), dict) else {}
    payload.update({
        "mode": "pod",
        "provider": payload.get("provider") or worker._detect_provider(),
        "uptime_s": round(max(0.0, time.monotonic() - _STARTED_AT), 1),
        "disk_free_gb": sys_info.get("disk_vol_free_gb"),
        "disk_total_gb": sys_info.get("disk_vol_total_gb"),
        "gpu_name": sys_info.get("gpu_name"),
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
    app.router.add_get("/events/{job_id}", handle_events)
    app.router.add_post("/cancel/{job_id}", handle_cancel)
    app.router.add_post("/free", handle_free)
    app.router.add_get("/logs", handle_logs)
    app.router.add_get("/logs/stream", handle_logs_stream)
    app.router.add_post("/maintenance/update-models", handle_maintenance_update_models)
    app.router.add_get("/maintenance/status", handle_maintenance_status)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/object_info", handle_object_info)
    app.router.add_get("/object_info/{node_class}", handle_object_info)
    app.router.add_get("/files/{job_id}/{filename}", handle_file)
    return app


def main() -> None:
    if not POD_API_KEY:
        print(
            "[pod_server] WARNING: POD_API_KEY is empty — "
            "API endpoints are unauthenticated! Set POD_API_KEY in Pod env vars.",
            flush=True,
        )
    elif POD_API_KEY.startswith("rpa_"):
        print(
            "[pod_server] WARNING: POD_API_KEY looks like a RunPod account API key (rpa_*) — "
            "use a dedicated per-Pod token instead.",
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
