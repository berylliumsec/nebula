"""Validated, metadata-free chat image ingestion."""

from __future__ import annotations

import io
import struct
from dataclasses import dataclass

from PIL import ExifTags, Image, UnidentifiedImageError

from .diagnostics import record_caught_exception

MAX_CHAT_IMAGE_BYTES = 20 * 1024 * 1024
MAX_CHAT_IMAGE_PIXELS = 40_000_000
ALLOWED_CHAT_IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp"}
# What every vision route takes. Claude refuses an image over 8000 pixels on a
# side (less with many images in one request), over 10 MB of base64, or 5 MB on
# Bedrock, and itself scales one down to 2576 pixels on its long edge.
MAX_MODEL_IMAGE_EDGE = 2_576
MAX_MODEL_IMAGE_BYTES = 3_700_000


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


def _encoded(image: Image.Image, **options: object) -> bytes:
    output = io.BytesIO()
    image.save(output, **options)  # type: ignore[arg-type]
    return output.getvalue()


def _model_encoding(image: Image.Image) -> tuple[bytes, str]:
    """``image`` within what a model route takes, as PNG when transparent."""

    if max(image.size) > MAX_MODEL_IMAGE_EDGE:
        # A palette or 1-bit image has no shades to average.
        if image.mode in {"P", "PA"}:
            image = image.convert("RGBA" if "transparency" in image.info else "RGB")
        elif image.mode == "1":
            image = image.convert("L")
        image.thumbnail(
            (MAX_MODEL_IMAGE_EDGE, MAX_MODEL_IMAGE_EDGE), Image.Resampling.LANCZOS
        )
    if image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info:
        data = _encoded(image, format="PNG", optimize=True)
        if len(data) <= MAX_MODEL_IMAGE_BYTES:
            return data, "image/png"
        # JPEG has no transparency: what shows through it is white.
        layer = image.convert("RGBA")
        image = Image.new("RGB", layer.size, "white")
        image.paste(layer, mask=layer.getchannel("A"))
    if image.mode != "RGB":
        image = image.convert("RGB")
    for quality in (88, 75, 60, 40):
        data = _encoded(image, format="JPEG", quality=quality, optimize=True)
        if len(data) <= MAX_MODEL_IMAGE_BYTES:
            break
    return data, "image/jpeg"


def fit_model_image(data: bytes, media_type: str) -> tuple[bytes, str]:
    """A stored image as it can be sent; unchanged when it already fits.

    Previews made before they were scaled can be larger than a route takes.
    The same bytes always give the same result, so a resent image keeps the
    request's prefix.
    """

    try:
        with Image.open(io.BytesIO(data)) as source:
            if (
                len(data) <= MAX_MODEL_IMAGE_BYTES
                and max(source.size) <= MAX_MODEL_IMAGE_EDGE
            ):
                return data, media_type
            source.load()
            return _model_encoding(source.copy())
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        # The image is sent as it is stored, and the route judges it.
        record_caught_exception(
            "chat",
            "chat.image.not_scaled",
            "A stored image could not be read to fit a model's limits; it was "
            "sent unchanged.",
            exc,
            stage="chat",
        )
        return data, media_type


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
    if image.mode.startswith("I;16") and "transparency" not in image.info:
        # Pillow clips 16-bit samples at 255 instead of scaling them.
        image = image.point(lambda sample: sample * (1 / 256)).convert("L")
    preview, preview_type = _model_encoding(image)
    return ValidatedChatImage(
        original=data,
        preview=preview,
        media_type=declared_media_type,
        preview_media_type=preview_type,
        width=width,
        height=height,
    )
