"""A queued follow-up is delivered to a parent parked on its subagents.

A parent turn that called ``wait_subagents`` rests in ``waiting_callback``
for as long as its subagents run, and the follow-up queue dispatches only
after the latest turn ends. A follow-up (operator, Butler control item or
/queue) now ends the subagent wait: the tool returns the subagents' current
state, the turn finishes, and the follow-up is the next turn. The subagents
keep running. Approval waits and command callbacks still block.
"""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from nebula.v3.chat_queue import ChatQueueService, QueueWrite
from nebula.v3.domain import ChatSubagent, ChatSubagentStatus, ChatTurn, ChatTurnStatus
from nebula.v3.recovery_markers import TURN_FOLLOW_UP_WAKE
from tests.v3.test_callback_stall_watchdog import _parked_parent
from tests.v3.test_chat_subagents import _call, _finish, _history, _response, _until

pytestmark = pytest.mark.anyio


async def test_queued_follow_up_ends_subagent_wait_and_is_dispatched(
    tmp_path: Path,
) -> None:
    provider, store, chat, parent_id, record = await _parked_parent(
        tmp_path,
        [
            # Woken, the model tries to wait again: with the follow-up still
            # queued the wait returns at once instead of parking.
            _call("p3", "wait_subagents", subagent_ids=None, mode=None),
            _finish("p4"),
            _response(text="Ending so the follow-up is next."),
            # The follow-up turn.
            _finish("f1"),
            _response(text="Switching as asked."),
        ],
    )
    parent = await store.get(ChatTurn, parent_id)
    queue_service = ChatQueueService(store, chat, None)
    queue = await queue_service.write(
        parent.session_id,
        QueueWrite(
            action="enqueue",
            expected_revision=0,
            idempotency_key="control:runtime-switch",
            request={
                "provider_id": "provider",
                "engagement_id": parent.engagement_id,
                "session_id": parent.session_id,
                "model": "model-a",
                "messages": [{"role": "user", "content": "Switch runtime."}],
                "include_knowledge": False,
            },
        ),
    )

    await queue_service.step(queue)

    async def completed() -> bool:
        return (await store.get(ChatTurn, parent_id)).status == ChatTurnStatus.COMPLETE

    await _until(completed)
    parent = await store.get(ChatTurn, parent_id)
    assert TURN_FOLLOW_UP_WAKE in parent.request_snapshot
    history = await _history(store, parent)
    first, second = [item for item in history if item["name"] == "wait_subagents"]
    for entry in (first, second):
        assert entry["status"] == "complete"
        result = json.loads(entry["provider_result"])
        assert result["still_running"] == [record.id]
        assert "follow-up message is queued" in result["follow_up_waiting"]
    assert "queued follow-up" in first["result_summary"]

    async def dispatched() -> bool:
        await queue_service.step(await queue_service.get(parent.session_id))
        item = (await queue_service.get(parent.session_id)).items[0]
        return item["status"] in {"sending", "complete"}

    await _until(dispatched)
    # The subagent was neither stopped nor cancelled.
    child = await store.get(ChatSubagent, record.id)
    assert child.status == ChatSubagentStatus.RUNNING
    assert chat.has_active_provider_turn(record.child_turn_id)
    provider.child_gate.set()
    await chat.shutdown()


async def test_a_supervisor_note_ends_a_parked_subagent_wait(tmp_path: Path) -> None:
    provider, store, chat, parent_id, record = await _parked_parent(
        tmp_path, [_finish("p3"), _response(text="On host two.")]
    )
    parent = await store.get(ChatTurn, parent_id)
    goal = SimpleNamespace(id=parent.goal_id, session_id=parent.session_id)
    assert await chat.interrupt_goal_step(goal)

    async def completed() -> bool:
        return (await store.get(ChatTurn, parent_id)).status == ChatTurnStatus.COMPLETE

    await _until(completed)
    history = await _history(store, await store.get(ChatTurn, parent_id))
    (waited,) = [item for item in history if item["name"] == "wait_subagents"]
    result = json.loads(waited["provider_result"])
    assert result["still_running"] == [record.id]
    assert "supervisor guidance" in result["wait_ended_by_core"]
    # Nothing is queued, so the agent is not told to end its turn.
    assert "follow_up_waiting" not in result
    child = await store.get(ChatSubagent, record.id)
    assert child.status == ChatSubagentStatus.RUNNING
    provider.child_gate.set()
    await chat.shutdown()


@pytest.mark.parametrize("status", ["waiting_approval", "waiting_callback"])
async def test_approval_and_command_waits_still_hold_follow_ups(
    tmp_path: Path, status: str
) -> None:
    from tests.v3.test_chat_queue import enqueue, setup_queue

    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request)
    # A waiting_callback turn without a subagent wait is a command callback.
    turn = await store.create(
        ChatTurn(
            engagement_id="p",
            session_id="s",
            model="model-a",
            provider_profile_id=request.provider_id,
            status=status,
        )
    )
    await service.step(queue)
    assert (await service.get("s")).items[0]["status"] == "queued"
    latest = await store.get(ChatTurn, turn.id)
    assert latest.status == status
    assert TURN_FOLLOW_UP_WAKE not in latest.request_snapshot
