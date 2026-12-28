"""Validated repositories and the durable append-only run-event ledger."""

from __future__ import annotations

from typing import AsyncIterator, Awaitable

from .advisory_keys import per_id_key
from .diagnostics import record_caught_exception
from .async_utils import call_async, finish_cleanup
from .query_predicates import (
    OPEN_CLAIM_ROWS,
    open_claim_row,
    payload_key_text,
    TOOL_CALL_CHAT_TURN_KEY,
    WORK_UPDATE_KEYS,
    payload_lookup,
    tool_call_chat_turn,
    work_update_lookup,
    visible_harness_chat_title,
)
from .turn_incarnation import stamp_creating_incarnation

import asyncio

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
    TypeVar,
    cast,
)
from uuid import uuid4

if TYPE_CHECKING:
    from .application_model.service import ApplicationModelService
    from .runtime_switching import RuntimeSwitchService

from pydantic import ValidationError
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Numeric,
    Select,
    String,
    and_,
    bindparam,
    case,
    cast as sql_cast,
    delete,
    exists,
    false,
    func,
    insert,
    literal,
    not_,
    or_,
    select,
    text,
    tuple_,
    type_coerce,
    update,
    true,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from .database import (
    ChatTurnCheckpointRow,
    ChatTurnStepEventRow,
    Database,
    EntityRow,
    OpenContainerTerminalRow,
    OperationEventRow,
    ProjectOwnershipRow,
    ProviderTurnQueueRow,
    ProviderToolManifestRow,
    RunBudgetCounterRow,
    RunEventRow,
    SearchDocumentRow,
)
from .deployment_protocol import RESERVED_PROJECT_IDS
from .linked_memory_deletion import (
    delete_chat_linked_memory,
    delete_project_linked_memory,
)
from .nul_text import stored_payload_equals
from .stored_entities import (
    decode_stored,
    dump_with_unknown,
    validate_update,
)
from .chat_deletion import (
    CHAT_RECORD_BATCH,
    DEFERRED_CHAT_KINDS,
    SETTLED_TOOL_CALLS,
)
from .event_history import (
    EVENT_OWNER_ENTITY_KINDS,
    RUN_EVENT_OWNER_KINDS,
    EventHistoryPurger,
)
from .domain import (
    AgentAttempt,
    AgentRun,
    Approval,
    Artifact,
    ButlerRecoveryCase,
    ChatDeletion,
    ChatGoal,
    ChatMessage,
    ChatQueue,
    ChatSession,
    ChatSubagentMessage,
    ChatSubagent,
    ChatSubagentStatus,
    ChatTurn,
    ChatTurnStatus,
    ContextOwnerType,
    ContextSnapshot,
    ENTITY_MODEL_BY_KIND,
    Engagement,
    Entity,
    HarnessInteraction,
    HarnessTurn,
    McpServerProfile,
    OperationEvent,
    RunBackend,
    ToolCall,
    ToolCallOrigin,
    ToolCallStatus,
    RunEvent,
    ScopePolicy,
    WorkItem,
    WorkUpdate,
    entity_engagement_id,
    message_is_replaced,
    utc_now,
)

EntityT = TypeVar("EntityT", bound=Entity)


@dataclass(frozen=True, slots=True)
class ChatTurnStatusRow:
    """The fields needed to identify a turn in live agent lists."""

    id: str
    engagement_id: str
    session_id: str
    status: ChatTurnStatus
    recovery_visible: bool
    core_resume_pending: bool


@dataclass(frozen=True, slots=True)
class RunningChatCallTurn:
    """A running chat tool call and its turn's indexed fields.

    ``turn_revision`` and ``turn_status`` are None when the turn is gone;
    ``turn_status`` is also None for a turn written before its projection.
    """

    call_id: str
    turn_id: str
    turn_revision: int | None
    turn_status: str | None


@dataclass(frozen=True, slots=True)
class ChatSessionAgentRow:
    """The small conversation fields used by rosters and peer discovery."""

    id: str
    engagement_id: str
    title: str
    backend: str
    model: str
    metadata: dict[str, Any]


def _recovery_pending(payload: dict[str, Any]) -> bool:
    """An interrupted turn still blocks its conversation until recovery ends.

    Mirrors ``ChatService._turn_is_pending`` for a stored ``chat_turns`` row.
    """

    snapshot = payload.get("request_snapshot")
    recovery = snapshot.get("recovery") if isinstance(snapshot, dict) else None
    return isinstance(recovery, dict) and bool(
        recovery.get("required") or recovery.get("automatic_retry_pending")
    )


async def _delete_chat_turn_ledgers(session: AsyncSession, turn_ids: Any) -> None:
    """Remove the provider-history ledgers of the chat turns being deleted.

    Step events and checkpoints are append-only while their turn lives (the
    ORM refuses to update or delete a row), so replay stays deterministic.
    They are the conversation's private history: a bulk delete, like the
    messages and turns they replay, goes with the turn.
    """

    for table in (ChatTurnStepEventRow, ChatTurnCheckpointRow):
        (await session.execute(delete(table).where(table.turn_id.in_(turn_ids))))


def not_reserved_project() -> ColumnElement[bool]:
    """Exclude Core's own projects (``RESERVED_PROJECT_IDS``) from project rows.

    The Butler home project is a real project with its own worker, but it is
    Core's, not the operator's: project lists, counts, pickers, scans that pick
    "the first project" and search never see it. Reading it by id still works.
    """

    return EntityRow.id.not_in(sorted(RESERVED_PROJECT_IDS))


def not_temporary_chat_session() -> ColumnElement[bool]:
    """Exclude temporary popup and side-pane sessions from public chat rows.

    ``list_entities``, ``count``, ``overview`` and the federated search
    projection all share this definition so a temporary conversation is either
    hidden everywhere or nowhere.
    """

    return and_(
        func.coalesce(
            EntityRow.payload["metadata"]["temporary_assistant"].as_boolean(),
            False,
        ).is_(False),
        func.coalesce(
            EntityRow.payload["metadata"]["side_chat"].as_boolean(),
            False,
        ).is_(False),
    )


def _check_model_update(model):
    if model.entity_kind.startswith("application_model_"):
        raise ValueError("Experimental application-model records are retired")


class StorageError(RuntimeError):
    pass


class NotFoundError(StorageError):
    pass


# Storage rows that belong to a project only through their source.
_SOURCE_OWNED_STORAGE_KINDS = (
    "storage_devices",
    "storage_volumes",
    "storage_incidents",
    "storage_event_receipts",
    "storage_dispatches",
    "storage_actions",
)


class ConflictError(StorageError):
    pass


async def has_running_subagent_descendant(
    session: AsyncSession, project_id: str, session_id: str
) -> bool:
    """Walk one conversation's descendants without hydrating their payloads."""
    status = EntityRow.payload["status"].as_string()
    child_session = EntityRow.payload["child_session_id"].as_string()
    parent_session = EntityRow.payload["parent_session_id"].as_string()
    generation, seen = [session_id], {session_id}
    while generation:
        parents, generation = generation, []
        # Keep SQLite's bind count bounded for a wide generation.
        for start in range(0, len(parents), 500):
            rows = await session.execute(
                select(status, child_session).where(
                    EntityRow.kind == ChatSubagent.entity_kind,
                    EntityRow.engagement_id == project_id,
                    parent_session.in_(parents[start : start + 500]),
                )
            )
            for child_status, child_id in rows:
                if child_status in (None, ChatSubagentStatus.RUNNING):
                    # A saved record that predates explicit status defaults to running.
                    return True
                if not child_id or child_id in seen:
                    raise ConflictError("subagent descendant chain is invalid")
                seen.add(child_id)
                generation.append(child_id)
    return False


class ModelSafeConflict(ConflictError):
    """A conflict whose message Core authored for the agent that caused it.

    Ordinary ``ConflictError`` text may name private records, so the model is
    shown a fixed explanation instead. Raise this type when the message is
    built only from Core-owned wording and values the caller itself supplied
    (such as the id of a reference it passed), so the agent learns exactly
    which input to correct. ``next_action`` is the model-facing recovery step
    and ``field`` names the offending argument, if any.
    """

    def __init__(
        self, message: str, *, next_action: str, field: str | None = None
    ) -> None:
        super().__init__(message)
        self.next_action = next_action
        self.field = field


class RevisionConflict(ConflictError):
    """The record changed after the writer read the revision it expected.

    Rereading the record and planning the change again can resolve it, as
    ``revise_latest`` does for bookkeeping; any other conflict cannot.
    """


def revision_conflict(
    kind: str, record_id: str, expected: int | None, found: int | None
) -> ConflictError:
    """A revision conflict that names the record whose revision moved.

    Only the record's kind and id are named, never its content, so a report
    such as "revision conflict on chat_sessions <id>: expected 17, found 18"
    points at the write that lost. The leading words and the "expected N,
    found M" part are what clients recognize.
    """

    return RevisionConflict(
        f"revision conflict on {kind} {record_id}: expected {expected}, found {found}"
    )


class ProjectWorkerClosing(ConflictError):
    """The project's worker is being retired; the write belongs to its next one."""


class CorruptRecordError(StorageError):
    pass


# Bookkeeping writers on one busy record, such as a running turn's tool
# recorders, rarely collide more than once in a row.
REVISE_ATTEMPTS = 5


def _next_updated_at(payload: Mapping[str, Any]) -> datetime:
    """Now, but never before the record was created.

    A clock set back would otherwise make a record saved just before it
    impossible to update until the clock caught up.
    """

    now = utc_now()
    created = payload.get("created_at")
    if isinstance(created, str):
        try:
            created = datetime.fromisoformat(created)
        except ValueError:  # diagnostic-expected: validation reports the stored value
            return now
    if not isinstance(created, datetime) or created.tzinfo is None:
        return now
    return max(now, created)


async def revise_latest(
    store: Any,
    model: type[EntityT],
    entity_id: str,
    plan: Callable[[EntityT], Mapping[str, Any] | None],
    *,
    attempts: int = REVISE_ATTEMPTS,
    locked_fallback: bool = True,
) -> EntityT:
    """Save ``plan(latest)`` on the newest revision of one record.

    For bookkeeping that several writers add to one record at nearly the same
    time, such as a running turn's tool ids and counters. ``plan`` receives
    the newest saved record and returns the changes to save, derived from
    that record (append, increment, merge) and never from an older read, or
    ``None`` when nothing needs saving. A write that loses to another writer
    reads the record again and plans again, so the other writer's fields are
    kept. Only the plan is repeated, never the work it records. The revision
    check stays. After ``attempts`` losses, a short transaction locks the
    current record and plans once more. Only bookkeeping runs under that lock,
    never the external effect. Callers may disable that final locked attempt.
    Returns the saved, or unchanged, record.
    """

    for attempt in range(1, attempts + 1):
        current = await store.get(model, entity_id)
        changes = plan(current)
        if not changes:
            return current
        try:
            return await store.update(
                model, entity_id, dict(changes), expected_revision=current.revision
            )
        except RevisionConflict:  # diagnostic-expected: another writer saved first; plan again on its revision, the last loss reaches the caller
            if attempt == attempts:
                if not locked_fallback:
                    raise
                break
            await asyncio.sleep(0)
    if attempts < 1:
        raise ValueError("revise_latest needs at least one attempt")
    async with store.transaction(immediate=True) as transaction:
        # Preserve execution-worker lock ordering: shared authority before
        # entity row locks. Project-local normal writes never take this path.
        await transaction.lock_shared_rows()
        current = await transaction.get_locked(model, entity_id)
        changes = plan(current)
        if not changes:
            return current
        return await transaction.update(
            model, entity_id, dict(changes), expected_revision=current.revision
        )


class RunBudgetExceededError(StorageError):
    pass


def _dump_entity(entity: Entity) -> dict[str, Any]:
    # A new row never inherits keys another row was read with, even when the
    # entity is a copy of one; only a rewrite of that row restores them.
    return entity.model_dump(mode="json")


_AUTOMATION_ENTITY_KINDS = frozenset(
    {
        "browser_automation_leases",
        "browser_commands",
        "browser_proxy_rules",
    }
)

_CHAT_SESSION_ID_ENTITY_KINDS = frozenset(
    {
        "butler_agent_reports",
        "butler_goal_watches",
        "butler_monitors",
        "chat_bookmarks",
        "chat_decisions",
        "chat_goals",
        "chat_messages",
        "chat_queues",
        "chat_task_plans",
        "chat_plan_directives",
        "chat_read_cursors",
        "chat_schedules",
        "chat_snapshot_parts",
        "chat_turns",
        "chat_working_notes",
    }
)

_CHAT_SESSION_REFERENCE_ENTITY_KINDS = frozenset(
    {
        "approvals",
        "harness_interactions",
        "harness_turns",
        "native_checkpoints",
        "native_hook_executions",
        "tool_calls",
        "workspace_provenance_observations",
    }
)


def _automation_lookup_fields(entity: Entity) -> dict[str, Any]:
    """Return indexed projections for the run-scoped browser entity family."""

    if entity.entity_kind not in _AUTOMATION_ENTITY_KINDS:
        return {}
    status = getattr(entity, "status", None)
    return {
        "automation_run_id": getattr(entity, "run_id", None),
        "automation_session_id": getattr(entity, "session_id", None),
        "automation_status": getattr(status, "value", status),
        "automation_expires_at": getattr(entity, "expires_at", None),
    }


def _chat_lookup_fields(entity: Entity) -> dict[str, Any]:
    """Return the indexed exact-conversation projection for known chat records."""

    if entity.entity_kind in _CHAT_SESSION_ID_ENTITY_KINDS:
        return {"chat_session_id": getattr(entity, "session_id", None)}
    if entity.entity_kind in _CHAT_SESSION_REFERENCE_ENTITY_KINDS:
        return {"chat_session_id": getattr(entity, "chat_session_id", None)}
    return {}


def _entity_lookup_fields(entity: Entity) -> dict[str, Any]:
    """Return every denormalized lookup field maintained for an entity row."""

    fields = {**_automation_lookup_fields(entity), **_chat_lookup_fields(entity)}
    if isinstance(entity, (ChatSession, AgentRun, HarnessTurn)):
        fields["harness_session_id"] = entity.harness_session_id
    if isinstance(entity, ChatSession):
        pending = entity.metadata.get("pending_runtime_switch")
        state = pending.get("status") if isinstance(pending, dict) else None
        fields["runtime_switch_status"] = state if isinstance(state, str) else None
    if isinstance(entity, ChatTurn):
        recovery_visible = (
            entity.status == ChatTurnStatus.INTERRUPTED
            and _recovery_pending({"request_snapshot": entity.request_snapshot})
        )
        if recovery_visible:
            from .chat_subagents import core_resumes_interrupted_turn

            core_resume_pending = core_resumes_interrupted_turn(entity)
        else:
            core_resume_pending = False
        fields.update(
            chat_turn_status=entity.status.value,
            chat_turn_recovery_visible=recovery_visible,
            chat_turn_core_resume_pending=core_resume_pending,
        )
    if isinstance(entity, Artifact):
        call_id = entity.metadata.get("tool_call_id")
        fields["artifact_tool_call_id"] = call_id if isinstance(call_id, str) else None
    elif isinstance(entity, ToolCall):
        turn_id = entity.metadata.get("harness_turn_id")
        fields.update(
            tool_call_status=entity.status.value,
            tool_call_origin=entity.origin.value,
            tool_call_harness_turn_id=turn_id if isinstance(turn_id, str) else None,
        )
    return fields


PayloadFilterValue = str | int | Sequence[str] | None


def _entity_order(newest_first: bool) -> tuple[Any, Any]:
    """Return the stable ``(created_at, id)`` ordering for entity pages."""

    if newest_first:
        return (EntityRow.created_at.desc(), EntityRow.id.desc())
    return (EntityRow.created_at, EntityRow.id)


def _row_to_entity(row: EntityRow, expected: type[EntityT] | None = None) -> EntityT:
    model = ENTITY_MODEL_BY_KIND.get(row.kind)
    if model is None:
        raise CorruptRecordError(f"unknown stored entity kind: {row.kind}")
    if expected is not None and model is not expected:
        raise CorruptRecordError(
            f"record {row.id} is {model.__name__}, expected {expected.__name__}"
        )
    try:
        return cast(EntityT, decode_stored(model, row.payload))
    except Exception as exc:
        record_caught_exception(
            "storage",
            "storage.storage.caught_failure_001",
            "A handled storage operation raised an exception.",
            exc,
            stage="storage",
        )
        raise CorruptRecordError(f"record {row.id} failed validation") from exc


# Records a long conversation read loads and validates per step; each step
# runs off the event loop.
HISTORY_PARTITION = 1000


def readable_entities(rows: Iterable[EntityRow], model: type[EntityT]) -> list[EntityT]:
    """``rows`` as ``model`` records, skipping and recording each that fails validation."""

    readable: list[EntityT] = []
    for row in rows:
        try:
            readable.append(_row_to_entity(row, model))
        except CorruptRecordError as exc:
            record_caught_exception(
                "storage",
                "storage.scan.skipped_unreadable_record",
                "A reference scan skipped a stored record that failed validation.",
                exc,
                stage="storage",
                metadata={"kind": row.kind, "entity_id": row.id},
            )
    return readable


class StoreTransaction:
    """A unit-of-work used when an operation must commit all entities together."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        # Deleted records whose event history goes once this unit commits.
        self.deleted_event_owners: list[str] = []
        self.chat_activity_changed = False
        self.chat_activity_session_ids: set[str] = set()
        # Follow-up queues written in this unit; their dispatcher wakes on commit.
        self.chat_queue_changed = False
        self.oversight_projects_changed: set[str] = set()
        self.provider_usage_profiles_changed: set[str] = set()
        self._locked_operation_streams: set[str] = set()

    def _runtime_activity(
        self, kind: str, entity_id: str, payload: Mapping[str, Any]
    ) -> None:
        if kind == "chat_sessions":
            self.chat_activity_session_ids.add(entity_id)
            return
        field = {
            "chat_turns": "session_id",
            "chat_goals": "session_id",
            "chat_queues": "session_id",
            "chat_subagents": "parent_session_id",
            "harness_turns": "chat_session_id",
        }.get(kind)
        session_id = payload.get(field) if field else None
        if isinstance(session_id, str) and session_id:
            self.chat_activity_session_ids.add(session_id)

    async def _guard_project_chat_start(self, engagement_id: str | None) -> None:
        """Serialize a new open chat against project worker retirement.

        Host writes use an ownership-row UPDATE in the same transaction as the
        chat write. Execution-scoped stores cannot mutate that host-owned row;
        their transaction already locks and validates owned rows, so they read
        the retirement hold under that lock instead. Projects without an
        ownership row remain unaffected for host writes.
        """
        if not engagement_id:
            return
        connection = await self.session.connection()
        sync_connection = connection.sync_connection
        if sync_connection is None:
            raise ConflictError(
                "The project chat transaction has no database connection."
            )
        execution_owned = sync_connection.info.get("execution_owned")
        if execution_owned is not None:
            retirement_requested = await self.session.scalar(
                select(ProjectOwnershipRow.retirement_requested).where(
                    ProjectOwnershipRow.project_id == engagement_id
                )
            )
            if retirement_requested is None:
                raise ConflictError(
                    "The execution worker no longer owns this project; retry chat creation after admission."
                )
            if retirement_requested:
                raise ProjectWorkerClosing(
                    "The project worker is closing; retry chat creation after retirement."
                )
            return
        result = await self.session.execute(
            update(ProjectOwnershipRow)
            .where(
                ProjectOwnershipRow.project_id == engagement_id,
                ProjectOwnershipRow.retirement_requested.is_(False),
            )
            .values(command_sequence=ProjectOwnershipRow.command_sequence)
        )
        if result.rowcount == 1:
            return
        owner_exists = await self.session.scalar(
            select(ProjectOwnershipRow.project_id).where(
                ProjectOwnershipRow.project_id == engagement_id
            )
        )
        if owner_exists is not None:
            raise ProjectWorkerClosing(
                "The project worker is closing; retry chat creation after retirement."
            )

    async def lock_shared_rows(self) -> bool:
        """Read rows every project shares as of the write this unit will make.

        Execution workers on PostgreSQL write those rows one transaction at a
        time across projects; this joins that order before reading them. True
        when this call took the lock, so rows read earlier may be stale. On
        SQLite, and for host or API connections, it does nothing.
        """

        connection = await self.session.connection()
        sync_connection = connection.sync_connection
        if (
            sync_connection is None
            or sync_connection.info.get("execution_owned") is None
            or sync_connection.info.get("execution_global_writes", True)
        ):
            return False
        from .execution_scope import lock_global_writes

        await connection.run_sync(lock_global_writes)
        return True

    async def _current_shared_row(self, row: EntityRow | None) -> EntityRow | None:
        """Read a shared row as of this unit's turn to write shared rows.

        Another project's worker may have changed it since this unit first
        loaded it, before the unit held the shared-row write order.
        """

        if row is None or row.engagement_id is not None:
            return row
        if row.kind == Engagement.entity_kind:
            return row
        connection = await self.session.connection()
        sync_connection = connection.sync_connection
        if (
            sync_connection is None
            or sync_connection.info.get("execution_owned") is None
            or connection.dialect.name != "postgresql"
        ):
            return row
        await self.lock_shared_rows()
        return await self.session.get(EntityRow, row.id, populate_existing=True)

    async def lock_operation_stream(self, operation_id: str) -> None:
        """Serialize project-event sequence assignment before goal row writes.

        SQLite serializes writers when the row update begins. PostgreSQL needs
        the same project advisory lock before updating a goal, since a parent
        stop may update child goals later in the same transaction.
        """

        if operation_id in self._locked_operation_streams:
            return
        if self.session.bind and self.session.bind.dialect.name == "postgresql":
            (
                await self.session.execute(
                    text(f"SELECT pg_advisory_xact_lock({per_id_key('operation_id')})"),
                    {"operation_id": f"operation:{operation_id}"},
                )
            )
        self._locked_operation_streams.add(operation_id)

    async def lock_project(self, engagement_id: str) -> Engagement:
        row = await self.session.get(EntityRow, engagement_id, with_for_update=True)
        if row is None or row.kind != Engagement.entity_kind:
            raise NotFoundError(f"engagements entity not found: {engagement_id}")
        return _row_to_entity(row, Engagement)

    async def assert_project_workspace(
        self, engagement_id: str, expected_path: str | None
    ) -> None:
        """Serialize work admission with a project folder relink.

        The caller must capture the folder before preparing work and commit its
        busy row in this transaction. A lock alone would admit a stale binding
        if the relink committed before this transaction began.
        """

        project = await self.lock_project(engagement_id)
        if project.workspace_path != expected_path:
            raise ConflictError(
                "Project workspace changed while preparing work; read the project and retry"
            )

    async def get_locked(self, model: type[EntityT], entity_id: str) -> EntityT:
        """Read a record's newest revision and lock it until this unit ends."""

        row = await self.session.scalar(
            select(EntityRow)
            .where(EntityRow.id == entity_id, EntityRow.kind == model.entity_kind)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise NotFoundError(f"{model.entity_kind} entity not found: {entity_id}")
        return _row_to_entity(row, model)

    async def add(self, entity: Entity) -> Entity:
        if isinstance(entity, ChatSession):
            await self._guard_project_chat_start(entity.engagement_id)
        stamp_creating_incarnation(entity)
        row = EntityRow(
            id=entity.id,
            kind=entity.entity_kind,
            engagement_id=entity_engagement_id(entity),
            revision=entity.revision,
            payload=_dump_entity(entity),
            **_entity_lookup_fields(entity),
            created_at=entity.created_at,
            updated_at=entity.updated_at,
        )
        self._runtime_activity(row.kind, row.id, row.payload)
        self.session.add(row)
        try:
            (await self.session.flush())
        except IntegrityError as exc:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_002",
                "A handled storage operation raised an exception.",
                exc,
                stage="storage",
            )
            raise ConflictError(f"entity already exists: {entity.id}") from exc
        from .search import upsert_search_document

        (await upsert_search_document(self.session, row))
        (await self.session.flush())
        if entity.entity_kind in {"chat_sessions", "chat_turns"}:
            self.chat_activity_changed = True
        if entity.entity_kind == ChatQueue.entity_kind:
            self.chat_queue_changed = True
        if isinstance(entity, (Approval, HarnessInteraction, ChatQueue)):
            from .butler_attention import record_attention_transition

            (await record_attention_transition(self, None, entity))
        return entity

    async def add_all(self, entities: Sequence[Entity]) -> Sequence[Entity]:
        for entity in entities:
            (await self.add(entity))
        return entities

    async def add_chat_messages(self, messages: Sequence[ChatMessage]) -> None:
        """Insert a transcript snapshot in one flush; messages have no search projection."""

        self.session.add_all(
            [
                EntityRow(
                    id=message.id,
                    kind=message.entity_kind,
                    engagement_id=message.engagement_id,
                    revision=message.revision,
                    payload=_dump_entity(message),
                    **_entity_lookup_fields(message),
                    created_at=message.created_at,
                    updated_at=message.updated_at,
                )
                for message in messages
            ]
        )
        try:
            (await self.session.flush())
        except IntegrityError as exc:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_002",
                "A handled storage operation raised an exception.",
                exc,
                stage="storage",
            )
            raise ConflictError(
                "chat message snapshot contains an existing entity"
            ) from exc

    async def add_absent(self, entity: Entity) -> bool:
        """Add a write-once record unless its id is already stored.

        For content-addressed records, whose id is derived from their value, a
        stored id already holds the same content. Returns whether it was added.
        """

        row = await self.session.get(EntityRow, entity.id)
        if row is None:
            (await self.add(entity))
            return True
        if row.kind != entity.entity_kind:
            raise ConflictError(
                f"entity {entity.id} is stored as {row.kind}, not {entity.entity_kind}"
            )
        return False

    async def update(
        self,
        model: type[EntityT],
        entity_id: str,
        changes: dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> EntityT:
        """Apply an optimistic entity update inside this unit of work."""

        _check_model_update(model)
        protected = {"id", "created_at", "updated_at", "revision"}.intersection(changes)
        if protected:
            raise ValueError(f"cannot patch protected fields: {sorted(protected)}")
        row = await self.session.get(EntityRow, entity_id)
        row = await self._current_shared_row(row)
        if row is None or row.kind != model.entity_kind:
            raise NotFoundError(f"{model.entity_kind} entity not found: {entity_id}")
        if expected_revision is not None and row.revision != expected_revision:
            raise revision_conflict(
                model.entity_kind, entity_id, expected_revision, row.revision
            )
        # The stored payload is the entity's own JSON form, so the change is
        # applied to it directly and validated once. Parsing the stored entity
        # and dumping it again first yields the same result at twice the cost,
        # which a large record pays on every update.
        previous_status = row.payload.get("status")
        previous_title = row.payload.get("title")
        previous_tokens = row.payload.get("tokens_used")
        payload = dict(row.payload)
        payload.update(changes)
        payload["id"] = row.id
        payload["updated_at"] = _next_updated_at(payload)
        payload["revision"] = row.revision + 1
        try:
            updated, _ = validate_update(model, row.payload, payload, changes)
        except ValidationError:  # diagnostic-expected: re-raised as the stored row's corruption or the invalid change
            # A stored row that no longer validates is corruption, reported as
            # such; otherwise the change itself is invalid.
            _row_to_entity(row, model)
            raise
        if model.entity_kind == ChatSession.entity_kind:
            updated_session = cast(ChatSession, updated)
            if (
                row.payload.get("metadata", {}).get("archived_at") is not None
                and updated_session.metadata.get("archived_at") is None
            ):
                await self._guard_project_chat_start(updated_session.engagement_id)
        self._runtime_activity(row.kind, row.id, payload)
        updated_goal = updated if isinstance(updated, ChatGoal) else None
        updated_turn = updated if isinstance(updated, ChatTurn) else None
        attention_entity: Approval | HarnessInteraction | ChatQueue | None = None
        before_attention: Approval | HarnessInteraction | ChatQueue | None = None
        if isinstance(updated, Approval):
            attention_entity = updated
            before_attention = decode_stored(Approval, row.payload)
        elif isinstance(updated, HarnessInteraction):
            attention_entity = updated
            before_attention = decode_stored(HarnessInteraction, row.payload)
        elif isinstance(updated, ChatQueue):
            attention_entity = updated
            before_attention = decode_stored(ChatQueue, row.payload)
        goal_transition = (
            updated_goal is not None and previous_status != updated_goal.status.value
        )
        completed_goal_turn = (
            updated_turn is not None
            and previous_status != "complete"
            and updated_turn.status.value == "complete"
            and updated_turn.goal_id is not None
        )
        before_goal = None
        transition_subject: ChatGoal | ChatTurn | None = None
        if goal_transition:
            transition_subject = updated_goal
        elif completed_goal_turn:
            transition_subject = updated_turn
        if transition_subject is not None:
            from .butler_oversight import project_stream_id

            (
                await self.lock_operation_stream(
                    project_stream_id(transition_subject.engagement_id)
                )
            )
            if goal_transition:
                before_goal = decode_stored(ChatGoal, row.payload)
        # The statement synchronizes the cached row even when it matches
        # nothing, so the revision this update read is kept for the error.
        read_revision = row.revision
        result = await self.session.execute(
            update(EntityRow)
            .where(
                EntityRow.id == entity_id,
                EntityRow.kind == model.entity_kind,
                EntityRow.revision == read_revision,
            )
            .values(
                payload=dump_with_unknown(updated),
                engagement_id=entity_engagement_id(updated),
                **_entity_lookup_fields(updated),
                revision=updated.revision,
                updated_at=updated.updated_at,
            )
            # Execution workers serialize writes to rows shared by every
            # project; the row just read says whether this is one.
            .execution_options(
                nebula_global_entity=row.engagement_id is None
                and row.kind != Engagement.entity_kind
            )
        )
        if result.rowcount != 1:
            raise RevisionConflict(
                f"{model.entity_kind} entity {entity_id} changed while the update "
                f"was in progress (expected revision {read_revision})"
            )
        (await self.session.flush())
        refreshed = await self.session.get(EntityRow, entity_id)
        if refreshed is not None:
            from .search import upsert_search_document

            (await upsert_search_document(self.session, refreshed))
        if (
            model.entity_kind == "chat_turns"
            and previous_status != payload.get("status")
            or model.entity_kind == "chat_sessions"
            and previous_title != payload.get("title")
        ):
            self.chat_activity_changed = True
        if model.entity_kind == ChatQueue.entity_kind:
            self.chat_queue_changed = True
        if goal_transition and updated_goal is not None:
            from .butler_oversight import record_goal_transition

            assert before_goal is not None
            (await record_goal_transition(self, before_goal, updated_goal))
        if attention_entity is not None:
            from .butler_attention import record_attention_transition

            (
                await record_attention_transition(
                    self, before_attention, attention_entity
                )
            )
        if completed_goal_turn and updated_turn is not None:
            # Butler Watch does not review every completed goal turn: almost
            # all are ordinary progress. Agents ask for attention through
            # report_attention, and goal blocks and completion claims still
            # reach Watch as their own events.
            if updated_turn.backend.value == "provider":
                from .butler_tool_failures import record_completed_provider_turn

                (await record_completed_provider_turn(self, updated_turn))
        if (
            isinstance(updated, AgentAttempt)
            and isinstance(previous_tokens, int)
            and updated.tokens_used > previous_tokens
        ):
            run_row = await self.session.get(EntityRow, updated.run_id)
            if run_row is not None and run_row.kind == AgentRun.entity_kind:
                run = decode_stored(AgentRun, run_row.payload)
                if (
                    run.backend == RunBackend.NATIVE
                    and run.engagement_id == updated.engagement_id
                ):
                    profile_id = (
                        updated.provider_profile_id or run.supervisor_provider_id
                    )
                    if profile_id:
                        self.provider_usage_profiles_changed.add(profile_id)
        return updated

    async def delete(
        self,
        model: type[Entity],
        entity_id: str,
        *,
        expected_revision: int | None = None,
    ) -> None:
        """Delete one revision-guarded entity inside the current unit of work."""

        row = await self.session.get(EntityRow, entity_id)
        row = await self._current_shared_row(row)
        if row is None or row.kind != model.entity_kind:
            raise NotFoundError(f"{model.entity_kind} entity not found: {entity_id}")
        if expected_revision is not None and row.revision != expected_revision:
            raise revision_conflict(
                model.entity_kind, entity_id, expected_revision, row.revision
            )
        self._runtime_activity(row.kind, row.id, row.payload)
        (await self.session.delete(row))
        document = await self.session.get(SearchDocumentRow, entity_id)
        if document is not None:
            (await self.session.delete(document))
        for child in await self.session.scalars(
            select(SearchDocumentRow).where(
                SearchDocumentRow.id.like(f"{entity_id}::tab::%")
            )
        ):
            (await self.session.delete(child))
        if model is Engagement:
            await delete_project_linked_memory(self.session, entity_id)
        (await self.session.flush())
        if model.entity_kind in {"chat_sessions", "chat_turns"}:
            self.chat_activity_changed = True
        if model.entity_kind == ChatQueue.entity_kind:
            self.chat_queue_changed = True
        if model.entity_kind in EVENT_OWNER_ENTITY_KINDS:
            self.deleted_event_owners.append(entity_id)

    async def append_operation_event(
        self,
        operation_id: str,
        operation_kind: str,
        engagement_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        actor_id: str | None = None,
        idempotency_key: str | None = None,
        occurred_at: datetime | None = None,
    ) -> OperationEvent:
        """Append a receipt in the same transaction as its authoritative state."""

        if not all((operation_id, operation_kind, engagement_id, event_type)):
            raise ValueError("operation event identifiers and type are required")
        # The connection-based APIs take the same stream lock. Acquire it
        # before either the retry lookup or MAX(sequence), including callers
        # that have no goal row to lock first.
        (await self.lock_operation_stream(operation_id))
        existing = None
        if idempotency_key:
            existing = await self.session.scalar(
                select(OperationEventRow).where(
                    OperationEventRow.operation_id == operation_id,
                    OperationEventRow.idempotency_key == idempotency_key,
                )
            )
        if existing is not None:
            existing_time = existing.occurred_at
            if existing_time.tzinfo is None:
                existing_time = existing_time.replace(tzinfo=timezone.utc)
            event = OperationEvent(
                id=existing.id,
                operation_id=existing.operation_id,
                operation_kind=existing.operation_kind,
                engagement_id=existing.engagement_id,
                sequence=existing.sequence,
                event_type=existing.event_type,
                payload=existing.payload,
                actor_id=existing.actor_id,
                occurred_at=existing_time,
                idempotency_key=existing.idempotency_key,
            )
            if (
                event.operation_kind != operation_kind
                or event.engagement_id != engagement_id
                or event.event_type != event_type
                or not stored_payload_equals(event.payload, payload or {})
                or event.actor_id != actor_id
            ):
                raise ConflictError(
                    "idempotency key was reused for a different operation event"
                )
            return event
        last_sequence = await self.session.scalar(
            select(func.max(OperationEventRow.sequence)).where(
                OperationEventRow.operation_id == operation_id
            )
        )
        event = OperationEvent(
            operation_id=operation_id,
            operation_kind=operation_kind,
            engagement_id=engagement_id,
            sequence=int(last_sequence or 0) + 1,
            event_type=event_type,
            payload=payload or {},
            actor_id=actor_id,
            occurred_at=occurred_at or utc_now(),
            idempotency_key=idempotency_key,
        )
        self.session.add(OperationEventRow(**event.model_dump(mode="python")))
        try:
            (await self.session.flush())
        except IntegrityError as exc:
            raise ConflictError("operation event already exists") from exc
        return event


@lru_cache(maxsize=32)
def _harness_title_queries(dialect: str, scoped: bool, size: int):
    """Compile immutable top-one lookup shapes once per requested batch size."""
    keys: Any = select(bindparam("requested_0", type_=String).label("session_id"))
    if size > 1:
        keys = keys.union_all(
            *[
                select(bindparam(f"requested_{i}", type_=String).label("session_id"))
                for i in range(1, size)
            ]
        )
    requested = keys.cte("requested_harness_sessions")
    queries = []
    for model, newest_first in (
        (ChatSession, True),
        (AgentRun, True),
        (HarnessTurn, False),
    ):
        candidate = aliased(EntityRow)
        eligible = [candidate.harness_session_id == requested.c.session_id]
        if scoped:
            eligible.append(candidate.engagement_id == bindparam("engagement_id"))
        if model is ChatSession:
            eligible.append(visible_harness_chat_title(candidate, dialect))
        else:
            eligible.append(candidate.kind == model.entity_kind)
        order: tuple[Any, ...] = (candidate.created_at, candidate.id)
        if newest_first:
            order = tuple(column.desc() for column in order)
        selected = (
            select(candidate.id)
            .where(*eligible)
            .order_by(*order)
            .limit(1)
            .correlate(requested)
            .scalar_subquery()
        )
        queries.append(
            (
                model,
                select(EntityRow)
                .select_from(requested)
                .join(EntityRow, EntityRow.id == selected),
            )
        )
    return tuple(queries)


class NebulaStore:
    """Persistence boundary for typed Nebula entities and run events."""

    def __init__(self, database: Database | str | Path) -> None:
        self.application_model_service: ApplicationModelService | None = None
        self.runtime_switch_service: RuntimeSwitchService | None = None
        # Set by the chat service: stops a provider response, as Stop does.
        self.provider_response_stopper: Callable[[str], Awaitable[object]] | None = None
        self.database = (
            database if isinstance(database, Database) else Database(database)
        )
        # HTTP and Butler construct separate search services over this store.
        # Hold through the repair transaction, including its freshness decision.
        self.search_projection_lock = asyncio.Lock()
        # Removes a deleted record's event history off the deleting thread.
        self.event_history = EventHistoryPurger(self.database)
        self._chat_activity_listeners: list[Callable[[], None]] = []
        self._follow_up_listeners: list[Callable[[bool, frozenset[str]], None]] = []
        self._oversight_listeners: list[Callable[[str], None]] = []
        self._provider_usage_listeners: list[Callable[[str], None]] = []

    def on_chat_activity_change(self, listener: Callable[[], None]) -> None:
        self._chat_activity_listeners.append(listener)

    def on_follow_up_change(
        self, listener: Callable[[bool, frozenset[str]], None]
    ) -> None:
        """Signal follow-up dispatch when a unit of work through this store ends.

        ``listener(queue_written, sessions)`` runs synchronously: whether a
        follow-up queue was written, and the conversations whose turns or
        sessions started, ended or changed status.
        """

        self._follow_up_listeners.append(listener)

    def _signal_follow_ups(self, transaction: StoreTransaction) -> None:
        sessions = (
            frozenset(transaction.chat_activity_session_ids)
            if transaction.chat_activity_changed
            else frozenset()
        )
        if not transaction.chat_queue_changed and not sessions:
            return
        for listener in self._follow_up_listeners:
            try:
                listener(transaction.chat_queue_changed, sessions)
            except Exception as exc:
                record_caught_exception(
                    "storage",
                    "storage.chat_queue_signal_failed",
                    "A follow-up queue change could not be signaled.",
                    exc,
                    stage="storage",
                )

    def on_project_oversight_change(self, listener: Callable[[str], None]) -> None:
        self._oversight_listeners.append(listener)

    def on_provider_usage_change(self, listener: Callable[[str], None]) -> None:
        """Signal committed native mission usage without exposing its content."""

        self._provider_usage_listeners.append(listener)

    async def _begin_run_write(self, connection: Any, run_id: str) -> None:
        """Serialize sequence assignment for one run on supported databases."""

        dialect = self.database.engine.dialect.name
        if dialect == "sqlite" and self.database.execution_runtime_id is None:
            (await connection.exec_driver_sql("BEGIN IMMEDIATE"))
            return
        (await connection.begin())
        if dialect == "postgresql":
            # Run events do not require a matching AgentRun row at the storage
            # boundary, so a row lock is not always available. A transaction-
            # scoped advisory lock keeps MAX(sequence) + 1 safe per run without
            # blocking unrelated run ledgers.
            (
                await connection.execute(
                    text(f"SELECT pg_advisory_xact_lock({per_id_key('run_id')})"),
                    {"run_id": run_id},
                )
            )

    @asynccontextmanager
    async def transaction(
        self, *, immediate: bool = False
    ) -> AsyncIterator[StoreTransaction]:
        if self.database.task_session() is not None:
            raise RuntimeError("nested writes must use the existing StoreTransaction")
        transaction: StoreTransaction | None = None
        try:
            async with self.database.session() as session:
                if (
                    immediate
                    and self.database.engine.dialect.name == "sqlite"
                    and self.database.execution_runtime_id is None
                ):
                    # Report ingestion reads an absent incident before writing it.
                    # Take SQLite's writer lock first so concurrent agents cannot
                    # both conclude that they need to create the same incident.
                    (await session.execute(text("BEGIN IMMEDIATE")))
                transaction = StoreTransaction(session)
                yield transaction
        finally:
            # Even when the writer is cancelled after commit. A wake for a
            # unit that rolled back only costs the follow-up worker one read.
            if transaction is not None:
                self._signal_follow_ups(transaction)
        if self.runtime_switch_service is not None:
            self.runtime_switch_service.schedule(transaction.chat_activity_session_ids)
        if transaction.chat_activity_changed:
            for listener in self._chat_activity_listeners:
                try:
                    await call_async(listener)
                except Exception as exc:
                    record_caught_exception(
                        "storage",
                        "storage.chat_activity_signal_failed",
                        "A chat activity change could not be signaled.",
                        exc,
                        stage="storage",
                    )
        for engagement_id in transaction.oversight_projects_changed:
            for oversight_listener in self._oversight_listeners:
                try:
                    await call_async(oversight_listener, engagement_id)
                except Exception as exc:
                    record_caught_exception(
                        "storage",
                        "storage.butler_oversight_signal_failed",
                        "A committed project oversight event could not be signaled.",
                        exc,
                        stage="storage",
                    )
        for profile_id in transaction.provider_usage_profiles_changed:
            for provider_usage_listener in self._provider_usage_listeners:
                try:
                    await call_async(provider_usage_listener, profile_id)
                except Exception as exc:
                    record_caught_exception(
                        "storage",
                        "storage.provider_usage_signal_failed",
                        "A committed mission usage change could not be signaled.",
                        exc,
                        stage="storage",
                    )
        if transaction.deleted_event_owners:
            self.event_history.submit(transaction.deleted_event_owners)

    async def create(self, entity: EntityT) -> EntityT:
        async with self.transaction() as transaction:
            (await transaction.add(entity))
        return entity

    async def list_session_entities(
        self,
        model: type[EntityT],
        session_id: str,
        *,
        engagement_id: str | None = None,
        statuses: Sequence[str] | None = None,
        newest_first: bool = False,
        limit: int | None = None,
        before: Entity | None = None,
        readable_only: bool = False,
    ) -> list[EntityT]:
        """Return one conversation's records of ``model``, oldest first, filtered in SQL.

        ``list_entities`` pages a whole kind oldest first, so a lookup that reads
        its first 1,000-row page and filters by ``session_id`` in Python stops
        seeing newer conversations once Core holds that many records of the
        kind. Per-conversation lookups must filter in the database instead.
        ``newest_first`` with ``limit`` reads only the latest records.
        ``readable_only`` skips and records rows that fail validation, as
        ``iter_readable_entities`` does, for recovery passes.
        """

        if limit is not None and limit < 1:
            raise ValueError("limit must be at least 1")
        statement = select(EntityRow).where(
            EntityRow.kind == model.entity_kind,
            EntityRow.chat_session_id == session_id,
        )
        if engagement_id is not None:
            statement = statement.where(EntityRow.engagement_id == engagement_id)
        # Keep the cursor as one range on the session's (created_at, id) index.
        history_key = tuple_(EntityRow.created_at, EntityRow.id)
        if before is not None:
            statement = statement.where(history_key < (before.created_at, before.id))
        if statuses is not None:
            # Chat turns keep their status in a column: filtering on it never
            # parses a turn's payload, which carries its request snapshot.
            status_column = (
                EntityRow.chat_turn_status
                if model.entity_kind == ChatTurn.entity_kind
                else EntityRow.payload["status"].as_string()
            )
            statement = statement.where(status_column.in_(list(statuses)))

        def records(rows: Sequence[EntityRow]) -> list[EntityT]:
            if readable_only:
                return readable_entities(rows, model)
            return [decode_stored(model, row.payload) for row in rows]

        ordered = statement.order_by(*_entity_order(newest_first))
        if limit is not None and limit <= HISTORY_PARTITION:
            async with self.database.session() as session:
                return records(list(await session.scalars(ordered.limit(limit))))
        # A conversation can hold hundreds of thousands of records. Read and
        # validate them a bounded page per transaction, in the same order, so
        # neither this event loop nor the project's serialized transactions
        # wait on the whole history at once.
        loaded: list[EntityT] = []
        cursor: tuple[datetime, str] | None = None
        while True:
            size = HISTORY_PARTITION
            if limit is not None:
                size = min(size, limit - len(loaded))
            page = ordered
            if cursor is not None:
                page = page.where(
                    history_key < cursor if newest_first else history_key > cursor
                )
            async with self.database.session() as session:
                rows = list(await session.scalars(page.limit(size)))
            loaded.extend(records(rows))
            if len(rows) < size or (limit is not None and len(loaded) >= limit):
                return loaded
            cursor = (rows[-1].created_at, rows[-1].id)
            await asyncio.sleep(0)

    async def latest_context_snapshot(
        self, owner_type: ContextOwnerType, owner_id: str, engagement_id: str
    ) -> ContextSnapshot | None:
        # Use the expression index's literal keys in prepared plans. Legacy
        # snapshots that omit the version use the domain model's default of 1.
        owner_kind = payload_key_text(EntityRow.payload, "owner_type")
        owner_key = payload_key_text(EntityRow.payload, "owner_id")
        version = func.coalesce(
            sql_cast(payload_key_text(EntityRow.payload, "version"), BigInteger),
            literal(1, literal_execute=True),
        )
        row_id = EntityRow.id
        if self.database.engine.dialect.name == "postgresql":

            def field(key: str):
                return func.nebula_context_snapshot_field(
                    EntityRow.payload, literal(key, literal_execute=True)
                )

            owner_kind = field("owner_type")
            owner_key = field("owner_id")
            version = func.coalesce(
                func.nebula_context_snapshot_version(field("version"), type_=Numeric()),
                literal(1, literal_execute=True),
            )
            row_id = row_id.collate("C")
        statement = (
            select(EntityRow)
            .where(
                EntityRow.kind
                == literal(ContextSnapshot.entity_kind, literal_execute=True),
                EntityRow.engagement_id == engagement_id,
                owner_kind == owner_type.value,
                owner_key == owner_id,
            )
            .order_by(version.desc(), EntityRow.created_at.desc(), row_id.desc())
            .limit(1)
        )
        async with self.database.session() as session:
            row = await session.scalar(statement)
        return _row_to_entity(row, ContextSnapshot) if row is not None else None

    async def max_chat_message_sequence(self, session_id: str) -> int | None:
        """The highest sequence stored for a conversation, replaced messages too."""

        if self.database.engine.dialect.name == "postgresql":
            sequence = func.nebula_chat_message_sequence(
                EntityRow.payload, type_=Numeric()
            )
        else:
            sequence = EntityRow.payload["sequence"].as_integer()
        async with self.database.session() as session:
            value = await session.scalar(
                select(func.max(sequence)).where(
                    EntityRow.kind
                    == literal(ChatMessage.entity_kind, literal_execute=True),
                    EntityRow.chat_session_id == session_id,
                )
            )
        return int(value) if value is not None else None

    async def list_harness_turn_tool_calls(
        self,
        turn_id: str,
        *,
        engagement_id: str,
        statuses: Sequence[str],
    ) -> list[ToolCall]:
        """Seek to a turn's matching calls, then order only that small result.

        Ordering the SQL query by creation time across several statuses lets
        SQLite prefer an ordered project-history scan over the turn/status
        index. Sort the matching calls after the indexed read instead.
        """

        if not statuses:
            return []
        statement = select(EntityRow).where(
            EntityRow.kind == ToolCall.entity_kind,
            EntityRow.tool_call_harness_turn_id == turn_id,
            EntityRow.engagement_id == engagement_id,
            EntityRow.tool_call_status.in_(list(statuses)),
        )
        async with self.database.session() as session:
            calls = [
                decode_stored(ToolCall, row.payload)
                for row in (await session.scalars(statement))
            ]
        return sorted(calls, key=lambda call: (call.created_at, call.id))

    async def recent_chat_messages(
        self, session_id: str, *, limit: int = 8
    ) -> list[ChatMessage]:
        """Read an active transcript tail without materializing its full history.

        Sequence is authoritative even for imported/backdated messages. Stream a
        small batch at a time so retracted messages retain their existing Python
        truthiness semantics without constructing every historical message.
        """

        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        if self.database.engine.dialect.name == "postgresql":
            return await self._recent_indexed_chat_messages(session_id, limit)
        statement = (
            select(EntityRow)
            .where(
                EntityRow.kind == ChatMessage.entity_kind,
                EntityRow.chat_session_id == session_id,
            )
            .order_by(
                EntityRow.payload["sequence"].as_integer().desc(),
                EntityRow.created_at.desc(),
                EntityRow.id.desc(),
            )
            .execution_options(yield_per=16)
        )
        messages = []
        async with self.database.session() as session:
            result = await session.stream_scalars(statement)
            try:
                async for row in result:
                    message = _row_to_entity(row, ChatMessage)
                    if not message_is_replaced(message):
                        messages.append(message)
                        if len(messages) == limit:
                            break
            finally:
                await finish_cleanup(result.close())
        messages.reverse()
        return messages

    async def _recent_indexed_chat_messages(
        self, session_id: str, limit: int
    ) -> list[ChatMessage]:
        sequence = func.nebula_chat_message_sequence(EntityRow.payload, type_=Numeric())
        keys = (sequence, EntityRow.created_at, EntityRow.id)
        page_size = max(16, min(64, limit))
        statement = (
            select(EntityRow, sequence)
            .where(
                EntityRow.kind
                == literal(ChatMessage.entity_kind, literal_execute=True),
                EntityRow.chat_session_id == session_id,
                sequence.is_not(None),
            )
            .order_by(*(key.desc() for key in keys))
            .limit(page_size)
        )
        messages: list[ChatMessage] = []
        page = statement
        async with self.database.session() as session:
            while True:
                rows = (await session.execute(page)).all()
                for row, _ in rows:
                    message = _row_to_entity(row, ChatMessage)
                    if not message_is_replaced(message):
                        messages.append(message)
                        if len(messages) == limit:
                            return list(reversed(messages))
                if len(rows) < page_size:
                    return list(reversed(messages))
                row, last_sequence = rows[-1]
                # Use the same compound key as the index on the next page.
                page = statement.where(
                    tuple_(*keys) < (last_sequence, row.created_at, row.id)
                )

    async def expired_temporary_chat_ids(self, before: datetime) -> list[str]:
        """Select expired detached popups without loading ordinary/side chats."""

        statement = (
            select(EntityRow)
            .where(
                EntityRow.kind == ChatSession.entity_kind,
                EntityRow.payload["metadata"]["temporary_assistant"]
                .as_boolean()
                .is_(True),
                func.coalesce(
                    EntityRow.payload["metadata"]["side_chat"].as_boolean(), False
                ).is_(False),
                EntityRow.updated_at < before,
            )
            .order_by(*_entity_order(False))
        )
        async with self.database.session(bulk=True) as session:
            return [
                chat.id
                for chat in readable_entities(
                    (await session.scalars(statement)), ChatSession
                )
            ]

    async def web_search_project_count(self) -> int:
        """Count cloud-enabled search policies without hydrating their envelopes."""

        statement = (
            select(func.count())
            .select_from(EntityRow)
            .where(
                EntityRow.kind == ScopePolicy.entity_kind,
                EntityRow.payload["web_search"].as_boolean().is_(True),
                func.coalesce(EntityRow.payload["local_only"].as_boolean(), False).is_(
                    False
                ),
            )
        )
        async with self.database.session(bulk=True) as session:
            return int((await session.scalar(statement)) or 0)

    async def butler_recovery_session_ids(self, session_ids: Iterable[str]) -> set[str]:
        """Find older Butler recovery chats without scanning every project goal."""

        ids = set(session_ids)
        if not ids:
            return set()
        statement = select(EntityRow.chat_session_id).where(
            EntityRow.kind == ChatGoal.entity_kind,
            EntityRow.chat_session_id.in_(ids),
            EntityRow.payload["metadata"]["butler_recovery_case_id"]
            .as_string()
            .is_not(None),
        )
        async with self.database.session() as session:
            return {value for value in (await session.scalars(statement)) if value}

    async def butler_case_statuses(self, case_ids: Iterable[str]) -> dict[str, str]:
        """Current status of each Butler recovery case, by case ID.

        Case chats show their case's stage in the conversation list; one
        bounded read per listed page, never a scan of a project's cases.
        """

        ids = {value for value in case_ids if value}
        if not ids:
            return {}
        statement = select(EntityRow.id, EntityRow.payload["status"].as_string()).where(
            EntityRow.kind == ButlerRecoveryCase.entity_kind,
            EntityRow.id.in_(ids),
        )
        async with self.database.session() as session:
            return {
                str(case_id): str(status)
                for case_id, status in (await session.execute(statement))
                if status
            }

    async def list_tool_call_artifacts(
        self, engagement_id: str, tool_call_id: str
    ) -> list[Artifact]:
        """Return the artifacts one tool call recorded, oldest first."""

        statement = (
            select(EntityRow)
            .where(
                EntityRow.kind == Artifact.entity_kind,
                EntityRow.engagement_id == engagement_id,
                EntityRow.artifact_tool_call_id == tool_call_id,
            )
            .order_by(EntityRow.created_at, EntityRow.id)
        )
        async with self.database.session() as session:
            return [
                decode_stored(Artifact, row.payload)
                for row in (await session.scalars(statement))
            ]

    async def has_entity_with_metadata(
        self, model: type[Entity], key: str, value: str
    ) -> bool:
        """Report whether any ``model`` row carries ``metadata[key] == value``.

        Checked in SQL so the answer does not depend on how many rows of the
        kind exist; a first-page scan stops seeing newer rows past 1,000.
        """

        # Select a mapped column, not a bare EXISTS: execution workers scope
        # mapped reads to their project and refuse a table seen only in a
        # subquery.
        statement = (
            select(EntityRow.id)
            .where(
                EntityRow.kind == model.entity_kind,
                EntityRow.payload["metadata"][key].as_string() == value,
            )
            .limit(1)
        )
        async with self.database.session() as session:
            return (await session.scalar(statement)) is not None

    async def find_entity(
        self, model: type[EntityT], field: str, value: str
    ) -> EntityT | None:
        """Return the oldest ``model`` row whose top-level ``field`` equals ``value``.

        Filtered in SQL so the lookup does not depend on how many rows of the
        kind exist; a first-page scan stops seeing newer rows past 1,000.
        """

        statement = (
            select(EntityRow)
            .where(
                EntityRow.kind == model.entity_kind,
                EntityRow.payload[field].as_string() == value,
            )
            .order_by(EntityRow.created_at, EntityRow.id)
            .limit(1)
        )
        async with self.database.session() as session:
            row = await session.scalar(statement)
            return decode_stored(model, row.payload) if row is not None else None

    async def create_many(self, entities: list[Entity]) -> list[Entity]:
        async with self.transaction() as transaction:
            (await transaction.add_all(entities))
        return entities

    async def create_with_event(
        self,
        entity: EntityT,
        *,
        run_id: str,
        event_type: str,
        event_payload: dict[str, Any] | None = None,
        actor_id: str | None = None,
        idempotency_key: str | None = None,
        project_workspace_binding: tuple[str, str | None] | None = None,
    ) -> tuple[EntityT, RunEvent]:
        """Atomically create an entity and append its initial audit event."""

        if not run_id or not event_type:
            raise ValueError("run_id and event_type are required")
        connection = await self.database.connect()
        try:
            (await self._begin_run_write(connection, run_id))
            stamp_creating_incarnation(entity)
            if project_workspace_binding is not None:
                project_id, expected_path = project_workspace_binding
                project_row = (
                    await connection.execute(
                        select(EntityRow.kind, EntityRow.payload)
                        .where(EntityRow.id == project_id)
                        .with_for_update()
                    )
                ).one_or_none()
                if project_row is None or project_row.kind != Engagement.entity_kind:
                    raise NotFoundError(f"engagements entity not found: {project_id}")
                if (
                    decode_stored(Engagement, project_row.payload).workspace_path
                    != expected_path
                ):
                    raise ConflictError(
                        "Project workspace changed while preparing work; read the project and retry"
                    )
            (
                await connection.execute(
                    insert(EntityRow).values(
                        id=entity.id,
                        kind=entity.entity_kind,
                        engagement_id=entity_engagement_id(entity),
                        revision=entity.revision,
                        payload=_dump_entity(entity),
                        **_entity_lookup_fields(entity),
                        created_at=entity.created_at,
                        updated_at=entity.updated_at,
                    )
                )
            )
            event = await self._next_event(
                connection,
                run_id=run_id,
                event_type=event_type,
                payload=event_payload,
                actor_id=actor_id,
                idempotency_key=idempotency_key,
            )
            (
                await connection.execute(
                    insert(RunEventRow).values(**event.model_dump(mode="python"))
                )
            )
            (await connection.commit())
            return entity, event
        except IntegrityError as exc:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_003",
                "A handled storage operation raised an exception.",
                exc,
                stage="storage",
            )
            (await connection.rollback())
            raise ConflictError(
                f"entity or initial run event already exists: {entity.id}"
            ) from exc
        except (ConflictError, NotFoundError):
            (await connection.rollback())
            raise
        except Exception as caught_error:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_004",
                "A handled storage operation raised an exception.",
                caught_error,
                stage="storage",
            )
            (await connection.rollback())
            raise
        finally:
            (await connection.close())

    async def create_with_operation_event(
        self,
        entity: EntityT,
        *,
        operation_id: str,
        operation_kind: str,
        engagement_id: str,
        event_type: str,
        event_payload: dict[str, Any],
        actor_id: str | None = None,
        idempotency_key: str | None = None,
        occurred_at: datetime | None = None,
    ) -> tuple[EntityT, OperationEvent]:
        """Atomically create an entity and its first durable workflow event."""

        if not all((operation_id, operation_kind, engagement_id, event_type)):
            raise ValueError("operation event identifiers and type are required")
        if entity_engagement_id(entity) != engagement_id:
            raise ValueError("operation event engagement must own the entity")
        connection = await self.database.connect()
        try:
            (await self._begin_run_write(connection, f"operation:{operation_id}"))
            stamp_creating_incarnation(entity)
            (
                await connection.execute(
                    insert(EntityRow).values(
                        id=entity.id,
                        kind=entity.entity_kind,
                        engagement_id=engagement_id,
                        revision=entity.revision,
                        payload=_dump_entity(entity),
                        **_entity_lookup_fields(entity),
                        created_at=entity.created_at,
                        updated_at=entity.updated_at,
                    )
                )
            )
            event = await self._next_operation_event(
                connection,
                operation_id=operation_id,
                operation_kind=operation_kind,
                engagement_id=engagement_id,
                event_type=event_type,
                payload=event_payload,
                actor_id=actor_id,
                idempotency_key=idempotency_key,
                occurred_at=occurred_at,
            )
            (
                await connection.execute(
                    insert(OperationEventRow).values(**event.model_dump(mode="python"))
                )
            )
            (await connection.commit())
            return entity, event
        except IntegrityError as exc:
            record_caught_exception(
                "storage",
                "storage.storage.browser_operation_conflict",
                "A browser workflow create conflicted with durable state.",
                exc,
                stage="storage",
            )
            (await connection.rollback())
            raise ConflictError(
                f"entity or operation event already exists: {entity.id}"
            ) from exc
        except Exception as caught_error:
            record_caught_exception(
                "storage",
                "storage.storage.browser_operation_failed",
                "A browser workflow create failed.",
                caught_error,
                stage="storage",
            )
            (await connection.rollback())
            raise
        finally:
            (await connection.close())

    async def reserve_tool_call(
        self, call: ToolCall, *, create: bool = True
    ) -> ToolCall:
        """Atomically reserve one durable run tool-call slot and create the call.

        ``create=False`` takes the slot only, for a call whose row was already
        recorded without one.
        """

        connection = await self.database.connect()
        try:
            if (
                self.database.engine.dialect.name == "sqlite"
                and self.database.execution_runtime_id is None
            ):
                (await connection.exec_driver_sql("BEGIN IMMEDIATE"))
            else:
                (await connection.begin())
            existing = (
                (
                    await connection.execute(
                        select(EntityRow).where(EntityRow.id == call.id)
                    )
                )
                .mappings()
                .first()
            )
            if existing is not None:
                (await connection.commit())
                row = EntityRow(
                    id=existing["id"],
                    kind=existing["kind"],
                    engagement_id=existing["engagement_id"],
                    revision=existing["revision"],
                    payload=existing["payload"],
                    created_at=existing["created_at"],
                    updated_at=existing["updated_at"],
                )
                return _row_to_entity(row, ToolCall)

            owner_kind = (
                ChatTurn.entity_kind if call.origin == ToolCallOrigin.CHAT else "runs"
            )
            run = (
                (
                    await connection.execute(
                        select(EntityRow)
                        .where(
                            EntityRow.id == call.run_id,
                            EntityRow.kind == owner_kind,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            if run is None:
                raise NotFoundError(
                    f"tool-call owner is required before execution: {call.run_id}"
                )
            # PostgreSQL readers do not block on the run row until the
            # ``FOR UPDATE`` statement above. A concurrent reservation may
            # therefore have committed this deterministic call ID while this
            # transaction waited. Recheck before consuming budget.
            existing = (
                (
                    await connection.execute(
                        select(EntityRow).where(EntityRow.id == call.id)
                    )
                )
                .mappings()
                .first()
            )
            if existing is not None:
                (await connection.commit())
                row = EntityRow(
                    id=existing["id"],
                    kind=existing["kind"],
                    engagement_id=existing["engagement_id"],
                    revision=existing["revision"],
                    payload=existing["payload"],
                    created_at=existing["created_at"],
                    updated_at=existing["updated_at"],
                )
                return _row_to_entity(row, ToolCall)
            artifact_query = call.metadata.get("budget_class") == "artifact_query"
            budget_field = (
                "max_artifact_queries" if artifact_query else "max_tool_calls"
            )
            maximum_value = (
                run["payload"].get(budget_field)
                if call.origin == ToolCallOrigin.CHAT
                else run["payload"].get("budget", {}).get(budget_field)
            )
            maximum = int(maximum_value) if maximum_value is not None else None
            counter = (
                (
                    await connection.execute(
                        select(RunBudgetCounterRow)
                        .where(RunBudgetCounterRow.run_id == call.run_id)
                        .with_for_update()
                    )
                )
                .mappings()
                .first()
            )
            counter_field = "artifact_queries" if artifact_query else "tool_calls"
            current = int(counter[counter_field]) if counter else 0
            if maximum is not None and current >= maximum:
                raise RunBudgetExceededError(
                    f"run {call.run_id} exhausted its "
                    f"{'artifact-query' if artifact_query else 'tool-call'} budget ({maximum})"
                )
            if counter:
                (
                    await connection.execute(
                        update(RunBudgetCounterRow)
                        .where(RunBudgetCounterRow.run_id == call.run_id)
                        .values(**{counter_field: current + 1, "updated_at": utc_now()})
                    )
                )
            else:
                (
                    await connection.execute(
                        insert(RunBudgetCounterRow).values(
                            run_id=call.run_id,
                            tool_calls=0 if artifact_query else 1,
                            artifact_queries=1 if artifact_query else 0,
                            input_tokens=0,
                            output_tokens=0,
                            cost_microusd=0,
                            updated_at=utc_now(),
                        )
                    )
                )
            if create:
                (
                    await connection.execute(
                        insert(EntityRow).values(
                            id=call.id,
                            kind=call.entity_kind,
                            engagement_id=call.engagement_id,
                            revision=call.revision,
                            payload=_dump_entity(call),
                            **_entity_lookup_fields(call),
                            created_at=call.created_at,
                            updated_at=call.updated_at,
                        )
                    )
                )
            (await connection.commit())
            return call
        except Exception as caught_error:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_005",
                "A handled storage operation raised an exception.",
                caught_error,
                stage="storage",
            )
            (await connection.rollback())
            raise
        finally:
            (await connection.close())

    async def get(self, model: type[EntityT], entity_id: str) -> EntityT:
        async with self.database.session() as session:
            row = await session.get(EntityRow, entity_id)
            if row is None or row.kind != model.entity_kind:
                raise NotFoundError(
                    f"{model.entity_kind} entity not found: {entity_id}"
                )
            return _row_to_entity(row, model)

    async def get_by_kind(self, kind: str, entity_id: str) -> Entity:
        model = ENTITY_MODEL_BY_KIND.get(kind)
        if model is None:
            raise NotFoundError(f"unknown entity kind: {kind}")
        return await self.get(model, entity_id)

    async def mcp_catalog_candidates(
        self,
        *,
        exclude: Collection[str] = (),
        engagement_id: str | None = None,
    ) -> list[McpServerProfile]:
        """Filter the on-demand catalog before decoding large tool snapshots.

        Notebook profiles belong to explicit project selections, and can dwarf
        the external catalog. Reading a page before filtering both materializes
        those snapshots and hides eligible servers beyond that page.
        """

        built_in = EntityRow.payload["metadata"]["built_in"].as_string()
        statement = select(EntityRow).where(
            EntityRow.kind == McpServerProfile.entity_kind,
            or_(built_in.is_(None), built_in != "notebook_v1"),
            EntityRow.payload["enabled"].as_boolean().is_(True),
            EntityRow.payload["capabilities"]["checked_at"].as_string().is_not(None),
        )
        if exclude:
            statement = statement.where(EntityRow.id.not_in(list(exclude)))
        if engagement_id is not None:
            owner = EntityRow.payload["metadata"]["engagement_id"].as_string()
            statement = statement.where(
                or_(owner.is_(None), owner == "", owner == engagement_id)
            )
        async with self.database.session() as session:
            return [
                _row_to_entity(row, McpServerProfile)
                for row in (await session.scalars(statement))
            ]

    async def list_entities(
        self,
        model: type[EntityT],
        *,
        engagement_id: str | None = None,
        automation_run_id: str | None = None,
        automation_session_id: str | None = None,
        automation_status: str | None = None,
        automation_expires_before: datetime | None = None,
        offset: int = 0,
        limit: int = 100,
        include_temporary: bool = False,
        newest_first: bool = False,
        recent_first: bool = False,
    ) -> list[EntityT]:
        if offset < 0:
            raise ValueError("offset cannot be negative")
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        statement = select(EntityRow).where(EntityRow.kind == model.entity_kind)
        if model.entity_kind == "chat_sessions" and not include_temporary:
            statement = statement.where(not_temporary_chat_session())
        if model.entity_kind == "engagements":
            statement = statement.where(not_reserved_project())
        if engagement_id is not None:
            statement = statement.where(EntityRow.engagement_id == engagement_id)
        if automation_run_id is not None:
            statement = statement.where(
                EntityRow.automation_run_id == automation_run_id
            )
        if automation_session_id is not None:
            statement = statement.where(
                EntityRow.automation_session_id == automation_session_id
            )
        if automation_status is not None:
            statement = statement.where(
                EntityRow.automation_status == automation_status
            )
        if automation_expires_before is not None:
            statement = statement.where(
                EntityRow.automation_expires_at <= automation_expires_before
            )
        order = (
            (EntityRow.updated_at.desc(), EntityRow.id.desc())
            if recent_first
            else _entity_order(newest_first)
        )
        statement = statement.order_by(*order).offset(offset).limit(limit)
        async with self.database.session(bulk=True) as session:
            return [
                _row_to_entity(row, model) for row in (await session.scalars(statement))
            ]

    async def iter_project_entity_pages(
        self,
        model: type[EntityT],
        engagement_id: str,
        *,
        page_size: int = 500,
        id_page_size: int = 20_000,
    ) -> AsyncIterator[list[EntityT]]:
        """Every record of ``model`` in a project, oldest first, a page at a time.

        For exports of very large projects. ``list_entities`` pages with
        OFFSET, which rereads every earlier row on each page, so millions of
        rows take hours. This reads ids in keyset windows over
        ``(created_at, id)`` and then each page's records by id: no query
        revisits an earlier window and no window holds more than
        ``id_page_size`` ids. Temporary chats are included, since an export
        needs the sessions its messages belong to. An unreadable record raises
        as in ``list_entities``; an export never silently leaves one out.
        """

        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be between 1 and 1000")
        base = select(EntityRow.id, EntityRow.created_at).where(
            EntityRow.kind == model.entity_kind,
            EntityRow.engagement_id == engagement_id,
        )
        if model.entity_kind == "engagements":
            base = base.where(not_reserved_project())
        after: tuple[datetime, str] | None = None
        while True:
            statement = base
            if after is not None:
                statement = statement.where(
                    or_(
                        EntityRow.created_at > after[0],
                        and_(EntityRow.created_at == after[0], EntityRow.id > after[1]),
                    )
                )
            statement = statement.order_by(*_entity_order(False)).limit(id_page_size)
            async with self.database.session(bulk=True) as session:
                window = (await session.execute(statement)).all()
            if not window:
                return
            after = (window[-1].created_at, window[-1].id)
            ids = [row.id for row in window]
            for start in range(0, len(ids), page_size):
                page = ids[start : start + page_size]
                rows = await self.get_many(model, page)
                # A record deleted since its id was read is left out.
                entities = [rows[entity_id] for entity_id in page if entity_id in rows]
                if entities:
                    yield entities
            if len(window) < id_page_size:
                return

    async def chat_session_ids(self, engagement_id: str) -> list[str]:
        """The IDs of a project's listed chats, in ``list_entities`` order.

        Same visibility as ``list_entities(ChatSession, ...)``: temporary
        popup and side-pane chats are left out. Only the ID column is read,
        so a poll over thousands of chats decodes none of them.
        """

        statement = (
            select(EntityRow.id)
            .where(
                EntityRow.kind == ChatSession.entity_kind,
                EntityRow.engagement_id == engagement_id,
                not_temporary_chat_session(),
            )
            .order_by(*_entity_order(False))
        )
        async with self.database.session(bulk=True) as session:
            return list(await session.scalars(statement))

    async def harness_session_title_sources(
        self,
        session_ids: Sequence[str],
        *,
        engagement_id: str | None = None,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, HarnessTurn]]:
        """Read only the latest chat/run and first turn for listed sessions."""

        ids = sorted(set(session_ids))
        chat_titles: dict[str, str] = {}
        run_titles: dict[str, str] = {}
        first_turns: dict[str, HarnessTurn] = {}
        if not ids:
            return chat_titles, run_titles, first_turns

        async with self.database.session(bulk=True) as session:
            # Keep SQLite's bind count bounded when the API requests 1,000 rows.
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                parameters = {f"requested_{i}": key for i, key in enumerate(chunk)}
                if engagement_id is not None:
                    parameters["engagement_id"] = engagement_id
                # Requested keys are values, never a scan of historical IDs.
                # Every correlated lookup stops at its first indexed match.
                for model, statement in _harness_title_queries(
                    self.database.engine.dialect.name,
                    engagement_id is not None,
                    len(chunk),
                ):
                    for row in await session.scalars(statement, parameters):
                        item = _row_to_entity(row, model)
                        if isinstance(item, ChatSession):
                            if item.harness_session_id:
                                chat_titles[item.harness_session_id] = item.title
                        elif isinstance(item, AgentRun):
                            if item.harness_session_id:
                                run_titles[item.harness_session_id] = str(
                                    item.metadata.get("name") or item.objective
                                )
                        elif isinstance(item, HarnessTurn):
                            first_turns[item.harness_session_id] = item
        return chat_titles, run_titles, first_turns

    @staticmethod
    def _entity_statement(
        model: type[Entity],
        filters: Mapping[str, PayloadFilterValue],
        *,
        engagement_id: str | None = None,
        automation_run_id: str | None = None,
        automation_session_id: str | None = None,
        automation_status: str | Sequence[str] | None = None,
        session_id: str | None = None,
        dialect: str | None = None,
    ) -> Select[tuple[EntityRow]] | None:
        """The ``find_entities`` query, or None when a filter accepts no value.

        With ``dialect``, a status filter that accepts only open claims of a
        kind in ``OPEN_CLAIM_ROWS`` also states that kind's open-claim
        predicate, which the filter already implies, so both planners can use
        the partial index instead of reading the kind's settled history.
        """

        statement = select(EntityRow).where(EntityRow.kind == model.entity_kind)
        if model.entity_kind == "engagements":
            statement = statement.where(not_reserved_project())
        if engagement_id is not None:
            statement = statement.where(EntityRow.engagement_id == engagement_id)
        if automation_run_id is not None:
            statement = statement.where(
                EntityRow.automation_run_id == automation_run_id
            )
        if automation_session_id is not None:
            statement = statement.where(
                EntityRow.automation_session_id == automation_session_id
            )
        if isinstance(automation_status, str):
            statement = statement.where(
                EntityRow.automation_status == automation_status
            )
        elif automation_status is not None:
            statuses = list(automation_status)
            if not statuses:
                return None
            statement = statement.where(EntityRow.automation_status.in_(statuses))
        if session_id is not None:
            if model.entity_kind not in _CHAT_SESSION_ID_ENTITY_KINDS:
                raise ValueError(f"{model.entity_kind} has no conversation lookup")
            statement = statement.where(EntityRow.chat_session_id == session_id)
        for field, value in filters.items():
            if (
                model.entity_kind == ToolCall.entity_kind
                and field == TOOL_CALL_CHAT_TURN_KEY
                and isinstance(value, str)
            ):
                # The partial expression index (0056) needs literal key and
                # kind, so a prepared plan can match it.
                statement = statement.where(tool_call_chat_turn(EntityRow, value))
                continue
            if (
                model.entity_kind == WorkUpdate.entity_kind
                and field in WORK_UPDATE_KEYS
                and isinstance(value, str)
            ):
                statement = statement.where(work_update_lookup(EntityRow, field, value))
                continue
            projected = {
                (
                    Artifact.entity_kind,
                    "metadata.tool_call_id",
                ): EntityRow.artifact_tool_call_id,
                (ToolCall.entity_kind, "status"): EntityRow.tool_call_status,
                (ChatTurn.entity_kind, "status"): EntityRow.chat_turn_status,
                (
                    ChatSession.entity_kind,
                    "metadata.pending_runtime_switch.status",
                ): EntityRow.runtime_switch_status,
                (ToolCall.entity_kind, "origin"): EntityRow.tool_call_origin,
                (
                    ToolCall.entity_kind,
                    "metadata.harness_turn_id",
                ): EntityRow.tool_call_harness_turn_id,
                # A conversation's records. Every write sets this column from
                # the payload field (``_chat_lookup_fields``; migration 0016
                # backfilled these kinds), and it leads
                # ``ix_entities_kind_chat_session_created``.
                (
                    HarnessTurn.entity_kind,
                    "chat_session_id",
                ): EntityRow.chat_session_id,
                (ToolCall.entity_kind, "chat_session_id"): EntityRow.chat_session_id,
                (ChatTurn.entity_kind, "session_id"): EntityRow.chat_session_id,
                (ChatGoal.entity_kind, "session_id"): EntityRow.chat_session_id,
                # Every write keeps this column equal to the payload field
                # (``_entity_lookup_fields``; migration 0028 backfilled it), and
                # it leads ``ix_entities_kind_harness_session_created``. Matching
                # the JSON field instead scans every turn of the project.
                (
                    HarnessTurn.entity_kind,
                    "harness_session_id",
                ): EntityRow.harness_session_id,
                (
                    ChatSession.entity_kind,
                    "harness_session_id",
                ): EntityRow.harness_session_id,
                (
                    AgentRun.entity_kind,
                    "harness_session_id",
                ): EntityRow.harness_session_id,
            }.get((model.entity_kind, field))
            # Keep JSON's type/null semantics for arbitrary metadata values.
            # These string-only projections accelerate exact string lookups.
            if value is None or isinstance(value, int):
                projected = None
            column: Any = projected
            if projected is None:
                column = EntityRow.payload
                for part in field.split("."):
                    column = column[part]
                column = column.as_string()
            if isinstance(value, bool):
                raise TypeError(f"boolean payload filters are not supported: {field}")
            if isinstance(value, int):
                # Compare the text form. Casting the field to an integer would
                # make PostgreSQL fail the query on any non-numeric value.
                statement = statement.where(column.cast(String) == str(value))
                continue
            if value is None:
                statement = statement.where(column.is_(None))
            elif isinstance(value, str):
                statement = statement.where(column == value)
            else:
                accepted = list(value)
                if not accepted:
                    return None
                statement = statement.where(column.in_(accepted))
        open_claims = OPEN_CLAIM_ROWS.get(model.entity_kind)
        status = filters.get("status")
        if dialect is not None and open_claims is not None and status is not None:
            accepted = [status] if isinstance(status, str) else list(status)
            if accepted and all(
                isinstance(item, str) and item in open_claims for item in accepted
            ):
                statement = statement.where(
                    open_claim_row(EntityRow, model.entity_kind, dialect)
                )
        return statement

    async def find_entities(
        self,
        model: type[EntityT],
        filters: Mapping[str, PayloadFilterValue],
        *,
        engagement_id: str | None = None,
        automation_run_id: str | None = None,
        automation_session_id: str | None = None,
        automation_status: str | Sequence[str] | None = None,
        session_id: str | None = None,
        offset: int = 0,
        limit: int | None = None,
        newest_first: bool = False,
        bulk: bool = True,
    ) -> list[EntityT]:
        """Return the ``model`` rows whose payload matches ``filters``, filtered in SQL.

        ``list_entities`` pages a whole kind oldest first, so a lookup that
        reads its first 1,000-row page and filters in Python stops seeing newer
        rows once Core holds that many records of the kind. Each filter names a
        top-level payload field, or ``"metadata.<key>"`` for one metadata
        entry; a string must equal the field, an integer must equal a field
        the schema types as an integer, a sequence lists the accepted strings
        and ``None`` requires the field to be null or absent. The keyword
        arguments match the indexed projections the table maintains for the
        browser automation kinds, and ``session_id`` the conversation lookup
        of the conversation record kinds; prefer them to the equivalent
        payload field. Rows come back oldest first unless ``newest_first`` is
        set, and ``limit=None`` returns every match.
        """

        if offset < 0:
            raise ValueError("offset cannot be negative")
        if limit is not None and limit < 1:
            raise ValueError("limit must be at least 1")
        statement = self._entity_statement(
            model,
            filters,
            engagement_id=engagement_id,
            automation_run_id=automation_run_id,
            automation_session_id=automation_session_id,
            automation_status=automation_status,
            session_id=session_id,
            dialect=self.database.engine.dialect.name,
        )
        if statement is None:
            return []
        statement = statement.order_by(*_entity_order(newest_first)).offset(offset)
        if limit is not None:
            statement = statement.limit(limit)
        async with self.database.session(bulk=bulk) as session:
            return [
                _row_to_entity(row, model) for row in (await session.scalars(statement))
            ]

    async def subagent_messages(
        self,
        subagent_ids: Sequence[str],
        *,
        direction: str | None = None,
        status: str | None = None,
        awaiting_or_pending: bool = False,
    ) -> list[ChatSubagentMessage]:
        """Read matching messages or one message that can wake a waiting parent."""
        if not subagent_ids:
            return []
        payload = EntityRow.payload
        query = select(EntityRow).where(
            EntityRow.kind == literal("chat_subagent_messages", literal_execute=True),
            payload_key_text(payload, "subagent_id").in_(subagent_ids),
        )
        if direction is not None:
            query = query.where(payload_key_text(payload, "direction") == direction)
        if status is not None:
            query = query.where(payload_key_text(payload, "status") == status)
        if awaiting_or_pending:
            query = query.where(
                or_(
                    payload_key_text(payload, "status") == "pending",
                    payload["awaiting_reply"].as_boolean().is_(True),
                )
            ).limit(1)
        else:
            query = query.order_by(*_entity_order(False))
        with self.database.read_only():
            async with self.database.session(bulk=True) as session:
                return [
                    _row_to_entity(row, ChatSubagentMessage)
                    for row in await session.scalars(query)
                ]

    async def find_entity_versions(
        self,
        model: type[Entity],
        filters: Mapping[str, PayloadFilterValue],
        fields: Sequence[str] = (),
    ) -> list[tuple[str, int, tuple[str | None, ...]]]:
        """``(id, revision, field values)`` of the rows ``find_entities`` matches.

        Each top-level payload field in ``fields`` comes back as text (None
        when absent), and no payload is decoded: a poll can tell whether
        anything it shows changed before it reads the records themselves.
        Every write raises a row's revision, so equal versions mean equal rows.
        """

        statement = self._entity_statement(
            model, filters, dialect=self.database.engine.dialect.name
        )
        if statement is None:
            return []
        statement = statement.with_only_columns(
            EntityRow.id,
            EntityRow.revision,
            *(EntityRow.payload[field].as_string() for field in fields),
        ).order_by(*_entity_order(False))
        async with self.database.session() as session:
            return [
                (str(row[0]), int(row[1]), tuple(row[2:]))
                for row in (await session.execute(statement))
            ]

    async def get_many(
        self, model: type[EntityT], entity_ids: Iterable[str]
    ) -> dict[str, EntityT]:
        """The ``model`` records with these IDs, by ID, in one transaction.

        An ID with no record of the kind is left out, where ``get`` raises.
        """

        ids = sorted({entity_id for entity_id in entity_ids if entity_id})
        found: dict[str, EntityT] = {}
        if not ids:
            return found
        async with self.database.session(bulk=True) as session:
            # Keep SQLite's bind count bounded.
            for start in range(0, len(ids), 500):
                statement = select(EntityRow).where(
                    EntityRow.kind == model.entity_kind,
                    EntityRow.id.in_(ids[start : start + 500]),
                )
                for row in await session.scalars(statement):
                    found[row.id] = _row_to_entity(row, model)
        return found

    async def chat_turn_status_rows(
        self,
        statuses: Sequence[ChatTurnStatus],
        *,
        engagement_id: str | None = None,
    ) -> list[ChatTurnStatusRow]:
        """Read live-turn fields from the status index, oldest first.

        The selected columns are covered by the index; a historical turn's JSON
        overflow pages are never read to decide whether it matches.
        """

        if not statuses:
            return []
        statement = select(
            EntityRow.id,
            EntityRow.engagement_id,
            type_coerce(EntityRow.created_at, String).label("sort_created_at"),
            EntityRow.chat_session_id,
            EntityRow.chat_turn_status,
            EntityRow.chat_turn_recovery_visible,
            EntityRow.chat_turn_core_resume_pending,
        ).where(
            EntityRow.kind == ChatTurn.entity_kind,
            EntityRow.chat_turn_status.in_([status.value for status in statuses]),
        )
        if engagement_id is not None:
            statement = statement.where(EntityRow.engagement_id == engagement_id)
        # SQLite otherwise favors the older (kind, engagement, created_at)
        # index to satisfy ORDER BY and scans every historical turn. Sorting
        # the small matching set here leaves both status queries covering.
        async with self.database.session() as session:
            rows = list((await session.execute(statement)))
            rows.sort(key=lambda row: (row.sort_created_at, row.id))
            return [
                ChatTurnStatusRow(
                    id=row.id,
                    engagement_id=row.engagement_id,
                    session_id=row.chat_session_id,
                    status=ChatTurnStatus(row.chat_turn_status),
                    recovery_visible=bool(row.chat_turn_recovery_visible),
                    core_resume_pending=bool(row.chat_turn_core_resume_pending),
                )
                for row in rows
            ]

    async def running_chat_call_turns(self) -> list[RunningChatCallTurn]:
        """List running chat tool calls with their turn's revision and status.

        Reads the calls' indexed status columns and their small payloads, then
        the turns' revision and projected status by primary key. A turn's
        payload, which can be large, is never read, so a periodic pass can
        skip a turn that has not changed without hydrating it.
        """

        turn_id = EntityRow.payload["chat_turn_id"].as_string()
        async with self.database.session(bulk=True) as session:
            calls = (
                await session.execute(
                    select(EntityRow.id, turn_id.label("turn_id"))
                    .where(
                        EntityRow.kind == ToolCall.entity_kind,
                        EntityRow.tool_call_status == ToolCallStatus.RUNNING.value,
                        EntityRow.tool_call_origin == ToolCallOrigin.CHAT.value,
                    )
                    .order_by(*_entity_order(False))
                )
            ).all()
        turn_ids = sorted({row.turn_id for row in calls if row.turn_id})
        turns: dict[str, tuple[int, str | None]] = {}
        for start in range(0, len(turn_ids), 1000):
            async with self.database.session(bulk=True) as session:
                for row in await session.execute(
                    select(
                        EntityRow.id, EntityRow.revision, EntityRow.chat_turn_status
                    ).where(
                        EntityRow.kind == ChatTurn.entity_kind,
                        EntityRow.id.in_(turn_ids[start : start + 1000]),
                    )
                ):
                    turns[row.id] = (row.revision, row.chat_turn_status)
        return [
            RunningChatCallTurn(
                call_id=row.id,
                turn_id=row.turn_id,
                turn_revision=turns.get(row.turn_id, (None, None))[0],
                turn_status=turns.get(row.turn_id, (None, None))[1],
            )
            for row in calls
            if row.turn_id
        ]

    async def iter_chat_turn_recovery_candidates(self) -> AsyncIterator[ChatTurn]:
        """Hydrate only interrupted turns whose recovery may still be pending.

        Read IDs and sort keys from the covering status index before loading
        payloads. Missing projections are legacy candidates too; the caller
        must recheck the hydrated status and recovery fields. Keep the two
        status seeks separate and sort their small result in Python so SQLite
        does not choose a historical scan just to satisfy ORDER BY.
        """

        lookup = select(
            EntityRow.id,
            type_coerce(EntityRow.created_at, String).label("sort_created_at"),
        ).where(EntityRow.kind == ChatTurn.entity_kind)
        async with self.database.session(bulk=True) as session:
            candidates = list(
                await session.execute(
                    lookup.where(
                        EntityRow.chat_turn_status == ChatTurnStatus.INTERRUPTED.value,
                        EntityRow.chat_turn_recovery_visible.is_not(False),
                    )
                )
            )
            candidates.extend(
                await session.execute(
                    lookup.where(EntityRow.chat_turn_status.is_(None))
                )
            )
        candidates.sort(key=lambda row: (row.sort_created_at, row.id))
        ids = list(dict.fromkeys(row.id for row in candidates))
        statement = select(EntityRow).where(EntityRow.kind == ChatTurn.entity_kind)
        async for turn in self._iter_readable_ids(ChatTurn, statement, ids, 1000):
            yield turn

    async def chat_session_agent_rows(
        self,
        *,
        engagement_id: str | None = None,
        session_ids: Collection[str] | None = None,
        include_temporary: bool = False,
    ) -> list[ChatSessionAgentRow]:
        """Fetch only the conversation fields needed by live-agent readers."""

        identifiers = sorted(set(session_ids)) if session_ids is not None else None
        if identifiers == []:
            return []
        rows: list[ChatSessionAgentRow] = []
        chunks = (
            [
                identifiers[index : index + 500]
                for index in range(0, len(identifiers), 500)
            ]
            if identifiers is not None
            else [None]
        )
        async with self.database.session() as session:
            for chunk in chunks:
                statement = select(
                    EntityRow.id,
                    EntityRow.engagement_id,
                    EntityRow.payload["title"].as_string().label("title"),
                    EntityRow.payload["backend"].as_string().label("backend"),
                    EntityRow.payload["model"].as_string().label("model"),
                    EntityRow.payload["metadata"].label("metadata"),
                ).where(EntityRow.kind == ChatSession.entity_kind)
                if engagement_id is not None:
                    statement = statement.where(
                        EntityRow.engagement_id == engagement_id
                    )
                if chunk is not None:
                    statement = statement.where(EntityRow.id.in_(chunk))
                if not include_temporary:
                    statement = statement.where(not_temporary_chat_session())
                statement = statement.order_by(*_entity_order(False))
                rows.extend(
                    ChatSessionAgentRow(
                        id=row.id,
                        engagement_id=row.engagement_id,
                        title=row.title,
                        backend=row.backend,
                        model=row.model,
                        metadata=row.metadata or {},
                    )
                    for row in (await session.execute(statement))
                )
        return rows

    async def count_entities(
        self,
        model: type[Entity],
        filters: Mapping[str, PayloadFilterValue] | None = None,
        *,
        engagement_id: str | None = None,
    ) -> int:
        """Count payload-filtered records without materializing a project list."""

        statement = self._entity_statement(
            model,
            filters or {},
            engagement_id=engagement_id,
            dialect=self.database.engine.dialect.name,
        )
        if statement is None:
            return 0
        async with self.database.session() as session:
            return int(
                (
                    await session.scalar(
                        statement.with_only_columns(func.count(EntityRow.id)).order_by(
                            None
                        )
                    )
                )
                or 0
            )

    async def work_stage_counts(
        self, engagement_ids: Sequence[str]
    ) -> list[tuple[str | None, str | None, bool, int]]:
        """Work item counts grouped by stage, kind and open, for a project tree.

        An item is open unless its status is ``done``; a final outcome always
        sets ``done``. Rows are ``(stage, kind, open, count)``; the grouping
        happens in the database so a large tree is never loaded item by item.
        """

        ids = list(dict.fromkeys(engagement_ids))
        if not ids:
            return []
        stage = EntityRow.payload["stage"].as_string()
        kind = EntityRow.payload["kind"].as_string()
        is_open = func.coalesce(EntityRow.payload["status"].as_string(), "") != "done"
        rows: list[tuple[str | None, str | None, bool, int]] = []
        async with self.database.session() as session:
            # Bounded IN lists keep each statement's bind count small.
            for start in range(0, len(ids), 500):
                statement = (
                    select(stage, kind, is_open, func.count(EntityRow.id))
                    .where(EntityRow.kind == "work_items")
                    .where(EntityRow.engagement_id.in_(ids[start : start + 500]))
                    .group_by(stage, kind, is_open)
                )
                for row in (await session.execute(statement)).all():
                    rows.append((row[0], row[1], bool(row[2]), int(row[3])))
        return rows

    async def open_work_items_at_stage(
        self, engagement_ids: Sequence[str], stage: str, *, limit: int = 5
    ) -> list[WorkItem]:
        """Open Work items at one stage across a project tree, newest first."""

        ids = list(dict.fromkeys(engagement_ids))
        found: list[WorkItem] = []
        async with self.database.session() as session:
            for start in range(0, len(ids), 500):
                statement = (
                    select(EntityRow)
                    .where(EntityRow.kind == "work_items")
                    .where(EntityRow.engagement_id.in_(ids[start : start + 500]))
                    .where(EntityRow.payload["stage"].as_string() == stage)
                    .where(
                        func.coalesce(EntityRow.payload["status"].as_string(), "")
                        != "done"
                    )
                    .order_by(*_entity_order(True))
                    .limit(limit)
                )
                for row in (await session.scalars(statement)).all():
                    found.append(_row_to_entity(row, WorkItem))
        found.sort(key=lambda item: (item.updated_at, item.id), reverse=True)
        return found[:limit]

    async def list_latest_entities(
        self,
        model: type[EntityT],
        filters: Mapping[str, PayloadFilterValue] | None = None,
        *,
        engagement_id: str | None = None,
        automation_run_id: str | None = None,
        limit: int = 1000,
    ) -> list[EntityT]:
        """Return the newest ``limit`` rows matching ``filters``, oldest first.

        A bounded view of a kind that keeps growing, such as captured traffic
        or pending intercepts, has to show the latest records. Reading the
        oldest page instead hides every new row once the kind passes the
        bound. The window is taken from the newest end and returned in the
        chronological order the views already render.
        """

        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        rows = await self.find_entities(
            model,
            filters or {},
            engagement_id=engagement_id,
            automation_run_id=automation_run_id,
            newest_first=True,
            limit=limit,
        )
        rows.reverse()
        return rows

    async def iter_readable_entities(
        self,
        model: type[EntityT],
        filters: Mapping[str, PayloadFilterValue] | None = None,
        *,
        engagement_id: str | None = None,
        session_id: str | None = None,
        page_size: int = 1000,
    ) -> AsyncIterator[EntityT]:
        """Yield the ``model`` records matching ``filters`` oldest first, skipping unreadable rows.

        ``list_entities`` and ``find_entities`` raise ``CorruptRecordError``
        for a whole page as soon as one row fails validation. A reference scan,
        or a startup or recovery pass over every in-flight record, then failed
        the operation that ran it once any record anywhere was unreadable:
        one bad row kept Core from starting. Scans only need the readable rows;
        each skipped row is recorded with its kind and id so the corruption
        stays visible. ``filters`` and the keyword filters mean what they mean
        for ``find_entities``.

        The matching ids are read first and their records a page at a time, so
        a caller that moves records out of ``filters`` while it iterates, as a
        recovery pass does, still reaches every record that matched.
        """

        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be between 1 and 1000")
        statement = self._entity_statement(
            model,
            filters or {},
            engagement_id=engagement_id,
            session_id=session_id,
            dialect=self.database.engine.dialect.name,
        )
        if statement is None:
            return
        async for _entity in self._iter_readable_statement(model, statement, page_size):
            yield _entity

    async def iter_entity_fields(
        self,
        model: type[Entity],
        fields: Mapping[str, str],
        *,
        updated_since: datetime | None = None,
        page_size: int = 500,
    ) -> AsyncIterator[tuple[str, datetime, dict[str, Any]]]:
        """Yield ``(id, updated_at, values)`` for one kind, least recently updated first.

        Only the named payload paths (``"usage"``, ``"usage.total_tokens"``)
        leave the database, so totalling a field over a kind with large
        records moves a few bytes per row instead of whole payloads. A value
        is the JSON value at its path, or None when the path is absent.
        ``updated_since`` keeps rows updated at or after it, through the
        ``(kind, updated_at)`` index. Rows are paged by ``(updated_at, id)``.
        """

        if not 1 <= page_size <= 10_000:
            raise ValueError("page_size must be between 1 and 10000")
        columns: list[Any] = []
        for name, path in fields.items():
            column: Any = EntityRow.payload
            for part in path.split("."):
                column = column[part]
            columns.append(column.label(name))
        after: tuple[datetime, str] | None = None
        while True:
            statement = select(EntityRow.id, EntityRow.updated_at, *columns).where(
                EntityRow.kind == model.entity_kind
            )
            if updated_since is not None:
                statement = statement.where(EntityRow.updated_at >= updated_since)
            if after is not None:
                # The plain lower bound keeps an ordered index scan that stops
                # at the page limit; an OR alone makes PostgreSQL read every
                # later row's payload before it sorts.
                statement = statement.where(
                    EntityRow.updated_at >= after[0],
                    or_(EntityRow.updated_at > after[0], EntityRow.id > after[1]),
                )
            statement = statement.order_by(EntityRow.updated_at, EntityRow.id).limit(
                page_size
            )
            async with self.database.session(bulk=True) as session:
                rows = (await session.execute(statement)).all()
            for row in rows:
                yield (
                    row.id,
                    row.updated_at,
                    {name: row._mapping[name] for name in fields},
                )
            if len(rows) < page_size:
                return
            after = (rows[-1].updated_at, rows[-1].id)

    async def iter_reference_candidates(
        self,
        model: type[EntityT],
        references: Sequence[tuple[str, str, bool]],
        *,
        engagement_id: str | None = None,
    ) -> AsyncIterator[EntityT]:
        """Hydrate only potential references; callers still validate each match.

        A scalar compares exactly; an array uses JSON element equality. Never
        limit by owner unless the caller's contract explicitly allows it:
        legacy cross-project references must still protect their targets.
        """

        statement = self._entity_statement(model, {}, engagement_id=engagement_id)
        assert statement is not None
        predicates: list[ColumnElement[bool]] = []
        for field, target_id, many in references:
            value = EntityRow.payload[field]
            if not many:
                predicates.append(value.as_string() == target_id)
                continue
            if self.database.engine.dialect.name == "postgresql":
                from sqlalchemy.dialects.postgresql import JSONB

                array = sql_cast(value, JSONB)
                safe_array = case(
                    (func.jsonb_typeof(array) == "array", array),
                    else_=sql_cast([], JSONB),
                )
                members = (
                    func.jsonb_array_elements_text(safe_array)
                    .table_valued("value")
                    .render_derived()
                )
            else:
                members = func.json_each(value).table_valued("value")
            predicates.append(
                exists(
                    select(1).select_from(members).where(members.c.value == target_id)
                )
            )
        if predicates:
            async for _entity in self._iter_readable_statement(
                model, statement.where(or_(*predicates)), 1000
            ):
                yield _entity

    async def iter_root_butler_chats(
        self, *, engagement_id: str | None = None
    ) -> AsyncIterator[ChatSession]:
        """Yield unarchived root Butler chats oldest first, filtered in SQL.

        A project can hold thousands of chats and Core thousands of projects,
        but only a handful of these; reading them any other way loads the rest.
        """

        statement = self._entity_statement(
            ChatSession,
            {"parent_session_id": None, "metadata.archived_at": None},
            engagement_id=engagement_id,
        )
        assert statement is not None
        statement = statement.where(
            EntityRow.payload["metadata"]["control_assistant"].as_boolean().is_(True)
        )
        async for session in self._iter_readable_statement(
            ChatSession, statement, 1000
        ):
            yield session

    async def _iter_readable_statement(
        self, model: type[EntityT], statement: Select[tuple[EntityRow]], page_size: int
    ) -> AsyncIterator[EntityT]:
        async with self.database.session(bulk=True) as session:
            ids = list(
                (
                    await session.scalars(
                        statement.with_only_columns(EntityRow.id).order_by(
                            *_entity_order(False)
                        )
                    )
                )
            )
        async for entity in self._iter_readable_ids(model, statement, ids, page_size):
            yield entity

    async def _iter_readable_ids(
        self,
        model: type[EntityT],
        statement: Select[tuple[EntityRow]],
        ids: Sequence[str],
        page_size: int,
    ) -> AsyncIterator[EntityT]:
        for start in range(0, len(ids), page_size):
            page = ids[start : start + page_size]
            async with self.database.session(bulk=True) as session:
                rows = {
                    row.id: row
                    for row in (
                        await session.scalars(statement.where(EntityRow.id.in_(page)))
                    )
                }
                # A row deleted, or no longer matching, since the ids were
                # read is left out.
                readable = readable_entities(
                    (rows[entity_id] for entity_id in page if entity_id in rows),
                    model,
                )
            for _entity in readable:
                yield _entity

    async def count(
        self,
        model: type[Entity],
        *,
        engagement_id: str | None = None,
        include_temporary: bool = False,
    ) -> int:
        statement = select(func.count(EntityRow.id)).where(
            EntityRow.kind == model.entity_kind
        )
        if model.entity_kind == "chat_sessions" and not include_temporary:
            statement = statement.where(not_temporary_chat_session())
        if model.entity_kind == "engagements":
            statement = statement.where(not_reserved_project())
        if engagement_id is not None:
            statement = statement.where(EntityRow.engagement_id == engagement_id)
        async with self.database.session() as session:
            return int((await session.scalar(statement)) or 0)

    async def update(
        self,
        model: type[EntityT],
        entity_id: str,
        changes: dict[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> EntityT:
        async with self.transaction() as transaction:
            return await transaction.update(
                model,
                entity_id,
                changes,
                expected_revision=expected_revision,
            )

    async def relink_project_workspace(
        self, engagement_id: str, workspace_path: str, *, expected_revision: int
    ) -> Engagement:
        """Change one project's folder only when no old workspace can be reused.

        SQLite takes the writer lock before the preflight. PostgreSQL locks the
        project row, and the optimistic revision protects the final write.
        Terminal and reviewed-execution process locks are held by the API route.
        """

        in_use = (
            (
                "chat_turns",
                {
                    "queued",
                    "routing",
                    "waiting_approval",
                    "waiting_callback",
                    "finalizing",
                },
                "chat turn",
            ),
            ("chat_goals", {"running", "blocked"}, "resumable goal"),
            (
                "runs",
                {
                    "queued",
                    "planning",
                    "running",
                    "waiting_approval",
                    "paused",
                    "cancelling",
                },
                "mission",
            ),
            (
                "harness_sessions",
                {"starting", "idle", "running", "waiting_approval", "interrupted"},
                "harness session",
            ),
            (
                "automation_sessions",
                {"starting", "ready", "closing"},
                "command session",
            ),
            ("notebook_runs", {"queued", "running"}, "Notebook run"),
            (
                "operator_executions",
                {"queued", "running", "cancelling"},
                "reviewed execution",
            ),
            ("native_hook_executions", {"running"}, "native hook"),
        )
        async with self.transaction(immediate=True) as transaction:
            row = await transaction.session.get(
                EntityRow, engagement_id, with_for_update=True
            )
            if row is None or row.kind != Engagement.entity_kind:
                raise NotFoundError(f"engagements entity not found: {engagement_id}")
            project = _row_to_entity(row, Engagement)
            if project.revision != expected_revision:
                raise revision_conflict(
                    Engagement.entity_kind,
                    engagement_id,
                    expected_revision,
                    project.revision,
                )
            if project.workspace_path == workspace_path:
                return project
            for kind, statuses, label in in_use:
                active = await transaction.session.scalar(
                    select(EntityRow.id)
                    .where(
                        EntityRow.kind == kind,
                        EntityRow.engagement_id == engagement_id,
                        EntityRow.payload["status"].as_string().in_(statuses),
                    )
                    .limit(1)
                )
                if active is not None:
                    raise ConflictError(
                        f"project has a {label} that can still use its current folder; "
                        "complete or close it before relinking"
                    )
            interrupted_turns = await transaction.session.scalars(
                select(EntityRow).where(
                    EntityRow.kind == ChatTurn.entity_kind,
                    EntityRow.engagement_id == engagement_id,
                    EntityRow.payload["status"].as_string() == "interrupted",
                )
            )
            if any(_recovery_pending(item.payload) for item in interrupted_turns):
                raise ConflictError(
                    "project has an interrupted chat turn awaiting recovery; "
                    "complete or close it before relinking"
                )
            paused_goals = await transaction.session.scalars(
                select(EntityRow).where(
                    EntityRow.kind == ChatGoal.entity_kind,
                    EntityRow.engagement_id == engagement_id,
                    EntityRow.payload["status"].as_string() == "paused",
                )
            )
            if any(
                not item.payload.get("metadata", {}).get("handoff_target_session_id")
                for item in paused_goals
            ):
                raise ConflictError(
                    "project has a paused goal that can resume; "
                    "complete or close it before relinking"
                )
            interrupted_runs = await transaction.session.scalars(
                select(EntityRow).where(
                    EntityRow.kind == AgentRun.entity_kind,
                    EntityRow.engagement_id == engagement_id,
                    EntityRow.payload["status"].as_string() == "interrupted",
                )
            )
            if any(
                item.payload.get("backend") == RunBackend.NATIVE.value
                for item in interrupted_runs
            ):
                raise ConflictError(
                    "project has an interrupted native mission that can resume; "
                    "complete or close it before relinking"
                )
            queues = await transaction.session.scalars(
                select(EntityRow).where(
                    EntityRow.kind == ChatQueue.entity_kind,
                    EntityRow.engagement_id == engagement_id,
                )
            )
            if any(
                any(
                    item.get("status") not in {"complete", "cancelled"}
                    for item in queue.payload.get("items", [])
                )
                for queue in queues
            ):
                raise ConflictError(
                    "project has a queued or reviewable chat follow-up; "
                    "complete or remove it before relinking"
                )
            metadata = dict(project.metadata)
            metadata.pop("notebook_file_index", None)
            return await transaction.update(
                Engagement,
                engagement_id,
                {"workspace_path": workspace_path, "metadata": metadata},
                expected_revision=expected_revision,
            )

    async def update_with_event(
        self,
        model: type[EntityT],
        entity_id: str,
        changes: dict[str, Any],
        *,
        expected_revision: int,
        run_id: str,
        event_type: str,
        event_payload: dict[str, Any],
        actor_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> tuple[EntityT, RunEvent]:
        """Atomically persist an entity transition and its audit event."""

        _check_model_update(model)
        protected = {"id", "created_at", "updated_at", "revision"}.intersection(changes)
        if protected:
            raise ValueError(f"cannot patch protected fields: {sorted(protected)}")
        connection = await self.database.connect()
        try:
            (await self._begin_run_write(connection, run_id))
            existing_event = await self._event_for_idempotency_key(
                connection, run_id, idempotency_key
            )
            if existing_event is not None:
                self._validate_idempotent_event(
                    existing_event,
                    event_type=event_type,
                    payload=event_payload,
                    actor_id=actor_id,
                )
                referenced_ids = {
                    value
                    for key, value in existing_event.payload.items()
                    if key.endswith("_id") and isinstance(value, str)
                }
                if entity_id != run_id and entity_id not in referenced_ids:
                    raise ConflictError(
                        "idempotency key belongs to a different entity transition"
                    )
                current_row = (
                    (
                        await connection.execute(
                            select(EntityRow).where(
                                EntityRow.id == entity_id,
                                EntityRow.kind == model.entity_kind,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if current_row is None:
                    raise ConflictError(
                        "idempotent event exists but its transitioned entity is missing"
                    )
                current_entity = self._mapping_to_entity(current_row, model)
                (await connection.commit())
                return current_entity, existing_event
            row = (
                (
                    await connection.execute(
                        select(EntityRow).where(
                            EntityRow.id == entity_id,
                            EntityRow.kind == model.entity_kind,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise NotFoundError(
                    f"{model.entity_kind} entity not found: {entity_id}"
                )
            if int(row["revision"]) != expected_revision:
                raise revision_conflict(
                    model.entity_kind,
                    entity_id,
                    expected_revision,
                    int(row["revision"]),
                )
            payload = dict(row["payload"])
            payload.update(changes)
            payload.update(
                {
                    "id": entity_id,
                    "updated_at": _next_updated_at(payload),
                    "revision": expected_revision + 1,
                }
            )
            updated_entity, _ = validate_update(model, row["payload"], payload, changes)
            result = await connection.execute(
                update(EntityRow)
                .where(
                    EntityRow.id == entity_id,
                    EntityRow.kind == model.entity_kind,
                    EntityRow.revision == expected_revision,
                )
                .values(
                    payload=dump_with_unknown(updated_entity),
                    engagement_id=entity_engagement_id(updated_entity),
                    **_entity_lookup_fields(updated_entity),
                    revision=updated_entity.revision,
                    updated_at=updated_entity.updated_at,
                )
            )
            if result.rowcount != 1:
                raise ConflictError(
                    f"{model.entity_kind} entity {entity_id} transition lost an "
                    f"optimistic lock race (expected revision {expected_revision})"
                )
            event = await self._next_event(
                connection,
                run_id=run_id,
                event_type=event_type,
                payload=event_payload,
                actor_id=actor_id,
                idempotency_key=idempotency_key,
            )
            (
                await connection.execute(
                    insert(RunEventRow).values(**event.model_dump(mode="python"))
                )
            )
            (await connection.commit())
            return updated_entity, event
        except Exception as caught_error:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_006",
                "A handled storage operation raised an exception.",
                caught_error,
                stage="storage",
            )
            (await connection.rollback())
            raise
        finally:
            (await connection.close())

    async def revise_run_with_event(
        self,
        run_id: str,
        plan: Callable[[AgentRun], tuple[dict[str, Any], dict[str, Any]] | None],
        *,
        event_type: str,
        idempotency_key: str,
        entities: Sequence[Entity] = (),
    ) -> tuple[AgentRun, bool]:
        """Commit internal run bookkeeping and its event from one locked read.

        ``entities`` are records the event announces, created with it or not
        at all.

        The planner is synchronous and must not execute a tool or replay work.
        Client-facing updates retain their strict expected-revision checks.
        """

        async with self.transaction(immediate=True) as transaction:
            # AgentRun rows are project-owned. Preserve the existing run-event
            # order (execution authority, run stream, entity row) without
            # introducing a global-row lock ahead of the stream lock.
            if self.database.engine.dialect.name == "postgresql":
                await transaction.session.execute(
                    text(f"SELECT pg_advisory_xact_lock({per_id_key('run_id')})"),
                    {"run_id": run_id},
                )
            row = await transaction.session.scalar(
                select(EntityRow)
                .where(EntityRow.id == run_id, EntityRow.kind == AgentRun.entity_kind)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if row is None:
                raise NotFoundError(f"runs entity not found: {run_id}")
            run = _row_to_entity(row, AgentRun)
            existing = await transaction.session.scalar(
                select(RunEventRow).where(
                    RunEventRow.run_id == run_id,
                    RunEventRow.idempotency_key == idempotency_key,
                )
            )
            if existing is not None:
                if existing.event_type != event_type:
                    raise ConflictError("idempotency key belongs to another run event")
                return run, False
            planned = plan(run)
            if planned is None:
                return run, False
            changes, payload = planned
            for entity in entities:
                await transaction.add(entity)
            updated = await transaction.update(
                AgentRun, run.id, changes, expected_revision=run.revision
            )
            sequence = (
                int(
                    await transaction.session.scalar(
                        select(func.coalesce(func.max(RunEventRow.sequence), 0)).where(
                            RunEventRow.run_id == run_id
                        )
                    )
                    or 0
                )
                + 1
            )
            event = RunEvent(
                run_id=run_id,
                sequence=sequence,
                event_type=event_type,
                payload=payload,
                idempotency_key=idempotency_key,
            )
            transaction.session.add(RunEventRow(**event.model_dump(mode="python")))
            await transaction.session.flush()
            return updated, True

    async def update_with_operation_event(
        self,
        model: type[EntityT],
        entity_id: str,
        changes: dict[str, Any],
        *,
        expected_revision: int,
        operation_id: str,
        operation_kind: str,
        engagement_id: str,
        event_type: str,
        event_payload: dict[str, Any],
        actor_id: str | None = None,
        idempotency_key: str | None = None,
        occurred_at: datetime | None = None,
    ) -> tuple[EntityT, OperationEvent]:
        """Atomically persist an entity transition and its operation event."""

        _check_model_update(model)
        if not all((operation_id, operation_kind, engagement_id, event_type)):
            raise ValueError("operation event identifiers and type are required")
        protected = {"id", "created_at", "updated_at", "revision"}.intersection(changes)
        if protected:
            raise ValueError(f"cannot patch protected fields: {sorted(protected)}")

        connection = await self.database.connect()
        try:
            (await self._begin_run_write(connection, f"operation:{operation_id}"))
            row = (
                (
                    await connection.execute(
                        select(EntityRow).where(
                            EntityRow.id == entity_id,
                            EntityRow.kind == model.entity_kind,
                        )
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise NotFoundError(
                    f"{model.entity_kind} entity not found: {entity_id}"
                )
            if int(row["revision"]) != expected_revision:
                raise revision_conflict(
                    model.entity_kind,
                    entity_id,
                    expected_revision,
                    int(row["revision"]),
                )

            payload = dict(row["payload"])
            payload.update(changes)
            payload.update(
                {
                    "id": entity_id,
                    "updated_at": _next_updated_at(payload),
                    "revision": expected_revision + 1,
                }
            )
            updated_entity, _ = validate_update(model, row["payload"], payload, changes)
            result = await connection.execute(
                update(EntityRow)
                .where(
                    EntityRow.id == entity_id,
                    EntityRow.kind == model.entity_kind,
                    EntityRow.revision == expected_revision,
                )
                .values(
                    payload=dump_with_unknown(updated_entity),
                    engagement_id=entity_engagement_id(updated_entity),
                    **_entity_lookup_fields(updated_entity),
                    revision=updated_entity.revision,
                    updated_at=updated_entity.updated_at,
                )
            )
            if result.rowcount != 1:
                raise ConflictError(
                    f"{model.entity_kind} entity {entity_id} transition lost an "
                    f"optimistic lock race (expected revision {expected_revision})"
                )

            event = await self._next_operation_event(
                connection,
                operation_id=operation_id,
                operation_kind=operation_kind,
                engagement_id=engagement_id,
                event_type=event_type,
                payload=event_payload,
                actor_id=actor_id,
                idempotency_key=idempotency_key,
                occurred_at=occurred_at,
            )
            (
                await connection.execute(
                    insert(OperationEventRow).values(**event.model_dump(mode="python"))
                )
            )
            (await connection.commit())
            return updated_entity, event
        except Exception as caught_error:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_007",
                "A handled storage operation raised an exception.",
                caught_error,
                stage="storage",
            )
            (await connection.rollback())
            raise
        finally:
            (await connection.close())

    async def replace(
        self,
        model: type[EntityT],
        entity_id: str,
        replacement: EntityT,
        *,
        expected_revision: int | None = None,
    ) -> EntityT:
        if replacement.id != entity_id:
            raise ValueError("replacement id must match the resource id")
        existing = await self.get(model, entity_id)
        changes = replacement.model_dump(
            mode="python", exclude={"id", "created_at", "updated_at", "revision"}
        )
        return await self.update(
            model,
            entity_id,
            changes,
            expected_revision=expected_revision or existing.revision,
        )

    async def delete(
        self,
        model: type[Entity],
        entity_id: str,
        *,
        expected_revision: int | None = None,
    ) -> None:
        async with self.database.session() as session:
            predicates = [
                EntityRow.id == entity_id,
                EntityRow.kind == model.entity_kind,
            ]
            if expected_revision is not None:
                predicates.append(EntityRow.revision == expected_revision)
            result = await session.execute(delete(EntityRow).where(*predicates))
            if result.rowcount != 1:
                if expected_revision is not None:
                    current_revision = await session.scalar(
                        select(EntityRow.revision).where(
                            EntityRow.id == entity_id,
                            EntityRow.kind == model.entity_kind,
                        )
                    )
                    if current_revision is not None:
                        raise revision_conflict(
                            model.entity_kind,
                            entity_id,
                            expected_revision,
                            current_revision,
                        )
                raise NotFoundError(
                    f"{model.entity_kind} entity not found: {entity_id}"
                )
            if model is Engagement:
                await delete_project_linked_memory(session, entity_id)
        if model.entity_kind in EVENT_OWNER_ENTITY_KINDS:
            self.event_history.submit([entity_id])

    async def validate_chat_session_delete(
        self, session_id: str, *, expected_revision: int | None = None
    ) -> list[str]:
        """Raise what ``delete_chat_session`` would raise, without deleting.

        A caller with side effects of its own (closing the vendor sessions the
        chat and its subagents run on) refuses here first, so a refused delete
        leaves the surviving conversation untouched. Returns the harness
        session ids that the delete removes.
        """

        async with self.database.session() as session:
            _row, session_ids = await self._chat_session_delete_scope(
                session, session_id, expected_revision=expected_revision
            )
            return await self._harness_sessions_deleted_with(
                session, session_ids=session_ids
            )

    async def _chat_session_delete_scope(
        self, session: AsyncSession, session_id: str, *, expected_revision: int | None
    ) -> tuple[EntityRow, list[str]]:
        """The conversation row and the chat ids its delete removes.

        Raises ``NotFoundError`` or ``ConflictError`` when the delete must be
        refused: a stale revision, a running subagent, or an active turn.
        Activity probes use mapped columns so execution project scoping applies.
        """

        row = await session.scalar(
            select(EntityRow).where(
                EntityRow.id == session_id,
                EntityRow.kind == "chat_sessions",
            )
        )
        if row is None:
            raise NotFoundError(f"chat_sessions entity not found: {session_id}")
        if expected_revision is not None and row.revision != expected_revision:
            raise revision_conflict(
                "chat_sessions", session_id, expected_revision, row.revision
            )
        # Subagent conversations belong to their parent and go with it, and so
        # do the ones those subagents started, level by level.
        session_ids = [session_id]
        level = [session_id]
        while level:
            subagents = (
                await session.scalars(
                    select(EntityRow.payload).where(
                        payload_lookup(
                            EntityRow, "chat_subagents", "parent_session_id", level
                        )
                    )
                )
            ).all()
            if any(item.get("status") == "running" for item in subagents):
                raise ConflictError(
                    "conversation cannot be deleted while a subagent is running"
                )
            level = [
                child
                for child in dict.fromkeys(
                    str(item["child_session_id"])
                    for item in subagents
                    if item.get("child_session_id")
                )
                if child not in session_ids
            ]
            session_ids.extend(level)
        # What the conversation reports as its pending turn, which also stops
        # a rename or archive: a queued turn is still admitted and run, and an
        # interrupted one awaiting recovery is resumed by Core.
        active_turn = and_(
            EntityRow.kind == "chat_turns",
            EntityRow.chat_session_id.in_(session_ids),
            EntityRow.payload["status"]
            .as_string()
            .in_(
                (
                    "queued",
                    "routing",
                    "waiting_approval",
                    "waiting_callback",
                    "finalizing",
                )
            ),
        )
        interrupted = await session.scalars(
            select(EntityRow.payload).where(
                EntityRow.kind == "chat_turns",
                EntityRow.chat_session_id.in_(session_ids),
                EntityRow.payload["status"].as_string() == "interrupted",
            )
        )
        active_turn_id = await session.scalar(
            select(EntityRow.id).where(active_turn).limit(1)
        )
        if active_turn_id is not None or any(
            _recovery_pending(payload) for payload in interrupted
        ):
            raise ConflictError(
                "conversation cannot be deleted while a response is active"
            )
        active_harness_turn = and_(
            EntityRow.kind == "harness_turns",
            EntityRow.chat_session_id.in_(session_ids),
            EntityRow.payload["status"]
            .as_string()
            .in_(("queued", "running", "waiting_approval")),
        )
        active_harness_turn_id = await session.scalar(
            select(EntityRow.id).where(active_harness_turn).limit(1)
        )
        if active_harness_turn_id is not None:
            raise ConflictError(
                "conversation cannot be deleted while a harness turn is active"
            )
        return row, session_ids

    async def _harness_sessions_deleted_with(
        self,
        session: AsyncSession,
        *,
        session_ids: Sequence[str] = (),
        run_id: str | None = None,
    ) -> list[str]:
        """Vendor (harness) sessions only the chats or mission being deleted use.

        Nothing else releases the row once its owner is gone, and a leftover
        row keeps the project and the harness profile from being deleted. A
        chat and a mission can continue on the same vendor session, so one
        that any other chat, mission or harness turn uses stays.
        """

        deleted = or_(
            and_(EntityRow.kind == "chat_sessions", EntityRow.id.in_(session_ids)),
            and_(EntityRow.kind == "runs", EntityRow.id == run_id),
            and_(
                EntityRow.kind == "harness_turns",
                or_(
                    EntityRow.chat_session_id.in_(session_ids),
                    EntityRow.payload["run_id"].as_string() == run_id
                    if run_id is not None
                    else false(),
                ),
            ),
        )
        used = select(EntityRow.harness_session_id).where(
            EntityRow.kind.in_(("chat_sessions", "runs", "harness_turns")),
            EntityRow.harness_session_id.is_not(None),
        )
        candidates = set(await session.scalars(used.where(deleted).distinct()))
        if not candidates:
            return []
        # COALESCE: a mission's harness turn has no chat, and NULL would drop
        # it from the negation instead of keeping its session.
        candidates.difference_update(
            await session.scalars(
                used.where(
                    EntityRow.harness_session_id.in_(sorted(candidates)),
                    not_(func.coalesce(deleted, false())),
                ).distinct()
            )
        )
        return sorted(str(item) for item in candidates)

    @staticmethod
    async def _free_child_goal(
        transaction: StoreTransaction, goal_id: str, session_id: str | None
    ) -> None:
        """Make a goal whose parent is gone a main goal in a main conversation.

        Rosters list main goals and chats only and reach a child through its
        parent, so a child still naming a deleted one is seen nowhere.
        """

        try:
            goal = await transaction.get_locked(ChatGoal, goal_id)
        except CorruptRecordError:  # diagnostic-expected: an unreadable goal is listed nowhere; it must not keep others here
            return
        await transaction.update(
            ChatGoal,
            goal_id,
            {"parent_goal_id": None},
            expected_revision=goal.revision,
        )
        if session_id is None:
            return
        try:
            chat = await transaction.get_locked(ChatSession, session_id)
        except (
            CorruptRecordError,
            NotFoundError,
        ):  # diagnostic-expected: the goal's own chat is gone or unreadable
            return
        await transaction.update(
            ChatSession,
            session_id,
            {
                "parent_session_id": None,
                "metadata": {
                    key: value
                    for key, value in chat.metadata.items()
                    if key
                    not in {"delegated_from_goal_id", "delegated_from_session_id"}
                },
            },
            expected_revision=chat.revision,
        )

    async def free_orphaned_child_goals(self) -> list[str]:
        """Free child goals whose parent an earlier version deleted.

        Writes only the goals that need it and returns their ids.
        """

        child, parent = aliased(EntityRow), aliased(EntityRow)
        parent_id = child.payload["parent_goal_id"].as_string()
        with self.database.read_only():
            async with self.database.session() as session:
                orphans = (
                    await session.execute(
                        select(child.id, child.chat_session_id).where(
                            child.kind == ChatGoal.entity_kind,
                            parent_id.is_not(None),
                            ~exists().where(
                                parent.id == parent_id,
                                parent.kind == ChatGoal.entity_kind,
                            ),
                        )
                    )
                ).all()
        freed: list[str] = []
        for goal_id, session_id in orphans:
            try:
                async with self.transaction() as transaction:
                    await self._free_child_goal(transaction, goal_id, session_id)
            except NotFoundError:  # diagnostic-expected: deleted since it was read
                continue
            freed.append(goal_id)
        return freed

    async def delete_chat_session(
        self, session_id: str, *, expected_revision: int | None = None
    ) -> None:
        """Atomically remove one conversation and its private derived records.

        A long one leaves its finished tool calls and hook runs to be cleared
        in short transactions afterwards (see ``chat_deletion``).
        Its turns' event history follows in the background. A goal started
        under one of its goals, in a conversation of its own, stays and becomes
        a main goal.
        """

        async with self.transaction() as transaction:
            session = transaction.session
            row, session_ids = await self._chat_session_delete_scope(
                session, session_id, expected_revision=expected_revision
            )
            harness_session_ids = await self._harness_sessions_deleted_with(
                session, session_ids=session_ids
            )
            goal_ids = list(
                await session.scalars(
                    select(EntityRow.id).where(
                        EntityRow.kind == "chat_goals",
                        EntityRow.chat_session_id.in_(session_ids),
                    )
                )
            )
            if goal_ids:
                surviving = await session.execute(
                    select(EntityRow.id, EntityRow.chat_session_id).where(
                        payload_lookup(
                            EntityRow, ChatGoal.entity_kind, "parent_goal_id", goal_ids
                        ),
                        EntityRow.chat_session_id.not_in(session_ids),
                    )
                )
                for goal_id, child_session_id in surviving.all():
                    await self._free_child_goal(transaction, goal_id, child_session_id)
            finished = and_(
                EntityRow.kind.in_(DEFERRED_CHAT_KINDS),
                EntityRow.chat_session_id.in_(session_ids),
                or_(
                    EntityRow.kind != ToolCall.entity_kind,
                    EntityRow.tool_call_status.in_(SETTLED_TOOL_CALLS),
                ),
            )
            defer = (
                row.engagement_id is not None
                and len(
                    (
                        await session.scalars(
                            select(EntityRow.id)
                            .where(finished)
                            .limit(CHAT_RECORD_BATCH + 1)
                        )
                    ).all()
                )
                > CHAT_RECORD_BATCH
            )
            if defer:
                assert row.engagement_id is not None
                await transaction.add(
                    ChatDeletion(
                        engagement_id=row.engagement_id, session_ids=session_ids
                    )
                )
            owned_predicates = [
                and_(
                    EntityRow.kind.in_(
                        (
                            "butler_agent_reports",
                            "butler_goal_watches",
                            "butler_monitors",
                            "chat_messages",
                            "chat_turns",
                            "chat_goals",
                            "chat_bookmarks",
                            "chat_queues",
                            "chat_decisions",
                            "chat_plan_directives",
                            "chat_read_cursors",
                            "chat_schedules",
                            "chat_snapshot_parts",
                            "chat_task_plans",
                            "chat_working_notes",
                        )
                    ),
                    EntityRow.chat_session_id.in_(session_ids),
                ),
                and_(
                    # Snapshots and the leaf memories later compactions reuse.
                    EntityRow.kind.in_(("context_snapshots", "context_segments")),
                    EntityRow.payload["owner_type"].as_string() == "chat_session",
                    EntityRow.payload["owner_id"].as_string().in_(session_ids),
                ),
                and_(
                    EntityRow.kind == "approvals",
                    EntityRow.chat_session_id.in_(session_ids),
                ),
                and_(
                    EntityRow.kind == ToolCall.entity_kind,
                    EntityRow.chat_session_id.in_(session_ids),
                    # One without a result goes now, even from a long
                    # conversation, so no recovery finds it.
                    or_(
                        EntityRow.tool_call_status.is_(None),
                        EntityRow.tool_call_status.not_in(SETTLED_TOOL_CALLS),
                    )
                    if defer
                    else true(),
                ),
                and_(
                    EntityRow.kind.in_(("harness_turns", "harness_interactions")),
                    EntityRow.chat_session_id.in_(session_ids),
                ),
                # Workspace checkpoints and native hook runs are captured for a
                # conversation but carry the project's id; left behind they
                # keep an otherwise empty project from being deleted.
                and_(
                    EntityRow.kind.in_(
                        ("native_checkpoints",)
                        if defer
                        else ("native_checkpoints", "native_hook_executions")
                    ),
                    EntityRow.chat_session_id.in_(session_ids),
                ),
                payload_lookup(
                    EntityRow, "chat_subagents", "parent_session_id", session_ids
                ),
                payload_lookup(
                    EntityRow,
                    "chat_subagent_messages",
                    "parent_session_id",
                    session_ids,
                ),
                # What children charged to a goal deleted here. A surviving
                # goal keeps its charges, or a child would be debited twice.
                payload_lookup(
                    EntityRow, "chat_goal_usage_charges", "goal_id", goal_ids
                ),
                # Incoming peer-message records are private to the recipient
                # transcript. Outgoing records survive sender deletion so the
                # recipient keeps durable attribution to the deleted session ID.
                payload_lookup(
                    EntityRow,
                    "chat_agent_messages",
                    "recipient_session_id",
                    session_ids,
                ),
                and_(
                    EntityRow.kind == "chat_sessions",
                    EntityRow.id.in_(session_ids[1:]),
                ),
            ]
            if harness_session_ids:
                owned_predicates.append(
                    and_(
                        EntityRow.kind == "harness_sessions",
                        EntityRow.id.in_(harness_session_ids),
                    )
                )
            owned_records = or_(*owned_predicates)
            # Chat-origin tool calls key their budget counter by the turn id.
            chat_turn_ids = select(EntityRow.id).where(
                EntityRow.kind == "chat_turns",
                EntityRow.chat_session_id.in_(session_ids),
            )
            (
                await session.execute(
                    delete(RunBudgetCounterRow).where(
                        RunBudgetCounterRow.run_id.in_(chat_turn_ids)
                    )
                )
            )
            # Admission rows are keyed by turn id; one left behind names a turn
            # that no longer exists.
            (
                await session.execute(
                    delete(ProviderTurnQueueRow).where(
                        ProviderTurnQueueRow.turn_id.in_(chat_turn_ids)
                    )
                )
            )
            (await _delete_chat_turn_ledgers(session, chat_turn_ids))
            await session.execute(
                delete(ProviderToolManifestRow).where(
                    ProviderToolManifestRow.session_id.in_(session_ids)
                )
            )
            if row.engagement_id is not None:
                await delete_chat_linked_memory(
                    session, row.engagement_id, session_ids, goal_ids
                )
            # The chat and harness turns' run and operation events go once
            # they are gone; the triggers refuse while the owners exist.
            event_owner_ids = list(
                (
                    await session.scalars(
                        select(EntityRow.id).where(
                            owned_records, EntityRow.kind.in_(EVENT_OWNER_ENTITY_KINDS)
                        )
                    )
                )
            )
            (await session.execute(delete(EntityRow).where(owned_records)))
            result = await session.execute(
                delete(EntityRow).where(
                    EntityRow.id == session_id,
                    EntityRow.kind == "chat_sessions",
                    EntityRow.revision == row.revision,
                )
            )
            if result.rowcount != 1:
                raise ConflictError("conversation changed while it was being deleted")
        self.event_history.submit(event_owner_ids)
        if defer:
            self.event_history.clear_chats()

    @staticmethod
    async def _deletable_run(
        session: AsyncSession, run_id: str, expected_revision: int | None
    ) -> EntityRow:
        row = await session.scalar(
            select(EntityRow).where(
                EntityRow.id == run_id,
                EntityRow.kind == "runs",
            )
        )
        if row is None:
            raise NotFoundError(f"runs entity not found: {run_id}")
        if expected_revision is not None and row.revision != expected_revision:
            raise revision_conflict("runs", run_id, expected_revision, row.revision)

        status = row.payload.get("status")
        if status not in {"complete", "failed", "cancelled", "interrupted"}:
            raise ConflictError(
                "mission must be completed, failed, cancelled, or interrupted before deletion"
            )
        return row

    async def validate_run_delete(
        self, run_id: str, *, expected_revision: int | None = None
    ) -> list[str]:
        """Raise what ``delete_run`` would raise, without deleting.

        Returns the harness session ids that the delete removes, so the caller
        can close their vendor processes first.
        """

        async with self.database.session() as session:
            await self._deletable_run(session, run_id, expected_revision)
            return await self._harness_sessions_deleted_with(session, run_id=run_id)

    async def delete_run(
        self, run_id: str, *, expected_revision: int | None = None
    ) -> None:
        """Atomically remove a terminal mission and its execution records.

        Its event history follows in the background.
        """

        async with self.database.session() as session:
            row = await self._deletable_run(session, run_id, expected_revision)
            harness_session_ids = await self._harness_sessions_deleted_with(
                session, run_id=run_id
            )
            (
                await session.execute(
                    delete(RunBudgetCounterRow).where(
                        RunBudgetCounterRow.run_id == run_id
                    )
                )
            )
            owned_records = or_(
                and_(
                    EntityRow.kind.in_(
                        (
                            "tasks",
                            "agent_attempts",
                            "tool_calls",
                            "approvals",
                            "harness_turns",
                            "harness_interactions",
                            # Browser autonomy is leased to one run; a
                            # surviving lease refuses the next one on
                            # that browser session until it expires.
                            "browser_automation_leases",
                            "browser_commands",
                            "browser_proxy_rules",
                        )
                    ),
                    EntityRow.payload["run_id"].as_string() == run_id,
                ),
                and_(
                    EntityRow.kind.in_(("context_snapshots", "context_segments")),
                    EntityRow.payload["owner_type"].as_string() == "agent_run",
                    EntityRow.payload["owner_id"].as_string() == run_id,
                ),
                and_(
                    EntityRow.kind == "harness_sessions",
                    EntityRow.id.in_(harness_session_ids),
                ),
            )
            # Their event history goes once they are gone.
            event_owner_ids = [
                run_id,
                *(
                    await session.scalars(
                        select(EntityRow.id).where(
                            owned_records, EntityRow.kind.in_(EVENT_OWNER_ENTITY_KINDS)
                        )
                    )
                ),
            ]
            (await session.execute(delete(EntityRow).where(owned_records)))
            result = await session.execute(
                delete(EntityRow).where(
                    EntityRow.id == run_id,
                    EntityRow.kind == "runs",
                    EntityRow.revision == row.revision,
                )
            )
            if result.rowcount != 1:
                raise ConflictError("mission changed while it was being deleted")
        self.event_history.submit(event_owner_ids)

    async def delete_archived_engagement(
        self, engagement_id: str, *, expected_revision: int
    ) -> None:
        """Remove an idle archive atomically, never its files.

        Its event history follows in the background.
        """
        from .application_model.persistence import graphs, edits
        from .database import ResourceRelationRow
        from .terminal_history import TerminalCommandRow, TerminalCommandPreferenceRow

        async with self.database.session() as session:
            # Acquire the writer lock before inspecting children; a concurrent
            # restore or new turn cannot interleave with the checked deletion.
            # An execution worker's SQL scope already begins SQLite
            # transactions with BEGIN IMMEDIATE and refuses textual statements.
            if (
                self.database.engine.dialect.name == "sqlite"
                and self.database.execution_runtime_id is None
            ):
                (await session.execute(text("BEGIN IMMEDIATE")))
            row = await session.get(EntityRow, engagement_id, with_for_update=True)
            if row is None or row.kind != "engagements":
                raise NotFoundError(f"engagements entity not found: {engagement_id}")
            if row.revision != expected_revision:
                raise ConflictError(
                    "Project changed. Refresh Archived projects and try again."
                )
            if row.payload.get("status") != "archived":
                raise ConflictError(
                    "Archive the project before permanently deleting it."
                )
            # AsyncSession envelopes can remain starting before their first turn or
            # after restart. Only turn records establish unfinished harness work.
            terminal_states = {
                "runs": {"complete", "failed", "cancelled", "interrupted"},
                "chat_turns": {"complete", "failed", "cancelled", "interrupted"},
                "harness_turns": {"complete", "failed", "cancelled", "interrupted"},
                "operator_executions": {
                    "completed",
                    "denied",
                    "timed_out",
                    "cancelled",
                    "failed",
                    "interrupted",
                },
                "command_executions": {
                    "completed",
                    "timed_out",
                    "cancelled",
                    "failed",
                    "interrupted",
                },
                "browser_commands": {"complete", "failed", "cancelled", "expired"},
                "automation_sessions": {"closed", "failed", "interrupted"},
                # A running goal starts its next turn by itself.
                "chat_goals": {"draft", "paused", "blocked", "completed", "cancelled"},
            }
            for kind, allowed in terminal_states.items():
                busy = await session.scalar(
                    select(EntityRow.id)
                    .where(
                        EntityRow.engagement_id == engagement_id,
                        EntityRow.kind == kind,
                        EntityRow.payload["status"].as_string().not_in(allowed),
                    )
                    .limit(1)
                )
                if busy:
                    raise ConflictError(
                        f"Project still has unfinished {kind.replace('_', ' ')}. "
                        "Stop or finish its work and close command sessions before deleting; "
                        "restore the project to access those controls."
                    )
            queues = await session.scalars(
                select(EntityRow).where(
                    EntityRow.engagement_id == engagement_id,
                    EntityRow.kind == "chat_queues",
                )
            )
            if any(
                item.get("status") not in {"complete", "cancelled", "failed"}
                for queue in queues
                for item in queue.payload.get("items", [])
            ):
                raise ConflictError(
                    "Project has queued follow-ups. Restore it and clear the queue before deleting."
                )
            # Counters are keyed by the mission id or, for chat-origin tool
            # calls, by the chat turn id.
            counter_owner_ids = select(EntityRow.id).where(
                EntityRow.engagement_id == engagement_id,
                EntityRow.kind.in_(("runs", "chat_turns")),
            )
            (
                await session.execute(
                    delete(RunBudgetCounterRow).where(
                        RunBudgetCounterRow.run_id.in_(counter_owner_ids)
                    )
                )
            )
            project_chat_turn_ids = select(EntityRow.id).where(
                EntityRow.engagement_id == engagement_id,
                EntityRow.kind == "chat_turns",
            )
            (
                await session.execute(
                    delete(ProviderTurnQueueRow).where(
                        ProviderTurnQueueRow.turn_id.in_(project_chat_turn_ids)
                    )
                )
            )
            (await _delete_chat_turn_ledgers(session, project_chat_turn_ids))
            await session.execute(
                delete(ProviderToolManifestRow).where(
                    ProviderToolManifestRow.project_id == engagement_id
                )
            )
            # Run events are keyed by Missions, chat and harness turns; every
            # operation event carries the project.
            run_owner_ids = list(
                (
                    await session.scalars(
                        select(EntityRow.id).where(
                            EntityRow.engagement_id == engagement_id,
                            EntityRow.kind.in_(RUN_EVENT_OWNER_KINDS),
                        )
                    )
                )
            )
            for table, column in (
                (graphs, graphs.c.project_id),
                (edits, edits.c.project_id),
                (ResourceRelationRow, ResourceRelationRow.project_id),
                (SearchDocumentRow, SearchDocumentRow.project_id),
                (TerminalCommandRow, TerminalCommandRow.engagement_id),
                (
                    TerminalCommandPreferenceRow,
                    TerminalCommandPreferenceRow.engagement_id,
                ),
            ):
                (await session.execute(delete(table).where(column == engagement_id)))
            await delete_project_linked_memory(session, engagement_id)
            # Storage rows name their source, not the project. Remove them with
            # the project's sources, or their alerts stay pending forever.
            source_ids = list(
                await session.scalars(
                    select(EntityRow.id).where(
                        EntityRow.engagement_id == engagement_id,
                        EntityRow.kind == "storage_sources",
                    )
                )
            )
            if source_ids:
                (
                    await session.execute(
                        delete(EntityRow).where(
                            EntityRow.kind.in_(_SOURCE_OWNED_STORAGE_KINDS),
                            EntityRow.payload["source_id"].as_string().in_(source_ids),
                        )
                    )
                )
            (
                await session.execute(
                    delete(EntityRow).where(EntityRow.engagement_id == engagement_id)
                )
            )
        self.event_history.submit(run_owner_ids, [engagement_id])

    async def engagement_has_dependents(
        self,
        engagement_id: str,
        *,
        exclude_entity_ids: Sequence[str] = (),
    ) -> bool:
        """Return whether any persisted child is owned by this engagement."""

        predicate = and_(
            EntityRow.engagement_id == engagement_id,
            EntityRow.kind != "engagements",
        )
        if exclude_entity_ids:
            predicate = and_(predicate, EntityRow.id.not_in(exclude_entity_ids))
        # A mapped column keeps this read valid in an execution worker, which
        # refuses a Core EXISTS over a project table.
        statement = select(EntityRow.id).where(predicate).limit(1)
        async with self.database.session() as session:
            return (await session.scalar(statement)) is not None

    async def provider_has_history_references(self, provider_id: str) -> bool:
        """Return whether durable chat or run history references a provider."""

        predicate = or_(
            and_(
                EntityRow.kind == "runs",
                EntityRow.payload["supervisor_provider_id"].as_string() == provider_id,
            ),
            and_(
                EntityRow.kind.in_(
                    ("agent_attempts", "chat_sessions", "chat_messages")
                ),
                EntityRow.payload["provider_profile_id"].as_string() == provider_id,
            ),
        )
        async with self.database.session() as session:
            return bool((await session.scalar(select(exists().where(predicate)))))

    async def overview(self, engagement_id: str | None = None) -> dict[str, Any]:
        # Temporary popup and side-chat sessions are hidden from the conversation list,
        # so the conversation count must leave them out as well.
        statement = (
            select(EntityRow.kind, func.count())
            .where(or_(EntityRow.kind != "chat_sessions", not_temporary_chat_session()))
            .where(or_(EntityRow.kind != "engagements", not_reserved_project()))
            .group_by(EntityRow.kind)
        )
        if engagement_id is not None:
            statement = statement.where(EntityRow.engagement_id == engagement_id)
        async with self.database.session(bulk=True) as session:
            counts = {
                kind: int(count) for kind, count in (await session.execute(statement))
            }
        return {
            "engagement_id": engagement_id,
            "counts": {kind: counts.get(kind, 0) for kind in ENTITY_MODEL_BY_KIND},
            "schema_version": (await self.database.current_schema_version()),
        }

    async def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        actor_id: str | None = None,
        idempotency_key: str | None = None,
        occurred_at: datetime | None = None,
    ) -> RunEvent:
        """Atomically assign the next sequence and append an immutable event.

        SQLite uses ``BEGIN IMMEDIATE`` so concurrent writers cannot calculate the
        same sequence.  An idempotency key returns the original event, allowing a
        recovered worker to safely retry a persisted transition.
        """

        if not run_id or not event_type:
            raise ValueError("run_id and event_type are required")
        connection = await self.database.connect()
        try:
            (await self._begin_run_write(connection, run_id))

            existing_event = await self._event_for_idempotency_key(
                connection, run_id, idempotency_key
            )
            if existing_event is not None:
                self._validate_idempotent_event(
                    existing_event,
                    event_type=event_type,
                    payload=payload,
                    actor_id=actor_id,
                )
                (await connection.commit())
                return existing_event

            event = await self._next_event(
                connection,
                run_id=run_id,
                event_type=event_type,
                payload=payload or {},
                actor_id=actor_id,
                idempotency_key=idempotency_key,
                occurred_at=occurred_at or utc_now(),
            )
            (
                await connection.execute(
                    insert(RunEventRow).values(**event.model_dump(mode="python"))
                )
            )
            (await connection.commit())
            return event
        except Exception as caught_error:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_008",
                "A handled storage operation raised an exception.",
                caught_error,
                stage="storage",
            )
            (await connection.rollback())
            raise
        finally:
            (await connection.close())

    async def replay_events(
        self,
        run_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
        event_type_prefix: str | None = None,
        payload_values: Mapping[str, Sequence[str]] | None = None,
    ) -> list[RunEvent]:
        """Return one run's events after ``after_sequence``, in order.

        ``event_type_prefix`` keeps one family of event types and
        ``payload_values`` keeps only events whose top-level payload field is
        one of the listed values, both filtered in SQL on the run's index.
        """

        if after_sequence < 0:
            raise ValueError("after_sequence cannot be negative")
        if not 1 <= limit <= 10_000:
            raise ValueError("limit must be between 1 and 10000")
        statement = select(RunEventRow).where(
            RunEventRow.run_id == run_id,
            RunEventRow.sequence > after_sequence,
        )
        if event_type_prefix:
            statement = statement.where(
                RunEventRow.event_type.startswith(event_type_prefix, autoescape=True)
            )
        for field_name, accepted in (payload_values or {}).items():
            statement = statement.where(
                RunEventRow.payload[field_name].as_string().in_(list(accepted))
            )
        statement = statement.order_by(RunEventRow.sequence).limit(limit)
        async with self.database.session(bulk=True) as session:
            rows = (await session.scalars(statement)).all()
            return [self._row_to_event(row) for row in rows]

    async def append_prepared_events(
        self, events: Sequence[OperationEvent | RunEvent]
    ) -> list[OperationEvent | RunEvent]:
        """Allocate and append a prepared, non-idempotent batch in one stream."""

        if not events:
            return []
        first = events[0]
        table: type[OperationEventRow] | type[RunEventRow]
        if isinstance(first, OperationEvent):
            table = OperationEventRow
            stream = {
                "operation_id": first.operation_id,
                "operation_kind": first.operation_kind,
                "engagement_id": first.engagement_id,
            }
            stream_filter = table.operation_id == first.operation_id
            write_key = f"operation:{first.operation_id}"
        else:
            table = RunEventRow
            stream = {"run_id": first.run_id}
            stream_filter = table.run_id == first.run_id
            write_key = first.run_id
        rows = [item.model_dump(mode="python") for item in events]
        if any(
            not row["event_type"]
            or row["idempotency_key"] is not None
            or any(row.get(key) != value for key, value in stream.items())
            for row in rows
        ):
            raise ValueError(
                "prepared events require an event type, one stream, and no idempotency keys"
            )

        connection = await self.database.connect()
        try:
            await self._begin_run_write(connection, write_key)
            last_sequence = await connection.scalar(
                select(func.max(table.sequence)).where(stream_filter)
            )
            for sequence, row in enumerate(rows, start=int(last_sequence or 0) + 1):
                row["sequence"] = sequence
            # Named execution parameters keep every row subject to the
            # execution worker's existing per-row ownership validation.
            await connection.execute(insert(table), rows)
            await connection.commit()
        finally:
            # Closing rolls back an uncommitted batch and releases its slot.
            await connection.close()
        return [
            item.model_copy(update={"sequence": row["sequence"]})
            for item, row in zip(events, rows, strict=True)
        ]

    async def append_operation_event(
        self,
        operation_id: str,
        operation_kind: str,
        engagement_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        actor_id: str | None = None,
        idempotency_key: str | None = None,
        occurred_at: datetime | None = None,
    ) -> OperationEvent:
        """Append one replayable, immutable operator-workflow event."""

        if not all((operation_id, operation_kind, engagement_id, event_type)):
            raise ValueError("operation event identifiers and type are required")
        connection = await self.database.connect()
        try:
            (await self._begin_run_write(connection, f"operation:{operation_id}"))
            if idempotency_key:
                existing = (
                    (
                        await connection.execute(
                            select(OperationEventRow).where(
                                OperationEventRow.operation_id == operation_id,
                                OperationEventRow.idempotency_key == idempotency_key,
                            )
                        )
                    )
                    .mappings()
                    .first()
                )
                if existing is not None:
                    event = self._mapping_to_operation_event(existing)
                    if (
                        event.operation_kind != operation_kind
                        or event.engagement_id != engagement_id
                        or event.event_type != event_type
                        or not stored_payload_equals(event.payload, payload or {})
                        or event.actor_id != actor_id
                    ):
                        raise ConflictError(
                            "idempotency key was reused for a different operation event"
                        )
                    (await connection.commit())
                    return event
            last_sequence = await connection.scalar(
                select(func.max(OperationEventRow.sequence)).where(
                    OperationEventRow.operation_id == operation_id
                )
            )
            event = OperationEvent(
                operation_id=operation_id,
                operation_kind=operation_kind,
                engagement_id=engagement_id,
                sequence=int(last_sequence or 0) + 1,
                event_type=event_type,
                payload=payload or {},
                actor_id=actor_id,
                occurred_at=occurred_at or utc_now(),
                idempotency_key=idempotency_key,
            )
            (
                await connection.execute(
                    insert(OperationEventRow).values(**event.model_dump(mode="python"))
                )
            )
            (await connection.commit())
            return event
        except Exception as caught_error:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_009",
                "A handled storage operation raised an exception.",
                caught_error,
                stage="storage",
            )
            (await connection.rollback())
            raise
        finally:
            (await connection.close())

    async def replay_operation_events(
        self,
        operation_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 1000,
        through_sequence: int | None = None,
        event_types: Sequence[str] = (),
        exclude_event_types: Sequence[str] = (),
        payload_values: Mapping[str, Sequence[str]] | None = None,
    ) -> list[OperationEvent]:
        """Return one operation's events after ``after_sequence``, in order.

        ``through_sequence`` caps the range, ``event_types`` keeps only the
        listed event types, ``exclude_event_types`` skips whole event types,
        and ``payload_values`` keeps only events whose top-level payload field
        is one of the listed values. All filtering happens in SQL on the
        ``(operation_id, sequence)`` index.
        """

        if after_sequence < 0:
            raise ValueError("after_sequence cannot be negative")
        if not 1 <= limit <= 10_000:
            raise ValueError("limit must be between 1 and 10000")
        statement = select(OperationEventRow).where(
            OperationEventRow.operation_id == operation_id,
            OperationEventRow.sequence > after_sequence,
        )
        if through_sequence is not None:
            statement = statement.where(OperationEventRow.sequence <= through_sequence)
        if event_types:
            statement = statement.where(
                OperationEventRow.event_type.in_(list(event_types))
            )
        if exclude_event_types:
            statement = statement.where(
                OperationEventRow.event_type.not_in(list(exclude_event_types))
            )
        for field_name, accepted in (payload_values or {}).items():
            statement = statement.where(
                OperationEventRow.payload[field_name].as_string().in_(list(accepted))
            )
        statement = statement.order_by(OperationEventRow.sequence).limit(limit)
        async with self.database.session() as session:
            return [
                self._row_to_operation_event(row)
                for row in (await session.scalars(statement)).all()
            ]

    async def last_operation_event_sequence(self, operation_id: str) -> int:
        """Return the newest sequence recorded for an operation, or 0."""

        statement = select(func.max(OperationEventRow.sequence)).where(
            OperationEventRow.operation_id == operation_id
        )
        async with self.database.session() as session:
            return int((await session.scalar(statement)) or 0)

    async def open_container_terminal_events(self) -> list[OperationEvent]:
        """Read the current heads of terminals that still need recovery."""

        # The projection records the terminal head. Preserve the original
        # recovery behavior if another operation kind ever reused its ID.
        history = aliased(OperationEventRow)
        latest = (
            select(history.id)
            .where(history.operation_id == OpenContainerTerminalRow.operation_id)
            .order_by(history.sequence.desc())
            .limit(1)
            .correlate(OpenContainerTerminalRow)
            .scalar_subquery()
        )
        statement = (
            select(OperationEventRow)
            .select_from(OpenContainerTerminalRow)
            .join(
                OperationEventRow,
                OperationEventRow.id == OpenContainerTerminalRow.event_id,
            )
            .where(OpenContainerTerminalRow.event_id == latest)
            .order_by(
                OpenContainerTerminalRow.engagement_id,
                OpenContainerTerminalRow.operation_id,
            )
        )
        with self.database.read_only():
            async with self.database.session() as session:
                return [
                    self._row_to_operation_event(row)
                    for row in (await session.scalars(statement)).all()
                ]

    async def list_operation_events(
        self, engagement_id: str, *, offset: int = 0, limit: int = 1000
    ) -> list[OperationEvent]:
        if offset < 0 or not 1 <= limit <= 10_000:
            raise ValueError("invalid operation event page")
        statement = (
            select(OperationEventRow)
            .where(OperationEventRow.engagement_id == engagement_id)
            .order_by(OperationEventRow.occurred_at, OperationEventRow.id)
            .offset(offset)
            .limit(limit)
        )
        async with self.database.session() as session:
            return [
                self._row_to_operation_event(row)
                for row in (await session.scalars(statement)).all()
            ]

    async def iter_operation_event_pages(
        self, engagement_id: str, *, page_size: int = 5000
    ) -> AsyncIterator[list[OperationEvent]]:
        """A project's operation events in ``list_operation_events`` order.

        Keyset pages over ``(occurred_at, id)``: no page rereads earlier ones,
        unlike OFFSET pages, so an export of millions of events stays linear.
        """

        if not 1 <= page_size <= 10_000:
            raise ValueError("invalid operation event page")
        after: tuple[datetime, str] | None = None
        while True:
            statement = select(OperationEventRow).where(
                OperationEventRow.engagement_id == engagement_id
            )
            if after is not None:
                statement = statement.where(
                    or_(
                        OperationEventRow.occurred_at > after[0],
                        and_(
                            OperationEventRow.occurred_at == after[0],
                            OperationEventRow.id > after[1],
                        ),
                    )
                )
            statement = statement.order_by(
                OperationEventRow.occurred_at, OperationEventRow.id
            ).limit(page_size)
            async with self.database.session(bulk=True) as session:
                rows = (await session.scalars(statement)).all()
                if rows:
                    after = (rows[-1].occurred_at, rows[-1].id)
                page = [self._row_to_operation_event(row) for row in rows]
            if page:
                yield page
            if len(page) < page_size:
                return

    @staticmethod
    def _row_to_operation_event(row: OperationEventRow) -> OperationEvent:
        occurred_at = row.occurred_at
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        return OperationEvent(
            id=row.id,
            operation_id=row.operation_id,
            operation_kind=row.operation_kind,
            engagement_id=row.engagement_id,
            sequence=row.sequence,
            event_type=row.event_type,
            payload=row.payload,
            actor_id=row.actor_id,
            occurred_at=occurred_at,
            idempotency_key=row.idempotency_key,
        )

    @staticmethod
    def _mapping_to_operation_event(row: Any) -> OperationEvent:
        occurred_at = row["occurred_at"]
        if isinstance(occurred_at, str):
            occurred_at = datetime.fromisoformat(occurred_at)
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        return OperationEvent(
            id=row["id"],
            operation_id=row["operation_id"],
            operation_kind=row["operation_kind"],
            engagement_id=row["engagement_id"],
            sequence=row["sequence"],
            event_type=row["event_type"],
            payload=row["payload"],
            actor_id=row["actor_id"],
            occurred_at=occurred_at,
            idempotency_key=row["idempotency_key"],
        )

    @staticmethod
    def _row_to_event(row: RunEventRow) -> RunEvent:
        occurred_at = row.occurred_at
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        return RunEvent(
            id=row.id,
            run_id=row.run_id,
            sequence=row.sequence,
            event_type=row.event_type,
            payload=row.payload,
            actor_id=row.actor_id,
            occurred_at=occurred_at,
            idempotency_key=row.idempotency_key,
        )

    @staticmethod
    def _mapping_to_event(row: Any) -> RunEvent:
        occurred_at = row["occurred_at"]
        if isinstance(occurred_at, str):
            occurred_at = datetime.fromisoformat(occurred_at)
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        return RunEvent(
            id=row["id"],
            run_id=row["run_id"],
            sequence=row["sequence"],
            event_type=row["event_type"],
            payload=row["payload"],
            actor_id=row["actor_id"],
            occurred_at=occurred_at,
            idempotency_key=row["idempotency_key"],
        )

    @staticmethod
    def _mapping_to_entity(row: Any, model: type[EntityT]) -> EntityT:
        if row["kind"] != model.entity_kind:
            raise CorruptRecordError(
                f"record {row['id']} is {row['kind']}, expected {model.entity_kind}"
            )
        try:
            return decode_stored(model, row["payload"])
        except Exception as exc:
            record_caught_exception(
                "storage",
                "storage.storage.caught_failure_010",
                "A handled storage operation raised an exception.",
                exc,
                stage="storage",
            )
            raise CorruptRecordError(f"record {row['id']} failed validation") from exc

    async def _event_for_idempotency_key(
        self, connection: Any, run_id: str, idempotency_key: str | None
    ) -> RunEvent | None:
        if not idempotency_key:
            return None
        existing = (
            (
                await connection.execute(
                    select(RunEventRow).where(
                        RunEventRow.run_id == run_id,
                        RunEventRow.idempotency_key == idempotency_key,
                    )
                )
            )
            .mappings()
            .first()
        )
        return self._mapping_to_event(existing) if existing is not None else None

    @staticmethod
    def _validate_idempotent_event(
        event: RunEvent,
        *,
        event_type: str,
        payload: dict[str, Any] | None,
        actor_id: str | None,
    ) -> None:
        if (
            event.event_type != event_type
            or not stored_payload_equals(event.payload, payload or {})
            or event.actor_id != actor_id
        ):
            raise ConflictError("idempotency key was reused for a different run event")

    @staticmethod
    async def _next_event(
        connection: Any,
        *,
        run_id: str,
        event_type: str,
        payload: dict[str, Any] | None,
        actor_id: str | None,
        idempotency_key: str | None,
        occurred_at: datetime | None = None,
    ) -> RunEvent:
        last_sequence = await connection.scalar(
            select(func.max(RunEventRow.sequence)).where(RunEventRow.run_id == run_id)
        )
        return RunEvent(
            id=str(uuid4()),
            run_id=run_id,
            sequence=int(last_sequence or 0) + 1,
            event_type=event_type,
            payload=payload or {},
            actor_id=actor_id,
            idempotency_key=idempotency_key,
            occurred_at=occurred_at or utc_now(),
        )

    @staticmethod
    async def _next_operation_event(
        connection: Any,
        *,
        operation_id: str,
        operation_kind: str,
        engagement_id: str,
        event_type: str,
        payload: dict[str, Any] | None,
        actor_id: str | None,
        idempotency_key: str | None,
        occurred_at: datetime | None = None,
    ) -> OperationEvent:
        last_sequence = await connection.scalar(
            select(func.max(OperationEventRow.sequence)).where(
                OperationEventRow.operation_id == operation_id
            )
        )
        return OperationEvent(
            operation_id=operation_id,
            operation_kind=operation_kind,
            engagement_id=engagement_id,
            sequence=int(last_sequence or 0) + 1,
            event_type=event_type,
            payload=payload or {},
            actor_id=actor_id,
            idempotency_key=idempotency_key,
            occurred_at=occurred_at or utc_now(),
        )
