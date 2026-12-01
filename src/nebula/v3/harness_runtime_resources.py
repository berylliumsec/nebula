"""Durable runtime resource rows that prove harness work is running.

A provider turn writes an active ``runtime_resources`` row when its stream
starts and closes it when it ends (``RuntimeChatJournal``). Harness turns
(chat, analysis and Mission stages) and harness Mission runs do the same here,
so their liveness is provable from SQL alone: an active row names the runtime
and fencing token that runs the work, and a vendor process it started is
recorded on the row with its kernel birth identity, so a later check can tell
a surviving process from a reused PID.

Every exit closes the row. A live owner closes it when the work ends, however
it ends; a dead owner's rows are closed by expired-owner reconciliation
(``close_dead_owner_rows``), which keeps their checkpoint, vendor process
included, as the record of what that owner left.

Rows are written only by a project execution worker (an exact project lease
and the host coordination store). A single-process Core has neither and
records nothing. Writing a row is bookkeeping: a failure to write it is
recorded and never stops the work it describes.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hashlib
import os
from typing import Any, AsyncIterator, Callable
from weakref import WeakKeyDictionary

from sqlalchemy import select

from .async_utils import finish_cleanup
from .database import (
    OUTAGE_RETRY_MAX_SECONDS,
    RuntimeResourceRow,
    transient_database_error,
)
from .diagnostics import record_caught_exception
from .execution_scope import current_execution_lease
from .process_identity import process_birth
from .runtime_coordination import ProjectLease

HARNESS_TURN = "harness_turn"
HARNESS_MISSION_RUN = "harness_mission_run"
HARNESS_RESOURCE_KINDS = (HARNESS_TURN, HARNESS_MISSION_RUN)
_PREFIX = {HARNESS_TURN: "harness-turn:", HARNESS_MISSION_RUN: "harness-run:"}
_DETAIL = {
    HARNESS_TURN: "A harness turn is running on its current runtime",
    HARNESS_MISSION_RUN: "A harness Mission run is running on its current runtime",
}
DEAD_OWNER_DETAIL = (
    "The original runtime exited; its harness work is settled by the next "
    "owner and its vendor process, if any, is recorded here."
)

# The host coordination store of each harness runtime, and the seconds its
# worker may still wait for unreachable SQL, set by the execution kernel.
# Keyed weakly so a discarded service is not kept alive.
_COORDINATION: WeakKeyDictionary[Any, tuple[Any, Callable[[], float] | None]] = (
    WeakKeyDictionary()
)


def bind_harness_resources(
    service: Any,
    coordination: Any,
    *,
    outage_remaining: Callable[[], float] | None = None,
) -> None:
    """Let ``service`` record its work under the worker's project lease.

    ``outage_remaining`` is the worker's provable lease window, as the chat
    stream journal uses it: closing a row is retried through a SQL outage
    while it lasts.
    """
    _COORDINATION[service] = (coordination, outage_remaining)


def resource_id(lease: ProjectLease, kind: str, identity: str) -> str:
    """One row per work item and owner incarnation, never another owner's."""
    material = "\0".join(
        (lease.project_id, lease.runtime_id, str(lease.fencing_token), identity)
    )
    return _PREFIX[kind] + hashlib.sha256(material.encode()).hexdigest()


def vendor_process_id(connection: Any) -> int | None:
    """The PID of the vendor CLI behind a harness connection, when it has one.

    Codex and Grok connections hold their process on an RPC wrapper; a Claude
    Agent SDK connection holds it inside the SDK client's transport.
    """
    candidates = (
        getattr(getattr(connection, "rpc", None), "process", None),
        getattr(
            getattr(getattr(connection, "client", None), "_transport", None),
            "_process",
            None,
        ),
    )
    for process in candidates:
        pid = getattr(process, "pid", None)
        if type(pid) is int and pid > 0:
            return pid
    return None


@dataclass
class HarnessResource:
    """One recorded work item; every method is a no-op when nothing was written."""

    coordination: Any = None
    lease: ProjectLease | None = None
    id: str | None = None
    kind: str = HARNESS_TURN
    process_ids: set[int] = field(default_factory=set)
    outage_remaining: Callable[[], float] | None = None

    async def record_vendor_process(self, connection: Any) -> None:
        if self.id is None or self.lease is None:
            return
        pid = vendor_process_id(connection)
        if pid is None or pid in self.process_ids:
            return
        try:
            birth = process_birth(pid)
            group = os.getpgid(pid) if hasattr(os, "getpgid") else None
        except (OSError, RuntimeError, ValueError) as error:
            # diagnostic-expected: an exited or unreadable process keeps its PID only.
            record_caught_exception(
                "harnesses",
                "harnesses.runtime_resource.process_identity_unavailable",
                "A harness vendor process's birth identity could not be read.",
                error,
                stage="runtime-resource",
            )
            birth, group = None, None
        try:
            async with self.coordination.fenced(self.lease) as session:
                row = await session.get(RuntimeResourceRow, self.id)
                if row is None or not _owned(row, self.lease):
                    return
                row.checkpoint = {
                    **row.checkpoint,
                    "vendor_pid": pid,
                    "vendor_process_birth": birth,
                    "vendor_process_group": group,
                }
                row.updated_at_ms = await self.coordination._clock_ms(session)
            self.process_ids.add(pid)
        except Exception as error:
            record_caught_exception(
                "harnesses",
                "harnesses.runtime_resource.process_not_recorded",
                "A harness vendor process could not be recorded on its runtime resource.",
                error,
                stage="runtime-resource",
            )

    async def close(self) -> None:
        """Close the row, retrying a SQL outage while the lease is provable.

        A row left active on a live owner would pin its project (retirement,
        quiescence and the roller all wait on it) until that worker dies, so
        a connection-level failure is retried, as chat stream publication
        is, for as long as the worker may still act without SQL. Past that
        window the worker loses its lease, and expired-owner reconciliation
        closes the row with the rest of its work.
        """
        if self.id is None or self.lease is None:
            return
        delay, retried = 0.1, False
        while True:
            try:
                async with self.coordination.fenced(self.lease) as session:
                    row = await session.get(RuntimeResourceRow, self.id)
                    if row is not None and _owned(row, self.lease):
                        row.state = "closed"
                        row.updated_at_ms = await self.coordination._clock_ms(
                            session
                        )
                self.id = None
                return
            except Exception as error:
                remaining = self.outage_remaining
                if (
                    remaining is not None
                    and transient_database_error(error)
                    and remaining() > delay
                ):
                    if not retried:
                        retried = True
                        record_caught_exception(
                            "harnesses",
                            "harnesses.runtime_resource.close_retrying",
                            "A finished harness work item's runtime resource lost its SQL "
                            "connection while closing; it is retried while the project "
                            "lease is provable.",
                            error,
                            stage="runtime-resource",
                        )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, OUTAGE_RETRY_MAX_SECONDS)
                    continue
                # An owner that lost its lease cannot close the row;
                # expired-owner reconciliation closes it with the rest of
                # that owner's work.
                record_caught_exception(
                    "harnesses",
                    "harnesses.runtime_resource.close_failed",
                    "A finished harness work item's runtime resource could not be closed.",
                    error,
                    stage="runtime-resource",
                )
                return


def _owned(row: RuntimeResourceRow, lease: ProjectLease) -> bool:
    return (row.project_id, row.runtime_id, row.fencing_token) == (
        lease.project_id,
        lease.runtime_id,
        lease.fencing_token,
    )


async def begin_resource(
    service: Any,
    kind: str,
    identity: str,
    engagement_id: str,
    checkpoint: dict[str, Any],
) -> HarnessResource:
    """Record ``identity`` as active work of this owner, or return a no-op."""
    coordination, outage_remaining = _COORDINATION.get(service, (None, None))
    lease = current_execution_lease()
    if coordination is None or lease is None or lease.project_id != engagement_id:
        return HarnessResource()
    key = resource_id(lease, kind, identity)
    try:
        async with coordination.fenced(lease) as session:
            now = await coordination._clock_ms(session)
            row = await session.get(RuntimeResourceRow, key)
            if row is None:
                session.add(
                    RuntimeResourceRow(
                        id=key,
                        project_id=lease.project_id,
                        runtime_id=lease.runtime_id,
                        fencing_token=lease.fencing_token,
                        kind=kind,
                        state="active",
                        # Not restorable by another worker: a vendor turn
                        # pins its project like the harness handles do.
                        restoration="pinned",
                        detail=_DETAIL[kind],
                        checkpoint=checkpoint,
                        updated_at_ms=now,
                    )
                )
            else:
                row.state, row.updated_at_ms = "active", now
    except Exception as error:
        record_caught_exception(
            "harnesses",
            "harnesses.runtime_resource.begin_failed",
            "A harness work item's runtime resource could not be recorded; the work continues.",
            error,
            stage="runtime-resource",
        )
        return HarnessResource()
    return HarnessResource(
        coordination=coordination,
        lease=lease,
        id=key,
        kind=kind,
        outage_remaining=outage_remaining,
    )


@asynccontextmanager
async def harness_turn_resource(
    service: Any, turn: Any
) -> AsyncIterator[HarnessResource]:
    """Hold an active row for one harness turn while it streams."""
    resource = await begin_resource(
        service,
        HARNESS_TURN,
        turn.id,
        turn.engagement_id,
        {
            "harness_turn_id": turn.id,
            "origin": getattr(turn.origin, "value", turn.origin),
            "chat_turn_id": turn.chat_turn_id,
            "run_id": turn.run_id,
        },
    )
    try:
        yield resource
    finally:
        await finish_cleanup(resource.close())


async def begin_mission_run_resource(service: Any, run: Any) -> HarnessResource:
    """Record a harness Mission run as active; close it with ``close_resource``."""
    return await begin_resource(
        service,
        HARNESS_MISSION_RUN,
        run.id,
        run.engagement_id,
        {"run_id": run.id},
    )


async def close_resource(resource: HarnessResource | None) -> None:
    if resource is not None:
        await finish_cleanup(resource.close())


async def close_dead_owner_rows(session, owner: ProjectLease, now: int) -> list[str]:
    """Close the harness rows a provably dead owner left active.

    Its harness turns are marked for settlement by the next owner's startup
    (``HARNESS_RUNTIME_STOP``); the rows would otherwise hold recovery
    forever. The checkpoint is kept, so a vendor process the owner started
    stays identifiable by PID and birth.
    """
    closed = []
    for row in await session.scalars(
        select(RuntimeResourceRow)
        .where(
            RuntimeResourceRow.project_id == owner.project_id,
            RuntimeResourceRow.runtime_id == owner.runtime_id,
            RuntimeResourceRow.fencing_token == owner.fencing_token,
            RuntimeResourceRow.kind.in_(HARNESS_RESOURCE_KINDS),
            RuntimeResourceRow.state != "closed",
        )
        .order_by(RuntimeResourceRow.id)
    ):
        row.state, row.detail, row.updated_at_ms = "closed", DEAD_OWNER_DETAIL, now
        closed.append(row.id)
    return closed
