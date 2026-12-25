"""A vendor process that dies on an approval, and Stop while a turn is starting."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from nebula.v3 import harnesses
from nebula.v3.domain import (
    Approval,
    ApprovalStatus,
    HarnessTurn,
    HarnessTurnStatus,
    ToolCall,
    ToolCallStatus,
)
from nebula.v3.harnesses import (
    CodexAppServerConnection,
    GrokAcpConnection,
    HarnessTransportClosedError,
    HarnessUnresponsiveError,
    _AcpRpc,
    _CodexRpc,
)
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_harness_leftovers import (
    DEADLINE_SECONDS,
    THREAD,
    TURN,
    PendingDecisions,
    ScriptedCodexRpc,
    _codex_runtime,
    _command_approval,
    _until,
)

pytestmark = pytest.mark.anyio

LOST = "ended before a decision arrived"


class DyingCodexRpc(_CodexRpc):
    async def request(self, method: str, params: dict[str, Any]) -> Any:
        return {"turn": {"id": TURN}} if method == "turn/start" else {}


class DyingGrokRpc(_AcpRpc):
    async def request(self, method: str, params: dict[str, Any]) -> Any:
        if method != "session/prompt":
            return {}
        self._pending[1] = asyncio.get_running_loop().create_future()
        return await self._pending[1]


def _connection(kind: str, decisions: PendingDecisions):
    if kind == "codex":
        return CodexAppServerConnection(
            DyingCodexRpc(),
            external_session_id=THREAD,
            permission_handler=decisions.permission,
        ), [_command_approval(1), _command_approval(2)]
    request = {
        "id": 1,
        "method": "session/request_permission",
        "params": {"sessionId": THREAD, "toolCall": {"title": "x"}, "options": []},
    }
    return GrokAcpConnection(
        DyingGrokRpc(),
        external_session_id=THREAD,
        permission_handler=decisions.permission,
    ), [request, {**request, "id": 2}]


@pytest.mark.parametrize("kind", ["codex", "grok"])
async def test_a_dead_transport_ends_every_waiting_approval(kind):
    decisions = PendingDecisions()
    connection, requests = _connection(kind, decisions)
    events = []

    async def consume():
        async for event in connection.run_turn("go", model="m"):
            events.append(event)

    turn = asyncio.create_task(consume())
    await _until(lambda: events)
    for request in requests:
        connection.rpc.events.put_nowait(request)
    await _until(lambda: decisions.approvals)
    await connection.rpc._end_transport(HarnessTransportClosedError("process died"))

    with pytest.raises(HarnessTransportClosedError):
        await asyncio.wait_for(turn, DEADLINE_SECONDS)
    withdrawn = [event for event in events if event.payload.get("withdrawn")]
    assert [event.approval_id for event in withdrawn] == ["approval-1", "approval-2"]
    assert all(LOST in event.payload["reason"] for event in withdrawn)


@pytest.mark.parametrize("kind", ["codex", "grok"])
async def test_an_exited_process_ends_the_approval_without_end_of_stream(
    kind, monkeypatch
):
    monkeypatch.setenv("NEBULA_HARNESS_SILENCE_CHECK_SECONDS", "0.05")
    decisions = PendingDecisions()
    connection, requests = _connection(kind, decisions)
    connection.rpc.process = SimpleNamespace(returncode=None, stdin=None)
    events = []

    async def consume():
        async for event in connection.run_turn("go", model="m"):
            events.append(event)

    turn = asyncio.create_task(consume())
    await _until(lambda: events)
    connection.rpc.events.put_nowait(requests[0])
    await _until(lambda: decisions.approvals)
    # A quiet but live process keeps the operator's time to decide.
    await asyncio.sleep(0.2)
    assert not turn.done()
    connection.rpc.process.returncode = 1

    with pytest.raises(HarnessUnresponsiveError):
        await asyncio.wait_for(turn, DEADLINE_SECONDS)
    assert [event.type for event in events if event.payload.get("withdrawn")] == [
        "approval"
    ]


async def test_a_dead_vendor_expires_the_approval_card_with_the_reason(tmp_path):
    rpc = ScriptedCodexRpc([_command_approval(71)])
    store, service, _, turn_id = await _codex_runtime(tmp_path, rpc)

    async def cards() -> list[Approval]:
        return await store.list_entities(Approval, engagement_id="eng-a", limit=10)

    task = await service.start_chat_turn(turn_id)
    await _until(cards)
    rpc.events.put_nowait(HarnessTransportClosedError("process died"))
    await asyncio.wait_for(task, DEADLINE_SECONDS)

    card = (await cards())[0]
    assert card.status == ApprovalStatus.EXPIRED
    assert LOST in (card.decision_note or "")
    call = await store.get(ToolCall, card.tool_call_id or "")
    assert call.status == ToolCallStatus.CANCELLED
    turn = await store.get(HarnessTurn, turn_id)
    assert turn.status == HarnessTurnStatus.INTERRUPTED
    assert not service._connections


class SlowStartRpc(ScriptedCodexRpc):
    """An app-server whose turn/start answer is late, or never comes."""

    def __init__(self, *, answers: bool) -> None:
        super().__init__()
        self.answers = answers
        self.closed = False

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        if method == "turn/start":
            self.calls.append((method, params))
            await (asyncio.sleep(0.3) if self.answers else asyncio.Event().wait())
            return {"turn": {"id": TURN}}
        return await super().request(method, params)

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("named_by", ["answer", "notification", "nothing"])
async def test_stop_while_codex_starts_a_turn_leaves_none_running(
    tmp_path, monkeypatch, named_by
):
    monkeypatch.setattr(harnesses, "HARNESS_INTERRUPT_TIMEOUT_SECONDS", 1.0)
    rpc = SlowStartRpc(answers=named_by == "answer")
    # A turn stopped before this one, whose end Codex has not reported yet.
    rpc.running_turns[THREAD] = "turn-earlier"
    store, service, _, turn_id = await _codex_runtime(tmp_path, rpc)
    task = await service.start_chat_turn(turn_id)
    await _until(lambda: rpc.calls)
    if named_by == "notification":
        rpc.running_turns[THREAD] = TURN

    await service.cancel_turn(turn_id, reason="Stopped by operator")
    await asyncio.wait({task}, timeout=DEADLINE_SECONDS)

    assert (await store.get(HarnessTurn, turn_id)).status == HarnessTurnStatus.CANCELLED
    stopped = {
        params["turnId"] for method, params in rpc.calls if method == "turn/interrupt"
    }
    if named_by == "nothing":
        assert rpc.closed and not service._connections and not stopped
    else:
        assert stopped == {TURN}
        assert not rpc.closed
