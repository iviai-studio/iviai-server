"""Tests for update-models.sh granular filtering, TRT auto-skip, PREP_STATUS, and colab-bootstrap.sh syntax."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UPDATE_SCRIPT = ROOT / "update-models.sh"
BOOTSTRAP_SCRIPT = ROOT / "colab-bootstrap.sh"


def _run_update(args: list[str], *, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("MODEL_PROFILES", None)
    env.pop("INCLUDE_FILES", None)
    env.pop("SKIP_TRT", None)
    env.pop("VOL_ROOT", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["bash", str(UPDATE_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def _make_fake_nvidia_smi(bin_dir: Path, compute_cap: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "nvidia-smi"
    exe.write_text(f"#!/usr/bin/env bash\necho '{compute_cap}'\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return exe


def test_shell_scripts_syntax() -> None:
    for script in (UPDATE_SCRIPT, BOOTSTRAP_SCRIPT):
        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, f"{script.name}: {res.stderr}"


def test_include_files_csv_filters_exact_entries(tmp_path: Path) -> None:
    csv_spec = (
        "diffusion_models/qwen_image_2.1_turbo_int8_convrot.safetensors,"
        "vae/qwen_image_2.1_vae_bf16.safetensors"
    )
    res = _run_update([
        "--local", "--no-install", "--no-gc", "--dry-run",
        "--vol-root", str(tmp_path),
        "--profiles", "qwen21",
        "--include-files", csv_spec,
    ])
    assert res.returncode == 0, res.stderr + res.stdout
    assert "MISSING  diffusion_models/qwen_image_2.1_turbo_int8_convrot.safetensors" in res.stdout
    assert "MISSING  vae/qwen_image_2.1_vae_bf16.safetensors" in res.stdout
    assert "qwen3-vl-8b-heretic-1.3.0-int8convrot.safetensors" not in res.stdout
    assert "elusarcas-qwen2-1-detailer-v1.safetensors" not in res.stdout
    assert '"total":2' in res.stdout


def test_include_files_from_file_with_comments_and_tsv(tmp_path: Path) -> None:
    inc_file = tmp_path / "selected.txt"
    inc_file.write_text(
        "# Selected subset\n"
        "\n"
        "vae_approx\ttaesd_decoder.pth\n"
        "vae/qwen_image_2.1_vae_bf16.safetensors\n",
        encoding="utf-8",
    )
    # Without --profiles, --include-files defaults to 'all' so entries span core + qwen21
    res = _run_update([
        "--local", "--no-install", "--no-gc", "--dry-run",
        "--vol-root", str(tmp_path),
        "--include-files", str(inc_file),
    ])
    assert res.returncode == 0, res.stderr + res.stdout
    assert "MISSING  vae_approx/taesd_decoder.pth" in res.stdout
    assert "MISSING  vae/qwen_image_2.1_vae_bf16.safetensors" in res.stdout
    assert '"total":2' in res.stdout


def test_skip_trt_omits_trt_engines_and_keeps_onnx_and_vae_approx(tmp_path: Path) -> None:
    res = _run_update([
        "--local", "--no-install", "--no-gc", "--dry-run", "--skip-trt",
        "--vol-root", str(tmp_path),
        "--profiles", "core",
    ])
    assert res.returncode == 0, res.stderr + res.stdout
    assert "[SKIP-TRT] skipped tensorrt/rife/" in res.stdout
    assert "[SKIP-TRT] skipped tensorrt/upscaler/" in res.stdout
    assert "MISSING  onnx/rife425_ensemble_False_scale_1_sim.onnx" in res.stdout
    assert "MISSING  vae_approx/taesd_decoder.pth" in res.stdout
    assert "MISSING  tensorrt/rife/" not in res.stdout
    assert "MISSING  tensorrt/upscaler/" not in res.stdout


def test_skip_trt_auto_respects_gpu_compute_cap(tmp_path: Path) -> None:
    # Ada L4 (sm_89) -> should skip .trt
    bin_l4 = tmp_path / "bin_l4"
    _make_fake_nvidia_smi(bin_l4, "8.9")
    res_l4 = _run_update(
        ["--local", "--no-install", "--no-gc", "--dry-run", "--skip-trt-auto", "--vol-root", str(tmp_path), "--profiles", "core"],
        env_extra={"PATH": f"{bin_l4}:{os.environ['PATH']}"},
    )
    assert res_l4.returncode == 0, res_l4.stderr + res_l4.stdout
    assert "skipping .trt entries" in res_l4.stdout
    assert "MISSING  tensorrt/rife/" not in res_l4.stdout

    # Blackwell RTX PRO 6000 (sm_120) -> should retain .trt
    bin_bw = tmp_path / "bin_bw"
    _make_fake_nvidia_smi(bin_bw, "12.0")
    res_bw = _run_update(
        ["--local", "--no-install", "--no-gc", "--dry-run", "--skip-trt-auto", "--vol-root", str(tmp_path), "--profiles", "core"],
        env_extra={"PATH": f"{bin_bw}:{os.environ['PATH']}"},
    )
    assert res_bw.returncode == 0, res_bw.stderr + res_bw.stdout
    assert "keeping .trt entries" in res_bw.stdout
    assert "MISSING  tensorrt/rife/" in res_bw.stdout


def test_missing_only_live_writes_granular_prep_status_and_guards_prune(tmp_path: Path) -> None:
    vol_root = tmp_path / "colab_vol"
    vae_file = vol_root / "models" / "vae_approx" / "taesd_decoder.pth"
    vae_file.parent.mkdir(parents=True, exist_ok=True)
    vae_file.write_bytes(b"a" * 1234)

    unrelated = vol_root / "models" / "loras" / "keep_me.safetensors"
    unrelated.parent.mkdir(parents=True, exist_ok=True)
    unrelated.write_bytes(b"keep")

    prep_status = tmp_path / "comfy-prep.status.json"
    res = _run_update(
        [
            "--local", "--no-install", "--no-gc", "--missing-only", "--prune-models",
            "--vol-root", str(vol_root),
            "--profiles", "core",
            "--include-files", "vae_approx/taesd_decoder.pth",
        ],
        env_extra={"PREP_STATUS": str(prep_status)},
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert "skipping --prune-models because --include-files is active" in res.stderr
    assert unrelated.is_file(), "Prune guard must prevent deleting unrelated models during partial sync"

    status = json.loads(prep_status.read_text(encoding="utf-8"))
    assert status["status"] == "ok"
    assert status["stage"] == "ready"
    assert status["vol_root"] == str(vol_root)
    assert status["file_count"] == 1
    assert status["file_index"] == 1
    assert status["downloaded_bytes"] == 1234
    assert status["total_bytes"] == 1234
