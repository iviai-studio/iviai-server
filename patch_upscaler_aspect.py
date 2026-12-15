"""Patch ComfyUI-Upscaler-TensorRT-Auto/utilities.py to preserve aspect ratio.

Upstream `get_final_resolutions` excludes preset targets ("HD", "FHD", "1080p",
"2k", "2K", "4k", "4K") from portrait orientation swapping, forcing portrait
inputs into landscape 16:9 boxes. This script replaces `get_final_resolutions`
with an aspect-ratio-preserving implementation that rounds to even dimensions
for yuv420p video encoding.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PATCH_MARKER = "# patched: preserve aspect ratio"

REPLACEMENT_FUNC = '''def get_final_resolutions(width, height, resize_to, upscale_factor=4):
    # patched: preserve aspect ratio for preset targets (HD, 1080p, 2K, 4K)
    presets = {
        "HD": (1280, 720),
        "FHD": (1920, 1080),
        "1080p": (1920, 1080),
        "2k": (2560, 1440),
        "2K": (2560, 1440),
        "4k": (3840, 2160),
        "4K": (3840, 2160),
    }
    if resize_to == "none":
        return (int(width * upscale_factor), int(height * upscale_factor))
    if resize_to not in presets:
        resize_factor = float(resize_to.split('x')[0])
        return (int(width * resize_factor), int(height * resize_factor))

    long_edge, short_edge = presets[resize_to]
    if width >= height:
        box_w, box_h = long_edge, short_edge
    else:
        box_w, box_h = short_edge, long_edge

    scale = min(box_w / width, box_h / height)
    final_width = max(2, int(round(width * scale / 2)) * 2)
    final_height = max(2, int(round(height * scale / 2)) * 2)
    return (final_width, final_height)'''

_FUNC_PATTERN = re.compile(
    r"^def get_final_resolutions\b.*?(?=\n(?:def |class )|\Z)",
    re.MULTILINE | re.DOTALL,
)


def patch_file(path: Path) -> bool:
    """Patch `utilities.py` in place. Returns True if modified, False if already patched."""
    text = path.read_text(encoding="utf-8")
    if PATCH_MARKER in text:
        return False

    new_text, count = _FUNC_PATTERN.subn(REPLACEMENT_FUNC, text, count=1)
    if count == 0:
        raise RuntimeError(f"Could not find 'def get_final_resolutions(' in {path}")

    path.write_text(new_text, encoding="utf-8")
    return True


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <path/to/utilities.py>", file=sys.stderr)
        return 2
    target = Path(sys.argv[1])
    changed = patch_file(target)
    status = "patched" if changed else "already patched"
    print(f"patch_upscaler_aspect: {status} ({target})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
