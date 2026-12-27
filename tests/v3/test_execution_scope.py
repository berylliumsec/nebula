"""Real connection isolation of existing ORM and raw ledger write paths."""

import asyncio
import time
from datetime import timedelta

import pytest
from fastapi import FastAPI
from sqlalchemy import (
    String,
    bindparam,
    column,
    delete,
    func,
    insert,
    literal,
    select,
    text,
    union_all,
    update,
    values,
)
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import aliased, with_loader_criteria

from nebula.v3.api_crud import _register_crud_routes
from nebula.v3.api_validation import ApiEntityValidator
from nebula.v3.relations import ResourceRelationService
from nebula.v3.database import (
    Database,
    EntityRow,
    ResourceRelationRow,
    ProjectOwnershipRow,
    ProviderTurnQueueRow,
    RunEventRow,
    SearchDocumentRow,
)
from nebula.v3.database_pool import PoolSettings
from nebula.v3.deployments import DeploymentCoordinator
from nebula.v3.domain import (
    ChatGoal,
    ChatGoalStatus,
    ChatMessage,
    ChatSession,
    ChatSubagent,
    ChatSubagentMessage,
    ChatSubagentMessageDirection,
    ChatSubagentMessageStatus,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    Evidence,
    Finding,
    Observation,
    Report,
    HarnessKind,
    HarnessProfile,
    HarnessSession,
    HarnessTurn,
    HarnessTurnOrigin,
    HarnessTurnStatus,
    ProviderProfile,
    RiskClass,
    ToolCall,
    ToolCallOrigin,
    ToolCallStatus,
    utc_now,
)
from nebula.v3.chat_goals import ChatGoalService, GoalConversationCreate
from nebula.v3.control_assistant_work import chats_titled
from nebula.v3.chat_queue import ChatQueueService
from nebula.v3.execution_scope import ExecutionSQLScope, execution_context
from nebula.v3.provider_scheduler import ProviderScheduler
from nebula.v3.runtime_coordination import (
    CoordinationConflict,
    LeaseLost,
    RuntimeCoordination,
)
from nebula.v3.storage import ConflictError, NebulaStore, NotFoundError
from nebula.v3.chat import ChatService
from nebula.v3.credentials import CredentialStore
from nebula.v3.harnesses import HarnessRuntimeService
from nebula.v3.temporary_chat import temporary_chat_router
from tests.v3.async_test_support import AsyncTestClient
from tests.v3.test_runtime_coordination import location as location
from unittest.mock import Mock

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def execution(location):
    control = NebulaStore(Database(location, pool_settings=PoolSettings(5, 12, 2, 5)))
    runtime = None
    try:
        for project in ("mine", "other"):
            await control.create(Engagement(id=project, name=project))
            await control.create(
                ChatTurn(
                    id=f"turn-{project}",
                    engagement_id=project,
                    session_id=f"chat-{project}",
                    model="inert",
                    provider_profile_id="provider",
                )
            )
        await control.create(
            ProviderProfile(
                id="provider", name="Inert provider", provider_type="openrouter"
            )
        )
        coordinator = RuntimeCoordination(control.database)
        await coordinator.register_runtime("execution", "fixture")
        lease = await coordinator.claim_project("mine", "execution")
        runtime = NebulaStore(
            Database(
                location,
                bootstrap=False,
                execution_runtime_id="execution",
                pool_settings=PoolSettings(5, 12, 2, 5),
            )
        )
        yield control, runtime, coordinator, lease
    finally:
        if runtime:
            await runtime.event_history.close()
            await runtime.database.dispose()
        await control.event_history.close()
        await control.database.dispose()


async def test_subagent_message_batch_and_wait_bypass_writer_lock(execution):
    control, runtime, _, lease = execution
    if runtime.database.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL uses the runtime advisory lock")

    for child_id in ("child-one", "child-two"):
        await control.create(
            ChatSubagent(
                id=child_id,
                engagement_id="mine",
                parent_session_id="chat-mine",
                parent_turn_id="turn-mine",
                child_session_id=f"chat-{child_id}",
                name=child_id,
                task="Synthetic child",
            )
        )
    incoming = ChatSubagentMessageDirection.TO_PARENT
    outgoing = ChatSubagentMessageDirection.TO_CHILD
    delivered = ChatSubagentMessageStatus.DELIVERED
    for msg_id, project, child_id, direction, awaiting in (
        ("closed", "mine", "child-one", incoming, False),
        ("open", "mine", "child-two", incoming, True),
        ("outgoing", "mine", "child-two", outgoing, False),
        ("other-project", "other", "child-two", incoming, True),
    ):
        await control.create(
            ChatSubagentMessage(
                id=msg_id,
                engagement_id=project,
                subagent_id=child_id,
                parent_session_id="chat-mine",
                direction=direction,
                status=delivered,
                expects_reply=awaiting,
                awaiting_reply=awaiting,
                content="Synthetic message",
            )
        )

    subagents = ChatService(runtime).subagents
    await runtime.database.initialize()
    with execution_context(lease):
        async with control.database.session() as writer:
            await writer.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_schema()), "
                    "hashtext('nebula:execution-runtime:v1:execution'))"
                )
            )
            async with asyncio.timeout(3):
                assert not await subagents.wait_satisfied(["child-one"], "all")
                assert await subagents.wait_satisfied(["child-one", "child-two"], "all")
                messages = await subagents.messages_for(
                    ["child-one", "child-two"], incoming, delivered
                )
                assert [item.id for item in messages] == ["closed", "open"]


async def test_existing_read_helpers_only_see_owned_projects(execution):
    _, runtime, _, _ = execution
    assert [item.id for item in await runtime.list_entities(Engagement)] == ["mine"]
    assert [item.id for item in await runtime.list_entities(ChatTurn)] == ["turn-mine"]
    with pytest.raises(NotFoundError):
        await runtime.get(ChatTurn, "turn-other")
    assert (await runtime.get(ProviderProfile, "provider")).name == "Inert provider"


async def test_work_stage_parent_read_keeps_project_scope(execution):
    from nebula.v3.execution_scope import ReadOnlyExecutionWrite, read_work_stage_parent

    control, runtime, _, lease = execution
    await control.create(Engagement(id="unrelated", name="Unrelated project"))
    with execution_context(lease):
        with runtime.database.read_only(), read_work_stage_parent("other"):
            assert (await runtime.get(Engagement, "other")).id == "other"
            with pytest.raises(NotFoundError):
                await runtime.get(Engagement, "unrelated")
            with pytest.raises(NotFoundError):
                await runtime.get(ChatTurn, "turn-other")
            with pytest.raises(ReadOnlyExecutionWrite):
                await runtime.update(Engagement, "mine", {"name": "Unexpected write"})

        with pytest.raises(NotFoundError):
            await runtime.get(Engagement, "other")


async def test_execution_worker_can_start_chat_under_lease_and_retirement_hold(
    execution,
):
    control, runtime, coordinator, lease = execution
    retirement = DeploymentCoordinator(control.database)
    service = ChatGoalService(runtime)
    body = GoalConversationCreate(
        engagement_id="mine",
        provider_id="provider",
        model="inert",
        objective="Create a project goal chat",
        completion_criteria=["The chat and draft goal are saved."],
    )
    with execution_context(lease):
        created = await service.create_conversation(body)

    assert (await control.get(ChatSession, created.session.id)).engagement_id == "mine"
    assert (
        await control.get(ChatGoal, created.goal.id)
    ).session_id == created.session.id
    assert await retirement.request_project_retirement(lease) is False

    await control.create(Engagement(id="retiring", name="Retiring"))
    retiring_lease = await coordinator.claim_project("retiring", "execution")
    assert await retirement.request_project_retirement(retiring_lease) is True
    retiring_body = body.model_copy(update={"engagement_id": "retiring"})
    with execution_context(retiring_lease):
        with pytest.raises(ConflictError, match="worker is closing"):
            await service.create_conversation(retiring_body)

    with pytest.raises(ConflictError, match="worker is closing"):
        await control.create(
            ChatSession(
                id="host-chat-during-retirement",
                engagement_id="retiring",
                title="Rejected during retirement",
                model="inert",
                provider_profile_id="provider",
            )
        )
    assert await control.find_entities(ChatSession, {}, engagement_id="retiring") == []


async def test_column_only_reads_and_raw_connections_are_scoped(execution):
    _, runtime, _, _ = execution
    async with runtime.database.session() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(EntityRow)
                .where(EntityRow.kind == "chat_turns")
            )
            == 1
        )
    async with runtime.database.connection() as connection:
        assert list(
            await connection.scalars(
                select(EntityRow.id).where(EntityRow.kind == "chat_turns")
            )
        ) == ["turn-mine"]


async def test_butler_chat_title_lookup_runs_scoped_on_execution_worker(execution):
    control, runtime, _, lease = execution
    for project in ("mine", "other"):
        await control.create(
            ChatSession(
                id=f"named-{project}",
                engagement_id=project,
                title="Alpha parser — build 7",
                provider_profile_id="provider",
                model="inert",
            )
        )
    with execution_context(lease):
        found = await chats_titled(
            runtime, "mine", ["beta", "alpha"], offset=0, limit=31
        )
        foreign = await chats_titled(runtime, "other", ["alpha"], offset=0, limit=31)
    assert [item.id for item in found] == ["named-mine"]
    assert foreign == []


async def test_filtered_count_retains_mapped_project_scope(execution):
    control, runtime, _, _ = execution
    assert await control.count_entities(ChatTurn, {"model": "inert"}) == 2
    assert await runtime.count_entities(ChatTurn, {"model": "inert"}) == 1
    assert (
        await runtime.count_entities(
            ChatTurn, {"model": "inert"}, engagement_id="other"
        )
        == 0
    )


@pytest.mark.parametrize("activity", ["idle", "provider", "harness", "recovery"])
async def test_chat_deletion_retains_execution_scope_and_activity_guards(
    execution, activity
):
    control, runtime, _, lease = execution
    for project in ("mine", "other"):
        await control.create(
            ChatSession(
                id=f"chat-{project}",
                engagement_id=project,
                title="Synthetic conversation",
                model="inert",
                provider_profile_id="provider",
                metadata={"side_chat": True},
            )
        )
    turn = await control.get(ChatTurn, "turn-mine")
    if activity == "provider":
        turn.status = ChatTurnStatus.ROUTING
    elif activity == "recovery":
        turn.status = ChatTurnStatus.INTERRUPTED
        turn.request_snapshot["recovery"] = {"required": True}
    else:
        turn.status = ChatTurnStatus.COMPLETE
    await control.update(
        ChatTurn,
        turn.id,
        {"status": turn.status, "request_snapshot": turn.request_snapshot},
    )
    if activity == "harness":
        await control.create(
            HarnessTurn(
                id="active-harness",
                engagement_id="mine",
                harness_session_id="vendor",
                origin=HarnessTurnOrigin.CHAT,
                chat_session_id="chat-mine",
                chat_turn_id=turn.id,
                prompt="Inert fixture",
                status=HarnessTurnStatus.RUNNING,
            )
        )
    with execution_context(lease):
        with pytest.raises(NotFoundError):
            await runtime.delete_chat_session("chat-other")
        if activity == "idle":
            await runtime.validate_chat_session_delete("chat-mine")
            await runtime.delete_chat_session("chat-mine")
            with pytest.raises(NotFoundError):
                await control.get(ChatSession, "chat-mine")
            with pytest.raises(NotFoundError):
                await control.get(ChatTurn, turn.id)
        else:
            message = (
                "harness turn is active"
                if activity == "harness"
                else "response is active"
            )
            for operation in (
                runtime.validate_chat_session_delete,
                runtime.delete_chat_session,
            ):
                with pytest.raises(ConflictError, match=message):
                    await operation("chat-mine")
            assert (await control.get(ChatSession, "chat-mine")).id == "chat-mine"
            assert (await control.get(ChatTurn, turn.id)).status == turn.status
    assert (await control.get(ChatSession, "chat-other")).id == "chat-other"
    assert (await control.get(ChatTurn, "turn-other")).id == "turn-other"


async def test_side_chat_discard_route_on_execution_worker_preserves_parent(execution):
    control, runtime, _, lease = execution
    await control.create(
        ChatSession(
            id="parent",
            engagement_id="mine",
            title="Parent",
            model="inert",
            provider_profile_id="provider",
        )
    )
    await control.create(
        ChatMessage(
            id="parent-message",
            engagement_id="mine",
            session_id="parent",
            sequence=1,
            role="user",
            content="Keep this history",
        )
    )
    side = await ChatService(control).fork_session(
        "parent", through_message_id="parent-message", side_chat=True
    )
    app = FastAPI()
    app.include_router(
        temporary_chat_router(runtime, lambda: ChatService(runtime), Mock())
    )
    client = AsyncTestClient(app)
    with execution_context(lease):
        response = await client.delete(f"/chat/temporary-sessions/{side.id}")
        assert response.status_code == 204, response.text
        assert (
            await client.delete(f"/chat/temporary-sessions/{side.id}")
        ).status_code == 204
        assert (await client.get("/chat/sessions/parent/side-chats")).json() == []
    with pytest.raises(NotFoundError):
        await control.get(ChatSession, side.id)
    assert (await control.get(ChatSession, "parent")).id == "parent"
    assert (
        await control.get(ChatMessage, "parent-message")
    ).content == "Keep this history"


@pytest.mark.parametrize("backend", ["provider", "harness"])
async def test_ask_nebula_open_route_on_execution_worker_copies_history(
    execution, tmp_path, backend
):
    # Ask Nebula is a chat-start request, so its execution worker runs the
    # real route with the real chat and harness services under the lease.
    control, runtime, _, lease = execution
    harness = backend == "harness"
    if harness:
        await control.create(
            HarnessProfile(
                id="harness",
                name="Inert Codex fixture",
                kind=HarnessKind.CODEX_APP_SERVER,
                executable="/bin/true",
                default_model="inert",
                privacy={"local_only": True, "permits_sensitive_data": True},
            )
        )
        await control.create(
            HarnessSession(
                id="parent-runtime",
                engagement_id="mine",
                harness_profile_id="harness",
                model="inert",
            )
        )
    await control.create(
        ChatSession(
            id="parent",
            engagement_id="mine",
            title="Parent",
            model="inert",
            backend=backend,
            provider_profile_id=None if harness else "provider",
            harness_profile_id="harness" if harness else None,
            harness_session_id="parent-runtime" if harness else None,
        )
    )
    await control.create(
        ChatMessage(
            id="parent-message",
            engagement_id="mine",
            session_id="parent",
            sequence=1,
            role="user",
            content="Keep this history",
        )
    )
    harness_runtime = HarnessRuntimeService(
        runtime,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: None,
    )
    app = FastAPI()
    app.include_router(
        temporary_chat_router(runtime, lambda: ChatService(runtime), harness_runtime)
    )
    client = AsyncTestClient(app)
    try:
        with execution_context(lease):
            response = await client.post(
                "/chat/temporary-sessions",
                json={"engagement_id": "mine", "session_id": "parent"},
            )
            assert response.status_code == 201, response.text
            popup = response.json()
            assert (
                await client.delete(f"/chat/temporary-sessions/{popup['id']}")
            ).status_code == 204
    finally:
        await harness_runtime.shutdown()
    assert popup["parent_session_id"] == "parent"
    assert popup["forked_from_message_id"] == "parent-message"
    assert popup["metadata"]["harness_context_handoff_pending"] is harness
    assert (popup["harness_session_id"] is not None) is harness
    with pytest.raises(NotFoundError):
        await control.get(ChatSession, popup["id"])
    if harness:
        assert popup["harness_session_id"] != "parent-runtime"
        with pytest.raises(NotFoundError):
            await control.get(HarnessSession, popup["harness_session_id"])
        assert (await control.get(HarnessSession, "parent-runtime")).id
    assert [
        message.content
        for message in await control.find_entities(
            ChatMessage, {"session_id": "parent"}, engagement_id="mine"
        )
    ] == ["Keep this history"]


async def test_first_raw_statement_loads_current_transaction_authority(execution):
    _, runtime, _, _ = execution
    await runtime.database.initialize()
    async with runtime.database.connection() as connection:
        assert list(
            await connection.scalars(
                select(EntityRow.id).where(EntityRow.kind == "chat_turns")
            )
        ) == ["turn-mine"]


async def test_task_context_narrows_an_existing_transaction(execution):
    _, runtime, coordinator, lease = execution
    await coordinator.claim_project("other", "execution")
    async with runtime.database.session() as session:
        assert (
            len(
                list(
                    await session.scalars(
                        select(EntityRow.id).where(EntityRow.kind == "chat_turns")
                    )
                )
            )
            == 2
        )
        with execution_context(lease):
            assert list(
                await session.scalars(
                    select(EntityRow.id).where(EntityRow.kind == "chat_turns")
                )
            ) == ["turn-mine"]
            changed = await session.execute(
                update(EntityRow)
                .where(EntityRow.id == "turn-other")
                .values(revision=77)
            )
            assert changed.rowcount == 0


async def test_select_criteria_reuse_requires_the_same_project_scope(
    execution, monkeypatch
):
    from nebula.v3 import execution_scope

    _, runtime, coordinator, mine = execution
    other = await coordinator.claim_project("other", "execution")
    build_criteria = Mock(wraps=execution_scope.with_loader_criteria)
    monkeypatch.setattr(execution_scope, "with_loader_criteria", build_criteria)
    turns = aliased(EntityRow)
    statement = select(turns.id).where(turns.kind == "chat_turns")

    async with runtime.database.session() as session:
        assert set(await session.scalars(statement)) == {"turn-mine", "turn-other"}
        with execution_context(mine):
            assert list(await session.scalars(statement)) == ["turn-mine"]
            constructed = build_criteria.call_count
            assert constructed > 0
            assert list(await session.scalars(statement)) == ["turn-mine"]
            assert build_criteria.call_count == constructed
        with execution_context(other):
            assert list(await session.scalars(statement)) == ["turn-other"]
        assert set(await session.scalars(statement)) == {"turn-mine", "turn-other"}

    with runtime.database.read_only(), execution_context(mine):
        async with runtime.database.session() as session:
            assert list(await session.scalars(statement)) == ["turn-mine"]
    constructed = build_criteria.call_count
    with execution_context(mine):
        async with runtime.database.session() as session:
            assert list(await session.scalars(statement)) == ["turn-mine"]
    assert build_criteria.call_count == constructed


def _read_shapes():
    turns, entity = aliased(EntityRow), EntityRow
    named = select(turns.id).where(turns.kind == "chat_turns")
    listed = named.cte("listed")
    derived = named.subquery()
    return {
        "entity": select(entity).where(entity.id == "a"),
        "alias": named,
        "locked": select(entity.id).with_for_update(of=entity),
        "locked_alias": select(entity.id)
        .join(turns, turns.id == entity.id)
        .with_for_update(of=turns, skip_locked=True),
        "count": select(func.count()).select_from(entity),
        "owner": select(RunEventRow).order_by(RunEventRow.sequence),
        "join": select(entity.id).join(
            SearchDocumentRow, SearchDocumentRow.id == entity.id
        ),
        "alias_join": select(entity.id).join(turns, turns.id == entity.id),
        "where_only": select(literal(1)).where(turns.id == "a"),
        "exists": select(entity.id).where(
            select(RunEventRow.run_id).where(RunEventRow.run_id == entity.id).exists()
        ),
        "scalar": select(select(func.max(turns.revision)).scalar_subquery()),
        "in": select(SearchDocumentRow.id).where(SearchDocumentRow.id.in_(named)),
        "cte": select(listed.c.id),
        "derived": select(derived.c.id),
        "derived_alias": select(aliased(entity, select(entity).subquery())),
        "union": select(union_all(named, select(entity.id)).subquery().c.id),
        "unscoped": select(ProjectOwnershipRow.project_id),
    }


@pytest.mark.parametrize("parent", [None, "parent"])
@pytest.mark.parametrize("shape", list(_read_shapes()))
def test_read_carries_only_its_tables_criteria_and_the_same_sql(shape, parent):
    from nebula.v3.execution_scope import ExecutionSQLScope

    scope = ExecutionSQLScope("execution")
    statement = _read_shapes()[shape]
    criteria = scope._read_criteria(("mine",), parent)
    trimmed = scope._scoped_read(statement, ("mine",), parent)
    every = statement.options(*(option for option, _ in criteria.values()))

    assert len(trimmed._with_options) <= 2 < len(criteria)
    for dialect in (postgresql.dialect(), sqlite.dialect()):
        expected, actual = (
            query.compile(dialect=dialect) for query in (every, trimmed)
        )
        assert str(actual) == str(expected)
        assert actual.params == expected.params


@pytest.mark.parametrize(
    "kind",
    ["table", "text", "driver", "compound", "mixed", "unmapped", "alias", "subquery"],
)
async def test_unscoped_query_forms_fail_closed(execution, kind):
    _, runtime, _, _ = execution
    with pytest.raises(CoordinationConflict):
        async with runtime.database.connection() as connection:
            if kind == "table":
                await connection.execute(select(EntityRow.__table__))
            elif kind == "text":
                await connection.execute(text("SELECT * FROM entities"))
            elif kind == "mixed":
                await connection.execute(
                    select(EntityRow.id, SearchDocumentRow.__table__.c.id)
                )
            elif kind == "unmapped":
                from nebula.v3.application_model.persistence import graphs

                await connection.execute(select(graphs))
            elif kind == "compound":
                await connection.execute(
                    union_all(select(EntityRow.id), select(EntityRow.id))
                )
            elif kind == "alias":
                await connection.execute(select(EntityRow.__table__.alias()))
            elif kind == "subquery":
                await connection.execute(select(select(EntityRow.__table__).subquery()))
            else:
                await connection.exec_driver_sql("SELECT * FROM entities")


def _opaque_read_shapes():
    owner = ProjectOwnershipRow
    nested = select(EntityRow.id).scalar_subquery()
    row = values(column("x", String), name="v").data([(nested,)])
    write = insert(owner).values([{"project_id": nested}]).cte("w")
    return {
        "values": select(row.c.x),
        "prefix": select(owner.project_id).prefix_with(nested),
        "suffix": select(owner.project_id).suffix_with(nested),
        "option": select(owner.project_id).options(
            with_loader_criteria(owner, owner.project_id.in_(select(EntityRow.id)))
        ),
        "added_cte": select(owner.project_id).add_cte(write),
        "replaced_columns": select(select(EntityRow.id).subquery().c.id)
        .join(owner, literal(True))
        .with_only_columns(owner.project_id),
    }


@pytest.mark.parametrize("shape", list(_opaque_read_shapes()))
def test_read_with_uncertain_tables_keeps_every_criteria(shape):
    from nebula.v3.execution_scope import ExecutionSQLScope

    scope = ExecutionSQLScope("execution")
    statement = _opaque_read_shapes()[shape]
    criteria = scope._read_criteria(("mine",))
    scoped = scope._scoped_read(statement, ("mine",))
    added = len(scoped._with_options) - len(statement._with_options)
    assert added == len(criteria)


@pytest.mark.parametrize("kind", ["multi", "from_select", "upsert"])
async def test_unreviewed_insert_shapes_fail_closed(execution, kind):
    control, runtime, _, _ = execution
    turn = await control.get(ChatTurn, "turn-mine")
    values = dict(
        id="unscoped",
        kind="chat_turns",
        engagement_id="other",
        revision=1,
        payload=turn.model_copy(
            update={"id": "unscoped", "engagement_id": "other"}
        ).model_dump(mode="json"),
        created_at=turn.created_at,
        updated_at=turn.updated_at,
    )
    if kind == "multi":
        statement = insert(EntityRow).values([values])
    elif kind == "from_select":
        statement = insert(EntityRow).from_select(["id"], select(literal("unscoped")))
    else:
        factory = (
            pg_insert
            if runtime.database.engine.dialect.name == "postgresql"
            else sqlite_insert
        )
        statement = (
            factory(EntityRow)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["id"], set_={"engagement_id": "other"}
            )
        )
    with pytest.raises(CoordinationConflict):
        async with runtime.database.connection() as connection:
            await connection.execute(statement)
    with pytest.raises(NotFoundError):
        await control.get(ChatTurn, "unscoped")


@pytest.mark.parametrize("kind", ["column", "payload", "ordered"])
async def test_updates_cannot_reparent_owned_records(execution, kind):
    control, runtime, _, _ = execution
    turn = await control.get(ChatTurn, "turn-mine")
    values = (
        {"engagement_id": "other"}
        if kind in {"column", "ordered"}
        else {
            "payload": turn.model_copy(update={"engagement_id": "other"}).model_dump(
                mode="json"
            )
        }
    )
    with pytest.raises(CoordinationConflict):
        async with runtime.database.connection() as connection:
            statement = update(EntityRow).where(EntityRow.id == turn.id)
            statement = (
                statement.ordered_values((EntityRow.engagement_id, "other"))
                if kind == "ordered"
                else statement.values(**values)
            )
            await connection.execute(statement)
            await connection.commit()
    assert (await control.get(ChatTurn, turn.id)).engagement_id == "mine"


async def test_first_raw_write_still_checks_expiry_at_commit(execution, monkeypatch):
    control, runtime, _, _ = execution
    clock = [int(time.time() * 1000)]
    monkeypatch.setattr(
        ExecutionSQLScope, "_clock_sql", staticmethod(lambda _: str(clock[0]))
    )
    with pytest.raises(LeaseLost):
        async with runtime.database.connection() as connection:
            await connection.execute(
                update(EntityRow).where(EntityRow.id == "turn-mine").values(revision=77)
            )
            clock[0] += 60_000
            await connection.commit()
    async with control.database.session() as session:
        assert (
            await session.scalar(
                select(EntityRow.revision).where(EntityRow.id == "turn-mine")
            )
            == 1
        )


async def test_existing_entity_updates_keep_project_fencing(execution):
    control, runtime, _, lease = execution
    with execution_context(lease):
        await runtime.update(
            Engagement, "mine", {"name": "Changed"}, expected_revision=1
        )
    assert (await control.get(Engagement, "mine")).name == "Changed"
    with pytest.raises(NotFoundError):
        await runtime.update(
            Engagement, "other", {"name": "wrong"}, expected_revision=1
        )
    assert (await control.get(Engagement, "other")).name == "other"


async def _ownership(control, project_id):
    async with control.database.session() as session:
        row = await session.get(ProjectOwnershipRow, project_id)
        return (
            row.runtime_id,
            row.fencing_token,
            row.command_sequence,
            row.admission_requested,
            row.retirement_requested,
        )


def _owned_chat(identity, **changes):
    return ChatSession(
        id=identity,
        engagement_id="mine",
        title="Synthetic conversation",
        model="inert",
        provider_profile_id="provider",
        **changes,
    )


async def _idle_for_retirement(control):
    await control.update(ChatTurn, "turn-mine", {"status": ChatTurnStatus.COMPLETE})


async def test_execution_worker_starts_and_reopens_owned_chats_without_host_writes(
    execution,
):
    # A fresh project's first chat is written by its own execution worker.
    # The retirement guard must not mutate the host-owned ownership row.
    control, runtime, _, lease = execution
    archived = await control.create(
        _owned_chat("archived-mine", metadata={"archived_at": "2026-11-13T00:00:00Z"})
    )
    before = await _ownership(control, "mine")
    with execution_context(lease):
        await runtime.create(_owned_chat("first-chat"))
        await runtime.update(
            ChatSession,
            archived.id,
            {"metadata": {}},
            expected_revision=archived.revision,
        )
    assert (await control.get(ChatSession, "first-chat")).engagement_id == "mine"
    assert "archived_at" not in (await control.get(ChatSession, archived.id)).metadata
    assert await _ownership(control, "mine") == before


async def test_execution_worker_chat_starts_honor_project_retirement_hold(execution):
    control, runtime, _, lease = execution
    await _idle_for_retirement(control)
    archived = await control.create(
        _owned_chat("archived-mine", metadata={"archived_at": "2026-11-13T00:00:00Z"})
    )
    assert await DeploymentCoordinator(control.database).request_project_retirement(
        lease
    )
    held = await _ownership(control, "mine")
    assert held[-1] is True
    with execution_context(lease):
        with pytest.raises(ConflictError, match="worker is closing"):
            await runtime.create(_owned_chat("chat-during-retirement"))
        with pytest.raises(ConflictError, match="worker is closing"):
            await runtime.update(
                ChatSession,
                archived.id,
                {"metadata": {}},
                expected_revision=archived.revision,
            )
    with pytest.raises(NotFoundError):
        await control.get(ChatSession, "chat-during-retirement")
    assert (await control.get(ChatSession, archived.id)).metadata["archived_at"]
    assert await _ownership(control, "mine") == held


async def test_retirement_waits_for_an_uncommitted_execution_chat_start(execution):
    control, runtime, _, lease = execution
    await _idle_for_retirement(control)
    deployments = DeploymentCoordinator(control.database)
    with execution_context(lease):
        async with runtime.transaction() as transaction:
            await transaction.add(_owned_chat("racing-chat"))
            retirement = asyncio.create_task(
                deployments.request_project_retirement(lease)
            )
            await asyncio.sleep(0.5)
            assert not retirement.done()
    # The retirement observes the committed open chat and keeps the worker.
    assert await retirement is False
    assert (await control.get(ChatSession, "racing-chat")).engagement_id == "mine"
    assert (await _ownership(control, "mine"))[-1] is False


async def test_existing_raw_event_writer_is_fenced(execution):
    control, runtime, _, lease = execution
    with execution_context(lease):
        event = await runtime.append_event("turn-mine", "fixture", {"ok": True})
    assert event.sequence == 1
    assert len(await control.replay_events("turn-mine")) == 1
    with pytest.raises(LeaseLost):
        await runtime.append_event("turn-other", "wrong", {})
    assert await control.replay_events("turn-other") == []


async def test_terminal_recovery_reads_open_heads_and_keeps_project_scope(
    execution,
):
    control, runtime, _, lease = execution
    for project in ("mine", "other"):
        await control.append_operation_event(
            f"live-{project}", "container_terminal", project, "started", {}
        )
        await control.append_operation_event(
            f"done-{project}", "container_terminal", project, "started", {}
        )
        await control.append_operation_event(
            f"done-{project}",
            "container_terminal",
            project,
            "container_terminal.terminal",
            {},
        )
    with execution_context(lease):
        pending = await runtime.open_container_terminal_events()
    assert [(item.operation_id, item.engagement_id) for item in pending] == [
        ("live-mine", "mine")
    ]


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("one_turn", [False, True])
async def test_worker_settles_only_its_projects_ended_admissions(
    execution, scoped, one_turn
):
    """An execution worker closes admissions of turns that ended while waiting.

    Its recovery pass used to be refused by the execution scope on every run,
    leaving ended turns queued: they held queue positions and blocked project
    retirement and Core shutdown.
    """

    control, runtime, _, lease = execution
    await control.create(
        ChatTurn(
            id="turn-mine-waiting",
            engagement_id="mine",
            session_id="chat-mine",
            model="inert",
            provider_profile_id="provider",
        )
    )
    async with control.database.session() as session:
        for turn in ("turn-mine", "turn-other", "turn-mine-waiting"):
            await session.execute(
                insert(ProviderTurnQueueRow).values(
                    turn_id=turn, lane="direct", state="queued"
                )
            )
    for turn in ("turn-mine", "turn-other"):
        current = await control.get(ChatTurn, turn)
        await control.update(
            ChatTurn,
            turn,
            {"status": ChatTurnStatus.CANCELLED},
            expected_revision=current.revision,
        )
    retirement = DeploymentCoordinator(control.database)
    async with control.database.session() as session:
        assert "Provider turn turn-mine is admitted or queued" in (
            await retirement._shutdown_blockers(session, "mine")
        )
    scheduler = ProviderScheduler(runtime, worker_id="execution")

    async def settle(turn_id):
        if not scoped:
            return await scheduler.settle(turn_id)
        with execution_context(lease):
            return await scheduler.settle(turn_id)

    assert await settle("turn-other") == []
    assert await settle("turn-mine" if one_turn else None) == ["turn-mine"]
    assert await settle(None) == []
    async with control.database.session() as session:
        states = dict(
            (
                await session.execute(
                    select(ProviderTurnQueueRow.turn_id, ProviderTurnQueueRow.state)
                )
            ).all()
        )
        blockers = await retirement._shutdown_blockers(session, "mine")
    assert states == {
        "turn-mine": "cancelled",
        "turn-other": "queued",
        "turn-mine-waiting": "queued",
    }
    assert "Provider turn turn-mine is admitted or queued" not in blockers
    assert "Provider turn turn-mine-waiting is admitted or queued" in blockers


async def test_idle_goal_observation_bypasses_writer_lock(execution):
    from nebula.v3.idle_goal_reconcile import LeakedGoalClaims

    control, runtime, _, lease = execution
    if runtime.database.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL uses the runtime advisory lock")
    await control.create(
        ChatSession(
            id="chat-mine",
            engagement_id="mine",
            title="Idle goal",
            provider_profile_id="provider",
            model="inert",
        )
    )
    goal = await control.create(
        ChatGoal(
            engagement_id="mine",
            session_id="chat-mine",
            status=ChatGoalStatus.RUNNING,
            objective="Finish the synthetic task",
            completion_criteria=["Task done"],
        )
    )
    turn = await control.get(ChatTurn, "turn-mine")
    await control.update(
        ChatTurn,
        turn.id,
        {"status": ChatTurnStatus.FAILED, "goal_id": goal.id},
        expected_revision=turn.revision,
    )
    chat = ChatService(runtime)
    claims = LeakedGoalClaims(runtime)
    await runtime.database.initialize()
    with execution_context(lease):
        async with control.database.session() as writer:
            await writer.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_schema()), "
                    "hashtext('nebula:execution-runtime:v1:execution'))"
                )
            )
            async with asyncio.timeout(3):
                assert await claims.release() == []
                assert await chat.reconcile_idle_running_goals() == []
        assert await chat.reconcile_idle_running_goals() == [goal.id]

    saved = await control.get(ChatGoal, goal.id)
    assert saved.status == ChatGoalStatus.PAUSED
    assert "ended failed" in saved.blocked_reason


async def test_pending_turn_read_bypasses_writer_lock(execution):
    control, runtime, _, lease = execution
    if runtime.database.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL uses the runtime advisory lock")

    await control.create(
        ChatSession(
            id="chat-mine",
            engagement_id="mine",
            title="Pending turn",
            provider_profile_id="provider",
            model="inert",
        )
    )
    await control.update(
        ChatTurn, "turn-mine", {"status": ChatTurnStatus.WAITING_APPROVAL}
    )
    service = ChatService(runtime)
    await runtime.database.initialize()
    with execution_context(lease):
        async with control.database.session() as writer:
            await writer.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_schema()), "
                    "hashtext('nebula:execution-runtime:v1:execution'))"
                )
            )
            async with asyncio.timeout(3):
                pending = await service.pending_turn("chat-mine")
                assert pending is not None
                assert pending.id == "turn-mine"
                assert pending.status is ChatTurnStatus.WAITING_APPROVAL


async def test_chat_recovery_reads_bypass_writer_lock(execution):
    control, runtime, _, lease = execution
    if runtime.database.engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL uses the runtime advisory lock")

    await control.update(ChatTurn, "turn-mine", {"status": ChatTurnStatus.COMPLETE})
    live_turn = await control.create(
        ChatTurn(
            engagement_id="mine",
            session_id="chat-mine",
            provider_profile_id="provider",
            model="inert",
            status=ChatTurnStatus.WAITING_APPROVAL,
        )
    )
    old = utc_now() - timedelta(hours=7)
    for call_id, turn_id, status in (
        ("running-callback", "turn-mine", ToolCallStatus.RUNNING),
        ("live-approval", live_turn.id, ToolCallStatus.APPROVED),
    ):
        await control.create(
            ToolCall(
                id=call_id,
                created_at=old,
                updated_at=old,
                engagement_id="mine",
                run_id=turn_id,
                chat_session_id="chat-mine",
                chat_turn_id=turn_id,
                origin=ToolCallOrigin.CHAT,
                tool_name="synthetic-tool",
                risk_class=RiskClass.NETWORK_ACTION,
                status=status,
            )
        )

    chat = ChatService(runtime)
    await runtime.database.initialize()
    with execution_context(lease):
        async with control.database.session() as writer:
            await writer.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext(current_schema()), "
                    "hashtext('nebula:execution-runtime:v1:execution'))"
                )
            )
            async with asyncio.timeout(3):
                await chat._reconcile_settled_callback_tool_calls()
                assert await chat.reconcile_stale_approved_tool_calls() == []
                assert await chat._stopped_turn_candidates() == []
                assert await chat._callback_wait_candidates() == []
                assert await chat._goal_time_wait_candidates() == []
        assert "turn-mine" in chat._settled_callback_scans
        await control.update(
            ChatTurn, live_turn.id, {"status": ChatTurnStatus.COMPLETE}
        )
        assert await chat.reconcile_stale_approved_tool_calls() == ["live-approval"]

    saved = await control.get(ToolCall, "live-approval")
    assert saved.status == ToolCallStatus.CANCELLED
    assert saved.metadata["settled_without_start"]["effect"] == "unknown"


async def test_interrupted_worker_statements_keep_their_own_exception(execution):
    """Cancelling or timing out a worker query mid-statement stays what it was.

    SQLAlchemy invalidates a connection whose statement a cancellation
    interrupts. The scope's rollback listener read its info anyway and raised
    PendingRollbackError in place of the cancellation or timeout.
    """

    _, runtime, _, lease = execution
    if runtime.database.engine.dialect.name != "postgresql":
        pytest.skip("SQLite cannot hold a statement open to interrupt it")
    started = asyncio.Event()

    async def wait_in_sql():
        with execution_context(lease):
            async with runtime.database.session() as session:
                started.set()
                await session.execute(text("SELECT pg_sleep(30)"))

    task = asyncio.create_task(wait_in_sql())
    await started.wait()
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            async with runtime.database.session() as session:
                await session.execute(text("SELECT pg_sleep(30)"))
    # The pool reconnects and the next transaction is scoped again.
    assert [item.id for item in await runtime.list_entities(Engagement)] == ["mine"]


async def test_chat_follow_ups_stop_cleanly_while_their_poll_waits(execution):
    """Core shutdown cancels the follow-up poll even while it waits on SQL.

    The cancellation surfaced as PendingRollbackError, so the worker recorded
    its cleanup as failed, kept the project and refused every later shutdown.
    """

    control, runtime, _, _ = execution
    if runtime.database.engine.dialect.name != "postgresql":
        pytest.skip("SQLite cannot hold a statement open to interrupt it")
    service = ChatQueueService(runtime, None, None)
    async with control.database.engine.connect() as blocker:
        await blocker.execute(text("LOCK TABLE entities IN ACCESS EXCLUSIVE MODE"))
        service.task = asyncio.create_task(service.run())
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            waiting = await blocker.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE NOT granted "
                    "AND relation = 'entities'::regclass"
                )
            )
            if waiting:
                break
            await asyncio.sleep(0.1)
        assert waiting, "the follow-up poll never reached its read"
        await service.shutdown()
        assert service.task.cancelled()
        await blocker.rollback()
    assert [item.id for item in await runtime.list_entities(Engagement)] == ["mine"]


async def test_insert_cannot_escape_to_another_project(execution):
    control, runtime, _, _ = execution
    with pytest.raises(LeaseLost):
        await runtime.create(
            ChatTurn(
                id="wrong",
                engagement_id="other",
                session_id="chat-other",
                model="inert",
                provider_profile_id="provider",
            )
        )
    with pytest.raises(NotFoundError):
        await control.get(ChatTurn, "wrong")


async def test_stale_task_token_is_not_replaced_by_current_ownership(execution):
    control, runtime, _, lease = execution
    async with control.database.session() as session:
        await session.execute(
            update(ProjectOwnershipRow)
            .where(ProjectOwnershipRow.project_id == "mine")
            .values(fencing_token=2)
        )
    with pytest.raises(LeaseLost):
        with execution_context(lease):
            await runtime.update(
                Engagement, "mine", {"name": "stale"}, expected_revision=1
            )
    assert (await control.get(Engagement, "mine")).name == "mine"


async def test_expired_worker_cannot_write_anything(execution):
    control, runtime, _, _ = execution
    async with control.database.session() as session:
        await session.execute(
            update(ProjectOwnershipRow)
            .where(ProjectOwnershipRow.project_id == "mine")
            .values(lease_expires_at_ms=0)
        )
    with pytest.raises((LeaseLost, NotFoundError)):
        await runtime.update(
            Engagement, "mine", {"name": "expired"}, expected_revision=1
        )
    assert (await control.get(Engagement, "mine")).name == "mine"


def test_execution_worker_cannot_bootstrap_schema(tmp_path):
    with pytest.raises(ValueError, match="without migrating"):
        Database(tmp_path / "forbidden.db", execution_runtime_id="worker")


async def _legacy_records(control, project):
    relations = ResourceRelationService(control)
    first = await relations.create_legacy_entity(
        Evidence(
            id=f"evidence-{project}",
            engagement_id=project,
            evidence_type="screenshot",
            title="First evidence",
        )
    )
    second = await relations.create_legacy_entity(
        Evidence(
            id=f"evidence-2-{project}",
            engagement_id=project,
            evidence_type="screenshot",
            title="Second evidence",
        )
    )
    third = await relations.create_legacy_entity(
        Evidence(
            id=f"evidence-3-{project}",
            engagement_id=project,
            evidence_type="screenshot",
            title="Third evidence",
        )
    )
    finding = await relations.create_legacy_entity(
        Finding(
            id=f"finding-{project}",
            engagement_id=project,
            title="Finding",
            evidence_ids=[first.id],
        )
    )
    other_finding = await relations.create_legacy_entity(
        Finding(
            id=f"finding-2-{project}",
            engagement_id=project,
            title="Second finding",
            evidence_ids=[third.id],
        )
    )
    note = await relations.create_legacy_entity(
        Observation(
            id=f"note-{project}",
            engagement_id=project,
            observation_type="note",
            title="Note",
            evidence_ids=[first.id],
        )
    )
    report = await relations.create_legacy_entity(
        Report(
            id=f"report-{project}",
            engagement_id=project,
            title="Report",
            finding_ids=[finding.id, other_finding.id],
        )
    )
    return {
        "observations": note,
        "evidence": second,
        "findings": finding,
        "reports": report,
    }


def _legacy_crud_app(runtime, resource, model):
    app = FastAPI()
    _register_crud_routes(
        app,
        runtime,
        ResourceRelationService(runtime),
        lambda: None,
        ApiEntityValidator(runtime),
        resource,
        model,
        listing_capacity=lambda: None,
        actor_id=lambda: "operator",
    )
    return app


# The link edits add and remove relation rows in the same flush; removing or
# adding two at once makes the ORM use one executemany DELETE or INSERT.
_LEGACY_EDITS = {
    "observations": (
        Observation,
        {"body": "Edited on the worker"},
        {"evidence_ids": ["evidence-2-mine", "evidence-3-mine"]},
    ),
    "evidence": (
        Evidence,
        {"description": "Edited on the worker"},
        {"finding_id": "finding-mine"},
    ),
    "findings": (
        Finding,
        {"description": "Edited on the worker"},
        {"evidence_ids": ["evidence-2-mine"]},
    ),
    "reports": (
        Report,
        {"executive_summary": "Edited on the worker"},
        {"finding_ids": [], "observation_ids": ["note-mine"]},
    ),
}


@pytest.mark.parametrize("resource", sorted(_LEGACY_EDITS))
async def test_legacy_relation_patch_on_execution_worker_edits_owned_records(
    execution, resource
):
    """PATCH of a note, evidence item, finding or report on a project worker.

    The relation service flushes an ORM unit-of-work UPDATE whose primary key
    travels in the execution parameters, plus edge INSERTs and DELETEs.
    """
    control, runtime, _, lease = execution
    owned = await _legacy_records(control, "mine")
    foreign = await _legacy_records(control, "other")
    model, text_change, link_change = _LEGACY_EDITS[resource]
    entity = owned[resource]
    async with AsyncTestClient(_legacy_crud_app(runtime, resource, model)) as client:
        with execution_context(lease):
            edited = await client.patch(
                f"/api/v1/{resource}/{entity.id}",
                json={"changes": text_change, "expected_revision": 1},
            )
            assert edited.status_code == 200, edited.text
            assert edited.json()["revision"] == 2
            linked = await client.patch(
                f"/api/v1/{resource}/{entity.id}",
                json={"changes": link_change, "expected_revision": 2},
            )
            assert linked.status_code == 200, linked.text
            with pytest.raises(NotFoundError):
                await client.patch(
                    f"/api/v1/{resource}/{foreign[resource].id}",
                    json={"changes": text_change, "expected_revision": 1},
                )
    saved = await control.get(model, entity.id)
    assert saved.revision == 3
    assert saved.engagement_id == "mine"
    for field, value in {**text_change, **link_change}.items():
        assert getattr(saved, field) == value
    untouched = await control.get(model, foreign[resource].id)
    assert untouched.revision == 1
    assert untouched.engagement_id == "other"
    async with control.database.session() as session:
        projects = set(
            await session.scalars(
                select(ResourceRelationRow.project_id).where(
                    (ResourceRelationRow.source_id == entity.id)
                    | (ResourceRelationRow.target_id == entity.id)
                )
            )
        )
    assert projects <= {"mine"}


async def test_orm_flush_cannot_reparent_owned_records(execution):
    """The ownership check still runs for unit-of-work UPDATEs, one per row."""
    control, runtime, _, lease = execution
    turn = await control.get(ChatTurn, "turn-mine")
    await control.create(turn.model_copy(update={"id": "turn-mine-2"}))
    with pytest.raises(LeaseLost):
        with execution_context(lease):
            async with runtime.database.session() as session:
                rows = list(
                    await session.scalars(
                        select(EntityRow)
                        .where(EntityRow.id.in_(["turn-mine", "turn-mine-2"]))
                        .order_by(EntityRow.id)
                    )
                )
                assert len(rows) == 2
                rows[0].payload = {**rows[0].payload, "model": "edited"}
                rows[0].revision = 2
                rows[1].payload = {**rows[1].payload, "engagement_id": "other"}
                rows[1].revision = 2
                await session.flush()
    for turn_id in ("turn-mine", "turn-mine-2"):
        saved = await control.get(ChatTurn, turn_id)
        assert (saved.engagement_id, saved.revision, saved.model) == (
            "mine",
            1,
            "inert",
        )


async def test_orm_flush_updates_several_owned_rows(execution):
    control, runtime, _, lease = execution
    turn = await control.get(ChatTurn, "turn-mine")
    await control.create(turn.model_copy(update={"id": "turn-mine-2"}))
    with execution_context(lease):
        async with runtime.database.session() as session:
            rows = list(
                await session.scalars(
                    select(EntityRow).where(
                        EntityRow.id.in_(["turn-mine", "turn-mine-2"])
                    )
                )
            )
            for row in rows:
                row.payload = {**row.payload, "model": "edited", "revision": 2}
                row.revision = 2
            await session.flush()
    for turn_id in ("turn-mine", "turn-mine-2"):
        assert (await control.get(ChatTurn, turn_id)).model == "edited"


@pytest.mark.parametrize("kind", ["update", "delete"])
async def test_executemany_writes_stay_in_owned_projects(execution, kind):
    """Each parameter set of a batched UPDATE or DELETE keeps the project scope."""
    control, runtime, _, lease = execution
    target = EntityRow.id == bindparam("target")
    if kind == "update":
        statement = update(EntityRow).where(target).values(revision=bindparam("rev"))
        batches = [
            {"target": "turn-mine", "rev": 9},
            {"target": "turn-other", "rev": 9},
        ]
    else:
        statement = delete(EntityRow).where(target)
        batches = [{"target": "turn-mine"}, {"target": "turn-other"}]
    with execution_context(lease):
        async with runtime.database.connection() as connection:
            await connection.execute(statement, batches)
            await connection.commit()
    async with control.database.session() as session:
        revisions = dict(
            (
                await session.execute(
                    select(EntityRow.id, EntityRow.revision).where(
                        EntityRow.id.in_(["turn-mine", "turn-other"])
                    )
                )
            ).all()
        )
    assert revisions == (
        {"turn-mine": 9, "turn-other": 1} if kind == "update" else {"turn-other": 1}
    )


@pytest.mark.parametrize("kind", ["column", "payload"])
async def test_updates_resolve_bound_owner_values(execution, kind):
    """A bound SET value is read from the execution parameters, not dropped."""
    control, runtime, _, lease = execution
    turn = await control.get(ChatTurn, "turn-mine")
    statement = update(EntityRow).where(EntityRow.id == bindparam("target"))
    if kind == "column":
        statement = statement.values(engagement_id=bindparam("owner"))
        moved = {"owner": "other"}
        kept = {"owner": "mine"}
    else:
        statement = statement.values(payload=bindparam("document"))
        moved = {
            "document": turn.model_copy(update={"engagement_id": "other"}).model_dump(
                mode="json"
            )
        }
        kept = {
            "document": turn.model_copy(update={"model": "edited"}).model_dump(
                mode="json"
            )
        }
    with execution_context(lease):
        with pytest.raises(LeaseLost):
            async with runtime.database.connection() as connection:
                await connection.execute(statement, {"target": turn.id, **moved})
                await connection.commit()
        async with runtime.database.connection() as connection:
            result = await connection.execute(statement, {"target": turn.id, **kept})
            assert result.rowcount == 1
            await connection.commit()
    saved = await control.get(ChatTurn, turn.id)
    assert saved.engagement_id == "mine"


async def test_update_whose_rows_cannot_be_determined_fails_closed(execution):
    control, runtime, _, lease = execution
    with execution_context(lease):
        with pytest.raises(CoordinationConflict):
            async with runtime.database.connection() as connection:
                await connection.execute(
                    update(EntityRow)
                    .where(EntityRow.id == bindparam("target"))
                    .values(engagement_id="mine"),
                    {"unrelated": "turn-mine"},
                )
    assert (await control.get(ChatTurn, "turn-mine")).revision == 1


@pytest.mark.parametrize("kind", ["entity", "project"])
async def test_insert_resolves_bound_owner_values(execution, kind):
    """A bound owner in VALUES cannot hide the project it really writes."""
    control, runtime, _, lease = execution
    turn = await control.get(ChatTurn, "turn-other")
    if kind == "entity":
        statement = insert(EntityRow).values(
            id="escaped",
            kind="chat_turns",
            engagement_id=bindparam("owner"),
            revision=1,
            payload=bindparam("document"),
            created_at=turn.created_at,
            updated_at=turn.updated_at,
        )
        parameters = {
            "owner": "other",
            "document": turn.model_copy(update={"id": "escaped"}).model_dump(
                mode="json"
            ),
        }
    else:
        statement = insert(SearchDocumentRow).values(
            id="escaped",
            project_id=bindparam("owner"),
            resource_kind="chat_turns",
            resource_id="escaped",
            revision=1,
            label="Escaped",
            updated_at=turn.updated_at,
        )
        parameters = {"owner": "other"}
    with execution_context(lease):
        with pytest.raises(LeaseLost):
            async with runtime.database.connection() as connection:
                await connection.execute(statement, parameters)
                await connection.commit()
    async with control.database.session() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(EntityRow)
                .where(EntityRow.id == "escaped")
            )
            + await session.scalar(
                select(func.count())
                .select_from(SearchDocumentRow)
                .where(SearchDocumentRow.id == "escaped")
            )
            == 0
        )


async def test_tracked_request_is_marked_written_only_by_its_committed_writes(
    execution,
):
    """A re-runnable request's write record turns true with its first commit.

    Recovery runs such a request again only while the record still says it
    saved nothing, so the mark must commit atomically with the write and
    never with a read, a rolled-back write or a write after the route ended.
    """
    from nebula.v3.database import RuntimeCommandWriteRow
    from nebula.v3.execution_scope import tracking_command_writes

    control, runtime, coordinator, lease = execution
    receipt = await coordinator.submit(
        project_id="mine",
        actor_id="operator",
        idempotency_key="tracked-request",
        name="http.invoke/v1",
        payload={},
    )
    claimed = await coordinator.claim_next(lease, lane="work")
    assert claimed is not None and claimed.receipt.command_id == receipt.command_id
    command_id = receipt.command_id
    assert await coordinator.track_command_writes(lease, command_id)

    async def wrote():
        async with control.database.session() as session:
            row = await session.get(RuntimeCommandWriteRow, command_id)
            return row.wrote

    assert await wrote() is False
    with execution_context(lease), tracking_command_writes(command_id, "mine"):
        await runtime.get(ChatTurn, "turn-mine")
        with pytest.raises(RuntimeError):
            async with runtime.transaction() as transaction:
                await transaction.add(
                    ChatSession(
                        id="rolled-back",
                        engagement_id="mine",
                        title="x",
                        model="m",
                        provider_profile_id="provider",
                    )
                )
                raise RuntimeError("the route failed before its commit")
        assert await wrote() is False
        await runtime.create(
            ChatSession(
                id="saved",
                engagement_id="mine",
                title="x",
                model="m",
                provider_profile_id="provider",
            )
        )
        assert await wrote() is True

    # A task that outlives its request never marks it.
    async with control.database.session() as session:
        (await session.get(RuntimeCommandWriteRow, command_id)).wrote = False
        await session.commit()
    ended = asyncio.Event()

    async def outlives_request():
        await ended.wait()
        await runtime.create(
            ChatSession(
                id="later",
                engagement_id="mine",
                title="y",
                model="m",
                provider_profile_id="provider",
            )
        )

    with execution_context(lease), tracking_command_writes(command_id, "mine"):
        task = asyncio.create_task(outlives_request())
    ended.set()
    await task
    assert await wrote() is False


async def test_failed_request_admits_no_late_write_once_it_is_settled(execution):
    """A task started by a request whose route raised may still be writing.

    The live owner used to leave such a request unresolved, holding its lane,
    because nothing stopped that task from committing after any settlement.
    Its writes keep marking the record, but once settling starts, or the
    record is gone or no longer marked by this run, none of them commits;
    a released run (its saved changes are its outcome) writes freely again.
    """
    from nebula.v3.database import RuntimeCommandWriteRow
    from nebula.v3.execution_scope import CommandSettled, tracking_command_writes

    control, runtime, coordinator, lease = execution
    receipt = await coordinator.submit(
        project_id="mine",
        actor_id="operator",
        idempotency_key="failed-tracked-request",
        name="http.invoke/v1",
        payload={},
    )
    claimed = await coordinator.claim_next(lease, lane="work")
    assert claimed is not None and claimed.receipt.command_id == receipt.command_id
    command_id = receipt.command_id
    assert await coordinator.track_command_writes(lease, command_id)

    def session_row(name):
        return ChatSession(
            id=name,
            engagement_id="mine",
            title="x",
            model="m",
            provider_profile_id="provider",
        )

    async def record():
        async with control.database.session() as session:
            return await session.get(RuntimeCommandWriteRow, command_id)

    async def saved(name):
        async with control.database.session() as session:
            return await session.get(EntityRow, name) is not None

    steps = {
        name: asyncio.Event() for name in ("early", "late", "orphaned", "released")
    }

    async def straggler(name):
        await steps[name].wait()
        await runtime.create(session_row(name))

    with execution_context(lease):
        with pytest.raises(RuntimeError):
            with tracking_command_writes(command_id, "mine") as tracker:
                tasks = {name: asyncio.create_task(straggler(name)) for name in steps}
                raise RuntimeError("the route failed")
    assert tracker.active and tracker.failed

    # Before settlement a late write still counts as the request's write.
    steps["early"].set()
    await tasks["early"]
    assert (await record()).wrote is True and await saved("early")

    tracker.settling = True
    steps["late"].set()
    with pytest.raises(CommandSettled):
        await tasks["late"]
    assert not await saved("late")

    # A record settled away (or replaced by another run) admits nothing,
    # even before this process marks the run settling.
    tracker.settling = False
    async with control.database.session() as session:
        await session.delete(await session.get(RuntimeCommandWriteRow, command_id))
        await session.commit()
    steps["orphaned"].set()
    with pytest.raises(CommandSettled):
        await tasks["orphaned"]
    assert not await saved("orphaned")

    tracker.release()
    steps["released"].set()
    await tasks["released"]
    assert await saved("released")
