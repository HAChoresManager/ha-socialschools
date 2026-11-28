"""Tests for resizing the photos of a post (``images.py``, HA-free, Pillow on first use).

The images are made with Pillow in the test itself: solid colours, so they encode and
decode fast.  Metadata that must not survive carries the ``private-`` marker.
"""

from __future__ import annotations

from io import BytesIO
import sys
from typing import Any

from PIL import ExifTags, Image, JpegImagePlugin
import pytest

from custom_components.socialschools import images as images_module
from custom_components.socialschools.const import (
    MAX_PASSTHROUGH_BYTES,
    MEDIA_SIZES,
)
from custom_components.socialschools.errors import MediaNotAnImage
from custom_components.socialschools.images import ImageData, make_variants

RED = (220, 20, 20)
BLUE = (20, 20, 220)
GPS_IFD = 0x8825


def _jpeg(
    size: tuple[int, int],
    *,
    orientation: int | None = None,
    halves: bool = False,
) -> bytes:
    """Return a JPEG with EXIF (camera, GPS position, maybe an orientation), a comment and ICC.

    With ``halves`` the left half is red and the right half blue, so a rotation shows.
    """
    image = Image.new("RGB", size, RED)
    if halves:
        image.paste(BLUE, (size[0] // 2, 0, size[0], size[1]))
    exif = Image.Exif()
    exif[ExifTags.Base.Make] = "private-camera"
    exif[GPS_IFD] = {1: "N", 2: (52.0, 5.0, 30.0), 3: "E", 4: (4.0, 54.0, 0.0)}
    if orientation is not None:
        exif[ExifTags.Base.Orientation] = orientation
    buffer = BytesIO()
    image.save(
        buffer,
        "JPEG",
        exif=exif,
        comment=b"private-comment",
        icc_profile=b"private-icc-profile" * 4,
        quality=90,
    )
    return buffer.getvalue()


def _png(image: Image.Image) -> bytes:
    """Return ``image`` as PNG bytes."""
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _open(image: ImageData) -> Image.Image:
    """Decode a result."""
    decoded = Image.open(BytesIO(image.data))
    decoded.load()
    return decoded


def _assert_no_metadata(image: ImageData) -> None:
    """No EXIF (so no GPS), no ICC profile, no comment and no XMP in a result."""
    decoded = _open(image)
    assert dict(decoded.getexif()) == {}
    for key in ("exif", "icc_profile", "comment", "xmp", "XML:com.adobe.xmp", "dpi"):
        assert key not in decoded.info, key
    assert b"Exif\x00\x00" not in image.data
    assert b"private-" not in image.data


def _close(pixel: Any, colour: tuple[int, int, int], tolerance: int = 40) -> bool:
    """Return True when an RGB pixel is near ``colour`` (JPEG shifts colours a little)."""
    return all(abs(int(a) - int(b)) <= tolerance for a, b in zip(pixel[:3], colour, strict=True))


def test_the_input_really_carries_metadata() -> None:
    """Sanity check of the test images: EXIF with GPS, a comment and an ICC profile."""
    source = Image.open(BytesIO(_jpeg((40, 30))))
    assert source.getexif()[ExifTags.Base.Make] == "private-camera"
    assert source.getexif().get_ifd(GPS_IFD)
    assert source.info["comment"] == b"private-comment"
    assert source.info["icc_profile"].startswith(b"private-icc")


@pytest.mark.parametrize(
    ("size", "groot", "klein"),
    [
        ((4000, 3000), (1920, 1440), (480, 360)),
        ((3000, 4000), (1440, 1920), (360, 480)),
        ((2400, 2400), (1920, 1920), (480, 480)),
        ((1000, 500), (1000, 500), (480, 240)),
    ],
    ids=["landscape", "portrait", "square", "medium"],
)
def test_landscape_and_portrait_fit_their_longest_side(
    size: tuple[int, int], groot: tuple[int, int], klein: tuple[int, int]
) -> None:
    """``groot`` at most 1920 px and ``klein`` at most 480 px on the longest side, as JPEG."""
    variants = make_variants(_jpeg(size), "image/jpeg")
    assert set(variants) == set(MEDIA_SIZES) == {"klein", "groot"}
    assert _open(variants["groot"]).size == groot
    assert _open(variants["klein"]).size == klein
    for image in variants.values():
        assert image.content_type == "image/jpeg"
        assert _open(image).format == "JPEG"
        _assert_no_metadata(image)


def test_small_photos_are_never_enlarged() -> None:
    """A photo smaller than both sizes keeps its size (and still loses its metadata)."""
    variants = make_variants(_jpeg((300, 200)), "image/jpeg")
    for image in variants.values():
        assert _open(image).size == (300, 200)
        _assert_no_metadata(image)


@pytest.mark.parametrize("orientation", [6, 8])
def test_the_exif_orientation_is_applied(orientation: int) -> None:
    """A photo taken upright is stored on its side with an orientation tag: it comes out upright.

    Left half red, right half blue, stored 4000x2000: turned a quarter, it is 2000x4000 with
    one colour on top and the other at the bottom.
    """
    variants = make_variants(
        _jpeg((4000, 2000), orientation=orientation, halves=True), "image/jpeg"
    )
    groot = _open(variants["groot"]).convert("RGB")
    assert groot.size == (960, 1920)
    top, bottom = groot.getpixel((480, 100)), groot.getpixel((480, 1820))
    if orientation == 6:  # turned clockwise: the left (red) half ends up on top
        assert _close(top, RED) and _close(bottom, BLUE)
    else:  # turned counter-clockwise: the right (blue) half ends up on top
        assert _close(top, BLUE) and _close(bottom, RED)
    assert _open(variants["klein"]).size == (240, 480)
    for image in variants.values():
        _assert_no_metadata(image)


def test_a_png_with_transparency_stays_a_png() -> None:
    """Real transparency survives as PNG with its alpha channel, without metadata."""
    source = Image.new("RGBA", (2500, 1000), (0, 0, 255, 0))
    source.paste((255, 0, 0, 255), (0, 0, 1250, 1000))
    source.info["icc_profile"] = b"private-icc-profile"
    buffer = BytesIO()
    source.save(buffer, "PNG", icc_profile=b"private-icc-profile")
    variants = make_variants(buffer.getvalue(), "image/png")
    groot, klein = _open(variants["groot"]), _open(variants["klein"])
    assert (groot.format, groot.mode, groot.size) == ("PNG", "RGBA", (1920, 768))
    assert (klein.mode, klein.size) == ("RGBA", (480, 192))
    assert groot.getpixel((1800, 400))[3] == 0  # the transparent half stays transparent
    assert groot.getpixel((100, 400)) == (255, 0, 0, 255)
    for image in variants.values():
        assert image.content_type == "image/png"
        _assert_no_metadata(image)


@pytest.mark.parametrize(
    ("mode", "background", "key", "inside"),
    [
        ("RGB", (255, 0, 255), (255, 0, 255), (10, 120, 10)),
        ("L", 0, 0, 200),
    ],
)
def test_a_png_with_a_transparent_colour_stays_a_png(
    mode: str, background: Any, key: Any, inside: Any
) -> None:
    """A colour or grey PNG whose transparency is a colour key (tRNS) keeps it, as PNG.

    Pillow opens it as ``RGB`` or ``L`` with the key in ``info``; it used to become a JPEG
    showing the key colour (magenta, black) where the image was transparent.
    """
    source = Image.new(mode, (600, 400), background)
    source.paste(inside, (100, 100, 500, 300))
    buffer = BytesIO()
    source.save(buffer, "PNG", transparency=key)
    variants = make_variants(buffer.getvalue(), "image/png")
    groot = _open(variants["groot"])
    assert (variants["groot"].content_type, groot.mode, groot.size) == (
        "image/png",
        "RGBA",
        (600, 400),
    )
    assert groot.getpixel((10, 10))[3] == 0
    assert groot.getpixel((300, 200))[3] == 255
    for image in variants.values():
        _assert_no_metadata(image)


def test_an_unused_transparent_colour_gives_a_jpeg() -> None:
    """A transparency key that no pixel has: the PNG is opaque and becomes a JPEG."""
    buffer = BytesIO()
    Image.new("RGB", (300, 300), (10, 10, 10)).save(buffer, "PNG", transparency=(255, 0, 255))
    variants = make_variants(buffer.getvalue(), "image/png")
    assert {image.content_type for image in variants.values()} == {"image/jpeg"}


def test_16_bit_grey_with_a_transparent_value_is_passed_on() -> None:
    """Scaling to 8 bits would lose a 16-bit transparency key: the original goes out."""
    buffer = BytesIO()
    Image.new("I;16", (100, 100), 0).save(buffer, "PNG", transparency=0)
    data = buffer.getvalue()
    assert make_variants(data, "image/png")["groot"] == ImageData("image/png", data)


def test_an_opaque_png_becomes_a_jpeg() -> None:
    """A PNG without transparent pixels (even with an alpha channel) is encoded as JPEG."""
    for mode, colour in (("RGBA", (0, 0, 255, 255)), ("RGB", (0, 0, 255)), ("L", 128)):
        variants = make_variants(_png(Image.new(mode, (800, 600), colour)), "image/png")
        assert {image.content_type for image in variants.values()} == {"image/jpeg"}


def test_a_gif_gives_its_first_frame_on_white() -> None:
    """Of an animated GIF the first frame is used; transparent parts become white."""
    first = Image.new("P", (600, 400), 1)
    first.putpalette([0, 0, 0, 220, 20, 20, 20, 20, 220] + [0] * 759)
    first.paste(0, (0, 0, 100, 100))  # index 0 is transparent
    second = Image.new("P", (600, 400), 2)
    second.putpalette(first.getpalette())
    buffer = BytesIO()
    first.save(buffer, "GIF", save_all=True, append_images=[second], transparency=0)
    variants = make_variants(buffer.getvalue(), "image/gif")
    groot = _open(variants["groot"]).convert("RGB")
    assert variants["groot"].content_type == "image/jpeg"
    assert groot.size == (600, 400)
    assert _close(groot.getpixel((300, 300)), RED)  # the first frame, not the blue second one
    assert _close(groot.getpixel((20, 20)), (255, 255, 255))
    assert _open(variants["klein"]).size == (480, 320)


def test_a_webp_becomes_a_jpeg() -> None:
    """WebP (also with an alpha channel) is decoded and encoded as JPEG."""
    buffer = BytesIO()
    Image.new("RGBA", (3000, 2000), (0, 200, 0, 255)).save(buffer, "WEBP")
    variants = make_variants(buffer.getvalue(), "image/webp")
    assert _open(variants["groot"]).size == (1920, 1280)
    assert {image.content_type for image in variants.values()} == {"image/jpeg"}


def test_16_bit_grey_is_scaled_not_clipped() -> None:
    """A 16-bit grey PNG keeps its grey (a plain conversion would turn it white)."""
    variants = make_variants(_png(Image.new("I;16", (700, 500), 40000)), "image/png")
    pixel = _open(variants["groot"]).convert("RGB").getpixel((350, 250))
    assert _close(pixel, (156, 156, 156), tolerance=6)


def test_a_large_jpeg_is_decoded_at_a_reduced_scale(monkeypatch: pytest.MonkeyPatch) -> None:
    """``draft`` asks libjpeg for the largest size only: a 4000x3000 photo decodes at 2000x1500."""
    calls: list[tuple[Any, tuple[int, int], tuple[int, int]]] = []
    real_draft = JpegImagePlugin.JpegImageFile.draft

    def spy(self: Any, mode: Any, size: Any) -> Any:
        result = real_draft(self, mode, size)
        calls.append((mode, size, self.size))
        return result

    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft", spy)
    make_variants(_jpeg((4000, 3000)), "image/jpeg")
    assert calls == [(None, (1920, 1440), (2000, 1500))]


def test_more_than_60_megapixels_is_refused_before_decoding() -> None:
    """A decompression bomb (a tiny file, a huge image) is refused, never passed on."""
    bomb = _png(Image.new("1", (8000, 7501)))  # 60 008 000 pixels in a few kilobytes
    assert len(bomb) < MAX_PASSTHROUGH_BYTES
    with pytest.raises(MediaNotAnImage, match="too many pixels"):
        make_variants(bomb, "image/png")


def test_the_pixel_limit_is_inclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exactly the limit is fine, one pixel row more is refused."""
    monkeypatch.setattr(images_module, "MAX_IMAGE_PIXELS", 100 * 100)
    assert make_variants(_png(Image.new("L", (100, 100))), "image/png")
    with pytest.raises(MediaNotAnImage):
        make_variants(_png(Image.new("L", (100, 101))), "image/png")


def test_pillow_s_own_bomb_check_is_refused_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """When Pillow itself calls the image a bomb, it is refused as well (not passed on)."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    with pytest.raises(MediaNotAnImage, match="too many pixels"):
        make_variants(_png(Image.new("L", (100, 100))), "image/png")


@pytest.mark.parametrize(
    ("data", "content_type"),
    [
        (b"\xff\xd8\xff" + b"private-not-really-a-jpeg" * 10, "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n" + b"private-broken" * 10, "image/png"),
        (b"GIF89a" + b"\x00" * 20, "image/gif"),
        (b"RIFF\x10\x00\x00\x00WEBPVP8 broken", "image/webp"),
        (b"private-whatever", "image/bmp"),
    ],
)
def test_an_unreadable_image_is_passed_on_when_small(data: bytes, content_type: str) -> None:
    """Pillow cannot read it: the original goes out unchanged for both sizes (at most 8 MiB)."""
    variants = make_variants(data, content_type)
    assert variants == {
        "klein": ImageData(content_type, data),
        "groot": ImageData(content_type, data),
    }


def test_an_unreadable_image_over_8_mib_is_not_an_image() -> None:
    """Unreadable and larger than MAX_PASSTHROUGH_BYTES: MediaNotAnImage."""
    with pytest.raises(MediaNotAnImage):
        make_variants(b"\xff\xd8\xff".ljust(MAX_PASSTHROUGH_BYTES + 1, b"\x00"), "image/jpeg")


def test_without_pillow_the_original_is_passed_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without Pillow a photo up to 8 MiB is passed on as it is; a larger one is refused."""
    photo = _jpeg((4000, 3000))
    monkeypatch.setitem(sys.modules, "PIL", None)  # ``from PIL import ...`` raises ImportError
    variants = make_variants(photo, "image/jpeg")
    assert variants == {
        "klein": ImageData("image/jpeg", photo),
        "groot": ImageData("image/jpeg", photo),
    }
    exact = photo.ljust(MAX_PASSTHROUGH_BYTES, b"\x00")
    assert make_variants(exact, "image/jpeg")["groot"].data is exact
    with pytest.raises(MediaNotAnImage):
        make_variants(photo.ljust(MAX_PASSTHROUGH_BYTES + 1, b"\x00"), "image/jpeg")


def test_image_data_keeps_its_bytes_out_of_repr() -> None:
    """repr() of a result shows the type, never the bytes."""
    assert repr(ImageData("image/jpeg", b"private-bytes")) == "ImageData(content_type='image/jpeg')"
