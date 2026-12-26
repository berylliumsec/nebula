"""SQL coordination primitives for the staged multi-process Core rollout.

No process-local lock is an authority. Writers hold the project's SQL row lock
and recheck the database clock before commit. Network calls must happen outside
``fenced``: a lost lease cannot undo an external effect. A claimed command left
by an expired owner becomes uncertain, never automatically queued again. The
one exception is a storage report, which records atomically and idempotently.

These primitives deliberately do not enable overlapping legacy Core processes.
The worker extraction must route *all* execution writes through this boundary.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal, TypeVar
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    and_,
    cast,
    delete,
    func,
    insert,
    or_,
    select,
    text,
    true,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Bundle

from .advisory_keys import per_id_key
from .database import (
    Database,
    DeploymentHostRow,
    EntityRow,
    ProjectOwnershipRow,
    RunEventRow,
    RuntimeCommandRow,
    RuntimeCommandWriteRow,
    RuntimeInstanceRow,
    ProjectHandoffRow,
    RuntimeProcessRow,
)
from .deployment_protocol import GLOBAL_EXECUTION_PROJECT
from .diagnostics import record_caught_exception
from .domain import utc_now

HEARTBEAT_SECONDS = 5
# A renewal still waiting this long asks SQL which sessions block it.
RENEWAL_PROBE_SECONDS = 2.0
LEASE_MS = 30_000
# A worker that cannot reach SQL keeps acting only while a renewal SQL
# acknowledged still proves its lease live, less this margin for stopping its
# own effects, scheduling delay on a loaded host and drift between clocks.
LEASE_SAFETY_MS = 10_000
MAX_STREAM_BATCH = 256
STREAM_EPOCH = "durable-v1"
_STREAM_PREFIX = "chat_stream."
# Storage senders' reports have their own ordered lane, so a source's backlog
# never delays the operator's work or control commands in the same project.
REPORT_LANE: Literal["report"] = "report"
COMMAND_LANES = ("work", "control", REPORT_LANE)
# A source owner keeps ticking its handoff only in these phases.
TICK_PHASES = frozenset({"requested", "finishing", "transferable"})
_DISPATCH_STATES = ("queued", "running", "uncertain")
# A work-lane HTTP command whose response only follows a turn that its route
# already started and committed. It keeps streaming to its viewer, but it no
# longer holds its lane: later project work runs while the turn continues.
HTTP_FOLLOW_COMMAND = "http.follow/v1"
# The internal response header a route sets to say its effects are committed
# and the rest of its streamed body only follows durable state.
FOLLOWS_TURN_HEADER = "x-nebula-follows-turn"
# The request-state key of an awaitable a route calls when the rest of its
# work only waits for or follows a turn it already started, such as a
# non-streamed chat. The command then stops holding its project's work lane.
RUNTIME_RELEASE_LANE_STATE = "runtime_release_lane"


async def release_project_lane(state) -> None:
    """Free this request's work lane if a durable runner is carrying it."""
    release = getattr(state, RUNTIME_RELEASE_LANE_STATE, None)
    if release is not None:
        await release()


_BATCH_BARRIER = "work.batch.barrier/v1"
# A storage sender's report, saved by an API worker under a storage-source
# principal. Recording it is atomic and idempotent by event ID, so a run that
# was interrupted is queued again (a bounded number of times) instead of
# holding its lane as uncertain work.
STORAGE_REPORT_COMMAND = "storage.report/v1"
STORAGE_REPORT_ATTEMPTS = 3
STORAGE_REPORT_INTERRUPTED = {
    "http_status": 503,
    "detail": "The storage report was interrupted; the sender may retry it",
}
STORAGE_REPORT_CANCELLED = {
    "http_status": 401,
    "detail": "The storage source was disabled, revoked, rotated or moved before this report ran",
}
STORAGE_SOURCE_ACTOR_PREFIX = "storage-source:"


class CoordinationConflict(RuntimeError):
    """A request conflicts with durable ownership or a previous receipt."""


# A coordination write that holds the deployment host row waits at most this
# long for each project ownership row lock (lock_timeout bounds every lock
# wait separately, so a multi-row statement may wait this long per row). Execution transactions hold their
# ownership rows FOR KEY SHARE until they commit, for up to the execution
# transaction bound; waiting that long under the host row would queue every
# other host writer (handoff phases, admission, deployment operations), each
# holding one of the supervisor's few pooled connections.
OWNER_LOCK_UNDER_HOST_MS = 500
# Each retry first waits for the owner without the host row, so an attempt
# fails again only if a new execution transaction outlasts the bound.
OWNER_LOCK_ATTEMPTS = 10
_LOCK_NOT_AVAILABLE = "55P03"
_T = TypeVar("_T")


class OwnerLockBusy(Exception):
    """An ownership row lock needed more than the bound under the host row.

    Raised inside a ``write_after_owners`` attempt; that loop rolls back,
    waits for ``statement``'s locks without the host row, and retries.
    """

    def __init__(self, statement) -> None:
        super().__init__("a project ownership row is held by an execution transaction")
        self.statement = statement


class RecoveryBlocked(CoordinationConflict):
    """Recovery cannot prepare while these unresolved effects remain."""

    def __init__(self, blockers: Sequence[str]):
        self.blockers = list(blockers)[:100]
        super().__init__("; ".join(self.blockers[:10]))


class LeaseLost(CoordinationConflict):
    """The caller must stop admitting work and discard authoritative writes."""


class OperationRejected(CoordinationConflict):
    """A dispatcher proved that no effect was admitted before refusing."""


class ShutdownBlocked(OperationRejected):
    """Durable work refused shutdown before anything changed; the text names it."""


class StartAborted(OperationRejected):
    """A worker start failed and its abort was confirmed: nothing was started."""


class DeploymentChanged(OperationRejected):
    """The deployment revision moved after the caller read it; nothing changed.

    A caller whose request depends only on the current state, not on what it
    reviewed, may read the new revision and ask again.
    """


class ProjectRetiring(CoordinationConflict):
    """The project's worker is releasing it; the same request can be retried."""


class LeaseRenewal:
    """The local monotonic bound of this incarnation's last proven renewal.

    ``heartbeat`` sets expiry from the database clock, read after the request
    leaves this process, so an acknowledged renewal proves the runtime and
    project leases live for at least ``LEASE_MS`` after the local moment the
    request started. Nothing is proven before the first acknowledgement.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.renewed_at: float | None = None

    def renewed(self, started: float) -> None:
        """Record a renewal SQL acknowledged; ``started`` is its local start."""
        if self.renewed_at is None or started > self.renewed_at:
            self.renewed_at = started

    def remaining(self) -> float:
        """Seconds this process may still act without reaching SQL."""
        if self.renewed_at is None:
            return 0.0
        window = (LEASE_MS - LEASE_SAFETY_MS) / 1000
        return max(0.0, self.renewed_at + window - self.clock())

    @property
    def spent(self) -> bool:
        """A renewal was proven once and its bound has since run out."""
        return self.renewed_at is not None and self.remaining() <= 0


def project_worker_commands(project_id, states: Sequence[str] = ("queued",)) -> Any:
    """SQL EXISTS for commands in ``states`` that only the project's worker runs.

    Project edits, deletion and every other project-routed write are delivered
    to the execution worker, so a queued one needs a worker even when the
    project has no open chat. Work-batch barriers are committed by the host.
    A running row without an owner belongs to an earlier worker; recovery or
    operator review resolves it, not a new worker.
    """
    return (
        select(RuntimeCommandRow.id)
        .where(
            RuntimeCommandRow.project_id == project_id,
            RuntimeCommandRow.project_id != GLOBAL_EXECUTION_PROJECT,
            RuntimeCommandRow.state.in_(tuple(states)),
            RuntimeCommandRow.name != _BATCH_BARRIER,
        )
        .exists()
    )


def pending_storage_dispatches(project_id, dialect: str) -> Any:
    """SQL EXISTS for a recorded storage alert whose incident chat is not open yet.

    A storage report finishes once it records; the source's project worker then
    opens the incident chat from its dispatch loop. Until it does, the dispatch
    needs that project's worker exactly like queued project work. A dispatch
    belongs to the project its source belongs to now.

    The dispatch side is the exact predicate of the partial index
    ``ix_entities_storage_dispatches_open``, so this check reads only pending
    dispatches however much settled history a Core keeps.
    """
    from sqlalchemy.orm import aliased

    from .query_predicates import open_storage_row, storage_payload_text

    dispatch, source = aliased(EntityRow), aliased(EntityRow)
    return (
        select(dispatch.id)
        .join(
            source,
            source.id == storage_payload_text(dispatch, "source_id", dialect),
        )
        .where(
            open_storage_row(dispatch, "storage_dispatches", dialect),
            source.kind == "storage_sources",
            source.engagement_id == project_id,
        )
        .exists()
    )


def project_own_work(project_id, dialect: str) -> Any:
    """SQL condition: saved work only the project's worker finishes, unasked.

    Nobody has to open or ask for it: a worker that starts takes it up by
    itself, so without one it would wait for an unrelated reason to start the
    project. It is what "Running work continues" means for an archived project
    and does not depend on an open chat:

    - a running goal, which also carries its due schedules, its monitors and
      its armed retry, and a follow-up queue that sends the next message.
      Core moves neither on while their chat is archived, so then they do not
      count;
    - a response that runs or that Core resumes after it stopped, a harness
      turn and a subagent;
    - a Mission that is not settled, including one scheduled for later;
    - a document still being indexed and an export still being built.

    Work that waits for the operator (a paused goal or queue, a response
    waiting for an approval) is not included: the decision itself starts the
    worker.
    """
    from sqlalchemy.orm import aliased

    from .query_predicates import (
        open_claim_row,
        queue_sends_by_itself,
        storage_payload_text,
    )

    def own(row, *conditions):
        return (
            select(row.id).where(row.engagement_id == project_id, *conditions).exists()
        )

    def in_open_chat(row):
        chat = aliased(EntityRow)
        return (
            select(chat.id)
            .where(
                chat.id == row.chat_session_id,
                chat.kind == "chat_sessions",
                chat.payload["metadata"]["archived_at"].as_string().is_(None),
            )
            .exists()
        )

    goal, queue, turn = (aliased(EntityRow) for _ in range(3))
    claims = []
    for kind in ("harness_turns", "chat_subagents", "runs"):
        row = aliased(EntityRow)
        claims.append(own(row, open_claim_row(row, kind, dialect)))
    jobs = []
    for kind, states in (
        ("knowledge", ("indexing",)),
        ("engagement_exports", ("queued", "exporting")),
    ):
        row = aliased(EntityRow)
        jobs.append(
            own(
                row,
                row.kind == kind,
                storage_payload_text(row, "status", dialect).in_(states),
            )
        )
    return or_(
        own(goal, open_claim_row(goal, "chat_goals", dialect), in_open_chat(goal)),
        own(
            turn,
            turn.kind == "chat_turns",
            or_(
                turn.chat_turn_status.in_(
                    ("queued", "routing", "finalizing", "waiting_callback")
                ),
                and_(
                    turn.chat_turn_status == "interrupted",
                    turn.chat_turn_core_resume_pending.is_(True),
                ),
            ),
        ),
        *claims,
        own(queue, queue_sends_by_itself(queue, dialect), in_open_chat(queue)),
        *jobs,
    )


# Typed chat starts. Their accepted turn, messages and the command's binding
# commit in one transaction (``bind_chat_command``), so a command without a
# binding has written nothing of its conversation.
_CHAT_START_COMMANDS = frozenset(("chat.accept/v1", "chat.resume/v1"))
HTTP_INVOKE_COMMAND = "http.invoke/v1"
CHAT_START_ATTEMPTS = 3
# Outcomes of an HTTP request that failed while its live worker ran it. The
# keys match the dead-owner results in runtime_orphan_recovery, so a viewer
# reads one shape whichever way the request was interrupted.
FAILED_SAVED_REQUEST_RESULT = {
    "http_status": 409,
    "detail": "This request failed in the project worker after it saved changes. It was not run again; reload to see what it saved.",
    "failed_in_worker": True,
    "saved_changes": True,
}
FAILED_UNSAVED_REQUEST_RESULT = {
    "http_status": 503,
    "detail": "This request failed in the project worker before it saved anything, and it could not run again. Nothing of it was saved; send it again.",
    "failed_in_worker": True,
    "saved_changes": False,
}
FAILED_REQUEST_RESULT = {
    "http_status": 500,
    "detail": "This request failed in the project worker. It was not retried and may have partly applied; check what it changes before you send it again.",
    "failed_in_worker": True,
}


async def unwritten_request(session, row: RuntimeCommandRow) -> bool | None:
    """Whether a re-runnable HTTP command's last run saved nothing.

    True: its owner recorded the command as re-runnable and no project write
    of it committed. False: it saved something. None: its owner did not
    track it (an older release, or a route that is not re-runnable), so
    nothing is known.
    """
    # A request that released its lane (http.follow/v1) keeps its record.
    if row.name not in {HTTP_INVOKE_COMMAND, HTTP_FOLLOW_COMMAND} or (
        row.runtime_id is None
    ):
        return None
    writes = await session.get(RuntimeCommandWriteRow, row.id)
    if writes is None or (writes.runtime_id, writes.fencing_token) != (
        row.runtime_id,
        row.fencing_token,
    ):
        return None
    return not writes.wrote


async def requeue_unbound_chat_start(session, row: RuntimeCommandRow) -> bool:
    """Run an interrupted chat start or request again when it saved nothing.

    A typed chat start's binding commits atomically with the accepted turn
    and its messages; a re-runnable ``http.invoke/v1`` request's write record
    (``runtime_command_writes``) is marked in the same transaction as any
    project write of its route. Fencing makes a stale owner's transaction
    roll back once the command is queued again, so such a command that also
    published no response is safe to dispatch once more. It is never retried
    past ``CHAT_START_ATTEMPTS`` runs. Returns whether the command was queued.
    """
    from .database import RuntimeChatBindingRow, RuntimeDeliveryRow

    if row.state not in {"running", "uncertain"}:
        return False
    if row.name in _CHAT_START_COMMANDS:
        if await session.get(RuntimeChatBindingRow, row.id) is not None:
            return False
    elif await unwritten_request(session, row) is not True:
        return False
    if await session.scalar(
        select(RuntimeDeliveryRow.id)
        .where(RuntimeDeliveryRow.command_id == row.id)
        .limit(1)
    ):
        return False
    runs = (row.result or {}).get("interrupted_runs")
    runs = (runs if type(runs) is int and runs >= 0 else 0) + 1
    if runs >= CHAT_START_ATTEMPTS:
        return False
    if row.name in {HTTP_INVOKE_COMMAND, HTTP_FOLLOW_COMMAND}:
        await session.execute(
            delete(RuntimeCommandWriteRow).where(
                RuntimeCommandWriteRow.command_id == row.id
            )
        )
    row.state, row.runtime_id, row.fencing_token = "queued", None, None
    row.result = {"interrupted_runs": runs}
    return True


def requeue_interrupted_storage_report(row: RuntimeCommandRow) -> None:
    """Run an interrupted storage report again instead of leaving it uncertain.

    Its response frames commit only with its outcome and recording is atomic
    and idempotent, so nothing of the interrupted run needs reconciliation. A
    report that keeps being interrupted fails retryably for the sender.
    """
    runs = (row.result or {}).get("interrupted_runs")
    runs = (runs if type(runs) is int and runs >= 0 else 0) + 1
    if runs >= STORAGE_REPORT_ATTEMPTS:
        row.state = "failed"
        row.result = {**STORAGE_REPORT_INTERRUPTED, "interrupted_runs": runs}
        return
    row.state, row.runtime_id, row.fencing_token = "queued", None, None
    row.result = {"interrupted_runs": runs}


@dataclass(frozen=True)
class ProjectLease:
    project_id: str
    runtime_id: str
    fencing_token: int


@dataclass(frozen=True)
class CommandReceipt:
    command_id: str
    project_id: str
    sequence: int
    accepted_at_ms: int


@dataclass(frozen=True)
class ClaimedCommand:
    receipt: CommandReceipt
    name: str
    payload: dict[str, Any]
    expected_revision: int | None


@dataclass(frozen=True)
class StreamFrame:
    sequence: int
    event_type: str
    payload: dict[str, Any]
    epoch: str = STREAM_EPOCH


@dataclass(frozen=True)
class DispatchSnapshot:
    """A lock-free read of what a fenced claim for this owner would do now.

    It is a wake-up hint, never an authority: only ``claim_next`` changes state
    and it re-reads everything under the project's fence.
    """

    owned: bool
    lanes: frozenset[str]
    handoff_active: bool


def dispatch_holds(handoff, host, ownership) -> tuple[bool, bool]:
    """Return (held, retiring) for a project's command lanes.

    Shared by ``claim_next`` and ``dispatch_snapshot`` so an idle probe cannot
    disagree with the claim about which lanes may start a command.
    """
    retiring = ownership is not None and bool(ownership.retirement_requested)
    held = (
        (handoff is not None and handoff.admission_held and handoff.phase != "verified")
        or (host is not None and bool(host.shutdown_requested))
        or retiring
    )
    return held, retiring


def head_action(head, lease: ProjectLease) -> Literal["claim", "uncertain"] | None:
    """What a fenced claim does with a lane's head command; None is an empty poll."""
    if head is None or head.state == "uncertain":
        return None
    if head.state == "queued" and head.name == _BATCH_BARRIER:
        # The host commits this typed SQL barrier with its whole batch.
        # Keep it at the lane head so later work cannot overtake it.
        return None
    if head.state == "running":
        if (head.runtime_id, head.fencing_token) != (
            lease.runtime_id,
            lease.fencing_token,
        ):
            # The old worker could have made an external call. Fencing
            # cannot tell us its outcome; do not execute it a second time.
            return "uncertain"
        return None
    return "claim"


def source_handoff_active(handoff, lease: ProjectLease) -> bool:
    """True while this exact owner must keep ticking a handoff as its source."""
    return (
        handoff is not None
        and (handoff.source_runtime_id, handoff.source_fencing_token)
        == (lease.runtime_id, lease.fencing_token)
        and handoff.phase in TICK_PHASES
    )


def _identifier(value: str, name: str, maximum: int = 200) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must contain 1 to {maximum} characters")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _receipt(row: RuntimeCommandRow) -> CommandReceipt:
    return CommandReceipt(row.id, row.project_id, row.sequence, row.accepted_at_ms)


def _renewal_tag(runtime_id: str) -> str:
    return "nebula-lease-renewal:" + runtime_id[:36]


class RuntimeCoordination:
    def __init__(
        self, database: Database, *, probe_database: Database | None = None
    ) -> None:
        self.database = database
        # Where a slow renewal's lock probe runs. A worker gives its lease
        # renewal its own connections, so the probe needs one besides the
        # renewal's; None: this database.
        self.probe_database = probe_database
        # What the current lease renewal waits on, when it waits on a lock.
        self.renewal_wait: str | None = None

    def _clock_ms_expression(self) -> ColumnElement[int]:
        # PostgreSQL CURRENT_TIMESTAMP freezes at transaction start; using it
        # here would let a long transaction commit after its lease expires.
        if self.database.engine.dialect.name == "postgresql":
            value = func.extract("epoch", func.clock_timestamp()) * 1000
        else:
            value = (func.julianday("now") - 2440587.5) * 86_400_000
        return cast(value, BigInteger)

    async def _clock_ms(self, session: AsyncSession) -> int:
        now = await session.scalar(select(self._clock_ms_expression()))
        assert now is not None
        return int(now)

    @asynccontextmanager
    async def _write(self) -> AsyncIterator[AsyncSession]:
        if self.database.task_session() is not None:
            raise RuntimeError("coordination writes require their own transaction")
        async with self.database.session() as session:
            if self.database.engine.dialect.name == "sqlite":
                # Acquire the writer before any read to avoid upgrading a stale
                # WAL snapshot. The bounded DB timeout is the only retry here.
                await session.execute(text("BEGIN IMMEDIATE"))
            yield session

    async def lock_owners_under_host(self, session: AsyncSession, statement):
        """Run a locking ownership ``statement`` while the host row is held.

        Waits at most ``OWNER_LOCK_UNDER_HOST_MS`` and raises ``OwnerLockBusy``
        instead of holding the host row for an execution transaction's full
        length. Only valid inside ``write_after_owners``. The lock order stays
        host, then ownership, then handoff; this only bounds the wait.
        """
        if self.database.engine.dialect.name != "postgresql":
            return await session.execute(statement)
        previous = await session.scalar(text("SELECT current_setting('lock_timeout')"))
        await session.execute(
            text("SELECT set_config('lock_timeout', :bound, true)").bindparams(
                bound=f"{OWNER_LOCK_UNDER_HOST_MS}ms"
            )
        )
        try:
            result = await session.execute(statement)
        except SQLAlchemyError as error:
            if getattr(getattr(error, "orig", None), "sqlstate", None) == (
                _LOCK_NOT_AVAILABLE
            ):
                raise OwnerLockBusy(statement) from error
            raise
        # Later statements keep the transaction's own lock wait.
        await session.execute(
            text("SELECT set_config('lock_timeout', :previous, true)").bindparams(
                previous=previous
            )
        )
        return result

    async def lock_owner_under_host(
        self, session: AsyncSession, project_id: str
    ) -> ProjectOwnershipRow | None:
        """``FOR UPDATE`` one ownership row, bounded while the host is held."""
        result = await self.lock_owners_under_host(
            session,
            select(ProjectOwnershipRow)
            .where(ProjectOwnershipRow.project_id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True),
        )
        return result.scalar_one_or_none()

    async def write_after_owners(
        self, attempt: Callable[[AsyncSession], Awaitable[_T]]
    ) -> _T:
        """Run ``attempt`` in a coordination write, retrying busy owner locks.

        ``attempt`` takes the host row and then its ownership rows through
        ``lock_owners_under_host``. When an owner is busy the whole transaction
        rolls back (nothing was committed, so a retry replays no effect), the
        ownership lock is awaited in a transaction that holds nothing else, and
        ``attempt`` runs again from fresh reads.
        """
        for remaining in range(OWNER_LOCK_ATTEMPTS - 1, -1, -1):
            try:
                async with self._write() as session:
                    return await attempt(session)
            except OwnerLockBusy as busy:  # diagnostic-expected: a busy owner is awaited without the host row and retried.
                statement = busy.statement
            if not remaining:
                break
            async with self._write() as session:
                # Waits as long as the execution transaction runs, then
                # releases at once; the host row stays free meanwhile.
                await session.execute(statement)
        raise CoordinationConflict(
            "A project's execution worker kept its ownership row busy; retry"
        )

    async def _insert_absent(self, session, row, values, keys) -> None:
        statement = (
            pg_insert
            if self.database.engine.dialect.name == "postgresql"
            else sqlite_insert
        )
        await session.execute(
            statement(row).values(**values).on_conflict_do_nothing(index_elements=keys)
        )

    async def register_runtime(
        self,
        runtime_id: str,
        version: str,
        *,
        role: Literal["execution", "api", "supervisor"] = "execution",
    ) -> None:
        _identifier(runtime_id, "runtime_id")
        _identifier(version, "version")
        if role not in {"execution", "api", "supervisor"}:
            raise ValueError("unknown runtime role")
        async with self._write() as session:
            now = await self._clock_ms(session)
            await self._insert_absent(
                session,
                RuntimeInstanceRow,
                {
                    "id": runtime_id,
                    "version": version,
                    "role": role,
                    "heartbeat_at_ms": now,
                    "lease_expires_at_ms": now + LEASE_MS,
                },
                ["id"],
            )
            row = await session.get(RuntimeInstanceRow, runtime_id)
            assert row is not None
            if (
                row.version != version
                or row.role != role
                or row.lease_expires_at_ms <= now
            ):
                raise CoordinationConflict(
                    "runtime incarnation cannot be replaced or revived"
                )

    async def heartbeat(self, runtime_id: str) -> None:
        """Renew this incarnation's runtime and project leases.

        A renewal that is still waiting after ``RENEWAL_PROBE_SECONDS`` reads,
        on another connection, which SQL sessions block it. ``renewal_wait``
        then describes that lock wait until a renewal succeeds, so a lease
        lost this way says it waited on a lock, not that SQL was unreachable.
        """
        renewal = asyncio.ensure_future(self._renew(runtime_id))
        try:
            done, _ = await asyncio.wait({renewal}, timeout=RENEWAL_PROBE_SECONDS)
            if not done:
                try:
                    async with asyncio.timeout(RENEWAL_PROBE_SECONDS):
                        wait = await self._renewal_blockers(runtime_id)
                except (SQLAlchemyError, OSError, TimeoutError) as error:
                    # diagnostic-expected: the probe only words a later
                    # LeaseLost; the renewal itself decides the outcome.
                    record_caught_exception(
                        "runtime",
                        "runtime.lease.renewal_probe_failed",
                        "Could not read which SQL session blocks a slow lease renewal.",
                        error,
                        stage="lease",
                    )
                else:
                    if wait is not None:
                        self.renewal_wait = wait
            await renewal
        finally:
            if not renewal.done():
                renewal.cancel()
                await asyncio.gather(renewal, return_exceptions=True)
        self.renewal_wait = None

    async def _renewal_blockers(self, runtime_id: str) -> str | None:
        """Describe the sessions a waiting renewal of ``runtime_id`` waits on."""
        if self.database.engine.dialect.name != "postgresql":
            return None
        async with (self.probe_database or self.database).session() as session:
            rows = (
                await session.execute(
                    text(
                        # Follow the lock queue to the sessions that hold it:
                        # waiters queued ahead also show up as blockers.
                        "WITH RECURSIVE waiter AS ("
                        "SELECT pid, wait_event_type, wait_event FROM pg_stat_activity "
                        "WHERE application_name = :tag LIMIT 1), "
                        "chain(pid, depth) AS ("
                        "SELECT unnest(pg_blocking_pids(waiter.pid)), 1 FROM waiter "
                        "UNION SELECT unnest(pg_blocking_pids(chain.pid)), chain.depth + 1 "
                        "FROM chain WHERE chain.depth < 4) "
                        "SELECT blocker.pid, blocker.application_name, blocker.state, "
                        "CAST(EXTRACT(EPOCH FROM clock_timestamp() - blocker.xact_start) "
                        "AS INTEGER), LEFT(REGEXP_REPLACE(blocker.query, '\\s+', ' ', 'g'), 160), "
                        "waiter.wait_event_type, waiter.wait_event "
                        "FROM (SELECT DISTINCT pid FROM chain) AS held "
                        "JOIN pg_stat_activity AS blocker ON blocker.pid = held.pid "
                        "CROSS JOIN waiter "
                        "ORDER BY blocker.wait_event_type IS NOT DISTINCT FROM 'Lock', "
                        "blocker.xact_start LIMIT 3"
                    ),
                    {"tag": _renewal_tag(runtime_id)},
                )
            ).all()
        if not rows:
            return None
        waited = f"{rows[0][5]}:{rows[0][6]}"
        holders = "; ".join(
            f"backend {pid} ({name or 'unnamed'}, {state}, transaction open {age} s: {query})"
            for pid, name, state, age, query, _, _ in rows
        )
        return f"lock wait ({waited}) behind {holders}"

    async def _renew(self, runtime_id: str) -> None:
        async with self._write() as session:
            if self.database.engine.dialect.name == "postgresql":
                # Lets a probe on another connection find this waiting renewal.
                await session.execute(
                    select(
                        func.set_config(
                            "application_name", _renewal_tag(runtime_id), True
                        )
                    )
                )
            await session.execute(
                update(RuntimeInstanceRow)
                .where(
                    RuntimeInstanceRow.id == runtime_id,
                )
                .values(heartbeat_at_ms=RuntimeInstanceRow.heartbeat_at_ms)
            )
            await session.execute(
                update(ProjectOwnershipRow)
                .where(
                    ProjectOwnershipRow.runtime_id == runtime_id,
                )
                .values(command_sequence=ProjectOwnershipRow.command_sequence)
            )
            # A heartbeat may have waited behind a claim, transfer or fenced
            # write (FOR UPDATE). Its old timestamp must not resurrect a lease
            # that expired there. Project-scoped transactions hold only a key
            # share on these rows, which this renewal does not wait for.
            now = await self._clock_ms(session)
            renewed = await session.execute(
                update(RuntimeInstanceRow)
                .where(
                    RuntimeInstanceRow.id == runtime_id,
                    RuntimeInstanceRow.lease_expires_at_ms > now,
                )
                .values(heartbeat_at_ms=now, lease_expires_at_ms=now + LEASE_MS)
            )
            if renewed.rowcount != 1:
                raise LeaseLost("runtime lease expired; register a new incarnation")
            await session.execute(
                update(ProjectOwnershipRow)
                .where(
                    ProjectOwnershipRow.runtime_id == runtime_id,
                    ProjectOwnershipRow.lease_expires_at_ms > now,
                )
                .values(lease_expires_at_ms=now + LEASE_MS)
            )

    async def _ensure_project(self, session: AsyncSession, project_id: str) -> None:
        exists = await session.scalar(
            select(EntityRow.id).where(
                EntityRow.id == project_id,
                EntityRow.kind == "engagements",
            )
        )
        if exists is None:
            raise CoordinationConflict("project does not exist")
        # The counter remains after release so no incarnation can reuse a token.
        await self._insert_absent(
            session,
            ProjectOwnershipRow,
            {
                "project_id": project_id,
                "runtime_id": None,
                "fencing_token": 0,
                "lease_expires_at_ms": 0,
                "command_sequence": 0,
                "admission_requested": False,
                "retirement_requested": False,
            },
            ["project_id"],
        )

    async def _live_execution(
        self, session: AsyncSession, runtime_id: str, now: int
    ) -> int:
        # Admission and retirement share the process-row lock. A readiness
        # snapshot alone could admit an owner after shutdown saw an empty worker.
        process = await session.get(
            RuntimeProcessRow,
            runtime_id,
            with_for_update={"read": True},
            populate_existing=True,
        )
        if process is not None and process.state != "ready":
            raise LeaseLost("execution process is not admitting authoritative work")
        now = await self._clock_ms(session)
        found = await session.scalar(
            select(RuntimeInstanceRow.id).where(
                RuntimeInstanceRow.id == runtime_id,
                RuntimeInstanceRow.role == "execution",
                RuntimeInstanceRow.lease_expires_at_ms > now,
            )
        )
        if found is None:
            raise LeaseLost("a live execution runtime is required")
        return now

    async def claim_project(self, project_id: str, runtime_id: str) -> ProjectLease:
        _identifier(project_id, "project_id")

        async def attempt(session):
            host = await session.get(
                DeploymentHostRow,
                "host",
                with_for_update={"read": True},
                populate_existing=True,
            )
            if host is not None and host.shutdown_requested:
                raise CoordinationConflict(
                    "the host is draining for coordinated shutdown"
                )
            await self._ensure_project(session, project_id)
            owner = await session.get(ProjectOwnershipRow, project_id)
            if owner is not None and owner.retirement_requested:
                raise CoordinationConflict(
                    "the project worker is closing; retry chat admission after retirement"
                )
            # FOR UPDATE waits for every transaction of a previous owner, which
            # holds this row key-shared until it commits; on SQLite the writer
            # lock is already held. Read the clock after the lock, not before.
            await self.lock_owners_under_host(
                session,
                select(ProjectOwnershipRow.project_id)
                .where(ProjectOwnershipRow.project_id == project_id)
                .with_for_update(),
            )
            still_admitting = await session.scalar(
                select(ProjectOwnershipRow.project_id).where(
                    ProjectOwnershipRow.project_id == project_id,
                    ProjectOwnershipRow.retirement_requested.is_(False),
                )
            )
            if still_admitting is None:
                raise CoordinationConflict(
                    "the project worker is closing; retry chat admission after retirement"
                )
            now = await self._clock_ms(session)
            now = await self._live_execution(session, runtime_id, now)
            from .runtime_context_requirements import require_runtime_context

            await require_runtime_context(session, project_id, runtime_id)
            # Compatibility reads can outlast a lease. Validate the runtime and
            # start the ownership grant from the clock after those reads.
            now = await self._live_execution(session, runtime_id, now)
            token = await session.scalar(
                update(ProjectOwnershipRow)
                .where(
                    ProjectOwnershipRow.project_id == project_id,
                    or_(
                        ProjectOwnershipRow.runtime_id.is_(None),
                        ProjectOwnershipRow.lease_expires_at_ms <= now,
                    ),
                )
                .values(
                    runtime_id=runtime_id,
                    fencing_token=ProjectOwnershipRow.fencing_token + 1,
                    lease_expires_at_ms=now + LEASE_MS,
                )
                .returning(ProjectOwnershipRow.fencing_token)
            )
            if token is None:
                raise CoordinationConflict("project still has a live execution owner")
            return ProjectLease(project_id, runtime_id, token)

        return await self.write_after_owners(attempt)

    @staticmethod
    async def _lock_owner(
        session: AsyncSession, project_id: str, *, own_transactions: bool = False
    ) -> None:
        """Lock one ownership row against the owner's in-flight transactions.

        Project-scoped execution transactions hold their ownership rows
        ``FOR KEY SHARE`` until they commit (see ``execution_scope``). Only
        ``FOR UPDATE`` waits for them; a plain UPDATE of non-key columns, like
        the heartbeat's renewal, does not.

        ``own_transactions``: the owner's own write that need not wait for
        its other in-flight transactions takes ``FOR NO KEY UPDATE``. That
        still conflicts with every ownership change (an UPDATE, ``FOR SHARE``
        or ``FOR UPDATE``), so a new owner, a handoff or a retirement waits
        for it, and it waits for them; only ``FOR KEY SHARE`` does not wait.
        """
        await session.execute(
            select(ProjectOwnershipRow.project_id)
            .where(ProjectOwnershipRow.project_id == project_id)
            # key_share without read renders FOR NO KEY UPDATE on PostgreSQL.
            .with_for_update(key_share=own_transactions)
        )

    async def _check(
        self,
        session: AsyncSession,
        lease: ProjectLease,
        *,
        lock: bool,
        own_transactions: bool = False,
    ) -> None:
        if lock:
            await self._lock_owner(
                session, lease.project_id, own_transactions=own_transactions
            )
        now = await self._clock_ms(session)
        now = await self._live_execution(session, lease.runtime_id, now)
        found = await session.scalar(
            select(ProjectOwnershipRow.project_id).where(
                ProjectOwnershipRow.project_id == lease.project_id,
                ProjectOwnershipRow.runtime_id == lease.runtime_id,
                ProjectOwnershipRow.fencing_token == lease.fencing_token,
                ProjectOwnershipRow.lease_expires_at_ms > now,
            )
        )
        if found is None:
            raise LeaseLost("project ownership changed or expired")

    @asynccontextmanager
    async def fenced(
        self, lease: ProjectLease, *, own_transactions: bool = False
    ) -> AsyncIterator[AsyncSession]:
        """Commit short SQL changes only while this exact owner is authoritative.

        ``own_transactions=True`` is for the owner's own command claim and
        finish: they need not wait for its other in-flight transactions (see
        ``_lock_owner``). Handoff, quiesce and retirement steps keep the
        default, which waits for them.
        """
        async with self._write() as session:
            await self._check(
                session, lease, lock=True, own_transactions=own_transactions
            )
            yield session
            await session.flush()
            await self._check(session, lease, lock=False)

    async def confirm_observation_lease(self, lease: ProjectLease) -> None:
        """Check a live exact grant in one read, for observations without effects."""
        now = self._clock_ms_expression()
        statement = (
            select(ProjectOwnershipRow.project_id)
            .join(
                RuntimeInstanceRow,
                RuntimeInstanceRow.id == ProjectOwnershipRow.runtime_id,
            )
            .outerjoin(
                RuntimeProcessRow,
                RuntimeProcessRow.runtime_id == RuntimeInstanceRow.id,
            )
            .where(
                ProjectOwnershipRow.project_id == lease.project_id,
                ProjectOwnershipRow.runtime_id == lease.runtime_id,
                ProjectOwnershipRow.fencing_token == lease.fencing_token,
                ProjectOwnershipRow.lease_expires_at_ms > now,
                RuntimeInstanceRow.role == "execution",
                RuntimeInstanceRow.lease_expires_at_ms > now,
                or_(
                    RuntimeProcessRow.runtime_id.is_(None),
                    RuntimeProcessRow.state == "ready",
                ),
            )
        )
        with self.database.read_only():
            async with self.database.session() as session:
                if await session.scalar(statement) is None:
                    raise LeaseLost("project ownership changed or expired")

    async def submit(
        self,
        *,
        project_id: str,
        actor_id: str,
        idempotency_key: str,
        name: str,
        payload: dict[str, Any],
        expected_revision: int | None = None,
        lane: Literal["work", "control", "report"] = "work",
        chat_start: bool = False,
        admit: Callable[[AsyncSession], Awaitable[None]] | None = None,
    ) -> CommandReceipt:
        """Save one command, or return the one already saved under its key.

        ``admit`` runs for a new command only, after the project's ownership
        row is locked and before the insert. It sees the same owner, handoff
        and host state as any claim or transfer that follows, and may refuse.
        """
        for label, value in (
            ("project_id", project_id),
            ("actor_id", actor_id),
            ("idempotency_key", idempotency_key),
        ):
            _identifier(value, label)
        _identifier(name, "name", 100)
        if lane not in COMMAND_LANES:
            raise ValueError("unknown command lane")
        if (lane == REPORT_LANE) != (name == STORAGE_REPORT_COMMAND):
            raise ValueError("only storage reports use the report lane")
        if type(chat_start) is not bool:
            raise ValueError("chat_start must be a boolean")
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 1
        ):
            raise ValueError("expected_revision must be positive")
        if not isinstance(payload, dict):
            raise ValueError("payload must be an object")
        payload = json.loads(_json(payload))
        encoded = _json(
            {
                "project_id": project_id,
                # Both transports accept the same immutable HTTP intent. API
                # replacement must not change its idempotency identity.
                "name": "http.invoke/v1"
                if name in {"chat.accept/v1", "chat.resume/v1"}
                else name,
                "payload": payload,
                "expected_revision": expected_revision,
            }
        )
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        async with self._write() as session:
            existing = await session.scalar(
                select(RuntimeCommandRow).where(
                    RuntimeCommandRow.actor_id == actor_id,
                    RuntimeCommandRow.idempotency_key == idempotency_key,
                )
            )
            if existing is not None:
                if existing.payload_hash != digest or existing.lane != lane:
                    raise CoordinationConflict(
                        "idempotency key already accepted with a different payload"
                    )
                return _receipt(existing)
            await self._insert_absent(
                session,
                DeploymentHostRow,
                {
                    "key": "host",
                    "revision": 0,
                    "api_runtime_id": None,
                    "target_version": None,
                    "rollback_version": None,
                    "shutdown_requested": False,
                    "detail": "No runtime has been promoted.",
                },
                ["key"],
            )
            host = await session.get(
                DeploymentHostRow,
                "host",
                with_for_update={"read": True},
                populate_existing=True,
            )
            if host is not None and host.shutdown_requested:
                raise CoordinationConflict(
                    "the host is draining for coordinated shutdown"
                )
            await self._ensure_project(session, project_id)
            owner = await session.get(ProjectOwnershipRow, project_id)
            if owner is not None and owner.retirement_requested:
                raise ProjectRetiring(
                    "the project worker is closing; retry the request after retirement"
                )
            sequence = await session.scalar(
                update(ProjectOwnershipRow)
                .where(
                    ProjectOwnershipRow.project_id == project_id,
                    ProjectOwnershipRow.retirement_requested.is_(False),
                )
                .values(command_sequence=ProjectOwnershipRow.command_sequence + 1)
                .returning(ProjectOwnershipRow.command_sequence)
            )
            if sequence is None:
                raise ProjectRetiring(
                    "the project worker is closing; retry the request after retirement"
                )
            if admit is not None:
                await admit(session)
            await self._insert_absent(
                session,
                RuntimeCommandRow,
                {
                    "id": str(uuid4()),
                    "project_id": project_id,
                    "actor_id": actor_id,
                    "idempotency_key": idempotency_key,
                    "sequence": sequence,
                    "name": name,
                    "lane": lane,
                    "payload": json.loads(_json(payload)),
                    "payload_hash": digest,
                    "expected_revision": expected_revision,
                    "accepted_at_ms": await self._clock_ms(session),
                    "state": "queued",
                    "chat_start": chat_start,
                    "runtime_id": None,
                    "fencing_token": None,
                    "result": None,
                },
                ["actor_id", "idempotency_key"],
            )
            row = await session.scalar(
                select(RuntimeCommandRow).where(
                    RuntimeCommandRow.actor_id == actor_id,
                    RuntimeCommandRow.idempotency_key == idempotency_key,
                )
            )
            assert row is not None
            if row.payload_hash != digest or row.lane != lane:
                raise CoordinationConflict(
                    "idempotency key already accepted with a different payload"
                )
            return _receipt(row)

    async def mark_queued_chat_start(
        self,
        *,
        project_id: str,
        command_id: str,
        actor_id: str,
        payload: dict[str, Any],
    ) -> bool:
        """Promote one authenticated legacy HTTP command after vault inspection."""
        async with self._write() as session:
            await self._ensure_project(session, project_id)
            held = await session.execute(
                update(ProjectOwnershipRow)
                .where(
                    ProjectOwnershipRow.project_id == project_id,
                    ProjectOwnershipRow.retirement_requested.is_(False),
                )
                .values(command_sequence=ProjectOwnershipRow.command_sequence)
            )
            if held.rowcount != 1:
                return False
            row = await session.get(
                RuntimeCommandRow,
                command_id,
                with_for_update=True,
                populate_existing=True,
            )
            if (
                row is None
                or row.project_id != project_id
                or row.actor_id != actor_id
                or row.name != "http.invoke/v1"
                or row.state != "queued"
                or row.chat_start
                or row.payload != payload
            ):
                return False
            row.chat_start = True
            return True

    async def retype_chat_start(
        self, lease: ProjectLease, command_id: str, *, name: str
    ) -> bool:
        """Carry a claimed HTTP chat start on the typed transport its owner serves.

        An API with no live project owner cannot tell which release will run a
        chat start, so it sends the generic ``http.invoke/v1`` command, whose
        streamed response would hold the project's work lane for the whole
        turn. The owner that claimed it knows its own features. Under its
        fence it may rename that running command to ``chat.accept/v1`` or
        ``chat.resume/v1``; the request identity ignores the transport name.
        """
        if name not in {"chat.accept/v1", "chat.resume/v1"}:
            raise ValueError("only a typed chat transport can replace a chat start")
        async with self.fenced(lease) as session:
            row = await session.get(
                RuntimeCommandRow,
                command_id,
                with_for_update=True,
                populate_existing=True,
            )
            if (
                row is None
                or row.project_id != lease.project_id
                or row.state != "running"
                or (row.runtime_id, row.fencing_token)
                != (lease.runtime_id, lease.fencing_token)
                or row.name != "http.invoke/v1"
                or not row.chat_start
            ):
                return False
            row.name = name
            return True

    async def release_follow(self, lease: ProjectLease, command_id: str) -> bool:
        """Let later work-lane commands run past this owner's turn-following one.

        Its route committed every effect before it began streaming, and the
        rest of its response only follows a turn that runs on its own. Under
        this owner's fence the running ``http.invoke/v1`` command is renamed
        ``http.follow/v1``, which lane heads skip; its request identity ignores
        the transport name, and its outcome and response stay unchanged.
        """
        async with self.fenced(lease) as session:
            row = await session.get(
                RuntimeCommandRow,
                command_id,
                with_for_update=True,
                populate_existing=True,
            )
            if (
                row is None
                or row.project_id != lease.project_id
                or row.state != "running"
                or (row.runtime_id, row.fencing_token)
                != (lease.runtime_id, lease.fencing_token)
                or row.name != "http.invoke/v1"
                or row.lane != "work"
            ):
                return False
            row.name = HTTP_FOLLOW_COMMAND
            return True

    async def claim_next(
        self,
        lease: ProjectLease,
        *,
        lane: Literal["work", "control", "report"] | None = None,
    ) -> ClaimedCommand | None:
        async with self.fenced(lease, own_transactions=True) as session:
            if lane is not None and lane not in COMMAND_LANES:
                raise ValueError("unknown command lane")
            handoff = await session.get(ProjectHandoffRow, lease.project_id)
            host = await session.get(DeploymentHostRow, "host")
            ownership = await session.get(ProjectOwnershipRow, lease.project_id)
            held, retiring = dispatch_holds(handoff, host, ownership)
            # Retirement is a project-wide quiescence boundary. Unlike host
            # shutdown and handoff, it cannot leave the control lane running:
            # even an untouched queued control command could start after the
            # worker's quiescence checkpoint and before its owner is released.
            if retiring:
                return None
            # Control delivery has its own ordered lane. Stop, approvals and
            # input decisions cannot sit behind uncertain work or a handoff.
            selected_lane = "control" if held and lane is None else lane
            if held and selected_lane != "control":
                return None
            row = await session.scalar(
                select(RuntimeCommandRow)
                .where(
                    RuntimeCommandRow.project_id == lease.project_id,
                    RuntimeCommandRow.state.in_(_DISPATCH_STATES),
                    RuntimeCommandRow.name != HTTP_FOLLOW_COMMAND,
                    *(
                        [RuntimeCommandRow.lane == selected_lane]
                        if selected_lane is not None
                        else []
                    ),
                )
                .order_by(RuntimeCommandRow.sequence)
                .limit(1)
            )
            action = head_action(row, lease)
            if action is None:
                return None
            assert row is not None
            if action == "uncertain":
                if row.name == STORAGE_REPORT_COMMAND:
                    # Re-running a storage report is safe; never block the lane.
                    requeue_interrupted_storage_report(row)
                elif not await requeue_unbound_chat_start(session, row):
                    row.state = "uncertain"
                return None
            row.state, row.runtime_id, row.fencing_token = (
                "running",
                lease.runtime_id,
                lease.fencing_token,
            )
            return ClaimedCommand(
                _receipt(row), row.name, row.payload, row.expected_revision
            )

    async def queued_controls(
        self, lease: ProjectLease, *, limit: int = 64
    ) -> list[tuple[str, str, dict[str, Any], str]]:
        """Queued control commands in order, read without locks or writes.

        A worker whose restoration is held uses this to find the controls it
        may run before recovery completes. Each is still claimed under fence.
        """
        async with self.database.session() as session:
            rows = await session.execute(
                select(
                    RuntimeCommandRow.id,
                    RuntimeCommandRow.name,
                    RuntimeCommandRow.payload,
                    RuntimeCommandRow.actor_id,
                )
                .where(
                    RuntimeCommandRow.project_id == lease.project_id,
                    RuntimeCommandRow.lane == "control",
                    RuntimeCommandRow.state == "queued",
                )
                .order_by(RuntimeCommandRow.sequence)
                .limit(limit)
            )
            return [tuple(row) for row in rows]

    async def claim_control(
        self, lease: ProjectLease, command_id: str
    ) -> ClaimedCommand | None:
        """Claim one exact queued control command for this fenced owner.

        Used only while restoration is held, for controls that are safe before
        activation. It never claims work, a command another owner ran (that one
        keeps its unresolved outcome) or anything once retirement began.
        """
        async with self.fenced(lease) as session:
            ownership = await session.get(ProjectOwnershipRow, lease.project_id)
            if ownership is not None and ownership.retirement_requested:
                return None
            row = await session.get(RuntimeCommandRow, command_id)
            if (
                row is None
                or row.project_id != lease.project_id
                or row.lane != "control"
                or row.state != "queued"
            ):
                return None
            row.state, row.runtime_id, row.fencing_token = (
                "running",
                lease.runtime_id,
                lease.fencing_token,
            )
            return ClaimedCommand(
                _receipt(row), row.name, row.payload, row.expected_revision
            )

    async def dispatch_snapshot(self, lease: ProjectLease) -> DispatchSnapshot:
        """Read, without locks or writes, which lanes a fenced claim could act on.

        An idle worker probes with this instead of opening a fenced write
        transaction per lane every poll. It uses the same hold and head rules
        as ``claim_next``; any lane it reports is still claimed under the fence.
        """
        # Anchor the outer joins with one row, even if the project or host
        # record is missing. Each lane retains its own ordered top-one lookup.
        clock = select(self._clock_ms_expression().label("now")).subquery()
        statement = (
            select(
                clock.c.now,
                Bundle(
                    "ownership",
                    ProjectOwnershipRow.runtime_id,
                    ProjectOwnershipRow.fencing_token,
                    ProjectOwnershipRow.lease_expires_at_ms,
                    ProjectOwnershipRow.retirement_requested,
                ),
                Bundle(
                    "handoff",
                    ProjectHandoffRow.admission_held,
                    ProjectHandoffRow.phase,
                    ProjectHandoffRow.source_runtime_id,
                    ProjectHandoffRow.source_fencing_token,
                ),
                Bundle("host", DeploymentHostRow.shutdown_requested),
            )
            .select_from(clock)
            .outerjoin(
                ProjectOwnershipRow, ProjectOwnershipRow.project_id == lease.project_id
            )
            .outerjoin(
                ProjectHandoffRow, ProjectHandoffRow.project_id == lease.project_id
            )
            .outerjoin(DeploymentHostRow, DeploymentHostRow.key == "host")
        )
        for lane in COMMAND_LANES:
            head = (
                select(
                    RuntimeCommandRow.state,
                    RuntimeCommandRow.name,
                    RuntimeCommandRow.runtime_id,
                    RuntimeCommandRow.fencing_token,
                )
                .where(
                    RuntimeCommandRow.project_id == lease.project_id,
                    RuntimeCommandRow.state.in_(_DISPATCH_STATES),
                    RuntimeCommandRow.name != HTTP_FOLLOW_COMMAND,
                    RuntimeCommandRow.lane == lane,
                )
                .order_by(RuntimeCommandRow.sequence)
                .limit(1)
                .subquery()
            )
            statement = statement.outerjoin(head, true()).add_columns(
                Bundle(lane, *head.c)
            )

        async with self.database.session() as session:
            snapshot = (await session.execute(statement)).mappings().one()
        ownership = snapshot["ownership"]
        handoff = snapshot["handoff"]
        owned = (ownership.runtime_id, ownership.fencing_token) == (
            lease.runtime_id,
            lease.fencing_token,
        ) and ownership.lease_expires_at_ms > snapshot["now"]
        held, retiring = dispatch_holds(handoff, snapshot["host"], ownership)
        return DispatchSnapshot(
            owned=owned,
            lanes=frozenset(
                lane
                for lane in COMMAND_LANES
                if not retiring
                and (not held or lane == "control")
                and snapshot[lane].state is not None
                and head_action(snapshot[lane], lease) is not None
            ),
            handoff_active=source_handoff_active(handoff, lease),
        )

    async def finish_command(
        self,
        lease: ProjectLease,
        command_id: str,
        *,
        result: dict[str, Any],
        state: Literal["succeeded", "failed", "uncertain"] = "succeeded",
        apply: Callable[[AsyncSession], Awaitable[None]] | None = None,
    ) -> None:
        """Commit an outcome and its SQL effects in the same fenced transaction.

        ``apply`` may persist entities/turns using this database's active session.
        It must not perform external I/O. A failed callback or expired lease
        rolls back both the command outcome and those authoritative writes.
        """
        if state not in {"succeeded", "failed", "uncertain"}:
            raise ValueError("invalid command outcome")
        async with self.fenced(lease, own_transactions=True) as session:
            changed = await session.execute(
                update(RuntimeCommandRow)
                .where(
                    RuntimeCommandRow.id == command_id,
                    RuntimeCommandRow.project_id == lease.project_id,
                    RuntimeCommandRow.state == "running",
                    RuntimeCommandRow.runtime_id == lease.runtime_id,
                    RuntimeCommandRow.fencing_token == lease.fencing_token,
                )
                .values(state=state, result=json.loads(_json(result)))
            )
            if changed.rowcount != 1:
                raise CoordinationConflict("command is not running under this owner")
            if state != "uncertain":
                # Its outcome is final; the write record served only recovery.
                await session.execute(
                    delete(RuntimeCommandWriteRow).where(
                        RuntimeCommandWriteRow.command_id == command_id
                    )
                )
            if apply is not None:
                await apply(session)
            lane = await session.scalar(
                select(RuntimeCommandRow.lane).where(RuntimeCommandRow.id == command_id)
            )
            if lane == "control":
                handoff = await session.get(ProjectHandoffRow, lease.project_id)
                if handoff is not None and handoff.phase == "transferable":
                    handoff.phase, handoff.admission_held = "finishing", True
                    handoff.blockers = [
                        "A control changed project state; verify a new safe boundary"
                    ]
                    handoff.revision += 1

    async def requeue_storage_report(
        self, lease: ProjectLease, command_id: str
    ) -> None:
        """Queue this owner's interrupted storage report to run again."""
        async with self.fenced(lease) as session:
            row = await session.get(RuntimeCommandRow, command_id, with_for_update=True)
            if (
                row is None
                or row.name != STORAGE_REPORT_COMMAND
                or row.project_id != lease.project_id
                or row.state != "running"
                or (row.runtime_id, row.fencing_token)
                != (lease.runtime_id, lease.fencing_token)
            ):
                raise CoordinationConflict("command is not running under this owner")
            requeue_interrupted_storage_report(row)

    async def track_command_writes(self, lease: ProjectLease, command_id: str) -> bool:
        """Record, before its route runs, that this request may run again.

        Its execution transactions then mark the record written with their
        first commit (``execution_scope.tracking_command_writes``). Returns
        whether the record was saved for this owner's running command.
        """
        async with self.fenced(lease) as session:
            row = await session.get(RuntimeCommandRow, command_id)
            if (
                row is None
                or row.project_id != lease.project_id
                or row.name != HTTP_INVOKE_COMMAND
                or row.state != "running"
                or (row.runtime_id, row.fencing_token)
                != (lease.runtime_id, lease.fencing_token)
            ):
                return False
            await session.execute(
                delete(RuntimeCommandWriteRow).where(
                    RuntimeCommandWriteRow.command_id == command_id
                )
            )
            session.add(
                RuntimeCommandWriteRow(
                    command_id=command_id,
                    project_id=lease.project_id,
                    runtime_id=lease.runtime_id,
                    fencing_token=lease.fencing_token,
                    wrote=False,
                )
            )
            return True

    async def settle_failed_request(
        self, lease: ProjectLease, command_id: str, *, tracked: bool
    ) -> Literal["requeued", "saved", "unsaved", "failed"] | None:
        """Settle this live owner's HTTP request whose run raised.

        The caller has already stopped every write of that run from
        committing (``CommandWrites.settling``), so the write record, read
        under its row lock, is final. A tracked request that saved nothing
        and published nothing runs again (bounded like a chat start); one
        that saved changes, or can no longer run, fails with that outcome.
        An untracked request fails without being retried: its effect may
        have partly applied, which the operator accepts, and a failed command
        never holds its lane the way an unresolved one would. Returns None,
        changing nothing, when the command is no longer this owner's running
        HTTP request or (for a tracked one) its record is not this run's.
        """
        async with self.fenced(lease) as session:
            row = await session.get(RuntimeCommandRow, command_id, with_for_update=True)
            if (
                row is None
                or row.name not in {HTTP_INVOKE_COMMAND, HTTP_FOLLOW_COMMAND}
                or row.project_id != lease.project_id
                or row.state != "running"
                or (row.runtime_id, row.fencing_token)
                != (lease.runtime_id, lease.fencing_token)
            ):
                return None
            outcome: Literal["saved", "unsaved", "failed"]
            if tracked:
                writes = await session.get(
                    RuntimeCommandWriteRow, command_id, with_for_update=True
                )
                if writes is None or (writes.runtime_id, writes.fencing_token) != (
                    lease.runtime_id,
                    lease.fencing_token,
                ):
                    return None
                if not writes.wrote and await requeue_unbound_chat_start(session, row):
                    return "requeued"
                outcome = "saved" if writes.wrote else "unsaved"
            else:
                outcome = "failed"
            row.state = "failed"
            row.result = {
                **{
                    "saved": FAILED_SAVED_REQUEST_RESULT,
                    "unsaved": FAILED_UNSAVED_REQUEST_RESULT,
                    "failed": FAILED_REQUEST_RESULT,
                }[outcome],
                "previous_state": "running",
            }
            await session.execute(
                delete(RuntimeCommandWriteRow).where(
                    RuntimeCommandWriteRow.command_id == command_id
                )
            )
            return outcome

    async def requeue_chat_start(self, lease: ProjectLease, command_id: str) -> bool:
        """Queue this owner's interrupted chat start again if it saved nothing.

        Only typed chat starts: a re-runnable HTTP request runs again from
        ``settle_failed_request``, once no task of its run can still commit.
        """
        async with self.fenced(lease) as session:
            row = await session.get(RuntimeCommandRow, command_id, with_for_update=True)
            if (
                row is None
                or row.name not in _CHAT_START_COMMANDS
                or row.project_id != lease.project_id
                or row.state != "running"
                or (row.runtime_id, row.fencing_token)
                != (lease.runtime_id, lease.fencing_token)
            ):
                return False
            return await requeue_unbound_chat_start(session, row)

    async def fail_unstarted_requests(
        self, project_id: str, *, accepted_before_ms: int, result: dict[str, Any]
    ) -> int:
        """Fail a workerless project's queued requests that waited too long.

        Only requests no worker has claimed are settled, and only while the
        project still has no owner: under the ownership row lock that every
        submit and claim takes, so none of them can have started. Storage
        reports stay queued; they are durable and never hold anything.
        """
        _identifier(project_id, "project_id")
        async with self._write() as session:
            await self._lock_owner(session, project_id)
            owner = await session.get(
                ProjectOwnershipRow, project_id, populate_existing=True
            )
            if owner is None or owner.runtime_id is not None:
                return 0
            changed = await session.execute(
                update(RuntimeCommandRow)
                .where(
                    RuntimeCommandRow.project_id == project_id,
                    RuntimeCommandRow.state == "queued",
                    RuntimeCommandRow.runtime_id.is_(None),
                    RuntimeCommandRow.name != STORAGE_REPORT_COMMAND,
                    RuntimeCommandRow.accepted_at_ms <= accepted_before_ms,
                )
                .values(state="failed", result=json.loads(_json(result)))
                .execution_options(synchronize_session=False)
            )
            return int(changed.rowcount or 0)

    async def cancel_storage_reports(
        self,
        lease: ProjectLease,
        *,
        source_id: str,
        keep_actor: str | None = None,
        actor_id: str | None = None,
    ) -> int:
        """Settle a source's queued reports that can no longer run.

        Disabling, revoking, rotating or moving a source invalidates the
        principal its saved reports carry. They are refused at once instead of
        each being claimed and answered 401 in turn. ``keep_actor`` is the
        source's still-valid principal in this project, if it has one;
        ``actor_id`` limits the refusal to one principal found invalid.
        """
        _identifier(source_id, "source_id")
        async with self.fenced(lease) as session:
            changed = await session.execute(
                update(RuntimeCommandRow)
                .where(
                    RuntimeCommandRow.project_id == lease.project_id,
                    RuntimeCommandRow.name == STORAGE_REPORT_COMMAND,
                    RuntimeCommandRow.state == "queued",
                    RuntimeCommandRow.actor_id.startswith(
                        f"{STORAGE_SOURCE_ACTOR_PREFIX}{source_id}:", autoescape=True
                    ),
                    *(
                        [RuntimeCommandRow.actor_id != keep_actor]
                        if keep_actor is not None
                        else []
                    ),
                    *(
                        [RuntimeCommandRow.actor_id == actor_id]
                        if actor_id is not None
                        else []
                    ),
                )
                .values(state="failed", result=dict(STORAGE_REPORT_CANCELLED))
                .execution_options(synchronize_session=False)
            )
            return int(changed.rowcount or 0)

    async def append_stream_batch(
        self,
        lease: ProjectLease,
        turn_id: str,
        *,
        batch_key: str,
        events: Sequence[tuple[str, dict[str, Any]]],
        apply: Callable[[AsyncSession, list[StreamFrame]], Awaitable[None]]
        | None = None,
    ) -> list[StreamFrame]:
        """Persist one batch before publication, using existing event retention."""
        async with self.fenced(lease) as session:
            return await self._append_stream_batch(
                session, lease, turn_id, batch_key=batch_key, events=events, apply=apply
            )

    async def _append_stream_batch(
        self,
        session: AsyncSession,
        lease: ProjectLease,
        turn_id: str,
        *,
        batch_key: str,
        events: Sequence[tuple[str, dict[str, Any]]],
        apply: Callable[[AsyncSession, list[StreamFrame]], Awaitable[None]]
        | None = None,
    ) -> list[StreamFrame]:
        """Caller holds live fencing or the verified dead-owner recovery lock."""
        _identifier(batch_key, "batch_key")
        if not 1 <= len(events) <= MAX_STREAM_BATCH:
            raise ValueError(
                f"stream batch must contain 1 to {MAX_STREAM_BATCH} events"
            )
        for event_type, payload in events:
            _identifier(event_type, "event_type", 180)
            if not isinstance(payload, dict):
                raise ValueError("event payload must be an object")
        # Copy the caller's mutable values before waiting for locks.
        events = json.loads(_json(events))
        keys = [
            f"chat-stream/{hashlib.sha256(batch_key.encode()).hexdigest()}/{i}"
            for i in range(len(events))
        ]
        owner = await session.scalar(
            select(EntityRow.id).where(
                EntityRow.id == turn_id,
                EntityRow.engagement_id == lease.project_id,
                EntityRow.kind.in_(("chat_turns", "harness_turns")),
            )
        )
        if owner is None:
            raise CoordinationConflict("stream turn does not belong to this project")
        if self.database.engine.dialect.name == "postgresql":
            await session.execute(
                text(f"SELECT pg_advisory_xact_lock({per_id_key('run_id')})"),
                {"run_id": turn_id},
            )
        existing = list(
            await session.scalars(
                select(RunEventRow)
                .where(
                    RunEventRow.run_id == turn_id,
                    RunEventRow.idempotency_key.in_(keys),
                )
                .order_by(RunEventRow.sequence)
            )
        )
        stored = [
            {"data": payload, "batch_size": len(events), "epoch": STREAM_EPOCH}
            for _, payload in events
        ]
        if existing:
            if len(existing) != len(events) or any(
                row.event_type != _STREAM_PREFIX + kind or row.payload != data
                for row, (kind, _), data in zip(existing, events, stored)
            ):
                raise CoordinationConflict(
                    "stream batch key already contains different events"
                )
            return [self._frame(row) for row in existing]
        sequence = int(
            await session.scalar(
                select(func.max(RunEventRow.sequence)).where(
                    RunEventRow.run_id == turn_id
                )
            )
            or 0
        )
        rows = [
            RunEventRow(
                id=str(uuid4()),
                run_id=turn_id,
                sequence=sequence + index + 1,
                event_type=_STREAM_PREFIX + kind,
                payload=data,
                idempotency_key=key,
                actor_id=lease.runtime_id,
                occurred_at=utc_now(),
            )
            for index, ((kind, _), data, key) in enumerate(zip(events, stored, keys))
        ]
        await session.execute(
            insert(RunEventRow),
            [
                {
                    column.name: getattr(row, column.name)
                    for column in RunEventRow.__table__.columns
                }
                for row in rows
            ],
        )
        frames = [self._frame(row) for row in rows]
        if apply is not None:
            await apply(session, frames)
        return frames

    @staticmethod
    def _frame(row: RunEventRow) -> StreamFrame:
        return StreamFrame(
            row.sequence, row.event_type[len(_STREAM_PREFIX) :], row.payload["data"]
        )

    async def stream_head(self, turn_id: str) -> StreamFrame | None:
        async with self.database.session() as session:
            row = await session.scalar(
                select(RunEventRow)
                .where(
                    RunEventRow.run_id == turn_id,
                    RunEventRow.event_type.startswith(_STREAM_PREFIX, autoescape=True),
                )
                .order_by(RunEventRow.sequence.desc())
                .limit(1)
            )
            return self._frame(row) if row is not None else None

    async def replay_stream(
        self, turn_id: str, *, after_sequence: int = 0, limit: int = MAX_STREAM_BATCH
    ) -> list[StreamFrame]:
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("after_sequence must be nonnegative")
        if type(limit) is not int or not 1 <= limit <= MAX_STREAM_BATCH:
            raise ValueError(f"limit must be between 1 and {MAX_STREAM_BATCH}")
        async with self.database.session() as session:
            rows = await session.scalars(
                select(RunEventRow)
                .where(
                    RunEventRow.run_id == turn_id,
                    RunEventRow.sequence > after_sequence,
                    RunEventRow.event_type.startswith(_STREAM_PREFIX, autoescape=True),
                )
                .order_by(RunEventRow.sequence)
                .limit(limit)
            )
            return [self._frame(row) for row in rows]
