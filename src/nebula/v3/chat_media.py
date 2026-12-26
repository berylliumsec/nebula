"""Validated, metadata-free chat image ingestion."""

from __future__ import annotations

import hashlib
import io
import math
import struct
import threading
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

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

# A long screenshot scaled to that edge can become too narrow to read. It goes
# to the model in full-width parts instead, when its short side would end up
# below MIN_READABLE_EDGE.
MIN_READABLE_EDGE = 700
MAX_IMAGE_PART_EDGE = 2_400
IMAGE_PART_OVERLAP = 80
MAX_IMAGE_PARTS = 4
TOO_LONG_IMAGE_NOTICE = (
    "This image is too {shape} to read in full. Crop it or attach it in parts."
)
# Claude counts one token for each 28-pixel square and at most this many for an
# image; other routes with parts count fewer for a part.
_IMAGE_TOKEN_EDGE = 28
_MAX_IMAGE_TOKENS = 4_784
# Routes known to take many images in a request. Others may refuse more than a
# few (some local servers more than one), so they get one scaled image.
_PART_MODELS = ("claude", "gpt-", "chatgpt", "gemini")
_DEFAULT_PART_WINDOW = 200_000
# Cut parts of the images used last, so each turn does not cut them again.
_PART_CACHE_BYTES = 32 * 1024 * 1024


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


Box = tuple[int, int, int, int]


@dataclass(frozen=True)
class ImagePlan:
    """How a long image is sent: its parts, or scaled when ``boxes`` is empty."""

    width: int
    height: int
    boxes: tuple[Box, ...] = ()

    def label(self, index: int) -> str:
        order = "top to bottom" if self.height > self.width else "left to right"
        return f"Part {index + 1} of {len(self.boxes)}, {order}"

    @property
    def scaled_note(self) -> str:
        return (
            f"The next image is scaled down from {self.width} x {self.height} "
            "pixels. Small text in it cannot be read reliably."
        )

    def sizes(self) -> list[tuple[int, int]]:
        return [(right - left, low - top) for left, top, right, low in self.boxes]


def _long_image(width: int, height: int) -> bool:
    long, short = max(width, height), min(width, height)
    return (
        long > MAX_MODEL_IMAGE_EDGE
        and short * MAX_MODEL_IMAGE_EDGE < MIN_READABLE_EDGE * long
    )


def _part_boxes(width: int, height: int) -> tuple[Box, ...]:
    """Overlapping parts of about equal length, or none when it needs too many."""

    long = max(width, height)
    count = math.ceil(
        (long - IMAGE_PART_OVERLAP) / (MAX_IMAGE_PART_EDGE - IMAGE_PART_OVERLAP)
    )
    if count > MAX_IMAGE_PARTS:
        return ()
    length = math.ceil((long + IMAGE_PART_OVERLAP * (count - 1)) / count)
    spans = [
        (start, min(long, start + length))
        for start in range(0, long - IMAGE_PART_OVERLAP, length - IMAGE_PART_OVERLAP)
    ]
    if height > width:
        return tuple((0, start, width, end) for start, end in spans)
    return tuple((start, 0, end, height) for start, end in spans)


def too_long_image_notice(width: int, height: int) -> str | None:
    """What the operator is told about an image no model reads in full."""

    if not _long_image(width, height) or _part_boxes(width, height):
        return None
    return TOO_LONG_IMAGE_NOTICE.format(shape="tall" if height > width else "wide")


def image_tokens(width: int, height: int) -> int:
    """About what one image of this size counts for, at most."""

    return min(
        _MAX_IMAGE_TOKENS,
        math.ceil(width / _IMAGE_TOKEN_EDGE) * math.ceil(height / _IMAGE_TOKEN_EDGE),
    )


def image_part_allowance(model: str | None, context_window: int | None = None) -> int:
    """How many tokens the image parts of one message may take on this model.

    A quarter of the window, so a message with long images still fits where it
    fitted scaled. Zero sends every image as one.
    """

    name = (model or "").lower()
    if not any(family in name for family in _PART_MODELS):
        return 0
    return (context_window or _DEFAULT_PART_WINDOW) // 4


def plan_message_images(
    sizes: Sequence[tuple[Any, Any]], allowance: int
) -> list[ImagePlan | None]:
    """How each of a message's images is sent; ``None`` as every other image.

    It depends on the message and the model alone, so a resent message is the
    same each time and an estimate matches what is sent.
    """

    plans: list[ImagePlan | None] = []
    for width, height in sizes:
        if (
            not isinstance(width, int)
            or not isinstance(height, int)
            or min(width, height) <= 0
            or not _long_image(width, height)
        ):
            plans.append(None)
            continue
        plan = ImagePlan(width, height, _part_boxes(width, height))
        cost = sum(image_tokens(*size) for size in plan.sizes())
        if cost > allowance:
            plan = ImagePlan(width, height)
        else:
            allowance -= cost
        plans.append(plan)
    return plans


class _PartCache:
    def __init__(self) -> None:
        self._parts: OrderedDict[str, list[tuple[bytes, str]]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> list[tuple[bytes, str]] | None:
        with self._lock:
            if key in self._parts:
                self._parts.move_to_end(key)
            return self._parts.get(key)

    def put(self, key: str, parts: list[tuple[bytes, str]]) -> None:
        with self._lock:
            self._parts[key] = parts
            while (
                sum(len(data) for kept in self._parts.values() for data, _ in kept)
                > _PART_CACHE_BYTES
            ):
                self._parts.popitem(last=False)


_part_cache = _PartCache()


def cached_image_parts(sha256: str) -> list[tuple[bytes, str]] | None:
    return _part_cache.get(sha256)


def cut_model_image(data: bytes, plan: ImagePlan) -> list[tuple[bytes, str]]:
    """The planned parts of a stored original, upright and without metadata.

    The same bytes always give the same parts.
    """

    image = _decoded_image(data)
    if image.size != (plan.width, plan.height):
        raise ChatImageError("image size does not match its record")
    parts = [_model_encoding(image.crop(box)) for box in plan.boxes]
    _part_cache.put(hashlib.sha256(data).hexdigest(), parts)
    return parts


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


def _decoded_image(data: bytes, declared_media_type: str | None = None) -> Image.Image:
    """The upright pixels of an uploaded image, refused when it is not safe."""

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
            if declared_media_type is not None and detected != declared_media_type:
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
    # Pillow writes a source's comment into a JPEG unless it is removed.
    image.info.pop("comment", None)
    if image.mode.startswith("I;16") and "transparency" not in image.info:
        # Pillow clips 16-bit samples at 255 instead of scaling them.
        image = image.point(lambda sample: sample * (1 / 256)).convert("L")
    return image


def validate_chat_image(data: bytes, declared_media_type: str) -> ValidatedChatImage:
    if not data or len(data) > MAX_CHAT_IMAGE_BYTES:
        raise ChatImageError("image must contain between 1 byte and 20 MiB")
    if declared_media_type not in ALLOWED_CHAT_IMAGE_TYPES:
        raise ChatImageError("image must be PNG, JPEG, or WebP")
    image = _decoded_image(data, declared_media_type)
    width, height = image.size
    preview, preview_type = _model_encoding(image)
    return ValidatedChatImage(
        original=data,
        preview=preview,
        media_type=declared_media_type,
        preview_media_type=preview_type,
        width=width,
        height=height,
    )
