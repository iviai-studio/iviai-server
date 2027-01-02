"""Dual-mode (Serverless + Pod) V2-only ComfyUI server for IVIAI Studio.

Accepts strictly V2 jobs carrying a pre-resolved ComfyUI API-format
``prompt_graph`` plus optional input media (``images``, ``video``, ``audio``)
and explicit ``media_targets`` mappings. Legacy V1 ``workflow`` templates and
model-specific patching heuristics are intentionally unsupported.
"""

import asyncio
import base64
import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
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
VOL_ROOT = os.environ.get("VOL_ROOT") or (
    "/runpod-volume"
    if os.path.isdir("/runpod-volume")
    else ("/content/iviai" if os.path.isdir("/content/iviai") else "/workspace")
)
JOB_TIMEOUT_S = int(os.environ.get("JOB_TIMEOUT_S", "1800"))
MODEL_PROFILES = os.environ.get("MODEL_PROFILES", "core,mmh3")

# Output delivery: base64 inline under these limits, S3/Pod offload above them.
INLINE_MAX = int(os.environ.get("OUTPUT_INLINE_MAX_MB", "10")) * 1024 * 1024
POD_INLINE_MAX = int(os.environ.get("POD_INLINE_MAX_BYTES", str(512 * 1024)))
INLINE_BUDGET = int(os.environ.get("OUTPUT_INLINE_BUDGET_MB", "15")) * 1024 * 1024
S3_PREFIX = os.environ.get("S3_OUTPUT_PREFIX", "outputs")

PREP_DONE = os.environ.get("PREP_DONE", "/tmp/comfy-prep.done")
PREP_STATUS = os.environ.get("PREP_STATUS", "/tmp/comfy-prep.status.json")
_DEFAULT_PREP_TIMEOUT = "900" if os.environ.get("VOLUME_READ_ONLY", "true").strip().lower() in ("1", "true", "yes", "on") else "3600"
PREP_TIMEOUT_S = int(os.environ.get("COMFY_PREP_TIMEOUT_S", _DEFAULT_PREP_TIMEOUT))

_BOOT_DONE = threading.Event()
_BOOT_ERR: Exception | None = None
_OBJECT_INFO_CACHE: dict[str, Any] | None = None


PROFILE_ALIASES: dict[str, tuple[str, ...]] = {
    "qwen-all": ("qwen21", "krea2", "pimpmypony"),
    "all": ("core", "mmh3", "qwen21", "krea2", "pimpmypony", "ltx25"),
}


def _detect_provider() -> str:
    """Identify the compute provider hosting this worker (runpod | colab | self_hosted)."""
    explicit = (os.environ.get("IVIAI_PROVIDER") or "").strip().lower()
    if explicit:
        return explicit
    if os.environ.get("RUNPOD_POD_ID") or os.environ.get("RUNPOD_ENDPOINT_ID"):
        return "runpod"
    if os.environ.get("COLAB_RELEASE_TAG") or os.environ.get("COLAB_GPU") or os.path.isdir("/content"):
        return "colab"
    return "self_hosted"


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


def interrupt_comfy(timeout: int = 5) -> bool:
    """Best-effort POST /interrupt to ComfyUI to stop active GPU inference."""
    url = COMFY_URL + "/interrupt"
    try:
        req = urllib.request.Request(
            url,
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception as exc:
        print(f"[handler] interrupt_comfy failed: {exc}", flush=True)
        return False


_SECRET_ENV_KEYS = ("HF_TOKEN", "RUNPOD_API_KEY", "POD_API_KEY", "S3_SECRET_ACCESS_KEY", "S3_ACCESS_SECRET")
_COMFY_STRIPPED_ENV_KEYS = frozenset({
    "POD_API_KEY",
    "RUNPOD_API_KEY",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
    "S3_ACCESS_ID",
    "S3_ACCESS_SECRET",
})
_TOKEN_RE = re.compile(
    r"\b(rpa_[A-Za-z0-9_-]+|hf_[A-Za-z0-9_-]+|iviai_pod_[A-Za-z0-9_-]+)\b|Bearer\s+[^\s\"']+"
)


def _comfy_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a sanitized env dict for ComfyUI without Pod/RunPod/S3 credentials."""
    src = os.environ if base_env is None else base_env
    return {k: v for k, v in src.items() if k not in _COMFY_STRIPPED_ENV_KEYS}


def redact_secrets(text: str) -> str:
    """Sanitize known secret env values and token patterns from log lines."""
    if not text:
        return text
    out = text
    for key in _SECRET_ENV_KEYS:
        val = os.environ.get(key, "").strip()
        if val and len(val) >= 6:
            out = out.replace(val, "***REDACTED***")
    out = _TOKEN_RE.sub(lambda m: "Bearer ***REDACTED***" if m.group(0).startswith("Bearer") else "***REDACTED***", out)
    return out


def free_comfy_vram(unload_models: bool = True, free_memory: bool = True) -> dict[str, Any]:
    """Send POST /free to ComfyUI and return updated system telemetry."""
    global _SYSTEM_TELEMETRY_CACHE
    _http("/free", {"unload_models": unload_models, "free_memory": free_memory}, timeout=15)
    _SYSTEM_TELEMETRY_CACHE = None
    return {"freed": True, "system": system_telemetry()}


def read_log_tail(lines: int = 200) -> list[str]:
    """Read the last N lines of COMFY_LOG_PATH with secret redaction."""
    n = max(1, min(2000, int(lines)))
    try:
        p = Path(COMFY_LOG_PATH)
        if not p.is_file():
            return []
        content = p.read_text(encoding="utf-8", errors="replace").splitlines()
        return [redact_secrets(line) for line in content[-n:]]
    except Exception:
        return []


def _python_has_module(python_bin: str, module_name: str) -> bool:
    """Return True if *python_bin* can locate *module_name* without importing it."""
    if python_bin in ("python3", "python", sys.executable):
        return importlib.util.find_spec(module_name) is not None
    try:
        res = subprocess.run(
            [python_bin, "-c", f"import importlib.util, sys; sys.exit(0 if importlib.util.find_spec({module_name!r}) else 1)"],
            capture_output=True,
            timeout=5,
        )
        return res.returncode == 0
    except Exception:
        return False


def _build_comfy_cmd() -> list[str]:
    """Build the ComfyUI launch command honoring COMFYUI_PYTHON and COMFYUI_ENABLE_TRITON."""
    comfy_python = (os.environ.get("COMFYUI_PYTHON") or "").strip() or "python3"
    triton_mode = os.environ.get("COMFYUI_ENABLE_TRITON", "auto").strip().lower()
    if triton_mode in ("1", "true", "yes", "on"):
        enable_triton = True
    elif triton_mode in ("0", "false", "no", "off"):
        enable_triton = False
    else:
        enable_triton = _python_has_module(comfy_python, "triton")

    cmd = [
        comfy_python, "main.py",
        "--listen", COMFY_LISTEN, "--port", str(COMFY_PORT),
        "--disable-auto-launch",
    ]
    if enable_triton:
        cmd.append("--enable-triton-backend")
    cmd.extend(["--preview-method", os.environ.get("COMFYUI_PREVIEW_METHOD", "taesd")])
    cmd.extend(os.environ.get("COMFYUI_EXTRA_ARGS", "").split())
    return cmd


def _boot_comfy():
    try:
        _http("/system_stats", timeout=3)
        print(f"[handler] ComfyUI already running at {COMFY_URL}", flush=True)
        return None
    except Exception:
        pass
    cmd = _build_comfy_cmd()
    comfy_log = open(COMFY_LOG_PATH, "ab", buffering=0)
    proc = subprocess.Popen(
        cmd,
        cwd=COMFY_DIR,
        env=_comfy_subprocess_env(),
        stdout=comfy_log,
        stderr=subprocess.STDOUT,
    )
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
            f"Volume preparation (update-models.sh) did not finish within {PREP_TIMEOUT_S}s"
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
        try:
            state = json.loads(inp["LoadImageMiniState"])
            if isinstance(state, dict):
                state["orig_name"] = name
                inp["LoadImageMiniState"] = json.dumps(state)
            else:
                inp["LoadImageMiniState"] = name
        except Exception:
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


_SYSTEM_TELEMETRY_CACHE: tuple[float, dict[str, Any]] | None = None
_PROGRESS_CTX: Any = None
_PREVIEW_CTX: Any = None
_LIVE_PREVIEW_CFG_CTX: Any = None


def system_telemetry() -> dict[str, Any]:
    """Return cached ComfyUI /system_stats + disk usage telemetry (2.5s TTL)."""
    global _SYSTEM_TELEMETRY_CACHE
    now = time.time()
    if _SYSTEM_TELEMETRY_CACHE and _SYSTEM_TELEMETRY_CACHE[0] > now:
        return _SYSTEM_TELEMETRY_CACHE[1]

    info: dict[str, Any] = {
        "gpu_name": None,
        "vram_total_mb": None,
        "vram_free_mb": None,
        "torch_vram_total_mb": None,
        "torch_vram_free_mb": None,
        "ram_total_mb": None,
        "ram_free_mb": None,
        "comfyui_version": None,
        "pytorch_version": None,
        "disk_vol_free_gb": None,
        "disk_vol_total_gb": None,
        "disk_tmp_free_gb": None,
    }
    try:
        raw = json.loads(_http("/system_stats", timeout=2))
        if isinstance(raw, dict):
            sys_obj = raw.get("system") or {}
            info["comfyui_version"] = sys_obj.get("comfyui_version")
            info["pytorch_version"] = sys_obj.get("pytorch_version")
            if sys_obj.get("ram_total"):
                info["ram_total_mb"] = round(sys_obj["ram_total"] / (1024 * 1024))
            if sys_obj.get("ram_free"):
                info["ram_free_mb"] = round(sys_obj["ram_free"] / (1024 * 1024))
            devices = raw.get("devices") or []
            if devices and isinstance(devices[0], dict):
                d0 = devices[0]
                info["gpu_name"] = d0.get("name")
                if d0.get("vram_total"):
                    info["vram_total_mb"] = round(d0["vram_total"] / (1024 * 1024))
                if d0.get("vram_free"):
                    info["vram_free_mb"] = round(d0["vram_free"] / (1024 * 1024))
                if d0.get("torch_vram_total"):
                    info["torch_vram_total_mb"] = round(d0["torch_vram_total"] / (1024 * 1024))
                if d0.get("torch_vram_free"):
                    info["torch_vram_free_mb"] = round(d0["torch_vram_free"] / (1024 * 1024))
    except Exception:
        pass

    if info["gpu_name"] is None:
        try:
            res = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=name,memory.total,memory.free",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if res.returncode == 0 and res.stdout.strip():
                parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
                if parts and parts[0]:
                    info["gpu_name"] = parts[0]
                if len(parts) >= 2 and parts[1]:
                    info["vram_total_mb"] = round(float(parts[1]))
                if len(parts) >= 3 and parts[2]:
                    info["vram_free_mb"] = round(float(parts[2]))
        except Exception:
            pass

    try:
        if os.path.isdir(VOL_ROOT):
            du = shutil.disk_usage(VOL_ROOT)
            info["disk_vol_free_gb"] = round(du.free / (1024 ** 3), 2)
            info["disk_vol_total_gb"] = round(du.total / (1024 ** 3), 2)
    except Exception:
        pass
    try:
        du_tmp = shutil.disk_usage("/tmp")
        info["disk_tmp_free_gb"] = round(du_tmp.free / (1024 ** 3), 2)
    except Exception:
        pass

    _SYSTEM_TELEMETRY_CACHE = (now + 2.5, info)
    return info


def _make_progress_emitter(job: dict[str, Any]):
    """Return an emit(payload, force=False) callable for Pod or Serverless."""
    pod_fn = job.get("_pod_progress_fn")
    is_pod = callable(pod_fn)
    min_interval = 0.25 if is_pod else 0.75
    last_sent = [0.0]
    last_key = [("", "")]

    def emit(payload: dict[str, Any], *, force: bool = False) -> None:
        now = time.time()
        stage = str(payload.get("stage") or "")
        node_id = str(payload.get("node_id") or "")
        cur_key = (stage, node_id)
        if not force and cur_key == last_key[0] and (now - last_sent[0]) < min_interval:
            return
        last_sent[0] = now
        last_key[0] = cur_key
        out = dict(payload)
        out.setdefault("updated_at", now)
        if is_pod:
            try:
                pod_fn(out)
            except Exception:
                pass
        else:
            try:
                import runpod  # type: ignore
                runpod.serverless.progress_update(job, out)
            except Exception:
                pass

    return emit


def _has_valid_media_magic(data: bytes) -> bool:
    if not data or len(data) < 6:
        return False
    if data.startswith(b"\xff\xd8") or data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return True
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return True
    return False


def _detect_media_mime(data: bytes, hint: str | None = None) -> tuple[str, str]:
    """Sniff magic bytes to return (mime_type, media_type)."""
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "image"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "image"
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg", "image"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/mp4", "video"
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm", "video"
    if hint and ("mp4" in hint or "webm" in hint):
        return hint, "video"
    return (hint or "image/jpeg"), "image"


def _parse_comfy_binary_preview(raw: bytes) -> tuple[bytes, str, str, dict[str, Any]] | None:
    """Parse ComfyUI binary WS frame (type 1 PREVIEW_IMAGE or type 4 PREVIEW_IMAGE_WITH_METADATA)."""
    import struct
    if not raw or len(raw) <= 8:
        return None
    ev_type, second = struct.unpack(">II", raw[:8])
    meta: dict[str, Any] = {}
    if ev_type == 1:
        img_bytes = raw[8:]
        if not _has_valid_media_magic(img_bytes):
            return None
        hint = {1: "image/jpeg", 2: "image/png", 3: "image/webp"}.get(second)
        mime_type, media_type = _detect_media_mime(img_bytes, hint)
        return img_bytes, mime_type, media_type, meta
    if ev_type == 4:
        meta_end = 8 + second
        if meta_end >= len(raw):
            return None
        try:
            parsed = json.loads(raw[8:meta_end].decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                meta = parsed
        except Exception:
            meta = {}
        img_bytes = raw[meta_end:]
        if not _has_valid_media_magic(img_bytes):
            return None
        mime_type, media_type = _detect_media_mime(img_bytes, meta.get("mime_type"))
        return img_bytes, mime_type, media_type, meta
    return None


def _build_contact_sheet(data: bytes, max_frames: int = 4) -> bytes | None:
    """Build a 2x2 JPEG contact sheet from an animated WebP/GIF when n_frames > 1."""
    try:
        import io
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(data)) as im:
            n_frames = getattr(im, "n_frames", 1)
            if n_frames <= 1:
                return None
            indices = sorted({int(i * (n_frames - 1) / max(1, max_frames - 1)) for i in range(min(max_frames, n_frames))})
            frames: list[Image.Image] = []
            for idx in indices:
                im.seek(idx)
                frames.append(im.convert("RGB"))
            if len(frames) <= 1:
                return None
            w, h = frames[0].size
            cols = 2
            rows = (len(frames) + 1) // 2
            sheet = Image.new("RGB", (w * cols, h * rows))
            for i, fr in enumerate(frames):
                sheet.paste(fr, ((i % cols) * w, (i // cols) * h))
            buf = io.BytesIO()
            sheet.save(buf, format="JPEG", quality=82)
            return buf.getvalue()
    except Exception:
        return None


def _inject_live_preview(
    prompt: dict[str, Any],
    live_preview_cfg: dict[str, Any] | None,
    object_info: dict[str, Any] | None,
) -> dict[str, Any]:
    """Non-destructively inject ModelPreviewOverrideKJ in-memory when configured or in auto mode."""
    import copy
    cloned = copy.deepcopy(prompt)
    if live_preview_cfg is False or (isinstance(live_preview_cfg, dict) and live_preview_cfg.get("enabled") is False):
        return cloned
    mode = str((live_preview_cfg or {}).get("mode") or "auto").strip().lower()
    if mode not in ("auto", "video_kj"):
        return cloned
    if not isinstance(object_info, dict) or "ModelPreviewOverrideKJ" not in object_info:
        if mode == "video_kj":
            print("[handler] ModelPreviewOverrideKJ not in object_info — falling back to default preview", flush=True)
        return cloned

    # Find target sampler's MODEL link (direct or via SamplerCustomAdvanced -> guider -> model)
    target_id = str((live_preview_cfg or {}).get("target_node_id") or "").strip()
    model_input = str((live_preview_cfg or {}).get("model_input") or "model").strip()

    def _find_model_holder(nid: str) -> tuple[dict[str, Any], str] | None:
        node = cloned.get(nid)
        if not isinstance(node, dict):
            return None
        ins = node.get("inputs")
        if not isinstance(ins, dict):
            return None
        if isinstance(ins.get(model_input), list):
            return ins, model_input
        guider_link = ins.get("guider")
        if isinstance(guider_link, list) and guider_link:
            g_node = cloned.get(str(guider_link[0]))
            if isinstance(g_node, dict) and isinstance(g_node.get("inputs"), dict):
                g_ins = g_node["inputs"]
                if isinstance(g_ins.get("model"), list):
                    return g_ins, "model"
        return None

    holders: list[tuple[dict[str, Any], str]] = []
    if target_id:
        h = _find_model_holder(target_id)
        if h is not None:
            holders.append(h)
    elif mode == "auto":
        seen_holders: set[tuple[int, str]] = set()
        for nid, node in cloned.items():
            if not isinstance(node, dict):
                continue
            ct = str(node.get("class_type") or "")
            if "Sampler" in ct or ct.startswith("KSampler"):
                h = _find_model_holder(str(nid))
                if h is not None:
                    sig = (id(h[0]), h[1])
                    if sig not in seen_holders:
                        seen_holders.add(sig)
                        holders.append(h)
    if not holders:
        return cloned

    # Group holders by their model link so samplers sharing the same model share one override node
    grouped: dict[tuple[Any, ...], list[tuple[dict[str, Any], str]]] = {}
    for h_inputs, h_key in holders:
        link = h_inputs[h_key]
        if isinstance(link, list):
            grouped.setdefault(tuple(link), []).append((h_inputs, h_key))
    if not grouped:
        return cloned

    # Build inputs dynamically from object_info["ModelPreviewOverrideKJ"]
    kj_spec = (object_info.get("ModelPreviewOverrideKJ") or {}).get("input") or {}
    kj_inputs: dict[str, Any] = {}
    prompt_blob = json.dumps(cloned).lower()
    preferred_taehv = str((live_preview_cfg or {}).get("taehv_model") or "").strip()
    if not preferred_taehv:
        preferred_taehv = "taeltx2_3.safetensors" if "ltx" in prompt_blob else "taeh3.safetensors"

    all_kj_fields: set[str] = set()
    for sec in ("required", "optional"):
        sec_dict = kj_spec.get(sec)
        if not isinstance(sec_dict, dict):
            continue
        all_kj_fields.update(sec_dict.keys())
        for wname, wspec in sec_dict.items():
            if wname == "model":
                continue
            choices = _extract_combo_choices(wspec)
            if choices is not None:
                if preferred_taehv and preferred_taehv in choices:
                    kj_inputs[wname] = preferred_taehv
                else:
                    stem = preferred_taehv.split(".")[0].lower()
                    matched = next((c for c in choices if stem in c.lower()), None)
                    if matched:
                        kj_inputs[wname] = matched
                    elif sec == "required" and choices:
                        kj_inputs[wname] = choices[0]
            elif isinstance(wspec, list) and len(wspec) >= 2 and isinstance(wspec[1], dict) and "default" in wspec[1]:
                kj_inputs[wname] = wspec[1]["default"]

    if not kj_spec and preferred_taehv:
        kj_inputs["taehv_model"] = preferred_taehv
    else:
        if "audio_vae" in all_kj_fields:
            audio_vae_link: list[Any] | None = None
            for node in cloned.values():
                if isinstance(node, dict) and node.get("class_type") == "VAEDecodeAudio":
                    vlink = (node.get("inputs") or {}).get("vae")
                    if isinstance(vlink, list) and len(vlink) == 2:
                        audio_vae_link = list(vlink)
                        break
            if audio_vae_link is None:
                for nid, node in cloned.items():
                    if isinstance(node, dict) and node.get("class_type") == "VAELoader":
                        vname = str((node.get("inputs") or {}).get("vae_name") or "").lower()
                        if "audio" in vname:
                            audio_vae_link = [str(nid), 0]
                            break
            if audio_vae_link is not None:
                kj_inputs["audio_vae"] = audio_vae_link

        if "ltx" in prompt_blob and "vae" in all_kj_fields:
            taeltx_link: list[Any] | None = None
            for nid, node in cloned.items():
                if isinstance(node, dict) and node.get("class_type") == "VAELoader":
                    vname = str((node.get("inputs") or {}).get("vae_name") or "").lower()
                    if "taeltx" in vname:
                        taeltx_link = [str(nid), 0]
                        break
            if taeltx_link is None:
                vae_loader_req = (((object_info.get("VAELoader") or {}).get("input") or {}).get("required") or {})
                vae_choices = _extract_combo_choices(vae_loader_req.get("vae_name")) or []
                matched_taeltx = next((c for c in vae_choices if "taeltx" in str(c).lower()), None)
                if matched_taeltx:
                    cloned["_fh_preview_taeltx"] = {
                        "class_type": "VAELoader",
                        "inputs": {"vae_name": matched_taeltx},
                    }
                    taeltx_link = ["_fh_preview_taeltx", 0]
            if taeltx_link is not None:
                kj_inputs["vae"] = taeltx_link

        if "preview_frames" in kj_inputs:
            kj_inputs["preview_frames"] = int((live_preview_cfg or {}).get("preview_frames") or 240)
        if "preview_fps" in kj_inputs:
            cfg_fps = (live_preview_cfg or {}).get("preview_fps")
            has_taeltx = (
                "vae" in kj_inputs
                or "taeltx" in str(kj_inputs.get("tiny_vae") or "").lower()
                or "taeltx" in str(kj_inputs.get("taehv_model") or "").lower()
            )
            if cfg_fps:
                kj_inputs["preview_fps"] = int(cfg_fps)
            elif "ltx" in prompt_blob:
                kj_inputs["preview_fps"] = 25 if has_taeltx else 3
            elif "taeh3" in str(kj_inputs.get("tiny_vae") or "").lower() or any(
                k in prompt_blob for k in ("minimax", "prism", "h3")
            ):
                kj_inputs["preview_fps"] = 7
            else:
                kj_inputs["preview_fps"] = 6
        if "max_resolution" in kj_inputs:
            kj_inputs["max_resolution"] = int((live_preview_cfg or {}).get("max_resolution") or 512)
        if "jpeg_quality" in kj_inputs:
            kj_inputs["jpeg_quality"] = 75
        if "suppress_default_preview" in kj_inputs:
            kj_inputs["suppress_default_preview"] = True
        print(
            f"[handler] injected ModelPreviewOverrideKJ (preview_frames={kj_inputs.get('preview_frames')}, "
            f"preview_fps={kj_inputs.get('preview_fps')}, tiny_vae={kj_inputs.get('tiny_vae')}, "
            f"audio_vae={'yes' if 'audio_vae' in kj_inputs else 'no'})",
            flush=True,
        )

    for idx, (link_tuple, group_holders) in enumerate(grouped.items(), start=1):
        node_inputs = dict(kj_inputs)
        node_inputs["model"] = list(link_tuple)
        override_id = "_fh_preview_kj" if idx == 1 else f"_fh_preview_kj_{idx}"
        cloned[override_id] = {
            "class_type": "ModelPreviewOverrideKJ",
            "inputs": node_inputs,
        }
        for h_inputs, h_key in group_holders:
            h_inputs[h_key] = [override_id, 0]
    return cloned


class _PreviewReporter:
    """Keep-latest (size 1) throttled preview reporter with 512 KB hybrid inline/offload cutoff."""

    def __init__(
        self,
        job: dict[str, Any],
        emit_progress,
        *,
        inline_max: int = 512 * 1024,
        min_interval: float = 1.0,
    ) -> None:
        self.job = job
        self.emit_progress = emit_progress
        self.inline_max = inline_max
        self.min_interval = min_interval
        self.seq = 0
        self._latest: tuple[bytes, str, str, dict[str, Any]] | None = None
        self._last_flush = 0.0
        self._task: asyncio.Task | None = None

    def submit(
        self,
        data: bytes,
        mime_type: str = "image/jpeg",
        media_type: str = "image",
        meta: dict[str, Any] | None = None,
    ) -> None:
        if not data:
            return
        self._latest = (data, mime_type, media_type, dict(meta or {}))
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        while self._latest is not None:
            wait = self.min_interval - (time.time() - self._last_flush)
            if wait > 0:
                await asyncio.sleep(wait)
            item = self._latest
            self._latest = None
            if item is None:
                break
            data, mime_type, media_type, meta = item
            self.seq += 1
            seq = self.seq
            ext = (
                "mp4" if "mp4" in mime_type
                else "webm" if "webm" in mime_type
                else "webp" if "webp" in mime_type
                else "png" if "png" in mime_type
                else "jpg"
            )
            preview_obj: dict[str, Any] = {
                "seq": seq,
                "media_type": media_type,
                "mime_type": mime_type,
                "b64": None,
                "url": None,
                "updated_at": time.time(),
            }
            if len(data) <= self.inline_max:
                preview_obj["b64"] = base64.b64encode(data).decode()
            else:
                emitted = await asyncio.to_thread(
                    _emit_file, f"preview_{seq}.{ext}", data, self.job, [0]
                )
                if emitted.get("url"):
                    preview_obj["url"] = emitted["url"]
                elif emitted.get("b64"):
                    preview_obj["b64"] = emitted["b64"]

            payload = {
                "stage": meta.get("stage", "sampling"),
                "node_id": meta.get("node_id"),
                "node_type": meta.get("node_type"),
                "step": meta.get("step"),
                "total_steps": meta.get("total_steps"),
                "progress_pct": meta.get("progress_pct"),
                "message": meta.get("message") or "Preview",
                "preview": preview_obj,
            }
            self.emit_progress(payload, force=True)
            self._last_flush = time.time()

    async def drain(self) -> None:
        if self._task is not None and not self._task.done():
            await self._task


async def _queue_and_wait(
    prompt: dict[str, Any],
    *,
    on_progress=None,
    preview_reporter: _PreviewReporter | None = None,
    live_preview_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    on_progress = on_progress or _PROGRESS_CTX
    preview_reporter = preview_reporter or _PREVIEW_CTX
    live_preview_cfg = live_preview_cfg or _LIVE_PREVIEW_CFG_CTX
    import aiohttp  # type: ignore

    client_id = uuid.uuid4().hex
    ws_url = f"ws://127.0.0.1:{COMFY_PORT}/ws?clientId={client_id}"
    ws_session: aiohttp.ClientSession | None = None
    ws_conn: aiohttp.ClientWebSocketResponse | None = None

    try:
        ws_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        ws_conn = await ws_session.ws_connect(ws_url, heartbeat=20)
    except Exception:
        if ws_session is not None:
            await ws_session.close()
        ws_session = None
        ws_conn = None

    try:
        try:
            lp_off = (
                live_preview_cfg is False
                or (isinstance(live_preview_cfg, dict) and live_preview_cfg.get("enabled") is False)
            )
            prompt_payload: dict[str, Any] = {"prompt": prompt, "client_id": client_id}
            if lp_off:
                prompt_payload["extra_data"] = {"preview_method": "none"}
            resp = json.loads(await asyncio.to_thread(
                _http, "/prompt", prompt_payload, 60,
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
        node_errors = resp.get("node_errors")
        if isinstance(node_errors, dict) and node_errors:
            formatted = _format_prompt_error(json.dumps(resp)) or json.dumps(node_errors)[:800]
            raise RuntimeError(f"ComfyUI rejected prompt: {formatted}")
        deadline = time.time() + JOB_TIMEOUT_S
        nodes_total = len(prompt)
        done_nodes: set[str] = set()
        current_node_id = ""
        current_node_type = ""
        last_step_info: dict[str, Any] = {}

        async def _check_history() -> dict[str, Any] | None:
            hist = json.loads(await asyncio.to_thread(_http, f"/history/{prompt_id}", None, 30))
            entry = hist.get(prompt_id)
            if entry and entry.get("status", {}).get("status_str") == "error":
                msgs = [str(m) for m in entry.get("status", {}).get("messages", [])]
                raise RuntimeError(f"ComfyUI job failed: {' | '.join(msgs)[:800]}")
            if entry and entry.get("status", {}).get("completed"):
                return entry
            return None

        try:
            if ws_conn is not None:
                while time.time() < deadline:
                    try:
                        msg = await asyncio.wait_for(ws_conn.receive(), timeout=3.0)
                    except asyncio.TimeoutError:
                        entry = await _check_history()
                        if entry is not None:
                            return entry
                        continue

                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        break

                    if msg.type == aiohttp.WSMsgType.BINARY:
                        if preview_reporter is not None:
                            parsed_bin = _parse_comfy_binary_preview(msg.data)
                            if parsed_bin is not None:
                                img_bytes, mime_type, media_type, bin_meta = parsed_bin
                                if (live_preview_cfg or {}).get("contact_sheet") and mime_type in ("image/webp", "image/gif"):
                                    sheet = await asyncio.to_thread(_build_contact_sheet, img_bytes)
                                    if sheet:
                                        img_bytes = sheet
                                        mime_type = "image/jpeg"
                                        media_type = "image"
                                preview_reporter.submit(
                                    img_bytes,
                                    mime_type=mime_type,
                                    media_type=media_type,
                                    meta={
                                        "stage": "sampling",
                                        "node_id": str(bin_meta.get("node_id") or current_node_id or "") or None,
                                        "node_type": current_node_type or None,
                                        **last_step_info,
                                    },
                                )
                        continue

                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue

                    try:
                        ev = json.loads(msg.data)
                    except Exception:
                        continue
                    ev_type = ev.get("type")
                    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
                    ev_pid = data.get("prompt_id")
                    if ev_pid and ev_pid != prompt_id:
                        continue

                    if ev_type == "execution_start":
                        if on_progress:
                            on_progress({
                                "stage": "executing",
                                "nodes_done": 0,
                                "nodes_total": nodes_total,
                                "message": "Starting execution",
                            }, force=True)
                    elif ev_type == "execution_cached":
                        for nid in data.get("nodes") or []:
                            done_nodes.add(str(nid))
                    elif ev_type == "executing":
                        nid = data.get("node")
                        if nid is None:
                            entry = await _check_history()
                            if entry is not None:
                                return entry
                            break
                        if current_node_id and current_node_id != str(nid):
                            done_nodes.add(current_node_id)
                        current_node_id = str(nid)
                        current_node_type = str((prompt.get(current_node_id) or {}).get("class_type") or "")
                        last_step_info = {}
                        if on_progress:
                            on_progress({
                                "stage": "executing",
                                "node_id": current_node_id,
                                "node_type": current_node_type,
                                "nodes_done": len(done_nodes),
                                "nodes_total": nodes_total,
                                "message": current_node_type or f"Node {current_node_id}",
                            })
                    elif ev_type == "progress":
                        val = int(data.get("value") or 0)
                        max_v = max(1, int(data.get("max") or 1))
                        pct = min(100, max(0, round((val / max_v) * 100)))
                        nid = str(data.get("node") or current_node_id or "")
                        ntype = str((prompt.get(nid) or {}).get("class_type") or current_node_type or "")
                        last_step_info = {
                            "step": val,
                            "total_steps": max_v,
                            "progress_pct": pct,
                            "message": f"{ntype or 'Sampling'} · {val}/{max_v}",
                        }
                        if on_progress:
                            stage = "sampling" if ("Sampler" in ntype or ntype.startswith("KSampler")) else "executing"
                            on_progress({
                                "stage": stage,
                                "node_id": nid or None,
                                "node_type": ntype or None,
                                "step": val,
                                "total_steps": max_v,
                                "progress_pct": pct,
                                "nodes_done": len(done_nodes),
                                "nodes_total": nodes_total,
                                "message": last_step_info["message"],
                            })
                    elif ev_type == "kj_preview_override":
                        if preview_reporter is not None:
                            if data.get("step") == 0 and getattr(preview_reporter, "seq", 0) > 0:
                                continue
                            b64_data = (
                                data.get("image")
                                or data.get("b64")
                                or data.get("video_b64")
                                or data.get("image_b64")
                                or data.get("data")
                            )
                            raw_bytes: bytes | None = None
                            if isinstance(b64_data, str) and b64_data:
                                try:
                                    raw_bytes = base64.b64decode(b64_data)
                                except Exception:
                                    raw_bytes = None
                            elif data.get("filename"):
                                params = urllib.parse.urlencode({
                                    "filename": data["filename"],
                                    "subfolder": data.get("subfolder", ""),
                                    "type": data.get("type", "temp"),
                                })
                                try:
                                    raw_bytes = await asyncio.to_thread(_http, f"/view?{params}", None, 30)
                                except Exception:
                                    raw_bytes = None
                            if raw_bytes:
                                mime_hint = data.get("mime") or data.get("mime_type") or "video/mp4"
                                mime_type, media_type = _detect_media_mime(raw_bytes, mime_hint)
                                step_meta = dict(last_step_info)
                                if data.get("step") is not None and data.get("total"):
                                    s_val = int(data["step"])
                                    t_val = max(1, int(data["total"]))
                                    step_meta.update({
                                        "step": s_val,
                                        "total_steps": t_val,
                                        "progress_pct": min(100, max(0, round((s_val / t_val) * 100))),
                                    })
                                preview_reporter.submit(
                                    raw_bytes,
                                    mime_type=mime_type,
                                    media_type=media_type,
                                    meta={
                                        "stage": "sampling",
                                        "node_id": str(data.get("node_id") or current_node_id or "") or None,
                                        "node_type": current_node_type or None,
                                        **step_meta,
                                    },
                                )
                    elif ev_type == "executed":
                        ex_nid = str(data.get("node") or "")
                        if ex_nid:
                            done_nodes.add(ex_nid)
                        out_obj = data.get("output") if isinstance(data.get("output"), dict) else {}
                        if out_obj.get("text") and on_progress:
                            texts_list = out_obj.get("text") or []
                            if isinstance(texts_list, list) and texts_list:
                                ex_ct = str((prompt.get(ex_nid) or {}).get("class_type") or "")
                                label = "Wildcards expanded" if "Wildcard" in ex_ct else "Final prompt"
                                on_progress({
                                    "stage": "executing",
                                    "node_id": ex_nid or None,
                                    "node_type": ex_ct or None,
                                    "nodes_done": len(done_nodes),
                                    "nodes_total": nodes_total,
                                    "early_texts": {label: str(texts_list[0])},
                                })
                        ex_ct = str((prompt.get(ex_nid) or {}).get("class_type") or "")
                        inter_nodes = (live_preview_cfg or {}).get("intermediate_nodes") or []
                        auto_inter = (
                            not inter_nodes
                            and (
                                ex_ct == "PreviewImage"
                                or (ex_ct in ("VHS_VideoCombine", "SaveImage") and len(done_nodes) < nodes_total)
                            )
                        )
                        if preview_reporter is not None and ex_nid and (ex_nid in [str(x) for x in inter_nodes] or auto_inter):
                            for k in ("videos", "gifs", "images"):
                                items = out_obj.get(k) or []
                                if items and isinstance(items[0], dict) and items[0].get("filename"):
                                    item = items[0]
                                    params = urllib.parse.urlencode({
                                        "filename": item["filename"],
                                        "subfolder": item.get("subfolder", ""),
                                        "type": item.get("type", "output"),
                                    })
                                    try:
                                        raw_bytes = await asyncio.to_thread(_http, f"/view?{params}", None, 30)
                                        is_vid = k in ("videos", "gifs") or str(item["filename"]).lower().endswith((".mp4", ".webm"))
                                        preview_reporter.submit(
                                            raw_bytes,
                                            mime_type="video/mp4" if is_vid else "image/jpeg",
                                            media_type="video" if is_vid else "image",
                                            meta={"stage": "executing", "node_id": ex_nid},
                                        )
                                    except Exception:
                                        pass
                                    break
                    elif ev_type == "execution_error":
                        exc_msg = data.get("exception_message") or "ComfyUI execution error"
                        raise RuntimeError(f"ComfyUI job failed: {exc_msg}")

            # Fallback polling loop if WS was unavailable or closed early
            while time.time() < deadline:
                entry = await _check_history()
                if entry is not None:
                    return entry
                await asyncio.sleep(3)
        except asyncio.CancelledError:
            await asyncio.to_thread(_interrupt_prompt, prompt_id)
            raise
        raise TimeoutError(f"prompt {prompt_id} exceeded {JOB_TIMEOUT_S}s")
    finally:
        if ws_conn is not None:
            try:
                await ws_conn.close()
            except Exception:
                pass
        if ws_session is not None:
            await ws_session.close()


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
    import boto3  # type: ignore
    from botocore.config import Config  # type: ignore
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
    pod_dir = job.get("_pod_files_dir")
    pod_url = job.get("_pod_public_url")
    pod_sign = job.get("_pod_sign_fn")
    force_pod_url = os.environ.get("POD_FORCE_URL_OUTPUTS", "").lower() == "true"
    pod_oversized = oversized or len(data) > POD_INLINE_MAX
    if (pod_oversized or force_pod_url) and pod_dir and pod_url and callable(pod_sign):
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
            print(f"[handler] pod file offload failed for {filename}: {exc} — falling back to s3/inline", flush=True)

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
            print(f"[handler] s3 upload failed for {filename}: {exc} — falling back to inline", flush=True)
    elif oversized and not pod_dir:
        print(f"[handler] {filename}: {len(data)/1e6:.1f}MB over inline limit, no s3Config", flush=True)

    inline_used[0] += len(data)
    return {"filename": filename, "b64": base64.b64encode(data).decode()}


def _prune_s3_outputs(s3_cfg: dict[str, str], max_age_s: int = 86400) -> int:
    """Best-effort S3 API garbage collection for RunPod S3 volumes (including unmounted ones)."""
    endpoint = (s3_cfg.get("endpointUrl") or "").strip()
    bucket = (s3_cfg.get("bucketName") or "").strip()
    access_id = (s3_cfg.get("accessId") or "").strip()
    secret = (s3_cfg.get("accessSecret") or "").strip()
    if not (endpoint and bucket and access_id and secret):
        return 0
    host = urllib.parse.urlparse(endpoint).netloc.lower()
    if not host.endswith(".runpod.io"):
        return 0

    cutoff = time.time() - max_age_s
    deleted = 0
    try:
        client = _s3_client(s3_cfg)
        prefix = f"{S3_PREFIX.strip('/')}/" if S3_PREFIX.strip("/") else ""
        token: str | None = None
        to_delete: list[dict[str, str]] = []
        while True:
            kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            resp = client.list_objects_v2(**kwargs)
            for obj in resp.get("Contents") or []:
                key = obj.get("Key")
                lm = obj.get("LastModified")
                if not key or lm is None:
                    continue
                ts = lm.timestamp() if hasattr(lm, "timestamp") else float(lm)
                if ts < cutoff:
                    to_delete.append({"Key": key})
                    if len(to_delete) >= 1000:
                        client.delete_objects(Bucket=bucket, Delete={"Objects": to_delete})
                        deleted += len(to_delete)
                        to_delete = []
            if not resp.get("IsTruncated"):
                break
            token = resp.get("NextContinuationToken")
            if not token:
                break
        if to_delete:
            client.delete_objects(Bucket=bucket, Delete={"Objects": to_delete})
            deleted += len(to_delete)
        if deleted:
            print(f"[handler] pruned {deleted} expired S3 object(s) from {bucket}", flush=True)
    except Exception as exc:
        print(f"[handler] S3 prune skipped/failed: {exc}", flush=True)
    return deleted


def _prune_volume_outputs(max_age_s: int = 86400, s3_cfg: dict[str, str] | None = None) -> None:
    if s3_cfg and s3_cfg.get("endpointUrl"):
        host = urllib.parse.urlparse(s3_cfg["endpointUrl"]).netloc.lower()
        if host.endswith(".runpod.io"):
            _prune_s3_outputs(s3_cfg, max_age_s=max_age_s)
        elif host:
            return
    if VOLUME_READ_ONLY:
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
        "provider": _detect_provider(),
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
        "system": system_telemetry(),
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


def _fill_missing_required_defaults(
    prompt: dict[str, Any],
    object_info: dict[str, Any],
) -> dict[str, Any]:
    """Fill missing scalar required widget inputs using ComfyUI object_info defaults."""
    if not isinstance(object_info, dict) or not object_info:
        return prompt
    for nid, node in prompt.items():
        if not isinstance(node, dict):
            continue
        ct = str(node.get("class_type") or "")
        inputs = node.get("inputs")
        if not isinstance(inputs, dict):
            continue
        req = ((object_info.get(ct) or {}).get("input") or {}).get("required")
        if not isinstance(req, dict):
            continue
        for widget, spec in req.items():
            if widget in inputs:
                continue
            has_default = False
            default_val: Any = None
            if isinstance(spec, list) and len(spec) >= 2 and isinstance(spec[1], dict) and "default" in spec[1]:
                default_val = spec[1]["default"]
                has_default = True
            else:
                choices = _extract_combo_choices(spec)
                if choices:
                    default_val = "None" if "None" in choices else choices[0]
                    has_default = True
            if has_default:
                inputs[widget] = default_val
                print(
                    f"[handler] filled missing required input {ct} (#{nid}).{widget}={default_val!r}",
                    flush=True,
                )
    return prompt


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
            "iviai-server only accepts V2 jobs with a non-empty 'prompt_graph' object "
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

    emit_progress = _make_progress_emitter(job)
    emit_progress({"stage": "preflight", "message": "Validating workflow"}, force=True)

    raw_graph = _validate_v2_prompt_graph(inputs)
    await _ensure_comfy()
    object_info = await _get_cached_object_info()
    _preflight_validate(raw_graph, object_info, check_models=False)
    await asyncio.to_thread(_prune_volume_outputs, s3_cfg=_s3_cfg(job))
    emit_progress({"stage": "uploading_media", "message": "Preparing inputs"}, force=True)
    prompt = await asyncio.to_thread(_patch_v2, raw_graph, inputs)
    prompt = _apply_node_params(prompt, inputs.get("params"))
    try:
        _preflight_validate(prompt, object_info, prep_status=_read_prep_status(), check_models=True)
    except ValueError:
        # Refresh /object_info once in case models finished landing on disk after boot.
        object_info = await _get_cached_object_info(force_refresh=True)
        _preflight_validate(prompt, object_info, prep_status=_read_prep_status(), check_models=True)
    prompt = _fill_missing_required_defaults(prompt, object_info)
    prompt = _clamp_seed_inputs(prompt, object_info)
    prompt = _sync_pixaroma_seed_state(prompt)

    raw_lp = inputs.get("live_preview")
    lp_disabled = raw_lp is False or (isinstance(raw_lp, dict) and raw_lp.get("enabled") is False)
    live_preview_cfg = {"enabled": False} if lp_disabled else (raw_lp if isinstance(raw_lp, dict) else None)
    if not lp_disabled:
        prompt = _inject_live_preview(prompt, live_preview_cfg, object_info)
    preview_reporter = None if lp_disabled else _PreviewReporter(job, emit_progress)

    print(f"[handler] queuing V2 prompt ({len(prompt)} nodes)", flush=True)
    started = time.time()
    global _PROGRESS_CTX, _PREVIEW_CTX, _LIVE_PREVIEW_CFG_CTX
    prev_p, prev_r, prev_c = _PROGRESS_CTX, _PREVIEW_CTX, _LIVE_PREVIEW_CFG_CTX
    _PROGRESS_CTX = emit_progress
    _PREVIEW_CTX = preview_reporter
    _LIVE_PREVIEW_CFG_CTX = live_preview_cfg
    try:
        history = await _queue_and_wait(prompt)
    finally:
        _PROGRESS_CTX = prev_p
        _PREVIEW_CTX = prev_r
        _LIVE_PREVIEW_CFG_CTX = prev_c
    if preview_reporter is not None:
        await preview_reporter.drain()
    print(f"[handler] comfy execution took {time.time() - started:.1f}s", flush=True)
    emit_progress({"stage": "uploading_outputs", "message": "Uploading outputs"}, force=True)
    inline_used = [0]
    outputs, texts = await asyncio.to_thread(_collect_outputs, history, prompt, job, inline_used)
    if not outputs:
        outputs = _collect_new_files(started, job, inline_used)
    print(f"[handler] done — {len(outputs)} output(s)", flush=True)
    return {"outputs": outputs, "texts": texts}


if __name__ == "__main__":
    import runpod  # type: ignore

    threading.Thread(target=_boot_in_bg, daemon=True).start()
    runpod.serverless.start({"handler": handler})
