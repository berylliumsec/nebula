import io
import random

import pytest
from PIL import Image, ImageFile

from nebula.v3.chat_media import (
    MAX_MODEL_IMAGE_BYTES,
    MAX_MODEL_IMAGE_EDGE,
    ChatImageError,
    fit_model_image,
    validate_chat_image,
)


def _png(size: tuple[int, int], mode: str = "RGB") -> bytes:
    output = io.BytesIO()
    Image.new(mode, size, 1 if mode == "1" else "red").save(output, format="PNG")
    return output.getvalue()


def test_a_multi_picture_jpeg_from_a_phone_is_accepted_as_jpeg():
    first = Image.new("RGB", (8, 8), "red")
    second = Image.new("RGB", (8, 8), "blue")
    output = io.BytesIO()
    first.save(output, format="MPO", save_all=True, append_images=[second])
    assert Image.open(io.BytesIO(output.getvalue())).format == "MPO"

    validated = validate_chat_image(output.getvalue(), "image/jpeg")

    assert validated.media_type == "image/jpeg"
    assert validated.preview_media_type == "image/jpeg"
    assert (validated.width, validated.height) == (8, 8)
    assert Image.open(io.BytesIO(validated.preview)).format == "JPEG"


def test_declared_type_must_still_match_the_bytes():
    with pytest.raises(ChatImageError, match="does not match"):
        validate_chat_image(_png((4, 4)), "image/jpeg")


def test_oversized_image_is_rejected_from_its_header_without_decoding(monkeypatch):
    data = _png((7_000, 7_000), mode="1")

    def decoded(*_args, **_kwargs):
        raise RuntimeError("pixels were decoded before the size check")

    monkeypatch.setattr(ImageFile.ImageFile, "load", decoded)

    with pytest.raises(ChatImageError, match="40 megapixel"):
        validate_chat_image(data, "image/png")


def test_small_png_still_decodes_and_previews():
    validated = validate_chat_image(_png((4, 4), mode="RGBA"), "image/png")

    assert validated.preview_media_type == "image/png"
    assert (validated.width, validated.height) == (4, 4)


@pytest.mark.parametrize("orientation", range(2, 9))
def test_a_rotated_photo_is_previewed_upright(orientation):
    upright = Image.new("RGB", (48, 32), "white")
    upright.paste("red", (0, 0, 16, 16))
    # Undo what the tag asks a viewer to do, as a camera stores the pixels.
    stored = upright.transpose(
        {
            2: Image.Transpose.FLIP_LEFT_RIGHT,
            3: Image.Transpose.ROTATE_180,
            4: Image.Transpose.FLIP_TOP_BOTTOM,
            5: Image.Transpose.TRANSPOSE,
            6: Image.Transpose.ROTATE_90,
            7: Image.Transpose.TRANSVERSE,
            8: Image.Transpose.ROTATE_270,
        }[orientation]
    )
    exif = Image.Exif()
    exif[0x0112] = orientation
    output = io.BytesIO()
    stored.save(output, format="JPEG", quality=95, exif=exif)

    validated = validate_chat_image(output.getvalue(), "image/jpeg")

    preview = Image.open(io.BytesIO(validated.preview))
    assert preview.size == (validated.width, validated.height) == (48, 32)
    assert not preview.getexif()
    corners = [preview.getpixel(at) for at in ((4, 4), (44, 4), (4, 28), (44, 28))]
    assert [green < 128 for _red, green, _blue in corners] == [
        True,
        False,
        False,
        False,
    ]


def test_unreadable_exif_leaves_the_image_as_stored():
    output = io.BytesIO()
    Image.new("RGB", (8, 4), "red").save(output, format="PNG", exif=b"not exif")

    validated = validate_chat_image(output.getvalue(), "image/png")

    assert (validated.width, validated.height) == (8, 4)


def test_sixteen_bit_greyscale_keeps_its_shades():
    row = b"".join(shade.to_bytes(2, "little") * 8 for shade in (0, 32_768, 65_535))
    source = Image.frombytes("I;16", (24, 8), row * 8)
    output = io.BytesIO()
    source.save(output, format="PNG")

    validated = validate_chat_image(output.getvalue(), "image/png")

    preview = Image.open(io.BytesIO(validated.preview)).convert("L")
    shades = [preview.getpixel((column, 4)) for column in (4, 12, 20)]
    assert shades == pytest.approx([0, 128, 255], abs=6)


def test_a_jpeg_comment_does_not_reach_the_preview():
    output = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(output, format="JPEG", comment=b"private note")
    assert b"private note" in output.getvalue()

    validated = validate_chat_image(output.getvalue(), "image/jpeg")

    assert b"private note" not in validated.preview


def test_a_png_with_a_broken_chunk_is_refused_as_an_image_error():
    data = bytearray(_png((8, 8)))
    length = data.index(b"IDAT") - 4
    # A shorter image chunk makes its leftover bytes read as the next chunk.
    data[length + 3] -= 8

    with pytest.raises(ChatImageError, match="could not be decoded"):
        validate_chat_image(bytes(data), "image/png")


def _size(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as image:
        return image.size


def test_a_preview_is_scaled_to_what_a_vision_route_takes():
    page = io.BytesIO()
    Image.new("RGB", (1200, 12000), "white").save(page, format="PNG")
    tall = validate_chat_image(page.getvalue(), "image/png")
    assert max(_size(tall.preview)) == MAX_MODEL_IMAGE_EDGE
    # The operator's own file and its reported size stay as they were.
    assert tall.original == page.getvalue()
    assert (tall.width, tall.height) == (1200, 12000)

    noise = random.Random(1).randbytes(1900 * 1400 * 3)
    noisy = io.BytesIO()
    Image.frombytes("RGB", (1900, 1400), noise).convert("RGBA").save(
        noisy, format="PNG", compress_level=1
    )
    heavy = validate_chat_image(noisy.getvalue(), "image/png")
    assert len(heavy.preview) <= MAX_MODEL_IMAGE_BYTES
    assert heavy.preview_media_type == "image/jpeg"
    assert _size(heavy.preview) == (1900, 1400)


def test_a_stored_preview_that_is_too_large_is_fitted_the_same_way_each_time():
    page = io.BytesIO()
    Image.new("RGB", (1200, 12000), "white").save(page, format="JPEG")
    fitted, media_type = fit_model_image(page.getvalue(), "image/jpeg")
    assert max(_size(fitted)) == MAX_MODEL_IMAGE_EDGE
    assert fit_model_image(page.getvalue(), "image/jpeg") == (fitted, media_type)
    assert fit_model_image(fitted, media_type)[0] is fitted
