"""A harness gateway call's preflight reads stay few and off the write lock.

In a project worker every ordinary transaction takes the runtime's exclusive
advisory lock. The gateway's offered-catalog check re-read the chat turn once
per core tool spec, all on that lock, so a 1 s ``run_command`` took ~30 s.
"""

from __future__ import annotations

import asyncio
from collections import Counter

import pytest

from nebula.v3.domain import ChatTurn, HarnessSession, HarnessTurn, ToolCall
from nebula.v3.harnesses import _ActiveTurn
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_turn_tool_bookkeeping import _running_chat_turn

pytestmark = pytest.mark.anyio


async def test_gateway_preflight_reads_each_record_once_without_the_write_lock(
    tmp_path,
):
    store, _engagement, runtime, _chat, chat_turn, turn = await _running_chat_turn(
        tmp_path, mcp_server_ids=[]
    )
    session = await store.get(HarnessSession, turn.harness_session_id)
    runtime._active[session.id] = _ActiveTurn(turn_id=turn.id, connection=None)  # type: ignore[arg-type]
    core = await runtime._core_tool_components(session, turn)
    assert core is not None and len(core.specs) > 5

    database = store.database

    async def as_in_a_worker(call):
        # Outside an execution worker read_only_or_write runs ``call`` as is;
        # take its worker branch so the test sees which reads skip the lock.
        with database.read_only():
            return await call()

    database.read_only_or_write = as_in_a_worker  # type: ignore[method-assign]

    phase = "other"
    reads: list[tuple[str, str, bool]] = []
    original_get = store.get

    async def get(model, entity_id):
        lock_free = database._read_only_task.get() is asyncio.current_task()
        reads.append((phase, model.entity_kind, lock_free))
        return await original_get(model, entity_id)

    original_offered = runtime._gateway_offered_tool
    original_unwrapped = runtime._gateway_call_unwrapped

    async def offered(*args):
        nonlocal phase
        phase = "offered"
        try:
            return await original_offered(*args)
        finally:
            phase = "other"

    async def unwrapped(*args):
        nonlocal phase
        phase = "preamble"
        return await original_unwrapped(*args)

    store.get = get  # type: ignore[method-assign]
    runtime._gateway_offered_tool = offered  # type: ignore[method-assign]
    runtime._gateway_call_unwrapped = unwrapped  # type: ignore[method-assign]
    result = await runtime._gateway_call(
        session, "notes.write", {"content": "Workspace listing reviewed."}
    )
    phase = "other"
    store.get = original_get  # type: ignore[method-assign]

    assert result["isError"] is False, result
    offered_reads = [(kind, free) for name, kind, free in reads if name == "offered"]
    # One goal check per catalog build, not one chat-turn read per core spec.
    kinds = Counter(kind for kind, _ in offered_reads)
    assert kinds[ChatTurn.entity_kind] <= 2, kinds
    # The offered-catalog check never waits on the worker's write lock.
    assert offered_reads and all(free for _, free in offered_reads), offered_reads
    # Nor do the turn, session and plan lookups before the tool runs.
    preamble = [(kind, free) for name, kind, free in reads if name == "preamble"]
    first_locked = next(
        (index for index, (_, free) in enumerate(preamble) if not free),
        len(preamble),
    )
    assert [kind for kind, _ in preamble[:first_locked]] == [
        HarnessTurn.entity_kind,
        HarnessSession.entity_kind,
        ChatTurn.entity_kind,
        "chat_sessions",
        "harnesses",
    ], preamble

    calls = await store.find_entities(ToolCall, {"metadata.harness_turn_id": turn.id})
    assert [call.tool_name for call in calls] == ["notes.write"]
    saved = await store.get(HarnessTurn, turn.id)
    assert saved.tool_call_ids == [calls[0].id]
    saved_chat = await store.get(ChatTurn, chat_turn.id)
    assert saved_chat.tool_call_ids == [calls[0].id]
    await runtime.shutdown()
