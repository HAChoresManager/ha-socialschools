"""Resizing the photos of a post for a dashboard (HA-free; Pillow imported on first use).

:func:`make_variants` turns one downloaded photo into every size of MEDIA_SIZES in one
go (``klein``: longest side at most 480 px, ``groot``: at most 1920 px, never
enlarged).  It is CPU work and runs in an executor job.  With Pillow (Home Assistant
ships it) the photo is decoded, turned upright by its EXIF orientation and encoded
again without any metadata: no EXIF (so no GPS position), no XMP, no ICC profile, no
comment.  Output is JPEG; a PNG with real transparency stays PNG; of a GIF (or an
animated WebP) the first frame is used.

An image of more than MAX_IMAGE_PIXELS pixels is refused before it is decoded
(decompression bombs), and a JPEG is decoded at a reduced scale (``draft``) when that
still yields the largest size.  Without Pillow, or when the image cannot be read, the
original is passed on unchanged for every size if it is at most MAX_PASSTHROUGH_BYTES.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any

from .const import JPEG_QUALITY, MAX_IMAGE_PIXELS, MAX_PASSTHROUGH_BYTES, MEDIA_SIZES
from .errors import MediaNotAnImage

_PILLOW_FORMATS = {
    "image/jpeg": "JPEG",
    "image/png": "PNG",
    "image/gif": "GIF",
    "image/webp": "WEBP",
}
"""Pillow's decoder for each image type recognised by its first bytes; no other is tried."""
_WHITE = (255, 255, 255)


@dataclass(frozen=True)
class ImageData:
    """An image ready to serve: its content type and its bytes (kept out of repr())."""

    content_type: str
    data: bytes = field(repr=False)


class _TooManyPixels(Exception):
    """The image is larger than MAX_IMAGE_PIXELS: refused, never passed on."""


def make_variants(
    data: bytes, content_type: str, sizes: Mapping[str, int] = MEDIA_SIZES
) -> dict[str, ImageData]:
    """Return one image per size name in ``sizes`` (name → longest side in pixels).

    ``content_type`` is the type found from the first bytes.  Raises MediaNotAnImage
    for an image of more than MAX_IMAGE_PIXELS pixels, and for an image that cannot be
    resized (no Pillow, or unreadable) and is larger than MAX_PASSTHROUGH_BYTES.
    Runs in an executor job: decoding and encoding take CPU time.
    """
    try:
        # Imported on first use only: the module also loads (and passes photos on) without it.
        from PIL import Image, ImageOps
    except ImportError:
        return _passed_on(data, content_type, sizes)
    try:
        return _resized(Image, ImageOps, data, content_type, sizes)
    except (_TooManyPixels, Image.DecompressionBombError):
        too_many = True
    except Exception:  # any decoder failure means "cannot be read"
        too_many = False
    if too_many:  # raised here, outside the handler, so no decoder error stays attached
        raise MediaNotAnImage("image has too many pixels")
    return _passed_on(data, content_type, sizes)


def _passed_on(data: bytes, content_type: str, sizes: Mapping[str, int]) -> dict[str, ImageData]:
    """Return the original for every size when it is small enough, else MediaNotAnImage."""
    if len(data) > MAX_PASSTHROUGH_BYTES:
        raise MediaNotAnImage("image cannot be resized and is too large to pass on")
    original = ImageData(content_type, data)
    return dict.fromkeys(sizes, original)


def _resized(
    image_module: Any,
    image_ops: Any,
    data: bytes,
    content_type: str,
    sizes: Mapping[str, int],
) -> dict[str, ImageData]:
    """Decode ``data`` once and encode every size without metadata (see make_variants)."""
    pillow_format = _PILLOW_FORMATS.get(content_type)
    if pillow_format is None:
        raise ValueError("not an image type that is resized")
    largest = max(sizes.values())
    with image_module.open(BytesIO(data), formats=[pillow_format]) as source:
        width, height = source.size
        if width * height > MAX_IMAGE_PIXELS:
            raise _TooManyPixels
        if pillow_format == "JPEG":
            # Decode at 1/2, 1/4 or 1/8 scale when that still covers the largest size.
            source.draft(None, _scaled_size(source.size, largest))
        upright = image_ops.exif_transpose(source)  # loads the first frame; a copy
    if _is_16_bit_grey(upright) and "transparency" in upright.info:
        # Scaling to 8 bits would lose the 16-bit transparency key: passed on as it is.
        raise ValueError("16-bit grey with a transparency key")
    as_png = pillow_format == "PNG" and _has_transparency(upright)
    frame = upright.convert("RGBA") if as_png else _as_rgb(image_module, upright)
    variants: dict[str, ImageData] = {}
    previous: Any = frame
    # Largest first, so every smaller size is made from the one before it.
    for name, longest in sorted(sizes.items(), key=lambda item: item[1], reverse=True):
        previous = _fit(image_module, previous, longest)
        variants[name] = _encoded(previous, as_png)
    return variants


def _scaled_size(size: tuple[int, int], longest: int) -> tuple[int, int]:
    """Return ``size`` scaled so its longest side is ``longest`` (never enlarged)."""
    width, height = size
    scale = min(1.0, longest / max(width, height))
    return max(1, round(width * scale)), max(1, round(height * scale))


def _may_be_transparent(image: Any) -> bool:
    """Return True when ``image`` can hold transparent pixels.

    An alpha band, or a transparency key in ``info``: a palette entry, but also a colour
    (an RGB or grey PNG with a tRNS chunk opens as ``RGB`` or ``L`` with the key there).
    """
    return image.mode in ("RGBA", "RGBa", "LA", "La", "PA") or "transparency" in image.info


def _has_transparency(image: Any) -> bool:
    """Return True when at least one pixel is not fully opaque."""
    if not _may_be_transparent(image):
        return False
    alpha = image.convert("RGBA").getchannel("A")  # applies a transparency key
    return alpha.getextrema()[0] < 255


def _is_16_bit_grey(image: Any) -> bool:
    """Return True for 32-bit or 16-bit grey (a 16-bit grey PNG opens as ``I;16``)."""
    return image.mode == "I" or image.mode.startswith("I;16")


def _as_rgb(image_module: Any, image: Any) -> Any:
    """Return ``image`` as RGB; transparent parts are put on a white background.

    16-bit grey is scaled to 8 bits first: a plain conversion would clip every value
    above 255 to white.
    """
    if _may_be_transparent(image):
        rgba = image.convert("RGBA")
        background = image_module.new("RGB", rgba.size, _WHITE)
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if _is_16_bit_grey(image):
        image = image.convert("I").point(lambda value: value / 256).convert("L")
    return image if image.mode == "RGB" else image.convert("RGB")


def _fit(image_module: Any, image: Any, longest: int) -> Any:
    """Return ``image`` scaled down so its longest side is at most ``longest``; never enlarged."""
    if max(image.size) <= longest:
        return image
    return image.resize(
        _scaled_size(image.size, longest), image_module.Resampling.LANCZOS, reducing_gap=3.0
    )


def _encoded(image: Any, as_png: bool) -> ImageData:
    """Encode ``image`` as PNG or JPEG without any metadata."""
    image.info = {}  # Pillow would carry a comment, ICC profile or transparency over from it
    buffer = BytesIO()
    if as_png:
        image.save(buffer, "PNG", optimize=True)
        return ImageData("image/png", buffer.getvalue())
    image.save(buffer, "JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
    return ImageData("image/jpeg", buffer.getvalue())
