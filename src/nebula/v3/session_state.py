"""Derived session display state. Decisions are not execution progress.

Only a display watermark is persisted here; observing state never changes a
decision, a turn, a command or a policy. The watermark advances for semantic
changes, including expiry, deletion and connection transitions without a write
to the underlying entity, and is independent of the wall clock.
"""

import hashlib
import json
from datetime import timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .stored_entities import decode_stored
from .chat_turn_headers import ChatTurnHeader, session_turn_headers
from .database import EntityRow, OperationEventRow, SessionProjectionRow
from .domain import (
    Approval,
    ChatSession,
    ChatTurn,
    HarnessInteraction,
    HarnessProfile,
    HarnessTurn,
    utc_now,
)
from .chat_subagents import core_resumes_interrupted_turn
from .storage import NebulaStore, NotFoundError

TERMINAL = {"complete", "failed", "cancelled", "interrupted"}


def _recovery_pending(turn: ChatTurnHeader) -> bool:
    """An interrupted turn that still blocks its conversation.

    ``pending-turn`` keeps it as the conversation's active turn until Core
    resumes it or the operator stops it, so the snapshot must not call it
    finished: it is busy, and stopping it is the operator's way out.
    """

    if turn.status != "interrupted":
        return False
    return turn.recovery_required or turn.automatic_retry_pending


async def session_state(
    store: NebulaStore, session: ChatSession, runtime=None
) -> dict[str, Any]:
    # Most callers poll an unchanged snapshot. Keep that common path read-only so
    # it does not queue behind (or block) harness event writes in SQLite, nor
    # behind the project's writers in an execution worker. Only this block is
    # read-only: the watermark write below keeps the writer path.
    with store.database.read_only():
        async with store.database.session() as database:
            projected = await _project(database, session.id, runtime)
            digest = hashlib.sha256(
                json.dumps(projected, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            cached = await database.get(SessionProjectionRow, session.id)
            if cached is not None and cached.digest == digest:
                projected["revision"] = cached.revision
                return projected

    # Serialize the snapshot and watermark together. SQLite uses BEGIN IMMEDIATE;
    # PostgreSQL uses the existing per-key transaction advisory-lock boundary.
    # Always reread the selected session, never assign a new revision to stale
    # caller state. Competing readers of unchanged state share one revision.
    async with store.database.connection() as connection:
        (await store._begin_run_write(connection, f"session-state:{session.id}"))
        try:
            async with AsyncSession(bind=connection) as database:
                # Re-project after acquiring the lock: another reader may have
                # assigned the revision while this request was waiting.
                projected = await _project(database, session.id, runtime)
                digest = hashlib.sha256(
                    json.dumps(
                        projected, sort_keys=True, separators=(",", ":")
                    ).encode()
                ).hexdigest()
                cached = await database.get(SessionProjectionRow, session.id)
                if cached is None:
                    cached = SessionProjectionRow(
                        session_id=session.id, revision=1, digest=digest
                    )
                    database.add(cached)
                elif cached.digest != digest:
                    cached.revision += 1
                    cached.digest = digest
                (await database.flush())
                projected["revision"] = cached.revision
            (await connection.commit())
            return projected
        except BaseException:
            (await connection.rollback())
            raise


async def session_projection(
    store: NebulaStore, session: ChatSession
) -> dict[str, Any]:
    """Pure view for catch-up: no connection observation or cached-state writes."""
    async with store.database.session() as database:
        return await _project(database, session.id)


async def _session_approvals(
    database: AsyncSession,
    session: ChatSession,
    turn_ids: list[str],
    approval_ids: list[str],
) -> list[Approval]:
    """This conversation's approvals, found through indexed columns only.

    Approvals record their conversation in the indexed ``chat_session_id``
    projection. A turn also names its own approval by id. Only an approval
    written without a conversation needs its ``chat_turn_id`` read from JSON,
    and that scan is limited to those rows instead of the whole project.
    """

    statements = [
        select(EntityRow).where(
            EntityRow.kind == Approval.entity_kind,
            EntityRow.chat_session_id == session.id,
        )
    ]
    if approval_ids:
        statements.append(
            select(EntityRow).where(
                EntityRow.kind == Approval.entity_kind,
                EntityRow.id.in_(approval_ids),
            )
        )
    if turn_ids:
        statements.append(
            select(EntityRow).where(
                EntityRow.kind == Approval.entity_kind,
                EntityRow.chat_session_id.is_(None),
                EntityRow.engagement_id == session.engagement_id,
                EntityRow.payload["chat_turn_id"].as_string().in_(turn_ids),
            )
        )
    found: dict[str, Approval] = {}
    for statement in statements:
        for row in await database.scalars(statement):
            if row.id not in found and row.engagement_id == session.engagement_id:
                found[row.id] = decode_stored(Approval, row.payload)
    return list(found.values())


async def _project(
    database: AsyncSession, session_id: str, runtime=None
) -> dict[str, Any]:
    row = await database.get(EntityRow, session_id)
    if row is None or row.kind != ChatSession.entity_kind:
        raise NotFoundError(f"chat session not found: {session_id}")
    session = decode_stored(ChatSession, row.payload)
    # The read uses the same transaction as the cached watermark assignment.
    # Turn rows hold whole tool histories; this poll needs only their status
    # fields, which revision-keyed headers provide without parsing payloads.
    turns = [
        item
        for item in (await session_turn_headers(database, session.id))
        if item.engagement_id == session.engagement_id
    ]
    turn_ids = [turn.id for turn in turns]
    approvals = await _session_approvals(
        database,
        session,
        turn_ids,
        [turn.approval_id for turn in turns if turn.approval_id],
    )
    questions = [
        decode_stored(HarnessInteraction, row.payload)
        for row in (
            await database.scalars(
                select(EntityRow).where(
                    EntityRow.kind == HarnessInteraction.entity_kind,
                    EntityRow.engagement_id == session.engagement_id,
                    EntityRow.chat_session_id == session.id,
                )
            )
        )
    ]
    harnesses = {
        row.id: decode_stored(HarnessTurn, row.payload)
        for row in (
            await database.scalars(
                select(EntityRow).where(
                    EntityRow.kind == HarnessTurn.entity_kind,
                    EntityRow.engagement_id == session.engagement_id,
                    EntityRow.id.in_(
                        [item.harness_turn_id for item in turns if item.harness_turn_id]
                    ),
                )
            )
        )
    }
    active_ids = {
        item.id
        for item in turns
        if (item.status not in TERMINAL or _recovery_pending(item))
        and (
            item.harness_turn_id not in harnesses
            or harnesses[item.harness_turn_id].status.value not in TERMINAL
        )
    }
    turn = next(
        (item for item in reversed(turns) if item.id in active_ids),
        turns[0] if turns else None,
    )
    harness = (
        harnesses.get(turn.harness_turn_id) if turn and turn.harness_turn_id else None
    )

    active_harness = {item.harness_turn_id for item in turns if item.id in active_ids}
    pending: list[dict[str, Any]] = []
    now = utc_now()
    for approval in approvals:
        owner_id = approval.chat_turn_id or next(
            (item.id for item in turns if item.approval_id == approval.id), None
        )
        if (
            owner_id in active_ids
            and approval.status.value == "pending"
            and (approval.expires_at is None or approval.expires_at > now)
        ):
            pending.append(
                {
                    "id": approval.id,
                    "turn_id": owner_id,
                    "kind": "approval",
                    "text": "Review the requested action",
                    "at": approval.updated_at.isoformat(),
                }
            )
    for question in questions:
        if (
            question.status.value == "pending"
            and question.harness_turn_id in active_harness
        ):
            owner_id = next(
                (
                    item.id
                    for item in turns
                    if item.harness_turn_id == question.harness_turn_id
                ),
                None,
            )
            pending.append(
                {
                    "id": question.id,
                    "turn_id": owner_id,
                    "kind": "input",
                    "text": "A secret answer is required"
                    if question.contains_secret
                    else question.prompt,
                    "at": question.updated_at.isoformat(),
                }
            )
    pending.sort(key=lambda item: (item["at"], item["id"]))
    decisions: list[dict[str, Any]] = [
        {
            "approval_id": item.id,
            "status": item.status.value,
            "continuation": item.continuation.model_dump(mode="json")
            if item.continuation
            else None,
        }
        for item in sorted(approvals, key=lambda item: item.id)
        if item.status.value != "pending"
        and turn
        and (item.chat_turn_id == turn.id or item.id == turn.approval_id)
    ]
    for decision in decisions:
        continuation = decision["continuation"]
        after_sequence = (
            continuation.get("progress_after_sequence") if continuation else None
        )
        sequence = None
        if (
            continuation
            and after_sequence is not None
            and continuation["status"] == "delivered"
            and continuation.get("adapter_status", "not_required")
            in {"not_required", "sent"}
        ):
            # Read the immutable ledger, not a running reservation or the
            # callback that released an approval waiter. Use the first observed
            # activity so later output chunks do not churn display revisions.
            sequence = await database.scalar(
                select(func.min(OperationEventRow.sequence)).where(
                    OperationEventRow.operation_id == continuation["harness_turn_id"],
                    OperationEventRow.operation_kind == "harness_turn",
                    OperationEventRow.sequence > after_sequence,
                    OperationEventRow.event_type.in_(
                        {
                            "harness.message_delta",
                            "harness.completed",
                            "harness.tool_started",
                            "harness.tool_completed",
                        }
                    ),
                )
            )
        decision["progress"] = "observed" if sequence is not None else "not_observed"
        decision["progress_sequence"] = sequence
    execution = turn.status if turn else "idle"
    if turn and _recovery_pending(turn):
        # Only an interrupted turn needs its full recovery record read.
        interrupted = await database.get(EntityRow, turn.id)
        resumes = interrupted is not None and core_resumes_interrupted_turn(
            decode_stored(ChatTurn, interrupted.payload)
        )
        execution = "recovering" if resumes else "needs_stop"
    if harness and execution not in TERMINAL:
        execution = harness.status.value
    execution = {"routing": "running"}.get(execution, execution)
    if execution not in TERMINAL and pending:
        execution = "waiting_approval"
    elif execution == "waiting_approval":
        execution = "continuing" if decisions else "status_unavailable"
    elif execution == "running" and any(
        item["progress"] == "not_observed" for item in decisions
    ):
        execution = "continuing"
    if execution not in TERMINAL and any(
        item["continuation"]
        and (
            item["continuation"]["status"] == "failed"
            or item["continuation"].get("adapter_status") in {"failed", "unknown"}
        )
        for item in decisions
    ):
        execution = "interrupted"
    detail = {
        "idle": "Ready for your next message.",
        "running": "Working.",
        "queued": "Waiting to start.",
        "waiting_approval": "Review the pending action to continue.",
        "continuing": "Decision recorded; waiting for execution progress.",
        "status_unavailable": "The response is paused, but no actionable request is available. Check status or stop waiting.",
        "complete": "Response complete.",
        "cancelled": "Response stopped.",
        "interrupted": "Response interrupted. No work was replayed; start a new response.",
        "recovering": "Core is resuming this interrupted response.",
        "needs_stop": "Response interrupted and will not resume automatically. Stop it to continue.",
        "failed": "Response failed. Review the saved error before retrying.",
    }.get(execution, "Checking response status.")
    busy = execution not in TERMINAL and execution != "idle"
    can_stop = busy
    if session.harness_profile_id:
        profile_row = await database.get(EntityRow, session.harness_profile_id)
        profile = (
            decode_stored(HarnessProfile, profile_row.payload)
            if profile_row and profile_row.kind == HarnessProfile.entity_kind
            else None
        )
        can_stop = bool(busy and profile and profile.capabilities.interruption)
    # An idle but open harness transport is not disconnected. This observation
    # deliberately says nothing about the browser's connection to Core.
    connection = (
        runtime.connection_state(session.harness_session_id)
        if runtime and session.harness_session_id
        else "unknown"
    )
    # When the harness last reported anything for a turn that is still open,
    # so an operator can tell a working turn from one that went quiet. Core
    # adds no idle timeout: a vendor can legitimately be silent for long.
    last_progress_at = None
    if harness and execution not in TERMINAL:
        latest = await database.scalar(
            select(OperationEventRow.occurred_at)
            .where(
                OperationEventRow.operation_id == harness.id,
                OperationEventRow.operation_kind == "harness_turn",
                OperationEventRow.event_type != "harness.status",
            )
            .order_by(OperationEventRow.sequence.desc())
            .limit(1)
        )
        progressed = latest or harness.started_at or harness.created_at
        if progressed is not None and progressed.tzinfo is None:
            # SQLite returns the stored UTC time without its zone.
            progressed = progressed.replace(tzinfo=timezone.utc)
        last_progress_at = progressed.isoformat() if progressed else None
    elif turn and turn.backend == "provider" and execution not in TERMINAL:
        # A provider turn writes its row at every step it saves (a tool
        # result, a wait, a recovery), so its last write is its last durable
        # progress. A parked wait that stopped moving shows its age here.
        progressed = turn.updated_at
        if progressed.tzinfo is None:
            progressed = progressed.replace(tzinfo=timezone.utc)
        last_progress_at = progressed.isoformat()
    return {
        "schema": "nebula.session-state/v1",
        "session_id": session.id,
        "turn_id": turn.id if turn else None,
        "harness_turn_id": harness.id if harness else None,
        "execution": execution,
        "pending": pending,
        "decisions": decisions,
        "busy": busy,
        "detail": detail,
        "connection": connection,
        "connection_scope": "harness_transport",
        "last_progress_at": last_progress_at,
        "actions": [
            "check_status",
            *(["review"] if pending else []),
            *(["stop"] if can_stop else []),
        ],
    }
