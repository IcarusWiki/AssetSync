"""Content hash of an image's visible pixels, and how close two images look.

Exporters disagree about the colour stored under fully transparent pixels (FModel and
Ue4Export produce different bytes for the same icon), so those are zeroed before hashing.
Two images get the same hash exactly when every visible pixel is identical.
"""

from __future__ import annotations

import hashlib
import io
import math
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

# PSNR given to images whose visible pixels are identical.
IDENTICAL_DB = 99.0


def _visible(source: Path | bytes) -> Image.Image:
    data = source if isinstance(source, bytes) else Path(source).read_bytes()
    with Image.open(io.BytesIO(data)) as im:
        rgba = im.convert("RGBA")
    visible = rgba.getchannel("A").point(lambda a: 255 if a else 0)
    return Image.composite(rgba, Image.new("RGBA", rgba.size, (0, 0, 0, 0)), visible)


def pixel_hash(source: Path | bytes) -> str:
    normalized = _visible(source)
    width, height = normalized.size
    digest = hashlib.sha256(f"{width}x{height}:".encode())
    digest.update(normalized.tobytes())
    return digest.hexdigest()


def psnr(a: Path | bytes, b: Path | bytes) -> float:
    """Peak signal-to-noise ratio (dB) between two images' visible RGBA pixels; 0 if sizes differ.

    Re-encoding the same art (a new texture compressor) lands around 40-60 dB; redrawn
    art lands well below 30.
    """
    x, y = _visible(a), _visible(b)
    if x.size != y.size:
        return 0.0
    sums = ImageStat.Stat(ImageChops.difference(x, y)).sum2
    mse = sum(sums) / (x.size[0] * x.size[1] * 4)
    return IDENTICAL_DB if mse == 0 else min(IDENTICAL_DB, 10 * math.log10(255**2 / mse))
