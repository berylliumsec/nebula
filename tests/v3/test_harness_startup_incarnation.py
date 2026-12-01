"""Harness startup recovery settles only turns an earlier owner left."""

import asyncio

import pytest

from nebula.v3.domain import HarnessTurn, HarnessTurnStatus
from nebula.v3.execution_scope import execution_context
from nebula.v3.harness_startup_scope import _RECHECKS
from nebula.v3.runtime_coordination import ProjectLease
from tests.v3.test_harnesses import _runtime

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_startup_keeps_a_turn_this_worker_created_while_activating(tmp_path):
    store, engagement, profile, _, _, runtime = await _runtime(tmp_path)
    try:

        async def prepare():
            return await runtime.prepare_chat(
                engagement_id=engagement.id,
                profile_id=profile.id,
                model=None,
                prompt="hello",
                chat_session_id=None,
                harness_session_id=None,
                mcp_server_ids=None,
            )

        # The previous owner of the project left a queued turn behind.
        with execution_context(ProjectLease(engagement.id, "runtime-old", 6)):
            _chat, _turn, abandoned = await prepare()

        # This worker activates under the next fencing token. Before harness
        # startup recovery runs, its own startup creates a turn (a goal
        # continued by a subagent report) whose producer waits for activation.
        lease = ProjectLease(engagement.id, "runtime-new", 7)
        runtime.startup_complete = asyncio.Event()
        with execution_context(lease):
            _chat, _turn, own = await prepare()
            producer = await runtime.start_chat_turn(own.id)
            await runtime.startup()
        runtime.startup_complete.set()

        settled = await store.get(HarnessTurn, abandoned.id)
        assert settled.status == HarnessTurnStatus.INTERRUPTED
        await asyncio.wait_for(producer, 10)
        assert (await store.get(HarnessTurn, own.id)).status == (
            HarnessTurnStatus.COMPLETE
        )
    finally:
        await runtime.shutdown()
        await store.event_history.close()
        await store.database.dispose()


async def test_an_own_turn_whose_producer_died_is_settled_after_activation(
    tmp_path,
):
    store, engagement, profile, _, _, runtime = await _runtime(tmp_path)
    try:
        lease = ProjectLease(engagement.id, "runtime-new", 7)
        runtime.startup_complete = asyncio.Event()
        with execution_context(lease):
            _chat, _turn, own = await runtime.prepare_chat(
                engagement_id=engagement.id,
                profile_id=profile.id,
                model=None,
                prompt="hello",
                chat_session_id=None,
                harness_session_id=None,
                mcp_server_ids=None,
            )
            # Its producer stops while it waits for activation: nothing will
            # ever start the turn.
            producer = await runtime.start_chat_turn(own.id)
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
            await runtime.startup()
        # Startup leaves this owner's turn alone while activation runs.
        assert (await store.get(HarnessTurn, own.id)).status == (
            HarnessTurnStatus.QUEUED
        )
        runtime.startup_complete.set()
        await asyncio.wait_for(_RECHECKS[runtime][1], 10)

        settled = await store.get(HarnessTurn, own.id)
        assert settled.status == HarnessTurnStatus.INTERRUPTED
        assert settled.metadata["interrupted_reason"] == "producer_cancelled"
    finally:
        await runtime.shutdown()
        await store.event_history.close()
        await store.database.dispose()
