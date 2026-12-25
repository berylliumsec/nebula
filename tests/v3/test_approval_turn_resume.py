"""A decision moves its provider chat turn without the open chat resuming it."""

from tests.v3.async_test_support import (
    AsyncTestClient,
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

from nebula.v3 import chat as chat_module
from nebula.v3.api import create_app
from nebula.v3.chat import ChatService
from nebula.v3.domain import (
    Approval,
    ApprovalStatus,
    ChatTurn,
    ChatTurnStatus,
    ProjectHold,
    RiskClass,
    ToolCall,
    ToolCallOrigin,
    ToolCallStatus,
    utc_now,
)
from nebula.v3.storage import revise_latest
from tests.v3.test_chat_throughput import _approval_script, _approval_turn


async def _parked(tmp_path, monkeypatch, *, tool_name="safe_read"):
    """A provider turn parked on an approval, with the records Core saves."""

    store, service, prepared, provider, broker = await _approval_turn(
        tmp_path, _approval_script()
    )
    await service.start_provider_turn(prepared)
    frames = [name async for name, _ in service.follow_provider_turn("turn")]
    assert frames[-1] == "approval_required"
    await service.shutdown()
    call = await store.create(
        ToolCall(
            engagement_id="project",
            run_id="turn",
            origin=ToolCallOrigin.CHAT,
            chat_session_id="session",
            chat_turn_id="turn",
            tool_name=tool_name,
            risk_class=RiskClass.LOCAL_READ,
            status=ToolCallStatus.WAITING_APPROVAL,
            approval_id="approval-1",
        )
    )
    await revise_latest(
        store,
        Approval,
        "approval-1",
        lambda _: {
            "origin": ToolCallOrigin.CHAT,
            "tool_call_id": call.id,
            "chat_session_id": "session",
            # A command card names its conversation here, not its turn.
            "run_id": "session" if tool_name == "run_command" else "turn",
            "exact_request": {"tool_name": tool_name, "arguments": {"value": "b"}},
        },
    )

    async def prepare_resume(self, turn_id):
        prepared.turn = await store.get(ChatTurn, turn_id)
        if prepared.turn.status != ChatTurnStatus.WAITING_APPROVAL:
            raise chat_module.ChatHistoryConflict("chat turn cannot resume")
        prepared.execution_claim_id = None
        return prepared

    monkeypatch.setattr(ChatService, "prepare_resume", prepare_resume)
    return store, broker


@asynccontextmanager
async def _client(store):
    app = create_app(store, auth_token="fixture")
    headers = {"Authorization": "Bearer fixture"}
    async with AsyncTestClient(app, headers=headers) as client:
        yield client


async def _settled(store, status):
    async with asyncio.timeout(20):
        while (await store.get(ChatTurn, "turn")).status != status:
            await asyncio.sleep(0.02)


DECIDE = "/api/v1/approvals/approval-1/decision"
RESUME = "/api/v1/chat/turns/turn/resume"


@pytest.mark.parametrize(
    "body",
    [
        {"decision": "approve"},
        {"decision": "reject"},
        {"decision": "approve", "edited_arguments": {"value": "c"}},
    ],
)
async def test_decision_continues_the_turn_without_a_viewer(
    tmp_path, monkeypatch, body
):
    store, broker = await _parked(tmp_path, monkeypatch)
    async with _client(store) as client:
        response = await client.post(DECIDE, json=body)
        assert response.status_code == 200, response.text
        await _settled(store, ChatTurnStatus.COMPLETE)
        assert broker.approved_runs == 1
        # The open chat still sends its own resume, and a client may repeat
        # the decision: both see the finished run and start nothing.
        resumed = await client.post(RESUME)
        assert resumed.status_code == 200, resumed.text
        assert "event: done" in resumed.text
        repeated = await client.post(DECIDE, json=body)
        assert repeated.status_code == 200
        await asyncio.sleep(0.1)
        assert broker.approved_runs == 1


async def test_decision_and_simultaneous_resumes_run_the_call_once(
    tmp_path, monkeypatch
):
    store, broker = await _parked(tmp_path, monkeypatch)
    async with _client(store) as client:
        assert (
            await client.post(DECIDE, json={"decision": "approve"})
        ).status_code == 200
        answers = await asyncio.gather(
            client.post(RESUME),
            client.post(DECIDE, json={"decision": "approve"}),
            client.post(RESUME),
        )
        assert [answer.status_code for answer in answers] == [200, 200, 200]
        assert "event: done" in answers[0].text
        assert "event: done" in answers[2].text
        await _settled(store, ChatTurnStatus.COMPLETE)
        assert broker.approved_runs == 1


async def test_repeated_decision_resumes_a_turn_whose_resume_failed(
    tmp_path, monkeypatch
):
    store, broker = await _parked(tmp_path, monkeypatch)
    working = ChatService.prepare_resume

    async def unavailable(self, turn_id):
        raise chat_module.ChatConfigurationError("the provider is off")

    async with _client(store) as client:
        monkeypatch.setattr(ChatService, "prepare_resume", unavailable)
        first = await client.post(DECIDE, json={"decision": "approve"})
        assert first.status_code == 200
        await asyncio.sleep(0.1)
        parked = await store.get(ChatTurn, "turn")
        assert parked.status == ChatTurnStatus.WAITING_APPROVAL
        monkeypatch.setattr(ChatService, "prepare_resume", working)
        await client.post(DECIDE, json={"decision": "approve"})
        await _settled(store, ChatTurnStatus.COMPLETE)
        assert broker.approved_runs == 1


async def _decide(store, status, *, age=timedelta()):
    await revise_latest(
        store,
        Approval,
        "approval-1",
        lambda _: {
            "status": status,
            "decided_by": "operator",
            "decided_at": utc_now() - age,
        },
    )


async def test_recovery_pass_resumes_a_decision_saved_before_a_restart(
    tmp_path, monkeypatch
):
    store, broker = await _parked(tmp_path, monkeypatch)
    service = ChatService(store, worker_id="next-core")
    assert await service.reconcile_decided_approvals() == []
    await _decide(store, ApprovalStatus.APPROVED)
    hold = await store.create(ProjectHold(engagement_id="project", reason="deploy"))
    # A held project keeps the decision and starts nothing.
    assert await service.reconcile_decided_approvals() == []
    await store.update(
        ProjectHold, hold.id, {"status": "released"}, expected_revision=hold.revision
    )
    # A turn another worker has claimed may be running the call right now.
    claimed = await store.get(ChatTurn, "turn")
    claim = {
        "execution_owner_id": "other",
        "execution_claim_id": "claim",
        "execution_claimed_at": utc_now(),
    }
    claimed = await store.update(
        ChatTurn, "turn", claim, expected_revision=claimed.revision
    )
    assert await service.reconcile_decided_approvals() == []
    await store.update(
        ChatTurn,
        "turn",
        dict.fromkeys(claim),
        expected_revision=claimed.revision,
    )
    await service.recovery_tick()
    await service.recovery_tick()
    await _settled(store, ChatTurnStatus.COMPLETE)
    assert broker.approved_runs == 1
    await service.shutdown()


@pytest.mark.parametrize("tool_name", ["run_command", "safe_read"])
@pytest.mark.parametrize("already_cancelled", [False, True])
async def test_stop_cancels_the_waiting_turn(
    tmp_path, monkeypatch, tool_name, already_cancelled
):
    store, broker = await _parked(tmp_path, monkeypatch, tool_name=tool_name)
    if already_cancelled:
        # An earlier Stop closed the card but never reached the turn.
        await _decide(store, ApprovalStatus.CANCELLED)
    async with _client(store) as client:
        response = await client.post(DECIDE, json={"decision": "stop"})
        assert response.status_code == 200, response.text
        turn = await store.get(ChatTurn, "turn")
        assert turn.status == ChatTurnStatus.CANCELLED
        assert broker.approved_runs == 0
        assert (await client.post(DECIDE, json={"decision": "stop"})).status_code == 200


async def test_recovery_pass_finishes_a_stop_that_never_reached_the_turn(
    tmp_path, monkeypatch
):
    store, broker = await _parked(tmp_path, monkeypatch, tool_name="run_command")
    service = ChatService(store, worker_id="next-core")
    await _decide(store, ApprovalStatus.CANCELLED)
    # Its own request may still be cancelling the turn.
    assert await service.reconcile_decided_approvals() == []
    await _decide(store, ApprovalStatus.CANCELLED, age=timedelta(minutes=5))
    assert await service.reconcile_decided_approvals() == ["turn"]
    assert (await store.get(ChatTurn, "turn")).status == ChatTurnStatus.CANCELLED
    assert broker.approved_runs == 0
    await service.shutdown()


async def test_recovery_pass_leaves_an_old_decision_to_the_operator(
    tmp_path, monkeypatch
):
    store, broker = await _parked(tmp_path, monkeypatch)
    await _decide(store, ApprovalStatus.APPROVED, age=timedelta(days=2))
    async with _client(store) as client:
        service = ChatService(store, worker_id="next-core")
        assert await service.reconcile_decided_approvals() == []
        parked = await store.get(ChatTurn, "turn")
        assert parked.status == ChatTurnStatus.WAITING_APPROVAL
        assert broker.approved_runs == 0
        # Deciding again is a fresh request to run it.
        await client.post(DECIDE, json={"decision": "approve"})
        await _settled(store, ChatTurnStatus.COMPLETE)
        assert broker.approved_runs == 1
        await service.shutdown()
