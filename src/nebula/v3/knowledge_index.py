"""Persistent vector retrieval for engagement knowledge documents.

The Chroma collection is a rebuildable index.  The authoritative document
remains the immutable Nebula artifact referenced by ``KnowledgeSource``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock
from typing import Any, Literal, Protocol, cast

import chromadb
import numpy as np
from chromadb.api.types import DefaultEmbeddingFunction, Documents, Embeddings
from chromadb.api.client import Client
from chromadb.config import Settings
from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import ONNXMiniLM_L6_V2

from .diagnostics import record_caught_exception
from .domain import KnowledgeSource, LibraryItem, NebulaModel
from .knowledge_rerank import CrossEncoderReranker, RerankerStatus


COLLECTION_NAME = "nebula-knowledge-v1"
LIBRARY_COLLECTION_NAME = "nebula-library-v1"
# Tool documents are keyed by a content fingerprint, so an MCP server that
# reconnects with unchanged tools re-embeds nothing.
TOOL_COLLECTION_NAME = "nebula-tools-v1"
PRODUCT_COLLECTION_NAME = "nebula-product-help-v1"
INDEX_BACKEND = "chromadb"
INDEX_VERSION = "nebula.chroma.v1"
UPSERT_BATCH_SIZE = 500
# An index write can be interrupted only between embedded batches, and the
# model embeds this many texts at a time, so larger ones only delay a stop.
EMBED_BATCH_SIZE = 32
DEFAULT_MODEL_BYTES = 83_178_821
_MODEL_FILES = (
    "config.json",
    "model.onnx",
    "special_tokens_map.json",
    "tokenizer_config.json",
    "tokenizer.json",
    "vocab.txt",
)


class KnowledgeIndexError(RuntimeError):
    """A persistent knowledge-index operation could not be completed."""


class KnowledgeIndexUnconfirmed(KnowledgeIndexError):
    """The index owner ended a write without saying whether it was published.

    The write may have completed; its saved index state says what happened.
    """


class KnowledgeIndexInterrupted(KnowledgeIndexError):
    """Core is stopping, so an index write ended before its last batch."""


class KnowledgeIndexHostAway(KnowledgeIndexInterrupted):
    """No host took an index write on within the reconnect window."""


class KnowledgeIndexStatus(NebulaModel):
    """Operator-safe state for local embedding-model preparation."""

    backend: str = INDEX_BACKEND
    state: Literal["disabled", "required", "downloading", "preparing", "ready", "error"]
    model: str = ONNXMiniLM_L6_V2.MODEL_NAME
    downloaded_bytes: int = 0
    total_bytes: int = DEFAULT_MODEL_BYTES
    detail: str | None = None
    # The local relevance model that decides which retrieved chunks a
    # request carries; absent where no reranker is configured.
    reranker: RerankerStatus | None = None


class _ModelStatusTracker:
    def __init__(self, *, ready: bool, model: str = ONNXMiniLM_L6_V2.MODEL_NAME):
        self._lock = Lock()
        self._status = KnowledgeIndexStatus(
            state="ready" if ready else "required",
            model=model,
            downloaded_bytes=DEFAULT_MODEL_BYTES if ready else 0,
        )

    def snapshot(self) -> KnowledgeIndexStatus:
        with self._lock:
            return self._status.model_copy(deep=True)

    def downloading(self, *, downloaded: int, total: int) -> None:
        with self._lock:
            bounded_total = max(1, total or DEFAULT_MODEL_BYTES)
            self._status = self._status.model_copy(
                update={
                    "state": "downloading",
                    "downloaded_bytes": min(max(0, downloaded), bounded_total),
                    "total_bytes": bounded_total,
                    "detail": None,
                }
            )

    def preparing(self) -> None:
        with self._lock:
            self._status = self._status.model_copy(
                update={
                    "state": "preparing",
                    "downloaded_bytes": self._status.total_bytes,
                    "detail": None,
                }
            )

    def ready(self) -> None:
        with self._lock:
            self._status = self._status.model_copy(
                update={
                    "state": "ready",
                    "downloaded_bytes": self._status.total_bytes,
                    "detail": None,
                }
            )

    def failed(self) -> None:
        with self._lock:
            self._status = self._status.model_copy(
                update={
                    "state": "error",
                    "detail": "The local embedding model could not be prepared.",
                }
            )


class _DownloadProgress:
    def __init__(self, tracker: _ModelStatusTracker, *, total: int):
        self.tracker = tracker
        self.total = total or DEFAULT_MODEL_BYTES
        self.downloaded = 0

    def __enter__(self) -> "_DownloadProgress":
        self.tracker.downloading(downloaded=0, total=self.total)
        return self

    def __exit__(self, *_args: object) -> None:
        self.tracker.preparing()

    def update(self, size: int) -> None:
        self.downloaded += size
        self.tracker.downloading(downloaded=self.downloaded, total=self.total)


class _TrackedDefaultEmbeddingFunction(DefaultEmbeddingFunction):
    """Chroma's default local model with observable first-use progress."""

    def __init__(self, tracker: _ModelStatusTracker) -> None:
        self._tracker = tracker
        self._model = ONNXMiniLM_L6_V2()
        self._model.tqdm = self._progress

    def _progress(self, **options: Any) -> _DownloadProgress:
        total = options.get("total")
        return _DownloadProgress(
            self._tracker,
            total=total if isinstance(total, int) else DEFAULT_MODEL_BYTES,
        )

    def __call__(self, input: Documents) -> Embeddings:
        if not _default_model_ready() and _default_model_archive().is_file():
            self._tracker.preparing()
        try:
            embeddings = self._model(input)
        except Exception as exc:
            self._tracker.failed()
            record_caught_exception(
                "knowledge",
                "knowledge.embedding_model.failed",
                "The local embedding model could not prepare or generate embeddings.",
                exc,
                stage="embedding",
                metadata={"backend": INDEX_BACKEND},
            )
            raise
        self._tracker.ready()
        return embeddings


def _default_model_directory() -> Path:
    return Path(ONNXMiniLM_L6_V2.DOWNLOAD_PATH) / ONNXMiniLM_L6_V2.EXTRACTED_FOLDER_NAME


def _default_model_archive() -> Path:
    return Path(ONNXMiniLM_L6_V2.DOWNLOAD_PATH) / ONNXMiniLM_L6_V2.ARCHIVE_FILENAME


def _default_model_ready() -> bool:
    directory = _default_model_directory()
    return all((directory / filename).is_file() for filename in _MODEL_FILES)


@dataclass(frozen=True)
class IndexedKnowledgeChunk:
    """A vector-search result with the provenance needed for a citation."""

    id: str
    text: str
    source_id: str
    artifact_id: str | None
    page: int | None
    distance: float
    rank: int
    scope: Literal["engagement", "library"] = "engagement"
    index_digest: str | None = None


class KnowledgeIndex(Protocol):
    """Storage-neutral seam used by ingestion and chat retrieval."""

    @property
    def descriptor(self) -> dict[str, str]: ...

    @property
    def library_descriptor(self) -> dict[str, str]: ...

    @property
    def status(self) -> KnowledgeIndexStatus: ...

    def upsert_source(
        self, source: KnowledgeSource, chunks: Sequence[dict[str, Any]]
    ) -> None: ...

    def delete_source(self, source_id: str) -> None: ...

    def upsert_library_item(
        self, item: LibraryItem, chunks: Sequence[dict[str, Any]]
    ) -> None: ...

    def delete_library_item(self, item_id: str) -> None: ...

    def query_library(
        self,
        queries: Sequence[str],
        *,
        limit: int,
    ) -> list[IndexedKnowledgeChunk]: ...

    def query(
        self,
        engagement_id: str,
        queries: Sequence[str],
        *,
        limit: int,
    ) -> list[IndexedKnowledgeChunk]: ...


class ChromaKnowledgeIndex:
    """A local persistent Chroma collection using Chroma's embedding function."""

    def __init__(
        self,
        path: str | Path,
        *,
        embedding_function: Any | None = None,
        reranker: CrossEncoderReranker | None = None,
    ) -> None:
        self.reranker = reranker
        self._stopping = Event()
        self.path = Path(path).expanduser().resolve()
        self.path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.chmod(0o700)
        if embedding_function is None:
            self._model_status = _ModelStatusTracker(ready=_default_model_ready())
            embedding_function = _TrackedDefaultEmbeddingFunction(self._model_status)
        else:
            name = getattr(embedding_function, "name", lambda: "custom")()
            self._model_status = _ModelStatusTracker(ready=True, model=str(name))
        self._embedding_function = embedding_function
        try:
            self._client = chromadb.PersistentClient(
                path=self.path,
                settings=Settings(anonymized_telemetry=False),
            )
            options: dict[str, Any] = {
                "name": COLLECTION_NAME,
                "metadata": {"hnsw:space": "cosine", "index_version": INDEX_VERSION},
            }
            options["embedding_function"] = embedding_function
            self._collection = self._client.get_or_create_collection(**options)
            library_options: dict[str, Any] = {
                "name": LIBRARY_COLLECTION_NAME,
                "metadata": {"hnsw:space": "cosine", "index_version": INDEX_VERSION},
                "embedding_function": embedding_function,
            }
            self._library_collection = self._client.get_or_create_collection(
                **library_options
            )
            tool_options: dict[str, Any] = {
                "name": TOOL_COLLECTION_NAME,
                "metadata": {"hnsw:space": "cosine", "index_version": INDEX_VERSION},
                "embedding_function": embedding_function,
            }
            self._tool_collection = self._client.get_or_create_collection(
                **tool_options
            )
            product_options: dict[str, Any] = {
                "name": PRODUCT_COLLECTION_NAME,
                "metadata": {"hnsw:space": "cosine", "index_version": INDEX_VERSION},
                "embedding_function": embedding_function,
            }
            self._product_collection = self._client.get_or_create_collection(
                **product_options
            )
        except Exception as exc:
            raise KnowledgeIndexError("could not initialize the Chroma index") from exc

    def interrupt(self) -> None:
        """End running and later index writes at their next batch; Core stops."""
        self._stopping.set()

    def _batches(self, items: Sequence[Any]) -> Iterator[Any]:
        for start in range(0, len(items), EMBED_BATCH_SIZE):
            self._check_running()
            yield items[start : start + EMBED_BATCH_SIZE]

    def _check_running(self) -> None:
        if self._stopping.is_set():
            raise KnowledgeIndexInterrupted("Core stopped before indexing finished")

    def close(self) -> None:
        """Release this host's persistent client after its accepted work drains."""
        cast(Client, self._client).close()

    @property
    def descriptor(self) -> dict[str, str]:
        return {
            "index_backend": INDEX_BACKEND,
            "index_version": INDEX_VERSION,
            "collection": COLLECTION_NAME,
        }

    @property
    def library_descriptor(self) -> dict[str, str]:
        return {
            "index_backend": INDEX_BACKEND,
            "index_version": INDEX_VERSION,
            "collection": LIBRARY_COLLECTION_NAME,
        }

    @property
    def status(self) -> KnowledgeIndexStatus:
        status = self._model_status.snapshot()
        if self.reranker is not None:
            status = status.model_copy(update={"reranker": self.reranker.status})
        return status

    def sync_product_knowledge(self) -> dict[str, str | int | bool]:
        """Mirror current packaged product guidance without downloading a model."""

        from .product_knowledge import packaged_product_passages

        try:
            digest, rows = packaged_product_passages()
            metadata = self._product_collection.metadata or {}
            if metadata.get(
                "source_digest"
            ) == digest and self._product_collection.count() == len(rows):
                return {
                    "source_digest": digest,
                    "passage_count": len(rows),
                    "updated": False,
                }
            existing = self._product_collection.get(include=[])["ids"]
            for start in range(0, len(existing), UPSERT_BATCH_SIZE):
                self._product_collection.delete(
                    ids=existing[start : start + UPSERT_BATCH_SIZE]
                )
            for start in range(0, len(rows), UPSERT_BATCH_SIZE):
                batch = rows[start : start + UPSERT_BATCH_SIZE]
                self._product_collection.upsert(
                    ids=[str(row["id"]) for row in batch],
                    documents=[str(row["text"]) for row in batch],
                    metadatas=[
                        {
                            "source_path": str(row["source_path"]),
                            "heading": str(row["heading"]),
                        }
                        for row in batch
                    ],
                    embeddings=cast(
                        Embeddings,
                        [
                            np.frombuffer(
                                cast(bytes, row["vector"]), dtype="<f2"
                            ).astype(np.float32)
                            for row in batch
                        ],
                    ),
                )
            self._product_collection.modify(
                metadata={
                    "index_version": INDEX_VERSION,
                    "source_digest": digest,
                }
            )
            return {
                "source_digest": digest,
                "passage_count": len(rows),
                "updated": True,
            }
        except Exception as exc:
            raise KnowledgeIndexError(
                "could not synchronize product guidance to Chroma"
            ) from exc

    def upsert_source(
        self, source: KnowledgeSource, chunks: Sequence[dict[str, Any]]
    ) -> None:
        """Replace all indexed chunks for one authoritative source."""

        try:
            self._check_running()
            self._collection.delete(where={"source_id": source.id})
            for batch in self._batches(chunks):
                ids: list[str] = []
                documents: list[str] = []
                metadatas: list[dict[str, Any]] = []
                for raw in batch:
                    chunk_id = str(raw["id"])
                    text = str(raw["text"])
                    metadata: dict[str, str | int | bool] = {
                        "engagement_id": source.engagement_id,
                        "source_id": source.id,
                        "name": source.name,
                    }
                    digest = source.metadata.get("runtime_index_digest")
                    if isinstance(digest, str):
                        metadata["runtime_index_digest"] = digest
                    artifact_id = raw.get("artifact_id") or source.artifact_id
                    if isinstance(artifact_id, str):
                        metadata["artifact_id"] = artifact_id
                    page = raw.get("page")
                    if isinstance(page, int) and page > 0:
                        metadata["page"] = page
                    ids.append(chunk_id)
                    documents.append(text)
                    metadatas.append(metadata)
                self._collection.upsert(
                    ids=ids,
                    documents=documents,
                    metadatas=cast(Any, metadatas),
                )
        except KnowledgeIndexInterrupted:
            raise
        except Exception as exc:
            raise KnowledgeIndexError(
                f"could not index knowledge source {source.id}"
            ) from exc
        if self.reranker is not None:
            # Knowledge now exists to be retrieved, so the model that judges
            # its relevance is fetched now, like the embedding model was.
            self.reranker.ensure_started()

    def delete_source(self, source_id: str) -> None:
        try:
            self._collection.delete(where={"source_id": source_id})
        except Exception as exc:
            raise KnowledgeIndexError(
                f"could not remove knowledge source {source_id} from the index"
            ) from exc

    def upsert_library_item(
        self, item: LibraryItem, chunks: Sequence[dict[str, Any]]
    ) -> None:
        """Replace all indexed chunks for one workspace Library item."""

        try:
            self._check_running()
            self._library_collection.delete(where={"source_id": item.id})
            for batch in self._batches(chunks):
                ids: list[str] = []
                documents: list[str] = []
                metadatas: list[dict[str, Any]] = []
                for raw in batch:
                    metadata: dict[str, str | int | bool] = {
                        "source_id": item.id,
                        "name": item.name,
                        "scope": "library",
                    }
                    digest = item.metadata.get("runtime_index_digest")
                    if isinstance(digest, str):
                        metadata["runtime_index_digest"] = digest
                    artifact_id = raw.get("artifact_id") or item.artifact_id
                    if isinstance(artifact_id, str):
                        metadata["artifact_id"] = artifact_id
                    page = raw.get("page")
                    if isinstance(page, int) and page > 0:
                        metadata["page"] = page
                    ids.append(str(raw["id"]))
                    documents.append(str(raw["text"]))
                    metadatas.append(metadata)
                self._library_collection.upsert(
                    ids=ids,
                    documents=documents,
                    metadatas=cast(Any, metadatas),
                )
        except KnowledgeIndexInterrupted:
            raise
        except Exception as exc:
            raise KnowledgeIndexError(
                f"could not index Library item {item.id}"
            ) from exc
        if self.reranker is not None:
            self.reranker.ensure_started()

    def delete_library_item(self, item_id: str) -> None:
        try:
            self._library_collection.delete(where={"source_id": item_id})
        except Exception as exc:
            raise KnowledgeIndexError(
                f"could not remove Library item {item_id} from the index"
            ) from exc

    def prepare_model(self) -> None:
        """Download and load the embedding model outside any request path."""

        try:
            self._embedding_function(["nebula embedding model warm-up"])
        except Exception as exc:
            raise KnowledgeIndexError(
                "the local embedding model is unavailable"
            ) from exc

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed texts with the local model, one vector per text.

        Callers check ``status`` first: on a request path this must only run
        once the model is ready, never start its download.
        """

        if not texts:
            return []
        try:
            vectors = self._embedding_function(list(texts))
        except Exception as exc:
            raise KnowledgeIndexError(
                "the local embedding model is unavailable"
            ) from exc
        return [[float(value) for value in vector] for vector in vectors]

    def index_tools(self, documents: Mapping[str, str]) -> None:
        """Embed tool documents keyed by fingerprint, skipping known ones."""

        if not documents:
            return
        try:
            known = set(
                self._tool_collection.get(ids=list(documents), include=[])["ids"]
            )
            missing = [key for key in documents if key not in known]
            for batch in self._batches(missing):
                self._tool_collection.upsert(
                    ids=batch,
                    documents=[documents[key] for key in batch],
                    metadatas=cast(Any, [{"fingerprint": key} for key in batch]),
                )
        except KnowledgeIndexInterrupted:
            raise
        except Exception as exc:
            raise KnowledgeIndexError("could not index tool descriptions") from exc

    def rank_tools(
        self, query: str, fingerprints: Sequence[str], *, limit: int
    ) -> list[tuple[str, float]]:
        """Return ``(fingerprint, cosine similarity)`` pairs, best first."""

        cleaned = " ".join(query.split())
        candidates = sorted(set(fingerprints))
        if not cleaned or not candidates or limit <= 0:
            return []
        try:
            result = self._tool_collection.query(
                query_texts=[cleaned],
                n_results=min(limit, len(candidates)),
                where=cast(Any, {"fingerprint": {"$in": candidates}}),
                include=["distances"],
            )
        except Exception as exc:
            raise KnowledgeIndexError("Chroma tool retrieval failed") from exc
        ids = (result.get("ids") or [[]])[0]
        distances = (result.get("distances") or [[]])[0]
        return [
            (str(key), round(1.0 - float(distance), 4))
            for key, distance in zip(ids, distances)
        ]

    def query_library(
        self,
        queries: Sequence[str],
        *,
        limit: int,
    ) -> list[IndexedKnowledgeChunk]:
        return self._query_collection(
            self._library_collection,
            queries,
            limit=limit,
            scope="library",
        )

    def query(
        self,
        engagement_id: str,
        queries: Sequence[str],
        *,
        limit: int,
    ) -> list[IndexedKnowledgeChunk]:
        return self._query_collection(
            self._collection,
            queries,
            limit=limit,
            where={"engagement_id": engagement_id},
            scope="engagement",
        )

    def _query_collection(
        self,
        collection: Any,
        queries: Sequence[str],
        *,
        limit: int,
        scope: Literal["engagement", "library"],
        where: dict[str, str] | None = None,
    ) -> list[IndexedKnowledgeChunk]:
        cleaned = [" ".join(query.split()).strip() for query in queries]
        cleaned = [query for query in cleaned if query]
        if not cleaned or limit <= 0:
            return []
        try:
            options: dict[str, Any] = {
                "query_texts": cleaned,
                "n_results": limit,
                "include": ["documents", "metadatas", "distances"],
            }
            if where is not None:
                options["where"] = where
            result = collection.query(
                **options,
            )
        except Exception as exc:
            # Chroma reports an empty filtered collection differently across
            # releases. An entirely empty collection is an ordinary no-match.
            try:
                if collection.count() == 0:
                    return []
            except Exception as count_error:
                record_caught_exception(
                    "knowledge",
                    "knowledge.knowledge_index.caught_failure_001",
                    "The Chroma collection size could not be checked after retrieval failed.",
                    count_error,
                    stage="knowledge",
                )
            raise KnowledgeIndexError("Chroma knowledge retrieval failed") from exc

        candidates: dict[str, IndexedKnowledgeChunk] = {}
        id_rows = result.get("ids") or []
        document_rows = result.get("documents") or []
        metadata_rows = result.get("metadatas") or []
        distance_rows = result.get("distances") or []
        ordinal = 0
        for query_index, ids in enumerate(id_rows):
            documents = (
                document_rows[query_index] if query_index < len(document_rows) else []
            )
            metadatas = (
                metadata_rows[query_index] if query_index < len(metadata_rows) else []
            )
            distances = (
                distance_rows[query_index] if query_index < len(distance_rows) else []
            )
            for result_index, chunk_id in enumerate(ids):
                document = (
                    documents[result_index] if result_index < len(documents) else None
                )
                metadata = (
                    metadatas[result_index] if result_index < len(metadatas) else None
                )
                distance = (
                    distances[result_index] if result_index < len(distances) else None
                )
                if not isinstance(document, str) or not isinstance(metadata, dict):
                    continue
                source_id = metadata.get("source_id")
                if not isinstance(source_id, str):
                    continue
                artifact_id = metadata.get("artifact_id")
                page = metadata.get("page")
                candidate = IndexedKnowledgeChunk(
                    id=str(chunk_id),
                    text=document,
                    source_id=source_id,
                    artifact_id=artifact_id if isinstance(artifact_id, str) else None,
                    page=page if isinstance(page, int) and page > 0 else None,
                    distance=float(distance)
                    if isinstance(distance, (int, float))
                    else 1.0,
                    rank=ordinal,
                    scope=scope,
                    index_digest=metadata.get("runtime_index_digest")
                    if isinstance(metadata.get("runtime_index_digest"), str)
                    else None,
                )
                previous = candidates.get(candidate.id)
                if previous is None or candidate.distance < previous.distance:
                    candidates[candidate.id] = candidate
                ordinal += 1
        return sorted(candidates.values(), key=lambda item: (item.distance, item.rank))


__all__ = [
    "ChromaKnowledgeIndex",
    "INDEX_BACKEND",
    "INDEX_VERSION",
    "LIBRARY_COLLECTION_NAME",
    "IndexedKnowledgeChunk",
    "KnowledgeIndex",
    "KnowledgeIndexError",
    "KnowledgeIndexStatus",
]
