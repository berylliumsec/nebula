"""Units that write one project's rows never deadlock on its counters.

Every write of a project's rows also advances counters of that project. While
a counter was locked from the first write to the commit, two units with one row
in common could deadlock: one held the counter and wanted the row, the other
held the row and wanted the counter. Counters are now locked only by the commit,
after every row, so no writer has an order to follow.
"""

import asyncio
from contextlib import suppress
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from nebula.v3.automation_runtime import AutomationRuntimeManager
from nebula.v3.database import Database, PoolSettings, ProviderTurnQueueRow
from nebula.v3.domain import (
    AgentRun,
    ChatGoal,
    ChatMessage,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    RiskClass,
    RunBackend,
    RunStatus,
    ToolCall,
    ToolCallOrigin,
    ToolCallStatus,
    utc_now,
)
from nebula.v3.harnesses import HarnessRuntimeService
from nebula.v3.storage import (
    ConflictError,
    NebulaStore,
    NotFoundError,
    revise_latest,
)
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _call() -> ToolCall:
    return ToolCall(
        engagement_id="project",
        run_id="turn",
        chat_turn_id="turn",
        origin=ToolCallOrigin.CHAT,
        tool_name="files.read",
        risk_class=RiskClass.LOCAL_READ,
        status=ToolCallStatus.RUNNING,
    )


async def _first_policy(store):
    async with store.transaction() as unit:
        await AutomationRuntimeManager.project_policy(
            SimpleNamespace(store=store), "project", transaction=unit
        )


async def _settle_harness_turn(store):
    settle = HarnessRuntimeService._locked_chat_settlement
    turn = SimpleNamespace(id="none", chat_turn_id="turn", engagement_id="project")
    async with settle(SimpleNamespace(store=store), turn) as unit:
        await unit.update(ChatTurn, "turn", {"content": "Settled"})


# What a store writer that is not a StoreTransaction does, and what the turn
# start or other unit it meets writes last.
WRITERS = {
    "update_with_event": (
        lambda store: store.update_with_event(
            AgentRun,
            "run",
            {"objective": "Changed"},
            expected_revision=1,
            run_id="run",
            event_type="run.changed",
            event_payload={},
        ),
        lambda unit: unit.update(AgentRun, "run", {"objective": "Started"}),
    ),
    "update_with_operation_event": (
        lambda store: store.update_with_operation_event(
            ChatTurn,
            "turn",
            {"content": "Changed"},
            expected_revision=1,
            operation_id="operation",
            operation_kind="test",
            engagement_id="project",
            event_type="turn.changed",
            event_payload={},
        ),
        lambda unit: unit.update(ChatTurn, "turn", {"content": "Started"}),
    ),
    "create_with_event": (
        lambda store: store.create_with_event(
            ChatSession(
                id="other",
                engagement_id="project",
                title="Other",
                provider_profile_id="provider",
                model="model",
            ),
            run_id="run",
            event_type="run.changed",
            event_payload={},
            project_workspace_binding=("project", None),
        ),
        lambda unit: unit.update(Engagement, "project", {"name": "Started"}),
    ),
    "create_with_operation_event": (
        lambda store: store.create_with_operation_event(
            ChatSession(
                id="other",
                engagement_id="project",
                title="Other",
                provider_profile_id="provider",
                model="model",
            ),
            operation_id="operation",
            operation_kind="test",
            engagement_id="project",
            event_type="chat.created",
            event_payload={},
        ),
        lambda unit: unit.append_operation_event(
            "operation",
            operation_kind="test",
            engagement_id="project",
            event_type="turn.started",
            payload={},
        ),
    ),
    "reserve_tool_call": (
        lambda store: store.reserve_tool_call(_call()),
        lambda unit: unit.update(ChatTurn, "turn", {"content": "Started"}),
    ),
    "revise_run_with_event": (
        lambda store: store.revise_run_with_event(
            "run",
            lambda _run: ({"objective": "Changed"}, {}),
            event_type="run.changed",
            idempotency_key="changed",
        ),
        lambda unit: unit.update(AgentRun, "run", {"objective": "Started"}),
    ),
    "relink_project_workspace": (
        lambda store: store.relink_project_workspace(
            "project", "/tmp/elsewhere", expected_revision=1
        ),
        lambda unit: unit.update(Engagement, "project", {"name": "Started"}),
    ),
    "automation policy": (
        _first_policy,
        lambda unit: unit.update(Engagement, "project", {"name": "Started"}),
    ),
    "harness settlement": (
        _settle_harness_turn,
        lambda unit: unit.update(ChatTurn, "turn", {"content": "Started"}),
    ),
    "delete": (
        lambda store: store.delete(ChatTurn, "turn"),
        lambda unit: unit.update(ChatTurn, "turn", {"content": "Started"}),
    ),
    "delete_chat_session": (
        lambda store: store.delete_chat_session("session"),
        lambda unit: unit.update(ChatTurn, "turn", {"content": "Started"}),
    ),
    "delete_run": (
        lambda store: store.delete_run("run"),
        lambda unit: unit.update(AgentRun, "run", {"objective": "Started"}),
    ),
}


async def _pause_goal(store):
    await revise_latest(store, ChatGoal, "goal", lambda _goal: {"objective": "Held"})


WRITERS["goal pause"] = (
    _pause_goal,
    lambda unit: unit.update(ChatGoal, "goal", {"objective": "Started"}),
)


@pytest.mark.parametrize("location", ["postgresql"], indirect=True)
@pytest.mark.parametrize("name", list(WRITERS))
async def test_a_writer_and_a_unit_with_a_row_in_common_both_end(location, name):
    write, last = WRITERS[name]
    database = Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
    store = NebulaStore(database)
    try:
        await store.create(Engagement(id="project", name="Project"))
        for session_id in ("session", "started"):
            await store.create(
                ChatSession(
                    id=session_id,
                    engagement_id="project",
                    title="Chat",
                    provider_profile_id="provider",
                    model="model",
                )
            )
        await store.create(
            ChatTurn(
                id="turn",
                engagement_id="project",
                session_id="session",
                provider_profile_id="provider",
                model="model",
                status=ChatTurnStatus.COMPLETE,
            )
        )
        await store.create(
            ChatGoal(
                id="goal",
                engagement_id="project",
                session_id="session",
                objective="Inspect",
                completion_criteria=["Done"],
            )
        )
        await store.create(
            AgentRun(
                id="run",
                engagement_id="project",
                objective="Inspect",
                status=RunStatus.COMPLETE,
                backend=RunBackend.NATIVE,
            )
        )
        async with store.transaction() as unit:
            await unit.update(ChatSession, "started", {"title": "Started"})
            holder = await unit.session.scalar(text("SELECT pg_backend_pid()"))
            writing = asyncio.create_task(write(store))
            async with asyncio.timeout(10):
                async with database.engine.connect() as observer:
                    while not writing.done() and not await observer.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE :pid = ANY(pg_blocking_pids(pid))"
                        ),
                        {"pid": holder},
                    ):
                        await asyncio.sleep(0.01)
            assert not writing.done() or writing.exception() is None
            with suppress(ConflictError, NotFoundError):
                await last(unit)  # the writer changed or removed its row first
        with suppress(ConflictError):
            await writing  # it read the row before the unit changed it
    finally:
        await database.dispose()


@pytest.mark.parametrize("location", ["postgresql"], indirect=True)
async def test_units_writing_different_rows_of_a_project_never_wait(location):
    """No trigger may lock a row the project's units share before the commit.

    This is the rule for a new trigger or counter: advance it from the deferred
    trigger of migration 0066. Then a new writer has no order to follow.
    """

    database = Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
    store = NebulaStore(database)

    def rows(name: str):
        chat = f"{name}-chat"
        turn = f"{name}-turn"
        return [
            ChatSession(
                id=chat,
                engagement_id="project",
                title="Chat",
                provider_profile_id="provider",
                model="model",
            ),
            ChatTurn(
                id=turn,
                engagement_id="project",
                session_id=chat,
                provider_profile_id="provider",
                model="model",
            ),
            ChatMessage(
                engagement_id="project",
                session_id=chat,
                sequence=1,
                role="user",
                content="Hello",
            ),
            ChatGoal(
                engagement_id="project",
                session_id=chat,
                objective="Inspect",
                completion_criteria=["Done"],
            ),
            AgentRun(
                engagement_id="project",
                objective="Inspect",
                status=RunStatus.COMPLETE,
                backend=RunBackend.NATIVE,
            ),
            _call().model_copy(update={"id": f"{name}-call"}),
        ]

    async def write(unit, name: str) -> None:
        await unit.session.execute(text("SET LOCAL lock_timeout = '1s'"))
        for row in rows(name):
            await unit.add(row)
        unit.session.add(
            ProviderTurnQueueRow(
                turn_id=f"{name}-turn",
                lane="interactive",
                state="queued",
                accepted_at=utc_now(),
            )
        )
        await unit.update(ChatSession, f"{name}-chat", {"title": "Renamed"})
        await unit.delete(ToolCall, f"{name}-call")
        await unit.session.flush()

    counters = text(
        "SELECT generation, revision FROM project_checkpoint_generations "
        "JOIN work_observation_revisions USING (project_id) "
        "WHERE project_id = 'project'"
    )
    try:
        await store.create(Engagement(id="project", name="Project"))
        async with database.session() as session:
            before = (await session.execute(counters)).one()
        async with store.transaction() as first:
            await write(first, "first")

            async def other() -> None:
                async with store.transaction() as second:
                    await write(second, "second")

            await asyncio.create_task(other())
        async with database.session() as session:
            after = (await session.execute(counters)).one()
        assert tuple(after) == (before[0] + 2, before[1] + 2)
    finally:
        await database.dispose()


@pytest.mark.parametrize("location", ["postgresql"], indirect=True)
async def test_a_commit_waiting_for_a_counter_can_be_cancelled(location):
    database = Database(location, pool_settings=PoolSettings(5, 12, 2, 5))
    store = NebulaStore(database)
    try:
        await store.create(Engagement(id="project", name="Project"))
        async with database.engine.begin() as publication:
            await publication.execute(
                text(
                    "SELECT generation FROM project_checkpoint_generations "
                    "WHERE project_id = 'project' FOR UPDATE"
                )
            )
            writing = asyncio.create_task(
                store.update(Engagement, "project", {"name": "Changed"})
            )
            done, _ = await asyncio.wait({writing}, timeout=0.5)
            assert not done
            writing.cancel()
            await asyncio.wait({writing}, timeout=5)
            assert writing.cancelled()
        assert database.engine.sync_engine.pool.checkedout() == 0
        assert (await store.get(Engagement, "project")).name == "Project"
    finally:
        await database.dispose()
