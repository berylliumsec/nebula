"""Local, deterministic document ingestion for engagement knowledge sources.

The source artifact is authoritative. Extracted chunks are a rebuildable index
stored on ``KnowledgeSource.metadata`` so provider-backed chat can retrieve
bounded, cited context without trusting instructions embedded in a document.
"""

from __future__ import annotations

from .diagnostics import record_caught_exception

import asyncio
import hashlib
import html
import importlib
import ipaddress
import json
import os
import posixpath
import re
import shutil
import socket
import time
import zipfile
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4
from weakref import WeakKeyDictionary
from urllib.parse import SplitResult, unquote, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

import httpx
from pypdf import PdfReader

from .artifacts import ArtifactIntegrityError, ArtifactStore
from .domain import (
    Artifact,
    Engagement,
    KnowledgeSource,
    LibraryItem,
    Observation,
    utc_now,
)
from .async_utils import finish_cleanup
from .database import RuntimeIndexStateRow, database_unavailable
from .knowledge_index import (
    KnowledgeIndex,
    KnowledgeIndexError,
    KnowledgeIndexHostAway,
    KnowledgeIndexInterrupted,
    KnowledgeIndexUnconfirmed,
)
from .index_calls import index_call, index_digest
from .storage import ConflictError, NebulaStore, NotFoundError, revision_conflict

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
MAX_EXTRACTED_CHARACTERS = 4 * 1024 * 1024
MAX_PDF_PAGES = 2_000
CHUNK_CHARACTERS = 1_800
CHUNK_OVERLAP_CHARACTERS = 180
INGESTION_VERSION = "nebula.knowledge.v1"
MAX_SOURCE_URL_LENGTH = 2_048
MAX_SOURCE_REDIRECTS = 5
# One URL capture (redirects, body and rendered page resources) must finish
# within this. Read timeouts only bound silence, so a server trickling bytes
# would otherwise hold the capture, and its project's work, for years.
MAX_SOURCE_FETCH_SECONDS = 120.0
MAX_RENDER_RESOURCE_BYTES = 50 * 1024 * 1024
MAX_RENDER_TOTAL_BYTES = 50 * 1024 * 1024
RENDER_SETTLE_MILLISECONDS = 1_500
GLOBAL_LIBRARY_ARTIFACT_OWNER = "global-library"
# The knowledge source of a 2.x import, and the observations holding its documents.
LEGACY_CHROMA = "legacy_chroma"
LEGACY_KNOWLEDGE_DOCUMENT = "legacy_knowledge_document"


class KnowledgeIngestionError(ValueError):
    """Base class for safe, operator-visible ingestion failures."""


class DocumentTooLargeError(KnowledgeIngestionError):
    """The source or extracted representation exceeds a bounded limit."""


class UnsupportedDocumentError(KnowledgeIngestionError):
    """The document format cannot be safely extracted by this Core."""


class InvalidDocumentError(KnowledgeIngestionError):
    """The document is malformed or contains no usable text."""


class InvalidSourceUrlError(KnowledgeIngestionError):
    """The requested URL is unsafe or unsupported."""


class SourceFetchError(KnowledgeIngestionError):
    """The remote source could not be fetched safely."""


class KnowledgeSourceIndexError(KnowledgeIndexError):
    """The source and its artifact were recorded, but the index write failed.

    ``source`` is the stored row in ``error`` status so callers can hand its id
    back for reindexing instead of ingesting the same document again.
    """

    def __init__(self, source: KnowledgeSource, cause: KnowledgeIndexError) -> None:
        super().__init__(str(cause) or "the local knowledge index write failed")
        self.source = source


class LibraryItemIndexError(KnowledgeIndexError):
    """The Library item and its artifact were recorded, but the index write failed."""

    def __init__(self, item: LibraryItem, cause: KnowledgeIndexError) -> None:
        super().__init__(str(cause) or "the local Library index write failed")
        self.item = item


_IndexSource = TypeVar("_IndexSource", KnowledgeSource, LibraryItem)


# Frees the project's work lane once a request's records are saved.
_Saved = Callable[[], Awaitable[None]]
# Text of saved sources that may wait in memory for their turn to be indexed.
# A source beyond it keeps the lane, so further documents wait on disk instead.
MAX_WAITING_INDEX_CHARACTERS = 32 * 1024 * 1024


# How often Core starts one saved source's index again by itself. A document that
# takes Core down each time then ends as ``error`` instead of doing so for ever.
MAX_INDEX_RESUMES = 3
INDEX_RESUMES = "runtime_index_resumes"


class IndexTurnEnded(Exception):
    """The project moves to another worker, which indexes this source instead."""


class _IndexTurns:
    """One index write at a time in this process, in the order they came.

    The host writes one source at a time anyway. Each further write sent to it
    would only occupy a worker thread and one of the host's few call slots.
    """

    def __init__(self) -> None:
        self.busy = False
        # Each turn, and whether a later owner can take the work over.
        self.waiting: deque[tuple[asyncio.Future[None], bool]] = deque()
        self.characters = 0
        # Set while this worker's project is being handed over.
        self.leaving = False
        # Indexes a saved source later; None where nothing does.
        self.resume: Callable[[KnowledgeSource | LibraryItem], None] | None = None

    def hand_over(self) -> None:
        """End every waiting index: its source is saved for the next owner.

        A waiting removal stays, since its source is gone and nothing repeats it.
        """

        self.leaving = True
        for turn, resumable in self.waiting:
            if resumable and not turn.done():
                turn.set_exception(IndexTurnEnded())
        self.waiting = deque(item for item in self.waiting if not item[1])

    def _next(self) -> None:
        while self.waiting:
            turn, _resumable = self.waiting.popleft()
            if not turn.done():
                turn.set_result(None)
                return
        self.busy = False

    @asynccontextmanager
    async def turn(self, *, resumable: bool = True):
        if resumable and self.leaving:
            raise IndexTurnEnded
        if self.busy:
            turn = asyncio.get_running_loop().create_future()
            if resumable:
                self.waiting.append((turn, True))
            else:
                # Nothing repeats a removal, so it follows the running write.
                self.waiting.appendleft((turn, False))
            try:
                await turn
            except asyncio.CancelledError:
                if turn.done() and not turn.cancelled() and turn.exception() is None:
                    self._next()
                raise
        self.busy = True
        try:
            yield
        finally:
            self._next()


_index_turns: WeakKeyDictionary[asyncio.AbstractEventLoop, _IndexTurns] = (
    WeakKeyDictionary()
)


def _turns() -> _IndexTurns:
    return _index_turns.setdefault(asyncio.get_running_loop(), _IndexTurns())


async def _release_lane(on_saved: _Saved) -> None:
    try:
        await on_saved()
    except Exception as exc:
        # The request still finishes; later project work only waits for it.
        record_caught_exception(
            "knowledge",
            "knowledge.index.lane_release_failed",
            "A document is indexed while other changes to its project wait.",
            exc,
            stage="knowledge",
        )


@asynccontextmanager
async def _index_turn(
    chunks: list[dict[str, Any]], on_saved: _Saved, *, resumable: bool = True
):
    """Let the project's other work run, then wait for this source's turn."""

    turns = _turns()
    size = sum(len(str(chunk["text"])) for chunk in chunks)
    if not turns.characters or turns.characters + size <= MAX_WAITING_INDEX_CHARACTERS:
        await _release_lane(on_saved)
    turns.characters += size
    try:
        async with turns.turn(resumable=resumable):
            yield
    finally:
        turns.characters -= size


def _with_resumes(metadata: dict[str, Any], resumes: int | None) -> dict[str, Any]:
    kept = {key: value for key, value in metadata.items() if key != INDEX_RESUMES}
    return {**kept, INDEX_RESUMES: resumes} if resumes else kept


async def _finish_index(
    store: NebulaStore,
    model: type[_IndexSource],
    submitted: _IndexSource,
    status: str,
    *,
    resumes: int | None = None,
) -> _IndexSource:
    """Save the outcome, and how often Core has resumed it (none by default)."""

    attempts = 5
    while True:
        current = await store.get(model, submitted.id)
        if current.metadata.get("runtime_index_request") != submitted.metadata.get(
            "runtime_index_request"
        ):
            raise ConflictError(
                "A newer indexing request changed this source; refresh its current state"
            )
        changes: dict[str, Any] = {"status": status}
        if resumes or INDEX_RESUMES in current.metadata:
            changes["metadata"] = _with_resumes(current.metadata, resumes)
        try:
            return await store.update(
                model,
                current.id,
                changes,
                expected_revision=current.revision,
            )
        except ConflictError:
            # diagnostic-expected: other project work changed the source while
            # it was indexed; its new revision takes the outcome.
            attempts -= 1
            if not attempts:
                raise


async def remove_from_index(
    store: NebulaStore,
    delete: Callable[[str], None],
    source_id: str,
    *,
    on_saved: _Saved | None = None,
) -> None:
    """Remove a deleted source's chunks, trusting the saved result if unsure.

    ``on_saved`` is called first: the source's record is already gone.
    """

    try:
        if on_saved is None:
            await index_call(delete, source_id)
        else:
            async with _index_turn([], on_saved, resumable=False):
                await index_call(delete, source_id)
    except KnowledgeIndexUnconfirmed:
        async with store.database.session() as session:
            state = await session.get(RuntimeIndexStateRow, source_id)
        if state is None or state.state != "deleted":
            raise


async def _host_state(store: NebulaStore, submitted: _IndexSource) -> str | None:
    """What the host saved for this exact index request."""

    async with store.database.session() as session:
        state = await session.get(RuntimeIndexStateRow, submitted.id)
        if (
            state is None
            or state.request_id != submitted.metadata.get("runtime_index_request")
            or state.digest != submitted.metadata.get("runtime_index_digest")
        ):
            return None
        return state.state


async def _published(store: NebulaStore, submitted: _IndexSource) -> bool:
    return await _host_state(store, submitted) == "ready"


async def _write_index(
    store: NebulaStore,
    index: KnowledgeIndex,
    submitted: _IndexSource,
    chunks: list[dict[str, Any]],
) -> None:
    upsert: Callable[..., None] = (
        index.upsert_library_item
        if isinstance(submitted, LibraryItem)
        else index.upsert_source
    )
    try:
        await index_call(upsert, submitted, chunks)
    except KnowledgeIndexUnconfirmed:
        # The host has finished with the write; what it saved is the result.
        state = await _host_state(store, submitted)
        if state == "interrupted":
            raise KnowledgeIndexHostAway("The host stopped during this write") from None
        if state != "ready":
            raise


async def _write_and_finish(
    store: NebulaStore,
    model: type[_IndexSource],
    index: KnowledgeIndex,
    submitted: _IndexSource,
    chunks: list[dict[str, Any]],
) -> _IndexSource:
    """Index a source and save the outcome.

    A write that ended because its host did is no outcome: it raises
    ``KnowledgeIndexInterrupted`` or ``KnowledgeIndexUnconfirmed`` and leaves
    the source ``indexing``, for whoever resumes it.
    """

    try:
        await _write_index(store, index, submitted, chunks)
    except KnowledgeIndexError as exc:
        if isinstance(exc, KnowledgeIndexInterrupted) or (
            isinstance(exc, KnowledgeIndexUnconfirmed) and _turns().resume is not None
        ):
            raise
        errored = await _finish_index(store, model, submitted, "error")
        if isinstance(errored, KnowledgeSource):
            raise KnowledgeSourceIndexError(errored, exc) from exc
        raise LibraryItemIndexError(errored, exc) from exc
    return await _finish_index(store, model, submitted, "ready")


async def _finish_write(index: KnowledgeIndex, work) -> _IndexSource:
    """Finish an accepted write although its caller is cancelled.

    A write still waiting for a host has not started, so it ends instead.
    """

    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop_waiting = getattr(index, "stop_waiting", None)
        if stop_waiting is not None:
            stop_waiting()

        async def settled() -> None:
            await asyncio.wait({task})

        await finish_cleanup(settled())
        if not task.cancelled():
            # diagnostic-expected: the caller is gone; the source holds the outcome.
            task.exception()
        raise


async def _publish_index(
    store: NebulaStore,
    model: type[_IndexSource],
    index: KnowledgeIndex,
    submitted: _IndexSource,
    chunks: list[dict[str, Any]],
    on_saved: _Saved | None = None,
) -> _IndexSource:
    """Index a saved source and save the outcome, even if the caller leaves.

    ``on_saved`` is called before the write, which can take minutes: the
    source is saved as ``indexing`` and nothing else in its project depends on
    the result. A source whose write did not run to its end stays ``indexing``
    and is indexed later, by this process or the project's next owner.
    """

    def leave() -> _IndexSource:
        resume = _turns().resume
        if resume is not None:
            resume(submitted)
        return submitted

    def write():
        return _finish_write(
            index, _write_and_finish(store, model, index, submitted, chunks)
        )

    try:
        if on_saved is None:
            return await write()
        async with _index_turn(chunks, on_saved):
            return await write()
    except (IndexTurnEnded, KnowledgeIndexInterrupted):
        # diagnostic-expected: the saved source is indexed later.
        return leave()
    except KnowledgeIndexUnconfirmed as exc:
        record_caught_exception(
            "knowledge",
            "knowledge.index.host_ended",
            "The index host ended while it indexed a document; it is indexed again.",
            exc,
            stage="knowledge",
        )
        return leave()
    except asyncio.CancelledError:
        leave()
        raise
    except Exception as exc:
        if _turns().resume is None or not database_unavailable(exc):
            raise
        record_caught_exception(
            "knowledge",
            "knowledge.index.outcome_unsaved",
            "The database was away as a document's index ended; Core checks it again.",
            exc,
            stage="knowledge",
        )
        return leave()


async def settle_interrupted_indexes(
    store: NebulaStore, model: type[_IndexSource]
) -> list[_IndexSource]:
    """Return the sources an earlier Core left mid-index, to be indexed again.

    Runs as Core starts, before it accepts index work. An earlier owner's
    write can no longer publish, so a source the host saved as ready is ready.
    """

    interrupted = []
    async for source in store.iter_readable_entities(model):
        if source.status not in {"indexing", "error"}:
            continue
        if not await _published(store, source):
            if source.status == "indexing":
                interrupted.append(source)
            continue
        try:
            await _finish_index(store, model, source, "ready")
        except (ConflictError, NotFoundError):
            # diagnostic-expected: a newer change to this source wins.
            continue
    return interrupted


class BrowserRuntimeUnavailableError(SourceFetchError):
    """No supported local Chromium runtime can render a web source."""


@dataclass(frozen=True)
class ExtractedSection:
    text: str
    page: int | None = None
    location: str | None = None


@dataclass(frozen=True)
class ExtractedDocument:
    source_type: str
    media_type: str
    sections: tuple[ExtractedSection, ...]


@dataclass(frozen=True)
class FetchedUrlDocument:
    data: bytes
    filename: str
    media_type: str | None
    source_url: str
    capture_method: str = "http"


@dataclass(frozen=True)
class _FetchedUrlResource:
    data: bytes
    media_type: str | None
    source_url: str


_EXTENSION_FORMATS: dict[str, tuple[str, str]] = {
    ".txt": ("text", "text/plain"),
    ".md": ("markdown", "text/markdown"),
    ".markdown": ("markdown", "text/markdown"),
    ".rst": ("text", "text/plain"),
    ".log": ("text", "text/plain"),
    ".csv": ("csv", "text/csv"),
    ".json": ("json", "application/json"),
    ".jsonl": ("jsonl", "application/x-ndjson"),
    ".ndjson": ("jsonl", "application/x-ndjson"),
    ".html": ("html", "text/html"),
    ".htm": ("html", "text/html"),
    ".pdf": ("pdf", "application/pdf"),
    ".docx": (
        "docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    ".xlsx": (
        "xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    ".py": ("script", "text/x-python"),
    ".sh": ("script", "text/x-shellscript"),
    ".bash": ("script", "text/x-shellscript"),
    ".zsh": ("script", "text/x-shellscript"),
    ".js": ("script", "text/javascript"),
    ".jsx": ("script", "text/javascript"),
    ".ts": ("script", "text/typescript"),
    ".tsx": ("script", "text/typescript"),
    ".rb": ("script", "text/x-ruby"),
    ".go": ("script", "text/x-go"),
    ".rs": ("script", "text/x-rust"),
    ".java": ("script", "text/x-java"),
    ".c": ("script", "text/x-c"),
    ".h": ("script", "text/x-c"),
    ".cpp": ("script", "text/x-c++"),
    ".hpp": ("script", "text/x-c++"),
    ".cs": ("script", "text/x-csharp"),
    ".php": ("script", "text/x-php"),
    ".pl": ("script", "text/x-perl"),
    ".lua": ("script", "text/x-lua"),
    ".sql": ("script", "text/x-sql"),
    ".yaml": ("text", "application/yaml"),
    ".yml": ("text", "application/yaml"),
    ".toml": ("text", "application/toml"),
    ".xml": ("text", "application/xml"),
    ".ini": ("text", "text/plain"),
    ".conf": ("text", "text/plain"),
}

# Container formats have their own parsers; every other format is decoded text.
_BINARY_SOURCE_TYPES = frozenset({"pdf", "docx", "xlsx"})

# The character sets web pages may name, with the decoder browsers use for each.
# Only these are decoded: some of Python's other codecs take minutes on a large
# document, or do not produce text at all.
_WEB_CHARSETS = {
    label: codec
    for codec, labels in {
        "cp1252": "windows-1252 cp1252 x-cp1252 iso-8859-1 iso8859-1 iso_8859-1"
        " iso88591 latin1 l1 us-ascii ascii",
        "iso8859_2": "iso-8859-2 iso8859-2 iso_8859-2 latin2 l2",
        "iso8859_3": "iso-8859-3 iso8859-3 latin3",
        "iso8859_4": "iso-8859-4 iso8859-4 latin4",
        "iso8859_5": "iso-8859-5 iso8859-5 cyrillic",
        "iso8859_6": "iso-8859-6 iso8859-6 arabic",
        "iso8859_7": "iso-8859-7 iso8859-7 greek",
        "iso8859_8": "iso-8859-8 iso8859-8 iso-8859-8-i hebrew",
        "iso8859_10": "iso-8859-10 iso8859-10 latin6",
        "iso8859_13": "iso-8859-13 iso8859-13",
        "iso8859_14": "iso-8859-14 iso8859-14",
        "iso8859_15": "iso-8859-15 iso8859-15 latin9 l9",
        "iso8859_16": "iso-8859-16",
        "cp866": "ibm866 cp866 866",
        "koi8_r": "koi8-r koi8 koi8_r",
        "koi8_u": "koi8-u",
        "mac_roman": "macintosh mac x-mac-roman",
        "mac_cyrillic": "x-mac-cyrillic",
        "cp874": "windows-874 iso-8859-11 iso8859-11 tis-620",
        "cp1250": "windows-1250 cp1250 x-cp1250",
        "cp1251": "windows-1251 cp1251 x-cp1251",
        "cp1253": "windows-1253 cp1253",
        "cp1254": "windows-1254 cp1254 iso-8859-9 iso8859-9 latin5 l5",
        "cp1255": "windows-1255 cp1255",
        "cp1256": "windows-1256 cp1256",
        "cp1257": "windows-1257 cp1257",
        "cp1258": "windows-1258 cp1258",
        # A superset of gbk, which is a superset of gb2312.
        "gb18030": "gb18030 gbk x-gbk gb2312 gb_2312 gb_2312-80 csgb2312 chinese",
        "big5hkscs": "big5 big5-hkscs cn-big5 x-x-big5 csbig5",
        "cp949": "euc-kr ks_c_5601-1987 ks_c_5601-1989 ksc5601 ksc_5601 korean"
        " windows-949 cseuckr",
        "cp932": "shift_jis shift-jis sjis x-sjis ms_kanji ms932 windows-31j",
        "euc_jp": "euc-jp x-euc-jp",
        "utf_16_le": "utf-16 utf-16le",
        "utf_16_be": "utf-16be",
    }.items()
    for label in labels.split()
}
# Control characters no text document uses; escape sequences and backspaces are
# left out because terminal logs have them.
_NOT_TEXT = re.compile("[\x00-\x06\x0e-\x19\x1c-\x1f\x7f-\x9f]")

_CHARSET = re.compile(rb"charset\s*=\s*[\"']?\s*([a-zA-Z0-9_.:-]+)", re.IGNORECASE)

_MEDIA_FORMATS: dict[str, tuple[str, str]] = {
    "text/plain": ("text", "text/plain"),
    "text/markdown": ("markdown", "text/markdown"),
    "text/x-markdown": ("markdown", "text/markdown"),
    "text/csv": ("csv", "text/csv"),
    "application/csv": ("csv", "text/csv"),
    "application/json": ("json", "application/json"),
    "application/jsonl": ("jsonl", "application/x-ndjson"),
    "application/x-jsonlines": ("jsonl", "application/x-ndjson"),
    "application/x-ndjson": ("jsonl", "application/x-ndjson"),
    "text/html": ("html", "text/html"),
    "application/xhtml+xml": ("html", "text/html"),
    "application/pdf": ("pdf", "application/pdf"),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (
        "docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": (
        "xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
    "text/x-python": ("script", "text/x-python"),
    "text/x-shellscript": ("script", "text/x-shellscript"),
    "text/javascript": ("script", "text/javascript"),
    "application/javascript": ("script", "text/javascript"),
    "text/typescript": ("script", "text/typescript"),
    "application/yaml": ("text", "application/yaml"),
    "text/yaml": ("text", "application/yaml"),
    "application/toml": ("text", "application/toml"),
    "application/xml": ("text", "application/xml"),
    "text/xml": ("text", "application/xml"),
}


def safe_filename(filename: str) -> str:
    """Return a safe display-only basename."""

    name = filename.strip().replace("\\", "/").rsplit("/", 1)[-1]
    if not name or name in {".", ".."} or "\x00" in name:
        raise InvalidDocumentError("a valid filename is required")
    if len(name) > 255:
        raise InvalidDocumentError("filename must be at most 255 characters")
    return name


def extract_document(
    data: bytes,
    *,
    filename: str,
    media_type: str | None = None,
) -> ExtractedDocument:
    """Extract supported bytes without executing or resolving document content."""

    if not data:
        raise InvalidDocumentError("the uploaded document is empty")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise DocumentTooLargeError(
            f"document exceeds the {MAX_DOCUMENT_BYTES // (1024 * 1024)} MiB limit"
        )

    clean_name = safe_filename(filename)
    extension = Path(clean_name).suffix.lower()
    supplied_media_type = (media_type or "").partition(";")[0].strip().lower()
    detected = _EXTENSION_FORMATS.get(extension)
    from_media = _MEDIA_FORMATS.get(supplied_media_type)
    # Raw file hosts serve every text file as text/plain, so that type only says
    # "text": the extension names the format unless it is a binary one.
    generic_text = (
        supplied_media_type == "text/plain"
        and detected is not None
        and detected[0] not in _BINARY_SOURCE_TYPES
    )
    if detected and from_media and detected[0] != from_media[0] and not generic_text:
        raise UnsupportedDocumentError(
            f"filename extension {extension} does not match media type {supplied_media_type}"
        )
    document_format = detected or from_media
    if document_format is None:
        label = extension or supplied_media_type or "unknown"
        raise UnsupportedDocumentError(
            f"unsupported knowledge document format: {label}"
        )
    source_type, normalized_media_type = document_format

    if source_type == "pdf":
        sections = _extract_pdf(data)
    elif source_type == "docx":
        sections = _extract_docx(data)
    elif source_type == "xlsx":
        sections = _extract_xlsx(data)
    else:
        text = _decode_text(data)
        if source_type == "json":
            try:
                json.loads(text)
            except json.JSONDecodeError as exc:
                record_caught_exception(
                    "knowledge",
                    "knowledge.knowledge.caught_failure_001",
                    "A handled knowledge operation raised an exception.",
                    exc,
                    stage="knowledge",
                )
                raise InvalidDocumentError(f"invalid JSON document: {exc.msg}") from exc
        elif source_type == "jsonl":
            _validate_json_lines(text)
        if source_type == "html":
            text = _extract_html(text)
        sections = (ExtractedSection(text=text),)

    total_characters = sum(len(section.text) for section in sections)
    if total_characters > MAX_EXTRACTED_CHARACTERS:
        raise DocumentTooLargeError(
            "extracted document text exceeds the 4 MiB index limit"
        )
    if not any(section.text.strip() for section in sections):
        raise InvalidDocumentError("the document contains no extractable text")
    return ExtractedDocument(
        source_type=source_type,
        media_type=normalized_media_type,
        sections=tuple(section for section in sections if section.text.strip()),
    )


def build_chunks(
    document: ExtractedDocument,
    *,
    source_id: str,
    artifact_id: str,
) -> list[dict[str, Any]]:
    """Build stable, bounded chunks that retain page and artifact provenance."""

    chunks: list[dict[str, Any]] = []
    occurrences: dict[str, int] = {}
    for section in document.sections:
        # Spreadsheet rows repeat verbatim across sheets (shared headers, the
        # same host on two tabs); the location keeps their ids distinct so the
        # vector index accepts the whole document instead of rejecting it.
        location = section.location or ""
        for text in _split_text(section.text):
            identity = hashlib.sha256(
                f"{source_id}\0{section.page or 0}\0{location}\0{text}".encode("utf-8")
            ).hexdigest()[:24]
            # Text can also repeat inside one section (a log's repeated lines).
            # The first occurrence keeps its id; later ones add their ordinal.
            occurrence = occurrences.get(identity, 0)
            occurrences[identity] = occurrence + 1
            if occurrence:
                identity = hashlib.sha256(
                    f"{identity}\0{occurrence}".encode("utf-8")
                ).hexdigest()[:24]
            chunk: dict[str, Any] = {
                "id": identity,
                "text": text,
                "artifact_id": artifact_id,
            }
            if section.page is not None:
                chunk["page"] = section.page
            if section.location is not None:
                chunk["location"] = section.location
            chunks.append(chunk)
    if not chunks:
        raise InvalidDocumentError("the document contains no indexable text")
    return chunks


async def ingest_document(
    *,
    store: NebulaStore,
    artifact_store: ArtifactStore,
    engagement_id: str,
    filename: str,
    data: bytes,
    media_type: str | None = None,
    knowledge_index: KnowledgeIndex | None = None,
    artifact_source: str = "knowledge-upload",
    citation: str | None = None,
    source_metadata: dict[str, Any] | None = None,
    on_saved: _Saved | None = None,
) -> KnowledgeSource:
    """Atomically persist an authoritative artifact and its retrieval source."""

    (await store.get(Engagement, engagement_id))
    clean_name = safe_filename(filename)
    # Reading a long document takes seconds; Core answers other requests meanwhile.
    extracted = await asyncio.to_thread(
        extract_document, data, filename=clean_name, media_type=media_type
    )
    stored = await asyncio.to_thread(
        artifact_store.put_bytes_with_status,
        data,
        engagement_id=engagement_id,
        filename=clean_name,
        media_type=extracted.media_type,
        source=artifact_source,
        metadata={
            "ingestion_version": INGESTION_VERSION,
            **(source_metadata or {}),
        },
    )
    source = KnowledgeSource(
        engagement_id=engagement_id,
        name=clean_name,
        source_type=extracted.source_type,
        artifact_id=stored.artifact.id,
        status="indexing" if knowledge_index is not None else "ready",
        citation=citation or clean_name,
    )
    chunks = await asyncio.to_thread(
        build_chunks,
        extracted,
        source_id=source.id,
        artifact_id=stored.artifact.id,
    )
    source = source.model_copy(
        update={
            "document_count": len(chunks),
            "metadata": {
                **await asyncio.to_thread(
                    _index_metadata,
                    stored.artifact,
                    chunks=chunks if knowledge_index is None else None,
                    index_chunks=chunks,
                    chunk_count=len(chunks),
                    indexed_at=utc_now().isoformat(),
                    index_descriptor=(
                        knowledge_index.descriptor
                        if knowledge_index is not None
                        else None
                    ),
                ),
                **(source_metadata or {}),
            },
        }
    )
    try:
        (await store.create_many([stored.artifact, source]))
    except Exception as caught_error:
        record_caught_exception(
            "knowledge",
            "knowledge.knowledge.caught_failure_002",
            "A handled knowledge operation raised an exception.",
            caught_error,
            stage="knowledge",
        )
        artifact_store.discard_new_blob(stored)
        raise
    if knowledge_index is None:
        return source
    return await _publish_index(
        store, KnowledgeSource, knowledge_index, source, chunks, on_saved
    )


def fetch_url_document(url: str) -> FetchedUrlDocument:
    """Capture one bounded public URL, rendering HTML in an isolated browser."""

    deadline = time.monotonic() + MAX_SOURCE_FETCH_SECONDS
    resource = _fetch_url_resource(url, max_bytes=MAX_DOCUMENT_BYTES, deadline=deadline)
    filename = _served_filename(
        _url_filename(_validate_source_url(resource.source_url), resource.media_type),
        resource.media_type,
    )
    if _is_html_media_type(resource.media_type, filename):
        rendered = _render_html_snapshot(
            _as_utf8(resource.data, resource.media_type, markup=True),
            base_url=resource.source_url,
            deadline=deadline,
        )
        return FetchedUrlDocument(
            data=rendered,
            filename=filename,
            media_type="text/html; charset=utf-8",
            source_url=resource.source_url,
            capture_method="playwright",
        )
    return FetchedUrlDocument(
        data=_as_utf8(resource.data, resource.media_type),
        filename=filename,
        media_type=resource.media_type,
        source_url=resource.source_url,
    )


def _served_filename(filename: str, media_type: str | None) -> str:
    """Name a fetched document for the format the server says it is.

    A page can live at any address: a code host shows ``README.md`` as an HTML
    page, and ``index.php`` serves one. ``text/plain`` only says "text", so the
    address still names the format there.
    """

    served = (media_type or "").partition(";")[0].strip().lower()
    named = _EXTENSION_FORMATS.get(Path(filename).suffix.lower())
    actual = _MEDIA_FORMATS.get(served)
    if (
        named is None
        or actual is None
        or named[0] == actual[0]
        or (served == "text/plain" and named[0] not in _BINARY_SOURCE_TYPES)
    ):
        return filename
    extension = next(
        suffix for suffix, known in _EXTENSION_FORMATS.items() if known[0] == actual[0]
    )
    return f"{filename[: 255 - len(extension)]}{extension}"


def _as_utf8(data: bytes, media_type: str | None, *, markup: bool = False) -> bytes:
    """Re-encode text a server sent in the older character set it names.

    The set comes from the Content-Type header or, for a page, its own
    ``<meta>``. Anything that is already UTF-8, carries a byte-order mark, or
    names no web character set is returned as it came, so text that is not
    UTF-8 is refused later. A page that is plainly not in the older set it names
    is refused here, because it would be saved damaged.
    """

    base = (media_type or "").partition(";")[0].strip().lower()
    known = _MEDIA_FORMATS.get(base)
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace").encode() if markup else data
    if known is not None and known[0] in _BINARY_SOURCE_TYPES:
        return data
    try:
        data.decode("utf-8")
        return data
    except UnicodeDecodeError:
        # diagnostic-expected: the declared character set decides just below.
        pass
    declared = _CHARSET.search((media_type or "").encode("latin-1", "replace"))
    inside = declared is None and markup
    if inside:
        declared = _CHARSET.search(data[:4096])
    if declared is None:
        return data
    charset = declared.group(1).decode("ascii").lower()
    codec = _WEB_CHARSETS.get(charset)
    if codec is None or (inside and codec.startswith("utf_16")):
        # A page whose own <meta> could be read is not UTF-16.
        return data
    if markup:
        # Like a browser, live with a few damaged characters.
        text = data.decode(codec, errors="replace")
        damaged = text.count("\ufffd") + len(_NOT_TEXT.findall(text))
        if damaged * 100 > len(text):
            raise InvalidDocumentError(
                f"the page is not in the character set it names ({charset})"
            )
        return text.encode("utf-8")
    try:
        text = data.decode(codec)
    except UnicodeDecodeError:
        # diagnostic-expected: the UTF-8 rules refuse it.
        return data
    return data if _NOT_TEXT.search(text) else text.encode("utf-8")


def _same_site(first: str, second: str) -> bool:
    """Whether two host names belong to one site, such as www and static."""

    def site(host: str) -> str:
        host = host.lower().rstrip(".")
        labels = host.split(".")
        if ":" in host or labels[-1].isdigit():
            return host  # an address, not a name
        # "example.co.uk" is registered under a two-part suffix.
        shared = len(labels) > 2 and len(labels[-1]) == 2 and len(labels[-2]) <= 3
        return ".".join(labels[-3 if shared else -2 :])

    return site(first) == site(second)


def _check_fetch_deadline(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise SourceFetchError(
            f"source URL did not finish within {MAX_SOURCE_FETCH_SECONDS:g} s"
        )


def _fetch_url_resource(
    url: str, *, max_bytes: int, deadline: float | None = None
) -> _FetchedUrlResource:
    """Fetch bytes through a DNS-pinned, redirect-revalidated public route.

    ``deadline`` (``time.monotonic()``) bounds the whole fetch, redirects and
    body included; without one it gets its own ``MAX_SOURCE_FETCH_SECONDS``.
    """

    if deadline is None:
        deadline = time.monotonic() + MAX_SOURCE_FETCH_SECONDS
    current = _validate_source_url(url)
    headers = {
        "Accept": ", ".join(
            [
                "text/plain",
                "text/markdown",
                "text/csv",
                "application/json",
                "text/html",
                "application/pdf",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "*/*;q=0.1",
            ]
        ),
        "User-Agent": "Nebula/3 knowledge-source-fetcher",
    }
    timeout = httpx.Timeout(connect=10, read=30, write=10, pool=5)
    try:
        with httpx.Client(
            follow_redirects=False,
            timeout=timeout,
            trust_env=False,
            headers=headers,
        ) as client:
            for redirect_count in range(MAX_SOURCE_REDIRECTS + 1):
                _check_fetch_deadline(deadline)
                resolved = _resolve_public_addresses(current)
                with _stream_public_response(client, current, resolved) as response:
                    if response.is_redirect:
                        if redirect_count >= MAX_SOURCE_REDIRECTS:
                            raise SourceFetchError(
                                "source URL exceeded the redirect limit"
                            )
                        location = response.headers.get("location")
                        if not location:
                            raise SourceFetchError(
                                "source URL returned a redirect without a location"
                            )
                        next_url = _validate_source_url(
                            urljoin(urlunsplit(current), location)
                        )
                        if current.scheme == "https" and next_url.scheme == "http":
                            raise InvalidSourceUrlError(
                                "HTTPS source URLs cannot redirect to HTTP"
                            )
                        current = next_url
                        continue
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as exc:
                        raise SourceFetchError(
                            f"source URL returned HTTP {response.status_code}"
                        ) from exc
                    declared = response.headers.get("content-length")
                    if declared:
                        try:
                            declared_size = int(declared)
                        except ValueError as exc:
                            raise SourceFetchError(
                                "source URL returned an invalid Content-Length"
                            ) from exc
                        if declared_size < 0:
                            raise SourceFetchError(
                                "source URL returned an invalid Content-Length"
                            )
                        if declared_size > max_bytes:
                            raise DocumentTooLargeError(
                                f"remote resource exceeds the "
                                f"{max_bytes // (1024 * 1024)} MiB limit"
                            )
                    content = bytearray()
                    for chunk in response.iter_bytes():
                        _check_fetch_deadline(deadline)
                        content.extend(chunk)
                        if len(content) > max_bytes:
                            raise DocumentTooLargeError(
                                f"remote resource exceeds the "
                                f"{max_bytes // (1024 * 1024)} MiB limit"
                            )
                    media_type = response.headers.get("content-type")
                    return _FetchedUrlResource(
                        data=bytes(content),
                        media_type=media_type,
                        source_url=_display_source_url(current),
                    )
    except KnowledgeIngestionError:
        raise
    except httpx.TimeoutException as exc:
        raise SourceFetchError("source URL timed out") from exc
    except httpx.HTTPError as exc:
        raise SourceFetchError("source URL could not be fetched") from exc
    raise SourceFetchError("source URL could not be fetched")


def _is_html_media_type(media_type: str | None, filename: str) -> bool:
    normalized = (media_type or "").partition(";")[0].strip().casefold()
    return normalized in {"text/html", "application/xhtml+xml"} or Path(
        filename
    ).suffix.casefold() in {".html", ".htm"}


def _render_html_snapshot(
    document: bytes, *, base_url: str, deadline: float | None = None
) -> bytes:
    """Run page scripts, then persist only a passive visible-text HTML snapshot."""

    sync_playwright, playwright_error = _load_playwright_runtime()
    try:
        markup = document.decode("utf-8")
    except UnicodeDecodeError:  # diagnostic-expected: bounded replacement
        markup = document.decode("utf-8", errors="replace")
    safe_base = html.escape(base_url, quote=True)
    base_element = f'<base data-nebula-source href="{safe_base}">'
    head = re.search(r"<head(?:\s[^>]*)?>", markup, flags=re.IGNORECASE)
    if head is None:
        markup = f"<head>{base_element}</head>{markup}"
    else:
        markup = f"{markup[: head.end()]}{base_element}{markup[head.end() :]}"

    page_host = urlsplit(base_url).hostname or ""
    blocked_error: list[KnowledgeIngestionError] = []
    transferred_bytes = 0

    def route_request(route: Any) -> None:
        nonlocal transferred_bytes
        request = route.request
        if request.method != "GET":
            route.abort("blockedbyclient")
            return
        if request.resource_type in {
            "document",
            "font",
            "image",
            "media",
            "websocket",
            "worker",
        }:
            route.abort("blockedbyclient")
            return
        try:
            resource = _fetch_url_resource(
                request.url,
                max_bytes=MAX_RENDER_RESOURCE_BYTES,
                deadline=deadline,
            )
            transferred_bytes += len(resource.data)
            if transferred_bytes > MAX_RENDER_TOTAL_BYTES:
                raise DocumentTooLargeError(
                    "rendered page resources exceed the "
                    f"{MAX_RENDER_TOTAL_BYTES // (1024 * 1024)} MiB limit"
                )
            route.fulfill(
                status=200,
                body=resource.data,
                content_type=resource.media_type or "application/octet-stream",
            )
        except DocumentTooLargeError as exc:  # diagnostic-expected: deferred re-raise
            blocked_error.append(exc)
            route.abort("blockedbyclient")
        except KnowledgeIngestionError as exc:
            # diagnostic-expected: a page goes on without a style or another
            # site's script, as in any browser; the resource stays blocked.
            # Without its own script it may show only a placeholder, so that
            # one fails the capture.
            if request.resource_type == "script" and _same_site(
                urlsplit(request.url).hostname or "", page_host
            ):
                blocked_error.append(exc)
            route.abort("blockedbyclient")

    try:
        with sync_playwright() as playwright:
            browser = _launch_chromium(playwright, playwright_error)
            try:
                context = browser.new_context(
                    accept_downloads=False,
                    java_script_enabled=True,
                    service_workers="block",
                    user_agent="Nebula/3 knowledge-source-renderer",
                    viewport={"width": 1280, "height": 900},
                )
                try:
                    context.route("**/*", route_request)
                    context.add_init_script(
                        """
                        const disableConstructor = (name) => {
                          if (name in globalThis) {
                            Object.defineProperty(globalThis, name, {
                              configurable: false,
                              value: class DisabledNetworkPrimitive {
                                constructor() {
                                  throw new Error(`${name} is disabled`);
                                }
                              }
                            });
                          }
                        };
                        for (const name of [
                          "EventSource",
                          "RTCPeerConnection",
                          "WebSocket",
                          "WebTransport",
                          "webkitRTCPeerConnection"
                        ]) {
                          disableConstructor(name);
                        }
                        Object.defineProperty(globalThis, "open", {
                          configurable: false,
                          value: () => null
                        });
                        """
                    )
                    page = context.new_page()
                    page.set_default_timeout(30_000)
                    page.set_content(markup, wait_until="domcontentloaded")
                    page.wait_for_timeout(RENDER_SETTLE_MILLISECONDS)
                    if blocked_error:
                        raise blocked_error[0]
                    if deadline is not None:
                        _check_fetch_deadline(deadline)
                    title = page.title().strip()
                    visible_text = page.locator("body").inner_text().strip()
                finally:
                    context.close()
            finally:
                browser.close()
    except KnowledgeIngestionError:
        raise
    except playwright_error as exc:
        raise SourceFetchError("source page could not be rendered") from exc

    if not visible_text:
        raise InvalidDocumentError("rendered page contains no visible text")
    if len(visible_text) > MAX_EXTRACTED_CHARACTERS:
        raise DocumentTooLargeError("rendered page text exceeds the 4 MiB index limit")
    snapshot = (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<title>{html.escape(title)}</title></head><body><main><pre>"
        f"{html.escape(visible_text)}</pre></main></body></html>"
    ).encode("utf-8")
    if len(snapshot) > MAX_DOCUMENT_BYTES:
        raise DocumentTooLargeError("rendered page exceeds the 20 MiB limit")
    return snapshot


def _load_playwright_runtime() -> tuple[Any, type[Exception]]:
    """Load the optional renderer without making all of Core depend on its import."""

    try:
        runtime = importlib.import_module("playwright.sync_api")
    except ModuleNotFoundError as exc:
        if exc.name and exc.name.split(".", 1)[0] == "playwright":
            raise BrowserRuntimeUnavailableError(
                "URL page rendering is unavailable because Playwright is not installed"
            ) from exc
        raise
    return runtime.sync_playwright, runtime.Error


def _launch_chromium(
    playwright: Any,
    playwright_error: type[Exception],
) -> Any:
    """Launch managed Playwright Chromium or an explicitly supported system build."""

    configured = os.getenv("NEBULA_PLAYWRIGHT_EXECUTABLE", "").strip()
    candidates: list[str] = []
    if configured:
        candidate = Path(configured)
        if not candidate.is_absolute() or not candidate.is_file():
            raise BrowserRuntimeUnavailableError(
                "NEBULA_PLAYWRIGHT_EXECUTABLE must name an absolute browser executable"
            )
        candidates.append(str(candidate))
    try:
        return playwright.chromium.launch(headless=True)
    except playwright_error as default_error:
        for command in ("google-chrome", "chromium", "chromium-browser"):
            executable = shutil.which(command)
            if executable and executable not in candidates:
                candidates.append(executable)
        for executable in candidates:
            try:
                return playwright.chromium.launch(
                    headless=True,
                    executable_path=executable,
                )
            except playwright_error:  # diagnostic-expected: try another Chromium
                continue
        raise BrowserRuntimeUnavailableError(
            "URL page rendering requires Chromium; install Playwright Chromium "
            "or a system Chrome/Chromium browser"
        ) from default_error


def _saved_document(
    artifact_store: ArtifactStore,
    artifact: Artifact,
    record: KnowledgeSource | LibraryItem,
) -> tuple[ExtractedDocument, list[dict[str, Any]]]:
    if not artifact_store.verify(artifact):
        raise ArtifactIntegrityError("knowledge artifact failed integrity verification")
    extracted = extract_document(
        artifact_store.read(artifact),
        filename=artifact.filename or record.name,
        media_type=artifact.media_type,
    )
    return extracted, build_chunks(
        extracted, source_id=record.id, artifact_id=artifact.id
    )


def _imported_documents(
    documents: list[str], *, source_id: str, artifact_id: str
) -> tuple[ExtractedDocument, list[dict[str, Any]]]:
    extracted = ExtractedDocument(
        source_type=LEGACY_CHROMA,
        media_type="application/vnd.sqlite3",
        sections=tuple(
            ExtractedSection(text=text, location=f"document {number}")
            for number, text in enumerate(documents, start=1)
            if text.strip()
        ),
    )
    return extracted, build_chunks(
        extracted, source_id=source_id, artifact_id=artifact_id
    )


def imported_knowledge(
    documents: list[str], *, source_id: str, artifact: Artifact
) -> tuple[int, dict[str, Any]]:
    """The chunk count and inline index of a 2.x knowledge import."""

    if not any(text.strip() for text in documents):
        return 0, {}
    _, chunks = _imported_documents(
        documents, source_id=source_id, artifact_id=artifact.id
    )
    return len(chunks), _index_metadata(
        artifact, chunks=chunks, indexed_at=utc_now().isoformat()
    )


async def saved_document(
    store: NebulaStore,
    artifact_store: ArtifactStore,
    artifact: Artifact,
    record: KnowledgeSource | LibraryItem,
) -> tuple[ExtractedDocument, list[dict[str, Any]]]:
    """Read a saved document again.

    A 2.x import keeps its documents as observations; its artifact is a
    database file, which is not a document.
    """

    if isinstance(record, KnowledgeSource) and record.source_type == LEGACY_CHROMA:
        documents = [
            observation.body
            for observation in await store.find_entities(
                Observation,
                {"observation_type": LEGACY_KNOWLEDGE_DOCUMENT},
                engagement_id=record.engagement_id,
            )
        ]
        return await asyncio.to_thread(
            _imported_documents,
            documents,
            source_id=record.id,
            artifact_id=artifact.id,
        )
    return await asyncio.to_thread(_saved_document, artifact_store, artifact, record)


async def index_imported_knowledge(
    store: NebulaStore,
    artifact_store: ArtifactStore,
    knowledge_index: KnowledgeIndex | None,
) -> int:
    """Make 2.x knowledge that was imported without an index searchable.

    Runs once per source, as Core starts and before interrupted indexes are
    resumed: with a ready index the source joins those and is indexed in the
    background, otherwise it gets inline chunks.
    """

    indexed = knowledge_index is not None and knowledge_index.status.state == "ready"
    prepared = 0
    async for source in store.iter_readable_entities(
        KnowledgeSource, {"source_type": LEGACY_CHROMA, "status": "ready"}
    ):
        inline = "chunks" in source.metadata
        if (
            "index_backend" in source.metadata
            or not source.document_count
            or not source.artifact_id
            or (inline and not indexed)
        ):
            continue
        try:
            if indexed:
                # The background index reads the documents again.
                metadata = {k: v for k, v in source.metadata.items() if k != "chunks"}
                changes: dict[str, Any] = {"status": "indexing", "metadata": metadata}
            else:
                artifact = await store.get(Artifact, source.artifact_id)
                _, chunks = await saved_document(
                    store, artifact_store, artifact, source
                )
                changes = {
                    "document_count": len(chunks),
                    "metadata": {
                        **source.metadata,
                        **_index_metadata(
                            artifact, chunks=chunks, indexed_at=utc_now().isoformat()
                        ),
                    },
                }
            await store.update(
                KnowledgeSource, source.id, changes, expected_revision=source.revision
            )
        except (ConflictError, NotFoundError, InvalidDocumentError):
            # diagnostic-expected: the source or its documents changed meanwhile
            # or are gone; there is nothing to index for it.
            continue
        except Exception as exc:
            if database_unavailable(exc):
                raise
            # A damaged source must keep neither Core nor the others from working.
            record_caught_exception(
                "knowledge",
                "knowledge.imported_source.not_indexed",
                "Knowledge imported from Nebula 2.x could not be indexed; it stays "
                "out of search until the next start or a reindex.",
                exc,
                stage="startup",
            )
            continue
        prepared += 1
    return prepared


async def reindex_document(
    *,
    store: NebulaStore,
    artifact_store: ArtifactStore,
    source_id: str,
    knowledge_index: KnowledgeIndex | None = None,
    expected_revision: int | None = None,
    engagement_id: str | None = None,
    on_saved: _Saved | None = None,
) -> KnowledgeSource:
    """Rebuild a knowledge index exclusively from its immutable artifact."""

    source = await store.get(KnowledgeSource, source_id)
    if engagement_id is not None and source.engagement_id != engagement_id:
        raise InvalidDocumentError("knowledge source is not in the selected project")
    if expected_revision is not None and source.revision != expected_revision:
        raise revision_conflict(
            KnowledgeSource.entity_kind, source.id, expected_revision, source.revision
        )
    if not source.artifact_id:
        raise InvalidDocumentError("knowledge source has no authoritative artifact")
    artifact = await store.get(Artifact, source.artifact_id)
    if artifact.engagement_id != source.engagement_id:
        raise ArtifactIntegrityError(
            "knowledge artifact ownership does not match source"
        )
    extracted, chunks = await saved_document(store, artifact_store, artifact, source)
    metadata = _with_resumes(source.metadata, None)
    metadata.update(
        await asyncio.to_thread(
            _index_metadata,
            artifact,
            chunks=chunks if knowledge_index is None else None,
            index_chunks=chunks,
            chunk_count=len(chunks),
            indexed_at=utc_now().isoformat(),
            index_descriptor=(
                knowledge_index.descriptor if knowledge_index is not None else None
            ),
        )
    )
    if knowledge_index is not None:
        metadata.pop("chunks", None)
    indexing = await store.update(
        KnowledgeSource,
        source.id,
        {
            "source_type": extracted.source_type,
            "status": "indexing" if knowledge_index is not None else "ready",
            "citation": source.citation or source.name,
            "document_count": len(chunks),
            "metadata": metadata,
        },
        expected_revision=source.revision,
    )
    if knowledge_index is None:
        return indexing
    return await _publish_index(
        store,
        KnowledgeSource,
        knowledge_index,
        indexing,
        chunks,
        on_saved,
    )


def knowledge_summary(source: KnowledgeSource) -> KnowledgeSource:
    """Return an API-safe source without its potentially large internal chunks."""

    metadata = {key: value for key, value in source.metadata.items() if key != "chunks"}
    return source.model_copy(update={"metadata": metadata})


async def ingest_library_item(
    *,
    store: NebulaStore,
    artifact_store: ArtifactStore,
    filename: str,
    data: bytes,
    media_type: str | None = None,
    knowledge_index: KnowledgeIndex | None = None,
) -> LibraryItem:
    """Persist a reusable document or script and add it to the global index."""

    clean_name = safe_filename(filename)
    # Reading a long document takes seconds; Core answers other requests meanwhile.
    extracted = await asyncio.to_thread(
        extract_document, data, filename=clean_name, media_type=media_type
    )
    stored = await asyncio.to_thread(
        artifact_store.put_bytes_with_status,
        data,
        engagement_id=GLOBAL_LIBRARY_ARTIFACT_OWNER,
        filename=clean_name,
        media_type=extracted.media_type,
        source="library-upload",
        metadata={
            "ingestion_version": INGESTION_VERSION,
            "scope": "library",
        },
    )
    item = LibraryItem(
        name=clean_name,
        source_type=extracted.source_type,
        artifact_id=stored.artifact.id,
        status="indexing" if knowledge_index is not None else "ready",
        citation=f"Library: {clean_name}",
    )
    chunks = await asyncio.to_thread(
        build_chunks,
        extracted,
        source_id=item.id,
        artifact_id=stored.artifact.id,
    )
    item = item.model_copy(
        update={
            "document_count": len(chunks),
            "metadata": await asyncio.to_thread(
                _index_metadata,
                stored.artifact,
                chunks=chunks if knowledge_index is None else None,
                index_chunks=chunks,
                chunk_count=len(chunks),
                indexed_at=utc_now().isoformat(),
                index_descriptor=(
                    knowledge_index.library_descriptor
                    if knowledge_index is not None
                    else None
                ),
            )
            | {"scope": "library"},
        }
    )
    try:
        (await store.create_many([stored.artifact, item]))
    except Exception:
        artifact_store.discard_new_blob(stored)
        raise
    if knowledge_index is None:
        return item
    return await _publish_index(store, LibraryItem, knowledge_index, item, chunks)


async def reindex_library_item(
    *,
    store: NebulaStore,
    artifact_store: ArtifactStore,
    item_id: str,
    knowledge_index: KnowledgeIndex | None = None,
    expected_revision: int | None = None,
) -> LibraryItem:
    """Rebuild one global Library item from its immutable artifact."""

    item = await store.get(LibraryItem, item_id)
    if expected_revision is not None and item.revision != expected_revision:
        raise revision_conflict(
            LibraryItem.entity_kind, item.id, expected_revision, item.revision
        )
    if not item.artifact_id:
        raise InvalidDocumentError("Library item has no authoritative artifact")
    artifact = await store.get(Artifact, item.artifact_id)
    if artifact.engagement_id != GLOBAL_LIBRARY_ARTIFACT_OWNER:
        raise ArtifactIntegrityError("Library artifact ownership does not match item")
    extracted, chunks = await saved_document(store, artifact_store, artifact, item)
    metadata = _with_resumes(item.metadata, None)
    metadata.update(
        await asyncio.to_thread(
            _index_metadata,
            artifact,
            chunks=chunks if knowledge_index is None else None,
            index_chunks=chunks,
            chunk_count=len(chunks),
            indexed_at=utc_now().isoformat(),
            index_descriptor=(
                knowledge_index.library_descriptor
                if knowledge_index is not None
                else None
            ),
        )
    )
    metadata["scope"] = "library"
    if knowledge_index is not None:
        metadata.pop("chunks", None)
    indexing = await store.update(
        LibraryItem,
        item.id,
        {
            "source_type": extracted.source_type,
            "status": "indexing" if knowledge_index is not None else "ready",
            "citation": item.citation or f"Library: {item.name}",
            "document_count": len(chunks),
            "metadata": metadata,
        },
        expected_revision=item.revision,
    )
    if knowledge_index is None:
        return indexing
    return await _publish_index(store, LibraryItem, knowledge_index, indexing, chunks)


def library_item_summary(item: LibraryItem) -> LibraryItem:
    """Return an API-safe Library item without internal inline chunks."""

    metadata = {key: value for key, value in item.metadata.items() if key != "chunks"}
    return item.model_copy(update={"metadata": metadata})


async def migrate_inline_knowledge_indexes(
    *, store: NebulaStore, knowledge_index: KnowledgeIndex
) -> int:
    """Move pre-Chroma inline chunks into the persistent vector index.

    Project sources and global Library items both kept their chunks inline in
    ``metadata["chunks"]`` before a vector index existed; both are migrated so
    neither stays ``ready`` yet unretrievable.
    """

    # Runs as Core starts: an unreadable record is skipped and recorded
    # rather than keeping Core from starting.
    migrated = 0
    async for source in store.iter_readable_entities(KnowledgeSource):
        chunks = _inline_chunks(source.status, source.metadata)
        if chunks is None:
            continue
        source = await store.update(
            KnowledgeSource,
            source.id,
            {
                "metadata": {
                    **source.metadata,
                    "runtime_index_digest": index_digest(chunks),
                    "runtime_index_request": str(uuid4()),
                }
            },
            expected_revision=source.revision,
        )
        await _write_index(store, knowledge_index, source, chunks)
        metadata = dict(source.metadata)
        metadata.pop("chunks", None)
        metadata.update(knowledge_index.descriptor)
        (
            await store.update(
                KnowledgeSource,
                source.id,
                {"metadata": metadata},
                expected_revision=source.revision,
            )
        )
        migrated += 1
    async for item in store.iter_readable_entities(LibraryItem):
        chunks = _inline_chunks(item.status, item.metadata)
        if chunks is None:
            continue
        item = await store.update(
            LibraryItem,
            item.id,
            {
                "metadata": {
                    **item.metadata,
                    "runtime_index_digest": index_digest(chunks),
                    "runtime_index_request": str(uuid4()),
                }
            },
            expected_revision=item.revision,
        )
        await _write_index(store, knowledge_index, item, chunks)
        metadata = dict(item.metadata)
        metadata.pop("chunks", None)
        metadata.update(knowledge_index.library_descriptor)
        (
            await store.update(
                LibraryItem,
                item.id,
                {"metadata": metadata},
                expected_revision=item.revision,
            )
        )
        migrated += 1
    return migrated


def _inline_chunks(
    status: str, metadata: dict[str, Any]
) -> list[dict[str, Any]] | None:
    """Return the legacy inline chunks of a ready record, or None to skip it."""

    if status.casefold() != "ready":
        return None
    chunks = metadata.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        return None
    valid_chunks = [chunk for chunk in chunks if isinstance(chunk, dict)]
    return valid_chunks or None


def _index_metadata(
    artifact: Artifact,
    *,
    chunks: list[dict[str, Any]] | None,
    index_chunks: list[dict[str, Any]] | None = None,
    chunk_count: int | None = None,
    indexed_at: str,
    index_descriptor: dict[str, str] | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "filename": artifact.filename,
        "media_type": artifact.media_type,
        "size": artifact.size,
        "sha256": artifact.sha256,
        "chunk_count": len(chunks or []) if chunk_count is None else chunk_count,
        "indexed_at": indexed_at,
        "ingestion_version": INGESTION_VERSION,
        "runtime_index_digest": index_digest(
            index_chunks if index_chunks is not None else chunks or []
        ),
        "runtime_index_request": str(uuid4()),
    }
    if chunks is not None:
        metadata["chunks"] = chunks
    if index_descriptor is not None:
        metadata.update(index_descriptor)
    return metadata


def _decode_text(data: bytes) -> str:
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError as exc:
        record_caught_exception(
            "knowledge",
            "knowledge.knowledge.caught_failure_003",
            "A handled knowledge operation raised an exception.",
            exc,
            stage="knowledge",
        )
        raise InvalidDocumentError("text documents must use UTF-8 or UTF-16") from exc
    if "\x00" in text:
        raise InvalidDocumentError("text document contains binary NUL bytes")
    return text


def _validate_json_lines(text: str) -> None:
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            json.loads(line)
        except json.JSONDecodeError as exc:
            record_caught_exception(
                "knowledge",
                "knowledge.knowledge.caught_failure_004",
                "A handled knowledge operation raised an exception.",
                exc,
                stage="knowledge",
            )
            raise InvalidDocumentError(
                f"invalid JSON Lines document at line {line_number}: {exc.msg}"
            ) from exc


_HTML_BLOCKS = {
    *("p", "div", "li", "tr", "table", "caption"),
    *("h1", "h2", "h3", "h4", "h5", "h6"),
}


class _VisibleHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in {"script", "style", "template", "noscript"}:
            self._ignored_depth += 1
        elif not self._ignored_depth:
            if tag in {"br", "dt"} or tag in _HTML_BLOCKS:
                self.parts.append("\n")
            elif tag in {"td", "th", "dd"}:
                self.parts.append("\t")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "template", "noscript"}:
            self._ignored_depth = max(0, self._ignored_depth - 1)
        elif not self._ignored_depth and tag in _HTML_BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignored_depth:
            self.parts.append(data)


def _extract_html(text: str) -> str:
    parser = _VisibleHTMLParser()
    try:
        parser.feed(text)
        parser.close()
    except Exception as exc:
        record_caught_exception(
            "knowledge",
            "knowledge.knowledge.caught_failure_005",
            "A handled knowledge operation raised an exception.",
            exc,
            stage="knowledge",
        )
        raise InvalidDocumentError("invalid HTML document") from exc
    return "".join(parser.parts)


def _safe_archive_xml(
    archive: zipfile.ZipFile, name: str, *, required: bool = True
) -> bytes | None:
    try:
        info = archive.getinfo(name)
    except KeyError:
        if required:
            raise InvalidDocumentError(f"spreadsheet is missing {name}")
        return None
    if info.file_size > MAX_EXTRACTED_CHARACTERS * 4:
        raise DocumentTooLargeError(
            f"spreadsheet part {name} exceeds the extraction limit"
        )
    payload = archive.read(info)
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", payload, flags=re.IGNORECASE):
        raise InvalidDocumentError("spreadsheet XML declarations are not supported")
    return payload


def _extract_xlsx(data: bytes) -> tuple[ExtractedSection, ...]:
    """Read cell text and formulas from XLSX XML without executing workbook content."""

    spreadsheet_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    office_rel_ns = (
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    )
    package_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            workbook_xml = _safe_archive_xml(archive, "xl/workbook.xml")
            relationships_xml = _safe_archive_xml(archive, "xl/_rels/workbook.xml.rels")
            shared_xml = _safe_archive_xml(
                archive, "xl/sharedStrings.xml", required=False
            )
            assert workbook_xml is not None and relationships_xml is not None
            workbook = ElementTree.fromstring(workbook_xml)
            relationships = ElementTree.fromstring(relationships_xml)
            targets = {
                relation.attrib.get("Id", ""): relation.attrib.get("Target", "")
                for relation in relationships.findall(
                    f"{{{package_rel_ns}}}Relationship"
                )
                if relation.attrib.get("TargetMode") != "External"
            }
            shared: list[str] = []
            if shared_xml is not None:
                shared_root = ElementTree.fromstring(shared_xml)
                for item in shared_root.findall(f"{{{spreadsheet_ns}}}si"):
                    shared.append(
                        "".join(
                            node.text or ""
                            for node in item.iter(f"{{{spreadsheet_ns}}}t")
                        )
                    )

            sections: list[ExtractedSection] = []
            sheets = workbook.find(f"{{{spreadsheet_ns}}}sheets")
            if sheets is None:
                raise InvalidDocumentError("spreadsheet contains no worksheets")
            for sheet in sheets:
                title = sheet.attrib.get("name", "Sheet")
                state = sheet.attrib.get("state", "visible")
                relation_id = sheet.attrib.get(f"{{{office_rel_ns}}}id", "")
                target = targets.get(relation_id, "")
                if not target:
                    continue
                part = posixpath.normpath(target.lstrip("/"))
                if not part.startswith("xl/"):
                    part = posixpath.normpath(f"xl/{part}")
                if part.startswith(("xl/chartsheets/", "xl/dialogsheets/")):
                    # A sheet that is only a chart or a form has no cells.
                    continue
                if not part.startswith("xl/worksheets/"):
                    raise InvalidDocumentError("spreadsheet worksheet path is invalid")
                sheet_xml = _safe_archive_xml(archive, part)
                assert sheet_xml is not None
                root = ElementTree.fromstring(sheet_xml)
                for row in root.iter(f"{{{spreadsheet_ns}}}row"):
                    values: list[str] = []
                    for cell in row.findall(f"{{{spreadsheet_ns}}}c"):
                        formula = cell.find(f"{{{spreadsheet_ns}}}f")
                        if formula is not None and formula.text:
                            value = f"={formula.text}"
                        elif cell.attrib.get("t") == "inlineStr":
                            value = "".join(
                                node.text or ""
                                for node in cell.iter(f"{{{spreadsheet_ns}}}t")
                            )
                        else:
                            value_node = cell.find(f"{{{spreadsheet_ns}}}v")
                            value = (
                                value_node.text or "" if value_node is not None else ""
                            )
                            if cell.attrib.get("t") == "s" and value:
                                try:
                                    value = shared[int(value)]
                                except (ValueError, IndexError) as exc:
                                    raise InvalidDocumentError(
                                        "spreadsheet contains an invalid shared string reference"
                                    ) from exc
                        if value.strip():
                            reference = cell.attrib.get("r", "")
                            values.append(
                                f"{reference}: {value}" if reference else value
                            )
                    if values:
                        row_number = row.attrib.get("r", "?")
                        visibility = "" if state == "visible" else f" ({state})"
                        sections.append(
                            ExtractedSection(
                                text=" | ".join(values),
                                location=f"{title}{visibility}, row {row_number}",
                            )
                        )
    except (zipfile.BadZipFile, RuntimeError, ElementTree.ParseError) as exc:
        raise InvalidDocumentError("invalid or encrypted XLSX document") from exc
    if not sections:
        raise InvalidDocumentError("spreadsheet contains no extractable cells")
    return tuple(sections)


def _extract_docx(data: bytes) -> tuple[ExtractedSection, ...]:
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > MAX_EXTRACTED_CHARACTERS * 4:
                raise DocumentTooLargeError("DOCX document XML exceeds the index limit")
            document_xml = archive.read(info)
    except DocumentTooLargeError as caught_error:
        record_caught_exception(
            "knowledge",
            "knowledge.knowledge.caught_failure_006",
            "A handled knowledge operation raised an exception.",
            caught_error,
            stage="knowledge",
        )
        raise
    except (KeyError, zipfile.BadZipFile, RuntimeError) as exc:
        record_caught_exception(
            "knowledge",
            "knowledge.knowledge.caught_failure_007",
            "A handled knowledge operation raised an exception.",
            exc,
            stage="knowledge",
        )
        raise InvalidDocumentError("invalid or encrypted DOCX document") from exc
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", document_xml, flags=re.IGNORECASE):
        raise InvalidDocumentError("DOCX document XML declarations are not supported")
    try:
        root = ElementTree.fromstring(document_xml)
    except ElementTree.ParseError as exc:
        record_caught_exception(
            "knowledge",
            "knowledge.knowledge.caught_failure_008",
            "A handled knowledge operation raised an exception.",
            exc,
            stage="knowledge",
        )
        raise InvalidDocumentError("invalid DOCX document XML") from exc

    paragraphs: list[str] = []
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    breaks = {
        f"{namespace}tab": "\t",
        f"{namespace}ptab": "\t",
        f"{namespace}br": "\n",
        f"{namespace}cr": "\n",
        f"{namespace}noBreakHyphen": "-",
    }
    fallback = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"

    def paragraph_text(node: ElementTree.Element) -> str:
        parts: list[str] = []
        for child in node:
            if child.tag == fallback:  # Repeats a text box for older readers.
                continue
            if node.tag == f"{namespace}r" and child.tag == f"{namespace}t":
                parts.append(child.text or "")
            # Only a run's own children: ``w:tab`` also defines a tab stop.
            elif node.tag == f"{namespace}r" and child.tag in breaks:
                parts.append(breaks[child.tag])
            elif child.tag == f"{namespace}p":  # A text box inside a paragraph.
                parts.append(f"\n{paragraph_text(child)}\n")
            else:
                parts.append(paragraph_text(child))
        return "".join(parts)

    def cells_of(node: ElementTree.Element) -> Iterator[ElementTree.Element]:
        for child in node:
            if child.tag == f"{namespace}tc":
                yield child
            else:  # Content controls may wrap a cell.
                yield from cells_of(child)

    def blocks(node: ElementTree.Element) -> Iterator[str]:
        rows: list[str] = []
        for child in node:
            if child.tag == f"{namespace}tr":
                # One line a row, like HTML tables: a cell alone says nothing.
                cells = [
                    " ".join(" ".join(blocks(cell)).split()) for cell in cells_of(child)
                ]
                if any(cells):
                    rows.append("\t".join(cells))
            elif child.tag == f"{namespace}p":
                text = paragraph_text(child)
                if text.strip():
                    yield text
            elif child.tag != fallback:
                yield from blocks(child)
        if rows:
            yield "\n".join(rows)

    try:
        paragraphs.extend(blocks(root))
    except RecursionError as exc:
        raise InvalidDocumentError("DOCX document is nested too deeply") from exc
    return (ExtractedSection(text="\n\n".join(paragraphs)),)


def _extract_pdf(data: bytes) -> tuple[ExtractedSection, ...]:
    if not data.lstrip().startswith(b"%PDF-"):
        raise InvalidDocumentError("invalid PDF header")
    try:
        reader = PdfReader(BytesIO(data), strict=False)
        if reader.is_encrypted and reader.decrypt("") == 0:
            raise InvalidDocumentError("encrypted PDF documents are not supported")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise DocumentTooLargeError(f"PDF exceeds the {MAX_PDF_PAGES}-page limit")
        sections: list[ExtractedSection] = []
        extracted_characters = 0
        for index, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            extracted_characters += len(text)
            if extracted_characters > MAX_EXTRACTED_CHARACTERS:
                raise DocumentTooLargeError(
                    "extracted document text exceeds the 4 MiB index limit"
                )
            sections.append(ExtractedSection(text=text, page=index))
    except KnowledgeIngestionError as caught_error:
        record_caught_exception(
            "knowledge",
            "knowledge.knowledge.caught_failure_009",
            "A handled knowledge operation raised an exception.",
            caught_error,
            stage="knowledge",
        )
        raise
    except Exception as exc:
        record_caught_exception(
            "knowledge",
            "knowledge.knowledge.caught_failure_010",
            "A handled knowledge operation raised an exception.",
            exc,
            stage="knowledge",
        )
        raise InvalidDocumentError("PDF text extraction failed") from exc
    return tuple(sections)


def _validate_source_url(value: str) -> SplitResult:
    candidate = value.strip()
    if not candidate or len(candidate) > MAX_SOURCE_URL_LENGTH:
        raise InvalidSourceUrlError(
            f"source URL must be between 1 and {MAX_SOURCE_URL_LENGTH} characters"
        )
    if any(character.isspace() for character in candidate) or "\\" in candidate:
        raise InvalidSourceUrlError("source URL contains invalid characters")
    parsed = urlsplit(candidate)
    scheme = parsed.scheme.casefold()
    if scheme not in {"http", "https"}:
        raise InvalidSourceUrlError("source URL must use HTTP or HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise InvalidSourceUrlError("source URL cannot contain credentials")
    if not parsed.hostname:
        raise InvalidSourceUrlError("source URL requires a hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise InvalidSourceUrlError("source URL has an invalid port") from exc
    try:
        hostname = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise InvalidSourceUrlError("source URL has an invalid hostname") from exc
    if not hostname:
        raise InvalidSourceUrlError("source URL requires a hostname")
    formatted_host = f"[{hostname}]" if ":" in hostname else hostname
    netloc = formatted_host + (f":{port}" if port is not None else "")
    return SplitResult(
        scheme=scheme,
        netloc=netloc,
        path=parsed.path or "/",
        query=parsed.query,
        fragment="",
    )


def _resolve_public_addresses(parsed: SplitResult) -> set[str]:
    hostname = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        records = socket.getaddrinfo(
            hostname,
            port,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
    except OSError as exc:
        raise SourceFetchError("source URL hostname could not be resolved") from exc
    addresses: set[str] = set()
    for record in records:
        raw_address = str(record[4][0]).split("%", 1)[0]
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            raise InvalidSourceUrlError(
                "source URL resolved to an invalid address"
            ) from exc
        if not address.is_global:
            raise InvalidSourceUrlError(
                "source URL must resolve only to public network addresses"
            )
        addresses.add(str(address))
    if not addresses:
        raise SourceFetchError("source URL hostname returned no usable addresses")
    return addresses


def _validate_response_peer(
    response: httpx.Response, resolved_addresses: set[str]
) -> None:
    stream = response.extensions.get("network_stream")
    peer = (
        stream.get_extra_info("server_addr")
        if stream is not None and hasattr(stream, "get_extra_info")
        else None
    )
    if not isinstance(peer, tuple) or not peer:
        raise SourceFetchError("source URL connection address could not be verified")
    try:
        address = ipaddress.ip_address(str(peer[0]).split("%", 1)[0])
    except ValueError as exc:
        raise SourceFetchError("source URL connection address was invalid") from exc
    if not address.is_global or str(address) not in resolved_addresses:
        raise InvalidSourceUrlError(
            "source URL connection did not match its validated public address"
        )


@contextmanager
def _stream_public_response(
    client: httpx.Client,
    parsed: SplitResult,
    resolved_addresses: set[str],
) -> Iterator[httpx.Response]:
    last_error: httpx.HTTPError | None = None
    for raw_address in sorted(
        resolved_addresses,
        key=lambda value: (ipaddress.ip_address(value).version, value),
    ):
        address = ipaddress.ip_address(raw_address)
        formatted_address = f"[{address}]" if address.version == 6 else str(address)
        port = parsed.port
        pinned_netloc = formatted_address + (f":{port}" if port is not None else "")
        pinned_url = urlunsplit(
            SplitResult(
                scheme=parsed.scheme,
                netloc=pinned_netloc,
                path=parsed.path,
                query=parsed.query,
                fragment="",
            )
        )
        try:
            with client.stream(
                "GET",
                pinned_url,
                headers={
                    "Host": parsed.netloc,
                    "Connection": "close",
                },
                extensions={"sni_hostname": parsed.hostname},
            ) as response:
                _validate_response_peer(response, {str(address)})
                yield response
                return
        except (
            httpx.ConnectError,
            httpx.ConnectTimeout,
        ) as exc:  # diagnostic-expected: retry the next prevalidated public address
            last_error = exc
            continue
    if last_error is not None:
        raise SourceFetchError("source URL could not be reached") from last_error
    raise SourceFetchError("source URL hostname returned no usable addresses")


def _display_source_url(parsed: SplitResult) -> str:
    return urlunsplit(
        SplitResult(
            scheme=parsed.scheme,
            netloc=parsed.netloc,
            path=parsed.path,
            query="",
            fragment="",
        )
    )


def _url_filename(parsed: SplitResult, media_type: str | None) -> str:
    candidate = unquote(posixpath.basename(parsed.path)).strip()
    if candidate:
        try:
            return safe_filename(candidate)
        except (
            InvalidDocumentError
        ):  # diagnostic-expected: fall back to a media-derived safe filename
            pass
    normalized_media = (media_type or "").partition(";")[0].strip().lower()
    extension = {
        "text/markdown": ".md",
        "text/csv": ".csv",
        "application/csv": ".csv",
        "application/json": ".json",
        "application/jsonl": ".jsonl",
        "application/x-jsonlines": ".jsonl",
        "application/x-ndjson": ".jsonl",
        "text/html": ".html",
        "application/xhtml+xml": ".html",
        "application/pdf": ".pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    }.get(normalized_media, ".txt")
    return f"source{extension}"


def _split_text(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"[\t\f\v]+", " ", normalized)
    normalized = re.sub(r" *\n *", "\n", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
    chunks: list[str] = []
    start = 0
    while start < len(normalized):
        end = min(start + CHUNK_CHARACTERS, len(normalized))
        if end < len(normalized):
            minimum = start + CHUNK_CHARACTERS // 2
            paragraph_break = normalized.rfind("\n\n", minimum, end)
            line_break = normalized.rfind("\n", minimum, end)
            word_break = normalized.rfind(" ", minimum, end)
            boundary = max(paragraph_break, line_break, word_break)
            if boundary > start:
                end = boundary
        chunk = normalized[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(normalized):
            break
        next_start = max(end - CHUNK_OVERLAP_CHARACTERS, start + 1)
        whitespace = normalized.find(" ", next_start, end)
        start = whitespace + 1 if whitespace >= 0 else next_start
    return chunks


__all__ = [
    "BrowserRuntimeUnavailableError",
    "CHUNK_CHARACTERS",
    "DocumentTooLargeError",
    "INGESTION_VERSION",
    "InvalidDocumentError",
    "InvalidSourceUrlError",
    "KnowledgeIngestionError",
    "MAX_DOCUMENT_BYTES",
    "MAX_SOURCE_REDIRECTS",
    "MAX_SOURCE_URL_LENGTH",
    "FetchedUrlDocument",
    "SourceFetchError",
    "UnsupportedDocumentError",
    "build_chunks",
    "extract_document",
    "fetch_url_document",
    "ingest_document",
    "knowledge_summary",
    "migrate_inline_knowledge_indexes",
    "reindex_document",
    "safe_filename",
]
