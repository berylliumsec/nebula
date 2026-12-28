"""SQLAlchemy 2 database bootstrap for the Nebula 3 headless core."""

from __future__ import annotations


import asyncio
import fcntl
import os
import sqlite3
import sys
import time
import traceback
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Iterator, TypeVar, cast
from weakref import WeakKeyDictionary

import aiosqlite
from alembic import command
from alembic.config import Config
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
    event,
    func,
    inspect,
    insert,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import AsyncAdaptedQueuePool
from sqlalchemy.util.queue import AsyncAdaptedQueue, Empty
from sqlalchemy.exc import (
    DBAPIError,
    DisconnectionError,
    InterfaceError,
    OperationalError,
    TimeoutError as PoolTimeoutError,
)

from .database_pool import ConnectionBudget, PoolSettings, connection_budget
from .async_utils import finish_cleanup
from .diagnostics import record_caught_exception, record_diagnostic
from .query_predicates import (
    OPEN_CLAIM_ROWS,
    STORAGE_OPEN_ROWS,
    open_claim_row,
    open_storage_row,
    visible_harness_chat_title,
)

from .domain import utc_now
from .nul_text import dump_json, install_nul_replacement
from .performance import (
    TRANSACTION_SITE_OPTION,
    PerformanceTelemetry,
    call_site,
    install_sql_timing,
    transaction_site,
)

_T = TypeVar("_T")


async def _cancel_safe_wait_for(awaitable: Awaitable[_T], timeout: float | None) -> _T:
    async with asyncio.timeout(timeout):
        return await awaitable


def _keep_psycopg_cancellation() -> None:
    """Make psycopg's socket waits deliver every task cancellation.

    psycopg waits for its socket with ``asyncio.wait_for(event.wait(), 0.1)``.
    On Python 3.11, when the socket turns readable in the same loop pass as a
    ``task.cancel()``, ``wait_for`` returns normally and the cancellation is
    lost: the statement completes and the task runs on with ``cancelling()``
    raised. A cancelled caller can then loop until a lease expires (a parked
    admission never stopping during a project handoff). Python 3.12 rebuilt
    ``wait_for`` on ``asyncio.timeout``; this gives psycopg that form on 3.11.
    """
    if sys.version_info >= (3, 12):
        return
    import psycopg.waiting

    psycopg.waiting.wait_for = _cancel_safe_wait_for  # type: ignore[assignment]


_keep_psycopg_cancellation()


class _CancelSafeQueue(AsyncAdaptedQueue):
    """SQLAlchemy's async pool queue, waiting for a connection cancel-safely.

    The stock queue waits with ``asyncio.wait_for``, which on Python 3.11 hands
    a returned connection to a task cancelled in the same loop pass and drops
    the cancellation. The task then runs on as if it had never been cancelled.
    """

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        if not block or timeout is None:
            return super().get(block, timeout)
        try:
            return self.await_(_cancel_safe_wait_for(self._queue.get(), timeout))
        except TimeoutError as err:
            raise Empty() from err


# The cancellation a task met while its connection was on its way to the pool.
_met_cancellations: WeakKeyDictionary[asyncio.Task[Any], asyncio.CancelledError] = (
    WeakKeyDictionary()
)


class _CancelSafePool(AsyncAdaptedQueuePool):
    _queue_class = _CancelSafeQueue

    def _do_return_conn(self, record: Any) -> None:
        try:
            super()._do_return_conn(record)
        finally:
            _deliver_met_cancellation()


def _deliver_met_cancellation() -> None:
    """Cancel the current task again, now that its slot is back in the pool."""

    try:
        task = asyncio.current_task()
    except RuntimeError:
        # diagnostic-expected: garbage collection can return a connection
        # outside the event loop, where no task was cancelled.
        return
    met = _met_cancellations.pop(task, None) if task is not None else None
    if task is not None and met is not None:
        # One request in total, or asyncio.timeout would not know its own.
        task.uncancel()
        task.cancel(*met.args)


def _reset_returned(connection: Any, _record: Any, state: Any) -> None:
    """Roll back a connection on its way to the pool, keeping its slot.

    SQLAlchemy closes a connection whose reset is cancelled but never checks
    its slot in, so each such cancellation shrank the pool for good. Only an
    ordinary failure returns the slot. The cancellation waits until then, as it
    would also stop the await that closes the connection, and is delivered at
    the task's next await after it.
    """

    if state.transaction_was_reset or state.terminate_only or not state.asyncio_safe:
        return
    try:
        connection.rollback()
    except asyncio.CancelledError as cancelled:
        task = asyncio.current_task()
        if task is not None:
            _met_cancellations[task] = cancelled
        raise DisconnectionError(
            "a cancelled task was returning this connection"
        ) from cancelled


class _PooledConnection(AsyncConnection):
    """A connection whose close raises the cancellation that met it."""

    __slots__ = ()

    async def close(self) -> None:
        await super().close()
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            await asyncio.sleep(0)


class _SqliteConnection(sqlite3.Connection):
    """A connection that gives up its locks when it is closed.

    SQLite keeps a closed connection, with its open transaction, until its last
    cursor is freed. A task cancelled while a statement ran leaves one, so the
    database stayed locked for as long as anything held that failure.
    """

    def close(self) -> None:
        try:
            if self.in_transaction:
                self.rollback()
        except sqlite3.Error:
            # diagnostic-expected: already closed or unusable; closing goes on.
            pass
        super().close()


def _open_sqlite(*args: Any, **kwargs: Any) -> aiosqlite.Connection:
    """Open a connection whose worker thread never keeps the process alive.

    A connection still open at exit, because a stopped task held it, otherwise
    leaves Python waiting for its thread for ever. SQLAlchemy marks the
    connection itself, which stopped being the thread in aiosqlite 0.22.
    """

    connection = aiosqlite.connect(*args, **kwargs)
    getattr(connection, "_thread", connection).daemon = True
    return connection


CURRENT_SCHEMA_VERSION = 5
SCRATCH_PROJECT_BOOTSTRAP_KEY = "scratch_project_v1"


class Base(DeclarativeBase):
    pass


class SchemaVersionRow(Base):
    __tablename__ = "schema_versions"

    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    applied_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class BootstrapStateRow(Base):
    """Durable one-shot application bootstrap decisions.

    A fresh database is marked eligible before any user-facing service runs. An
    existing database is marked complete instead, so upgrading an empty or
    imported database can never unexpectedly add a project.
    """

    __tablename__ = "bootstrap_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    engagement_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ProjectCreateRequestRow(Base):
    """An immutable project-create receipt retained after project deletion."""

    __tablename__ = "project_create_requests"

    actor_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    engagement_id: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class RuntimeInstanceRow(Base):
    """One process incarnation; IDs must never be reused after lease expiry."""

    __tablename__ = "runtime_instances"

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    version: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    heartbeat_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    lease_expires_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ProjectOwnershipRow(Base):
    """The durable fencing counter survives every owner, including no owner."""

    __tablename__ = "project_ownership"
    __table_args__ = (Index("ix_project_ownership_runtime", "runtime_id"),)

    project_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    admission_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    retirement_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    runtime_id: Mapped[str | None] = mapped_column(
        ForeignKey("runtime_instances.id"), nullable=True
    )
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    lease_expires_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    command_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ProjectViewLeaseRow(Base):
    """An open project view is admission demand until its lease lapses.

    A client renews it while the view stays open. Expiry is database time, so
    the clocks of the API worker, the host and the client never matter. Only
    the API worker's SQL-global path writes these rows; plain reads never do.
    """

    __tablename__ = "project_view_leases"
    __table_args__ = (
        Index("ix_project_view_lease_project", "project_id", "expires_at_ms"),
    )

    actor_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    lease_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    expires_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    renewed_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ProjectAdmissionHoldRow(Base):
    """Why the host is not starting a project's wanted worker right now.

    The host's admission loop records a refused start (for example the memory
    budget) and clears it once a worker owns the project, so a view can say
    why it waits instead of failing every read.
    """

    __tablename__ = "project_admission_holds"

    project_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    reason: Mapped[str] = mapped_column(String(1000), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class RuntimeCapacityPolicyRow(Base):
    __tablename__ = "runtime_capacity_policy"

    key: Mapped[str] = mapped_column(String(30), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    limits: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False)


class RuntimeCapacityReservationRow(Base):
    __tablename__ = "runtime_capacity_reservations"
    __table_args__ = (
        UniqueConstraint(
            "runtime_id",
            "project_id",
            "fencing_token",
            "request_key",
            name="uq_runtime_capacity_request",
        ),
        Index("ix_runtime_capacity_state", "state", "runtime_id"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    runtime_id: Mapped[str] = mapped_column(String(200), nullable=False)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    request_key: Mapped[str] = mapped_column(String(200), nullable=False)
    demands: Mapped[dict[str, int]] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    released_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    release_reason: Mapped[str | None] = mapped_column(String(100))


class ButlerMemoryItemRow(Base):
    __tablename__ = "butler_memory_items"
    __table_args__ = (
        UniqueConstraint(
            "scope", "scope_key", "content_hash", name="uq_butler_memory_content"
        ),
        Index("ix_butler_memory_scope", "scope", "scope_key", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    scope: Mapped[str] = mapped_column(String(30), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(200), nullable=False)
    source_project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    content: Mapped[str] = mapped_column(String(800), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(100), nullable=False)
    source_label: Mapped[str] = mapped_column(String(500), nullable=False)
    source_ref: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[str] = mapped_column(String(50), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(50), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)


class ButlerMemoryCursorRow(Base):
    __tablename__ = "butler_memory_cursors"

    project_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    last_event_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)


class RuntimeIndexStateRow(Base):
    __tablename__ = "runtime_index_state"

    source_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    source_kind: Mapped[str] = mapped_column(String(30), nullable=False)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    runtime_id: Mapped[str] = mapped_column(String(200), nullable=False)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    request_id: Mapped[str] = mapped_column(String(36), nullable=False)
    state: Mapped[str] = mapped_column(String(30), nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class MemoryBudgetPolicyRow(Base):
    __tablename__ = "memory_budget_policies"

    scope_key: Mapped[str] = mapped_column(String(200), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    policy: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class MemoryJobRow(Base):
    __tablename__ = "memory_jobs"
    __table_args__ = (Index("ix_memory_jobs_state", "state", "created_at"),)

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(String(200))
    resource_kind: Mapped[str] = mapped_column(String(100), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(200), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(40), nullable=False)
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    launch_owner: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    launch_groups: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    pending_limits: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    application_state: Mapped[str] = mapped_column(String(30), nullable=False)
    outcome: Mapped[str | None] = mapped_column(String(40))
    detail: Mapped[str | None] = mapped_column(String(4000))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    # Operator-facing context for queued and running Host commands (command,
    # chat, tool call) and their cancel request. Older Core ignores it.
    labels: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class MemoryBudgetAuditRow(Base):
    __tablename__ = "memory_budget_audit"
    __table_args__ = (Index("ix_memory_budget_audit_scope", "scope_key", "created_at"),)

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(200), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(200), nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    previous: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    proposed: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class RuntimeCommandRow(Base):
    """An immutable submission identity and its separately evolving outcome."""

    __tablename__ = "runtime_commands"
    __table_args__ = (
        UniqueConstraint(
            "actor_id", "idempotency_key", name="uq_runtime_command_request"
        ),
        UniqueConstraint("project_id", "sequence", name="uq_runtime_command_sequence"),
        Index("ix_runtime_command_dispatch", "project_id", "state", "sequence"),
        Index("ix_runtime_command_name", "name"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(200), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    lane: Mapped[str] = mapped_column(
        String(20), nullable=False, default="work", server_default="work"
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expected_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chat_start: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    accepted_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    runtime_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    fencing_token: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)


class RuntimeWorkBatchProjectRow(Base):
    """Durable participants in an atomic SQL-only Work batch."""

    __tablename__ = "runtime_work_batch_projects"
    __table_args__ = (
        Index("ix_runtime_work_batch_project_state", "project_id", "state"),
    )

    batch_id: Mapped[str] = mapped_column(
        String(200),
        ForeignKey("runtime_commands.id", ondelete="CASCADE"),
        primary_key=True,
    )
    project_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    barrier_command_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    barrier_sequence: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    runtime_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    fencing_token: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class DevicePairingOfferRow(Base):
    """Single-use hashed pairing offers shared across replaceable API workers."""

    __tablename__ = "device_pairing_offers"
    token_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    confirmation_mac: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    expires_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)


class RuntimeDeliveryRow(Base):
    """Immutable encrypted HTTP delivery frames, ordered within one command."""

    __tablename__ = "runtime_delivery"
    __table_args__ = (
        UniqueConstraint("command_id", "sequence", name="uq_runtime_delivery_sequence"),
        Index("ix_runtime_delivery_project", "project_id", "command_id"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    command_id: Mapped[str] = mapped_column(String(200), nullable=False)
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    content_reference: Mapped[str] = mapped_column(String(64), nullable=False)


class RuntimeChatBindingRow(Base):
    """Command identity committed atomically with the accepted conversation turn."""

    __tablename__ = "runtime_chat_bindings"
    __table_args__ = (Index("ix_runtime_chat_binding_turn", "project_id", "turn_id"),)
    command_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    turn_id: Mapped[str] = mapped_column(String(200), nullable=False)
    session_id: Mapped[str] = mapped_column(String(200), nullable=False)
    runtime_id: Mapped[str] = mapped_column(String(200), nullable=False)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    stream_after: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class RuntimeCommandWriteRow(Base):
    """Whether a re-runnable HTTP command's route committed any project write.

    The owner that claims such a command records this row (``wrote`` false)
    before it runs the route. Its execution transactions set ``wrote`` in the
    same transaction as their writes, so a command whose row still says false
    when its owner died saved nothing and may run again.
    """

    __tablename__ = "runtime_command_writes"
    command_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    runtime_id: Mapped[str] = mapped_column(String(200), nullable=False)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    wrote: Mapped[bool] = mapped_column(Boolean, nullable=False)


class RuntimeReleaseRow(Base):
    __tablename__ = "runtime_releases"
    version: Mapped[str] = mapped_column(String(200), primary_key=True)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    install_path: Mapped[str] = mapped_column(String(4096), nullable=False)
    state: Mapped[str] = mapped_column(String(30), nullable=False)
    staged_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class RuntimeProcessRow(Base):
    __tablename__ = "runtime_processes"
    runtime_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    version: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    pid: Mapped[int] = mapped_column(Integer, nullable=False)
    process_birth: Mapped[str] = mapped_column(String(200), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(4096), nullable=False)
    credential_reference: Mapped[str] = mapped_column(String(200), nullable=False)
    state: Mapped[str] = mapped_column(String(30), nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class DeploymentHostRow(Base):
    __tablename__ = "deployment_host"
    key: Mapped[str] = mapped_column(String(20), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    api_runtime_id: Mapped[str | None] = mapped_column(String(200))
    target_version: Mapped[str | None] = mapped_column(String(200))
    rollback_version: Mapped[str | None] = mapped_column(String(200))
    detail: Mapped[str] = mapped_column(String(4000), nullable=False)
    shutdown_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )


class RuntimeCoreIdentityRow(Base):
    """Nonsecret installation identity, independent of credentials and workers."""

    __tablename__ = "runtime_core_identity"
    key: Mapped[str] = mapped_column(String(20), primary_key=True)
    core_id: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    created_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class RuntimeRecoveryRow(Base):
    """Durable, idempotent recovery evidence for an exact ownership transition."""

    __tablename__ = "runtime_recoveries"
    __table_args__ = (Index("ix_runtime_recovery_project", "project_id"),)
    operation_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(200), nullable=False)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    source_runtime_id: Mapped[str | None] = mapped_column(String(200))
    source_fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    target_runtime_id: Mapped[str] = mapped_column(String(200), nullable=False)
    target_fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expected_handoff_revision: Mapped[int | None] = mapped_column(Integer)
    phase: Mapped[str] = mapped_column(String(30), nullable=False)
    checkpoint: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    blockers: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    created_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class DeploymentOperationRow(Base):
    """Authenticated management intent and outcome retained across host restarts."""

    __tablename__ = "deployment_operations"
    __table_args__ = (
        Index("ix_deployment_operation_actor", "actor_id", "updated_at_ms"),
    )
    operation_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(200), nullable=False)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    parameters: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    claim_owner: Mapped[str] = mapped_column(String(200), nullable=False)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class ProjectHandoffRow(Base):
    __tablename__ = "project_handoffs"
    project_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    source_runtime_id: Mapped[str] = mapped_column(String(200), nullable=False)
    source_fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    target_runtime_id: Mapped[str] = mapped_column(String(200), nullable=False)
    target_version: Mapped[str] = mapped_column(String(200), nullable=False)
    phase: Mapped[str] = mapped_column(String(30), nullable=False)
    admission_held: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    blockers: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    checkpoint: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    admitted_turn_ids: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    updated_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class RuntimeResourceRow(Base):
    __tablename__ = "runtime_resources"
    __table_args__ = (Index("ix_runtime_resource_owner", "runtime_id", "state"),)
    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    runtime_id: Mapped[str] = mapped_column(String(200), nullable=False)
    fencing_token: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(100), nullable=False)
    state: Mapped[str] = mapped_column(String(30), nullable=False)
    restoration: Mapped[str] = mapped_column(String(30), nullable=False)
    detail: Mapped[str] = mapped_column(String(4000), nullable=False)
    checkpoint: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    updated_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class StateAuditObservationRow(Base):
    """A claim the state auditor could not prove, kept across restarts.

    Grace runs from ``first_seen_at_ms``. The row is replaced only when the
    claim's proof inputs (``proof_digest``) or outcome change, never on a
    revision bump of the claimed record.
    """

    __tablename__ = "state_audit_observations"
    __table_args__ = (
        Index("ix_state_audit_observation_project", "project_id", "claim_kind"),
    )
    claim_kind: Mapped[str] = mapped_column(String(40), primary_key=True)
    entity_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    runtime_id: Mapped[str | None] = mapped_column(String(200))
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str] = mapped_column(String(1000), nullable=False)
    proof_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    first_seen_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_seen_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    grace_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reported_at_ms: Mapped[int | None] = mapped_column(BigInteger)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class StateAuditWorkerRow(Base):
    """The state auditor's last reading of one execution worker."""

    __tablename__ = "state_audit_workers"
    runtime_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(String(200))
    # None when the worker's status RPC could not be read.
    execution_state: Mapped[str | None] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(String(1000), nullable=False)
    observed_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    unproven: Mapped[int] = mapped_column(Integer, nullable=False)
    unknown: Mapped[int] = mapped_column(Integer, nullable=False)
    counts: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class DeploymentReceiptRow(Base):
    __tablename__ = "deployment_receipts"
    __table_args__ = (
        Index("ix_deployment_receipt_action_time", "action", "occurred_at_ms"),
    )
    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    occurred_at_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)


class EntityRow(Base):
    """Versioned JSON documents validated by the Pydantic domain boundary."""

    __tablename__ = "entities"
    __table_args__ = (
        Index("ix_entities_kind_engagement", "kind", "engagement_id"),
        Index(
            "ix_entities_kind_engagement_created_id",
            "kind",
            "engagement_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_entities_tool_call_recovery_created",
            "kind",
            "tool_call_status",
            "tool_call_origin",
            "created_at",
            "id",
        ),
        Index("ix_entities_engagement_updated", "engagement_id", "updated_at"),
        Index(
            "ix_entities_kind_engagement_updated_id",
            "kind",
            "engagement_id",
            "updated_at",
            "id",
        ),
        Index("ix_entities_kind_updated", "kind", "updated_at"),
        Index(
            "ix_entities_automation_run_session",
            "kind",
            "automation_run_id",
            "automation_session_id",
        ),
        Index(
            "ix_entities_automation_status_expiry",
            "kind",
            "automation_status",
            "automation_expires_at",
        ),
        Index(
            "ix_entities_kind_chat_session_created",
            "kind",
            "chat_session_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_entities_kind_harness_session_created",
            "kind",
            "harness_session_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_entities_chat_turn_status",
            "kind",
            "chat_turn_status",
            "engagement_id",
            "created_at",
            "id",
            "chat_session_id",
            "chat_turn_recovery_visible",
            "chat_turn_core_resume_pending",
        ),
        Index(
            "ix_entities_project_chat_turn_status",
            "kind",
            "engagement_id",
            "chat_turn_status",
            "created_at",
            "id",
            "chat_session_id",
            "chat_turn_recovery_visible",
            "chat_turn_core_resume_pending",
        ),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    kind: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    engagement_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    # These nullable projections keep the JSON entity envelope authoritative
    # while making the high-volume browser worker queries indexable.  They are
    # populated only for the run-scoped browser automation entity family.
    automation_run_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    automation_session_id: Mapped[str | None] = mapped_column(
        String(200), nullable=True
    )
    automation_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    automation_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # The JSON envelope remains authoritative. This nullable projection only
    # makes exact-conversation reads indexable for chat-owned entity families.
    chat_session_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # Resolve names for a page of harness sessions without reading all turns.
    harness_session_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    runtime_switch_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # Active-turn readers use these projections without fetching large JSON envelopes.
    chat_turn_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    chat_turn_recovery_visible: Mapped[bool | None] = mapped_column(nullable=True)
    chat_turn_core_resume_pending: Mapped[bool | None] = mapped_column(nullable=True)
    # Exact result and recovery lookups must not parse settled project history.
    # The JSON envelope remains authoritative; storage maintains these on writes.
    artifact_tool_call_id: Mapped[str | None] = mapped_column(String(200))
    tool_call_status: Mapped[str | None] = mapped_column(String(40))
    tool_call_origin: Mapped[str | None] = mapped_column(String(40))
    tool_call_harness_turn_id: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


# PostgreSQL indexes linked records only. SQLite keeps its original lookups.
for _full_name, _partial_name, _nonnull, _keys in (
    (
        "ix_entities_artifact_tool_call_created",
        "ix_entities_linked_artifact_created",
        EntityRow.artifact_tool_call_id,
        (
            EntityRow.kind,
            EntityRow.engagement_id,
            EntityRow.artifact_tool_call_id,
            EntityRow.created_at,
            EntityRow.id,
        ),
    ),
    (
        "ix_entities_tool_call_turn_status_created",
        "ix_entities_linked_harness_call_created",
        EntityRow.tool_call_harness_turn_id,
        (
            EntityRow.kind,
            EntityRow.tool_call_harness_turn_id,
            EntityRow.engagement_id,
            EntityRow.tool_call_status,
            EntityRow.created_at,
            EntityRow.id,
        ),
    ),
):
    Index(_full_name, *_keys).ddl_if(dialect="sqlite")
    Index(_partial_name, *_keys, postgresql_where=_nonnull.is_not(None)).ddl_if(
        dialect="postgresql"
    )

# Keep ORM metadata aligned with the additive lookup migrations.
Index(
    "ix_entities_harness_title_project",
    EntityRow.kind,
    EntityRow.harness_session_id,
    EntityRow.engagement_id,
    EntityRow.created_at,
    EntityRow.id,
)
for _index_name, _columns in (
    (
        "ix_entities_harness_chat_title",
        (
            EntityRow.kind,
            EntityRow.harness_session_id,
            EntityRow.created_at,
            EntityRow.id,
        ),
    ),
    (
        "ix_entities_harness_chat_title_project",
        (
            EntityRow.kind,
            EntityRow.harness_session_id,
            EntityRow.engagement_id,
            EntityRow.created_at,
            EntityRow.id,
        ),
    ),
):
    Index(
        _index_name,
        *_columns,
        sqlite_where=visible_harness_chat_title(EntityRow, "sqlite"),
        postgresql_where=visible_harness_chat_title(EntityRow, "postgresql"),
    )
Index(
    "ix_entities_runtime_switch",
    EntityRow.kind,
    EntityRow.runtime_switch_status,
    EntityRow.created_at,
    EntityRow.id,
)
# Only storage rows that still need work: these stay small as history grows.
for _kind in STORAGE_OPEN_ROWS:
    Index(
        "ix_entities_" + _kind + "_open",
        EntityRow.kind,
        EntityRow.created_at,
        EntityRow.id,
        sqlite_where=open_storage_row(EntityRow, _kind, "sqlite"),
        postgresql_where=open_storage_row(EntityRow, _kind, "postgresql"),
    )
# Only claims that still name live work (0057_open_claim_rows).
for _kind in OPEN_CLAIM_ROWS:
    Index(
        "ix_entities_" + _kind + "_open",
        EntityRow.kind,
        EntityRow.created_at,
        EntityRow.id,
        sqlite_where=open_claim_row(EntityRow, _kind, "sqlite"),
        postgresql_where=open_claim_row(EntityRow, _kind, "postgresql"),
    )


class WorkspaceProvenanceBlobRow(Base):
    """One immutable chunk or manifest shared by workspace observations."""

    __tablename__ = "workspace_provenance_blobs"
    __table_args__ = (
        Index("ix_workspace_provenance_blobs_engagement", "engagement_id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    engagement_id: Mapped[str] = mapped_column(
        String(200), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class WorkspaceProvenanceIndexRow(Base):
    """Small overlap index; the entity row remains the receipt authority."""

    __tablename__ = "workspace_provenance_index"
    __table_args__ = (
        Index(
            "ix_workspace_provenance_overlap",
            "workspace_key",
            "started_at",
            "completed_at",
        ),
        Index("ix_workspace_provenance_index_engagement", "engagement_id"),
    )

    observation_id: Mapped[str] = mapped_column(
        String(200), ForeignKey("entities.id", ondelete="CASCADE"), primary_key=True
    )
    engagement_id: Mapped[str] = mapped_column(
        String(200), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False
    )
    workspace_key: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(200), nullable=False)
    scope_id: Mapped[str] = mapped_column(String(200), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkspaceProvenanceOwnerRow(Base):
    """Latest matching mutation for a path and exact fingerprint in a workspace."""

    __tablename__ = "workspace_provenance_owners"
    __table_args__ = (
        Index("ix_workspace_provenance_owners_engagement", "engagement_id"),
        Index("ix_workspace_provenance_owners_observation", "observation_id"),
    )

    engagement_id: Mapped[str] = mapped_column(
        String(200), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False
    )
    workspace_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    path_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    state_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    path: Mapped[str] = mapped_column(String(4096), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(200), nullable=False)
    confidence: Mapped[str] = mapped_column(String(40), nullable=False)
    observation_id: Mapped[str] = mapped_column(
        String(200), ForeignKey("entities.id", ondelete="CASCADE"), nullable=False
    )
    completed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class SessionProjectionRow(Base):
    """Derived display watermark, separate from authoritative execution records."""

    __tablename__ = "session_projections"

    session_id: Mapped[str] = mapped_column(
        String(200), ForeignKey("entities.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)


class ResourceRelationRow(Base):
    """Indexed authoritative edges; entity arrays are compatibility projections."""

    __tablename__ = "resource_relations"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "source_kind",
            "source_id",
            "predicate",
            "target_kind",
            "target_id",
            name="uq_resource_relations_edge",
        ),
        Index(
            "ix_resource_relations_source",
            "project_id",
            "source_kind",
            "source_id",
            "predicate",
        ),
        Index(
            "ix_resource_relations_target",
            "project_id",
            "target_kind",
            "target_id",
            "predicate",
        ),
        Index("ix_resource_relations_lineage", "project_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(80), nullable=False)
    source_id: Mapped[str] = mapped_column(String(4096), nullable=False)
    source_revision: Mapped[int | None] = mapped_column(Integer)
    predicate: Mapped[str] = mapped_column(String(80), nullable=False)
    target_kind: Mapped[str] = mapped_column(String(80), nullable=False)
    target_id: Mapped[str] = mapped_column(String(4096), nullable=False)
    target_revision: Mapped[int | None] = mapped_column(Integer)
    attribution: Mapped[str | None] = mapped_column(String(200))
    provenance: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class SearchDocumentRow(Base):
    """Privacy-filtered metadata projection used by the universal omnibox."""

    __tablename__ = "search_documents"
    __table_args__ = (
        Index("ix_search_documents_project_kind", "project_id", "resource_kind"),
        Index("ix_search_documents_updated", "updated_at"),
        Index("ix_search_documents_label", "label"),
    )

    id: Mapped[str] = mapped_column(String(4096), primary_key=True)
    project_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    resource_kind: Mapped[str] = mapped_column(String(80), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(4096), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    label: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str] = mapped_column(String(2000), nullable=False, default="")
    breadcrumb: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    content: Mapped[str] = mapped_column(String(8000), nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class RunEventRow(Base):
    __tablename__ = "run_events"
    __table_args__ = (
        UniqueConstraint("run_id", "sequence", name="uq_run_events_sequence"),
        UniqueConstraint("run_id", "idempotency_key", name="uq_run_events_idempotency"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(200), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(200), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    actor_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(300), nullable=True)


class OperationEventRow(Base):
    __tablename__ = "operation_events"
    __table_args__ = (
        UniqueConstraint(
            "operation_id", "sequence", name="uq_operation_events_sequence"
        ),
        UniqueConstraint(
            "operation_id",
            "idempotency_key",
            name="uq_operation_events_idempotency",
        ),
        Index("ix_operation_events_engagement_time", "engagement_id", "occurred_at"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(200), nullable=False)
    operation_kind: Mapped[str] = mapped_column(String(80), nullable=False)
    engagement_id: Mapped[str] = mapped_column(String(200), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(200), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    actor_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(300), nullable=True)


class OpenContainerTerminalRow(Base):
    """Current event head for a terminal with no durable settlement."""

    __tablename__ = "open_container_terminals"

    operation_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    engagement_id: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    event_id: Mapped[str] = mapped_column(
        ForeignKey("operation_events.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)


class RunBudgetCounterRow(Base):
    __tablename__ = "run_budget_counters"

    run_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    tool_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    artifact_queries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_microusd: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class ChatTurnStepEventRow(Base):
    """Append-only provider/tool history for one durable chat turn."""

    __tablename__ = "chat_turn_step_events"
    __table_args__ = (
        UniqueConstraint("turn_id", "sequence", name="uq_chat_turn_steps_sequence"),
        UniqueConstraint(
            "turn_id", "idempotency_key", name="uq_chat_turn_steps_idempotency"
        ),
        Index("ix_chat_turn_steps_step", "turn_id", "step", "sequence"),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    turn_id: Mapped[str] = mapped_column(String(200), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    step: Mapped[int] = mapped_column(Integer, nullable=False)
    provider_group: Mapped[int | None] = mapped_column(Integer, nullable=True)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    tool_call_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    idempotency_key: Mapped[str] = mapped_column(String(300), nullable=False)


class ChatTurnCheckpointRow(Base):
    """Append-only deterministic replay checkpoint for a chat turn."""

    __tablename__ = "chat_turn_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "turn_id", "through_step", name="uq_chat_turn_checkpoint_boundary"
        ),
    )

    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    turn_id: Mapped[str] = mapped_column(String(200), nullable=False)
    through_step: Mapped[int] = mapped_column(Integer, nullable=False)
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    token_estimate: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class ProviderToolManifestRow(Base):
    """Immutable complete tool knowledge at one provider-session revision."""

    __tablename__ = "provider_tool_manifests"
    __table_args__ = (
        Index("ix_provider_tools_project_session", "project_id", "session_id"),
    )

    session_id: Mapped[str] = mapped_column(
        String(200), ForeignKey("entities.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[str] = mapped_column(String(200), nullable=False)
    definitions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )


class ProviderTurnQueueRow(Base):
    """Durable admission record; provider capacity is process-local."""

    __tablename__ = "provider_turn_queue"
    __table_args__ = (
        Index("ix_provider_turn_queue_dispatch", "state", "lane", "accepted_at"),
        Index("ix_provider_turn_queue_lease", "state", "lease_expires_at"),
    )

    turn_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    lane: Mapped[str] = mapped_column(String(20), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    accepted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now
    )
    admitted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_owner: Mapped[str | None] = mapped_column(String(200), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


# Linked memory (docs/design/linked-memory.md). Every table carries the
# owning project's ``engagement_id`` so the project's execution worker, which
# holds the lease, is the only writer.
class LinkedMemorySettingsRow(Base):
    __tablename__ = "linked_memory_settings"

    engagement_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    stage: Mapped[str] = mapped_column(String(20), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(200), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(50), nullable=False)


class LinkedMemoryCursorRow(Base):
    __tablename__ = "linked_memory_cursors"

    engagement_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    last_event_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)


class LinkedMemoryGoalRunRow(Base):
    __tablename__ = "linked_memory_goal_runs"
    __table_args__ = (
        Index("ix_linked_memory_goal_runs_state", "engagement_id", "state"),
    )

    goal_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    engagement_id: Mapped[str] = mapped_column(String(200), nullable=False)
    session_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    position: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    chunks: Mapped[int] = mapped_column(Integer, nullable=False)
    input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    output_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cost_usd: Mapped[float] = mapped_column(Float, nullable=False)
    mcp_queries: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(500))
    last_error: Mapped[str | None] = mapped_column(String(1000))
    created_at: Mapped[str] = mapped_column(String(50), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(50), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)


class LinkedMemoryCardRow(Base):
    __tablename__ = "linked_memory_cards"
    __table_args__ = (
        UniqueConstraint(
            "engagement_id", "content_hash", name="uq_linked_memory_card_content"
        ),
        Index("ix_linked_memory_cards_scope", "engagement_id", "state", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    engagement_id: Mapped[str] = mapped_column(String(200), nullable=False)
    scope: Mapped[str] = mapped_column(String(20), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    summary: Mapped[str] = mapped_column(String(400), nullable=False)
    applies_when: Mapped[str | None] = mapped_column(String(300))
    authority: Mapped[str] = mapped_column(String(30), nullable=False)
    audience: Mapped[str] = mapped_column(String(20), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    goal_id: Mapped[str | None] = mapped_column(String(200))
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    curator_version: Mapped[str] = mapped_column(String(30), nullable=False)
    curator_model: Mapped[str] = mapped_column(String(200), nullable=False)
    verified_at: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[str] = mapped_column(String(50), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(50), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)


class LinkedMemoryCardSourceRow(Base):
    __tablename__ = "linked_memory_card_sources"
    __table_args__ = (
        UniqueConstraint(
            "card_id", "excerpt_hash", name="uq_linked_memory_card_source"
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    card_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    engagement_id: Mapped[str] = mapped_column(String(200), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    ref: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    excerpt: Mapped[str] = mapped_column(String(500), nullable=False)
    excerpt_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    captured_at: Mapped[str] = mapped_column(String(50), nullable=False)


class LinkedMemoryLinkRow(Base):
    __tablename__ = "linked_memory_links"
    __table_args__ = (
        UniqueConstraint("from_card", "to_card", "type", name="uq_linked_memory_link"),
        Index("ix_linked_memory_links_to", "to_card"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    engagement_id: Mapped[str] = mapped_column(String(200), nullable=False)
    from_card: Mapped[str] = mapped_column(String(64), nullable=False)
    to_card: Mapped[str] = mapped_column(String(64), nullable=False)
    type: Mapped[str] = mapped_column(String(30), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    basis: Mapped[str] = mapped_column(String(30), nullable=False)
    confidence: Mapped[int] = mapped_column(Integer, nullable=False)
    curator_version: Mapped[str] = mapped_column(String(30), nullable=False)
    curator_model: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[str] = mapped_column(String(50), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(50), nullable=False)


# The ORM never updates or deletes an event row. The history of a deleted
# record is removed by the bulk statements in ``event_history``, which the
# database triggers refuse while the owning record exists.
@event.listens_for(RunEventRow, "before_update")
def _prevent_event_update(*_: object) -> None:
    raise RuntimeError("run events are append-only")


@event.listens_for(RunEventRow, "before_delete")
def _prevent_event_delete(*_: object) -> None:
    raise RuntimeError("run events are append-only")


@event.listens_for(OperationEventRow, "before_update")
def _prevent_operation_event_update(*_: object) -> None:
    raise RuntimeError("operation events are append-only")


@event.listens_for(OperationEventRow, "before_delete")
def _prevent_operation_event_delete(*_: object) -> None:
    raise RuntimeError("operation events are append-only")


def _prevent_chat_turn_ledger_change(*_: object) -> None:
    raise RuntimeError("chat turn ledgers are append-only")


for _append_only_model in (
    ChatTurnStepEventRow,
    ChatTurnCheckpointRow,
    ProviderToolManifestRow,
):
    event.listen(_append_only_model, "before_update", _prevent_chat_turn_ledger_change)
    event.listen(_append_only_model, "before_delete", _prevent_chat_turn_ledger_change)


class SchemaVersionError(RuntimeError):
    """Raised when a database was created by an incompatible Nebula version."""


class DatabaseBusyError(PoolTimeoutError):
    """Bounded capacity was unavailable; no automatic write replay is implied."""


# Waiting for SQL to return backs off to this interval.
OUTAGE_RETRY_MAX_SECONDS = 1.0


def transient_database_error(error: BaseException) -> bool:
    """True for a connection-level SQL failure that proves nothing about data.

    Refused, reset or closed connections and driver timeouts say only that SQL
    was unreachable. Constraint, programming and coordination errors are
    answers from SQL and are never transient.
    """
    if isinstance(error, DBAPIError):
        return bool(error.connection_invalidated) or isinstance(
            error, (OperationalError, InterfaceError)
        )
    return isinstance(error, (DisconnectionError, OSError, TimeoutError))


_DATABASE_MODULES = ("sqlalchemy", "psycopg", "psycopg_pool", "sqlite3", "aiosqlite")
# Library code a database call waits in; the frame that called it decides.
_WAITING_MODULES = ("asyncio", "contextlib", "selectors", "socket", "ssl")


def database_unavailable(error: BaseException) -> bool:
    """``transient_database_error`` for callers whose work is not only SQL.

    A missing executable and an unanswered vendor are ``OSError`` and
    ``TimeoutError`` too. Those count here only when database code raised them.
    """
    if isinstance(error, (DBAPIError, DisconnectionError)):
        return transient_database_error(error)
    if isinstance(error, PoolTimeoutError):
        return True
    if not isinstance(error, (OSError, TimeoutError)):
        return False
    modules = [
        str(frame.f_globals.get("__name__") or "")
        for frame, _line in traceback.walk_tb(error.__traceback__)
    ]
    raised_in = next(
        (
            name
            for name in reversed(modules)
            if name.partition(".")[0] not in _WAITING_MODULES
        ),
        "",
    )
    return raised_in == __name__ or raised_in.partition(".")[0] in _DATABASE_MODULES


class _WriterSlotConnection(_PooledConnection):
    """A writer connection that returns its writer slot when it is closed."""

    __slots__ = ("_release_slot",)

    def __init__(self, engine: AsyncEngine, release: Callable[[], None]):
        super().__init__(engine)
        self._release_slot: Callable[[], None] | None = release

    def _return_slot(self) -> None:
        release, self._release_slot = self._release_slot, None
        if release is not None:
            release()

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            self._return_slot()


# An execution worker's writers all wait for one per-runtime advisory key, so
# only one makes progress at a time. Each waiting writer still holds a pooled
# connection, and without a cap the queue filled the whole pool: read-only
# transactions, which never take that key, then waited for a connection behind
# the entire writer queue. Writers may hold at most half the pool (and at
# least two, so a writer that briefly needs a second connection still gets
# one); the rest stays free for readers.
WRITER_SLOTS_MIN_POOL = 4


def writer_slot_count(pool_size: int) -> int | None:
    if pool_size < WRITER_SLOTS_MIN_POOL:
        return None
    return max(2, pool_size // 2)


class Database:
    """One async engine per Core process and task-owned units of work."""

    def __init__(
        self,
        location: str | Path,
        *,
        echo: bool = False,
        bootstrap: bool = True,
        pool_settings: PoolSettings | None = None,
        execution_runtime_id: str | None = None,
    ) -> None:
        self.url = self._normalize_url(location)
        self.performance = PerformanceTelemetry()
        self._echo = echo
        self._bootstrap = bootstrap
        self._pool_settings = pool_settings
        if execution_runtime_id is not None and bootstrap:
            raise ValueError("execution workers must validate schema without migrating")
        self.execution_runtime_id = execution_runtime_id
        self._initialized = False
        self._initialize_lock = asyncio.Lock()
        # Seconds this process may keep waiting for an unreachable SQL server;
        # unset, a failed connection is raised at once.
        self._outage_remaining: Callable[[], float] | None = None
        # One report per outage, from whichever session waits first.
        self._outage_reported = False
        self._active_session: ContextVar[
            tuple[asyncio.Task | None, AsyncSession] | None
        ] = ContextVar("nebula_database_session", default=None)
        self._bulk_owner: ContextVar[asyncio.Task | None] = ContextVar(
            "nebula_database_bulk_reader", default=None
        )
        self._read_only_task: ContextVar[asyncio.Task | None] = ContextVar(
            "nebula_database_read_only", default=None
        )
        self._purge_task: ContextVar[asyncio.Task | None] = ContextVar(
            "nebula_database_purge", default=None
        )
        self.budget: ConnectionBudget | None = None
        self.pool_size = (
            1
            if self.url.startswith("postgresql") or self.url.endswith(":memory:")
            else 5
        )
        self.pool_state = {
            "checked_out": 0,
            "peak_checked_out": 0,
            "waiters": 0,
            "timeouts": 0,
            "connection_failures": 0,
        }
        self.engine = self._engine(self.pool_size)
        self._session_factory = async_sessionmaker(
            self.engine, expire_on_commit=False, autoflush=False
        )
        self.bulk_slots = asyncio.Semaphore(max(1, min(4, self.pool_size - 1)))
        # Set once an execution worker on PostgreSQL knows its pool size.
        self.writer_slots: asyncio.Semaphore | None = None
        self.writer_slot_limit: int | None = None
        self.performance.database_snapshot = self.pool_snapshot

    def _engine(self, size: int):
        options: dict[str, Any] = {
            "echo": self._echo,
            "pool_pre_ping": True,
            "json_serializer": dump_json,
        }
        memory = self.url.startswith("sqlite") and self.url.endswith(":memory:")
        options.update(
            poolclass=_CancelSafePool,
            pool_size=1 if memory else size,
            max_overflow=0,
            pool_reset_on_return=None,
            pool_timeout=self._pool_settings.timeout if self._pool_settings else 30,
        )
        if self.url.startswith("sqlite"):
            options["connect_args"] = {
                "timeout": 30,
                "factory": _SqliteConnection,
                "async_creator_fn": _open_sqlite,
            }
        engine = create_async_engine(self.url, **options)
        event.listen(engine.sync_engine.pool, "reset", _reset_returned)
        install_nul_replacement(engine.sync_engine)
        if engine.dialect.name == "sqlite":
            event.listen(engine.sync_engine, "connect", self._configure_sqlite)
        install_sql_timing(
            engine.sync_engine, self.performance, enabled=lambda: self._initialized
        )

        def checkout(*_):
            self.pool_state["checked_out"] += 1
            self.pool_state["peak_checked_out"] = max(
                self.pool_state["peak_checked_out"], self.pool_state["checked_out"]
            )

        def checkin(*_):
            self.pool_state["checked_out"] = max(0, self.pool_state["checked_out"] - 1)

        event.listen(engine.sync_engine, "checkout", checkout)
        event.listen(engine.sync_engine, "checkin", checkin)
        if self.execution_runtime_id is not None:
            from .execution_scope import ExecutionSQLScope

            ExecutionSQLScope(
                self.execution_runtime_id, performance=self.performance
            ).install(engine.sync_engine)
        return engine

    @staticmethod
    def _normalize_url(location: str | Path) -> str:
        value = str(location)
        if value in {"sqlite://", "sqlite+pysqlite://", "sqlite+aiosqlite://"}:
            return "sqlite+aiosqlite:///:memory:"
        for scheme in ("postgresql://", "postgres://"):
            if value.startswith(scheme):
                return "postgresql+psycopg://" + value[len(scheme) :]
        if value.startswith(("sqlite://", "sqlite+pysqlite://")):
            return value.replace(value.split(":", 1)[0], "sqlite+aiosqlite", 1)
        if "://" in value:
            return value
        if value == ":memory:":
            return "sqlite+aiosqlite:///:memory:"
        path = Path(value).expanduser().resolve()
        return f"sqlite+aiosqlite:///{path}"

    @staticmethod
    def _normalize_sync_url(location: str | Path) -> str:
        """URL for standalone Alembic/import commands, never runtime sessions."""
        return Database._normalize_url(location).replace(
            "sqlite+aiosqlite:", "sqlite+pysqlite:", 1
        )

    @staticmethod
    def _configure_sqlite(dbapi_connection: Any, _: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA database_list")
            for _, name, location in cursor.fetchall():
                if name == "main" and location:
                    for path in (
                        Path(location),
                        Path(location + "-wal"),
                        Path(location + "-shm"),
                    ):
                        if path.exists():
                            path.chmod(0o600)
        finally:
            cursor.close()

    async def initialize(self) -> None:
        async with self._initialize_lock:
            if self._initialized:
                return
            try:
                if self.engine.dialect.name == "postgresql":
                    settings = self._pool_settings or PoolSettings.from_environment()
                    async with self.engine.connect() as connection:
                        values = (
                            await connection.execute(
                                text("""
                            SELECT current_setting('max_connections')::int AS maximum,
                              current_setting('superuser_reserved_connections')::int +
                              COALESCE(current_setting('reserved_connections', true), '0')::int AS reserved,
                              (SELECT rolconnlimit FROM pg_roles WHERE rolname = session_user) AS role_limit,
                              (SELECT datconnlimit FROM pg_database WHERE datname = current_database()) AS database_limit
                        """)
                            )
                        ).one()
                    await self.engine.dispose()
                    self.budget = connection_budget(
                        settings,
                        max_connections=values.maximum,
                        postgres_reserved=values.reserved,
                        role_limit=values.role_limit,
                        database_limit=values.database_limit,
                    )
                    self._pool_settings = settings
                    self.pool_size = self.budget.pool_size
                    self.engine = self._engine(self.pool_size)
                    self._session_factory.configure(bind=self.engine)
                    self.bulk_slots = asyncio.Semaphore(
                        max(1, min(4, self.pool_size - 1))
                    )
                    self.writer_slot_limit = (
                        writer_slot_count(self.pool_size)
                        if self.execution_runtime_id is not None
                        else None
                    )
                    self.writer_slots = (
                        asyncio.Semaphore(self.writer_slot_limit)
                        if self.writer_slot_limit is not None
                        else None
                    )
                else:
                    database = self.engine.url.database
                    if database and database != ":memory:":
                        path = Path(database)
                        await asyncio.to_thread(
                            path.parent.mkdir, parents=True, exist_ok=True, mode=0o700
                        )
                        await asyncio.to_thread(path.parent.chmod, 0o700)
                if self._bootstrap:
                    await self.bootstrap()
                self._initialized = True
            except BaseException:
                self.pool_state["connection_failures"] += 1
                await self.engine.dispose()
                raise

    async def bootstrap(self) -> int:
        # Advisory-lock waits use the async driver. SQLite's nonblocking kernel
        # lock is polled without leaving a worker or file descriptor behind if
        # startup is cancelled while another process is migrating.
        descriptor = None
        database = self.engine.url.database
        try:
            if (
                self.engine.dialect.name == "sqlite"
                and database
                and database != ":memory:"
            ):
                descriptor = os.open(
                    database + ".bootstrap.lock",
                    os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                while True:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:  # diagnostic-expected: another bootstrap owns the lock; retry cooperatively and let cancellation close the descriptor.
                        await asyncio.sleep(0.05)
            async with self.engine.connect() as connection:
                postgres = self.engine.dialect.name == "postgresql"
                if postgres:
                    await connection.execute(
                        text(
                            "SELECT pg_advisory_lock(hashtext('nebula:bootstrap'), hashtext(current_schema()))"
                        )
                    )
                    await connection.commit()
                try:
                    return await connection.run_sync(self._bootstrap_on_connection)
                finally:
                    if postgres:
                        await connection.rollback()
                        await connection.execute(
                            text(
                                "SELECT pg_advisory_unlock(hashtext('nebula:bootstrap'), hashtext(current_schema()))"
                            )
                        )
                        await connection.commit()
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @staticmethod
    def _bootstrap_on_connection(connection: Any) -> int:
        empty = not inspect(connection).get_table_names()
        connection.commit()
        sqlite = connection.dialect.name == "sqlite"
        if sqlite:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            connection.begin()
        try:
            cast(Table, BootstrapStateRow.__table__).create(connection, checkfirst=True)
            marker = connection.scalar(
                select(BootstrapStateRow.key).where(
                    BootstrapStateRow.key == SCRATCH_PROJECT_BOOTSTRAP_KEY
                )
            )
            if marker is None:
                connection.execute(
                    insert(BootstrapStateRow).values(
                        key=SCRATCH_PROJECT_BOOTSTRAP_KEY,
                        status="eligible" if empty else "complete",
                        engagement_id=None,
                        created_at=utc_now(),
                        completed_at=None if empty else utc_now(),
                    )
                )
            connection.commit()
            config = Config()
            config.set_main_option(
                "script_location", str(Path(__file__).with_name("migrations"))
            )
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            connection.commit()
            current = connection.scalar(select(func.max(SchemaVersionRow.version)))
            if current is not None and current > CURRENT_SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"database schema {current} is newer than supported schema {CURRENT_SCHEMA_VERSION}"
                )
            if current is not None and current < 1:
                raise SchemaVersionError(f"no migration path from schema {current}")
            versions = (
                [CURRENT_SCHEMA_VERSION]
                if current is None
                else range(current + 1, CURRENT_SCHEMA_VERSION + 1)
            )
            for version in versions:
                connection.execute(
                    insert(SchemaVersionRow).values(
                        version=version, applied_at=utc_now()
                    )
                )
            connection.commit()
            return CURRENT_SCHEMA_VERSION
        except BaseException:
            connection.rollback()
            raise

    @contextmanager
    def read_only(self) -> Iterator[None]:
        """Open this task's new sessions and connections as read-only.

        In an execution worker each such transaction reads one snapshot
        without its runtime's exclusive key and refuses every write (see
        ``execution_scope``). Only the task that entered applies it: tasks it
        starts inherit the context but keep the ordinary path, so a background
        write never runs unlocked. A session already open in this task is
        reused unchanged. Elsewhere it changes nothing.
        """
        token = self._read_only_task.set(asyncio.current_task())
        try:
            yield
        finally:
            self._read_only_task.reset(token)

    @contextmanager
    def writing(self) -> Iterator[None]:
        """Open this task's new sessions on the ordinary writer path again.

        For work a read-only caller hands on, such as a response sender that
        records delivery, which must write under its runtime key.
        """
        token = self._read_only_task.set(None)
        try:
            yield
        finally:
            self._read_only_task.reset(token)

    @contextmanager
    def purging_history(self) -> Iterator[None]:
        """Open this task's new sessions for deleting orphaned event history.

        In an execution worker such a transaction does not hold its runtime's
        exclusive key, and may delete only event rows (see
        ``execution_scope``). Elsewhere it changes nothing.
        """
        token = self._purge_task.set(asyncio.current_task())
        try:
            yield
        finally:
            self._purge_task.reset(token)

    def end_read_only(self) -> None:
        """Put the rest of this task's ``read_only()`` block on the writer path.

        The enclosing block's exit still restores what came before it.
        """
        self._read_only_task.set(None)

    async def read_only_or_write(self, call: Callable[[], Awaitable[_T]]) -> _T:
        """Run ``call`` read-only, and again on the writer path if it wrote.

        A pure read then neither waits for nor delays its runtime's writers.
        A write is refused before anything is written, so running the call
        again with the runtime key has the effects it always had. A refusal the
        call caught and dropped still sends it to the writer path.
        """
        if self.execution_runtime_id is None:
            return await call()
        from .execution_scope import (
            is_read_only_refusal,
            recording_read_only_refusals,
        )

        with recording_read_only_refusals() as refusals:
            try:
                with self.read_only():
                    result = await call()
            except Exception as error:
                if not (refusals or is_read_only_refusal(error)):
                    raise
            else:
                if not refusals:
                    return result
        self.performance.record("db.read_only.writer_retry", 0.0)
        return await call()

    def _keyless_options(self) -> dict[str, Any] | None:
        """Options of a session that takes no runtime key, or None for a writer."""
        purge = self._purge_task.get()
        if (
            self.execution_runtime_id is not None
            and purge is not None
            and purge is asyncio.current_task()
        ):
            from .execution_scope import PURGE_OPTION

            return {PURGE_OPTION: True}
        return self._reading_only()

    def _reading_only(self) -> dict[str, Any] | None:
        task = self._read_only_task.get()
        if (
            self.execution_runtime_id is None
            or task is None
            or task is not asyncio.current_task()
        ):
            return None
        from .execution_scope import READ_ONLY_OPTION

        return {READ_ONLY_OPTION: True}

    async def _writer_slot(
        self, options: dict[str, Any] | None
    ) -> Callable[[], None] | None:
        """Wait for a writer slot; return its release, or None when uncapped.

        The wait has no timeout of its own: a writer holding a slot waits for
        the runtime key anyway, and that wait is unbounded. Read-only and
        history-purge transactions never take a slot.
        """
        slots = self.writer_slots
        if slots is None or options is not None:
            return None
        if slots.locked():
            self.pool_state["writer_slot_waits"] = (
                self.pool_state.get("writer_slot_waits", 0) + 1
            )
            with self.performance.span("db.writer_slot.wait"):
                await slots.acquire()
        else:
            await slots.acquire()
        return slots.release

    async def connect(self) -> AsyncConnection:
        """Acquire a ledger connection with the same bounded runtime budget."""
        await self.initialize()
        options = self._keyless_options()
        release = await self._writer_slot(options)
        self.pool_state["waiters"] += 1
        started = time.perf_counter()
        try:
            if release is not None:
                # Closing it returns the slot, on every path that closes it.
                gated = _WriterSlotConnection(self.engine, release)
                release = None
                try:
                    connection = await gated
                except BaseException:
                    gated._return_slot()
                    raise
            else:
                connection = await _PooledConnection(self.engine)
            try:
                if options is None and self.execution_runtime_id is not None:
                    # The first transaction may begin after connect returns.
                    # The option follows this connection, not the calling task.
                    options = {TRANSACTION_SITE_OPTION: call_site()}
                if options is not None:
                    return await connection.execution_options(**options)
                return connection
            except BaseException:
                await finish_cleanup(connection.close())
                raise
        except PoolTimeoutError as exc:
            self.pool_state["timeouts"] += 1
            raise DatabaseBusyError("Database connection capacity is busy") from exc
        except BaseException:
            self.pool_state["connection_failures"] += 1
            raise
        finally:
            if release is not None:
                release()
            self.pool_state["waiters"] -= 1
            self.performance.record(
                "db.pool.acquire", (time.perf_counter() - started) * 1000
            )

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncConnection]:
        connection = await self.connect()
        try:
            yield connection
        finally:
            await connection.close()

    @asynccontextmanager
    async def bulk(self) -> AsyncIterator[None]:
        """Share bounded read admission without inverting transaction locks."""
        task = asyncio.current_task()
        if self._bulk_owner.get() is task or self.task_session() is not None:
            yield
            return
        await self.initialize()
        site = call_site() or ("unknown", None)
        with self.performance.span("db.bulk.wait", site=site):
            await self.bulk_slots.acquire()
        token = self._bulk_owner.set(task)
        with self.performance.span("db.bulk.hold", site=site):
            try:
                yield
            finally:
                self._bulk_owner.reset(token)
                self.bulk_slots.release()

    @asynccontextmanager
    async def session(self, *, bulk: bool = False) -> AsyncIterator[AsyncSession]:
        if bulk:
            async with self.bulk():
                async with self.session() as session:
                    yield session
            return
        current = self._active_session.get()
        if current is not None and current[0] is asyncio.current_task():
            # Read helpers inside a unit of work see that unit's own writes.
            # Child tasks inherit context, but never inherit its Session.
            yield current[1]
            return
        await self.initialize()
        options = self._keyless_options()
        release = await self._writer_slot(options)
        try:
            async with self._unit_of_work(options) as session:
                yield session
        finally:
            if release is not None:
                release()

    @asynccontextmanager
    async def _unit_of_work(
        self, options: dict[str, Any] | None
    ) -> AsyncIterator[AsyncSession]:
        session = self._session_factory()
        owner = self._active_session.set((asyncio.current_task(), session))
        # Names the code holding the runtime's writer key in its telemetry.
        site = transaction_site.set(
            call_site()
            if self.execution_runtime_id is not None and options is None
            else None
        )
        self.pool_state["waiters"] += 1
        started = time.perf_counter()
        try:
            try:
                await self._connect(session, options)
            finally:
                self.pool_state["waiters"] -= 1
                self.performance.record(
                    "db.pool.acquire", (time.perf_counter() - started) * 1000
                )
            with self.performance.span("db.session"):
                yield session
                with self.performance.span("db.commit"):
                    await session.commit()
        except PoolTimeoutError as exc:
            self.pool_state["timeouts"] += 1
            await session.rollback()
            raise DatabaseBusyError("Database connection capacity is busy") from exc
        except BaseException:
            await session.rollback()
            raise
        finally:
            transaction_site.reset(site)
            self._active_session.reset(owner)
            # Repeated caller cancellation must still join connection cleanup.
            await finish_cleanup(session.close())

    def ride_out_outages(self, remaining: Callable[[], float]) -> None:
        """Wait for SQL to return while ``remaining()`` seconds are left.

        A worker installs its lease bound here: while it can still prove its
        lease is live, a session waits for a refused or reset connection to
        come back instead of failing the work that opened it. Only binding
        the connection is retried, before any statement runs, so no write is
        ever replayed. Once the bound is spent a failure is raised as before.
        """
        self._outage_remaining = remaining

    def _outage_seconds(self) -> float:
        remaining = self._outage_remaining
        return max(0.0, remaining()) if remaining is not None else 0.0

    async def _connect(
        self, session: AsyncSession, options: dict[str, Any] | None = None
    ) -> None:
        delay = 0.1
        waiting_since: float | None = None
        while True:
            bound = self._outage_seconds()
            try:
                if bound > 0:
                    # A silently dropped server must not hold a connect past
                    # the bound; past it this process may no longer wait.
                    async with asyncio.timeout(bound):
                        await session.connection(execution_options=options)
                else:
                    await session.connection(execution_options=options)
                if waiting_since is not None and self._outage_reported:
                    self._outage_reported = False
                    record_diagnostic(
                        "info",
                        "runtime",
                        "runtime.sql.reconnected",
                        "SQL returned while this worker could still prove its "
                        "leases; waiting work continued.",
                        outcome="recovered",
                        stage="database",
                        duration_ms=(time.monotonic() - waiting_since) * 1000,
                    )
                return
            except (PoolTimeoutError, asyncio.CancelledError):
                raise
            except BaseException as error:
                self.pool_state["connection_failures"] += 1
                if not transient_database_error(error):
                    raise
                left = self._outage_seconds()
                if left <= delay:
                    raise
                if waiting_since is None:
                    waiting_since = time.monotonic()
                if not self._outage_reported:
                    self._outage_reported = True
                    record_caught_exception(
                        "runtime",
                        "runtime.sql.waiting",
                        "SQL is unreachable; work waits while this worker can "
                        "prove its leases, and the worker stops before they expire.",
                        error,
                        stage="database",
                        metadata={"seconds_left": round(left, 1)},
                    )
            await asyncio.sleep(delay)
            delay = min(delay * 2, OUTAGE_RETRY_MAX_SECONDS)

    def task_session(self) -> AsyncSession | None:
        current = self._active_session.get()
        return (
            current[1]
            if current is not None and current[0] is asyncio.current_task()
            else None
        )

    async def current_schema_version(self) -> int:
        async with self.session() as session:
            value = await session.scalar(select(func.max(SchemaVersionRow.version)))
            if value is None:
                raise SchemaVersionError("database has not been bootstrapped")
            return int(value)

    async def health(self) -> dict[str, Any]:
        async with self.session() as session:
            await session.execute(text("SELECT 1"))
            version = await session.scalar(select(func.max(SchemaVersionRow.version)))
            result = {
                "database": "ok",
                "dialect": self.engine.dialect.name,
                "schema_version": version,
            }
            if self.engine.dialect.name == "sqlite":
                result["journal_mode"] = await session.scalar(
                    text("PRAGMA journal_mode")
                )
            return result

    def pool_snapshot(self) -> dict[str, Any]:
        return {
            "budget": self.budget.snapshot() if self.budget else None,
            "configured_size": self.pool_size,
            "max_overflow": 0,
            "writer_slots": self.writer_slot_limit,
            **self.pool_state,
        }

    async def dispose(self) -> None:
        await self.engine.dispose()
        self._initialized = False


class DatabaseInUseError(RuntimeError):
    """Raised when maintenance needs a database no other connection has open."""


def vacuum_sqlite(path: Path) -> dict[str, Any]:
    """Rewrite a SQLite database file so the pages deletes freed leave it.

    SQLite keeps freed pages inside the file; only VACUUM returns them to the
    disk. It refuses while any other connection, such as a running Core, has
    the database open. It needs free disk for a temporary copy of the database
    and a write-ahead log of the same size.
    """

    database = Path(path)
    if not database.is_file():
        raise FileNotFoundError(f"database not found: {database}")
    wal = Path(f"{database}-wal")

    def stored_bytes() -> int:
        return sum(item.stat().st_size for item in (database, wal) if item.exists())

    before = stored_bytes()
    started = time.monotonic()
    connection = sqlite3.connect(database, isolation_level=None, timeout=1)
    try:
        # Exclusive locking keeps the lock this transaction takes until the
        # connection closes: nothing can open the database mid-rewrite, and a
        # connection that already has it open makes this refuse.
        connection.execute("PRAGMA locking_mode=EXCLUSIVE")
        try:
            connection.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:  # diagnostic-expected: an open database is refused as DatabaseInUseError for the caller to report.
            if "locked" not in str(exc):
                raise
            raise DatabaseInUseError(
                "the database is open elsewhere; stop Nebula Core and retry"
            ) from exc
        free_pages = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
        connection.execute("COMMIT")
        connection.execute("VACUUM")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    database.chmod(0o600)
    return {
        "database": str(database),
        "bytes_before": before,
        "bytes_after": stored_bytes(),
        "free_pages_before": free_pages,
        "seconds": round(time.monotonic() - started, 1),
    }
