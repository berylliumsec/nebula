"""Hot goal paths never decode a long conversation's turn payloads whole.

Each chat turn carries its request snapshot, often hundreds of kilobytes. A
goal resume, a turn header lookup or a scheduled turn's settings that loaded
every turn of a long goal conversation decoded that JSON on the worker's
event loop and blocked it past the worker's lease.
"""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import re

import pytest
from sqlalchemy import event

from nebula.v3.chat_schedules import ChatScheduleService
from nebula.v3.chat_turn_headers import session_turn_headers
from nebula.v3.domain import (
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    ProviderProfile,
)
from nebula.v3.storage import NebulaStore
from tests.v3.test_chat_goals import setup_goal
from nebula.v3.chat_goals import GoalCreate, GoalWrite
from nebula.v3.storage import ConflictError

BIG = {"messages": ["x" * 20_000]}


def _turn(session_id: str, status: ChatTurnStatus, snapshot: dict, **extra) -> ChatTurn:
    return ChatTurn(
        engagement_id="project",
        session_id=session_id,
        provider_profile_id="provider",
        model="model",
        status=status,
        request_snapshot=snapshot,
        **extra,
    )


def _capture_sql(store: NebulaStore) -> list[str]:
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(store.database.engine.sync_engine, "before_cursor_execute", record)
    return statements


async def test_goal_resume_loads_only_interrupted_turns(tmp_path, monkeypatch):
    store, goals = await setup_goal(tmp_path)
    goal = await goals.create(
        "session", GoalCreate(objective="Continue", completion_criteria=["Done"])
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=goal.revision, action="start")
    )
    paused = await goals.write(
        "session", GoalWrite(expected_revision=running.revision, action="pause")
    )
    for _ in range(12):
        await store.create(_turn("session", ChatTurnStatus.COMPLETE, BIG))
    await store.create(
        _turn(
            "session",
            ChatTurnStatus.INTERRUPTED,
            {**BIG, "recovery": {"required": True, "cause": "core_shutdown"}},
            goal_id=goal.id,
        )
    )
    loaded: list[str] = []
    original = store.list_session_entities

    async def counted(model, session_id, **kwargs):
        rows = await original(model, session_id, **kwargs)
        if model is ChatTurn:
            loaded.extend(row.status.value for row in rows)
        return rows

    monkeypatch.setattr(store, "list_session_entities", counted)
    with pytest.raises(ConflictError, match="interrupted response needs recovery"):
        await goals.write(
            "session", GoalWrite(expected_revision=paused.revision, action="resume")
        )
    # The recovery check decoded the one interrupted turn, not the history.
    assert loaded == [ChatTurnStatus.INTERRUPTED.value]


async def test_turn_headers_read_header_fields_not_request_snapshots(tmp_path):
    store = NebulaStore(tmp_path / "headers.db")
    await store.create(Engagement(id="project", name="Project"))
    await store.create(
        ProviderProfile(
            id="provider", name="Local", provider_type="vllm", is_local=True
        )
    )
    session = await store.create(
        ChatSession(
            id="chat",
            engagement_id="project",
            title="Goal chat",
            provider_profile_id="provider",
            model="m",
        )
    )
    await store.create(
        _turn(
            session.id,
            ChatTurnStatus.INTERRUPTED,
            {
                **BIG,
                "recovery": {"required": True, "automatic_retry_pending": True},
                "final_answer_recovery": {"attempts": 2},
            },
            error="cut off",
        )
    )
    await store.create(_turn(session.id, ChatTurnStatus.COMPLETE, BIG))
    statements = _capture_sql(store)
    async with store.database.session() as database:
        headers = await session_turn_headers(database, session.id)
    by_status = {header.status: header for header in headers}
    first, second = by_status["interrupted"], by_status["complete"]
    assert first.status == "interrupted" and first.error == "cut off"
    assert first.recovery_required and first.automatic_retry_pending
    assert first.final_answer_recovery_attempts == 2
    assert second.status == "complete" and not second.recovery_required
    assert second.final_answer_recovery_attempts is None
    reads = [sql for sql in statements if "revision" in sql and "IN (" in sql]
    assert reads, statements
    # The header read names its paths; it never selects whole payloads.
    # A bare payload column; a JSON path reads it as a function argument.
    whole = re.compile(r"(?<!\()entities\.payload\s*(,|FROM\b|$)")
    assert not any(whole.search(sql) for sql in reads), reads


async def test_scheduled_turn_settings_read_only_the_newest_turns(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "settings.db")
    await store.create(Engagement(id="project", name="Project"))
    await store.create(
        ProviderProfile(
            id="provider", name="Local", provider_type="vllm", is_local=True
        )
    )
    session = await store.create(
        ChatSession(
            id="chat",
            engagement_id="project",
            title="Goal chat",
            provider_profile_id="provider",
            model="m",
        )
    )
    await store.create(
        _turn(session.id, ChatTurnStatus.COMPLETE, {**BIG, "include_oci_tools": True})
    )
    for _ in range(45):
        await store.create(_turn(session.id, ChatTurnStatus.COMPLETE, {}))
    loaded: list[int] = []
    original = store.list_session_entities

    async def counted(model, session_id, **kwargs):
        rows = await original(model, session_id, **kwargs)
        if model is ChatTurn:
            assert kwargs.get("newest_first") and kwargs.get("limit")
            loaded.append(len(rows))
        return rows

    monkeypatch.setattr(store, "list_session_entities", counted)
    settings = await ChatScheduleService(store).turn_settings(session.id)
    # The oldest turn holds the only snapshot; pages walk back to it.
    assert settings.tools_enabled is True
    assert loaded == [20, 20, 6]


pytestmark = pytest.mark.anyio
