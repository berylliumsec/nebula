"""Read a chat turn's saved records and break its time down.

``turn_timing`` holds the arithmetic; this module only gathers its inputs:
the turn, its answer (or outcome note), work steps, tool calls, approvals and,
for a harness turn, the harness activity ledger.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Sequence

from .domain import (
    Approval,
    ChatBackend,
    ChatMessage,
    ChatTurn,
    ChatTurnStatus,
    HarnessProfile,
    HarnessSession,
    HarnessTurn,
    ToolCall,
    utc_now,
)
from .chat_turn_ledger import ChatTurnLedger
from .storage import NebulaStore, NotFoundError
from .turn_timing import (
    ANSWER_TIMING_KEY,
    ApprovalSpan,
    ToolSpan,
    TurnTiming,
    harness_turn_timing,
    provider_turn_timing,
    summarize_turns,
)

TERMINAL_STATUSES = frozenset(
    {
        ChatTurnStatus.COMPLETE,
        ChatTurnStatus.FAILED,
        ChatTurnStatus.CANCELLED,
        ChatTurnStatus.INTERRUPTED,
    }
)
# Work steps live in the turn while it runs and move to its answer after.
_WORK_STEPS_KEY = "work_steps"
# Harness activity read per turn; a turn with more keeps the first events.
_HARNESS_EVENT_LIMIT = 10_000


async def _get(store: NebulaStore, model: type[Any], entity_id: str | None) -> Any:
    if not entity_id:
        return None
    try:
        return await store.get(model, entity_id)
    except NotFoundError:
        # diagnostic-expected: a pruned record only loses its share of the turn
        return None


async def _turn_message(store: NebulaStore, turn: ChatTurn) -> ChatMessage | None:
    """The answer, or the outcome note, that ended ``turn``."""

    message = await _get(store, ChatMessage, turn.final_message_id)
    if message is not None:
        return message
    found = await store.find_entities(
        ChatMessage,
        {"metadata.chat_turn_id": turn.id},
        session_id=turn.session_id,
        limit=1,
        newest_first=True,
    )
    return found[0] if found else None


def _end(turn: ChatTurn, message: ChatMessage | None) -> tuple[datetime, bool]:
    """When the turn ended, and whether it has."""

    if message is not None:
        return message.created_at, turn.status in TERMINAL_STATUSES
    if turn.status in TERMINAL_STATUSES:
        return turn.updated_at, True
    return utc_now(), False


async def _tool_calls(
    store: NebulaStore, ids: Sequence[str]
) -> tuple[list[ToolSpan], list[ApprovalSpan]]:
    spans: list[ToolSpan] = []
    approvals: list[ApprovalSpan] = []
    for call_id in ids:
        call: ToolCall | None = await _get(store, ToolCall, call_id)
        if call is None:
            continue
        # A call refused or failed before it ran never started; its whole
        # life, from proposal to its end, is still the tool step's time.
        started = call.started_at or (call.created_at if call.completed_at else None)
        spans.append(
            ToolSpan(
                name=call.mcp_tool_name or call.tool_name,
                started_at=started,
                completed_at=call.completed_at,
            )
        )
        approval: Approval | None = await _get(store, Approval, call.approval_id)
        if approval is not None:
            approvals.append(ApprovalSpan(approval.requested_at, approval.decided_at))
    return spans, approvals


async def _harness_kind(store: NebulaStore, turn: HarnessTurn) -> str | None:
    session = await _get(store, HarnessSession, turn.harness_session_id)
    profile = await _get(
        store, HarnessProfile, session.harness_profile_id if session else None
    )
    kind = getattr(profile, "kind", None)
    return str(getattr(kind, "value", kind)) if kind is not None else None


async def _harness_events(
    store: NebulaStore, harness_turn: HarnessTurn
) -> list[dict[str, Any]]:
    """A chat harness turn's activity, read from its durable ledger rows."""

    rows = await store.replay_operation_events(
        harness_turn.id, limit=_HARNESS_EVENT_LIMIT
    )
    events: list[dict[str, Any]] = []
    for row in rows:
        if not row.event_type.startswith("harness."):
            continue
        payload = row.payload if isinstance(row.payload, dict) else {}
        events.append(
            {
                "type": payload.get("type") or row.event_type.removeprefix("harness."),
                "occurred_at": row.occurred_at,
                **{
                    key: payload.get(key)
                    for key in (
                        "item_id",
                        "item_kind",
                        "tool_name",
                        "title",
                        "approval_id",
                    )
                },
            }
        )
    return events


async def turn_tool_call_ids(store: NebulaStore, turn: ChatTurn) -> list[str]:
    """Each tool call the turn's ledger names, once."""

    ids = await ChatTurnLedger(store.database).tool_call_ids(turn)
    return list(dict.fromkeys(ids))


async def chat_turn_timing(
    store: NebulaStore,
    turn: ChatTurn,
    *,
    tool_call_ids: Sequence[str] | None = None,
) -> TurnTiming:
    message = await _turn_message(store, turn)
    ended_at, complete = _end(turn, message)
    started_at = turn.created_at
    if turn.backend == ChatBackend.HARNESS and turn.harness_turn_id:
        harness_turn: HarnessTurn | None = await _get(
            store, HarnessTurn, turn.harness_turn_id
        )
        events = await _harness_events(store, harness_turn) if harness_turn else []
        return harness_turn_timing(
            turn_id=turn.id,
            status=str(turn.status.value),
            complete=complete,
            started_at=started_at,
            ended_at=ended_at,
            queued_at=turn.queued_at,
            admitted_at=turn.admitted_at,
            harness_started_at=harness_turn.started_at if harness_turn else None,
            harness_completed_at=harness_turn.completed_at if harness_turn else None,
            events=events,
            harness_kind=(
                await _harness_kind(store, harness_turn) if harness_turn else None
            ),
        )
    metadata = message.metadata if message is not None else {}
    steps = metadata.get(_WORK_STEPS_KEY) or turn.request_snapshot.get(_WORK_STEPS_KEY)
    if tool_call_ids is None:
        tool_call_ids = await turn_tool_call_ids(store, turn)
    spans, approvals = await _tool_calls(store, list(dict.fromkeys(tool_call_ids)))
    answer = metadata.get(ANSWER_TIMING_KEY)
    return provider_turn_timing(
        turn_id=turn.id,
        status=str(turn.status.value),
        complete=complete,
        started_at=started_at,
        ended_at=ended_at,
        queued_at=turn.queued_at,
        admitted_at=turn.admitted_at,
        work_steps=[step for step in steps or [] if isinstance(step, dict)],
        tool_calls=spans,
        approvals=approvals,
        answer_timing=answer if isinstance(answer, dict) else None,
    )


async def message_turn(
    store: NebulaStore, session_id: str, message_id: str
) -> ChatTurn:
    """The chat turn whose answer is ``message_id`` in ``session_id``."""

    message: ChatMessage = await store.get(ChatMessage, message_id)
    if message.session_id != session_id:
        raise NotFoundError(f"message {message_id} is not in session {session_id}")
    turn_id = message.metadata.get("chat_turn_id")
    if not isinstance(turn_id, str):
        harness_turn_id = message.metadata.get("harness_turn_id")
        harness_turn: HarnessTurn | None = (
            await _get(store, HarnessTurn, harness_turn_id)
            if isinstance(harness_turn_id, str)
            else None
        )
        turn_id = harness_turn.chat_turn_id if harness_turn else None
    if not isinstance(turn_id, str):
        raise NotFoundError(f"message {message_id} has no chat turn")
    return await store.get(ChatTurn, turn_id)


async def recent_turn_timings(
    store: NebulaStore,
    *,
    limit: int = 50,
    engagement_id: str | None = None,
) -> dict[str, Any]:
    """The p50/p95/max breakdown of the newest ``limit`` finished turns."""

    turns: list[ChatTurn] = await store.find_entities(
        ChatTurn,
        {"status": [status.value for status in TERMINAL_STATUSES]},
        engagement_id=engagement_id,
        limit=limit,
        newest_first=True,
    )
    timings = [await chat_turn_timing(store, turn) for turn in turns]
    return summarize_turns(timings)
