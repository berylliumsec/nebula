"""A read already inside a project worker when it quiesces is a reconnect.

Retirement releases the project's ownership while forwarded reads can still be
running in the worker. Their next SQL transaction is fenced with ``LeaseLost``.
That read is safe to repeat, so it answers the coded 503 the GUI and terminal
client already treat as "reconnecting", never a 500. A saved mutation keeps its
existing outcome: it is never answered as something to send again.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
from keyring.backends.null import Keyring
import pytest
from sqlalchemy import text

from nebula.v3 import execution_kernel
from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.chat import ChatCompletionRequest, ChatService
from nebula.v3.credentials import CredentialStore
from nebula.v3.database import Database
from nebula.v3.database_pool import PoolSettings
from nebula.v3.deployments import DeploymentCoordinator
from nebula.v3.domain import (
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    KnowledgeSource,
)
from nebula.v3.execution_scope import execution_context
from nebula.v3.runtime_platform import RuntimePlatform
from nebula.v3.storage import NebulaStore
from tests.v3.test_chat import FakeProvider, _profile
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

TOKEN = "synthetic-operator"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
READ = "/api/v1/engagements/project"


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def until(predicate, timeout=20):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def assert_reconnect(response: httpx.Response) -> None:
    assert response.status_code == 503, response.text
    assert response.headers.get("retry-after") == "1"
    body = response.json()
    assert body["code"] == "project_runtime_unavailable", body
    assert body["retryable"] is True
    assert body["reason"] == "closing"


@pytest.fixture
async def worker(location, tmp_path, monkeypatch):
    settings = PoolSettings(5, 12, 3, 5)
    control = NebulaStore(Database(location, pool_settings=settings))
    runtime = NebulaStore(
        Database(
            location,
            bootstrap=False,
            execution_runtime_id="worker",
            pool_settings=settings,
        )
    )
    coordinator = DeploymentCoordinator(control.database)
    await control.create(Engagement(id="project", name="Synthetic project"))
    await coordinator.coordination.register_runtime("worker", "fixture")
    lease = await coordinator.coordination.claim_project("project", "worker")
    kernel = create_app(
        runtime,
        artifact_store=ArtifactStore(tmp_path / "artifacts"),
        credential_store=CredentialStore(Keyring()),
        auth_token=TOKEN,
        execution_data_root=tmp_path,
        controller_root=tmp_path / "controllers",
        mission_checkpoint_path=tmp_path / "mission-checkpoints.db",
        enable_executable_missions=False,
    )
    # Hold one real route inside the worker, before its SQL runs.
    hold, entered, release, calls = [False], asyncio.Event(), asyncio.Event(), []
    original_get = runtime.get

    async def held_get(model, entity_id, *args, **kwargs):
        if model is Engagement and hold[0]:
            hold[0] = False
            calls.append(entity_id)
            entered.set()
            await release.wait()
        return await original_get(model, entity_id, *args, **kwargs)

    monkeypatch.setattr(runtime, "get", held_get)
    try:
        yield SimpleNamespace(
            control=control,
            runtime=runtime,
            coordinator=coordinator,
            lease=lease,
            kernel=kernel,
            hold=hold,
            entered=entered,
            release=release,
            calls=calls,
            tmp_path=tmp_path,
        )
    finally:
        release.set()
        for store in (runtime, control):
            await store.event_history.close()
            await store.database.dispose()


async def quiesce_ownership(coordinator, lease) -> None:
    """The SQL a retiring worker commits: hold admission, prove idle, release."""
    assert await coordinator.request_project_retirement(lease) is True
    checkpoint = await coordinator.quiesce_checkpoint(lease, local_blockers=[])
    await coordinator.release_quiesced_project(lease, checkpoint=checkpoint)


def kernel_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://worker"
    )


async def test_kernel_read_fenced_by_quiescence_answers_the_reconnect_503(
    worker, monkeypatch
):
    recorded = []
    original = execution_kernel.record_diagnostic

    def record(level, feature, code, *args, **kwargs):
        recorded.append((level, code))
        return original(level, feature, code, *args, **kwargs)

    monkeypatch.setattr(execution_kernel, "record_diagnostic", record)
    async with kernel_client(worker.kernel) as client:
        assert (await client.get(READ, headers=AUTH)).status_code == 200
        worker.hold[0] = True
        # ProjectExecution.app binds every forwarded read to the worker's grant.
        with execution_context(worker.lease):
            reading = asyncio.create_task(client.get(READ, headers=AUTH))
        await asyncio.wait_for(worker.entered.wait(), 20)
        await quiesce_ownership(worker.coordinator, worker.lease)
        worker.release.set()
        response = await asyncio.wait_for(reading, 30)
    assert_reconnect(response)
    assert ("warning", "runtime.project.read_fenced") in recorded
    assert not [code for _, code in recorded if code.endswith("unhandled_exception")]


async def test_kernel_mutation_fenced_by_quiescence_is_never_offered_for_resending(
    worker,
):
    async with kernel_client(worker.kernel) as client:
        worker.hold[0] = True
        with execution_context(worker.lease):
            patching = asyncio.create_task(
                client.patch(
                    READ, headers=AUTH, json={"changes": {"name": "Must not apply"}}
                )
            )
        await asyncio.wait_for(worker.entered.wait(), 20)
        await quiesce_ownership(worker.coordinator, worker.lease)
        worker.release.set()
        response = await asyncio.wait_for(patching, 30)
    # Unchanged: a mutation is not a retryable read. DurableHttpRunner cannot
    # save this answer under a lost lease and leaves the command to reconcile.
    assert response.status_code == 500, response.text
    assert response.json()["retryable"] is False
    assert "retry-after" not in response.headers
    assert (await worker.control.get(Engagement, "project")).name == "Synthetic project"


async def test_kernel_pure_reads_do_not_wait_for_the_projects_open_write(worker):
    chat = await worker.control.create(
        ChatSession(
            engagement_id="project",
            title="Synthetic",
            provider_profile_id="inert-fixture",
            model="fixture",
        )
    )
    base = f"/api/v1/chat/sessions/{chat.id}"
    reads = [
        f"{base}/messages",
        f"{base}/messages?include_replaced=true&limit=50",
        f"{base}/task-plans",
        f"{base}/state",
        "/api/v1/findings?engagement_id=project",
        "/api/v1/evidence?engagement_id=project",
        "/api/v1/knowledge?engagement_id=project",
    ]
    entered, release = asyncio.Event(), asyncio.Event()

    async def write():
        async with worker.runtime.transaction() as transaction:
            await transaction.update(Engagement, "project", {"description": "open"})
            entered.set()
            await release.wait()

    async with kernel_client(worker.kernel) as client:
        with execution_context(worker.lease):
            # The first poll saves the display watermark on the writer path.
            assert (await client.get(f"{base}/state", headers=AUTH)).status_code == 200
            writing = asyncio.create_task(write())
            try:
                await asyncio.wait_for(entered.wait(), 20)
                async with asyncio.timeout(20):
                    for path in reads:
                        response = await client.get(path, headers=AUTH)
                        assert response.status_code == 200, (path, response.text)
                assert not writing.done()
            finally:
                release.set()
                await asyncio.wait_for(writing, 20)


async def test_butler_tool_setup_reads_while_a_writer_holds_the_project(worker):
    platform = RuntimePlatform(
        store=worker.runtime,
        artifact_store=ArtifactStore(worker.tmp_path / "butler-artifacts"),
        data_root=worker.tmp_path / "butler-runtime",
    )
    chat = ChatService(worker.runtime, tool_platform=platform)
    session = await worker.control.create(
        ChatSession(
            engagement_id="project",
            title="Synthetic Butler thread",
            provider_profile_id="inert-fixture",
            model="fixture",
        )
    )
    await worker.control.create(
        KnowledgeSource(
            engagement_id="project", name="Fixture notes", source_type="text/plain"
        )
    )
    await worker.runtime.database.initialize()
    async with worker.control.database.session() as writer:
        if writer.bind.dialect.name == "sqlite":
            await writer.execute(text("BEGIN IMMEDIATE"))
        else:
            await writer.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_schema()), "
                    "hashtext('nebula:execution-runtime:v1:worker'))"
                )
            )
        with execution_context(worker.lease):
            async with asyncio.timeout(3):
                assert (await chat._project_scope("project")).engagement_id == "project"
                assert await chat._mcp_catalog("project", (), force_on_demand=True) == ()
                assert not await chat._web_search_selected("project")
                assert await chat._has_ready_knowledge("project")
                components = await platform.chat_components(
                    engagement_id="project",
                    turn_id="synthetic-butler-turn",
                    provider=None,
                    model="fixture",
                    allow_empty=True,
                    settings_assistant=True,
                )
                eligible = await chat._eligible_provider_specs(
                    components.specs, components.scope, session.engagement_id
                )
                assert "nebula.capabilities.search" in eligible
                seed = await chat._provider_manifest_seed(session, components.specs)
                assert seed.revision == 0 and seed.session_id == session.id
        assert components.scope.engagement_id == "project"
        assert "nebula.capabilities.search" in components.specs


async def test_turn_persistence_reads_finish_while_writer_is_busy(
    worker, monkeypatch
):
    profile = await worker.control.create(_profile(local=True))
    provider = FakeProvider(profile.id, local=True)
    chat = ChatService(worker.runtime, provider_factory=lambda _: provider)
    session = await worker.control.create(
        ChatSession(
            engagement_id="project",
            title="Synthetic",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    persist = chat._persist_turn_inputs

    async def defer_persistence(prepared):
        pass

    with execution_context(worker.lease), monkeypatch.context() as setup:
        setup.setattr(chat, "_persist_turn_inputs", defer_persistence)
        prepared = await chat.prepare_async(
            ChatCompletionRequest(
                provider_id=profile.id,
                engagement_id=session.engagement_id,
                session_id=session.id,
                messages=[{"role": "user", "content": "Save this once"}],
                include_knowledge=False,
                stream=True,
            )
        )
    assert prepared.turn is not None

    reached_commit, allow_commit = asyncio.Event(), asyncio.Event()
    transaction = worker.runtime.transaction

    @asynccontextmanager
    async def observe_transaction(**kwargs):
        reached_commit.set()
        await allow_commit.wait()
        async with transaction(**kwargs) as writer:
            yield writer

    monkeypatch.setattr(worker.runtime, "transaction", observe_transaction)
    with execution_context(worker.lease):
        task = None
        try:
            async with worker.control.database.session() as writer:
                if writer.bind.dialect.name == "sqlite":
                    await writer.execute(text("BEGIN IMMEDIATE"))
                else:
                    await writer.execute(
                        text(
                            "SELECT pg_advisory_xact_lock(hashtext(current_schema()), "
                            "hashtext('nebula:execution-runtime:v1:worker'))"
                        )
                    )
                task = asyncio.create_task(persist(prepared))
                await asyncio.wait_for(reached_commit.wait(), 3)
                assert not await worker.control.list_session_entities(
                    ChatTurn, session.id
                )
        finally:
            allow_commit.set()
            if task is not None:
                await asyncio.wait_for(task, 10)

    saved = await worker.control.get(ChatTurn, prepared.turn.id)
    assert saved.status == ChatTurnStatus.QUEUED
    assert prepared.inputs_persisted
    messages = await ChatService(worker.control).session_messages(session.id)
    assert [(message.sequence, message.content) for message in messages] == [
        (1, "Save this once")
    ]
    await chat.shutdown()


async def test_kernel_reads_skip_the_writer_key_and_writing_reads_retry_with_it(worker):
    chat = await worker.control.create(
        ChatSession(
            engagement_id="project",
            title="Synthetic",
            provider_profile_id="inert-fixture",
            model="fixture",
        )
    )
    base = f"/api/v1/chat/sessions/{chat.id}"
    entered, release = asyncio.Event(), asyncio.Event()

    async def writing_read() -> dict:
        # A GET that also writes, as some reads do: it must still write.
        await worker.runtime.update(Engagement, "project", {"description": "seen"})
        return {"ok": True}

    worker.kernel.add_api_route("/api/v1/test-writing-read", writing_read)

    async def write():
        async with worker.runtime.transaction() as transaction:
            await transaction.update(Engagement, "project", {"description": "open"})
            entered.set()
            await release.wait()

    async with kernel_client(worker.kernel) as client:
        with execution_context(worker.lease):
            writing = asyncio.create_task(write())
            try:
                await asyncio.wait_for(entered.wait(), 20)
                # Routes that never opted into read_only() themselves.
                async with asyncio.timeout(20):
                    for path in (
                        f"{base}/subagents",
                        f"{base}/pending-turn?view=status",
                    ):
                        response = await client.get(path, headers=AUTH)
                        assert response.status_code == 200, (path, response.text)
                assert not writing.done()
            finally:
                release.set()
                await asyncio.wait_for(writing, 20)
            response = await client.get("/api/v1/test-writing-read", headers=AUTH)
    assert response.status_code == 200, response.text
    assert (await worker.control.get(Engagement, "project")).description == "seen"
    retried = [
        item
        for item in worker.runtime.database.performance.snapshot()["operations"]
        if item["operation"] == "http.read_only.writer_retry"
    ]
    assert retried and retried[0]["count"] == 1


@asynccontextmanager
async def holding_the_writer_key(worker):
    """Hold this runtime's writer key from another connection, as a busy
    project write does, so anything that queues for it times out."""
    async with worker.control.database.session() as writer:
        if writer.bind.dialect.name == "sqlite":
            await writer.execute(text("BEGIN IMMEDIATE"))
        else:
            await writer.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_schema()), "
                    "hashtext('nebula:execution-runtime:v1:worker'))"
                )
            )
        yield


async def test_chat_start_read_helpers_do_not_queue_for_the_writer_key(worker):
    from nebula.v3.browser_companion_tools import attached_session
    from nebula.v3.chat import unarchive_chat_session
    from nebula.v3.chat_agent_messages import (
        AgentMessageService,
        resolve_agent_messaging_choice,
    )
    from nebula.v3.chat_decisions import decisions_for
    from nebula.v3.privacy import validate_engagement_provider_privacy
    from nebula.v3.project_hold_gate import active_holds
    from nebula.v3.work import WorkService
    from nebula.v3.working_notes import read_working_notes

    platform = RuntimePlatform(
        store=worker.runtime,
        artifact_store=ArtifactStore(worker.tmp_path / "start-artifacts"),
        data_root=worker.tmp_path / "start-runtime",
    )
    session = await worker.control.create(
        ChatSession(
            engagement_id="project",
            title="Synthetic",
            provider_profile_id="inert-fixture",
            model="fixture",
        )
    )
    project = await worker.control.get(Engagement, "project")
    store = worker.runtime
    await store.database.initialize()
    await platform.workspace_for("project")
    async with holding_the_writer_key(worker):
        with execution_context(worker.lease):
            async with asyncio.timeout(3):
                assert await decisions_for(store, session.id, "project") == []
                assert await active_holds(store, "project") == []
                assert await WorkService(store).enabled("project") in {True, False}
                await validate_engagement_provider_privacy(store, project, None)
                assert (await platform.workspace_for("project")).is_dir()
                assert await ChatService(store)._session_messages(session) == []
                assert await AgentMessageService(store).pending(session.id) == []
                assert await resolve_agent_messaging_choice(
                    store, "project", None, None
                ) in {True, False}
                assert await attached_session(store, "project", session.id) is None
                assert await read_working_notes(store, session.id) is None
                # Not archived: a read, and nothing to write.
                await unarchive_chat_session(store, session.id)
    # An archived chat the operator writes to still returns to the list: the
    # read skips the key and the revision-checked update takes it.
    await worker.control.update(
        ChatSession, session.id, {"metadata": {"archived_at": "2026-01-01T00:00:00Z"}}
    )
    with execution_context(worker.lease):
        await unarchive_chat_session(store, session.id)
    assert (
        "archived_at"
        not in (await worker.control.get(ChatSession, session.id)).metadata
    )


async def test_chat_start_preparation_reads_while_a_writer_holds_the_project(
    worker, monkeypatch
):
    profile = await worker.control.create(_profile(local=True))
    provider = FakeProvider(profile.id, local=True)
    chat = ChatService(worker.runtime, provider_factory=lambda _: provider)
    session = await worker.control.create(
        ChatSession(
            engagement_id="project",
            title="Synthetic",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )

    async def defer_persistence(prepared):
        pass

    # The turn-input write is the one part of preparation that needs the key.
    monkeypatch.setattr(chat, "_persist_turn_inputs", defer_persistence)
    await worker.runtime.database.initialize()
    async with holding_the_writer_key(worker):
        with execution_context(worker.lease):
            async with asyncio.timeout(3):
                prepared = await chat.prepare_async(
                    ChatCompletionRequest(
                        provider_id=profile.id,
                        engagement_id=session.engagement_id,
                        session_id=session.id,
                        messages=[{"role": "user", "content": "Start this"}],
                        include_knowledge=False,
                        stream=True,
                    )
                )
    assert prepared.turn is not None
    await chat.shutdown()


async def test_running_turn_reads_do_not_queue_for_the_writer_key(worker):
    from keyring.backends.null import Keyring as NullKeyring

    from nebula.v3.butler_resources import OpenRouterCreditObserver

    profile = await worker.control.create(_profile(local=True))
    chat = ChatService(worker.runtime)
    session = await worker.control.create(
        ChatSession(
            engagement_id="project",
            title="Synthetic",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    turn = await worker.control.create(
        ChatTurn(
            session_id=session.id,
            engagement_id="project",
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.COMPLETE,
        )
    )
    store = worker.runtime
    credits = OpenRouterCreditObserver(store, CredentialStore(NullKeyring()))
    await store.database.initialize()
    retries = [0]
    record = store.database.performance.record

    def count(operation, *args, **kwargs):
        retries[0] += operation == "db.read_only.writer_retry"
        return record(operation, *args, **kwargs)

    store.database.performance.record = count
    async with holding_the_writer_key(worker):
        with execution_context(worker.lease):
            async with asyncio.timeout(3):
                assert (await chat._read_session(session.id)).id == session.id
                assert await chat.subagents.for_session(session.id) == []
                await chat.subagents._close_questions(session.id)
                assert await chat.plans.for_turn(turn.id) is None
                assert await chat.plans.pending_directive(turn, session) is None
                assert await credits._scheduled_refresh(profile.id) is None
                # No goal: the turn read decides there is nothing to clear.
                await chat._clear_goal_provider_retry(turn.id)
                plan, reason = await store.database.read_only_or_write(
                    lambda: chat._precompaction_plan(
                        session.id, profile.id, "model-a", None
                    )
                )
                assert plan is None and reason == "no_messages"
    # The precompaction plan read only: it never fell back to the writer key.
    assert retries[0] == 0
    await chat.shutdown()


async def test_execution_claim_reads_do_not_queue_for_the_writer_key(worker):
    from types import SimpleNamespace

    from nebula.v3.chat import ChatHistoryConflict
    from nebula.v3.domain import utc_now

    profile = await worker.control.create(_profile(local=True))
    chat = ChatService(worker.runtime)
    session = await worker.control.create(
        ChatSession(
            engagement_id="project",
            title="Synthetic",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    owned = await worker.control.create(
        ChatTurn(
            session_id=session.id,
            engagement_id="project",
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.ROUTING,
            execution_owner_id=chat.worker_id,
            execution_claim_id="this-claim",
            execution_claimed_at=utc_now(),
        )
    )
    other = await worker.control.create(
        ChatTurn(
            session_id=session.id,
            engagement_id="project",
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.ROUTING,
            execution_owner_id="another-worker",
            execution_claim_id="their-claim",
            execution_claimed_at=utc_now(),
        )
    )
    await worker.runtime.database.initialize()
    async with holding_the_writer_key(worker):
        with execution_context(worker.lease):
            async with asyncio.timeout(3):
                mine = SimpleNamespace(turn=owned, execution_claim_id="this-claim")
                assert (await chat._assert_execution_owner(mine)).id == owned.id
                stale = SimpleNamespace(turn=other, execution_claim_id="this-claim")
                with pytest.raises(ChatHistoryConflict, match="ownership changed"):
                    await chat._assert_execution_owner(stale)
                # Another worker's claim is refused, and releasing a claim
                # this worker no longer holds changes nothing, by reads alone.
                taken = SimpleNamespace(turn=other, execution_claim_id=None)
                with pytest.raises(ChatHistoryConflict, match="already owned"):
                    await chat._claim_execution_once(taken)
                gone = SimpleNamespace(
                    turn=other,
                    execution_claim_id="this-claim",
                    execution_claim_released=False,
                )
                await chat._release_execution(gone)
                assert gone.execution_claim_released is False
    await chat.shutdown()
