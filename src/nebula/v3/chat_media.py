"""Validated, metadata-free chat image ingestion."""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass

from PIL import ExifTags, Image, UnidentifiedImageError

MAX_CHAT_IMAGE_BYTES = 20 * 1024 * 1024
MAX_CHAT_IMAGE_PIXELS = 40_000_000
ALLOWED_CHAT_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp"}


_UPRIGHT = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


class ChatImageError(ValueError):
    pass


@dataclass(frozen=True)
class ValidatedChatImage:
    original: bytes
    preview: bytes
    media_type: str
    preview_media_type: str
    width: int
    height: int


def _upright_transpose(source: Image.Image) -> Image.Transpose | None:
    """The rotation or flip the image's EXIF orientation asks viewers to apply."""

    try:
        return _UPRIGHT.get(source.getexif().get(ExifTags.Base.Orientation, 1))
    except (SyntaxError, ValueError, TypeError, LookupError, EOFError, struct.error):
        # diagnostic-expected: unreadable EXIF gives no orientation; the pixels are still valid.
        return None


def validate_chat_image(data: bytes, declared_media_type: str) -> ValidatedChatImage:
    if not data or len(data) > MAX_CHAT_IMAGE_BYTES:
        raise ChatImageError("image must contain between 1 byte and 20 MiB")
    if declared_media_type not in ALLOWED_CHAT_IMAGE_TYPES:
        raise ChatImageError("image must be PNG, JPEG, or WebP")
    try:
        with Image.open(io.BytesIO(data)) as source:
            # The header carries the size; refuse oversized images before the
            # pixels are decoded, since a few-KB file can declare a huge canvas.
            width, height = source.size
            if width <= 0 or height <= 0 or width * height > MAX_CHAT_IMAGE_PIXELS:
                raise ChatImageError("image exceeds the 40 megapixel limit")
            detected = Image.MIME.get(source.format or "")
            if detected == "image/mpo":
                # Phones save portrait and burst photos as multi-picture JPEGs
                # (MPO). They are JPEG files and browsers declare them as such.
                detected = "image/jpeg"
            if detected != declared_media_type:
                raise ChatImageError("declared image type does not match its bytes")
            source.load()
            image = source.copy()
            transpose = _upright_transpose(source)
    except (
        UnidentifiedImageError,
        OSError,
        # Pillow's PNG reader raises these for chunks broken after the header.
        SyntaxError,
        EOFError,
        LookupError,
        struct.error,
        Image.DecompressionBombError,
    ) as exc:
        raise ChatImageError("image bytes could not be decoded safely") from exc

    if transpose is not None:
        # The preview carries no EXIF, so its pixels must already be upright.
        image = image.transpose(transpose)
        width, height = image.size
    # Pillow writes a source's comment into a JPEG unless it is removed.
    image.info.pop("comment", None)
    output = io.BytesIO()
    if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
        image.save(output, format="PNG", optimize=True)
        preview_type = "image/png"
    else:
        if image.mode.startswith("I;16"):
            # Pillow clips 16-bit samples at 255 instead of scaling them.
            image = image.point(lambda sample: sample * (1 / 256)).convert("L")
        if image.mode != "RGB":
            image = image.convert("RGB")
        image.save(output, format="JPEG", quality=88, optimize=True)
        preview_type = "image/jpeg"
    return ValidatedChatImage(
        original=data,
        preview=output.getvalue(),
        media_type=declared_media_type,
        preview_media_type=preview_type,
        width=width,
        height=height,
    )
