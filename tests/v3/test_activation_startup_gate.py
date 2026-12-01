"""Turns started while a worker activates wait for its startup to finish.

Restoring a large project starts its queued, goal and subagent turns during
the execution kernel's startup. Running them at once starved the remaining
startup steps of the worker's event loop and SQL lane, so the worker never
became ready and refused every project read.
"""

from __future__ import annotations

import asyncio

import pytest

from nebula.v3.domain import HarnessTurn, HarnessTurnStatus
from tests.v3.test_handoff_restorable_participants import _send
from tests.v3.test_handoff_restorable_participants import harness as harness

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_detached_chat_turn_waits_for_startup_to_finish(harness):
    store, engagement, profile, adapter, service = harness
    runtime = service()
    runtime.startup_complete = asyncio.Event()

    _, _, turn, task = await _send(runtime, engagement, profile, None, "Restored")
    await asyncio.sleep(0.2)
    assert not task.done()
    assert adapter.opened == []
    assert (await store.get(HarnessTurn, turn.id)).status == HarnessTurnStatus.QUEUED

    runtime.startup_complete.set()
    await asyncio.wait_for(task, 20)
    assert (await store.get(HarnessTurn, turn.id)).status == HarnessTurnStatus.COMPLETE
    assert len(adapter.opened) == 1
    await runtime.shutdown()


async def test_butler_investigation_waits_for_startup_to_finish(tmp_path):
    from nebula.v3.butler_recovery import ButlerRecoveryService
    from nebula.v3.domain import ButlerRecoveryCase, ChatBackend
    from tests.v3.test_butler_recovery import _setup

    store, project, _, _, policy, owner = await _setup(tmp_path)
    started = asyncio.Event()

    class Agent:
        async def run(self, case):
            started.set()
            return "checked", ChatBackend.PROVIDER, "provider", "model", None

    service = ButlerRecoveryService(store, Agent())
    service.startup_complete = asyncio.Event()
    case = await store.create(
        ButlerRecoveryCase(
            engagement_id=project.id,
            trigger="immediate",
            signal="goal.blocked",
            source_event_id="event-0",
            source_event_sequence=1,
            authority_revision=policy.revision,
            summary="Case 0",
        )
    )
    try:
        await service.process_project(project.id, owner)
        assert case.id in service._workers
        await asyncio.sleep(0.2)
        assert not started.is_set()

        service.startup_complete.set()
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(service._workers[case.id], 5)
    finally:
        await service.shutdown()
        await store.event_history.close()
        await store.database.dispose()
