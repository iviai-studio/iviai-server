"""Tests for modular model manifests, deprecated list, and profile alias expansion."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import handler as worker  # noqa: E402

EXPECTED_PROFILES = ("core", "mmh3", "qwen21", "krea2", "pimpmypony", "ltx25")

SUPPORTED_MODEL_SUBDIRS = {
    "checkpoints",
    "diffusion_models",
    "unet",
    "loras",
    "vae",
    "text_encoders",
    "clip_projections",
    "latent_upscale_models",
    "LLM",
    "LLM/GGUF",
    "clip",
    "clip_vision",
    "vae_approx",
    "ultralytics/bbox",
    "ultralytics/segm",
    "sams",
    "upscale_models",
    "frame_interpolation",
    "tensorrt",
    "tensorrt/rife",
    "tensorrt/upscaler",
    "onnx",
    "onnx/rife",
}


def test_all_expected_manifests_exist_and_are_valid_tsv():
    manifests_dir = ROOT / "manifests"
    for profile in EXPECTED_PROFILES:
        path = manifests_dir / f"{profile}.txt"
        assert path.is_file(), f"Missing manifest: {path}"
        seen = set()
        entries = 0
        for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parts = raw.split("\t")
            assert len(parts) == 3, f"{path.name}:{lineno} expected 3 TSV columns, got {len(parts)}"
            subdir, filename, url = parts
            assert subdir in SUPPORTED_MODEL_SUBDIRS, f"{path.name}:{lineno} unsupported subdir '{subdir}'"
            assert filename and "/" not in filename, f"{path.name}:{lineno} invalid filename '{filename}'"
            assert url.startswith("https://"), f"{path.name}:{lineno} URL must start with https://"
            key = (subdir, filename)
            assert key not in seen, f"{path.name}:{lineno} duplicate entry {key}"
            seen.add(key)
            entries += 1
        assert entries > 0, f"{path.name} has no active entries"


def test_models_deprecated_is_valid_tsv():
    dep_path = ROOT / "models-deprecated.txt"
    assert dep_path.is_file()
    for lineno, raw in enumerate(dep_path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = raw.split("\t")
        assert len(parts) == 2, f"models-deprecated.txt:{lineno} expected 2 TSV columns, got {len(parts)}"
        subdir, filename = parts
        assert subdir and filename


def test_active_manifests_do_not_collide_with_deprecated():
    """Active manifest entries must never appear in models-deprecated.txt.

    Otherwise populate-volume.sh would delete and re-download the file on every boot,
    or skip replacing an older file that shares a generic filename (e.g. mmproj-BF16.gguf).
    """
    dep_path = ROOT / "models-deprecated.txt"
    deprecated = set()
    for raw in dep_path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        subdir, filename = raw.split("\t")
        deprecated.add((subdir, filename))

    manifests_dir = ROOT / "manifests"
    collisions = []
    for profile in EXPECTED_PROFILES:
        path = manifests_dir / f"{profile}.txt"
        for raw in path.read_text(encoding="utf-8").splitlines():
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            subdir, filename, _ = raw.split("\t")
            if (subdir, filename) in deprecated:
                collisions.append((profile, subdir, filename))

    assert not collisions, f"Active manifest entries collide with models-deprecated.txt: {collisions}"


def test_active_profiles_default_and_aliases():
    assert worker.active_profiles() == ["core", "mmh3"]
    assert worker.active_profiles("core,qwen-all") == ["core", "qwen21", "krea2", "pimpmypony"]
    assert worker.active_profiles("core, qwen21, qwen-all, core") == [
        "core",
        "qwen21",
        "krea2",
        "pimpmypony",
    ]
