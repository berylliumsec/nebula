"""Finished conversations give back their vendor process; active ones keep it."""

import asyncio
from datetime import timedelta

import pytest

from nebula.v3.domain import (
    ChatSession,
    HarnessSession,
    HarnessSessionStatus,
    HarnessTurn,
    HarnessTurnStatus,
    utc_now,
)
from nebula.v3.harness_idle_connections import IdleConnectionRelease
from tests.v3.test_handoff_restorable_participants import _send
from tests.v3.test_handoff_restorable_participants import anyio_backend as anyio_backend
from tests.v3.test_handoff_restorable_participants import harness as harness

pytestmark = pytest.mark.anyio
IDLE = timedelta(minutes=15)


async def _age(store, session_id, **changes):
    session = await store.get(HarnessSession, session_id)
    await store.update(
        HarnessSession,
        session_id,
        {"last_activity_at": utc_now() - IDLE - timedelta(seconds=1), **changes},
        expected_revision=session.revision,
    )


async def _mark(store, chat_id, metadata):
    chat = await store.get(ChatSession, chat_id)
    await store.update(
        ChatSession,
        chat_id,
        {"metadata": {**chat.metadata, **metadata}},
        expected_revision=chat.revision,
    )


@pytest.mark.parametrize(
    "child", [{"subagent_id": "sub-1"}, {"butler_recovery_case_id": "case-1"}]
)
async def test_the_sweep_closes_an_idle_process_and_the_next_turn_resumes(
    harness, child
):
    store, engagement, profile, adapter, service = harness
    runtime = service()
    chat, _, first, task = await _send(runtime, engagement, profile, None, "First")
    await asyncio.wait_for(task, 20)
    session_id = first.harness_session_id

    # Outside host mode the vendor works in a folder the close would delete.
    workspace = runtime._gateways[session_id].root / "vendor-workspace"
    await _mark(store, chat.id, child)
    await _age(store, session_id)
    assert workspace.exists()
    assert await runtime.release_idle_connections(idle_for=IDLE) == []
    workspace.rmdir()
    started = asyncio.Event()
    started.set()
    sweep = IdleConnectionRelease(runtime, started=started, period=0.01, idle_for=IDLE)
    await sweep.startup()
    await asyncio.wait_for(adapter.closing.wait(), 20)
    # A stop waits for the close under way.
    await sweep.shutdown()
    assert runtime._connections == {} and runtime._gateways == {}
    assert adapter.connections[0].closed
    released = await store.get(HarnessSession, session_id)
    assert released.status == HarnessSessionStatus.IDLE

    _, _, second, task = await _send(runtime, engagement, profile, chat.id, "Second")
    await asyncio.wait_for(task, 20)
    second = await store.get(HarnessTurn, second.id)
    assert second.status == HarnessTurnStatus.COMPLETE
    assert second.harness_session_id == session_id
    assert adapter.opened == [(session_id, None), (session_id, "vendor-thread-1")]
    await runtime.shutdown()


async def test_the_sweep_leaves_running_turns_and_vendor_work_alone(harness):
    store, engagement, profile, adapter, service = harness
    runtime = service()
    chat, _, first, task = await _send(runtime, engagement, profile, None, "First")
    await asyncio.wait_for(task, 20)
    session_id = first.harness_session_id

    (runtime._gateways[session_id].root / "vendor-workspace").rmdir()

    # The operator's own conversation keeps its process however long it idles.
    await _age(store, session_id)
    assert await runtime.release_idle_connections(idle_for=IDLE) == []

    await _mark(store, chat.id, {"subagent_id": "sub-1"})
    adapter.detachable = False
    assert await runtime.release_idle_connections(idle_for=IDLE) == []

    adapter.detachable = True
    adapter.gate = asyncio.Event()
    _, _, _, task = await _send(runtime, engagement, profile, chat.id, "Long")
    await asyncio.wait_for(adapter.running.wait(), 20)
    # A long turn can go this long without touching the session row.
    await _age(store, session_id)
    workspace = runtime._gateways[session_id].root / "vendor-workspace"
    workspace.rmdir()
    assert await runtime.release_idle_connections(idle_for=IDLE) == []
    assert not adapter.connections[-1].closed
    adapter.gate.set()
    await asyncio.wait_for(task, 20)
    # Its follow-up just ended, so the process is still warm.
    assert await runtime.release_idle_connections(idle_for=IDLE) == []
    # Only its recent activity kept it. A stopped turn's process goes too.
    await _age(store, session_id, status=HarnessSessionStatus.INTERRUPTED)
    assert await runtime.release_idle_connections(idle_for=IDLE) == [session_id]
    await runtime.shutdown()
