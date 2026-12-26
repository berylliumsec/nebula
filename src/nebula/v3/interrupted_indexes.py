"""Index saved documents again whose index write did not run to its end.

A Core that stops, crashes or hands a project over leaves the documents it was
indexing, and those waiting behind them, saved as ``indexing``. Their artifact
is complete, so the next Core rebuilds their index from it, one at a time and
in the background.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from .artifacts import ArtifactStore, ArtifactStoreError
from .async_utils import finish_cleanup
from .diagnostics import create_diagnostic_task, record_caught_exception
from .diagnostics import record_diagnostic
from .database import database_unavailable
from .domain import Artifact, KnowledgeSource, LibraryItem, utc_now
from .knowledge import (
    GLOBAL_LIBRARY_ARTIFACT_OWNER,
    INDEX_RESUMES,
    MAX_INDEX_RESUMES,
    IndexTurnEnded,
    KnowledgeIngestionError,
    KnowledgeSourceIndexError,
    LibraryItemIndexError,
    _finish_index,
    _finish_write,
    _index_metadata,
    _published,
    _saved_document,
    _turns,
    _with_resumes,
    _write_and_finish,
    settle_interrupted_indexes,
)
from .knowledge_index import (
    KnowledgeIndex,
    KnowledgeIndexHostAway,
    KnowledgeIndexInterrupted,
    KnowledgeIndexUnconfirmed,
)
from .runtime_coordination import LeaseLost
from .storage import ConflictError, NebulaStore, NotFoundError

_Record = KnowledgeSource | LibraryItem

# How long to wait before asking a database that was away again.
DATABASE_RETRY_SECONDS = 1.0


def _request(record: _Record) -> Any:
    return record.metadata.get("runtime_index_request")


class InterruptedIndexes:
    """The documents this process still has to index, and the task doing it."""

    def __init__(
        self,
        store: NebulaStore,
        artifact_store: ArtifactStore,
        knowledge_index: KnowledgeIndex | None,
        *models: type[Any],
    ) -> None:
        self.store = store
        self.artifacts = artifact_store
        self.index: Any = knowledge_index
        self.models = models
        self.pending: dict[str, _Record] = {}
        self.writing = False
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self.index is None:
            return
        for model in self.models:
            for record in await settle_interrupted_indexes(self.store, model):
                self.add(record)
        _turns().resume = self.add
        self._task = create_diagnostic_task(
            self._run(),
            feature="knowledge",
            event_code="knowledge.index.resume",
            failure_message="Documents left mid-index wait for the next start.",
            name="nebula-interrupted-indexes",
        )

    async def close(self) -> None:
        if self._task is None:
            return
        _turns().resume = None
        self._task.cancel()
        await asyncio.wait({self._task})

    def add(self, record: _Record) -> None:
        self.pending[record.id] = record
        self._wake.set()

    def hand_over(self) -> None:
        """Start no further index: the project's next owner resumes them all."""
        _turns().hand_over()

    def keep(self) -> None:
        """The project stays with this worker; go on with what waits."""
        turns = _turns()
        if turns.leaving:
            turns.leaving = False
            self._wake.set()

    async def _run(self) -> None:
        away = False
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self.pending:
                record = next(iter(self.pending.values()))
                try:
                    async with _turns().turn():
                        self.pending.pop(record.id, None)
                        self.writing = True
                        try:
                            await self._resume(record)
                        finally:
                            self.writing = False
                    away = False
                except IndexTurnEnded:
                    # diagnostic-expected: the project is being handed over.
                    break
                except KnowledgeIndexHostAway:
                    # diagnostic-expected: this write waited for a host; the
                    # next one goes on waiting.
                    self.pending[record.id] = record
                except (KnowledgeIndexInterrupted, LeaseLost):
                    # diagnostic-expected: this process stops or lost the
                    # project; the next owner resumes what is left.
                    return
                except KnowledgeIndexUnconfirmed as exc:
                    # diagnostic-expected: recorded by _failed.
                    self.pending[record.id] = record
                    self._failed(record, exc, "is indexed again")
                except Exception as exc:
                    # diagnostic-expected: recorded by _failed.
                    if not database_unavailable(exc):
                        self._failed(record, exc, "waits for the next start")
                        continue
                    self.pending[record.id] = record
                    if not away:
                        self._failed(
                            record, exc, "is indexed once the database answers"
                        )
                    away = True
                    await asyncio.sleep(DATABASE_RETRY_SECONDS)

    def _failed(self, record: _Record, exc: BaseException, then: str) -> None:
        record_caught_exception(
            "knowledge",
            "knowledge.index.resume_failed",
            f"A document could not be indexed in the background; it {then}.",
            exc,
            stage="knowledge",
            metadata={"entity_id": record.id, "kind": record.entity_kind},
        )

    async def _resume(self, record: _Record) -> None:
        model = type(record)
        counted = None
        try:
            counted = await self._count(model, record)
            if counted is None:
                return
            try:
                attempt = await self._read(model, record, counted)
                if attempt is None:
                    return
                submitted, chunks = attempt
                await _finish_write(
                    self.index,
                    _write_and_finish(self.store, model, self.index, submitted, chunks),
                )
            except (KnowledgeIndexInterrupted, asyncio.CancelledError):
                # A planned stop is not the document's doing. If the write did
                # finish, its outcome is saved and there is nothing to undo.
                await finish_cleanup(self._refund(model, counted))
                raise
        except (KnowledgeSourceIndexError, LibraryItemIndexError) as exc:
            # diagnostic-expected: recorded by _failed.
            self._failed(record, exc, "needs a reindex")
        except (ConflictError, NotFoundError):
            # diagnostic-expected: the source was deleted or reindexed meanwhile.
            return
        except (KnowledgeIndexInterrupted, KnowledgeIndexUnconfirmed, LeaseLost):
            # diagnostic-expected: _run keeps this document for later.
            raise
        except Exception as exc:
            if database_unavailable(exc):
                raise
            # Nothing here starts it again, and left as indexing it would keep
            # the project's worker for ever.
            await _finish_index(self.store, model, counted or record, "error")
            self._failed(record, exc, "needs a reindex")

    async def _refund(self, model, counted: _Record) -> None:
        try:
            current = await self.store.get(model, counted.id)
            if current.status == "indexing":
                await _finish_index(
                    self.store,
                    model,
                    counted,
                    "indexing",
                    resumes=counted.metadata[INDEX_RESUMES] - 1,
                )
        except (ConflictError, NotFoundError):
            # diagnostic-expected: the source was deleted or reindexed meanwhile.
            return

    async def _count(self, model, record: _Record) -> _Record | None:
        """Save the attempt first: reading the file can end Core as well."""

        current = await self.store.get(model, record.id)
        if current.status != "indexing" or _request(current) != _request(record):
            return None
        if await _published(self.store, current):
            # Its write had finished; only the outcome was not saved.
            await _finish_index(self.store, model, current, "ready")
            return None
        resumes = current.metadata.get(INDEX_RESUMES, 0)
        if resumes >= MAX_INDEX_RESUMES:
            await _finish_index(self.store, model, current, "error")
            record_diagnostic(
                "error",
                "knowledge",
                "knowledge.index.resumes_spent",
                "Core stopped each time it indexed this document, so it is not "
                "indexed again until someone reindexes it.",
                outcome="failure",
                stage="knowledge",
                retryable=True,
                metadata={"entity_id": record.id, "kind": record.entity_kind},
            )
            return None
        metadata = _with_resumes(current.metadata, resumes + 1)
        # The request keeps its name: an operator's reindex gives it another.
        metadata["runtime_index_request"] = _request(current) or str(uuid4())
        return await self.store.update(
            model,
            current.id,
            {"metadata": metadata},
            expected_revision=current.revision,
        )

    async def _read(self, model, record: _Record, current: _Record):
        """Rebuild the chunks, or end the source as ``error``."""

        try:
            if current.artifact_id is None:
                raise ArtifactStoreError("the document has no saved artifact")
            artifact = await self.store.get(Artifact, current.artifact_id)
            library = isinstance(current, LibraryItem)
            owner = (
                GLOBAL_LIBRARY_ARTIFACT_OWNER
                if isinstance(current, LibraryItem)
                else current.engagement_id
            )
            if artifact.engagement_id != owner:
                raise ArtifactStoreError("the artifact belongs to another owner")
            extracted, chunks = await asyncio.to_thread(
                _saved_document, self.artifacts, artifact, current
            )
        except (
            ArtifactStoreError,
            KnowledgeIngestionError,
            NotFoundError,
            OSError,
        ) as exc:
            # diagnostic-expected: recorded by _failed.
            await _finish_index(self.store, model, current, "error")
            self._failed(record, exc, "has no usable saved file")
            return None
        metadata = {
            **current.metadata,
            **_index_metadata(
                artifact,
                chunks=None,
                index_chunks=chunks,
                chunk_count=len(chunks),
                indexed_at=utc_now().isoformat(),
                index_descriptor=(
                    self.index.library_descriptor if library else self.index.descriptor
                ),
            ),
        }
        metadata["runtime_index_request"] = _request(current)
        metadata.pop("chunks", None)
        return (
            await self.store.update(
                model,
                current.id,
                {"document_count": len(chunks), "metadata": metadata},
                expected_revision=current.revision,
            ),
            chunks,
        )
