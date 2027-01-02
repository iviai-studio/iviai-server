"""Tests for custom-nodes.json SSoT, fetch_custom_nodes.py filtering, and Dockerfile parity."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fetch_custom_nodes as fcn  # noqa: E402

ALLOWED_LAYERS = {"core", "mmh3_twopass"}
ALLOWED_PROFILES = set(fcn.ALL_PROFILES)


def test_custom_nodes_manifest_schema_and_uniqueness() -> None:
    data = fcn.load_manifest(ROOT / "custom-nodes.json")
    assert data["schema_version"] == 1
    assert isinstance(data["comfyui_ref"], str) and data["comfyui_ref"]

    nodes = data["nodes"]
    assert len(nodes) == 19

    seen_dirs: set[str] = set()
    for entry in nodes:
        d = entry["dir"]
        assert d not in seen_dirs, f"Duplicate dir {d!r}"
        seen_dirs.add(d)
        assert entry["layer"] in ALLOWED_LAYERS
        assert "/" in entry["repo"] and not entry["repo"].startswith("/")
        assert isinstance(entry["ref"], str) and len(entry["ref"]) >= 4
        profiles = entry.get("profiles") or []
        assert profiles, f"Node {d!r} missing profiles"
        assert set(profiles).issubset(ALLOWED_PROFILES), f"Unknown profiles for {d!r}: {profiles}"


def test_dockerfile_uses_custom_nodes_ssot() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY custom-nodes.json /opt/serverless/custom-nodes.json" in text
    assert "COPY fetch_custom_nodes.py /opt/serverless/fetch_custom_nodes.py" in text
    assert "fetch_custom_nodes.py" in text
    assert "--layer core" in text
    assert "--layer mmh3_twopass" in text
    assert "COPY colab-bootstrap.sh /opt/serverless/colab-bootstrap.sh" in text
    # Ensure no inline 'dl <owner> <repo>' definitions remain in Dockerfile
    assert not re.search(r"^\s*dl\s+\S+\s+\S+\s+\S+", text, re.MULTILINE)


def test_select_nodes_filters_by_layer_profile_and_flags() -> None:
    nodes = fcn.load_manifest(ROOT / "custom-nodes.json")["nodes"]

    core = fcn.select_nodes(nodes, layer="core")
    twopass = fcn.select_nodes(nodes, layer="mmh3_twopass")
    assert len(core) == 17
    assert len(twopass) == 2

    qwen21 = {n["dir"] for n in fcn.select_nodes(nodes, profiles="qwen21")}
    assert {"ComfyUI-Pixaroma", "ComfyUI-TagForge", "ComfyUI-QwenVL-Mod"}.issubset(qwen21)
    assert "ComfyUI-RIFE-TensorRT-Auto" not in qwen21
    assert "comfyui-krea2edit" not in qwen21

    qwen21_no_enh = {n["dir"] for n in fcn.select_nodes(nodes, profiles="qwen21", include_enhancer=False)}
    assert "ComfyUI-QwenVL-Mod" not in qwen21_no_enh

    krea2 = {n["dir"] for n in fcn.select_nodes(nodes, profiles=["krea2"])}
    assert "comfyui-krea2edit" in krea2

    pmp = {n["dir"] for n in fcn.select_nodes(nodes, profiles="pimpmypony")}
    assert {"ComfyUI-Impact-Pack", "ComfyUI-Impact-Subpack", "ComfyUI-Easy-Use"}.issubset(pmp)

    mmh3_all = {n["dir"] for n in fcn.select_nodes(nodes, profiles="mmh3")}
    assert "ComfyUI-RIFE-TensorRT-Auto" in mmh3_all
    assert "ComfyUI-Upscaler-TensorRT-Auto" in mmh3_all
    assert "Comfyui_Minimax_h3_latent_Upscaler" in mmh3_all

    mmh3_no_trt = {n["dir"] for n in fcn.select_nodes(nodes, profiles="mmh3", include_tensorrt=False)}
    assert "ComfyUI-RIFE-TensorRT-Auto" not in mmh3_no_trt
    assert "ComfyUI-Upscaler-TensorRT-Auto" not in mmh3_no_trt
    assert "Comfyui_Minimax_h3_latent_Upscaler" in mmh3_no_trt

    qwen_all = {n["dir"] for n in fcn.select_nodes(nodes, profiles="qwen-all")}
    assert "comfyui-krea2edit" in qwen_all
    assert "ComfyUI-Impact-Pack" in qwen_all

    all_nodes = fcn.select_nodes(nodes, profiles="all")
    assert len(all_nodes) == 19

    no_opt = {n["dir"] for n in fcn.select_nodes(nodes, include_optional=False)}
    assert "ComfyUI-QwenVL-Mod" not in no_opt
    assert "ComfyUI-HuggingFace" not in no_opt
    assert "ComfyUI-RIFE-TensorRT-Auto" not in no_opt
    assert "ComfyUI-Pixaroma" in no_opt

    filtered = [n["dir"] for n in fcn.select_nodes(nodes, nodes_filter="ComfyUI-Pixaroma,rgthree-comfy")]
    assert filtered == ["ComfyUI-Pixaroma", "rgthree-comfy"]


def test_validate_dir_name_blocks_traversal() -> None:
    with pytest.raises(ValueError):
        fcn._validate_dir_name("../escape")
    with pytest.raises(ValueError):
        fcn._validate_dir_name("a/b")
    with pytest.raises(ValueError):
        fcn._validate_dir_name(".hidden")


def test_comfyui_ref_parity_with_sibling_base_repo() -> None:
    base_env = ROOT.parent / "iviai-server-base" / "runtime-versions.env"
    if not base_env.is_file():
        pytest.skip("Sibling iviai-server-base repo not present")
    match = re.search(r'^COMFYUI_REF="([^"]+)"$', base_env.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, "COMFYUI_REF not found in iviai-server-base/runtime-versions.env"
    data = fcn.load_manifest(ROOT / "custom-nodes.json")
    assert data["comfyui_ref"] == match.group(1)
