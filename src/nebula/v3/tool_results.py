"""Artifact-first tool results and bounded, redacted retrieval.

Raw action output is evidence, not a model message.  This module owns the
model-facing ``nebula.tool-result/v2`` receipt and the only trusted operations
that may return bounded excerpts from tool or workspace artifacts.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
from collections import deque
from dataclasses import dataclass
from enum import Enum
from heapq import heappop, heappush
from pathlib import Path
from time import monotonic
from collections.abc import Callable, Sequence
from typing import (
    Annotated,
    Any,
    BinaryIO,
    Iterator,
    Literal,
    Protocol,
    TypeAlias,
    cast,
)

import regex  # type: ignore[import-untyped]
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
)

from .artifacts import ArtifactStore
from .diagnostics import record_caught_exception
from .domain import (
    Artifact,
    ChatTurn,
    Entity,
    RiskClass,
    ToolCall,
    ToolCallOrigin,
    ToolCallStatus,
)
from . import output_views
from .output_views import json_view
from .redaction import held_token_bytes, redacted_display
from .storage import NebulaStore, NotFoundError


TOOL_RESULT_SCHEMA = "nebula.tool-result/v2"
MAX_CAPTURE_BYTES = 100 * 1024 * 1024
MAX_GENERATED_FILES = 256
MAX_GENERATED_BYTES = 100 * 1024 * 1024
MAX_EXCERPT_BYTES = 8 * 1024
MAX_INLINE_OUTPUT_BYTES = 4 * 1024
MAX_OUTPUT_PREVIEWS = 2
MAX_READ_LINES = 200
# tool_output.read pages are bounded by MAX_EXCERPT_BYTES first; the line
# limit only stops a page of very short lines from growing without end.
MAX_TOOL_OUTPUT_READ_LINES = 400
DEFAULT_TOOL_OUTPUT_READ_LINES = 400
# A partial preview redacts up to this much of each end of a stream before
# cutting, so a secret near the shown edge is redacted in its full context.
PREVIEW_WINDOW_BYTES = 64 * 1024
MAX_REGEX_PATTERN = 512
DEFAULT_REGEX_DEADLINE_SECONDS = 0.25
DEFAULT_TOOL_OUTPUT_SEARCH_SECONDS = 5.0
MAX_SEARCH_CONTEXT_LINES = 5
MAX_SEARCH_MATCH_LIMIT = 100
# A minified file or a one-line response is one line. Search and
# workspace.read hold this much of it; what lies beyond is reported.
MAX_SEARCH_LINE_BYTES = 4 * 1024 * 1024
SEARCH_EXCERPT_BYTES = 384
DEFAULT_WORKSPACE_SEARCH_SECONDS = 5.0
DEFAULT_WORKSPACE_SEARCH_BYTES = 64 * 1024 * 1024
WORKSPACE_SEARCH_EXCLUDES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "dist",
        "build",
        "target",
    }
)
MAX_MODEL_ARTIFACT_REFS = 12
ArtifactKind: TypeAlias = Literal[
    "stdout",
    "stderr",
    "parsed",
    "receipt",
    "mcp_content",
    "generated_file",
]


class ToolResultStatus(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class ParserState(str, Enum):
    NOT_CONFIGURED = "not_configured"
    COMPLETED = "completed"
    FAILED = "failed"


class ToolArtifactRef(BaseModel):
    """Compact metadata for one immutable artifact; never includes content."""

    model_config = ConfigDict(extra="forbid")

    artifact_id: str
    kind: ArtifactKind
    filename: str | None = Field(default=None, max_length=300)
    media_type: str = "application/octet-stream"
    byte_count: int = Field(ge=0)
    observed_byte_count: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    searchable: bool = False
    truncated: bool = False
    # Structured views tool_output.search can query (view=...), detected from
    # the artifact's first bytes. Omitted when empty.
    views: list[str] = Field(default_factory=list, max_length=8)

    @model_serializer(mode="wrap")
    def _omit_empty_views(self, handler: SerializerFunctionWrapHandler) -> Any:
        value = handler(self)
        if isinstance(value, dict) and not value.get("views"):
            value.pop("views", None)
        return value


class ToolOutputOmission(BaseModel):
    """The raw lines a partial preview leaves out, for tool_output.read.

    ``byte_count`` counts the raw bytes of lines ``start_line`` through
    ``end_line``; a line cut at the edge of the head or tail counts in full.
    """

    model_config = ConfigDict(extra="forbid")

    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    byte_count: int = Field(ge=0)


# The note every MCP tool description ends with, so the model knows its
# text output arrives inline. The tool directory strips it again.
MCP_RESULT_NOTE = (
    "Results are captured as artifacts and returned as a nebula.tool-result/v2 "
    "receipt. Its redacted output_preview carries the tool's text output when "
    "present; a partial one shows only the head and tail. Read anything else "
    "with tool_output.read."
)

# ``mcp_text`` previews an MCP server's plain-text content: a text block, or
# an ``output`` string its structured content carries. Structured ``stdout``
# and ``stderr`` strings keep their stream names. ``mcp_json`` is small
# structured content shown whole, pretty-printed, so it needs no search.
PreviewKind: TypeAlias = Literal["stdout", "stderr", "mcp_text", "mcp_json"]


class ToolOutputPreview(BaseModel):
    """A redacted stream preview. The artifact remains authoritative.

    Complete unless ``partial``: then ``text`` holds the stream's head and
    tail around an omission marker, and ``omitted`` names the lines left out.
    """

    model_config = ConfigDict(extra="forbid")

    artifact_id: str
    kind: PreviewKind
    text: str
    partial: bool = False
    total_lines: int | None = Field(default=None, ge=0)
    total_bytes: int | None = Field(default=None, ge=0)
    omitted: ToolOutputOmission | None = None

    @model_serializer(mode="wrap")
    def _complete_shape(self, handler: SerializerFunctionWrapHandler) -> Any:
        # A complete preview keeps the receipt shape it always had.
        value = handler(self)
        if isinstance(value, dict) and not self.partial:
            for key in ("partial", "total_lines", "total_bytes", "omitted"):
                value.pop(key, None)
        return value


class ResearchResultCollectionReceipt(BaseModel):
    """Untrusted callback collection hints, reduced to bounded identifiers."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=120)
    count: int | None = Field(default=None, ge=0)


class ResearchResultReceipt(BaseModel):
    """Validated routing metadata for a typed, query-first result artifact."""

    model_config = ConfigDict(extra="ignore")

    schema_: Literal["apple-rnd.queryable-result.v1"] = Field(alias="schema")
    handle: str = Field(min_length=1, max_length=160)
    status: str = Field(min_length=1, max_length=32)
    version: str | None = Field(default=None, max_length=80)
    coverage: str | dict[str, Any] = Field(default_factory=dict)
    collections: list[ResearchResultCollectionReceipt] = Field(
        default_factory=list, max_length=64
    )
    first_call: dict[str, Any] | None = None
    query_steps: list[str] = Field(default_factory=list, max_length=8)
    query_required: bool


class ToolParserReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    state: ParserState = ParserState.NOT_CONFIGURED
    artifact_id: str | None = None
    contract: dict[str, Any] | None = None


class ToolTimingReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    started_at: str | None = None
    completed_at: str | None = None
    duration_seconds: float | None = Field(default=None, ge=0)


class NetworkPortObservation(BaseModel):
    """A small parser-derived fact safe to place directly in model context."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["network_port"] = "network_port"
    protocol: Literal["tcp", "udp", "sctp"]
    port: int = Field(ge=1, le=65_535)
    state: str = Field(min_length=1, max_length=80)
    service: str | None = Field(default=None, max_length=120)


class WebResultObservation(BaseModel):
    """One ranked public-web hit, bounded and redacted for model context.

    Titles and snippets are written by whoever controls the page, so they are
    data, never instruction. They are safe to place here only because the
    agent cannot act on them: there is no fetch tool, and ``browser.navigate``
    stays scope-checked, so a URL from here cannot be retrieved unless it is
    already an authorized target.
    """

    model_config = ConfigDict(extra="forbid")

    kind: Literal["web_result"] = "web_result"
    rank: int = Field(ge=1, le=10)
    title: str = Field(max_length=200)
    url: str = Field(max_length=500)
    snippet: str = Field(default="", max_length=300)
    engine: str | None = Field(default=None, max_length=40)
    published_at: str | None = Field(default=None, max_length=40)


ToolObservation = Annotated[
    NetworkPortObservation | WebResultObservation,
    Field(discriminator="kind"),
]


class ToolResultReceipt(BaseModel):
    """The complete and deliberately compact model-facing action result."""

    model_config = ConfigDict(extra="forbid")

    schema_: Literal["nebula.tool-result/v2"] = Field(
        default="nebula.tool-result/v2", alias="schema"
    )
    tool_call_id: str
    tool_name: str
    tool_version: str
    status: ToolResultStatus
    exit_code: int | None = None
    summary: str | None = Field(default=None, max_length=1_000)
    research_result: ResearchResultReceipt | None = None
    observations: list[ToolObservation] = Field(default_factory=list, max_length=100)
    timing: ToolTimingReceipt = Field(default_factory=ToolTimingReceipt)
    artifacts: list[ToolArtifactRef] = Field(default_factory=list, max_length=12)
    output_preview: list[ToolOutputPreview] = Field(
        default_factory=list, max_length=MAX_OUTPUT_PREVIEWS
    )
    truncated: bool = False
    incomplete: bool = False
    parser: ToolParserReceipt = Field(default_factory=ToolParserReceipt)
    warnings: list[str] = Field(default_factory=list, max_length=20)
    next_actions: list[str] = Field(
        default_factory=lambda: ["tool_output.search", "tool_output.read"]
    )
    results_url: str | None = Field(default=None, max_length=1_000)
    # Receipts recorded before the callback key left history carried it here.
    # It is accepted so they still validate, and never kept: the key only
    # authorizes its own process's results POST, which reads it from
    # NEBULA_RESULTS_KEY, and no model, operator view or ledger needs it.
    results_api_key: None = None
    process_id: str | None = Field(default=None, max_length=200)

    @field_validator("results_api_key", mode="before")
    @classmethod
    def _drop_results_api_key(cls, value: object) -> None:
        del value
        return None

    def as_model_result(self) -> dict[str, Any]:
        result = self.model_dump(mode="json", by_alias=True)
        if not self.output_preview:
            result.pop("output_preview")
        return result


def artifact_ref(
    artifact: Artifact,
    *,
    kind: ArtifactKind,
    observed_byte_count: int | None = None,
    searchable: bool | None = None,
    truncated: bool = False,
    views: list[str] | None = None,
) -> ToolArtifactRef:
    if searchable is None:
        searchable = _media_type_is_searchable(artifact.media_type)
    return ToolArtifactRef(
        artifact_id=artifact.id,
        kind=kind,
        filename=(
            _utf8_prefix(artifact.filename, 299)
            if artifact.filename is not None
            else None
        ),
        media_type=artifact.media_type,
        byte_count=artifact.size,
        observed_byte_count=(
            artifact.size if observed_byte_count is None else observed_byte_count
        ),
        sha256=artifact.sha256,
        searchable=searchable,
        truncated=truncated,
        views=list(views or []),
    )


def artifact_views(artifact_store: ArtifactStore, artifact: Artifact) -> list[str]:
    """The structured views tool_output.search offers for this artifact."""

    try:
        with artifact_store.open(artifact) as stream:
            head = stream.read(8192)
    except OSError:  # diagnostic-expected: views are an optional hint
        return []
    if not bytes_are_searchable(head, media_type=artifact.media_type):
        return []
    return output_views.sniff_views(head, media_type=artifact.media_type)


def _previewable(ref: ToolArtifactRef) -> bool:
    """A process stream, or MCP content stored as plain text (never media)."""

    return ref.kind in {"stdout", "stderr"} or (
        ref.kind == "mcp_content" and ref.media_type == "text/plain"
    )


def _preview_kind(artifact: Artifact, ref: ToolArtifactRef) -> PreviewKind:
    if ref.kind in {"stdout", "stderr"}:
        return cast(PreviewKind, ref.kind)
    stream = artifact.metadata.get("preview_kind")
    return cast(PreviewKind, stream) if stream in {"stdout", "stderr"} else "mcp_text"


def _preview_candidates(
    streams: list[tuple[Artifact, ToolArtifactRef]],
) -> list[tuple[Artifact, ToolArtifactRef]]:
    """Nonempty text streams, or none when any cannot be previewed.

    Process stdout/stderr and plain-text MCP content qualify. A truncated,
    unsearchable or not fully observed stream keeps every stream
    artifact-only, so a preview is never mistaken for the whole result.
    """

    candidates = [
        (artifact, ref)
        for artifact, ref in streams
        if _previewable(ref) and (ref.byte_count or ref.observed_byte_count)
    ]
    if (
        not candidates
        or len(candidates) > 2
        or any(
            not ref.searchable
            or ref.truncated
            or ref.observed_byte_count != ref.byte_count
            for _, ref in candidates
        )
    ):
        return []
    return candidates


def small_output_preview(
    artifact_store: ArtifactStore,
    streams: list[tuple[Artifact, ToolArtifactRef]],
) -> list[ToolOutputPreview]:
    """Inline only complete, searchable streams that fit one bounded receipt.

    Use the same display redaction as explicit artifact reads. If any nonempty
    stream does not fit, return nothing; ``command_output_preview`` then
    offers a preview marked partial instead.
    """

    candidates = _preview_candidates(streams)
    if not candidates:
        return []
    if sum(ref.byte_count for _, ref in candidates) > MAX_INLINE_OUTPUT_BYTES:
        return []
    previews: list[ToolOutputPreview] = []
    try:
        for artifact, ref in candidates:
            with artifact_store.open(artifact) as stream:
                raw = stream.read(MAX_INLINE_OUTPUT_BYTES + 1)
            if len(raw) != ref.byte_count or b"\x00" in raw:
                return []
            safe = redacted_display(raw.decode("utf-8", errors="replace"))
            previews.append(
                ToolOutputPreview(
                    artifact_id=ref.artifact_id,
                    kind=_preview_kind(artifact, ref),
                    text=safe,
                )
            )
    except OSError:  # diagnostic-expected: optional preview failure leaves artifact retrieval available.
        return []
    if (
        sum(len(item.text.encode("utf-8")) for item in previews)
        > MAX_INLINE_OUTPUT_BYTES
    ):
        return []
    return previews


def structured_output_preview(
    previews: list[ToolOutputPreview],
    structured: list[tuple[str, Any]],
    fits: Callable[[list[ToolOutputPreview]], bool],
) -> list[ToolOutputPreview]:
    """``previews`` plus small structured results shown whole.

    Each value is pretty-printed and redacted. It is added only when every
    other preview is complete, all previews stay within the inline budget, and
    ``fits`` accepts the receipt, so the model never needs a search for a
    result smaller than the search's own answer.
    """

    if any(item.partial for item in previews):
        return previews
    used = sum(len(item.text.encode("utf-8")) for item in previews)
    result = list(previews)
    for artifact_id, value in structured:
        if len(result) >= MAX_OUTPUT_PREVIEWS:
            break
        text = redacted_display(json.dumps(value, indent=2, ensure_ascii=False))
        size = len(text.encode("utf-8"))
        if used + size > MAX_INLINE_OUTPUT_BYTES:
            continue
        candidate = [
            *result,
            ToolOutputPreview(artifact_id=artifact_id, kind="mcp_json", text=text),
        ]
        if fits(candidate):
            result = candidate
            used += size
    return result


def command_output_preview(
    artifact_store: ArtifactStore,
    streams: list[tuple[Artifact, ToolArtifactRef]],
    build: Callable[[list[ToolOutputPreview]], dict[str, Any]],
) -> list[ToolOutputPreview]:
    """The output preview for a command receipt the model reads whole.

    Small output is inlined complete, as ``small_output_preview`` does. Larger
    output gets the redacted head and tail of each stream, marked ``partial``
    with the omitted line range, so the model reads further only when it
    needs to. ``build`` renders the model result for a candidate preview; the
    preview shrinks until that result fits ``MAX_EXCERPT_BYTES`` (the bound
    ``serialize_model_result`` enforces), and is empty when nothing fits.
    """

    complete = small_output_preview(artifact_store, streams)
    if complete and model_result_bytes(build(complete)) <= MAX_EXCERPT_BYTES:
        return complete
    candidates = _preview_candidates(streams)
    if not candidates:
        return []
    samples: list[_StreamSample] = []
    try:
        for artifact, ref in candidates:
            sample = _sample_stream(artifact_store, artifact, ref)
            if sample is None:
                return []
            samples.append(sample)
    except OSError:  # diagnostic-expected: optional preview failure leaves artifact retrieval available.
        return []
    # Room for preview text: what the receipt leaves, less each preview's
    # field names, identifiers and omission marker.
    budget = MAX_EXCERPT_BYTES - model_result_bytes(build([])) - 360 * len(samples)
    for _ in range(8):
        if budget < _MIN_PREVIEW_BUDGET:
            break
        previews = _render_previews(samples, budget)
        if not previews:
            return []
        excess = model_result_bytes(build(previews)) - MAX_EXCERPT_BYTES
        if excess <= 0:
            return previews
        # JSON escaping makes the text larger than the budget it was cut to.
        budget -= max(excess + 64, budget // 16)
    return []


_MIN_PREVIEW_BUDGET = 512
_KEY_MARKER = regex.compile(r"-----(?:BEGIN|END) [A-Z0-9 ]*PRIVATE KEY-----")


@dataclass(frozen=True)
class _StreamSample:
    """Both ends of one stream, with the line arithmetic a preview needs."""

    artifact_id: str
    kind: PreviewKind
    size: int
    head: bytes
    tail: bytes
    tail_offset: int
    newlines_before_tail: int
    total_lines: int


def _sample_stream(
    artifact_store: ArtifactStore, artifact: Artifact, ref: ToolArtifactRef
) -> _StreamSample | None:
    size = ref.byte_count
    with artifact_store.open(artifact) as stream:
        head = stream.read(min(size, PREVIEW_WINDOW_BYTES))
        tail_offset = max(len(head), size - PREVIEW_WINDOW_BYTES)
        newlines = head.count(b"\n")
        position = len(head)
        while position < tail_offset:
            chunk = stream.read(min(1024 * 1024, tail_offset - position))
            if not chunk:
                return None
            newlines += chunk.count(b"\n")
            position += len(chunk)
        tail = stream.read(size - tail_offset)
        if len(tail) != size - tail_offset or stream.read(1):
            return None
    if len(head) != min(size, PREVIEW_WINDOW_BYTES) or b"\x00" in head + tail:
        return None
    last = tail or head
    return _StreamSample(
        artifact_id=ref.artifact_id,
        kind=_preview_kind(artifact, ref),
        size=size,
        head=head,
        tail=tail,
        tail_offset=tail_offset,
        newlines_before_tail=newlines,
        total_lines=newlines
        + tail.count(b"\n")
        + (1 if last and not last.endswith(b"\n") else 0),
    )


def _physical_lines(data: bytes) -> list[bytes]:
    """Lines as ``readline`` numbers them, each keeping its newline."""

    parts = data.split(b"\n")
    lines = [part + b"\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _display(raw: bytes) -> str:
    return redacted_display(raw.decode("utf-8", errors="replace"))


def _display_bytes(raw: bytes) -> int:
    return len(_display(raw).encode("utf-8"))


def _has_key_marker(raw: bytes) -> bool:
    return _KEY_MARKER.search(raw.decode("utf-8", errors="replace")) is not None


def _utf8_head(value: str, maximum_bytes: int) -> str:
    return value.encode("utf-8")[:maximum_bytes].decode("utf-8", errors="ignore")


def _utf8_tail(value: str, maximum_bytes: int) -> str:
    encoded = value.encode("utf-8")
    return encoded[max(0, len(encoded) - maximum_bytes) :].decode(
        "utf-8", errors="ignore"
    )


@dataclass(frozen=True)
class _Excerpt:
    text: str
    # Raw offset just past the last whole line shown (head), or of the first
    # whole line shown (tail). A line cut at the edge lies outside it.
    boundary: int
    lines: int
    cut_line: bool


def _head_excerpt(sample: _StreamSample, budget: int) -> _Excerpt:
    """Whole leading lines, redacted together, within ``budget`` bytes."""

    lines = _physical_lines(sample.head)
    whole_file = len(sample.head) == sample.size
    count = used = 0
    for line in lines:
        if not (line.endswith(b"\n") or whole_file):
            break
        size = _display_bytes(line)
        if used + size > budget:
            break
        used += size
        count += 1
    fitted = count > 0
    while count:
        end = sum(len(line) for line in lines[:count])
        text = _display(sample.head[:end])
        if _KEY_MARKER.search(text) is None and len(text.encode()) <= budget:
            return _Excerpt(text, end, count, False)
        # A private-key marker left after redaction is unmatched: key
        # material may follow it, so stop before the first line with one.
        marked = next(
            (i for i, line in enumerate(lines[:count]) if _has_key_marker(line)),
            None,
        )
        count = marked if marked is not None else count - 1
    if fitted or not lines:
        return _Excerpt("", 0, 0, False)
    # The first line alone exceeds the budget: redact it, then cut.
    text = _utf8_head(_display(lines[0]), budget)
    marker = _KEY_MARKER.search(text)
    if marker is not None:
        text = text[: marker.start()]
    return _Excerpt(text, 0, 0, bool(text))


def _tail_excerpt(sample: _StreamSample, budget: int, floor: int) -> _Excerpt:
    """Whole trailing lines at or after raw offset ``floor``, in ``budget``."""

    window, offset = (
        (sample.tail, sample.tail_offset) if sample.tail else (sample.head, 0)
    )
    lines = _physical_lines(window)
    starts: list[int] = []
    position = offset
    for line in lines:
        starts.append(position)
        position += len(line)
    # A window that begins inside the stream may begin inside a line.
    first_whole = 1 if offset else 0
    start = len(lines)
    used = 0
    while start > first_whole and starts[start - 1] >= floor:
        size = _display_bytes(lines[start - 1])
        if used + size > budget:
            break
        used += size
        start -= 1
    fitted = start < len(lines)
    while start < len(lines):
        text = _display(window[starts[start] - offset :])
        if _KEY_MARKER.search(text) is None and len(text.encode()) <= budget:
            return _Excerpt(text, starts[start], len(lines) - start, False)
        # Key material may precede an unmatched marker: start after the
        # last line with one.
        marked = next(
            (
                i
                for i in range(len(lines) - 1, start - 1, -1)
                if _has_key_marker(lines[i])
            ),
            None,
        )
        start = marked + 1 if marked is not None else start + 1
    if fitted or not lines:
        return _Excerpt("", sample.size, 0, False)
    # The last line alone exceeds the budget: redact its end, then cut.
    begin = max(starts[-1], floor)
    if begin >= sample.size:
        return _Excerpt("", sample.size, 0, False)
    text = _utf8_tail(_display(window[begin - offset :]), budget)
    markers = list(_KEY_MARKER.finditer(text))
    if markers:
        text = text[markers[-1].end() :]
    return _Excerpt(text, sample.size, 0, bool(text))


def _line_at(sample: _StreamSample, offset: int) -> int:
    """The 1-based number of the line that starts at raw ``offset``."""

    if sample.tail and offset >= sample.tail_offset:
        return (
            sample.newlines_before_tail
            + sample.tail[: offset - sample.tail_offset].count(b"\n")
            + 1
        )
    return sample.head[:offset].count(b"\n") + 1


def _complete_preview(sample: _StreamSample, budget: int) -> ToolOutputPreview | None:
    if sample.size > len(sample.head):
        return None
    text = _display(sample.head)
    if len(text.encode()) > budget or _KEY_MARKER.search(text) is not None:
        return None
    return ToolOutputPreview(
        artifact_id=sample.artifact_id, kind=sample.kind, text=text
    )


def _stream_preview(sample: _StreamSample, budget: int) -> ToolOutputPreview | None:
    complete = _complete_preview(sample, budget)
    if complete is not None:
        return complete
    head = _head_excerpt(sample, budget * 2 // 5)
    floor = head.boundary
    if head.cut_line:
        # The tail starts after the cut first line, so it never repeats it.
        first = _physical_lines(sample.head)[0]
        floor = len(first) if first.endswith(b"\n") else 0
    tail = _tail_excerpt(sample, budget - len(head.text.encode()), floor)
    omitted_bytes = tail.boundary - head.boundary
    if omitted_bytes <= 0 and not head.cut_line and not tail.cut_line:
        # Head and tail meet: every line is shown.
        return ToolOutputPreview(
            artifact_id=sample.artifact_id,
            kind=sample.kind,
            text=head.text + tail.text,
        )
    if not head.text and not tail.text:
        return None
    start_line = head.lines + 1
    end_line = (
        _line_at(sample, tail.boundary) - 1
        if tail.lines and not tail.cut_line
        else sample.total_lines
    )
    end_line = max(end_line, start_line)
    marker = (
        f"[... {omitted_bytes} bytes omitted: lines {start_line}-{end_line} of "
        f"{sample.total_lines}; read them with tool_output.read "
        f"starting_line={start_line} ...]"
    )
    separator = "" if not head.text or head.text.endswith("\n") else "\n"
    return ToolOutputPreview(
        artifact_id=sample.artifact_id,
        kind=sample.kind,
        text=f"{head.text}{separator}{marker}\n{tail.text}",
        partial=True,
        total_lines=sample.total_lines,
        total_bytes=sample.size,
        omitted=ToolOutputOmission(
            start_line=start_line, end_line=end_line, byte_count=omitted_bytes
        ),
    )


def _render_previews(
    samples: list[_StreamSample], budget: int
) -> list[ToolOutputPreview]:
    """Share ``budget`` across streams: a small one whole, the rest partial."""

    share = budget // len(samples)
    complete = {
        index: preview
        for index, sample in enumerate(samples)
        if (preview := _complete_preview(sample, share)) is not None
    }
    others = len(samples) - len(complete)
    remaining = budget - sum(len(item.text.encode()) for item in complete.values())
    previews: list[ToolOutputPreview] = []
    for index, sample in enumerate(samples):
        preview = complete.get(index) or _stream_preview(sample, remaining // others)
        if preview is None:
            return []
        previews.append(preview)
    return previews


def _media_type_is_searchable(media_type: str) -> bool:
    return media_type.startswith("text/") or media_type in {
        "application/json",
        "application/x-ndjson",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
    }


def bytes_are_searchable(data: bytes, *, media_type: str) -> bool:
    if not _media_type_is_searchable(media_type):
        return False
    return b"\x00" not in data[:8192]


@dataclass
class StreamCapture:
    """Drain a stream while retaining a bounded prefix in a temporary file."""

    stream: BinaryIO
    limit: int = MAX_CAPTURE_BYTES
    observed_bytes: int = 0
    retained_bytes: int = 0
    truncated: bool = False

    def write(self, chunk: bytes) -> None:
        self.observed_bytes += len(chunk)
        remaining = max(0, self.limit - self.retained_bytes)
        if remaining:
            retained = chunk[:remaining]
            self.stream.write(retained)
            self.retained_bytes += len(retained)
        if len(chunk) > remaining:
            self.truncated = True

    def flush(self) -> None:
        self.stream.flush()
        os.fsync(self.stream.fileno())


class ToolOutputAccessError(RuntimeError):
    pass


class ToolOutputQueryError(ValueError):
    pass


class _SearchBudgetExhausted(ToolOutputQueryError):
    """The whole-search time budget ran out before the scan finished.

    ``resume_line`` is the first line whose match the interrupted scan had not
    reported yet, so a continuation from it neither skips nor repeats a match.
    """

    def __init__(self, *, resume_line: int | None = None) -> None:
        super().__init__("search deadline exceeded")
        self.resume_line = resume_line


class ToolOutputService:
    """Ownership-checked, streaming access to action output artifacts."""

    def __init__(
        self,
        store: NebulaStore,
        artifact_store: ArtifactStore,
        *,
        search_seconds: float = DEFAULT_TOOL_OUTPUT_SEARCH_SECONDS,
        regex_deadline_seconds: float = DEFAULT_REGEX_DEADLINE_SECONDS,
        view_build_seconds: float = output_views.VIEW_BUILD_SECONDS,
    ) -> None:
        self.store = store
        self.artifact_store = artifact_store
        self.search_seconds = search_seconds
        self.regex_deadline_seconds = regex_deadline_seconds
        self.view_build_seconds = view_build_seconds

    async def search(
        self,
        *,
        engagement_id: str,
        owner_id: str,
        tool_call_id: str,
        query: str | None = None,
        mode: Literal["literal", "regex"] = "literal",
        case_sensitive: bool = False,
        context_lines: int = 0,
        match_limit: int = 20,
        cursor: str | None = None,
        view: str | None = None,
        where: list[dict[str, Any]] | None = None,
        artifact_id: str | None = None,
    ) -> dict[str, Any]:
        warnings: list[str] = []
        if query is not None and not query:
            query = None
        if query is None and view is None:
            raise ToolOutputQueryError(
                "query is required unless view (and optionally where) is given"
            )
        if query is not None and len(query) > MAX_REGEX_PATTERN:
            raise ToolOutputQueryError("query cannot exceed 512 characters")
        if context_lines < 0:
            raise ToolOutputQueryError("context_lines cannot be negative")
        if context_lines > MAX_SEARCH_CONTEXT_LINES:
            warnings.append(
                f"context_lines {context_lines} was lowered to {MAX_SEARCH_CONTEXT_LINES}; "
                "read the surrounding lines with tool_output.read, or a whole function "
                "with tool_output.read function"
            )
            context_lines = MAX_SEARCH_CONTEXT_LINES
        if match_limit < 1:
            raise ToolOutputQueryError("match_limit must be at least 1")
        if match_limit > MAX_SEARCH_MATCH_LIMIT:
            warnings.append(
                f"match_limit {match_limit} was lowered to {MAX_SEARCH_MATCH_LIMIT}; "
                "follow continuation_cursor for more"
            )
            match_limit = MAX_SEARCH_MATCH_LIMIT
        call = await self._authorized_call(
            engagement_id=engagement_id, owner_id=owner_id, tool_call_id=tool_call_id
        )
        artifacts = await self._call_artifacts(call)
        if view is not None:
            try:
                result = await asyncio.to_thread(
                    self._search_view,
                    call,
                    artifacts,
                    view_name=view,
                    where=where,
                    query=query,
                    mode=mode,
                    case_sensitive=case_sensitive,
                    match_limit=match_limit,
                    cursor=cursor,
                    artifact_id=artifact_id,
                )
            except output_views.ViewQueryError as exc:
                raise ToolOutputQueryError(str(exc)) from exc
        else:
            if where:
                raise ToolOutputQueryError("where needs a view; pass view as well")
            assert query is not None
            result = await asyncio.to_thread(
                self._search_artifacts,
                call,
                artifacts,
                query=query,
                mode=mode,
                case_sensitive=case_sensitive,
                context_lines=context_lines,
                match_limit=match_limit,
                cursor=cursor,
                artifact_id=artifact_id,
            )
        if warnings:
            result["warnings"] = [*warnings, *result.get("warnings", [])]
        return result

    def _scan(
        self,
        artifacts: list[Artifact],
        *,
        matcher: "_Matcher",
        context_lines: int,
        match_limit: int,
        start_artifact: str | None,
        start_line: int,
        cut: list[str],
    ) -> tuple[
        list[dict[str, Any]], list[dict[str, str]], str | None, str | None, bool
    ]:
        matches: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        encoded_size = 0
        next_cursor: str | None = None
        reason: str | None = None
        started = start_artifact is None
        for artifact in artifacts:
            if not started:
                started = artifact.id == start_artifact
                if not started:
                    continue
            if not self._artifact_searchable(artifact):
                skipped.append(
                    {"artifact_id": artifact.id, "reason": "binary_or_non_text"}
                )
                continue
            line_floor = start_line if artifact.id == start_artifact else 1
            pretty = self._pretty_json(artifact)
            stream_label = _stream_label(artifact)
            partial: dict[int, str] = {}
            try:
                with (
                    io.BytesIO(pretty)
                    if pretty is not None
                    else self.artifact_store.open(artifact)
                ) as stream:
                    for line_no, context in _matching_lines(
                        stream,
                        matcher=matcher,
                        context_lines=context_lines,
                        line_floor=line_floor,
                        partial=partial,
                    ):
                        bounded_context = []
                        for line in context:
                            text = str(line["text"])
                            visible = _utf8_prefix(text, SEARCH_EXCERPT_BYTES)
                            bounded_context.append(
                                {
                                    **line,
                                    "text": visible,
                                    **(
                                        {"line_truncated": True}
                                        if visible != text
                                        else {}
                                    ),
                                }
                            )
                        item = {
                            "artifact_id": artifact.id,
                            "filename": artifact.filename,
                            "stream": stream_label,
                            **(
                                {"rendering": "pretty_json"}
                                if pretty is not None
                                else {}
                            ),
                            "line": line_no,
                            "context": bounded_context,
                        }
                        item_size = len(
                            json.dumps(
                                item, ensure_ascii=False, separators=(",", ":")
                            ).encode()
                        )
                        if matches and (
                            len(matches) >= match_limit
                            or encoded_size + item_size > MAX_EXCERPT_BYTES - 2048
                        ):
                            next_cursor = _encode_cursor(artifact.id, line_no)
                            break
                        matches.append(item)
                        encoded_size += item_size
            except _SearchBudgetExhausted as exc:
                # diagnostic-expected: an exhausted search budget is an explicit partial page with a resume cursor.
                if exc.resume_line is None:
                    raise
                next_cursor = _encode_cursor(artifact.id, exc.resume_line)
                reason = (
                    "search time budget exhausted; continue with continuation_cursor"
                )
            cut.extend(
                f"line {line} of artifact {artifact.id} {problem}; "
                "read it with tool_output.read"
                for line, problem in list(partial.items())[: max(0, 5 - len(cut))]
            )
            if next_cursor is not None:
                break
        return matches, skipped, next_cursor, reason, started

    def _search_artifacts(
        self,
        call: ToolCall,
        artifacts: list[Artifact],
        *,
        query: str,
        mode: Literal["literal", "regex"],
        case_sensitive: bool,
        context_lines: int,
        match_limit: int,
        cursor: str | None,
        artifact_id: str | None = None,
    ) -> dict[str, Any]:
        start_artifact, start_line = _decode_search_cursor(cursor)
        if artifact_id is not None:
            artifacts = [item for item in artifacts if item.id == artifact_id]
            if not artifacts:
                raise ToolOutputQueryError(
                    "artifact_id is not an output of this tool call"
                )
        # The regex guard bounds one line; the search budget bounds the scan.
        deadline = monotonic() + self.search_seconds
        matcher = _Matcher(
            query,
            mode=mode,
            case_sensitive=case_sensitive,
            deadline=deadline,
            regex_seconds=self.regex_deadline_seconds,
        )
        cut: list[str] = []
        matches, skipped, next_cursor, reason, started = self._scan(
            artifacts,
            matcher=matcher,
            context_lines=context_lines,
            match_limit=match_limit,
            start_artifact=start_artifact,
            start_line=start_line,
            cut=cut,
        )
        if not started:
            raise ToolOutputQueryError(
                "continuation cursor is no longer available; restart the search"
            )
        effective_query, effective_mode = query, mode
        notes: list[str] = []
        alternatives = [part.strip() for part in query.split("|") if part.strip()]
        if (
            mode == "literal"
            and len(alternatives) > 1
            and not matches
            and next_cursor is None
            and reason is None
            and cursor is None
        ):
            # A literal "a|b" almost always meant alternation; it matched nothing
            # as written, so search for any of its parts instead.
            effective_query = "|".join(regex.escape(part) for part in alternatives)
            effective_mode = "regex"
            matcher = _Matcher(
                effective_query,
                mode="regex",
                case_sensitive=case_sensitive,
                deadline=deadline,
                regex_seconds=self.regex_deadline_seconds,
            )
            matches, skipped, next_cursor, reason, _ = self._scan(
                artifacts,
                matcher=matcher,
                context_lines=context_lines,
                match_limit=match_limit,
                start_artifact=None,
                start_line=1,
                cut=[],
            )
            notes.append(
                "the literal query contained '|' and matched nothing as written, so it "
                "was searched as an alternation of its parts; mode and query below are "
                "the ones that ran (reuse them with continuation_cursor)"
            )
        result: dict[str, Any] = {
            "schema": "nebula.tool-output.search/v1",
            "tool_call_id": call.id,
            "query": effective_query,
            "mode": effective_mode,
            "source": _call_source(call),
            "matches": matches,
            "skipped": skipped[:20],
            "truncated": next_cursor is not None,
            "continuation_cursor": next_cursor,
            "reason": reason,
        }
        if notes or cut:
            result["warnings"] = [*notes, *cut]
        if not matches or next_cursor is not None or reason is not None:
            hint = self._view_hint(artifacts)
            if hint:
                result["hint"] = hint
        return result

    def _views_for(self, artifact: Artifact) -> list[str]:
        if not self._artifact_searchable(artifact):
            return []
        with self.artifact_store.open(artifact) as stream:
            head = stream.read(8192)
        return output_views.sniff_views(head, media_type=artifact.media_type)

    def _view_hint(self, artifacts: list[Artifact]) -> str | None:
        found: dict[str, str] = {}
        for artifact in artifacts[:MAX_MODEL_ARTIFACT_REFS]:
            try:
                names = self._views_for(artifact)
            except OSError:  # diagnostic-expected: a hint is optional
                continue
            for name in names:
                found.setdefault(name, artifact.id)
        if not found:
            return None
        parts = []
        for name, artifact_id in found.items():
            view = output_views.view_named(name)
            fields = sorted(
                {field for record in view.records.values() for field in record.fields}
            )
            parts.append(
                f"view={name!r} (artifact {artifact_id}; where fields: {', '.join(fields)})"
            )
        return (
            "This output can be queried by structure instead of text: call "
            "tool_output.search with " + "; or ".join(parts) + "."
        )

    def _pretty_json(self, artifact: Artifact) -> bytes | None:
        """Minified JSON too long for one page, re-rendered one value per line."""

        if not MAX_EXCERPT_BYTES < artifact.size <= json_view.JSON_VIEW_MAX_BYTES:
            return None
        with self.artifact_store.open(artifact) as stream:
            head = stream.read(8192)
            if b"\n" in head.rstrip(b"\r\n") or not json_view.looks_like_json(
                head.decode("utf-8", errors="replace"), artifact.media_type
            ):
                return None
            data = head + stream.read()
        try:
            return json_view.pretty_bytes(json.loads(data))
        except (
            ValueError,
            RecursionError,
        ):  # diagnostic-expected: not JSON after all; search the raw bytes
            return None

    def _open_view(self, artifact: Artifact, view: output_views.OutputView):
        return output_views.open_index(
            self.artifact_store.root / "derived" / "output-views",
            sha256=artifact.sha256,
            view=view,
            open_stream=lambda: self.artifact_store.open(artifact),
            build_seconds=self.view_build_seconds,
        )

    def _search_view(
        self,
        call: ToolCall,
        artifacts: list[Artifact],
        *,
        view_name: str,
        where: list[dict[str, Any]] | None,
        query: str | None,
        mode: Literal["literal", "regex"],
        case_sensitive: bool,
        match_limit: int,
        cursor: str | None,
        artifact_id: str | None,
    ) -> dict[str, Any]:
        view = output_views.view_named(view_name)
        predicates = output_views.parse_where(where)
        start_artifact: str | None = None
        after_row = 0
        if cursor is not None:
            payload = output_views.decode_view_cursor(cursor)
            if payload is None or payload["w"] != view.name:
                raise ToolOutputQueryError(
                    f"this continuation_cursor is not from a {view.name} view search; "
                    "repeat the search without cursor, or pass the cursor to the search "
                    "that returned it"
                )
            start_artifact, after_row = payload["a"], payload["r"]
        matcher = (
            _Matcher(
                query,
                mode=mode,
                case_sensitive=case_sensitive,
                deadline=monotonic() + self.search_seconds,
                regex_seconds=self.regex_deadline_seconds,
            )
            if query is not None
            else None
        )
        detected: dict[str, list[str]] = {}
        candidates: list[Artifact] = []
        for artifact in artifacts:
            if artifact_id is not None and artifact.id != artifact_id:
                continue
            names = self._views_for(artifact)
            detected[artifact.id] = names
            if view.name in names:
                candidates.append(artifact)
        if not candidates:
            if artifact_id is not None and artifact_id not in detected:
                raise ToolOutputQueryError(
                    "artifact_id is not an output of this tool call"
                )
            other = sorted({name for names in detected.values() for name in names})
            raise ToolOutputQueryError(
                f"no output of this tool call has a {view.name} view"
                + (f"; views it does have: {', '.join(other)}" if other else "")
                + ". Use tool_output.search with query and no view."
            )
        records: list[dict[str, Any]] = []
        encoded_size = 0
        next_cursor: str | None = None
        reason: str | None = None
        built: dict[str, int] = {}
        kind: str | None = None
        started = start_artifact is None
        for artifact in candidates:
            row_floor = 0
            if not started:
                if artifact.id != start_artifact:
                    continue
                started, row_floor = True, after_row
            opened = self._open_view(artifact, view)
            if opened.built_ms is not None:
                built[artifact.id] = opened.built_ms
            last_row = row_floor
            try:
                compiled = output_views.compile_query(
                    view, predicates, after_row=row_floor
                )
                kind = compiled.kind
                spec = view.records[compiled.kind]
                for row in opened.db.execute(compiled.sql, compiled.params):
                    if matcher is not None and not any(
                        matcher.find(text) is not None for text in spec.match_text(row)
                    ):
                        last_row = row["id"]
                        continue
                    record = {"artifact_id": artifact.id, **spec.render(row)}
                    size = len(
                        json.dumps(
                            record, ensure_ascii=False, separators=(",", ":")
                        ).encode()
                    )
                    if records and (
                        len(records) >= match_limit
                        or encoded_size + size > MAX_EXCERPT_BYTES - 2048
                    ):
                        next_cursor = output_views.encode_view_cursor(
                            view.name, artifact.id, last_row
                        )
                        break
                    records.append(record)
                    encoded_size += size
                    last_row = row["id"]
            except _SearchBudgetExhausted:
                # diagnostic-expected: an exhausted search budget is an explicit partial page with a resume cursor.
                next_cursor = output_views.encode_view_cursor(
                    view.name, artifact.id, last_row
                )
                reason = (
                    "search time budget exhausted; continue with continuation_cursor"
                )
            finally:
                opened.db.close()
            if next_cursor is not None:
                break
        if not started:
            raise ToolOutputQueryError(
                "continuation cursor is no longer available; restart the search"
            )
        result: dict[str, Any] = {
            "schema": "nebula.tool-output.search/v2",
            "tool_call_id": call.id,
            "view": view.name,
            "kind": kind,
            "where": [predicate.__dict__ for predicate in predicates],
            **({"query": query, "mode": mode} if query is not None else {}),
            "source": _call_source(call),
            "records": records,
            "truncated": next_cursor is not None,
            "continuation_cursor": next_cursor,
            "reason": reason,
        }
        if built:
            result["index_built_ms"] = built
        if not records and kind is not None:
            result["fields"] = sorted(view.records[kind].fields)
            result["record_kinds"] = list(view.records)
        return result

    async def read(
        self,
        *,
        engagement_id: str,
        owner_id: str,
        artifact_id: str,
        starting_line: int = 1,
        line_count: int = DEFAULT_TOOL_OUTPUT_READ_LINES,
        continuation_cursor: str | None = None,
        json_path: str | None = None,
        function: str | None = None,
    ) -> dict[str, Any]:
        if starting_line < 1:
            raise ToolOutputQueryError("starting_line must be at least 1")
        if not 1 <= line_count <= MAX_TOOL_OUTPUT_READ_LINES:
            raise ToolOutputQueryError(
                f"line_count must be between 1 and {MAX_TOOL_OUTPUT_READ_LINES}"
            )
        if json_path is not None and function is not None:
            raise ToolOutputQueryError("pass json_path or function, not both")
        artifact = await self._authorized_artifact(
            engagement_id=engagement_id,
            owner_id=owner_id,
            artifact_id=artifact_id,
        )
        try:
            return await asyncio.to_thread(
                self._read_artifact,
                artifact,
                starting_line=starting_line,
                line_count=line_count,
                continuation_cursor=continuation_cursor,
                json_path=json_path,
                function=function,
            )
        except output_views.ViewQueryError as exc:
            raise ToolOutputQueryError(str(exc)) from exc

    def _function_lines(self, artifact: Artifact, function: str) -> dict[str, Any]:
        if "disassembly" not in self._views_for(artifact):
            raise ToolOutputQueryError(
                "this artifact has no disassembly view; read it by starting_line"
            )
        view = output_views.view_named("disassembly")
        opened = self._open_view(artifact, view)
        try:
            text = function.strip()
            predicates = []
            if re.fullmatch(r"0[xX][0-9A-Fa-f]{1,16}", text):
                predicates = [output_views.Predicate("address", "covers", text)]
            else:
                predicates = [output_views.Predicate("function", "eq", text)]
            compiled = output_views.compile_query(view, predicates, after_row=0)
            rows = list(opened.db.execute(compiled.sql, compiled.params).fetchmany(2))
            if not rows and not predicates[0].op == "covers":
                like = output_views.compile_query(
                    view,
                    [output_views.Predicate("function", "contains", text)],
                    after_row=0,
                )
                names = [
                    row["name"]
                    for row in opened.db.execute(like.sql, like.params).fetchmany(10)
                ]
                raise ToolOutputQueryError(
                    f"no function named {text!r} in this artifact"
                    + (f"; similar names: {', '.join(names)}" if names else "")
                )
            if not rows:
                raise ToolOutputQueryError(
                    f"no function in this artifact covers {text}"
                )
            return {
                **view.records["function"].render(rows[0]),
                **({"ambiguous": True} if len(rows) > 1 else {}),
            }
        finally:
            opened.db.close()

    def _decode_read_cursor_for(
        self, artifact: Artifact, cursor: str, warnings: list[str]
    ) -> tuple[int, int, dict[str, Any]]:
        try:
            return _decode_read_cursor_full(cursor, artifact.id)
        except (
            ToolOutputQueryError
        ):  # diagnostic-expected: explained below with what the cursor is
            payload = _cursor_payload(cursor)
        if isinstance(payload, dict):
            owner = payload.get("a")
            if isinstance(owner, str) and owner != artifact.id and "l" in payload:
                raise ToolOutputQueryError(
                    f"this continuation_cursor belongs to artifact {owner}; call "
                    f"tool_output.read with artifact_id {owner!r} and the same cursor"
                )
            line = payload.get("l")
            if (
                isinstance(payload.get("v"), str)
                and isinstance(line, int)
                and line >= 1
            ):
                if payload["v"] == artifact.id:
                    warnings.append(
                        "continuation_cursor came from tool_output.search; reading from "
                        f"its line {line}"
                    )
                    return line, 0, {}
                raise ToolOutputQueryError(
                    "this is a tool_output.search cursor; pass it to tool_output.search "
                    f"as cursor, or read artifact {payload['v']!r} from starting_line {line}"
                )
            if isinstance(payload.get("w"), str):
                raise ToolOutputQueryError(
                    "this is a tool_output.search view cursor; pass it to "
                    f"tool_output.search with view={payload['w']!r}"
                )
        raise ToolOutputQueryError(
            "invalid continuation cursor: pass continuation_cursor from this artifact's "
            "previous tool_output.read result unchanged, or restart with starting_line"
        )

    def _read_artifact(
        self,
        artifact,
        *,
        starting_line,
        line_count,
        continuation_cursor,
        json_path: str | None = None,
        function: str | None = None,
    ) -> dict[str, Any]:
        warnings: list[str] = []
        end_line: int | None = None
        cursor_extra: dict[str, Any] = {}
        if continuation_cursor is not None:
            line, starting_offset, extra = self._decode_read_cursor_for(
                artifact, continuation_cursor, warnings
            )
            if starting_line != 1:
                warnings.append(
                    "starting_line was ignored because continuation_cursor was given"
                )
            starting_line = line
            if isinstance(extra.get("j"), str):
                json_path = extra["j"]
            if isinstance(extra.get("e"), int):
                end_line = extra["e"]
                cursor_extra["e"] = end_line
            function = None
        else:
            starting_offset = 0
        if not self._artifact_searchable(artifact):
            return {
                "schema": "nebula.tool-output.read/v1",
                "artifact_id": artifact.id,
                "searchable": False,
                "reason": "binary_or_non_text",
            }
        rendering: str | None = None
        function_info: dict[str, Any] | None = None
        source: Callable[[], Any]
        if json_path is not None:
            with self.artifact_store.open(artifact) as stream:
                document = json_view.load_document(stream, artifact.size)
            data = json_view.pretty_bytes(json_view.subtree(document, json_path))
            source = lambda: io.BytesIO(data)  # noqa: E731
            rendering = "pretty_json" if json_path == "$" else "json_path"
            cursor_extra["j"] = json_path
        else:
            if function is not None:
                function_info = self._function_lines(artifact, function)
                if starting_line == 1 or starting_line < function_info["line_start"]:
                    starting_line = function_info["line_start"]
                end_line = function_info["line_end"]
                cursor_extra["e"] = end_line
            pretty = self._pretty_json(artifact) if end_line is None else None
            if pretty is not None:
                source = lambda: io.BytesIO(pretty)  # noqa: E731
                rendering = "pretty_json"
                cursor_extra["j"] = "$"
            else:
                source = lambda: self.artifact_store.open(artifact)  # noqa: E731

        def page(lines: list[dict[str, Any]], cursor: str | None) -> dict[str, Any]:
            result = _read_page(artifact, starting_line, lines, cursor)
            if rendering is not None:
                result["rendering"] = rendering
                if json_path is not None:
                    result["json_path"] = json_path
            if function_info is not None:
                result["function"] = function_info
            if warnings:
                result["warnings"] = warnings
            return result

        lines: list[dict[str, Any]] = []
        next_line: int | None = None
        next_offset = 0
        with source() as stream:
            for line_no, raw in _iter_complete_read_lines(stream):
                if line_no < starting_line:
                    continue
                if end_line is not None and line_no > end_line:
                    break
                if len(lines) >= line_count:
                    next_line = line_no
                    break
                text = redacted_display(
                    raw.decode("utf-8", errors="replace").rstrip("\n")
                )
                offset = starting_offset if line_no == starting_line else 0
                if offset >= len(text) and offset:
                    raise ToolOutputQueryError("continuation cursor is no longer valid")
                remaining = text[offset:]
                item = {"line": line_no, "text": remaining}
                reserved_cursor = _encode_read_cursor(
                    artifact.id, line_no + 1, 0, cursor_extra
                )
                if (
                    model_result_bytes(page([*lines, item], reserved_cursor))
                    <= MAX_EXCERPT_BYTES
                ):
                    lines.append(item)
                    continue
                if lines:
                    next_line = line_no
                    break
                low, high = 0, len(remaining)
                while low < high:
                    middle = (low + high + 1) // 2
                    cursor = _encode_read_cursor(
                        artifact.id, line_no, offset + middle, cursor_extra
                    )
                    candidate = {
                        "line": line_no,
                        "text": remaining[:middle],
                        "line_truncated": True,
                    }
                    if (
                        model_result_bytes(page([candidate], cursor))
                        <= MAX_EXCERPT_BYTES
                    ):
                        low = middle
                    else:
                        high = middle - 1
                if low == 0:
                    raise ToolOutputQueryError("artifact line cannot fit a read page")
                item = {
                    "line": line_no,
                    "text": remaining[:low],
                    "line_truncated": True,
                }
                next_line = line_no
                next_offset = offset + low
                lines.append(item)
                break
        read_cursor = (
            _encode_read_cursor(artifact.id, next_line, next_offset, cursor_extra)
            if next_line is not None
            else None
        )
        return page(lines, read_cursor)

    async def _authorized_call(
        self, *, engagement_id: str, owner_id: str, tool_call_id: str
    ) -> ToolCall:
        try:
            call = await self.store.get(ToolCall, tool_call_id)
        except NotFoundError as exc:
            raise ToolOutputAccessError("tool call is unavailable") from exc
        if call.engagement_id != engagement_id:
            raise ToolOutputAccessError("tool call is unavailable")
        if call.run_id == owner_id:
            return call
        if call.origin == ToolCallOrigin.CHAT and call.chat_session_id is not None:
            try:
                owner = await self.store.get(ChatTurn, owner_id)
            except NotFoundError:  # diagnostic-expected: authorization fails closed
                owner = None
            if (
                owner is not None
                and owner.engagement_id == engagement_id
                and owner.session_id == call.chat_session_id
            ):
                return call
        raise ToolOutputAccessError("tool call is unavailable")

    async def _authorized_artifact(
        self, *, engagement_id: str, owner_id: str, artifact_id: str
    ) -> Artifact:
        try:
            artifact = await self.store.get(Artifact, artifact_id)
        except NotFoundError as exc:
            raise ToolOutputAccessError("artifact is unavailable") from exc
        if artifact.engagement_id != engagement_id:
            raise ToolOutputAccessError("artifact is unavailable")
        call_id = artifact.metadata.get("tool_call_id")
        if not isinstance(call_id, str):
            raise ToolOutputAccessError("artifact is unavailable")
        (
            await self._authorized_call(
                engagement_id=engagement_id, owner_id=owner_id, tool_call_id=call_id
            )
        )
        return artifact

    async def _call_artifacts(self, call: ToolCall) -> list[Artifact]:
        recorded = await self.store.list_tool_call_artifacts(
            call.engagement_id, call.id
        )
        identifiers = {artifact.id for artifact in recorded}
        artifacts = [
            artifact
            for artifact in recorded
            if artifact.metadata.get("kind") != "receipt"
            # A redacted copy of a stream this call also recorded: search
            # already redacts every line it returns from the stream itself,
            # so scanning the copy only returned each match twice.
            and not (artifact.redacted and artifact.parent_artifact_id in identifiers)
        ]
        return sorted(artifacts, key=lambda item: (item.created_at, item.id))

    def _artifact_searchable(self, artifact: Artifact) -> bool:
        declared = artifact.metadata.get("searchable")
        if isinstance(declared, bool):
            return declared
        with self.artifact_store.open(artifact) as stream:
            return bytes_are_searchable(
                stream.read(8192), media_type=artifact.media_type
            )


class WorkspaceOutputService:
    """Bounded retrieval for gateway-only agents without a vendor shell."""

    def __init__(
        self,
        workspace: Path,
        *,
        search_seconds: float = DEFAULT_WORKSPACE_SEARCH_SECONDS,
        regex_seconds: float = DEFAULT_REGEX_DEADLINE_SECONDS,
        max_bytes: int = DEFAULT_WORKSPACE_SEARCH_BYTES,
        max_files: int = 50_000,
    ) -> None:
        self.workspace = workspace.expanduser().resolve(strict=True)
        self.search_seconds = search_seconds
        self.regex_seconds = regex_seconds
        self.max_bytes = max_bytes
        self.max_files = max_files

    def find(
        self,
        *,
        query: str,
        path: str = ".",
        limit: int = 50,
        after: str | None = None,
    ) -> dict[str, Any]:
        """Find file names under a bounded, symlink-free workspace subtree."""

        if not query or len(query) > 200 or not 1 <= limit <= 100:
            raise ToolOutputQueryError("invalid file-name query or limit")
        root = self._safe_path(path, directory=None)
        if after is not None:
            self._safe_path(after, directory=False)
        deadline = monotonic() + min(self.search_seconds, 3.0)
        matches: list[str] = []
        scanned = 0
        incomplete = False
        scan_error = False
        if root.is_file():
            relative = root.relative_to(self.workspace).as_posix()
            return {
                "schema": "nebula.workspace.find/v1",
                "matches": [relative]
                if query.casefold() in root.name.casefold()
                and (after is None or relative > after)
                else [],
                "scanned_files": 1,
                "incomplete": False,
                "after": None,
            }
        # The cursor compares full relative paths. Emit candidates in that
        # same order, including across a directory and its sibling files.
        pending = [(root.relative_to(self.workspace).as_posix(), root)]
        while pending:
            if monotonic() >= deadline or scanned >= min(self.max_files, 10_000):
                incomplete = True
                break
            _, candidate = heappop(pending)
            if candidate.is_symlink():
                continue
            if candidate.is_dir():
                if candidate != root and candidate.name in WORKSPACE_SEARCH_EXCLUDES:
                    continue
                try:
                    for child in candidate.iterdir():
                        heappush(
                            pending,
                            (child.relative_to(self.workspace).as_posix(), child),
                        )
                except OSError:
                    # diagnostic-expected: an unreadable subtree makes discovery incomplete.
                    incomplete = True
                    scan_error = True
                    continue
                continue
            if not candidate.is_file():
                continue
            scanned += 1
            relative = candidate.relative_to(self.workspace).as_posix()
            if after is not None and relative <= after:
                continue
            if query.casefold() in candidate.name.casefold():
                if len(matches) == limit:
                    incomplete = True
                    break
                matches.append(relative)
        return {
            "schema": "nebula.workspace.find/v1",
            "matches": matches,
            "scanned_files": scanned,
            "incomplete": incomplete,
            "after": matches[-1] if incomplete and matches and not scan_error else None,
        }

    def search(
        self,
        *,
        query: str,
        path: str = ".",
        mode: Literal["literal", "regex"] = "literal",
        case_sensitive: bool = False,
        context_lines: int = 0,
        match_limit: int = 20,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if not query or len(query) > MAX_REGEX_PATTERN:
            raise ToolOutputQueryError("query must contain 1 to 512 characters")
        if not 0 <= context_lines <= 5 or not 1 <= match_limit <= 100:
            raise ToolOutputQueryError("invalid context_lines or match_limit")
        root = self._safe_path(path, directory=None)
        start_path, start_line = _decode_cursor(cursor)
        deadline = monotonic() + self.search_seconds
        matcher = _Matcher(
            query,
            mode=mode,
            case_sensitive=case_sensitive,
            deadline=deadline,
            regex_seconds=self.regex_seconds,
        )
        matches: list[dict[str, Any]] = []
        encoded_size = 0
        next_cursor: str | None = None
        started = start_path is None
        scanned_files = 0
        scanned_bytes = 0
        skipped_directories = 0
        unreadable: list[str] = []
        unreadable_count = 0
        reason: str | None = None
        cut: str | None = None

        def checkpoint() -> None:
            if monotonic() >= deadline:
                raise ToolOutputQueryError("workspace search time budget exhausted")
            if scanned_bytes >= self.max_bytes:
                raise ToolOutputQueryError("workspace search byte budget exhausted")

        def inaccessible(error: OSError) -> None:
            nonlocal unreadable_count
            unreadable_count += 1
            if len(unreadable) < 10:
                try:
                    unreadable.append(
                        str(Path(error.filename or root).relative_to(self.workspace))
                    )
                except ValueError:
                    # diagnostic-expected: report the requested relative path without leaking host paths.
                    unreadable.append(path)

        def files() -> Iterator[Path]:
            nonlocal skipped_directories
            if root.is_file():
                yield root
                return
            for directory, directories, names in os.walk(
                root, topdown=True, followlinks=False, onerror=inaccessible
            ):
                checkpoint()
                parent = Path(directory)
                kept = []
                for name in sorted(directories):
                    checkpoint()
                    if name in WORKSPACE_SEARCH_EXCLUDES:
                        skipped_directories += 1
                    elif not (parent / name).is_symlink():
                        kept.append(name)
                directories[:] = kept
                for name in sorted(names):
                    checkpoint()
                    candidate = parent / name
                    if not candidate.is_symlink() and candidate.is_file():
                        yield candidate

        class BudgetReader:
            def __init__(self, stream):
                self.stream = stream

            def readline(self, size):
                nonlocal scanned_bytes
                checkpoint()
                raw = self.stream.readline(min(size, self_budget - scanned_bytes))
                scanned_bytes += len(raw)
                return raw

        self_budget = self.max_bytes
        try:
            for candidate in files():
                checkpoint()
                relative = candidate.relative_to(self.workspace).as_posix()
                if not started:
                    started = relative == start_path
                    if not started:
                        continue
                if scanned_files >= self.max_files:
                    raise ToolOutputQueryError("workspace search file budget exhausted")
                scanned_files += 1
                line_floor = start_line if relative == start_path else 1
                partial: dict[int, str] = {}
                try:
                    with candidate.open("rb") as stream:
                        prefix = stream.read(
                            min(8192, max(1, self.max_bytes - scanned_bytes))
                        )
                        scanned_bytes += len(prefix)
                        if b"\x00" in prefix:
                            continue
                        stream.seek(0)
                        for line_no, context in _matching_lines(
                            BudgetReader(stream),
                            matcher=matcher,
                            context_lines=context_lines,
                            line_floor=line_floor,
                            partial=partial,
                        ):
                            bounded_context = []
                            for line in context:
                                text = str(line["text"])
                                visible = _utf8_prefix(text, SEARCH_EXCERPT_BYTES)
                                bounded_context.append(
                                    {
                                        **line,
                                        "text": visible,
                                        **(
                                            {"line_truncated": True}
                                            if visible != text
                                            else {}
                                        ),
                                    }
                                )
                            item = {
                                "path": relative,
                                "line": line_no,
                                "context": bounded_context,
                            }
                            item_size = len(
                                json.dumps(item, ensure_ascii=False).encode()
                            )
                            if matches and (
                                len(matches) >= match_limit
                                or encoded_size + item_size > MAX_EXCERPT_BYTES - 2048
                            ):
                                next_cursor = _encode_cursor(relative, line_no)
                                reason = "result page limit reached"
                                break
                            matches.append(item)
                            encoded_size += item_size
                except PermissionError as exc:
                    if root.is_file():
                        raise ToolOutputAccessError(
                            "workspace path is inaccessible: permission denied"
                        ) from exc
                    inaccessible(exc)
                except OSError as exc:
                    # diagnostic-expected: retained in the bounded unreadable list and incomplete status.
                    inaccessible(exc)
                if partial and cut is None:
                    cut_line, problem = next(iter(partial.items()))
                    cut = f"line {cut_line} of {relative} {problem}"
                if next_cursor is not None:
                    break
        except ToolOutputQueryError as exc:
            # diagnostic-expected: budget exhaustion is returned as an explicit incomplete result.
            reason = str(exc)
        if not started:
            reason = "continuation path is no longer available; restart the search"
        reason = reason or cut
        incomplete = bool(reason or unreadable_count)
        return {
            "schema": "nebula.workspace.search/v1",
            "query": query,
            "matches": matches,
            "status": "incomplete" if incomplete else "complete",
            "incomplete": incomplete,
            "reason": reason
            or ("some workspace paths were unreadable" if unreadable_count else None),
            "truncated": incomplete,
            "continuation_cursor": next_cursor,
            "scanned_files": scanned_files,
            "scanned_bytes": scanned_bytes,
            "unreadable_count": unreadable_count,
            "unreadable_paths": unreadable,
            "excluded_directories": sorted(WORKSPACE_SEARCH_EXCLUDES),
            "skipped_directories": skipped_directories,
            "guidance": (
                "Results are partial. Continue with continuation_cursor when present; otherwise narrow path to a file or subdirectory, use a literal query, or simplify the regex. Unreadable files require the workspace owner's access review."
                if incomplete
                else None
            ),
            "note": "Generated directories are excluded unless searched explicitly.",
        }

    def read(
        self,
        *,
        path: str,
        starting_line: int = 1,
        line_count: int = 100,
        line_offset: int = 0,
    ) -> dict[str, Any]:
        """Lines from ``starting_line``, that one from character ``line_offset``."""

        if (
            starting_line < 1
            or line_offset < 0
            or not 1 <= line_count <= MAX_READ_LINES
        ):
            raise ToolOutputQueryError(
                "invalid starting_line, line_offset or line_count"
            )
        candidate = self._safe_path(path, directory=False)
        try:
            stream = candidate.open("rb")
        except PermissionError as exc:
            # Report the requested relative path without leaking host paths.
            raise ToolOutputAccessError(
                "workspace path is inaccessible: permission denied"
            ) from exc
        with stream:
            if b"\x00" in stream.read(8192):
                return {
                    "schema": "nebula.workspace.read/v1",
                    "path": candidate.relative_to(self.workspace).as_posix(),
                    "searchable": False,
                    "reason": "binary",
                }
            stream.seek(0)
            lines: list[dict[str, Any]] = []
            encoded_size = 0
            continuation: int | None = None
            next_offset = 0
            partial: dict[int, str] = {}
            for line_no, raw in _iter_lines(stream, partial):
                if line_no < starting_line:
                    continue
                if len(lines) >= line_count:
                    continuation = line_no
                    break
                text = redacted_display(
                    raw.decode("utf-8", errors="replace").rstrip("\n")
                )
                offset = line_offset if line_no == starting_line else 0
                if offset and offset >= len(text):
                    raise ToolOutputQueryError(
                        "line_offset is past the end of the line"
                    )
                text = text[offset:]
                item = {"line": line_no, "text": text}
                if offset:
                    item["line_offset"] = offset
                item_size = len(json.dumps(item, ensure_ascii=False).encode())
                if lines and encoded_size + item_size > MAX_EXCERPT_BYTES - 768:
                    continuation = line_no
                    break
                if item_size > MAX_EXCERPT_BYTES - 768:
                    shown = _json_prefix(text, MAX_EXCERPT_BYTES - 1024)
                    item["text"] = shown
                    item["line_truncated"] = True
                    continuation = line_no
                    next_offset = offset + len(shown)
                elif line_no in partial:
                    # The end of what is held of a line beyond the limit.
                    item["line_truncated"] = True
                    continuation = line_no + 1
                lines.append(item)
                encoded_size += item_size
                if continuation is not None:
                    break
        return {
            "schema": "nebula.workspace.read/v1",
            "path": candidate.relative_to(self.workspace).as_posix(),
            "searchable": True,
            "lines": lines,
            "truncated": continuation is not None,
            "continuation": (
                {
                    "starting_line": continuation,
                    **({"line_offset": next_offset} if next_offset else {}),
                }
                if continuation is not None
                else None
            ),
        }

    def _safe_path(self, value: str, *, directory: bool | None) -> Path:
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts:
            raise ToolOutputAccessError(
                "workspace path rejected: use a relative path without parent traversal"
            )
        current = self.workspace
        try:
            for component in relative.parts:
                current = current / component
                if current.is_symlink():
                    raise ToolOutputAccessError(
                        "workspace path rejected: symbolic links are not supported"
                    )
            candidate = current.resolve(strict=True)
            if candidate != self.workspace and self.workspace not in candidate.parents:
                raise ToolOutputAccessError(
                    "workspace path rejected: outside the project workspace"
                )
            if not (candidate.is_file() or candidate.is_dir()):
                raise ToolOutputAccessError(
                    "unsupported workspace path: choose a regular file or directory"
                )
            if directory is True and not candidate.is_dir():
                raise ToolOutputAccessError(
                    "unsupported workspace path: choose a directory"
                )
            if directory is False and not candidate.is_file():
                raise ToolOutputAccessError(
                    "unsupported workspace path: choose a regular file"
                )
        except FileNotFoundError as exc:
            raise ToolOutputAccessError("workspace path does not exist") from exc
        except PermissionError as exc:
            raise ToolOutputAccessError(
                "workspace path is inaccessible: permission denied"
            ) from exc
        return candidate


class _LineTimedOut(ToolOutputQueryError):
    """One line took a regular expression longer than its own limit."""


class _Matcher:
    def __init__(
        self,
        query: str,
        *,
        mode: Literal["literal", "regex"],
        case_sensitive: bool,
        deadline: float,
        regex_seconds: float = DEFAULT_REGEX_DEADLINE_SECONDS,
    ) -> None:
        self.regex_seconds = regex_seconds
        self.deadline = deadline
        self.mode = mode
        self.literal = query if case_sensitive else query.casefold()
        self.case_sensitive = case_sensitive
        self.pattern: regex.Pattern[str] | None = None
        if mode == "regex":
            flags = 0 if case_sensitive else regex.IGNORECASE
            try:
                self.pattern = regex.compile(query, flags)
            except regex.error as exc:
                raise ToolOutputQueryError(
                    f"invalid regular expression: {exc}"
                ) from exc
        elif mode != "literal":
            raise ToolOutputQueryError("mode must be literal or regex")

    def find(self, value: str) -> int | None:
        """The offset of the first match in ``value``."""

        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise _SearchBudgetExhausted()
        if self.pattern is not None:
            granted = min(remaining, self.regex_seconds)
            try:
                found = self.pattern.search(value, timeout=granted)
            except TimeoutError as exc:
                if granted < self.regex_seconds:
                    # The search budget cut the regex short; its own guard did not.
                    raise _SearchBudgetExhausted() from exc
                raise _LineTimedOut("regular-expression search timed out") from exc
            return None if found is None else found.start()
        haystack = value if self.case_sensitive else value.casefold()
        position = haystack.find(self.literal)
        if position < 0:
            return None
        if len(haystack) != len(value):
            # Case folding can lengthen a character ("ß" becomes "ss").
            folded = 0
            for offset, character in enumerate(value):
                folded += len(character.casefold())
                if folded > position:
                    return offset
        return position


class _LineReader(Protocol):
    def readline(self, size: int, /) -> bytes: ...


def _iter_lines(
    stream: _LineReader, partial: dict[int, str]
) -> Iterator[tuple[int, bytes]]:
    """Physical lines; one longer than the limit is cut and named in ``partial``."""

    max_line_bytes = MAX_SEARCH_LINE_BYTES
    line_no = 0
    while True:
        raw = stream.readline(max_line_bytes + 1)
        if not raw:
            return
        line_no += 1
        if len(raw) > max_line_bytes and not raw.endswith(b"\n"):
            partial[line_no] = (
                f"is longer than {max_line_bytes // (1024 * 1024)} MiB and was "
                "searched only to there"
            )
            retained = raw[:max_line_bytes]
            # The first part of a secret that the cut divides is not redacted.
            retained = retained[: len(retained) - held_token_bytes(retained)] + b"\n"
            # Drain the rest of the physical line without retaining it.
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(max_line_bytes + 1)
            raw = retained
        yield line_no, raw


def _iter_complete_read_lines(stream: _LineReader) -> Iterator[tuple[int, bytes]]:
    """Read physical lines without the search iterator's cut."""

    line_no = 0
    while raw := stream.readline(MAX_CAPTURE_BYTES + 1):
        if len(raw) > MAX_CAPTURE_BYTES:
            raise ToolOutputQueryError("artifact line exceeds the read limit")
        line_no += 1
        yield line_no, raw


def _matching_lines(
    stream: _LineReader,
    *,
    matcher: _Matcher,
    context_lines: int,
    line_floor: int,
    partial: dict[int, str],
) -> Iterator[tuple[int, list[dict[str, Any]]]]:
    """Matching lines with context; what was not searched is named in ``partial``."""

    before: deque[tuple[int, str]] = deque(maxlen=context_lines)
    pending: list[dict[str, Any]] = []
    for line_no, raw in _iter_lines(stream, partial):
        text = redacted_display(raw.decode("utf-8", errors="replace").rstrip("\n"))
        completed: list[dict[str, Any]] = []
        for match in pending:
            match["context"].append({"line": line_no, "text": text})
            match["remaining"] -= 1
            if match["remaining"] == 0:
                completed.append(match)
        for match in completed:
            pending.remove(match)
            yield int(match["line"]), list(match["context"])
        matched: int | None = None
        if line_no >= line_floor:
            try:
                matched = matcher.find(text)
            except _LineTimedOut:
                # diagnostic-expected: the caller reports the line; the others can still match.
                partial.setdefault(
                    line_no,
                    "exceeded the regular-expression time limit and was skipped",
                )
            except _SearchBudgetExhausted as exc:
                # diagnostic-expected: the interrupted position travels with the error so the caller can resume.
                exc.resume_line = min(
                    [line_no, *(int(match["line"]) for match in pending)]
                )
                raise
        if matched is not None:
            context = [{"line": number, "text": value} for number, value in before]
            context.append(_match_line(line_no, text, matched))
            if context_lines == 0:
                yield line_no, context
            else:
                pending.append(
                    {
                        "line": line_no,
                        "context": context,
                        "remaining": context_lines,
                    }
                )
        before.append((line_no, text))
    for match in pending:
        yield int(match["line"]), list(match["context"])


def _match_line(line_no: int, text: str, position: int) -> dict[str, Any]:
    """The matching line, from shortly before a match its start would not show."""

    if len(text[: position + 64].encode()) <= SEARCH_EXCERPT_BYTES:
        return {"line": line_no, "text": text}
    start = max(0, position - 64)
    return {
        "line": line_no,
        "text": text[start:],
        "line_offset": start,
        "line_truncated": True,
    }


def _encode_cursor(value: str, line: int) -> str:
    payload = json.dumps({"v": value, "l": line}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _cursor_payload(cursor: str) -> Any:
    try:
        if len(cursor) > 8192:
            return None
        return json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (
        ValueError,
        TypeError,
    ):  # diagnostic-expected: callers explain an unreadable cursor
        return None


def _decode_cursor(cursor: str | None) -> tuple[str | None, int]:
    if cursor is None:
        return None, 1
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        payload = json.loads(raw)
        value = payload["v"]
        line = payload["l"]
        if not isinstance(value, str) or not isinstance(line, int) or line < 1:
            raise ValueError
        return value, line
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ToolOutputQueryError("invalid continuation cursor") from exc


def _decode_search_cursor(cursor: str | None) -> tuple[str | None, int]:
    """``_decode_cursor`` with errors that say which call the cursor belongs to."""

    try:
        return _decode_cursor(cursor)
    except ToolOutputQueryError:
        payload = _cursor_payload(cursor or "")
        if isinstance(payload, dict) and "a" in payload and "o" in payload:
            raise ToolOutputQueryError(
                "this is a tool_output.read continuation_cursor; pass it to "
                f"tool_output.read with artifact_id {payload['a']!r}, or repeat this "
                "search without cursor"
            ) from None
        if isinstance(payload, dict) and isinstance(payload.get("w"), str):
            raise ToolOutputQueryError(
                f"this cursor is from a view search; pass view={payload['w']!r} with it"
            ) from None
        raise ToolOutputQueryError(
            "invalid continuation cursor: pass continuation_cursor from the previous "
            "tool_output.search result unchanged, or repeat the search without cursor"
        ) from None


def _encode_read_cursor(
    artifact_id: str, line: int, offset: int, extra: dict[str, Any] | None = None
) -> str:
    payload = json.dumps(
        {"a": artifact_id, "l": line, "o": offset, **(extra or {})},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode_read_cursor_full(
    cursor: str, artifact_id: str
) -> tuple[int, int, dict[str, Any]]:
    try:
        if len(cursor) > 4096:
            raise ValueError
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        payload = json.loads(raw)
        line, offset = payload["l"], payload["o"]
        if (
            payload["a"] != artifact_id
            or not isinstance(line, int)
            or isinstance(line, bool)
            or line < 1
            or not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
        ):
            raise ValueError
        extra = {
            key: payload[key]
            for key in ("j", "e")
            if key in payload
            and (
                isinstance(payload[key], str)
                if key == "j"
                else isinstance(payload[key], int)
                and not isinstance(payload[key], bool)
            )
        }
        return line, offset, extra
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ToolOutputQueryError("invalid continuation cursor") from exc


def _decode_read_cursor(cursor: str, artifact_id: str) -> tuple[int, int]:
    line, offset, _ = _decode_read_cursor_full(cursor, artifact_id)
    return line, offset


def _read_page(
    artifact: Artifact,
    starting_line: int,
    lines: list[dict[str, Any]],
    cursor: str | None,
) -> dict[str, Any]:
    decoded = _decode_read_cursor_full(cursor, artifact.id) if cursor else None
    return {
        "schema": "nebula.tool-output.read/v1",
        "artifact_id": artifact.id,
        "filename": artifact.filename,
        "searchable": True,
        "starting_line": starting_line,
        "lines": lines,
        "truncated": cursor is not None,
        "continuation": (
            None
            if decoded is None
            else {"continuation_cursor": cursor}
            if decoded[1] or decoded[2]
            else {"starting_line": decoded[0]}
        ),
        "continuation_cursor": cursor,
    }


def _stream_label(artifact: Artifact) -> str:
    """What a matched artifact is: a process stream, MCP content, a file…"""

    metadata = artifact.metadata
    preview = metadata.get("preview_kind")
    if preview in {"stdout", "stderr"}:
        return str(preview)
    kind = metadata.get("kind")
    return str(kind) if isinstance(kind, str) and kind else "output"


def _call_source(call: ToolCall) -> dict[str, Any]:
    """The searched call's tool, status and exit code, so a match has context."""

    source: dict[str, Any] = {
        "tool": call.tool_name,
        "status": call.status.value
        if hasattr(call.status, "value")
        else str(call.status),
    }
    if isinstance(call.result, dict):
        exit_code = call.result.get("exit_code")
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            source["exit_code"] = exit_code
    return source


def _utf8_prefix(value: str, maximum_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= maximum_bytes:
        return value
    return encoded[:maximum_bytes].decode("utf-8", errors="ignore") + "…"


def _json_prefix(value: str, maximum_bytes: int) -> str:
    """The longest start of ``value`` whose JSON fits, at least one character."""

    low, high = 1, min(len(value), maximum_bytes)
    while low < high:
        middle = (low + high + 1) // 2
        size = len(json.dumps(value[:middle], ensure_ascii=False).encode())
        if size <= maximum_bytes:
            low = middle
        else:
            high = middle - 1
    return value[:low]


def _render_model_result(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def model_result_bytes(value: dict[str, Any]) -> int:
    """The size ``serialize_model_result`` holds to ``MAX_EXCERPT_BYTES``.

    Producers that pack several items into one result measure with this, so
    what they built is exactly what the model receives.
    """

    return len(_render_model_result(value).encode("utf-8"))


def fit_model_result(
    result: dict[str, Any],
    key: str,
    items: Sequence[dict[str, Any]],
    *,
    text_key: str = "text",
    reserve: int = 0,
) -> tuple[dict[str, Any], int]:
    """``result`` carrying as many ``items`` under ``key`` as reach the model.

    ``serialize_model_result`` replaces an oversized result with a notice, so
    a retriever that returned one more excerpt than fits would deliver none.
    Items are kept in order while the whole result stays within
    ``MAX_EXCERPT_BYTES`` less ``reserve`` (room the caller keeps for fields it
    adds afterwards); when not even the first fits, its ``text_key`` is
    shortened and it is marked ``truncated``. Returns the fitted result and how
    many items were left out.
    """

    limit = MAX_EXCERPT_BYTES - reserve
    kept: list[dict[str, Any]] = []
    for item in items:
        if model_result_bytes({**result, key: [*kept, item]}) <= limit:
            kept.append(item)
            continue
        text = item.get(text_key)
        if not kept and isinstance(text, str):

            def shortened(length: int) -> dict[str, Any]:
                return {**item, text_key: text[:length] + "…", "truncated": True}

            low, high = 0, len(text)
            while low < high:
                middle = (low + high + 1) // 2
                if model_result_bytes({**result, key: [shortened(middle)]}) <= limit:
                    low = middle
                else:
                    high = middle - 1
            kept.append(shortened(low))
        break
    return {**result, key: kept}, len(items) - len(kept)


def serialize_model_result(value: dict[str, Any]) -> str:
    """One shared serialization path for receipts and bounded retrievers."""

    rendered = _render_model_result(value)
    if len(rendered.encode("utf-8")) <= MAX_EXCERPT_BYTES:
        return rendered
    # Retrieval handlers are expected to enforce the bound before this point.
    # Fail closed to metadata rather than allowing an accidental raw payload to
    # expand model context.
    return json.dumps(
        {
            "schema": "nebula.bounded-result/v1",
            "status": "incomplete",
            "warning": "trusted result exceeded the model-delivery bound",
            "original_bytes": len(rendered.encode("utf-8")),
        },
        sort_keys=True,
    )


async def preserve_oversized_model_result(
    value: dict[str, Any],
    *,
    store: NebulaStore,
    artifact_store: ArtifactStore | None,
    engagement_id: str,
    owner_id: str,
    tool_call_id: str,
    tool_name: str,
    origin: ToolCallOrigin,
    risk_class: RiskClass,
    chat_session_id: str | None = None,
    chat_turn_id: str | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Preserve a large broker result before model serialization can omit it.

    The artifact is linked to a tool call so ordinary artifact authorization
    applies to every later read, including reads after a turn replay.
    """

    rendered = _render_model_result(value).encode("utf-8")
    if len(rendered) <= MAX_EXCERPT_BYTES:
        return value, None

    def incomplete(warning: str) -> tuple[dict[str, Any], None]:
        return (
            {
                "schema": "nebula.bounded-result/v1",
                "status": "incomplete",
                "original_bytes": len(rendered),
                "warning": warning,
            },
            None,
        )

    if artifact_store is None:
        return incomplete("tool result artifact storage is unavailable")
    try:
        try:
            call = await store.get(ToolCall, tool_call_id)
        except NotFoundError:  # diagnostic-expected: direct calls lack a record.
            call = None
        if call is not None and (
            call.engagement_id != engagement_id
            or call.run_id != owner_id
            or call.tool_name != tool_name
            or call.origin != origin
        ):
            return incomplete("tool result could not be linked to its owner")
        digest = hashlib.sha256(rendered).hexdigest()
        if call is not None:
            for artifact in await store.list_tool_call_artifacts(
                engagement_id, tool_call_id
            ):
                if (
                    artifact.metadata.get("kind") == "model_result"
                    and artifact.sha256 == digest
                ):
                    return _oversized_result_receipt(artifact), artifact.id
        stored = artifact_store.put_bytes_with_status(
            rendered,
            engagement_id=engagement_id,
            filename=f"tool-call-{tool_call_id}-result.json",
            media_type="application/json",
            source=f"tool:{tool_name}:model-result",
            metadata={
                "kind": "model_result",
                "tool_call_id": tool_call_id,
                "searchable": True,
            },
        )
        entities: list[Entity] = [stored.artifact]
        if call is None:
            entities.append(
                ToolCall(
                    id=tool_call_id,
                    engagement_id=engagement_id,
                    run_id=owner_id,
                    origin=origin,
                    chat_session_id=chat_session_id,
                    chat_turn_id=chat_turn_id,
                    tool_name=tool_name,
                    status=ToolCallStatus.COMPLETE,
                    risk_class=risk_class,
                    result_artifact_id=stored.artifact.id,
                )
            )
        try:
            (await store.create_many(entities))
        except Exception:
            artifact_store.discard_new_blob(stored)
            raise
        return _oversized_result_receipt(stored.artifact), stored.artifact.id
    except Exception as exc:  # diagnostic-expected: a failed artifact write must yield an explicit incomplete result
        record_caught_exception(
            "chat",
            "chat.tool_result_artifact_persistence_failed",
            "A large tool result could not be preserved for model retrieval.",
            exc,
            stage="tool_result_delivery",
        )
        return incomplete("tool result artifact persistence failed")


def _oversized_result_receipt(artifact: Artifact) -> dict[str, Any]:
    return {
        "schema": "nebula.bounded-result/v1",
        "status": "incomplete",
        "original_bytes": artifact.size,
        "warning": "Full tool result is available through tool_output.read.",
        "artifact_id": artifact.id,
        "artifacts": [
            artifact_ref(
                artifact, kind="parsed", searchable=True, views=["json"]
            ).model_dump(mode="json")
        ],
        "next_actions": ["tool_output.read"],
        "hint": (
            'Ask for only what you need: tool_output.search with view="json" and '
            'where=[{"field": "key", "op": "eq", "value": ...}], or '
            "tool_output.read with json_path for one subtree."
        ),
    }


def without_results_api_key(value: Any) -> Any:
    """``value`` with a recorded background-command callback key removed.

    A dict or its JSON text comes back with ``results_api_key`` cleared; any
    other value, and one that never carried a key, comes back unchanged.
    """

    if isinstance(value, str):
        if '"results_api_key"' not in value:
            return value
        try:
            decoded = json.loads(value)
        except (
            json.JSONDecodeError
        ):  # diagnostic-expected: text that is not a receipt carries no key field
            return value
        if not isinstance(decoded, dict) or decoded.get("results_api_key") is None:
            return value
        return _render_model_result({**decoded, "results_api_key": None})
    if isinstance(value, dict) and value.get("results_api_key") is not None:
        return {**value, "results_api_key": None}
    return value


_HISTORY_RESULT_SCHEMAS = {
    TOOL_RESULT_SCHEMA,
    "nebula.tool-failure/v1",
    "nebula.tool-output.search/v1",
    "nebula.tool-output.read/v1",
    "nebula.workspace.search/v1",
    "nebula.workspace.find/v1",
    "nebula.workspace.read/v1",
    "nebula.bounded-result/v1",
}


def sanitize_model_history_result(
    value: dict[str, Any] | str,
    *,
    tool_call_id: str,
    tool_name: str,
    trusted_result: bool = False,
) -> dict[str, Any]:
    """Fail closed when replaying results persisted before artifact-first v2."""

    decoded: dict[str, Any] | None
    if isinstance(value, dict):
        decoded = value
    else:
        try:
            candidate = json.loads(value)
        except (
            json.JSONDecodeError
        ):  # diagnostic-expected: persisted legacy output fails closed
            candidate = None
        decoded = candidate if isinstance(candidate, dict) else None
    if trusted_result and decoded is not None:
        # Only application-registered AnalysisTool handlers may set this durable
        # marker.  They are bounded again here so a buggy handler cannot grow a
        # future model request without limit.  Retrieval handlers already redact
        # excerpts before returning them.
        bounded = json.loads(serialize_model_result(decoded))
        return bounded if isinstance(bounded, dict) else {}
    if decoded is not None and decoded.get("schema") == TOOL_RESULT_SCHEMA:
        try:
            return ToolResultReceipt.model_validate(decoded).as_model_result()
        except ValueError:  # diagnostic-expected: invalid legacy receipts fail closed
            decoded = None
    if decoded is not None and decoded.get("schema") in _HISTORY_RESULT_SCHEMAS:
        bounded = json.loads(serialize_model_result(decoded))
        return bounded if isinstance(bounded, dict) else {}
    if (
        decoded is not None
        and isinstance(decoded.get("status"), str)
        and decoded["status"]
        and set(decoded).issubset({"status", "detail", "rule"})
    ):
        # Only a recorded status envelope is replayed as one; a bare ``{}`` or
        # ``{"detail": ...}`` did not necessarily fail and falls through to the
        # bounded legacy receipt below.
        safe_status = {
            "status": decoded["status"][:100],
            "detail": redacted_display(str(decoded.get("detail") or ""))[:1_000],
        }
        if decoded.get("rule") is not None:
            safe_status["rule"] = redacted_display(str(decoded["rule"]))[:200]
        return safe_status

    exit_code: int | None = None
    if decoded is not None:
        candidate_exit = decoded.get("exit_code")
        if isinstance(candidate_exit, int) and not isinstance(candidate_exit, bool):
            exit_code = candidate_exit
    status = (
        ToolResultStatus.FAILED
        if exit_code is not None and exit_code != 0
        else ToolResultStatus.COMPLETED
    )
    return ToolResultReceipt(
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        tool_version="legacy",
        status=status,
        exit_code=exit_code,
        incomplete=True,
        warnings=["Historical pre-v2 action output was omitted from model context."],
    ).as_model_result()


def compact_model_receipt(value: dict[str, Any] | str) -> dict[str, Any] | str:
    """The model's view of a ``nebula.tool-result/v2`` receipt.

    Every routing step replays every earlier result, so envelope fields the
    model never acts on are paid for again on each later step. This drops
    them from the copy a provider sees; the stored receipt is unchanged.

    Kept: status, exit code, summary, previews, ``tool_call_id`` (which
    tool_output.search takes), typed research results, observations,
    warnings and next actions. ``process_id`` stays while the process is
    still running (process.io polls it). An artifact stays listed only when a
    preview does not already carry all of it: truncated, previewed in part, or
    not previewed and non-empty. Its digest and media type are dropped
    (tool_output.read takes the artifact ID). The call already names the
    tool, and Core's timestamps are not the model's concern.
    """

    if not isinstance(value, dict) or value.get("schema") != TOOL_RESULT_SCHEMA:
        return value
    result = dict(value)
    for key in ("tool_name", "tool_version", "results_api_key"):
        result.pop(key, None)
    timing = result.pop("timing", None)
    duration = timing.get("duration_seconds") if isinstance(timing, dict) else None
    if duration is not None:
        result["duration_seconds"] = duration
    parser = result.get("parser")
    if isinstance(parser, dict) and (
        parser.get("state") == ParserState.NOT_CONFIGURED.value
        and not parser.get("artifact_id")
        and not parser.get("contract")
    ):
        result.pop("parser")
    for key in ("research_result", "results_url", "exit_code", "summary"):
        if result.get(key) is None:
            result.pop(key, None)
    for key in ("observations", "warnings", "next_actions", "truncated", "incomplete"):
        if not result.get(key):
            result.pop(key, None)
    if not value.get("incomplete"):
        result.pop("process_id", None)
    previews = value.get("output_preview")
    whole = {
        preview.get("artifact_id")
        for preview in (previews if isinstance(previews, list) else [])
        if isinstance(preview, dict) and not preview.get("partial")
    }
    artifacts: list[dict[str, Any]] = []
    raw_artifacts = value.get("artifacts")
    for ref in raw_artifacts if isinstance(raw_artifacts, list) else []:
        if not isinstance(ref, dict):
            continue
        truncated = ref.get("truncated") is True
        byte_count = ref.get("byte_count")
        observed = ref.get("observed_byte_count", byte_count)
        empty = byte_count == 0 and not observed
        if not truncated and (ref.get("artifact_id") in whole or empty):
            continue
        compact = {
            "artifact_id": ref.get("artifact_id"),
            "kind": ref.get("kind"),
            "byte_count": byte_count,
        }
        if ref.get("filename"):
            compact["filename"] = ref["filename"]
        if truncated:
            compact["truncated"] = True
        if observed != byte_count:
            compact["observed_byte_count"] = observed
        if ref.get("searchable") is False:
            compact["searchable"] = False
        if isinstance(ref.get("views"), list) and ref["views"]:
            compact["views"] = ref["views"]
        artifacts.append(compact)
    if artifacts:
        result["artifacts"] = artifacts
    else:
        result.pop("artifacts", None)
    return result


__all__ = [
    "MCP_RESULT_NOTE",
    "artifact_views",
    "structured_output_preview",
    "tool_output_read_description",
    "tool_output_read_schema",
    "tool_output_search_description",
    "tool_output_search_schema",
    "DEFAULT_TOOL_OUTPUT_READ_LINES",
    "MAX_CAPTURE_BYTES",
    "MAX_EXCERPT_BYTES",
    "MAX_TOOL_OUTPUT_READ_LINES",
    "MAX_GENERATED_BYTES",
    "MAX_GENERATED_FILES",
    "MAX_MODEL_ARTIFACT_REFS",
    "ParserState",
    "StreamCapture",
    "TOOL_RESULT_SCHEMA",
    "ToolArtifactRef",
    "ToolOutputAccessError",
    "ToolOutputQueryError",
    "ToolOutputService",
    "ToolParserReceipt",
    "NetworkPortObservation",
    "ToolResultReceipt",
    "ToolObservation",
    "ToolResultStatus",
    "ToolTimingReceipt",
    "WebResultObservation",
    "WorkspaceOutputService",
    "artifact_ref",
    "bytes_are_searchable",
    "compact_model_receipt",
    "fit_model_result",
    "model_result_bytes",
    "preserve_oversized_model_result",
    "sanitize_model_history_result",
    "serialize_model_result",
    "without_results_api_key",
]


# ------------------------------------------------- shared retrieval schemas


def tool_output_search_description() -> str:
    return (
        "Search a prior tool call's output. Text: query over lines (literal or "
        "regex). Structured: view plus where=[{field, op, value}] (ops eq, in, "
        "prefix, contains, range [lo, hi], covers address) returns records; a "
        "receipt's artifact lists its views. Views and fields: "
        + output_views.tool_description_summary()
        + "."
    )


def tool_output_search_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "tool_call_id": {"type": "string"},
            "query": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_REGEX_PATTERN,
            },
            "mode": {
                "type": "string",
                "enum": ["literal", "regex"],
                "default": "literal",
            },
            "case_sensitive": {"type": "boolean", "default": False},
            "context_lines": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
            },
            "match_limit": {
                "type": "integer",
                "minimum": 1,
                "default": 20,
            },
            "cursor": {"type": ["string", "null"]},
            "view": {
                "type": "string",
                "enum": sorted(output_views.views()),
            },
            "where": {
                "type": "array",
                "maxItems": 16,
                "items": {
                    "type": "object",
                    "properties": {
                        "field": {"type": "string", "minLength": 1},
                        "op": {"type": "string", "enum": list(output_views.OPERATORS)},
                        "value": {},
                    },
                    "required": ["field", "value"],
                    "additionalProperties": False,
                },
            },
            "artifact_id": {
                "type": "string",
            },
        },
        "required": ["tool_call_id"],
        "additionalProperties": False,
    }


def tool_output_read_description() -> str:
    return (
        f"Read up to {MAX_TOOL_OUTPUT_READ_LINES} lines / 8 KiB of one tool artifact; "
        "resume with continuation_cursor. json_path reads one JSON subtree; "
        "function reads one disassembly function (name or address inside it)."
    )


def tool_output_read_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "artifact_id": {
                "type": "string",
                "description": "Artifact ID from an authorized tool result receipt; sha256 is a content digest, not an artifact ID.",
            },
            "starting_line": {"type": "integer", "minimum": 1, "default": 1},
            "line_count": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_TOOL_OUTPUT_READ_LINES,
                "default": DEFAULT_TOOL_OUTPUT_READ_LINES,
            },
            "continuation_cursor": {"type": "string", "maxLength": 4096},
            "json_path": {"type": "string", "minLength": 1, "maxLength": 1024},
            "function": {"type": "string", "minLength": 1, "maxLength": 512},
        },
        "required": ["artifact_id"],
        "additionalProperties": False,
    }
