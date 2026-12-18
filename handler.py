"""RunPod dual-mode (Serverless + Pod) V2-only ComfyUI worker for ForgeHub.

Accepts strictly V2 jobs carrying a pre-resolved ComfyUI API-format
``prompt_graph`` plus optional input media (``images``, ``video``, ``audio``)
and explicit ``media_targets`` mappings. Legacy V1 ``workflow`` templates and
model-specific patching heuristics are intentionally unsupported.
"""

import asyncio
import base64
import copy
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

API_VERSION = 2
CAPABILITIES = ("v2_only", "media_targets", "object_info")

COMFY_DIR = os.environ.get("COMFYUI_DIR", "/opt/comfyui-baked")
COMFY_LOG_PATH = os.environ.get("COMFY_LOG_PATH", "/tmp/comfy.log")
VOLUME_READ_ONLY = os.environ.get("VOLUME_READ_ONLY", "true").strip().lower() in ("1", "true", "yes", "on")
COMFY_LISTEN = os.environ.get("COMFYUI_LISTEN", "127.0.0.1")
COMFY_PORT = os.environ.get("COMFYUI_PORT", "8188")
COMFY_URL = f"http://127.0.0.1:{COMFY_PORT}"
VOL_ROOT = os.environ.get("VOL_ROOT") or ("/runpod-volume" if os.path.isdir("/runpod-volume") else "/workspace")
JOB_TIMEOUT_S = int(os.environ.get("JOB_TIMEOUT_S", "1800"))
MODEL_PROFILES = os.environ.get("MODEL_PROFILES", "core,mmh3")

# Output delivery: base64 inline under these limits, S3/Pod offload above them.
INLINE_MAX = int(os.environ.get("OUTPUT_INLINE_MAX_MB", "10")) * 1024 * 1024
INLINE_BUDGET = int(os.environ.get("OUTPUT_INLINE_BUDGET_MB", "15")) * 1024 * 1024
S3_PREFIX = os.environ.get("S3_OUTPUT_PREFIX", "outputs")

PREP_DONE = os.environ.get("PREP_DONE", "/tmp/comfy-prep.done")
PREP_STATUS = os.environ.get("PREP_STATUS", "/tmp/comfy-prep.status.json")
PREP_TIMEOUT_S = int(os.environ.get("COMFY_PREP_TIMEOUT_S", "900"))

_BOOT_DONE = threading.Event()
_BOOT_ERR: Exception | None = None
_OBJECT_INFO_CACHE: dict[str, Any] | None = None


PROFILE_ALIASES: dict[str, tuple[str, ...]] = {
    "qwen-all": ("qwen21", "krea2", "pimpmypony"),
}


def active_profiles(profiles_str: str | None = None) -> list[str]:
    """Return expanded, deduplicated model profile names from MODEL_PROFILES."""
    raw = MODEL_PROFILES if profiles_str is None else profiles_str
    result: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        name = part.strip()
        if not name:
            continue
        for expanded in PROFILE_ALIASES.get(name, (name,)):
            if expanded not in seen:
                seen.add(expanded)
                result.append(expanded)
    return result


def _http(path: str, payload: dict[str, Any] | None = None, timeout: int = 30) -> bytes:
    url = COMFY_URL + path
    try:
        if payload is None:
            return urllib.request.urlopen(url, timeout=timeout).read()
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        return urllib.request.urlopen(req, timeout=timeout).read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")[:2000]
        raise RuntimeError(f"ComfyUI {path} -> HTTP {exc.code}: {body}") from exc


def _boot_comfy():
    try:
        _http("/system_stats", timeout=3)
        print(f"[handler] ComfyUI already running at {COMFY_URL}", flush=True)
        return None
    except Exception:
        pass
    cmd = [
        "python3", "main.py",
        "--listen", COMFY_LISTEN, "--port", str(COMFY_PORT),
        "--disable-auto-launch",
        "--enable-triton-backend",
    ] + os.environ.get("COMFYUI_EXTRA_ARGS", "").split()
    comfy_log = open(COMFY_LOG_PATH, "ab", buffering=0)
    proc = subprocess.Popen(cmd, cwd=COMFY_DIR, stdout=comfy_log, stderr=subprocess.STDOUT)
    deadline = time.time() + 600
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("ComfyUI exited during boot")
        try:
            _http("/system_stats", timeout=5)
            return proc
        except Exception:
            time.sleep(2)
    raise RuntimeError("ComfyUI did not become ready in 600s")


def _wait_prep() -> None:
    deadline = time.time() + PREP_TIMEOUT_S
    while not os.path.exists(PREP_DONE) and time.time() < deadline:
        time.sleep(2)
    if not os.path.exists(PREP_DONE):
        raise TimeoutError(
            f"Volume preparation (populate-volume.sh) did not finish within {PREP_TIMEOUT_S}s"
        )


def _read_prep_status() -> dict[str, Any] | None:
    try:
        if not os.path.exists(PREP_STATUS):
            return None
        with open(PREP_STATUS, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _boot_in_bg() -> None:
    global _BOOT_ERR
    try:
        _wait_prep()
        _boot_comfy()
    except Exception as exc:
        _BOOT_ERR = exc
        print(f"[handler] ComfyUI boot failed: {exc}", flush=True)
    finally:
        _BOOT_DONE.set()


async def _ensure_comfy() -> None:
    await asyncio.to_thread(_BOOT_DONE.wait)
    if _BOOT_ERR is not None:
        raise RuntimeError(f"ComfyUI failed to boot: {_BOOT_ERR} (see {COMFY_LOG_PATH})")


def _media_bytes(value: Any) -> bytes:
    if isinstance(value, str):
        value = value.strip().strip("\"“”'")
        if value.startswith("http"):
            return urllib.request.urlopen(value, timeout=120).read()
        return base64.b64decode(value.encode("ascii", "ignore"))
    return base64.b64decode(value)


def _upload(filename: str, data: bytes) -> str:
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{filename}\"\r\n"
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        COMFY_URL + "/upload/image",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    resp = json.loads(urllib.request.urlopen(req, timeout=300).read())
    return resp.get("name", filename)


def _set_loader_image(inp: dict[str, Any], name: str) -> None:
    """Point a LoadImage-family node (incl. Pixaroma/Mini state widgets) at an upload."""
    inp["image"] = name
    if "LoadImageMiniState" in inp:
        inp["LoadImageMiniState"] = name
    if "LoadImagePixState" in inp:
        try:
            state = json.loads(inp["LoadImagePixState"])
            state["orig_name"] = name
            inp["LoadImagePixState"] = json.dumps(state)
        except Exception:
            inp.pop("LoadImagePixState", None)


def _set_loader_video(ct: str, inp: dict[str, Any], name: str) -> None:
    inp["file" if ct == "LoadVideo" else "video"] = name


def _set_loader_audio(inp: dict[str, Any], name: str) -> None:
    inp["audio"] = name


def _prune_unfed_loaders(
    prompt: dict[str, Any],
    images: list[str],
    video_name: str | None,
    audio_name: str | None,
) -> None:
    """Remove unfed LoadImage/LoadVideo/LoadAudio nodes and cascade emptied consumers."""
    uploaded_images = set(images)
    dead = [
        nid for nid, n in prompt.items()
        if isinstance(n, dict)
        and "LoadImage" in n.get("class_type", "")
        and n.get("inputs", {}).get("image") not in uploaded_images
    ]
    dead += [
        nid for nid, n in prompt.items()
        if isinstance(n, dict)
        and "LoadVideo" in n.get("class_type", "")
        and n.get("inputs", {}).get("file" if n.get("class_type") == "LoadVideo" else "video") != video_name
    ]
    dead += [
        nid for nid, n in prompt.items()
        if isinstance(n, dict)
        and "LoadAudio" in n.get("class_type", "")
        and n.get("inputs", {}).get("audio") != audio_name
    ]
    while dead:
        for nid in dead:
            prompt.pop(nid, None)
        emptied = []
        for nid, n in prompt.items():
            if not isinstance(n, dict):
                continue
            inputs = n.get("inputs", {})
            for k in [k for k, v in inputs.items() if isinstance(v, list) and v and v[0] in dead]:
                del inputs[k]
            if not inputs:
                emptied.append(nid)
        dead = emptied


def _expand_date_tokens(prompt: dict[str, Any]) -> dict[str, Any]:
    """Expand %date:fmt% tokens in string widget values."""
    now = time.localtime()
    fields = {
        "d": now.tm_mday, "dd": f"{now.tm_mday:02d}",
        "M": now.tm_mon, "MM": f"{now.tm_mon:02d}",
        "h": now.tm_hour, "hh": f"{now.tm_hour:02d}",
        "H": now.tm_hour, "HH": f"{now.tm_hour:02d}",
        "m": now.tm_min, "mm": f"{now.tm_min:02d}",
        "s": now.tm_sec, "ss": f"{now.tm_sec:02d}",
        "yy": f"{now.tm_year % 100:02d}", "yyyy": now.tm_year,
    }
    for n in prompt.values():
        if not isinstance(n, dict):
            continue
        for k, v in n.get("inputs", {}).items():
            if isinstance(v, str) and "%date:" in v:
                n["inputs"][k] = re.sub(
                    r"%date:([^%]+)%",
                    lambda m: "".join(
                        str(fields.get(t, t))
                        for t in re.findall(r"dd?|MM?|hh?|HH?|mm?|ss?|yyy?y?|.", m.group(1))
                    ),
                    v,
                )
    return prompt


def _replace_media_placeholders(
    prompt: dict[str, Any],
    images: list[str],
    video_name: str | None,
    audio_name: str | None,
) -> None:
    """Replace {{media:images[i]}}, {{media:video}}, {{media:audio}} inside string inputs."""
    def _sub(match: re.Match[str]) -> str:
        token = match.group(1)
        if token == "video":
            return video_name or ""
        if token == "audio":
            return audio_name or ""
        m = re.match(r"^images\[(\d+)\]$", token)
        if m:
            idx = int(m.group(1))
            return images[idx] if 0 <= idx < len(images) else ""
        return match.group(0)

    for node in prompt.values():
        if not isinstance(node, dict):
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for k, v in list(inputs.items()):
            if isinstance(v, str) and "{{media:" in v:
                inputs[k] = re.sub(r"\{\{media:([^}]+)\}\}", _sub, v)


def _patch_v2(prompt: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    """Upload input media and inject into a pre-resolved V2 prompt_graph."""
    prompt = copy.deepcopy(prompt)
    base = re.sub(r"[^\w.-]+", "-", str(job.get("job_name") or f"job_{uuid.uuid4().hex[:8]}")).strip("-")
    images = [_upload(f"{base}_{i}.png", _media_bytes(v)) for i, v in enumerate(job.get("images") or [])]
    video_name = _upload(f"{base}.mp4", _media_bytes(job["video"])) if job.get("video") else None
    audio_name = _upload(f"{base}.wav", _media_bytes(job["audio"])) if job.get("audio") else None
    targets = job.get("media_targets") or {}

    def _targets(kind: str) -> list[tuple[str, str]]:
        out = []
        for t in targets.get(kind) or []:
            node_id, _, widget = str(t).rpartition(":")
            if node_id in prompt and widget:
                out.append((node_id, widget))
        return out

    image_targets = _targets("images")
    if image_targets:
        for (node_id, widget), name in zip(image_targets, images):
            inp = prompt[node_id].setdefault("inputs", {})
            if widget == "image":
                _set_loader_image(inp, name)
            else:
                inp[widget] = name
    else:
        img_idx = 0
        for node in prompt.values():
            if isinstance(node, dict) and "LoadImage" in node.get("class_type", "") and img_idx < len(images):
                _set_loader_image(node.setdefault("inputs", {}), images[img_idx])
                img_idx += 1

    video_targets = _targets("video")
    if video_name and video_targets:
        for node_id, widget in video_targets[:1]:
            prompt[node_id].setdefault("inputs", {})[widget] = video_name
    elif video_name:
        for node in prompt.values():
            if isinstance(node, dict) and "LoadVideo" in node.get("class_type", ""):
                _set_loader_video(node.get("class_type", ""), node.setdefault("inputs", {}), video_name)

    audio_targets = _targets("audio")
    if audio_name and audio_targets:
        for node_id, widget in audio_targets[:1]:
            prompt[node_id].setdefault("inputs", {})[widget] = audio_name
    elif audio_name:
        for node in prompt.values():
            if isinstance(node, dict) and "LoadAudio" in node.get("class_type", ""):
                _set_loader_audio(node.setdefault("inputs", {}), audio_name)

    _replace_media_placeholders(prompt, images, video_name, audio_name)
    _prune_unfed_loaders(prompt, images, video_name, audio_name)
    return _expand_date_tokens(prompt)


def _apply_node_params(prompt: dict[str, Any], params: dict[str, Any] | None) -> dict[str, Any]:
    """Apply explicit {node_id:widget} overrides."""
    for key, value in (params or {}).items():
        node_id, _, widget = str(key).rpartition(":")
        node = prompt.get(node_id)
        if isinstance(node, dict) and widget:
            node.setdefault("inputs", {})[widget] = value
    return prompt


def _interrupt_prompt(prompt_id: str) -> None:
    for path, payload in (("/queue", {"delete": [prompt_id]}), ("/interrupt", {})):
        try:
            _http(path, payload, timeout=5)
        except Exception as exc:
            print(f"[handler] {path} failed during cancel: {exc}", flush=True)


def _format_prompt_error(body: str) -> str | None:
    """Extract a readable summary from ComfyUI /prompt HTTP 400 JSON errors."""
    try:
        data = json.loads(body)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    parts: list[str] = []
    err = data.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("type") or ""
        details = err.get("details") or ""
        if msg:
            parts.append(f"{msg} ({details})" if details else str(msg))
    elif isinstance(err, str) and err:
        parts.append(err)
    node_errors = data.get("node_errors")
    if isinstance(node_errors, dict):
        for nid, nerr in node_errors.items():
            if not isinstance(nerr, dict):
                continue
            ct = nerr.get("class_type") or "Node"
            msgs = []
            for item in nerr.get("errors") or []:
                if isinstance(item, dict):
                    m = item.get("message") or item.get("type") or ""
                    d = item.get("details") or ""
                    msgs.append(f"{m}: {d}" if d else str(m))
            if msgs:
                parts.append(f"{ct} (#{nid}): {'; '.join(msgs)}")
    return " | ".join(parts) if parts else None


async def _queue_and_wait(prompt: dict[str, Any]) -> dict[str, Any]:
    client_id = uuid.uuid4().hex
    try:
        resp = json.loads(await asyncio.to_thread(
            _http, "/prompt", {"prompt": prompt, "client_id": client_id}, 60,
        ))
    except RuntimeError as exc:
        msg = str(exc)
        if "-> HTTP " in msg and ": " in msg:
            _, _, body = msg.partition(": ")
            formatted = _format_prompt_error(body)
            if formatted:
                raise RuntimeError(f"ComfyUI rejected prompt: {formatted}") from exc
        raise
    prompt_id = resp["prompt_id"]
    deadline = time.time() + JOB_TIMEOUT_S
    try:
        while time.time() < deadline:
            hist = json.loads(await asyncio.to_thread(_http, f"/history/{prompt_id}", None, 30))
            entry = hist.get(prompt_id)
            if entry and entry.get("status", {}).get("status_str") == "error":
                msgs = [str(m) for m in entry.get("status", {}).get("messages", [])]
                raise RuntimeError(f"ComfyUI job failed: {' | '.join(msgs)[:800]}")
            if entry and entry.get("status", {}).get("completed"):
                return entry
            await asyncio.sleep(3)
    except asyncio.CancelledError:
        await asyncio.to_thread(_interrupt_prompt, prompt_id)
        raise
    raise TimeoutError(f"prompt {prompt_id} exceeded {JOB_TIMEOUT_S}s")


def _s3_env_cfg() -> dict[str, str] | None:
    endpoint = os.environ.get("S3_ENDPOINT_URL", "").strip()
    bucket = os.environ.get("S3_BUCKET_NAME", "").strip()
    access_id = (os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("S3_ACCESS_ID") or "").strip()
    access_secret = (os.environ.get("S3_SECRET_ACCESS_KEY") or os.environ.get("S3_ACCESS_SECRET") or "").strip()
    region = os.environ.get("S3_REGION", "").strip()
    if endpoint and bucket and access_id and access_secret:
        cfg = {
            "endpointUrl": endpoint,
            "bucketName": bucket,
            "accessId": access_id,
            "accessSecret": access_secret,
        }
        if region:
            cfg["region"] = region
        return cfg
    return None


def _s3_cfg(job: dict[str, Any]) -> dict[str, str] | None:
    cfg = job.get("s3Config") or (job.get("input") or {}).get("s3Config")
    if isinstance(cfg, dict) and cfg.get("endpointUrl") and cfg.get("accessId"):
        return cfg
    return _s3_env_cfg()


def _s3_client(cfg: dict[str, str]):
    import boto3
    from botocore.config import Config
    host = urllib.parse.urlparse(cfg["endpointUrl"]).netloc.lower()
    region = cfg.get("region")
    if not region:
        if host.endswith(".r2.cloudflarestorage.com"):
            region = "auto"
        elif host.startswith("s3api-"):
            region = host.split(".", 1)[0].removeprefix("s3api-") or "us-east-1"
        else:
            region = "us-east-1"
    cfg_kwargs: dict[str, Any] = {
        "signature_version": "s3v4",
        "s3": {"addressing_style": "path"},
    }
    try:
        botocore_cfg = Config(
            **cfg_kwargs,
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
    except TypeError:
        botocore_cfg = Config(**cfg_kwargs)
    return boto3.client(
        "s3",
        endpoint_url=cfg["endpointUrl"],
        aws_access_key_id=cfg["accessId"],
        aws_secret_access_key=cfg["accessSecret"],
        region_name=region,
        config=botocore_cfg,
    )


def _emit_file(filename: str, data: bytes, job: dict[str, Any], inline_used: list[int]) -> dict[str, Any]:
    oversized = len(data) > INLINE_MAX or inline_used[0] + len(data) > INLINE_BUDGET
    s3c = _s3_cfg(job)
    if oversized and s3c:
        try:
            key = f"{S3_PREFIX}/{job.get('id', 'job')}/{filename}"
            client = _s3_client(s3c)
            client.put_object(Bucket=s3c["bucketName"], Key=key, Body=data)
            url = client.generate_presigned_url(
                "get_object",
                Params={"Bucket": s3c["bucketName"], "Key": key},
                ExpiresIn=int(os.environ.get("S3_URL_TTL_S", "3600")),
            )
            print(f"[handler] {filename} -> s3://{s3c['bucketName']}/{key} ({len(data)/1e6:.1f}MB)", flush=True)
            return {"filename": filename, "url": url}
        except Exception as exc:
            print(f"[handler] s3 upload failed for {filename}: {exc} — falling back to pod/inline", flush=True)

    pod_dir = job.get("_pod_files_dir")
    pod_url = job.get("_pod_public_url")
    pod_sign = job.get("_pod_sign_fn")
    force_pod_url = os.environ.get("POD_FORCE_URL_OUTPUTS", "").lower() == "true"
    if (oversized or force_pod_url) and pod_dir and pod_url and callable(pod_sign):
        try:
            job_id = str(job.get("id", "job"))
            safe_name = Path(filename).name
            dest_dir = Path(pod_dir) / job_id
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / safe_name).write_bytes(data)
            token = pod_sign(job_id, safe_name)
            url = f"{pod_url}/files/{urllib.parse.quote(job_id)}/{urllib.parse.quote(safe_name)}?token={token}"
            print(f"[handler] {safe_name} -> pod file ({len(data)/1e6:.1f}MB)", flush=True)
            return {"filename": safe_name, "url": url}
        except Exception as exc:
            print(f"[handler] pod file offload failed for {filename}: {exc} — falling back to inline", flush=True)
    elif oversized and not pod_dir:
        print(f"[handler] {filename}: {len(data)/1e6:.1f}MB over inline limit, no s3Config", flush=True)

    inline_used[0] += len(data)
    return {"filename": filename, "b64": base64.b64encode(data).decode()}


def _prune_volume_outputs(max_age_s: int = 86400, s3_cfg: dict[str, str] | None = None) -> None:
    if VOLUME_READ_ONLY:
        return
    if s3_cfg and s3_cfg.get("endpointUrl"):
        host = urllib.parse.urlparse(s3_cfg["endpointUrl"]).netloc.lower()
        if host and not host.endswith(".runpod.io"):
            return
    root = Path(VOL_ROOT) / S3_PREFIX
    cutoff = time.time() - max_age_s
    try:
        for d in root.iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


def _collect_new_files(since_ts: float, job: dict[str, Any], inline_used: list[int]) -> list[dict[str, Any]]:
    out_dir = Path(COMFY_DIR) / "output"
    try:
        files = sorted(p for p in out_dir.rglob("*") if p.is_file() and p.stat().st_mtime >= since_ts)
    except Exception:
        return []
    out = []
    for p in files:
        if p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm", ".gif", ".wav", ".mp3", ".flac"):
            continue
        out.append(_emit_file(p.name, p.read_bytes(), job, inline_used))
    return out


def _collect_outputs(
    history_entry: dict[str, Any],
    prompt: dict[str, Any],
    job: dict[str, Any],
    inline_used: list[int],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    out: list[dict[str, Any]] = []
    texts: dict[str, str] = {}
    for node_id, node_out in (history_entry.get("outputs") or {}).items():
        if not isinstance(node_out, dict):
            continue
        for key in ("images", "gifs", "videos", "audio"):
            for item in node_out.get(key, []) or []:
                params = urllib.parse.urlencode({
                    "filename": item["filename"],
                    "subfolder": item.get("subfolder", ""),
                    "type": item.get("type", "output"),
                })
                data = _http(f"/view?{params}", timeout=300)
                out.append(_emit_file(item["filename"], data, job, inline_used))
        src = (prompt or {}).get(node_id, {}).get("inputs", {}).get("source")
        if not isinstance(src, list):
            continue
        for t in node_out.get("text", []) or []:
            src_ct = (prompt or {}).get(str(src[0]), {}).get("class_type", "")
            label = "Wildcards expanded" if "Wildcard" in src_ct else "Final prompt"
            texts[label] = t if isinstance(t, str) else str(t)
    return out, texts


def health_payload() -> dict[str, Any]:
    return {
        "status": "ok",
        "api_version": API_VERSION,
        "capabilities": list(CAPABILITIES),
        "profiles": active_profiles(),
        "comfyui": "failed" if _BOOT_ERR else ("ready" if _BOOT_DONE.is_set() else "booting"),
        "comfyui_error": str(_BOOT_ERR) if _BOOT_ERR else None,
        "volume_root": VOL_ROOT,
        "volume_mounted": os.path.isdir(VOL_ROOT),
        "volume_read_only": VOLUME_READ_ONLY,
        "comfy_log_path": COMFY_LOG_PATH,
        "s3_env_configured": bool(_s3_env_cfg()),
        "prep": _read_prep_status(),
    }


async def get_object_info(node_class: str | None = None) -> dict[str, Any]:
    await _ensure_comfy()
    path = f"/object_info/{urllib.parse.quote(node_class, safe='')}" if node_class else "/object_info"
    raw = await asyncio.to_thread(_http, path, None, 60)
    return json.loads(raw)


async def _get_cached_object_info(force_refresh: bool = False) -> dict[str, Any]:
    global _OBJECT_INFO_CACHE
    if force_refresh or _OBJECT_INFO_CACHE is None:
        info = await get_object_info()
        if isinstance(info, dict):
            _OBJECT_INFO_CACHE = info
        return info if isinstance(info, dict) else {}
    return _OBJECT_INFO_CACHE


_MODEL_ASSET_EXTS = (
    ".safetensors", ".sft", ".ckpt", ".pt", ".pth", ".bin",
    ".gguf", ".onnx", ".engine", ".trt", ".pkl",
)
_MODEL_WIDGET_NAMES = frozenset({
    "ckpt_name", "unet_name", "vae_name", "lora_name", "clip_name",
    "clip_name1", "clip_name2", "clip_name3", "clip_name4",
    "control_net_name", "style_model_name", "gligen_name", "upscale_model",
    "model_name", "bbox_detector", "segm_detector", "sam_model",
    "ipadapter_file", "clip_vision_name", "audio_vae_name",
})


def _extract_combo_choices(spec: Any) -> list[str] | None:
    if not isinstance(spec, list) or not spec:
        return None
    if isinstance(spec[0], list):
        return [str(x) for x in spec[0]]
    if spec[0] == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict):
        opts = spec[1].get("options")
        if isinstance(opts, list):
            return [str(x) for x in opts]
    return None


def _is_model_asset_combo(widget: str, val: str, choices: list[str]) -> bool:
    if widget in _MODEL_WIDGET_NAMES:
        return True
    if val.lower().endswith(_MODEL_ASSET_EXTS):
        return True
    return any(c.lower().endswith(_MODEL_ASSET_EXTS) for c in choices)


def _preflight_validate(
    prompt: dict[str, Any],
    object_info: dict[str, Any],
    prep_status: dict[str, Any] | None = None,
    *,
    check_models: bool = True,
) -> None:
    """Validate that all custom nodes and COMBO-listed models exist in ComfyUI."""
    if not isinstance(object_info, dict) or not object_info:
        return

    missing_nodes: list[str] = []
    for nid, node in prompt.items():
        if not isinstance(node, dict):
            continue
        ct = node.get("class_type")
        if not ct or ct not in object_info:
            label = f"{ct or '<missing>'} (#{nid})"
            if label not in missing_nodes:
                missing_nodes.append(label)

    if missing_nodes:
        raise ValueError(
            f"Worker is not ready — missing custom node(s) in ComfyUI: {', '.join(missing_nodes)}"
        )

    if not check_models:
        return

    missing_models: list[str] = []
    for nid, node in prompt.items():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        spec_entry = object_info.get(ct) or {}
        input_spec = spec_entry.get("input") or {}
        widget_specs: dict[str, Any] = {}
        for section in ("required", "optional"):
            sec_dict = input_spec.get(section)
            if isinstance(sec_dict, dict):
                widget_specs.update(sec_dict)

        is_media_loader = any(tag in ct for tag in ("LoadImage", "LoadVideo", "LoadAudio"))
        for widget, val in inputs.items():
            if not isinstance(val, str) or val == "" or "{{media:" in val:
                continue
            if is_media_loader and widget in (
                "image", "video", "audio", "file", "LoadImageMiniState", "LoadImagePixState",
            ):
                continue
            choices = _extract_combo_choices(widget_specs.get(widget))
            if choices is not None and _is_model_asset_combo(widget, val, choices) and val not in choices:
                missing_models.append(f"{ct} (#{nid}).{widget}='{val}'")

    if missing_models:
        msg = f"Worker is not ready — missing model(s) or asset(s): {'; '.join(missing_models)}"
        if isinstance(prep_status, dict):
            failed_models = prep_status.get("failed_models") or []
            if failed_models:
                msg += f" | volume prep ({prep_status.get('status')}): failed downloads: {', '.join(failed_models)}"
            elif prep_status.get("error"):
                msg += f" | volume prep ({prep_status.get('status')}): {prep_status['error']}"
        raise ValueError(msg)


def _clamp_seed_inputs(prompt: dict[str, Any], object_info: dict[str, Any]) -> dict[str, Any]:
    """Clamp/fold integer seed inputs to each node's ComfyUI object_info [min, max] bounds."""
    if not isinstance(object_info, dict) or not object_info:
        return prompt
    for nid, node in prompt.items():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        input_spec = (object_info.get(ct) or {}).get("input") or {}
        widget_specs: dict[str, Any] = {}
        for section in ("required", "optional"):
            sec_dict = input_spec.get(section)
            if isinstance(sec_dict, dict):
                widget_specs.update(sec_dict)
        for widget, val in inputs.items():
            if not (widget in ("seed", "noise_seed") or widget.endswith(("_seed", ".seed"))):
                continue
            if not isinstance(val, int) or isinstance(val, bool):
                continue
            spec = widget_specs.get(widget)
            if not (isinstance(spec, list) and len(spec) >= 2 and spec[0] == "INT" and isinstance(spec[1], dict)):
                continue
            cfg = spec[1]
            raw_min = cfg.get("min")
            raw_max = cfg.get("max")
            min_v = raw_min if isinstance(raw_min, int) and not isinstance(raw_min, bool) else None
            max_v = raw_max if isinstance(raw_max, int) and not isinstance(raw_max, bool) else None
            if min_v is not None and max_v is not None and min_v <= max_v:
                if val < min_v or val > max_v:
                    clamped = min_v + (abs(val) % (max_v - min_v + 1))
                    inputs[widget] = clamped
                    print(f"[handler] clamped {ct} (#{nid}).{widget} from {val} to {clamped} [{min_v}, {max_v}]", flush=True)
            elif max_v is not None and val > max_v:
                clamped = val % (max_v + 1) if max_v >= 0 else max_v
                inputs[widget] = clamped
                print(f"[handler] clamped {ct} (#{nid}).{widget} from {val} to {clamped} [<= {max_v}]", flush=True)
            elif min_v is not None and val < min_v:
                inputs[widget] = min_v
                print(f"[handler] clamped {ct} (#{nid}).{widget} from {val} to {min_v} [>= {min_v}]", flush=True)
    return prompt


def _sync_pixaroma_seed_state(prompt: dict[str, Any]) -> dict[str, Any]:
    """Keep PixaromaSeed.SeedState.runSeed synchronized with inputs['seed']."""
    for node in prompt.values():
        if not isinstance(node, dict) or node.get("class_type") != "PixaromaSeed":
            continue
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        seed = inputs.get("seed")
        if not isinstance(seed, int) or isinstance(seed, bool):
            continue
        try:
            state = json.loads(inputs.get("SeedState") or "{}")
            if not isinstance(state, dict):
                state = {}
        except Exception:
            state = {}
        if state.get("runSeed") != seed:
            state["runSeed"] = seed
            inputs["SeedState"] = json.dumps(state)
    return prompt


def _validate_v2_prompt_graph(inputs: dict[str, Any]) -> dict[str, Any]:
    pg = inputs.get("prompt_graph")
    if not isinstance(pg, dict) or not pg:
        raise ValueError(
            "runpod-forgehub only accepts V2 jobs with a non-empty 'prompt_graph' object "
            "(legacy V1 'workflow' templates are not supported)."
        )
    if "nodes" in pg and not any(isinstance(v, dict) and "class_type" in v for v in pg.values()):
        raise ValueError("prompt_graph must be in ComfyUI API format, not UI canvas format.")
    return pg


async def handler(job: dict[str, Any]) -> dict[str, Any]:
    print(f"[handler] job {job.get('id')} received", flush=True)
    inputs = job.get("input") or {}
    action = inputs.get("action")
    if action == "health":
        return health_payload()
    if action == "object_info":
        return {"object_info": await get_object_info(inputs.get("node_class"))}

    raw_graph = _validate_v2_prompt_graph(inputs)
    await _ensure_comfy()
    object_info = await _get_cached_object_info()
    _preflight_validate(raw_graph, object_info, check_models=False)
    _prune_volume_outputs(s3_cfg=_s3_cfg(job))
    prompt = await asyncio.to_thread(_patch_v2, raw_graph, inputs)
    prompt = _apply_node_params(prompt, inputs.get("params"))
    try:
        _preflight_validate(prompt, object_info, prep_status=_read_prep_status(), check_models=True)
    except ValueError:
        # Refresh /object_info once in case models finished landing on disk after boot.
        object_info = await _get_cached_object_info(force_refresh=True)
        _preflight_validate(prompt, object_info, prep_status=_read_prep_status(), check_models=True)
    prompt = _clamp_seed_inputs(prompt, object_info)
    prompt = _sync_pixaroma_seed_state(prompt)
    print(f"[handler] queuing V2 prompt ({len(prompt)} nodes)", flush=True)
    started = time.time()
    history = await _queue_and_wait(prompt)
    print(f"[handler] comfy execution took {time.time() - started:.1f}s", flush=True)
    inline_used = [0]
    outputs, texts = await asyncio.to_thread(_collect_outputs, history, prompt, job, inline_used)
    if not outputs:
        outputs = _collect_new_files(started, job, inline_used)
    print(f"[handler] done — {len(outputs)} output(s)", flush=True)
    return {"outputs": outputs, "texts": texts}


if __name__ == "__main__":
    import runpod

    threading.Thread(target=_boot_in_bg, daemon=True).start()
    runpod.serverless.start({"handler": handler})
