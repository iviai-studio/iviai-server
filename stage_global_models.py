"""Parallel chunked model stager from RunPod Global Volume (FUSE) to local NVMe.

Reads TSV manifests for the requested ``MODEL_PROFILES``, copies each present
file from ``GLOBAL_VOL_ROOT/models`` to ``LOCAL_MODELS_DIR`` using atomic
``.tmp`` staging and multi-threaded ``pread``/``pwrite`` slices (64 MB default),
and emits ``PREP_STATUS`` JSON + ``[IVIAI_EVENT]`` lines for live monitoring.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

PROFILE_ALIASES: dict[str, tuple[str, ...]] = {
    "qwen-all": ("qwen21", "krea2", "pimpmypony"),
}


def expand_profiles(profiles_str: str | None) -> list[str]:
    """Expand profile aliases (e.g. qwen-all) and deduplicate in order."""
    raw = (profiles_str or "core,mmh3").strip()
    out: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        name = part.strip()
        if not name:
            continue
        for exp in PROFILE_ALIASES.get(name, (name,)):
            if exp not in seen:
                seen.add(exp)
                out.append(exp)
    return out


def collect_manifest_entries(profiles: list[str], manifests_dir: Path) -> list[tuple[str, str]]:
    """Return deduplicated (subdir, filename) pairs from manifest TSV files."""
    entries: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for prof in profiles:
        mpath = manifests_dir / f"{prof}.txt"
        if not mpath.is_file():
            print(f"[stage] WARNING: manifest not found: {mpath}", flush=True)
            continue
        for raw_line in mpath.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            subdir, filename = parts[0].strip().strip("/"), parts[1].strip()
            if not subdir or not filename:
                continue
            key = (subdir, filename)
            if key not in seen:
                seen.add(key)
                entries.append(key)
    return entries


def _write_prep_status(prep_path: Path, payload: dict[str, Any]) -> None:
    prep_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = prep_path.with_suffix(prep_path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, prep_path)


def _emit_event(payload: dict[str, Any]) -> None:
    print(f"[IVIAI_EVENT] {json.dumps(payload, ensure_ascii=False)}", flush=True)


def stage_models(
    *,
    global_vol_root: str | Path | None = None,
    local_models_dir: str | Path | None = None,
    profiles_str: str | None = None,
    manifests_dir: str | Path | None = None,
    prep_status_path: str | Path | None = None,
    workers: int | None = None,
    slice_mb: int | None = None,
    chunk_mb: int | None = None,
) -> dict[str, Any]:
    """Copy manifest models from Global Volume to local NVMe in parallel."""
    vol_root = Path(global_vol_root or os.environ.get("GLOBAL_VOL_ROOT") or "/mnt/global-volume")
    local_dir = Path(local_models_dir or os.environ.get("LOCAL_MODELS_DIR") or "/opt/local-models")
    m_dir = Path(manifests_dir or os.environ.get("MANIFESTS_DIR") or "/opt/serverless/manifests")
    prep_path = Path(prep_status_path or os.environ.get("PREP_STATUS") or "/tmp/comfy-prep.status.json")

    max_workers = max(1, int(workers if workers is not None else (os.environ.get("STAGE_WORKERS") or "8")))
    slice_bytes = max(1, int(slice_mb if slice_mb is not None else (os.environ.get("STAGE_SLICE_MB") or "64"))) * 1024 * 1024
    chunk_bytes = max(64 * 1024, int(chunk_mb if chunk_mb is not None else (os.environ.get("STAGE_CHUNK_MB") or "8")) * 1024 * 1024)

    profiles = expand_profiles(profiles_str if profiles_str is not None else os.environ.get("MODEL_PROFILES", "core,mmh3"))
    entries = collect_manifest_entries(profiles, m_dir)
    src_models_root = vol_root / "models"
    local_dir.mkdir(parents=True, exist_ok=True)

    to_copy: list[tuple[str, Path, Path, int]] = []
    skipped = 0
    missing = 0
    bytes_total = 0

    for subdir, filename in entries:
        rel = f"{subdir}/{filename}"
        src = src_models_root / subdir / filename
        dst = local_dir / subdir / filename
        if not src.is_file():
            print(f"[stage] MISSING on Global Volume: {rel}", flush=True)
            missing += 1
            continue
        sz = src.stat().st_size
        if dst.is_file() and dst.stat().st_size == sz:
            skipped += 1
            bytes_total += sz
            continue
        bytes_total += sz
        to_copy.append((rel, src, dst, sz))

    total = len(entries)
    if total == 0 or (len(to_copy) == 0 and skipped == 0):
        err_msg = f"No models found on Global Volume ({src_models_root}) for profiles={','.join(profiles)}"
        fail_status = {
            "status": "error",
            "mode": "global_stage",
            "vol_root": str(vol_root),
            "local_models_dir": str(local_dir),
            "total": total,
            "downloaded": 0,
            "skipped": skipped,
            "failed": 0,
            "missing": missing,
            "overall_pct": 0,
            "current_file": None,
            "bytes_copied": 0,
            "bytes_total": 0,
            "speed_mb_s": 0.0,
            "elapsed_s": 0.0,
            "error": err_msg,
        }
        _write_prep_status(prep_path, fail_status)
        print(f"[stage] ERROR: {err_msg}", flush=True)
        return fail_status

    t0 = time.monotonic()
    bytes_copied = sum(
        (local_dir / s / f).stat().st_size
        for s, f in entries
        if (local_dir / s / f).is_file() and any(True for _ in [1])
    )
    # Only count skipped bytes toward initial progress if we actually skipped files
    bytes_copied = bytes_total - sum(sz for _, _, _, sz in to_copy)
    downloaded = 0
    failed = 0
    current_file: str | None = to_copy[0][0] if to_copy else None
    lock = threading.Lock()
    last_flush = [0.0]

    def _snapshot(status_str: str, *, error: str | None = None, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and (now - last_flush[0]) < 1.0:
            return {}
        last_flush[0] = now
        elapsed = max(0.001, now - t0)
        pct = 100 if bytes_total == 0 else min(100, int((bytes_copied * 100) / bytes_total))
        copied_delta = bytes_copied - (bytes_total - sum(sz for _, _, _, sz in to_copy))
        speed_mb_s = round((max(0, copied_delta) / (1024 * 1024)) / elapsed, 2)
        snap = {
            "status": status_str,
            "mode": "global_stage",
            "vol_root": str(vol_root),
            "local_models_dir": str(local_dir),
            "total": total,
            "downloaded": downloaded,
            "skipped": skipped,
            "failed": failed,
            "missing": missing,
            "overall_pct": pct,
            "current_file": current_file,
            "bytes_copied": bytes_copied,
            "bytes_total": bytes_total,
            "speed_mb_s": speed_mb_s,
            "elapsed_s": round(elapsed, 2),
            "error": error,
        }
        _write_prep_status(prep_path, snap)
        return snap

    _emit_event({"event": "start", "total": total, "profiles": ",".join(profiles), "mode": "global_stage"})
    _snapshot("running", force=True)

    use_pread = hasattr(os, "pread") and hasattr(os, "pwrite")
    remaining_slices: dict[str, int] = {}
    file_failed: dict[str, bool] = {}
    tasks: list[tuple[str, Path, Path, int, int, int]] = []

    for rel, src, dst, sz in to_copy:
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(dst.suffix + ".tmp")
        if use_pread and sz >= slice_bytes:
            with open(tmp, "wb") as f:
                f.truncate(sz)
            n_slices = (sz + slice_bytes - 1) // slice_bytes
            remaining_slices[rel] = n_slices
            for off in range(0, sz, slice_bytes):
                tasks.append((rel, src, tmp, off, min(slice_bytes, sz - off), sz))
        else:
            remaining_slices[rel] = 1
            tasks.append((rel, src, tmp, 0, sz, -1))

    def _run_task(item: tuple[str, Path, Path, int, int, int]) -> None:
        nonlocal bytes_copied, downloaded, failed, current_file
        rel, src, tmp, off, length, full_sz = item
        try:
            if full_sz >= 0 and use_pread:
                fd_in = os.open(src, os.O_RDONLY)
                fd_out = os.open(tmp, os.O_WRONLY)
                try:
                    pos = 0
                    while pos < length:
                        n = min(chunk_bytes, length - pos)
                        data = os.pread(fd_in, n, off + pos)
                        if not data:
                            break
                        os.pwrite(fd_out, data, off + pos)
                        pos += len(data)
                        with lock:
                            bytes_copied += len(data)
                            current_file = rel
                            _snapshot("running")
                finally:
                    os.close(fd_in)
                    os.close(fd_out)
            else:
                with open(src, "rb") as fin, open(tmp, "wb") as fout:
                    while True:
                        buf = fin.read(chunk_bytes)
                        if not buf:
                            break
                        fout.write(buf)
                        with lock:
                            bytes_copied += len(buf)
                            current_file = rel
                            _snapshot("running")
                    fout.flush()
                    os.fsync(fout.fileno())
        except Exception as exc:
            with lock:
                file_failed[rel] = True
                print(f"[stage] ERROR copying {rel}: {exc}", flush=True)
        finally:
            with lock:
                rem = remaining_slices.get(rel, 1) - 1
                remaining_slices[rel] = rem
                if rem == 0:
                    final_dst = tmp.with_name(tmp.name[:-4]) if tmp.name.endswith(".tmp") else tmp
                    if file_failed.get(rel):
                        failed += 1
                        tmp.unlink(missing_ok=True)
                    else:
                        os.replace(tmp, final_dst)
                        downloaded += 1
                        _emit_event({
                            "event": "progress",
                            "index": downloaded + skipped,
                            "total": total,
                            "downloaded": downloaded,
                            "skipped": skipped,
                            "failed": failed,
                            "file": rel,
                        })
                    _snapshot("running", force=True)

    if tasks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            list(pool.map(_run_task, tasks))

    final_status_str = "ok" if failed == 0 else "error"
    final_err = f"{failed} file(s) failed during staging" if failed else None
    current_file = None
    final_snap = _snapshot(final_status_str, error=final_err, force=True)
    _emit_event({
        "event": "done",
        "status": final_status_str,
        "downloaded": downloaded,
        "skipped": skipped,
        "failed": failed,
        "missing": missing,
        "elapsed_s": final_snap.get("elapsed_s", 0.0),
        "speed_mb_s": final_snap.get("speed_mb_s", 0.0),
    })
    if failed == 0:
        print(
            f"IVIAI_POPULATE_DONE:ok staged={downloaded} skipped={skipped} missing={missing} "
            f"total_gb={bytes_total / 1e9:.2f} elapsed_s={final_snap.get('elapsed_s', 0.0)} "
            f"speed_mb_s={final_snap.get('speed_mb_s', 0.0)}",
            flush=True,
        )
    return final_snap


def main() -> int:
    res = stage_models()
    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
