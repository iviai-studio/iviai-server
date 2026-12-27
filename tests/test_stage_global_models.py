import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import stage_global_models as stager  # noqa: E402


def test_expand_profiles_and_dedup():
    assert stager.expand_profiles("core,qwen-all,core") == [
        "core",
        "qwen21",
        "krea2",
        "pimpmypony",
    ]


def test_stage_models_copies_skips_and_writes_prep_status(tmp_path):
    vol_root = tmp_path / "global_vol"
    local_dir = tmp_path / "local_models"
    manifests_dir = tmp_path / "manifests"
    prep_path = tmp_path / "comfy-prep.status.json"

    (vol_root / "models" / "diffusion_models").mkdir(parents=True)
    (vol_root / "models" / "vae").mkdir(parents=True)
    manifests_dir.mkdir(parents=True)

    f1 = vol_root / "models" / "diffusion_models" / "model_a.safetensors"
    f2 = vol_root / "models" / "vae" / "vae_b.safetensors"
    f1.write_bytes(b"A" * (256 * 1024))
    f2.write_bytes(b"B" * (128 * 1024))

    (manifests_dir / "qwen21.txt").write_text(
        "diffusion_models\tmodel_a.safetensors\thttps://example.com/a\n"
        "vae\tvae_b.safetensors\thttps://example.com/b\n"
        "loras\tmissing_c.safetensors\thttps://example.com/c\n",
        encoding="utf-8",
    )

    res1 = stager.stage_models(
        global_vol_root=vol_root,
        local_models_dir=local_dir,
        profiles_str="qwen21",
        manifests_dir=manifests_dir,
        prep_status_path=prep_path,
        workers=4,
        slice_mb=1,
        chunk_mb=1,
    )
    assert res1["status"] == "ok"
    assert res1["downloaded"] == 2
    assert res1["skipped"] == 0
    assert res1["missing"] == 1
    assert res1["failed"] == 0
    assert res1["overall_pct"] == 100
    assert res1["bytes_copied"] == res1["bytes_total"]
    assert (local_dir / "diffusion_models" / "model_a.safetensors").read_bytes() == b"A" * (256 * 1024)
    assert (local_dir / "vae" / "vae_b.safetensors").read_bytes() == b"B" * (128 * 1024)
    assert not (local_dir / "diffusion_models" / "model_a.safetensors.tmp").exists()

    prep_json = json.loads(prep_path.read_text(encoding="utf-8"))
    assert prep_json["status"] == "ok"
    assert prep_json["mode"] == "global_stage"

    # Second run should be idempotent (all present files skipped)
    res2 = stager.stage_models(
        global_vol_root=vol_root,
        local_models_dir=local_dir,
        profiles_str="qwen21",
        manifests_dir=manifests_dir,
        prep_status_path=prep_path,
        workers=4,
    )
    assert res2["status"] == "ok"
    assert res2["downloaded"] == 0
    assert res2["skipped"] == 2
    assert res2["missing"] == 1
