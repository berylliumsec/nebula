"""Synchronous index adapter backed by the worker's async private host channel."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from concurrent.futures import Future
import json
from pathlib import Path
import threading
from typing import Any
from uuid import uuid4

import httpx

from .diagnostics import create_diagnostic_task, record_diagnostic
from .execution_scope import current_execution_lease
from .index_calls import question_ends
from .knowledge_index import (
    IndexedKnowledgeChunk,
    KnowledgeIndexError,
    KnowledgeIndexHostAway,
    KnowledgeIndexInterrupted,
    KnowledgeIndexStatus,
    KnowledgeIndexUnconfirmed,
)
from .runtime_coordination import LeaseLost
from .runtime_host_services import HostServiceClient
from .runtime_ipc import RuntimeIpcError, RuntimeIpcUndispatched
from .runtime_vault import RuntimeVault
from .shared_knowledge_rpc import (
    INDEX_CONTENT_BYTES,
    INDEX_OPERATION,
    INDEX_QUERY_CHARACTERS,
    input_purpose,
)

CALL_SECONDS = 30.0
# A source write takes as long as its document needs, and hosts of every
# release finish a write they accepted before they end its connection, so the
# end of the connection, not a clock, says the write is over. A host that dies
# ends it too.
WRITE_TIMEOUT = httpx.Timeout(CALL_SECONDS, read=None)
# Failures that prove the host never started the call.
_NOT_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    RuntimeIpcUndispatched,
)


def _searches(queries) -> list[str]:
    """Queries the host accepts: an over-long one becomes its two ends."""

    return list(
        dict.fromkeys(
            part
            for query in queries
            for part in question_ends(query, INDEX_QUERY_CHARACTERS)
        )
    )


class _RemoteReranker:
    def __init__(self, index):
        self.index = index

    @property
    def ready(self):
        return bool((self.index._metadata.get("reranker") or {}).get("ready"))

    def ensure_started(self):
        try:
            self.index._background("prepare_reranker")
        except KnowledgeIndexError as error:
            # Like the local model, a preparation that cannot start never
            # fails the search that asked for it.
            record_diagnostic(
                "warning",
                "knowledge",
                "knowledge.remote.reranker_unavailable",
                "The host could not be asked to prepare the relevance model; "
                "the retrieval ranking is used unchanged.",
                outcome="fallback",
                stage="knowledge-rerank",
                retryable=True,
                exception=error,
            )

    def score(self, pairs):
        return self.index._call("rerank", {"pairs": list(pairs)})


class RemoteKnowledgeIndex:
    def __init__(self, client, data_root: Path):
        self.client, self.loop = client, asyncio.get_running_loop()
        self.vault = RuntimeVault(
            data_root / "runtime" / "index-payloads", maximum_bytes=INDEX_CONTENT_BYTES
        )
        self._metadata: dict[str, Any] = {}
        self._pending: set[Future[Any]] = set()
        self._pending_lock = threading.Lock()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._reranker = _RemoteReranker(self)
        self._stopping = asyncio.Event()

    def stop_waiting(self):
        """This worker stops: end writes no host has taken on yet."""
        self._stopping.set()

    async def refresh(self):
        await self._rpc("metadata", {})

    @property
    def descriptor(self):
        return dict(self._metadata["descriptor"])

    @property
    def library_descriptor(self):
        return dict(self._metadata["library_descriptor"])

    @property
    def status(self):
        return KnowledgeIndexStatus.model_validate(self._metadata["status"])

    @property
    def reranker(self):
        return self._reranker if self._metadata.get("reranker") is not None else None

    async def _rpc(self, action, arguments, lease=None, timeout=CALL_SECONDS):
        lease = lease or current_execution_lease()
        if lease is None:
            raise LeaseLost("Shared indexing requires exact project ownership")
        result = await self.client.call(
            INDEX_OPERATION,
            {"lease": asdict(lease), "action": action, "arguments": arguments},
            timeout=timeout,
        )
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise KnowledgeIndexError("Invalid shared index result")
        if result["ok"]:
            if set(result) != {"ok", "value", "metadata"} or not isinstance(
                result["metadata"], dict
            ):
                raise KnowledgeIndexError("Invalid shared index metadata")
            self._metadata = result["metadata"]
            return result["value"]
        if result.get("error") == "lease_lost":
            raise LeaseLost("Project ownership changed or expired")
        if result.get("error") == "interrupted":
            raise KnowledgeIndexInterrupted("Core stopped before indexing finished")
        raise KnowledgeIndexError(
            "The shared index rejected this request; read its current source and retry"
        )

    async def _source_rpc(self, action, arguments, lease):
        """Send a source write until a host takes it on and finishes it.

        A stopping host ends the write early and says so, and between two hosts
        nothing answers. Sending it again is safe in both cases: a write first
        removes what an earlier one left. The wait is the one every host call
        has across a supervisor replacement.
        """
        deadline = self.loop.time() + HostServiceClient.reconnect_seconds
        delay = 0.1
        while True:
            try:
                return await self._rpc(action, arguments, lease, WRITE_TIMEOUT)
            except (KnowledgeIndexInterrupted, *_NOT_SENT) as error:
                # diagnostic-expected: the host is being replaced; the wait ends with an error of its own.
                if self._stopping.is_set():
                    raise KnowledgeIndexInterrupted(
                        "This worker stopped before a host indexed the source"
                    ) from error
                if self.loop.time() + delay > deadline:
                    raise KnowledgeIndexHostAway(
                        "No host indexed the source; its saved data remains intact"
                    ) from error
            try:
                async with asyncio.timeout(delay):
                    await self._stopping.wait()
            except TimeoutError:
                # diagnostic-expected: the worker still runs; ask again.
                pass
            delay = min(delay * 2, 2.0)

    @staticmethod
    def _require_thread():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # diagnostic-expected: no running loop is the required synchronous worker-thread context.
            return
        raise KnowledgeIndexError(
            "Synchronous shared index calls require the index worker thread"
        )

    def _call(self, action, arguments, *, write=False, source=False):
        """Run one host operation from an index worker thread.

        ``write`` waits for the host to finish, and tells a write that never
        started from one whose result was lost. ``source`` is a write that is
        sent again to the next host when its host stops.
        """

        self._require_thread()
        lease = current_execution_lease()
        if lease is None:
            raise LeaseLost("Shared indexing requires exact project ownership")
        future = asyncio.run_coroutine_threadsafe(
            self._source_rpc(action, arguments, lease)
            if source
            else self._rpc(
                action, arguments, lease, WRITE_TIMEOUT if write else CALL_SECONDS
            ),
            self.loop,
        )
        with self._pending_lock:
            self._pending.add(future)

        def completed(item):
            with self._pending_lock:
                self._pending.discard(item)
            if not item.cancelled():
                item.exception()

        future.add_done_callback(completed)
        try:
            return future.result(timeout=None if write else CALL_SECONDS + 5)
        except _NOT_SENT as error:
            raise KnowledgeIndexError(
                "The shared index is unavailable; saved source data remains intact"
            ) from error
        except (RuntimeIpcError, httpx.HTTPError) as error:
            if write:
                raise KnowledgeIndexUnconfirmed(
                    "The host ended this index write without confirming it; "
                    "read its saved source before retrying"
                ) from error
            raise KnowledgeIndexError(
                "The shared index is unavailable; saved source data remains intact"
            ) from error
        except TimeoutError as error:
            # The accepted host operation remains owned by that service and
            # cannot be cancelled by abandoning this thread's response view.
            raise KnowledgeIndexError(
                "The host index is still completing; read its saved source before retrying"
            ) from error

    def _background(self, action):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # diagnostic-expected: no running loop selects the synchronous adapter; its errors still propagate.
            self._call(action, {})
        else:
            if loop is not self.loop:
                raise KnowledgeIndexError("The index belongs to another worker loop")
            task = create_diagnostic_task(
                self._rpc(action, {}),
                feature="knowledge",
                event_code="knowledge.remote.background",
                failure_message="A background shared-index request could not complete.",
                name="nebula-remote-index-background",
            )
            self._background_tasks.add(task)

            def completed(item):
                self._background_tasks.discard(item)
                if not item.cancelled():
                    item.exception()

            task.add_done_callback(completed)

    def _bulk(self, kind, value):
        self._require_thread()
        lease = current_execution_lease()
        if lease is None:
            raise LeaseLost("Shared indexing requires exact project ownership")
        nonce = str(uuid4())
        purpose = input_purpose(lease, nonce)
        raw = json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode()
        try:
            reference = self.vault.put(raw, purpose=purpose)
        except RuntimeIpcError as error:
            raise KnowledgeIndexError(
                "Index input exceeds its protected 32 MiB storage bound"
            ) from error
        try:
            self._call(
                "bulk",
                {"kind": kind, "nonce": nonce, "reference": reference},
                write=kind != "tools",
                source=kind != "tools",
            )
        finally:
            self.vault.discard(reference, purpose=purpose)

    def upsert_source(self, source, chunks):
        self._bulk(
            "engagement",
            {"source": source.model_dump(mode="json"), "chunks": list(chunks)},
        )

    def upsert_library_item(self, item, chunks):
        self._bulk(
            "library", {"source": item.model_dump(mode="json"), "chunks": list(chunks)}
        )

    def delete_source(self, source_id):
        if not self._call(
            "delete", {"kind": "engagement", "source_id": source_id}, write=True
        ):
            raise KnowledgeIndexError(
                "Legacy index cleanup is deferred; deleted SQL sources stay excluded from retrieval"
            )

    def delete_library_item(self, item_id):
        if not self._call(
            "delete", {"kind": "library", "source_id": item_id}, write=True
        ):
            raise KnowledgeIndexError(
                "Legacy index cleanup is deferred; deleted SQL items stay excluded from retrieval"
            )

    def query(self, engagement_id, queries, *, limit):
        lease = current_execution_lease()
        if lease is None or lease.project_id != engagement_id:
            raise LeaseLost("Knowledge retrieval requires its exact project context")
        return [
            IndexedKnowledgeChunk(**row)
            for row in self._call(
                "query",
                {"kind": "engagement", "queries": _searches(queries), "limit": limit},
            )
        ]

    def query_library(self, queries, *, limit):
        return [
            IndexedKnowledgeChunk(**row)
            for row in self._call(
                "query",
                {"kind": "library", "queries": _searches(queries), "limit": limit},
            )
        ]

    def embed(self, texts):
        return self._call("embed", {"texts": list(texts)})

    def prepare_model(self):
        self._call("prepare_model", {})

    def index_tools(self, documents):
        self._bulk("tools", dict(documents))

    def rank_tools(self, query, fingerprints, *, limit):
        best: dict[str, float] = {}
        for search in _searches([query]):
            for key, score in self._call(
                "rank_tools",
                {
                    "query": search,
                    "fingerprints": list(fingerprints),
                    "limit": limit,
                },
            ):
                best[key] = max(score, best.get(key, score))
        return sorted(best.items(), key=lambda item: -item[1])[:limit]

    async def close(self):
        with self._pending_lock:
            pending = tuple(self._pending)
        if pending:
            await asyncio.gather(
                *(asyncio.wrap_future(item) for item in pending), return_exceptions=True
            )
        if self._background_tasks:
            await asyncio.gather(*tuple(self._background_tasks), return_exceptions=True)
