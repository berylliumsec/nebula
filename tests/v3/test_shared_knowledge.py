"""Shared-index ownership and provenance with local deterministic Chroma only."""

import asyncio
import contextlib
from dataclasses import asdict
import functools
import hashlib
from pathlib import Path
import secrets
import tempfile
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
import uvicorn

from nebula.v3 import interrupted_indexes
from nebula.v3 import knowledge as knowledge_module
from nebula.v3 import remote_knowledge as remote_module
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.chat import ChatService
from nebula.v3.database import Database, RuntimeIndexStateRow
from nebula.v3.domain import Artifact, KnowledgeSource
from nebula.v3.execution_scope import execution_context
from nebula.v3.interrupted_indexes import InterruptedIndexes
from nebula.v3.index_calls import index_call, index_digest
from nebula.v3.knowledge import ingest_document, ingest_library_item, reindex_document
from nebula.v3.knowledge_index import (
    ChromaKnowledgeIndex,
    KnowledgeIndexError,
    KnowledgeIndexInterrupted,
    KnowledgeIndexUnconfirmed,
)
from nebula.v3.knowledge_rerank import RerankerStatus
from nebula.v3.remote_knowledge import RemoteKnowledgeIndex
from nebula.v3.runtime_coordination import LEASE_MS, LeaseLost
from nebula.v3.runtime_host_services import (
    HostServiceClient,
    create_host_knowledge_index,
)
from nebula.v3.runtime_ipc import RuntimeRpcClient, RuntimeRpcServer
from nebula.v3.shared_knowledge_rpc import INDEX_OPERATION, SharedKnowledge
from nebula.v3.storage import NebulaStore
from tests.v3.test_knowledge_index import SecurityEmbeddingFunction
from tests.v3.test_runtime_coordination import cluster as cluster
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def boundary(cluster, tmp_path):
    coordinators, stores, clock = cluster
    root = tmp_path / "host"
    index = ChromaKnowledgeIndex(
        root / "knowledge-index", embedding_function=SecurityEmbeddingFunction()
    )
    host = SimpleNamespace(
        data_root=root, coordinator=SimpleNamespace(coordination=coordinators[0])
    )
    service = SharedKnowledge(host, index)
    leases = [
        await c.claim_project(project, runtime)
        for c, project, runtime in zip(
            coordinators, ("project", "other"), ("old", "new")
        )
    ]
    clients, proxies = [], []

    def peer(runtime_id):
        server = RuntimeRpcServer(secrets.token_bytes(32))
        service.register(server, runtime_id)
        client = RuntimeRpcClient(
            "unix:///isolated/shared-index",
            server.secret,
            transport=httpx.ASGITransport(app=server.app),
        )
        clients.append(client)
        remote = RemoteKnowledgeIndex(client, root)
        proxies.append(remote)
        return remote

    remotes = [peer(name) for name in ("old", "new")]
    for remote, lease in zip(remotes, leases):
        with execution_context(lease):
            await remote.refresh()
    try:
        yield SimpleNamespace(
            index=index,
            service=service,
            remotes=remotes,
            leases=leases,
            stores=stores,
            coordinators=coordinators,
            clock=clock,
            peer=peer,
            root=root,
            artifacts=ArtifactStore(root / "artifacts"),
        )
    finally:
        await asyncio.gather(*(remote.close() for remote in proxies))
        await asyncio.gather(*(client.close() for client in clients))


async def ingest(
    boundary, *, index=0, data=b"Authentication login requires a valid credential."
):
    with execution_context(boundary.leases[index]):
        return await ingest_document(
            store=boundary.stores[index],
            artifact_store=boundary.artifacts,
            engagement_id=boundary.leases[index].project_id,
            filename="synthetic.txt",
            data=data,
            knowledge_index=boundary.remotes[index],
        )


async def test_shared_chroma_keeps_project_results_and_provenance_separate(boundary):
    own = await ingest(boundary)
    other = await ingest(
        boundary, index=1, data=b"Database storage uses SQL transactions."
    )
    for index, expected in enumerate((own, other)):
        with execution_context(boundary.leases[index]):
            matches = await index_call(
                boundary.remotes[index].query,
                boundary.leases[index].project_id,
                ["login database"],
                limit=8,
            )
            assert {item.source_id for item in matches} == {expected.id}
            assert all(
                item.index_digest == expected.metadata["runtime_index_digest"]
                for item in matches
            )
            assert boundary.remotes[index].status.state == "ready"
            assert not hasattr(boundary.remotes[index], "_collection")


async def test_global_library_queries_use_the_same_host_index_across_projects(boundary):
    with execution_context(boundary.leases[0]):
        item = await ingest_library_item(
            store=boundary.stores[0],
            artifact_store=boundary.artifacts,
            filename="global.txt",
            data=b"A reusable authentication and TLS checklist.",
            knowledge_index=boundary.remotes[0],
        )
    with execution_context(boundary.leases[1]):
        matches = await index_call(
            boundary.remotes[1].query_library, ["authentication"], limit=8
        )
        assert [match.source_id for match in matches] == [item.id]
        assert matches[0].scope == "library"


async def test_remote_index_refuses_unbound_foreign_and_event_loop_calls(boundary):
    with pytest.raises(LeaseLost):
        await index_call(boundary.remotes[0].query, "project", ["login"], limit=8)
    with execution_context(boundary.leases[0]):
        with pytest.raises(LeaseLost):
            await index_call(boundary.remotes[0].query, "other", ["login"], limit=8)
        with pytest.raises(KnowledgeIndexError, match="worker thread"):
            boundary.remotes[0].query("project", ["login"], limit=8)
    response = await boundary.remotes[0].client.call(
        INDEX_OPERATION,
        {
            "lease": asdict(boundary.leases[1]),
            "action": "query",
            "arguments": {"kind": "engagement", "queries": ["login"], "limit": 8},
        },
    )
    assert response["ok"] is False and response["error"] == "lease_lost"


async def test_reindex_and_delete_publish_only_current_sql_sources(boundary):
    source = await ingest(boundary)
    with execution_context(boundary.leases[0]):
        updated = await reindex_document(
            store=boundary.stores[0],
            artifact_store=boundary.artifacts,
            source_id=source.id,
            knowledge_index=boundary.remotes[0],
        )
        assert (
            updated.metadata["runtime_index_request"]
            != source.metadata["runtime_index_request"]
        )
        await boundary.stores[0].delete(KnowledgeSource, source.id)
        assert not await index_call(
            boundary.remotes[0].query, "project", ["login"], limit=8
        )
        await index_call(boundary.remotes[0].delete_source, source.id)
    assert boundary.index._collection.count() == 0
    async with boundary.coordinators[0].database.session() as session:
        assert (await session.get(RuntimeIndexStateRow, source.id)).state == "deleted"


async def test_lease_loss_during_indexing_cannot_publish_ready_and_new_owner_can_rebuild(
    boundary, monkeypatch
):
    original = boundary.index.upsert_source

    def expired(source, chunks):
        original(source, chunks)
        boundary.clock[0] += LEASE_MS + 1

    monkeypatch.setattr(boundary.index, "upsert_source", expired)
    with pytest.raises(LeaseLost):
        await ingest(boundary)
    source = (await boundary.stores[0].list_entities(KnowledgeSource))[0]
    async with boundary.coordinators[0].database.session() as session:
        assert (await session.get(RuntimeIndexStateRow, source.id)).state == "failed"
    monkeypatch.setattr(boundary.index, "upsert_source", original)
    coordinator = boundary.coordinators[1]
    await coordinator.register_runtime("replacement", "next-version")
    lease = await coordinator.claim_project("project", "replacement")
    replacement = boundary.peer("replacement")
    with execution_context(lease):
        await replacement.refresh()
        assert not await index_call(replacement.query, "project", ["login"], limit=8)
        rebuilt = await reindex_document(
            store=boundary.stores[1],
            artifact_store=boundary.artifacts,
            source_id=source.id,
            knowledge_index=replacement,
        )
        assert (await index_call(replacement.query, "project", ["login"], limit=8))[
            0
        ].source_id == rebuilt.id


async def test_stale_query_chunks_are_filtered_after_a_new_digest_is_published(
    boundary, monkeypatch
):
    source = await ingest(boundary)
    original = boundary.index.query
    entered, proceed = threading.Event(), threading.Event()

    def held(*args, **kwargs):
        matches = original(*args, **kwargs)
        entered.set()
        proceed.wait(5)
        return matches

    monkeypatch.setattr(boundary.index, "query", held)
    pending = None
    try:
        with execution_context(boundary.leases[0]):
            pending = asyncio.create_task(
                index_call(boundary.remotes[0].query, "project", ["login"], limit=8)
            )
        assert await asyncio.to_thread(entered.wait, 3)
        chunks = [
            {
                "id": "new-parser-chunk",
                "text": "The updated parser selected network TLS context.",
                "artifact_id": source.artifact_id,
            }
        ]
        newer = await boundary.stores[0].update(
            KnowledgeSource,
            source.id,
            {
                "status": "indexing",
                "metadata": {
                    **source.metadata,
                    "runtime_index_request": str(uuid4()),
                    "runtime_index_digest": index_digest(chunks),
                },
            },
            expected_revision=source.revision,
        )
        with execution_context(boundary.leases[0]):
            await index_call(boundary.remotes[0].upsert_source, newer, chunks)
            await boundary.stores[0].update(
                KnowledgeSource,
                newer.id,
                {"status": "ready"},
                expected_revision=newer.revision,
            )
        proceed.set()
        assert await asyncio.wait_for(pending, 5) == []
    finally:
        proceed.set()
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)


async def test_large_index_content_uses_encrypted_bulk_refs_and_known_complete_cleanup(
    boundary,
):
    data = "\n".join(
        f"{i:05d} Authentication storage TLS evidence: " + "synthetic detail " * 10
        for i in range(12000)
    ).encode()
    assert 2 * 1024**2 < len(data) < 4 * 1024**2
    source = await ingest(boundary, data=data)
    assert source.status == "ready" and source.document_count > 1000
    payloads = list((boundary.root / "runtime" / "index-payloads").iterdir())
    assert [path.name for path in payloads] == ["key"]


async def test_tools_and_dense_embeddings_use_the_host_model_without_local_workers(
    boundary,
):
    remote = boundary.remotes[0]
    with execution_context(boundary.leases[0]):
        await index_call(
            remote.index_tools,
            {
                "authentication-tool": "Read local login authentication configuration.",
                "network-tool": "List TLS network listeners.",
            },
        )
        ranked = await index_call(
            remote.rank_tools, "login", ["authentication-tool", "network-tool"], limit=2
        )
        assert ranked[0][0] == "authentication-tool"
        vectors = await index_call(remote.embed, ["authentication", "network TLS"])
        assert len(vectors) == 2 and len(vectors[0]) == 4
        assert remote.reranker is None


async def test_relevance_activation_and_scoring_stay_on_the_host(boundary):
    calls = []

    class Reranker:
        ready = False

        @property
        def status(self):
            return RerankerStatus(state="ready" if self.ready else "required")

        def ensure_started(self):
            self.ready = True

        def score(self, pairs):
            calls.append((threading.get_ident(), pairs))
            return [0.75 for _ in pairs]

    boundary.index.reranker = Reranker()
    remote = boundary.remotes[0]
    with execution_context(boundary.leases[0]):
        await remote.refresh()
        assert not remote.reranker.ready
        remote.reranker.ensure_started()
        async with asyncio.timeout(3):
            while not remote.reranker.ready:
                await asyncio.sleep(0.01)
        pairs = [("login", "Authentication evidence.")]
        assert await index_call(remote.reranker.score, pairs) == [0.75]
        assert calls[0][0] != threading.get_ident() and calls[0][1] == pairs
        with pytest.raises(KnowledgeIndexError):
            await index_call(remote.reranker.score, pairs * 129)
        assert len(calls) == 1


async def test_unknown_operations_and_tampered_bulk_content_do_not_index(boundary):
    remote = boundary.remotes[0]
    with execution_context(boundary.leases[0]):
        with pytest.raises(KnowledgeIndexError):
            await remote._rpc("arbitrary-method", {})
        with pytest.raises(KnowledgeIndexError):
            await remote._rpc(
                "bulk",
                {"kind": "engagement", "reference": "a" * 64, "nonce": str(uuid4())},
            )
    assert boundary.index._collection.count() == 0


def _host_reranker_files(monkeypatch, models: Path):
    """Pin tiny stand-in model files already on disk, so nothing is fetched."""

    from nebula.v3 import knowledge_index as index_module
    from nebula.v3 import knowledge_rerank as rerank_module

    payloads = {"onnx/model_quantized.onnx": b"model", "tokenizer.json": b"tokens"}
    files = tuple(
        rerank_module.ModelFile(path, len(data), hashlib.sha256(data).hexdigest())
        for path, data in payloads.items()
    )
    revision = models / rerank_module.RERANKER_MODEL.replace("/", "--")
    revision /= rerank_module.RERANKER_REVISION
    for path, data in payloads.items():
        (revision / path).parent.mkdir(parents=True, exist_ok=True)
        (revision / path).write_bytes(data)
    scored = []

    def loader(model, tokenizer):
        def score(pairs):
            scored.append(list(pairs))
            return [3.0 if "credential" in passage else -9.0 for _, passage in pairs]

        return score

    monkeypatch.setattr(
        rerank_module,
        "CrossEncoderReranker",
        functools.partial(
            rerank_module.CrossEncoderReranker,
            files=files,
            transport=httpx.MockTransport(lambda request: httpx.Response(403)),
            loader=loader,
        ),
    )
    # The host's production factory, with the test embedding model.
    monkeypatch.setattr(
        index_module,
        "ChromaKnowledgeIndex",
        functools.partial(
            ChromaKnowledgeIndex, embedding_function=SecurityEmbeddingFunction()
        ),
    )
    return scored


async def test_supervisor_knowledge_searches_are_reranked_on_the_host(
    cluster, tmp_path, monkeypatch
):
    coordinators, stores, _ = cluster
    root = tmp_path / "host"
    monkeypatch.delenv("NEBULA_V3_KNOWLEDGE_INDEX_DIR", raising=False)
    monkeypatch.delenv("NEBULA_V3_KNOWLEDGE_MODELS_DIR", raising=False)
    monkeypatch.delenv("NEBULA_V3_KNOWLEDGE_RERANKER", raising=False)
    scored = _host_reranker_files(monkeypatch, root / "knowledge-models")

    index = await asyncio.to_thread(create_host_knowledge_index, root)
    assert index.reranker is not None
    # A model already on disk is loaded at host start, not on a turn.
    async with asyncio.timeout(5):
        while not index.reranker.ready:
            await asyncio.sleep(0.01)
    host = SimpleNamespace(
        data_root=root, coordinator=SimpleNamespace(coordination=coordinators[0])
    )
    server = RuntimeRpcServer(secrets.token_bytes(32))
    SharedKnowledge(host, index).register(server, "old")
    client = RuntimeRpcClient(
        "unix:///isolated/shared-index",
        server.secret,
        transport=httpx.ASGITransport(app=server.app),
    )
    remote = RemoteKnowledgeIndex(client, root)
    lease = await coordinators[0].claim_project("project", "old")
    try:
        with execution_context(lease):
            await remote.refresh()
            assert remote.reranker is not None and remote.reranker.ready
            artifacts = ArtifactStore(tmp_path / "artifacts")
            for filename, data in (
                ("access.txt", b"Authentication login requires a valid credential."),
                ("network.txt", b"Network listeners accept TLS on port 8443."),
            ):
                await ingest_document(
                    store=stores[0],
                    artifact_store=artifacts,
                    engagement_id="project",
                    filename=filename,
                    data=data,
                    knowledge_index=remote,
                )
            result = await ChatService(
                stores[0], knowledge_index=remote
            ).harness_knowledge_search(
                "project", "How does login authentication work?", allow_local_only=True
            )
    finally:
        await remote.close()
        await client.close()
        index.close()

    assert scored, "the worker's search never reached the host reranker"
    assert [match.citation.name for match in result.matches][0] == "access.txt"
    assert [match.relevance for match in result.matches] == ["strong", "weak"]


async def test_the_host_reranker_stays_off_when_the_operator_disables_it(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("NEBULA_V3_KNOWLEDGE_INDEX_DIR", raising=False)
    monkeypatch.setenv("NEBULA_V3_KNOWLEDGE_MODELS_DIR", str(tmp_path / "models"))
    monkeypatch.setenv("NEBULA_V3_KNOWLEDGE_RERANKER", "off")
    scored = _host_reranker_files(monkeypatch, tmp_path / "models")

    index = await asyncio.to_thread(create_host_knowledge_index, tmp_path / "host")
    try:
        assert index.reranker.status.state == "disabled"
        index.reranker.ensure_started()
        assert not index.reranker.ready and scored == []
    finally:
        index.close()


@pytest.fixture
async def socket_host(boundary):
    """The project's worker reaching its index host over a real Unix socket.

    Like the host gateway, the listener ends a request at a deadline, but a
    write it accepted still finishes first.
    """

    rpc = RuntimeRpcServer(secrets.token_bytes(32))
    boundary.service.register(rpc, "old")
    writes = []

    async def app(scope, receive, send):
        async with asyncio.timeout(1):
            await rpc.app(scope, receive, send)

    # Unix socket paths are short; pytest's own temporary path may not fit.
    with tempfile.TemporaryDirectory(prefix="nebula-index-") as folder:
        path = folder + "/s"
        server = uvicorn.Server(
            uvicorn.Config(app, uds=path, lifespan="off", log_level="critical")
        )
        task = asyncio.create_task(server.serve())
        while not server.started:
            assert not task.done()
            await asyncio.sleep(0.01)
        client = HostServiceClient("unix://" + path, rpc.secret)
        remote = boundary.remotes[0] = RemoteKnowledgeIndex(client, boundary.root)

        async def stop():
            server.should_exit = True
            await task

        try:
            with execution_context(boundary.leases[0]):
                await remote.refresh()
            yield SimpleNamespace(stop=stop, remote=remote, writes=writes)
        finally:
            await stop()
            await remote.close()
            await client.close()


async def test_index_work_longer_than_one_call_ends_with_its_saved_result(
    boundary, socket_host, monkeypatch
):
    monkeypatch.setattr(remote_module, "CALL_SECONDS", 0.5, raising=False)
    monkeypatch.setattr(
        remote_module, "WRITE_TIMEOUT", httpx.Timeout(0.5, read=None), raising=False
    )
    upsert, delete = boundary.index.upsert_source, boundary.index.delete_source

    def slowly(name, method):
        def run(*args):
            socket_host.writes.append(name)
            time.sleep(1.5)
            method(*args)

        return run

    monkeypatch.setattr(boundary.index, "upsert_source", slowly("upsert", upsert))
    monkeypatch.setattr(boundary.index, "delete_source", slowly("delete", delete))

    source = await ingest(boundary)
    assert source.status == "ready"
    with execution_context(boundary.leases[0]):
        again = await reindex_document(
            store=boundary.stores[0],
            artifact_store=boundary.artifacts,
            source_id=source.id,
            knowledge_index=socket_host.remote,
        )
        assert again.status == "ready"
        found = await index_call(
            socket_host.remote.query, "project", ["login"], limit=8
        )
        assert [item.source_id for item in found] == [source.id]
        await boundary.stores[0].delete(KnowledgeSource, source.id)
        await knowledge_module.remove_from_index(
            boundary.stores[0], socket_host.remote.delete_source, source.id
        )
    # Each write reached the index once.
    assert socket_host.writes == ["upsert", "upsert", "delete"]


async def test_a_long_index_write_that_failed_is_not_reported_ready(
    boundary, socket_host, monkeypatch
):
    def broken(source, chunks):
        time.sleep(1.5)
        raise KnowledgeIndexError("synthetic failure")

    monkeypatch.setattr(boundary.index, "upsert_source", broken)
    with pytest.raises(KnowledgeIndexError):
        await ingest(boundary)
    (source,) = await boundary.stores[0].list_entities(KnowledgeSource)
    assert source.status == "error"


async def test_a_missing_index_host_never_stops_a_turn_or_strands_a_source(
    boundary, socket_host, monkeypatch
):
    monkeypatch.setattr(HostServiceClient, "reconnect_seconds", 0.3)
    source = await ingest(boundary)
    await socket_host.stop()
    chat = ChatService(boundary.stores[0], knowledge_index=socket_host.remote)
    with execution_context(boundary.leases[0]):
        # No lexical copy exists, so the fallback finds nothing, and the turn goes on.
        assert (
            await chat._retrieve(
                "project",
                ["How does authentication login work?"],
                redact=False,
                token_budget=4000,
            )
            == []
        )
        # Preparing the relevance model is optional work too.
        await asyncio.to_thread(socket_host.remote._reranker.ensure_started)
        with pytest.raises(KnowledgeIndexError):
            await index_call(socket_host.remote.delete_source, source.id)
    # The document is saved and is indexed once a host answers again.
    waiting = await ingest(boundary, data=b"A second document.")
    assert waiting.status == "indexing"


@pytest.mark.parametrize("position", ["start", "end"])
async def test_a_question_with_a_long_paste_still_finds_its_document(
    boundary, position
):
    source = await ingest(boundary)
    question = "How does authentication login work?"
    paste = "\n".join(f"worker {i} heartbeat tick" for i in range(300))
    parts = [question, paste] if position == "start" else [paste, question]
    text = "\n".join(parts)
    assert len(text) > 4000
    remote = boundary.remotes[0]
    with execution_context(boundary.leases[0]):
        found = await index_call(remote.query, "project", [text], limit=8)
        await index_call(
            remote.index_tools,
            {"login": "Authentication login credentials", "tls": "Network TLS"},
        )
        ranked = await index_call(remote.rank_tools, text, ["login", "tls"], limit=2)
    assert found[0].source_id == source.id
    assert ranked[0][0] == "login" and len(ranked) == 2


async def test_startup_gives_sources_left_mid_index_their_saved_result(
    cluster, location
):
    (coordinator, _), (store, _), clock = cluster
    clock[0] = int(time.time() * 1000)
    await coordinator.register_runtime("worker", "release")
    lease = await coordinator.claim_project("project", "worker")
    # (stored status, state of the host's row, row is for this request) -> expected
    cases = {
        "finished": ("indexing", "ready", True, "ready"),
        "misreported": ("error", "ready", True, "ready"),
        "interrupted": ("indexing", "indexing", True, "indexing"),
        "failed": ("indexing", "failed", True, "indexing"),
        "superseded": ("indexing", "ready", False, "indexing"),
        "never-sent": ("indexing", None, True, "indexing"),
        "rejected": ("error", "failed", True, "error"),
        "settled": ("ready", "ready", True, "ready"),
    }
    for name, (status, state, same, _) in cases.items():
        request = str(uuid4())
        await store.create(
            KnowledgeSource(
                id=name,
                engagement_id="project",
                name=name,
                source_type="text",
                status=status,
                metadata={
                    "runtime_index_request": request,
                    "runtime_index_digest": "d" * 64,
                },
            )
        )
        if state is None:
            continue
        async with store.database.session() as session:
            session.add(
                RuntimeIndexStateRow(
                    source_id=name,
                    source_kind="engagement",
                    project_id="project",
                    runtime_id="old",
                    fencing_token=1,
                    digest="d" * 64,
                    request_id=request if same else str(uuid4()),
                    state=state,
                    updated_at_ms=clock[0],
                )
            )
            await session.commit()
    # A worker reads through its project-fenced database, as in production.
    database = Database(location, bootstrap=False, execution_runtime_id="worker")
    fenced = NebulaStore(database)
    try:
        with execution_context(lease):
            left = await knowledge_module.settle_interrupted_indexes(
                fenced, KnowledgeSource
            )
            # Exactly those without a saved result are indexed again.
            assert {item.id for item in left} == {
                name for name, case in cases.items() if case[-1] == "indexing"
            }
            assert {
                item.id: item.status
                for item in await fenced.list_entities(KnowledgeSource)
            } == {name: case[-1] for name, case in cases.items()}
    finally:
        await fenced.event_history.close()
        await database.dispose()


async def test_a_long_index_write_leaves_the_project_lane_to_later_work(
    boundary, monkeypatch
):
    index, store = boundary.index, boundary.stores[0]
    started, finish, writes = threading.Event(), threading.Event(), []
    upsert = index.upsert_source

    def slowly(source, chunks):
        writes.append(source.name)
        started.set()
        assert finish.wait(10)
        upsert(source, chunks)

    monkeypatch.setattr(index, "upsert_source", slowly)
    released = []

    async def add(name):
        async def release():
            sources = await store.list_entities(KnowledgeSource)
            released.append({item.name: item.status for item in sources}[name])

        with execution_context(boundary.leases[0]):
            return await ingest_document(
                store=store,
                artifact_store=boundary.artifacts,
                engagement_id="project",
                filename=name,
                data=b"Authentication login requires a valid credential.",
                knowledge_index=boundary.remotes[0],
                on_saved=release,
            )

    try:
        first = asyncio.create_task(add("first.txt"))
        assert await asyncio.to_thread(started.wait, 5)
        # The lane was released before the write, for a source that says so.
        assert released == ["indexing"] and not first.done()
        second = asyncio.create_task(add("second.txt"))
        third = asyncio.create_task(add("third.txt"))
        async with asyncio.timeout(5):
            while len(released) < 3:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        # Waiting documents take no further host call.
        assert writes == ["first.txt"]
        # A worker that stops leaves a waiting document to the next one.
        third.cancel()
        await asyncio.gather(third, return_exceptions=True)
    finally:
        finish.set()
    assert (await first).status == (await second).status == "ready"
    assert {
        item.name: item.status for item in await store.list_entities(KnowledgeSource)
    } == {"first.txt": "ready", "second.txt": "ready", "third.txt": "indexing"}


async def test_a_write_its_host_ended_is_sent_to_the_next_host(boundary, monkeypatch):
    index = boundary.index
    upsert, batches = index._collection.upsert, []

    def embed(**batch):
        batches.append(len(batch["ids"]))
        if len(batches) == 1:
            boundary.service.interrupt()
        upsert(**batch)

    monkeypatch.setattr(index._collection, "upsert", embed)
    adding = asyncio.create_task(
        ingest(boundary, data=b"Authentication login requires care. " * 5_000)
    )
    async with asyncio.timeout(10):
        while await _index_state(boundary) != "interrupted":
            await asyncio.sleep(0.02)
    # One small batch ran on the stopping host, which still answers calls.
    assert len(batches) == 1 and batches[0] <= 32 and not adding.done()
    others = [asyncio.create_task(ingest(boundary)) for _ in range(3)]
    await asyncio.sleep(0.3)
    assert not any(other.done() for other in others)
    # The next host has the same index and has not been told to stop.
    index._stopping.clear()
    source = await asyncio.wait_for(adding, 20)
    assert [(await other).status for other in others] == ["ready"] * 3
    assert source.status == "ready"
    assert sum(batches[1:]) == source.document_count + 3
    assert source.id in await _found(boundary, "authentication")


async def _index_state(boundary):
    async with boundary.stores[0].database.session() as session:
        return await session.scalar(select(RuntimeIndexStateRow.state))


async def _found(boundary, question):
    with execution_context(boundary.leases[0]):
        matches = await index_call(
            boundary.remotes[0].query, "project", [question], limit=8
        )
    return {item.source_id for item in matches}


async def _statuses(boundary):
    return {
        item.name: item.status
        for item in await boundary.stores[0].list_entities(KnowledgeSource)
    }


async def _until(boundary, status, count):
    async with asyncio.timeout(20):
        while list((await _statuses(boundary)).values()).count(status) < count:
            await asyncio.sleep(0.02)


@contextlib.asynccontextmanager
async def _resuming(boundary):
    """The background work of a project worker that has just started."""
    with execution_context(boundary.leases[0]):
        indexes = InterruptedIndexes(
            boundary.stores[0], boundary.artifacts, boundary.remotes[0], KnowledgeSource
        )
        await indexes.start()
    try:
        yield indexes
    finally:
        await indexes.close()


@contextlib.asynccontextmanager
async def _uploading(boundary, monkeypatch, count=4):
    """``count`` uploads at once: one is being written, the others wait for it."""
    index, finish, writes = boundary.index, threading.Event(), []
    upsert = index.upsert_source

    def slowly(source, chunks):
        writes.append(source.name)
        assert finish.wait(20)
        upsert(source, chunks)

    monkeypatch.setattr(index, "upsert_source", slowly)

    async def saved():
        pass

    async def add(number):
        with execution_context(boundary.leases[0]):
            return await ingest_document(
                store=boundary.stores[0],
                artifact_store=boundary.artifacts,
                engagement_id="project",
                filename=f"{number}.txt",
                data=b"Authentication login requires a valid credential.",
                knowledge_index=boundary.remotes[0],
                on_saved=saved,
            )

    tasks = [asyncio.create_task(add(number)) for number in range(count)]
    try:
        await _until(boundary, "indexing", count)
        async with asyncio.timeout(5):
            while not writes:
                await asyncio.sleep(0.01)
        yield SimpleNamespace(tasks=tasks, finish=finish, writes=writes)
    finally:
        finish.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_waiting_documents_are_indexed_after_a_crash_and_after_a_stop(
    boundary, monkeypatch
):
    # A stop: the running write finishes, the three waiting ones never start.
    async with _uploading(boundary, monkeypatch) as uploads:
        for task in uploads.tasks:
            task.cancel()
    assert sorted((await _statuses(boundary)).values()) == ["indexing"] * 3 + ["ready"]
    # A crash leaves the document being written "indexing" as well.
    store = boundary.stores[0]
    (written,) = [
        item
        for item in await store.list_entities(KnowledgeSource)
        if item.status == "ready"
    ]
    await store.update(KnowledgeSource, written.id, {"status": "indexing"})
    async with store.database.session() as session:
        (await session.get(RuntimeIndexStateRow, written.id)).state = "indexing"
        await session.commit()
    async with _resuming(boundary):
        await _until(boundary, "ready", 4)
    assert len(await _found(boundary, "authentication")) == 4


async def test_a_handoff_ends_waiting_uploads_and_an_aborted_one_goes_on(
    boundary, monkeypatch
):
    async with _resuming(boundary) as indexes:
        async with _uploading(boundary, monkeypatch) as uploads:
            running = uploads.tasks.pop(int(uploads.writes[0].removesuffix(".txt")))
            indexes.hand_over()
            async with asyncio.timeout(5):
                answers = await asyncio.gather(*uploads.tasks)
            # Their requests answer honestly and hold the handoff no longer.
            assert [item.status for item in answers] == ["indexing"] * 3
            assert len(uploads.writes) == 1 and not running.done()
            assert len(indexes.pending) == 3 and not indexes.writing
            uploads.finish.set()
            assert (await running).status == "ready"
            await asyncio.sleep(0.1)
            assert len(uploads.writes) == 1
            # The project stays here after all.
            indexes.keep()
            await _until(boundary, "ready", 4)


async def test_a_document_that_ends_core_each_time_is_given_up(boundary, monkeypatch):
    writes = []

    def crash(source, chunks):
        writes.append(source.metadata["runtime_index_resumes"])
        raise KnowledgeIndexUnconfirmed("The host ended")

    async with _uploading(boundary, monkeypatch, 2) as uploads:
        for task in uploads.tasks:
            task.cancel()
    monkeypatch.setattr(boundary.remotes[0], "upsert_source", crash)
    async with _resuming(boundary):
        await _until(boundary, "error", 1)
    assert writes == [1, 2, 3]
    monkeypatch.undo()
    # An operator's reindex starts afresh.
    (source,) = [
        item
        for item in await boundary.stores[0].list_entities(KnowledgeSource)
        if item.status == "error"
    ]
    with execution_context(boundary.leases[0]):
        again = await reindex_document(
            store=boundary.stores[0],
            artifact_store=boundary.artifacts,
            source_id=source.id,
            knowledge_index=boundary.remotes[0],
        )
    assert again.status == "ready" and "runtime_index_resumes" not in again.metadata


async def test_resuming_leaves_changed_sources_alone_and_ends_lost_ones(
    boundary, monkeypatch
):
    store = boundary.stores[0]
    async with _uploading(boundary, monkeypatch) as uploads:
        for task in uploads.tasks:
            task.cancel()
    lost, removed, reindexed = [
        item
        for item in await store.list_entities(KnowledgeSource)
        if item.status == "indexing"
    ]
    # Another write holds the turn while the operator changes two of them.
    with execution_context(boundary.leases[0]):
        async with knowledge_module._turns().turn():
            async with _resuming(boundary) as indexes:
                await store.delete(KnowledgeSource, removed.id)
                await store.update(
                    KnowledgeSource,
                    reindexed.id,
                    {"metadata": {**reindexed.metadata, "runtime_index_request": "x"}},
                )
                artifact = await store.get(Artifact, lost.artifact_id)
                # The four uploads share one file; only this one points nowhere.
                await store.update(
                    KnowledgeSource, lost.id, {"artifact_id": str(uuid4())}
                )
                assert artifact is not None
                knowledge_module._turns()._next()
                async with asyncio.timeout(10):
                    while indexes.pending or indexes.writing:
                        await asyncio.sleep(0.02)
    assert (await _statuses(boundary))[lost.name] == "error"
    kept = await store.get(KnowledgeSource, reindexed.id)
    assert kept.status == "indexing" and kept.revision == reindexed.revision + 1


async def test_a_handoff_keeps_a_waiting_removal(boundary, monkeypatch):
    removed = await ingest(boundary, data=b"Authentication login, an old document.")
    store = boundary.stores[0]

    async def saved():
        pass

    async with _resuming(boundary) as indexes:
        async with _uploading(boundary, monkeypatch, 1) as uploads:
            await store.delete(KnowledgeSource, removed.id)
            with execution_context(boundary.leases[0]):
                removal = asyncio.create_task(
                    knowledge_module.remove_from_index(
                        store,
                        boundary.remotes[0].delete_source,
                        removed.id,
                        on_saved=saved,
                    )
                )
            await asyncio.sleep(0.1)
            assert not removal.done()
            indexes.hand_over()
            uploads.finish.set()
            await removal
    left = boundary.index._collection.get(where={"source_id": removed.id})
    assert not left["ids"]


def _database_away():
    return OperationalError(
        "x", {}, Exception("connection refused"), connection_invalidated=True
    )


async def test_waiting_documents_outlast_a_database_outage(boundary, monkeypatch):
    async with _uploading(boundary, monkeypatch) as uploads:
        for task in uploads.tasks:
            task.cancel()
    monkeypatch.setattr(interrupted_indexes, "DATABASE_RETRY_SECONDS", 0.05)
    store, away, asked = boundary.stores[0], [True], []
    get = store.get

    async def unreachable(*args, **kwargs):
        if away:
            asked.append(1)
            raise _database_away()
        return await get(*args, **kwargs)

    async with _resuming(boundary) as indexes:
        monkeypatch.setattr(store, "get", unreachable)
        async with asyncio.timeout(5):
            while len(asked) < 3:
                await asyncio.sleep(0.01)
        assert len(indexes.pending) == 3
        away.clear()
        await _until(boundary, "ready", 4)


async def test_an_outcome_lost_to_a_database_outage_is_saved_later(
    boundary, monkeypatch
):
    store, lost = boundary.stores[0], []
    update = store.update
    writes = []
    upsert = boundary.index.upsert_source

    def count(source, chunks):
        writes.append(source.id)
        upsert(source, chunks)

    async def once(model, identifier, changes, **kwargs):
        if changes.get("status") == "ready" and not lost:
            lost.append(1)
            raise _database_away()
        return await update(model, identifier, changes, **kwargs)

    monkeypatch.setattr(boundary.index, "upsert_source", count)
    monkeypatch.setattr(store, "update", once)
    async with _resuming(boundary):
        assert (await ingest(boundary)).status == "indexing"
        await _until(boundary, "ready", 1)
    # The index was complete, so nothing wrote it again.
    assert lost and len(writes) == 1


async def test_a_file_that_ends_core_while_it_is_read_is_given_up(
    boundary, monkeypatch
):
    async with _uploading(boundary, monkeypatch, 2) as uploads:
        for task in uploads.tasks:
            task.cancel()
    reads = []

    class CoreEnded(BaseException):
        """No handler of an ordinary failure sees it."""

    def killed(*_args):
        reads.append(1)
        raise CoreEnded

    monkeypatch.setattr(interrupted_indexes, "_saved_document", killed)
    for _ in range(5):
        async with _resuming(boundary) as indexes:
            async with asyncio.timeout(5):
                while indexes.pending or indexes.writing:
                    await asyncio.sleep(0.01)
    assert len(reads) == 3
    assert sorted((await _statuses(boundary)).values()) == ["error", "ready"]


async def test_a_stop_whose_answer_was_lost_uses_no_attempt(boundary, monkeypatch):
    upsert, stops = boundary.index.upsert_source, []

    def stopped(source, chunks):
        if len(stops) < 5:
            stops.append(1)
            raise KnowledgeIndexInterrupted("Core is stopping")
        upsert(source, chunks)

    monkeypatch.setattr(boundary.index, "upsert_source", stopped)
    remote = boundary.remotes[0]
    rpc = remote._rpc

    async def unanswered(action, *args, **kwargs):
        try:
            return await rpc(action, *args, **kwargs)
        except KnowledgeIndexInterrupted as error:
            raise KnowledgeIndexUnconfirmed("The answer was lost") from error

    monkeypatch.setattr(remote, "_rpc", unanswered)
    async with _resuming(boundary):
        assert (await ingest(boundary)).status == "indexing"
        await _until(boundary, "ready", 1)
    assert len(stops) == 5


async def test_a_document_that_breaks_its_parser_ends_and_the_next_one_is_indexed(
    boundary, monkeypatch
):
    # Left as indexing it would hold its project's worker for ever.
    saved = interrupted_indexes._saved_document
    async with _uploading(boundary, monkeypatch, 3) as uploads:
        for task in uploads.tasks:
            task.cancel()
    left = [
        name
        for name, status in (await _statuses(boundary)).items()
        if status != "ready"
    ]
    assert len(left) == 2

    def parse(artifacts, artifact, record):
        if record.name == left[0]:
            raise RecursionError("synthetic parser defect")
        return saved(artifacts, artifact, record)

    monkeypatch.setattr(interrupted_indexes, "_saved_document", parse)
    async with _resuming(boundary):
        await _until(boundary, "ready", 2)
        await _until(boundary, "error", 1)
    assert (await _statuses(boundary))[left[0]] == "error"
