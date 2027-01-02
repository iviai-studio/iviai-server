#!/usr/bin/env python3
"""Fetch and filter pinned ComfyUI custom nodes from custom-nodes.json (stdlib only)."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ALL_PROFILES: tuple[str, ...] = ("core", "mmh3", "qwen21", "krea2", "pimpmypony", "ltx25")
PROFILE_ALIASES: dict[str, tuple[str, ...]] = {
    "qwen-all": ("qwen21", "krea2", "pimpmypony"),
    "all": ALL_PROFILES,
}


def _validate_dir_name(name: str) -> str:
    if not name or "/" in name or "\\" in name or ".." in name or name.startswith("."):
        raise ValueError(f"Unsafe custom node directory name: {name!r}")
    return name


def load_manifest(path: Path | str) -> dict[str, Any]:
    """Load and lightly validate custom-nodes.json."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("custom-nodes.json must be a JSON object")
    nodes = data.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        raise ValueError("custom-nodes.json must contain a non-empty 'nodes' list")
    for node in nodes:
        if not isinstance(node, dict):
            raise ValueError(f"Invalid node entry: {node!r}")
        _validate_dir_name(str(node.get("dir") or ""))
        repo = str(node.get("repo") or "")
        ref = str(node.get("ref") or "")
        if "/" not in repo or not ref:
            raise ValueError(f"Invalid repo/ref in custom node entry: {node!r}")
    return data


def expand_profile_names(profiles: list[str] | tuple[str, ...] | str | None) -> list[str]:
    """Expand comma-separated or list profile names including qwen-all and all aliases."""
    if profiles is None:
        return []
    raw_items = profiles.split(",") if isinstance(profiles, str) else list(profiles)
    result: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        p = str(item).strip()
        if not p:
            continue
        for expanded in PROFILE_ALIASES.get(p, (p,)):
            if expanded not in seen:
                seen.add(expanded)
                result.append(expanded)
    return result


def select_nodes(
    nodes: list[dict[str, Any]],
    *,
    layer: str | None = None,
    profiles: list[str] | tuple[str, ...] | str | None = None,
    nodes_filter: list[str] | tuple[str, ...] | str | None = None,
    include_enhancer: bool = True,
    include_tensorrt: bool = True,
    include_optional: bool = True,
) -> list[dict[str, Any]]:
    """Filter manifest nodes by layer, profile, explicit directory filter, and capability flags."""
    expanded_profiles = set(expand_profile_names(profiles))
    explicit_dirs: set[str] = set()
    if nodes_filter is not None:
        raw_filter = nodes_filter.split(",") if isinstance(nodes_filter, str) else list(nodes_filter)
        explicit_dirs = {str(x).strip() for x in raw_filter if str(x).strip()}

    selected: list[dict[str, Any]] = []
    for node in nodes:
        node_dir = _validate_dir_name(str(node["dir"]))
        if layer and node.get("layer") != layer:
            continue
        if explicit_dirs and node_dir not in explicit_dirs:
            continue
        if expanded_profiles:
            node_profiles = set(node.get("profiles") or ())
            if not (node_profiles & expanded_profiles):
                continue
        if not include_optional and bool(node.get("optional")):
            continue
        if not include_enhancer and bool(node.get("needs_llama_cpp")):
            continue
        if not include_tensorrt and bool(node.get("needs_tensorrt")):
            continue
        selected.append(node)
    return selected


def fetch_node(
    node: dict[str, Any],
    dest_root: Path | str,
    *,
    skip_existing: bool = False,
    remove_git: bool = True,
) -> Path:
    """Shallow-fetch a single pinned custom node repository into dest_root/<dir>."""
    node_dir = _validate_dir_name(str(node["dir"]))
    repo = str(node["repo"])
    ref = str(node["ref"])
    root = Path(dest_root).resolve()
    dest = (root / node_dir).resolve()
    if dest.parent != root:
        raise ValueError(f"Destination escapes root directory: {dest}")

    if skip_existing and dest.is_dir() and any(dest.iterdir()):
        print(f"Skipping existing {node_dir} ({ref})", flush=True)
        return dest

    print(f"Fetching {repo} ({ref}) -> {node_dir}", flush=True)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)

    url = f"https://github.com/{repo}.git"
    subprocess.run(["git", "-C", str(dest), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(dest), "fetch", "--depth", "1", url, ref], check=True)
    subprocess.run(["git", "-C", str(dest), "checkout", "-q", "FETCH_HEAD"], check=True)

    if remove_git:
        git_dir = dest / ".git"
        if git_dir.exists():
            shutil.rmtree(git_dir)
    return dest


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Fetch pinned ComfyUI custom nodes from custom-nodes.json")
    p.add_argument(
        "--manifest",
        default=str(Path(__file__).resolve().parent / "custom-nodes.json"),
        help="Path to custom-nodes.json",
    )
    p.add_argument("--dest", default="", help="Destination custom_nodes directory")
    p.add_argument("--layer", default="", help="Filter by layer (e.g. core, mmh3_twopass)")
    p.add_argument("--profiles", default="", help="Comma-separated profiles (supports qwen-all, all)")
    p.add_argument("--nodes-filter", default="", help="Comma-separated explicit node directory names")
    p.add_argument("--no-enhancer", action="store_true", help="Exclude nodes requiring llama-cpp-python")
    p.add_argument("--no-tensorrt", action="store_true", help="Exclude nodes requiring TensorRT")
    p.add_argument("--no-optional", action="store_true", help="Exclude nodes marked optional=true")
    p.add_argument("--skip-existing", action="store_true", help="Skip non-empty existing node directories")
    p.add_argument("--keep-git", action="store_true", help="Keep .git metadata in cloned node directories")
    p.add_argument("--list-dirs", action="store_true", help="Print selected node dir names without cloning")
    p.add_argument("--print-comfyui-ref", action="store_true", help="Print comfyui_ref from manifest and exit")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    manifest = load_manifest(args.manifest)

    if args.print_comfyui_ref:
        print(str(manifest.get("comfyui_ref") or ""))
        return 0

    selected = select_nodes(
        manifest["nodes"],
        layer=args.layer or None,
        profiles=args.profiles or None,
        nodes_filter=args.nodes_filter or None,
        include_enhancer=not args.no_enhancer,
        include_tensorrt=not args.no_tensorrt,
        include_optional=not args.no_optional,
    )

    if args.list_dirs:
        for node in selected:
            print(node["dir"])
        return 0

    if not args.dest:
        print("error: --dest is required unless --list-dirs or --print-comfyui-ref is set", file=sys.stderr)
        return 2

    dest_root = Path(args.dest)
    dest_root.mkdir(parents=True, exist_ok=True)
    for node in selected:
        fetch_node(
            node,
            dest_root,
            skip_existing=args.skip_existing,
            remove_git=not args.keep_git,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
