"""A vendor's tool call keeps one ledger row, found by the vendor's item id."""

from __future__ import annotations

import asyncio

import pytest

from nebula.v3.domain import (
    Approval,
    ChatTurn,
    HarnessTurn,
    McpApprovalMode,
    RiskClass,
    ToolCall,
    ToolCallStatus,
)
from nebula.v3.harnesses import HarnessEvent, HarnessPermissionRequest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_harness_tool_call_revision_races import _turn

pytestmark = pytest.mark.anyio


def _event(kind, item_id, tool="Bash", server="claude", **payload):
    return HarnessEvent(
        type=kind,
        server_id=server,
        tool_name=tool,
        item_id=item_id,
        payload={"id": item_id, **payload},
    )


def _ask(item_id, **arguments):
    return HarnessPermissionRequest(
        vendor_request_id=f"request-{item_id}",
        category="command",
        vendor_name="Bash",
        tool_name="Bash",
        arguments=arguments,
        annotations={"vendor_item_id": item_id},
    )


def _policy(runtime, monkeypatch, mode):
    async def policy(_session, _request):
        return mode, None, None, RiskClass.LOCAL_READ, "synthetic"

    monkeypatch.setattr(runtime, "_permission_policy", policy)


@pytest.mark.parametrize("owner", ["claude", "codex", "mcp"])
async def test_parallel_calls_of_one_tool_keep_their_own_rows(tmp_path, owner):
    store, runtime, session, turn = await _turn(tmp_path)
    server, tool = (
        (session.mcp_snapshot[0]["name"], "lookup")
        if owner == "mcp"
        else (owner, "Bash")
    )
    started, completed = {}, {}
    for item in "AB":
        event = _event("tool_started", item, tool, server, arguments={"q": item})
        started[item] = await runtime._record_tool_event(turn, session, event)
    for item in "BA":
        event = _event("tool_completed", item, tool, server, result=f"out-{item}")
        completed[item] = await runtime._record_tool_event(turn, session, event)

    assert len(await store.list_entities(ToolCall)) == 2
    for item in "AB":
        assert completed[item].tool_call_id == started[item].tool_call_id
        row = await store.get(ToolCall, started[item].tool_call_id)
        assert (row.arguments, row.result) == ({"q": item}, f"out-{item}")
        assert row.status == ToolCallStatus.COMPLETE
    await runtime.shutdown()


async def test_streamed_arguments_reach_the_row_redacted(tmp_path):
    store, runtime, session, turn = await _turn(tmp_path)
    await runtime._record_tool_event(
        turn, session, _event("tool_started", "A", arguments={})
    )
    await runtime._record_tool_event(
        turn,
        session,
        _event("tool_started", "A", arguments={"command": "id", "password": "hunter2"}),
    )
    (row,) = await store.list_entities(ToolCall)
    assert row.arguments == {"command": "id", "password": "[REDACTED]"}
    await runtime.shutdown()


@pytest.mark.parametrize("events_first", [True, False])
@pytest.mark.parametrize("mode", [McpApprovalMode.ALLOW, McpApprovalMode.DENY])
async def test_a_permission_request_decides_the_recorded_row(
    tmp_path, monkeypatch, events_first, mode
):
    store, runtime, session, turn = await _turn(tmp_path)
    _policy(runtime, monkeypatch, mode)
    begin = _event("tool_started", "A", arguments={})
    if events_first:
        await runtime._record_tool_event(turn, session, begin)
    await runtime._request_permission(turn.id, _ask("A", command="id"))
    if not events_first:
        await runtime._record_tool_event(turn, session, begin)
    denied = mode == McpApprovalMode.DENY
    end = {"error": "refused"} if denied else {"result": "out"}
    await runtime._record_tool_event(
        turn, session, _event("tool_completed", "A", **end)
    )

    (row,) = await store.list_entities(ToolCall)
    assert row.status == (ToolCallStatus.DENIED if denied else ToolCallStatus.COMPLETE)
    assert row.arguments == {"command": "id"}
    assert (await store.get(HarnessTurn, turn.id)).tool_call_ids == [row.id]
    assert (await store.get(ChatTurn, turn.chat_turn_id)).execution_tool_calls == 1
    await runtime.shutdown()


async def test_an_event_arriving_with_its_permission_request_shares_the_row(
    tmp_path, monkeypatch
):
    store, runtime, session, turn = await _turn(tmp_path, "on_boundary")
    _policy(runtime, monkeypatch, McpApprovalMode.ASK)
    ticket, _ = await asyncio.gather(
        runtime._request_permission(turn.id, _ask("A", command="id")),
        runtime._record_tool_event(turn, session, _event("tool_started", "A")),
    )
    (row,) = await store.list_entities(ToolCall)
    assert ticket.tool_call_id == row.id
    assert row.status == ToolCallStatus.WAITING_APPROVAL
    assert (await store.get(Approval, row.approval_id)).tool_call_id == row.id
    await runtime.shutdown()


async def test_a_reused_row_still_takes_a_budget_slot(tmp_path, monkeypatch):
    store, runtime, session, turn = await _turn(tmp_path)
    _policy(runtime, monkeypatch, McpApprovalMode.ALLOW)
    owner = await store.get(ChatTurn, turn.chat_turn_id)
    await store.update(
        ChatTurn, owner.id, {"max_tool_calls": 1}, expected_revision=owner.revision
    )
    for item in "AB":
        await runtime._record_tool_event(turn, session, _event("tool_started", item))
    await runtime._request_permission(turn.id, _ask("A", command="id"))
    refused = await runtime._request_permission(turn.id, _ask("B", command="id"))
    # The call is refused; the turn itself goes on and can answer.
    decision = await refused.decision
    assert (decision.allowed, decision.rule) == (False, "tool_call_limit")
    await runtime.shutdown()
