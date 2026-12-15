"""Unit tests for patch_upscaler_aspect.py."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import patch_upscaler_aspect  # noqa: E402

UPSTREAM_SNIPPET = '''import logging

def helper_before():
    return True

def get_final_resolutions(width, height, resize_to, upscale_factor=4):
    final_width = None
    final_height = None
    aspect_ratio = float(width/height)

    match resize_to:
        case "HD":
            final_width = 1280
            final_height = 720
        case "FHD" | "1080p":
            final_width = 1920
            final_height = 1080
        case "2k" | "2K":
            final_width = 2560
            final_height = 1440
        case "4k" | "4K":
            final_width = 3840
            final_height = 2160
        case "none":
            final_width = width*upscale_factor
            final_height = height*upscale_factor
        case _:
            resize_factor = float(resize_to.split('x')[0])
            final_width = width*resize_factor
            final_height = height*resize_factor

    if aspect_ratio == 1.0:
        final_width = final_height

    if aspect_ratio < 1.0 and resize_to not in ("none", "1x", "1.5x", "2x", "2.5x", "3x", "3.5x", "4x", "5x", "6x", "7x", "8x", "9x", "10x", "HD", "FHD", "1080p", "2k", "2K", "4k", "4K"):
        temp = final_width
        final_width = final_height
        final_height = temp

    return (int(final_width), int(final_height))
'''


def _load_patched_fn(tmp_path: Path):
    target = tmp_path / "utilities.py"
    target.write_text(UPSTREAM_SNIPPET, encoding="utf-8")
    assert patch_upscaler_aspect.patch_file(target) is True
    # Idempotent on second run
    assert patch_upscaler_aspect.patch_file(target) is False

    ns: dict = {}
    exec(target.read_text(encoding="utf-8"), ns)
    assert ns["helper_before"]() is True
    return ns["get_final_resolutions"]


def test_patch_missing_function_raises(tmp_path: Path):
    target = tmp_path / "utilities.py"
    target.write_text("def something_else():\n    pass\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="get_final_resolutions"):
        patch_upscaler_aspect.patch_file(target)


@pytest.mark.parametrize(
    "width,height,resize_to,upscale_factor,expected",
    [
        (1152, 2048, "2K", 4, (1440, 2560)),
        (768, 1344, "2K", 4, (1440, 2520)),
        (768, 1344, "1080p", 4, (1080, 1890)),
        (768, 1344, "4K", 4, (2160, 3780)),
        (1280, 720, "2K", 4, (2560, 1440)),
        (1344, 768, "2K", 4, (2520, 1440)),
        (1024, 1024, "2K", 4, (1440, 1440)),
        (864, 1184, "2K", 4, (1440, 1974)),
        (1536, 672, "2K", 4, (2560, 1120)),
        (768, 1344, "2x", 4, (1536, 2688)),
        (768, 1344, "none", 2, (1536, 2688)),
    ],
)
def test_get_final_resolutions_preserves_aspect_ratio(
    tmp_path: Path, width, height, resize_to, upscale_factor, expected
):
    fn = _load_patched_fn(tmp_path)
    out_w, out_h = fn(width, height, resize_to, upscale_factor)
    assert (out_w, out_h) == expected
    assert out_w % 2 == 0 and out_h % 2 == 0
