"""Settle the tool calls a harness turn left open when its process died.

A gateway call writes its ledger row when it starts and again when it ends. A
Core or project worker that stops in between leaves the row ``running``. The
turn itself is settled at the next startup, but the row would stay open for
good: the chat shows a call that is still running, and every later deployment
waits for it before it can move the project.

Such a call is closed as cancelled with an unknown outcome. Core cannot know
whether it took effect, so the record never says that it did not.

Only a call that cannot be running any more is touched:

- its turn has ended, no producer of it runs in this process, and the turn was
  created before the current owner of the project. That owner took the project
  over from a process that had ended or released it, so nothing else runs it;
- a command that still runs keeps its call open. The command's own record
  settles it.

Startup only chooses the calls, with a few reads whatever the history holds.
Closing them runs after startup, in small transactions. Until a row is closed
it still reads ``running``, so a deployment that asks meanwhile waits for it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Iterator
from typing import Any

from sqlalchemy import select

from .database import EntityRow
from .diagnostics import record_caught_exception
from .domain import (
    ChatTurn,
    CommandExecution,
    CommandExecutionStatus,
    HarnessTurn,
    HarnessTurnStatus,
    ToolCall,
    ToolCallStatus,
    utc_now,
)
from .execution_scope import current_execution_lease
from .harness_startup_scope import _held_by_this_process
from .storage import NotFoundError, revise_latest

OPEN_CALL_STATUSES = (
    ToolCallStatus.PROPOSED,
    ToolCallStatus.WAITING_APPROVAL,
    ToolCallStatus.APPROVED,
    ToolCallStatus.RUNNING,
)
# Calls closed in one transaction. A project worker's transactions queue on its
# ownership row, so other work gets its turn after each.
SETTLE_BATCH = 20
_READ_CHUNK = 500
_ENDED_TURNS = frozenset(
    {
        HarnessTurnStatus.COMPLETE,
        HarnessTurnStatus.CANCELLED,
        HarnessTurnStatus.FAILED,
        HarnessTurnStatus.INTERRUPTED,
    }
)
OUTCOME_UNKNOWN = (
    "Outcome unknown: the response ended before this call was recorded as "
    "finished. It may have taken effect; check before repeating it."
)
NEVER_DECIDED = "The response ended before this request was decided or started."


def _chunks(values: Iterable[str]) -> Iterator[list[str]]:
    items = sorted(values)
    for start in range(0, len(items), _READ_CHUNK):
        yield items[start : start + _READ_CHUNK]


async def _turn_ids_of_unlinked(session: Any, chat_turn_ids: set[str]) -> dict:
    """The harness turn of each chat turn, for calls saved before their link."""

    found: dict[str, str] = {}
    for chunk in _chunks(chat_turn_ids):
        for chat_turn_id, turn_id in await session.execute(
            select(
                EntityRow.id, EntityRow.payload["harness_turn_id"].as_string()
            ).where(EntityRow.kind == ChatTurn.entity_kind, EntityRow.id.in_(chunk))
        ):
            if turn_id:
                found[chat_turn_id] = turn_id
    return found


async def calls_left_open(service: Any) -> list[str]:
    """The open calls whose ended turn an earlier owner created, oldest first."""

    store = service.store
    lease = current_execution_lease()
    calls = (
        select(
            EntityRow.id,
            EntityRow.tool_call_harness_turn_id,
            EntityRow.payload["chat_turn_id"].as_string(),
        )
        .where(
            EntityRow.kind == ToolCall.entity_kind,
            EntityRow.tool_call_status.in_([item.value for item in OPEN_CALL_STATUSES]),
        )
        .order_by(EntityRow.created_at, EntityRow.id)
    )
    if lease is not None:
        calls = calls.where(EntityRow.engagement_id == lease.project_id)
    with store.database.read_only():
        async with store.database.session() as session:
            rows = (await session.execute(calls)).all()
            links = await _turn_ids_of_unlinked(
                session, {owner for _id, turn, owner in rows if owner and not turn}
            )
            turn_of = {
                call_id: turn_id or links.get(owner or "")
                for call_id, turn_id, owner in rows
            }
            dead: set[str] = set()
            for chunk in _chunks({turn_id for turn_id in turn_of.values() if turn_id}):
                for turn_id, status, token in await session.execute(
                    select(
                        EntityRow.id,
                        EntityRow.payload["status"].as_string(),
                        EntityRow.payload["created_fencing_token"].as_integer(),
                    ).where(
                        EntityRow.kind == HarnessTurn.entity_kind,
                        EntityRow.id.in_(chunk),
                    )
                ):
                    if (
                        status in _ENDED_TURNS
                        and not _held_by_this_process(service, turn_id)
                        and (
                            lease is None
                            or token is None
                            or token < lease.fencing_token
                        )
                    ):
                        dead.add(turn_id)
    return [call_id for call_id, turn_id in turn_of.items() if turn_id in dead]


async def _calls_of_running_commands(store: Any, engagement_id: str | None) -> set[str]:
    """Read once: asking per call scans every command of the project each time."""

    call_id = EntityRow.payload["metadata"]["tool_call_id"].as_string()
    statement = select(call_id).where(
        EntityRow.kind == CommandExecution.entity_kind,
        EntityRow.payload["status"].as_string() == CommandExecutionStatus.RUNNING.value,
    )
    if engagement_id is not None:
        statement = statement.where(EntityRow.engagement_id == engagement_id)
    with store.database.read_only():
        async with store.database.session() as session:
            return {item for item in await session.scalars(statement) if item}


def _closed(latest: ToolCall) -> dict[str, Any] | None:
    if latest.status not in OPEN_CALL_STATUSES:
        return None
    # An undecided request never reached its tool. An approved one may have:
    # the vendor can start it as soon as it has the decision.
    undecided = latest.started_at is None and latest.status in {
        ToolCallStatus.PROPOSED,
        ToolCallStatus.WAITING_APPROVAL,
    }
    return {
        "status": ToolCallStatus.CANCELLED,
        "error": NEVER_DECIDED if undecided else OUTCOME_UNKNOWN,
        "completed_at": utc_now(),
    }


async def _close_batch(store: Any, call_ids: list[str]) -> int:
    calls = await store.get_many(ToolCall, call_ids)
    closed = 0
    async with store.transaction() as transaction:
        for call in calls.values():
            changes = _closed(call)
            if changes is not None:
                await transaction.update(
                    ToolCall, call.id, changes, expected_revision=call.revision
                )
                closed += 1
    return closed


async def close_calls(
    store: Any, call_ids: list[str], *, engagement_id: str | None = None
) -> int:
    """Close these calls, except those whose command still runs."""

    if not call_ids:
        return 0
    running = await _calls_of_running_commands(store, engagement_id)
    due = [call_id for call_id in call_ids if call_id not in running]
    closed = 0
    for start in range(0, len(due), SETTLE_BATCH):
        batch = due[start : start + SETTLE_BATCH]
        try:
            closed += await _close_batch(store, batch)
        except Exception:  # diagnostic-expected: one changed or unreadable call fails its batch; each is tried alone and recorded
            for call_id in batch:
                try:
                    await revise_latest(store, ToolCall, call_id, _closed)
                    closed += 1
                except (
                    NotFoundError
                ):  # diagnostic-expected: deleted with its conversation
                    continue
                except Exception as exc:
                    _record(exc, call_id)
        await asyncio.sleep(0)
    return closed


async def close_calls_after_startup(service: Any, call_ids: list[str]) -> None:
    complete = getattr(service, "startup_complete", None)
    if complete is not None:
        await complete.wait()
    lease = current_execution_lease()
    await close_calls(
        service.store,
        call_ids,
        engagement_id=lease.project_id if lease is not None else None,
    )


async def settle_calls_of_stopped_turn(service: Any, turn_id: str) -> None:
    """At a planned stop: close the open calls of a turn this process ended."""

    store = service.store
    turn = await store.get(HarnessTurn, turn_id)
    if turn.status not in _ENDED_TURNS:
        return
    statuses = [status.value for status in OPEN_CALL_STATUSES]
    calls = await store.list_harness_turn_tool_calls(
        turn.id, engagement_id=turn.engagement_id, statuses=statuses
    )
    if turn.chat_turn_id:
        calls += await store.find_entities(
            ToolCall,
            {"chat_turn_id": turn.chat_turn_id, "status": statuses},
            engagement_id=turn.engagement_id,
        )
    await close_calls(
        store,
        list(dict.fromkeys(call.id for call in calls)),
        engagement_id=turn.engagement_id,
    )


def _record(exc: Exception, call_id: str) -> None:
    record_caught_exception(
        "harnesses",
        "harnesses.ended_turn_call_not_settled",
        "A tool call of an ended harness turn could not be closed; the next startup retries.",
        exc,
        stage="tool-call-settlement",
        metadata={"entity_type": "tool_call", "entity_id": call_id},
    )
