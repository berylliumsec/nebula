"""Observe-only auditor of active-state claims (docs/design/state-verification.md).

A non-terminal state is a claim, and every claim names its proof. The host
supervisor runs one pass every ``NEBULA_STATE_AUDIT_INTERVAL_SECONDS`` (30 s)
as its own task, outside the handoff loop and the process reconcile, so it
keeps working while a project worker is stalled, mid-activation or gone.

For each live project owner a pass classifies every claim it covers as
``proven``, ``unknown`` (the proof could not be read, or this kind's proof is
not available yet) or ``violation`` (positive evidence that the proof is
missing). It only reads, records and logs: no repair, no Butler signal and no
throttling of any work.

Covered now, from indexed proof on ``main``:

* ``project_execution``: each ``ready`` execution process, from its own
  ``execution.status/v1`` with a short timeout (a timeout is ``unknown``).
* ``provider_turn``: routing and finalizing provider turns, from an active
  ``provider_turn`` runtime resource whose runtime holds a live lease.
* ``chat_turn``: queued and waiting turns, from ``chat_turn_status``, the
  provider admission queue, the durable start command and the approval.
* ``tool_call``: running chat tool calls, from ``tool_call_status`` and their
  turn's proof, with the background command and native hook exceptions.
* ``goal``: running goals, listed through the 0057 open-claim index, from a
  proven turn, a turn awaiting Core recovery or a running subagent of the
  goal's chats. A goal whose chats hold schedules or follow-ups (due times
  not indexed) is ``unknown``; one with none of these is a violation.

Reported ``unknown`` until their proof lands (see the TODOs below): harness
turns (no runtime resource rows yet), callback waits, mission and harness
tool calls, and command tool calls whose turn has settled (command execution
status has no projection yet).

Durable observations live in ``state_audit_observations``. Grace runs from
``first_seen_at_ms``; an observation is replaced only when the claim's proof
inputs or outcome change, never on a revision bump. Violations past their
grace are reported once each (``reported_at_ms``), as one error line per
claim kind and project with the count and sample IDs; each entity's evidence
goes to debug level.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import BigInteger, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .chat_turn_headers import ChatTurnHeader, pending_engagement_turn_headers
from .database import (
    EntityRow,
    ProjectHandoffRow,
    ProjectOwnershipRow,
    ProviderTurnQueueRow,
    RuntimeChatBindingRow,
    RuntimeCommandRow,
    RuntimeInstanceRow,
    RuntimeProcessRow,
    RuntimeRecoveryRow,
    RuntimeResourceRow,
    StateAuditObservationRow,
    StateAuditWorkerRow,
)
from .diagnostics import record_caught_exception, record_diagnostic
from .query_predicates import open_claim_row, payload_key_text

PROVEN, UNKNOWN, VIOLATION = "proven", "unknown", "violation"
CLAIM_KINDS = ("project_execution", "provider_turn", "chat_turn", "tool_call", "goal")

DEFAULT_INTERVAL_SECONDS = 30
DEFAULT_GRACE_SECONDS = 120
STATUS_TIMEOUT_SECONDS = 2.0
# An unchanged observation refreshes last_seen_at_ms at most this often.
LAST_SEEN_REFRESH_MS = 5 * 60_000
# Sample entity IDs carried by one violation summary line.
VIOLATION_SAMPLES = 5

# Claim kinds whose entities cannot be listed from an index yet, and why. A
# kind listed here is reported once per pass instead of per entity.
# TODO(state-verification phase 1): cover harness sessions, subagents and
# Mission runs through their 0057 open-claim indexes (query_predicates
# open_claim_row) once harness runtime_resources rows can prove them.
PENDING_KINDS = {
    "harness_session": "runtime resource rows pending",
    "subagent": "runtime resource rows pending",
    "agent_run": "runtime resource rows pending",
}

_ACTIVE_TURN_STATUSES = (
    "queued",
    "routing",
    "waiting_approval",
    "waiting_callback",
    "finalizing",
    "interrupted",
)
_DRIVEN = {"routing", "finalizing"}
_SETTLED_TURN = {"complete", "failed", "cancelled"}
_QUEUE_LIVE = {"queued", "running"}
_COMMAND_LIVE = {"queued", "running", "uncertain"}
_ACTIVE_HOLDS = {"holding", "held"}
_COMMAND_TOOLS = {"run_command", "process_io"}
_LIVE_HANDOFF_PHASES = {"requested", "finishing", "transferable", "transferred"}
_LIVE_RECOVERY_PHASES = {"held", "prepared"}
_REASON_LIMIT = 1000


def _bounded_env(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        # diagnostic-expected: a malformed audit setting falls back to its documented default.
        return default
    return max(minimum, min(maximum, value))


def audit_interval_seconds() -> int:
    """Seconds between passes; 0 turns the auditor off."""

    return _bounded_env(
        "NEBULA_STATE_AUDIT_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS, 0, 3600
    )


def audit_grace_seconds() -> int:
    """How long an unproven claim may stand before it is logged as an error."""

    return _bounded_env(
        "NEBULA_STATE_AUDIT_GRACE_SECONDS", DEFAULT_GRACE_SECONDS, 0, 86_400
    )


@dataclass(frozen=True)
class Claim:
    """One claim's verdict in one pass."""

    kind: str
    entity_id: str
    project_id: str
    outcome: str
    reason: str
    runtime_id: str | None = None
    session_id: str | None = None
    # What the verdict was decided on. It never includes a revision, so a
    # usage charge or note on the claimed record keeps the same observation.
    proof: Mapping[str, Any] = field(default_factory=dict)
    evidence: Mapping[str, Any] = field(default_factory=dict)
    # False for an ``unknown`` whose proof is not available yet: counted, but
    # not recorded per entity, since it would only say the same thing.
    durable: bool = True

    @property
    def proof_digest(self) -> str:
        encoded = json.dumps(
            {"outcome": self.outcome, **dict(self.proof)},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass
class AuditReport:
    started_at_ms: int
    duration_ms: float
    projects: int
    workers: int
    counts: dict[str, dict[str, int]]
    pending: dict[str, str]
    claims: list[Claim]
    reported: list[Claim] = field(default_factory=list)


@dataclass(frozen=True)
class _Owner:
    project_id: str
    runtime_id: str
    fencing_token: int


def _turn_claim(
    header: ChatTurnHeader,
    *,
    runtime_id: str | None,
    resource: RuntimeResourceRow | None,
    resource_live: bool,
    queue_state: str | None,
    command_state: str | None,
    approval_status: str | None,
    held: bool,
) -> Claim | None:
    """The verdict on one unsettled chat turn, or None when it needs no proof."""

    status = header.status
    base = {
        "entity_id": header.id,
        "project_id": header.engagement_id,
        "runtime_id": runtime_id,
        "session_id": header.session_id,
    }
    proof = {
        "status": status,
        "backend": header.backend,
        "resource": resource.id if resource is not None else None,
        "resource_runtime": resource.runtime_id if resource is not None else None,
        "resource_live": resource_live,
        "queue": queue_state,
        "command": command_state,
        "approval": approval_status,
        "held": held,
    }
    if status == "interrupted":
        # Owned by Core recovery or by the operator's Stop; it claims no work.
        return None
    if header.backend == "harness":
        # TODO(state-verification phase 1): prove harness turns from the
        # harness runtime_resources rows (an active row whose runtime holds a
        # live lease, read by (runtime_id, state) like provider_turn) once
        # they are written, instead of reporting them unknown.
        return Claim(
            kind="chat_turn",
            outcome=UNKNOWN,
            reason="Harness turn proof is pending its runtime resource rows",
            proof=proof,
            durable=False,
            **base,
        )
    if status in _DRIVEN:
        if resource is None:
            return Claim(
                kind="provider_turn",
                outcome=VIOLATION,
                reason=f"Provider turn is {status} but no runtime holds an active stream for it",
                proof=proof,
                evidence={"status": status},
                **base,
            )
        if not resource_live:
            return Claim(
                kind="provider_turn",
                outcome=VIOLATION,
                reason=(
                    f"Provider turn is {status} but the runtime holding its stream "
                    "has no live lease"
                ),
                proof=proof,
                evidence={
                    "resource_id": resource.id,
                    "runtime_id": resource.runtime_id,
                },
                **base,
            )
        return Claim(
            kind="provider_turn",
            outcome=PROVEN,
            reason="Active provider stream on a live runtime",
            proof=proof,
            **base,
        )
    if queue_state in _QUEUE_LIVE:
        return Claim(
            kind="chat_turn",
            outcome=PROVEN,
            reason=f"Provider admission queue row is {queue_state}",
            proof=proof,
            **base,
        )
    if status == "queued":
        if resource is not None and resource_live:
            reason = "Active provider stream on a live runtime"
        elif command_state in _COMMAND_LIVE:
            reason = f"Its durable start command is {command_state}"
        elif held:
            reason = "Its project or chat is held"
        else:
            return Claim(
                kind="chat_turn",
                outcome=VIOLATION,
                reason="Queued turn has no admission queue row, start command or stream",
                proof=proof,
                evidence={"queue": queue_state, "command": command_state},
                **base,
            )
        return Claim(
            kind="chat_turn", outcome=PROVEN, reason=reason, proof=proof, **base
        )
    if status == "waiting_approval":
        if approval_status == "pending":
            return Claim(
                kind="chat_turn",
                outcome=PROVEN,
                reason="Its approval is pending",
                proof=proof,
                **base,
            )
        return Claim(
            kind="chat_turn",
            outcome=VIOLATION,
            reason=(
                "Turn waits for an approval that is "
                + (approval_status or "missing")
                + " and no resume is queued"
            ),
            proof=proof,
            evidence={"approval_id": header.approval_id, "approval": approval_status},
            **base,
        )
    # waiting_callback: its proof (a pending callback, working subagent, timed
    # wait or child question) is in the turn ledger, not an indexed column.
    return Claim(
        kind="chat_turn",
        outcome=UNKNOWN,
        reason="Callback wait proof is pending an indexed wait record",
        proof=proof,
        durable=False,
        **base,
    )


def _tool_call_claim(
    call_id: str,
    payload: Mapping[str, Any],
    *,
    project_id: str,
    runtime_id: str | None,
    turn_claim: Claim | None,
    turn_status: str | None,
    hook_running: bool,
) -> Claim:
    """The verdict on one running tool call."""

    origin = str(payload.get("origin") or "")
    metadata = payload.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("harness_turn_id"), str):
        # Harness vendor calls are chat calls tagged with their harness turn.
        origin = "harness"
    tool = str(payload.get("tool_name") or "")
    turn_id = payload.get("chat_turn_id")
    base = {
        "kind": "tool_call",
        "entity_id": call_id,
        "project_id": project_id,
        "runtime_id": runtime_id,
        "session_id": payload.get("chat_session_id"),
    }
    proof = {
        "origin": origin,
        "turn_id": turn_id,
        "turn_status": turn_status,
        "turn_outcome": turn_claim.outcome if turn_claim else None,
        "hook_running": hook_running,
    }
    if origin in {"mission", "harness"}:
        # TODO(state-verification phase 1): prove mission calls from the
        # 0057 open-run index and harness calls from harness runtime_resources
        # rows once both exist.
        return Claim(
            outcome=UNKNOWN,
            reason=f"Proof for {origin} tool calls is pending its projection",
            proof=proof,
            durable=False,
            **base,
        )
    if turn_claim is not None:
        return Claim(
            outcome=turn_claim.outcome,
            reason="Its turn is " + turn_claim.outcome + ": " + turn_claim.reason,
            proof=proof,
            evidence={"turn_id": turn_id},
            **base,
        )
    if turn_status is not None and turn_status not in _SETTLED_TURN:
        # Unsettled but not separately claimed: an interrupted turn the
        # ledger keeps as an unknown effect, or a harness turn.
        return Claim(
            outcome=UNKNOWN,
            reason=f"Its turn is {turn_status}; the ledger keeps the call as it was",
            proof=proof,
            durable=False,
            **base,
        )
    if hook_running:
        return Claim(
            outcome=PROVEN,
            reason="A native hook of its turn is still running",
            proof=proof,
            **base,
        )
    if tool in _COMMAND_TOOLS:
        # A background command can outlive its turn. Its CommandExecution has
        # no status projection, and the auditor never scans payloads.
        # TODO(state-verification phase 1): read the command execution status
        # projection once it exists and decide proven or violation here.
        return Claim(
            outcome=UNKNOWN,
            reason="Its turn has settled; command execution proof is pending its projection",
            proof=proof,
            durable=False,
            **base,
        )
    return Claim(
        outcome=VIOLATION,
        reason=(
            "Tool call is running but its turn is "
            + (turn_status or "missing")
            + " and nothing else runs it"
        ),
        proof=proof,
        evidence={"turn_id": turn_id, "turn_status": turn_status, "tool": tool},
        **base,
    )


def _execution_claim(
    runtime_id: str,
    status: Mapping[str, Any] | None,
    failure: str | None,
    *,
    project_id: str | None,
    exemption: str | None,
) -> Claim | None:
    """The verdict on one ready execution process's live project execution."""

    lease = (status or {}).get("lease") or {}
    project = project_id or (
        lease.get("project_id") if isinstance(lease, dict) else None
    )
    state = (status or {}).get("state")
    blockers = [str(item) for item in (status or {}).get("recovery_blockers") or ()]
    proof = {
        "state": state,
        "readable": status is not None,
        "exemption": exemption or (blockers[0] if blockers else None),
    }
    base = {
        "kind": "project_execution",
        "entity_id": runtime_id,
        "project_id": project or "",
        "runtime_id": runtime_id,
        "proof": proof,
    }
    if status is None:
        return Claim(
            outcome=UNKNOWN,
            reason="Execution status did not answer: " + (failure or "no answer"),
            **base,
        )
    if state == "ready":
        return Claim(outcome=PROVEN, reason="Project execution is ready", **base)
    if state == "unassigned" and project is None:
        return None
    evidence = {
        "state": state,
        "activation_started": status.get("activation_started"),
        "failure": status.get("failure"),
        "recovery_blockers": blockers,
    }
    if state == "prepared":
        if exemption or blockers:
            return Claim(
                outcome=PROVEN,
                reason="Prepared as "
                + (exemption or "a target with recovery blockers"),
                evidence=evidence,
                **base,
            )
        return Claim(
            outcome=VIOLATION,
            reason=(
                "Process is ready but project execution is still prepared, "
                "with no handoff, recovery or blocker that explains it"
            ),
            evidence=evidence,
            **base,
        )
    if state == "failed":
        return Claim(
            outcome=VIOLATION,
            reason="Process is ready but project execution failed",
            evidence=evidence,
            **base,
        )
    return Claim(
        outcome=UNKNOWN,
        reason=f"Project execution is {state}",
        evidence=evidence,
        **base,
    )


def _counts(claims: Iterable[Claim]) -> dict[str, dict[str, int]]:
    tally: dict[str, Counter] = {kind: Counter() for kind in CLAIM_KINDS}
    for claim in claims:
        bucket = tally.setdefault(claim.kind, Counter())
        bucket["checked"] += 1
        bucket[claim.outcome] += 1
    return {
        kind: {
            "checked": bucket["checked"],
            PROVEN: bucket[PROVEN],
            UNKNOWN: bucket[UNKNOWN],
            VIOLATION: bucket[VIOLATION],
        }
        for kind, bucket in tally.items()
    }


async def _clock_ms(session: AsyncSession) -> int:
    # Leases are written with the database clock; compare on the same clock.
    if session.bind.dialect.name == "postgresql":
        value = func.extract("epoch", func.clock_timestamp()) * 1000
    else:
        value = (func.julianday("now") - 2440587.5) * 86_400_000
    now = await session.scalar(select(cast(value, BigInteger)))
    assert now is not None
    return int(now)


# A reading older than this is not shown: the auditor stopped or was turned
# off, so it neither proves nor disproves the claim any more.
STALE_OBSERVATION_MS = 10 * 60_000
_TURN_CLAIM_KINDS = ("provider_turn", "chat_turn")


async def unconfirmed_turns(
    session: AsyncSession, project_id: str, turn_ids: Iterable[str]
) -> dict[str, int]:
    """Turns whose active claim the auditor could not prove past its grace.

    Maps each such turn to ``first_seen_at_ms``: the claim was last proven
    before then. Reads the project's open observations through their
    ``(project_id, claim_kind)`` index; an empty table costs one probe.
    """

    wanted = set(turn_ids)
    if not wanted:
        return {}
    now = await _clock_ms(session)
    found: dict[str, int] = {}
    for row in await session.scalars(
        select(StateAuditObservationRow).where(
            StateAuditObservationRow.project_id == project_id,
            StateAuditObservationRow.claim_kind.in_(_TURN_CLAIM_KINDS),
        )
    ):
        if (
            row.entity_id in wanted
            and now - row.first_seen_at_ms >= row.grace_ms
            and now - row.last_seen_at_ms < STALE_OBSERVATION_MS
        ):
            found[row.entity_id] = row.first_seen_at_ms
    return found


def _payload(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else {}


class StateAuditor:
    """Reads claims and their proof; records what it cannot prove."""

    def __init__(
        self,
        database: Any,
        *,
        worker_status: Callable[[str, float], Awaitable[Mapping[str, Any]]],
        grace_seconds: int | None = None,
        status_timeout: float = STATUS_TIMEOUT_SECONDS,
    ) -> None:
        self.database = database
        self.worker_status = worker_status
        self.grace_ms = 1000 * (
            audit_grace_seconds() if grace_seconds is None else grace_seconds
        )
        self.status_timeout = status_timeout
        self.last_report: AuditReport | None = None

    async def run_forever(self, interval: float) -> None:
        while True:
            # The first pass waits one interval, so startup and recovery run
            # before their claims are judged.
            await asyncio.sleep(interval)
            try:
                await self.run_pass()
            except Exception as error:
                record_caught_exception(
                    "runtime",
                    "runtime.state_audit.pass_failed",
                    "A state audit pass did not complete; the next pass reads everything again.",
                    error,
                    stage="state-audit",
                )

    async def _status(self, runtime_id: str) -> tuple[dict | None, str | None]:
        try:
            async with asyncio.timeout(self.status_timeout):
                status = await self.worker_status(runtime_id, self.status_timeout)
        except TimeoutError:
            # diagnostic-expected: a busy worker is unknown, never a violation.
            return None, f"no answer within {self.status_timeout:g} s"
        except Exception as error:
            # diagnostic-expected: an unreadable worker is unknown, never a violation.
            return None, (type(error).__name__ + ": " + str(error))[:300]
        return (dict(status) if isinstance(status, Mapping) else None), None

    async def run_pass(self) -> AuditReport:
        started = time.perf_counter()
        async with self.database.session() as session:
            now = await _clock_ms(session)
            live_runtimes = set(
                await session.scalars(
                    select(RuntimeInstanceRow.id).where(
                        RuntimeInstanceRow.lease_expires_at_ms > now
                    )
                )
            )
            owners = [
                _Owner(row.project_id, row.runtime_id, row.fencing_token)
                for row in await session.scalars(
                    select(ProjectOwnershipRow).where(
                        ProjectOwnershipRow.runtime_id.is_not(None),
                        ProjectOwnershipRow.lease_expires_at_ms > now,
                    )
                )
            ]
            ready = [
                row.runtime_id
                for row in await session.scalars(
                    select(RuntimeProcessRow).where(
                        RuntimeProcessRow.role == "execution",
                        RuntimeProcessRow.state == "ready",
                    )
                )
                if row.runtime_id in live_runtimes
            ]
            exemptions: dict[str, str] = {}
            for row in await session.scalars(select(ProjectHandoffRow)):
                if row.phase in _LIVE_HANDOFF_PHASES:
                    exemptions[row.target_runtime_id] = "a staged handoff target"
            for row in await session.scalars(
                select(RuntimeRecoveryRow).where(
                    RuntimeRecoveryRow.phase.in_(tuple(_LIVE_RECOVERY_PHASES))
                )
            ):
                exemptions[row.target_runtime_id] = "a recovery target"
            # Active streams of live runtimes, through the (runtime_id, state)
            # index. A stream on a dead runtime is not proof, so it is not read.
            resources: dict[str, RuntimeResourceRow] = {}
            if live_runtimes:
                for row in await session.scalars(
                    select(RuntimeResourceRow).where(
                        RuntimeResourceRow.runtime_id.in_(sorted(live_runtimes)),
                        RuntimeResourceRow.state == "active",
                    )
                ):
                    turn_id = (row.checkpoint or {}).get("turn_id")
                    if row.kind == "provider_turn" and isinstance(turn_id, str):
                        resources[turn_id] = row
        statuses = await asyncio.gather(*(self._status(item) for item in ready))
        owner_by_runtime = {owner.runtime_id: owner.project_id for owner in owners}
        claims: list[Claim] = []
        audited: set[tuple[str, str]] = set()
        worker_states: dict[str, tuple[str | None, str, str | None]] = {}
        for runtime_id, (status, failure) in zip(ready, statuses):
            claim = _execution_claim(
                runtime_id,
                status,
                failure,
                project_id=owner_by_runtime.get(runtime_id),
                exemption=exemptions.get(runtime_id),
            )
            state = status.get("state") if status else None
            worker_states[runtime_id] = (
                state,
                claim.reason if claim else f"Project execution is {state}",
                owner_by_runtime.get(runtime_id),
            )
            if claim is not None:
                claims.append(claim)
        audited.add(("project_execution", "*"))
        for owner in owners:
            try:
                async with self.database.session() as session:
                    claims.extend(
                        await self._project_claims(
                            session, owner, live_runtimes, resources
                        )
                    )
                audited.update(
                    (kind, owner.project_id)
                    for kind in ("provider_turn", "chat_turn", "tool_call", "goal")
                )
            except Exception as error:
                # One unreadable project keeps its observations; the rest go on.
                record_caught_exception(
                    "runtime",
                    "runtime.state_audit.project_failed",
                    "A project's claims could not be read this pass; its observations are kept.",
                    error,
                    stage="state-audit",
                    project_id=owner.project_id,
                )
        reported = await self._record(claims, audited, worker_states)
        report = AuditReport(
            started_at_ms=now,
            duration_ms=(time.perf_counter() - started) * 1000,
            projects=len(owners),
            workers=len(ready),
            counts=_counts(claims),
            pending=dict(PENDING_KINDS),
            claims=claims,
            reported=reported,
        )
        self.last_report = report
        record_diagnostic(
            "info",
            "runtime",
            "runtime.state_audit.pass",
            "State audit pass finished.",
            outcome="success",
            stage="state-audit",
            duration_ms=report.duration_ms,
            metadata={
                "projects": report.projects,
                "workers": report.workers,
                "counts": report.counts,
                "pending": report.pending,
            },
        )
        return report

    async def _project_claims(
        self,
        session: AsyncSession,
        owner: _Owner,
        live_runtimes: set[str],
        resources: Mapping[str, RuntimeResourceRow],
    ) -> list[Claim]:
        project = owner.project_id
        headers = [
            header
            for header in await pending_engagement_turn_headers(
                session, project, statuses=_ACTIVE_TURN_STATUSES
            )
            if header.status in _ACTIVE_TURN_STATUSES
        ]
        held_project, held_sessions = await self._holds(session, project)
        ids = [header.id for header in headers]
        queue: dict[str, str] = {}
        commands: dict[str, str] = {}
        approvals: dict[str, str] = {}
        if ids:
            queue = {
                row.turn_id: row.state
                for row in await session.execute(
                    select(
                        ProviderTurnQueueRow.turn_id, ProviderTurnQueueRow.state
                    ).where(ProviderTurnQueueRow.turn_id.in_(ids))
                )
            }
            queued = [header.id for header in headers if header.status == "queued"]
            if queued:
                for row in await session.execute(
                    select(RuntimeChatBindingRow.turn_id, RuntimeCommandRow.state)
                    .join(
                        RuntimeCommandRow,
                        RuntimeCommandRow.id == RuntimeChatBindingRow.command_id,
                    )
                    .where(
                        RuntimeChatBindingRow.project_id == project,
                        RuntimeChatBindingRow.turn_id.in_(queued),
                    )
                ):
                    if row.state in _COMMAND_LIVE or row.turn_id not in commands:
                        commands[row.turn_id] = row.state
            approval_ids = [
                header.approval_id
                for header in headers
                if header.status == "waiting_approval" and header.approval_id
            ]
            if approval_ids:
                for row in await session.execute(
                    select(EntityRow.id, EntityRow.payload).where(
                        EntityRow.id.in_(approval_ids), EntityRow.kind == "approvals"
                    )
                ):
                    approvals[row.id] = str(_payload(row.payload).get("status") or "")
        claims: list[Claim] = []
        turn_claims: dict[str, Claim] = {}
        for header in headers:
            resource = resources.get(header.id)
            claim = _turn_claim(
                header,
                runtime_id=owner.runtime_id,
                resource=resource,
                resource_live=resource is not None
                and resource.runtime_id in live_runtimes,
                queue_state=queue.get(header.id),
                command_state=commands.get(header.id),
                approval_status=approvals.get(header.approval_id or ""),
                held=held_project or header.session_id in held_sessions,
            )
            if claim is not None:
                claims.append(claim)
                turn_claims[header.id] = claim
        claims.extend(
            await self._tool_call_claims(
                session, owner, turn_claims, {h.id: h.status for h in headers}
            )
        )
        claims.extend(
            await self._goal_claims(
                session, owner, headers, turn_claims, held_project, held_sessions
            )
        )
        return claims

    async def _holds(
        self, session: AsyncSession, project: str
    ) -> tuple[bool, set[str]]:
        held_project, held_sessions = False, set()
        # A project keeps few holds; read them by (kind, project) and decide
        # in Python rather than filtering the payload in SQL.
        for (payload,) in await session.execute(
            select(EntityRow.payload).where(
                EntityRow.kind == "project_holds", EntityRow.engagement_id == project
            )
        ):
            hold = _payload(payload)
            if hold.get("status") not in _ACTIVE_HOLDS:
                continue
            if hold.get("session_id"):
                held_sessions.add(str(hold["session_id"]))
            else:
                held_project = True
        return held_project, held_sessions

    async def _tool_call_claims(
        self,
        session: AsyncSession,
        owner: _Owner,
        turn_claims: Mapping[str, Claim],
        active_status: Mapping[str, str],
    ) -> list[Claim]:
        # Only the fields a verdict needs: projected columns, plus two
        # top-level payload strings selected (never filtered) so a call's
        # arguments and result are not loaded.
        rows = list(
            await session.execute(
                select(
                    EntityRow.id,
                    EntityRow.tool_call_origin,
                    EntityRow.tool_call_harness_turn_id,
                    EntityRow.chat_session_id,
                    payload_key_text(EntityRow.payload, "chat_turn_id").label("turn"),
                    payload_key_text(EntityRow.payload, "tool_name").label("tool"),
                ).where(
                    EntityRow.kind == "tool_calls",
                    EntityRow.tool_call_status == "running",
                    EntityRow.engagement_id == owner.project_id,
                )
            )
        )
        if not rows:
            return []
        calls = [
            (
                row.id,
                {
                    "origin": row.tool_call_origin,
                    "tool_name": row.tool,
                    "chat_turn_id": row.turn,
                    "chat_session_id": row.chat_session_id,
                    "metadata": {"harness_turn_id": row.tool_call_harness_turn_id},
                },
            )
            for row in rows
        ]
        other_turns = {
            str(payload["chat_turn_id"])
            for _id, payload in calls
            if isinstance(payload.get("chat_turn_id"), str)
            and payload["chat_turn_id"] not in active_status
        }
        statuses = dict(active_status)
        if other_turns:
            statuses.update(
                {
                    row.id: row.chat_turn_status
                    for row in await session.execute(
                        select(EntityRow.id, EntityRow.chat_turn_status).where(
                            EntityRow.id.in_(sorted(other_turns)),
                            EntityRow.kind == "chat_turns",
                        )
                    )
                }
            )
        hooks: dict[str, set[str]] = {}
        claims = []
        for call_id, payload in calls:
            turn_id = payload.get("chat_turn_id")
            turn_status = statuses.get(turn_id) if isinstance(turn_id, str) else None
            session_id = payload.get("chat_session_id")
            hook_running = False
            if (
                turn_id not in turn_claims
                and (turn_status is None or turn_status in _SETTLED_TURN)
                and isinstance(session_id, str)
                and isinstance(turn_id, str)
            ):
                if session_id not in hooks:
                    hooks[session_id] = await self._running_hook_turns(
                        session, session_id
                    )
                hook_running = turn_id in hooks[session_id]
            claims.append(
                _tool_call_claim(
                    call_id,
                    payload,
                    project_id=owner.project_id,
                    runtime_id=owner.runtime_id,
                    turn_claim=turn_claims.get(turn_id)
                    if isinstance(turn_id, str)
                    else None,
                    turn_status=turn_status,
                    hook_running=hook_running,
                )
            )
        return claims

    @staticmethod
    async def _running_hook_turns(session: AsyncSession, session_id: str) -> set[str]:
        # Only for a running call whose turn settled: one chat's hook runs,
        # through the (kind, chat_session_id) index, decided in Python.
        turns = set()
        for (payload,) in await session.execute(
            select(EntityRow.payload).where(
                EntityRow.kind == "native_hook_executions",
                EntityRow.chat_session_id == session_id,
            )
        ):
            hook = _payload(payload)
            if hook.get("status") == "running" and isinstance(
                hook.get("chat_turn_id"), str
            ):
                turns.add(hook["chat_turn_id"])
        return turns

    async def _goal_claims(
        self,
        session: AsyncSession,
        owner: _Owner,
        headers: list[ChatTurnHeader],
        turn_claims: Mapping[str, Claim],
        held_project: bool,
        held_sessions: set[str],
    ) -> list[Claim]:
        """Running goals, read through the 0057 open-claim index."""

        if held_project:
            # A hold pauses every running goal; none is a claim meanwhile.
            return []
        dialect = session.bind.dialect.name
        goals = [
            (row.id, row.chat_session_id, _payload(row.payload))
            for row in await session.execute(
                select(EntityRow.id, EntityRow.chat_session_id, EntityRow.payload)
                .where(
                    open_claim_row(EntityRow, "chat_goals", dialect),
                    EntityRow.engagement_id == owner.project_id,
                )
                .order_by(EntityRow.created_at, EntityRow.id)
            )
        ]
        if not goals:
            return []
        subagent_parents = {
            str(_payload(payload).get("parent_session_id"))
            for (payload,) in await session.execute(
                select(EntityRow.payload).where(
                    open_claim_row(EntityRow, "chat_subagents", dialect),
                    EntityRow.engagement_id == owner.project_id,
                )
            )
        }
        by_session: dict[str, list[ChatTurnHeader]] = {}
        for header in headers:
            by_session.setdefault(header.session_id, []).append(header)
        claims = []
        for goal_id, session_id, payload in goals:
            if session_id in held_sessions:
                continue
            chats = {str(session_id)} | {
                str(item) for item in payload.get("child_session_ids") or ()
            }
            turns = [
                header for chat in sorted(chats) for header in by_session.get(chat, ())
            ]
            verdicts = Counter(
                turn_claims[header.id].outcome
                for header in turns
                if header.id in turn_claims
            )
            recovering = [h.id for h in turns if h.status == "interrupted"]
            working = sorted(chats & subagent_parents)
            proof = {
                "turns": sorted(f"{h.id}:{h.status}" for h in turns),
                "turn_outcomes": dict(sorted(verdicts.items())),
                "subagent_chats": working,
                "claim": bool(payload.get("execution_claim_id")),
            }
            base = {
                "kind": "goal",
                "entity_id": goal_id,
                "project_id": owner.project_id,
                "runtime_id": owner.runtime_id,
                "session_id": session_id,
                "proof": proof,
            }
            if verdicts[PROVEN] or recovering or working:
                reason = (
                    "A proven turn of its chats is active"
                    if verdicts[PROVEN]
                    else "Its turn awaits Core recovery"
                    if recovering
                    else "A subagent of its chats is running"
                )
                claims.append(Claim(outcome=PROVEN, reason=reason, **base))
                continue
            if verdicts[UNKNOWN]:
                claims.append(
                    Claim(
                        outcome=UNKNOWN,
                        reason="Its only active turns have no readable proof yet",
                        durable=False,
                        **base,
                    )
                )
                continue
            if await self._has_deferred_work(session, chats):
                # A schedule or follow-up of its chats may wake it; their due
                # times are not indexed yet, so this is not proven either way.
                claims.append(
                    Claim(
                        outcome=UNKNOWN,
                        reason="Its chats hold schedules or follow-ups whose due time is not indexed",
                        durable=False,
                        **base,
                    )
                )
                continue
            claims.append(
                Claim(
                    outcome=VIOLATION,
                    reason=(
                        "Goal is running with no proven turn, subagent, schedule or follow-up"
                        + (
                            " (its execution claim names no proven turn)"
                            if proof["claim"]
                            else ""
                        )
                    ),
                    evidence={"chats": sorted(chats)},
                    **base,
                )
            )
        return claims

    @staticmethod
    async def _has_deferred_work(session: AsyncSession, chats: set[str]) -> bool:
        found = await session.scalar(
            select(EntityRow.id)
            .where(
                EntityRow.kind.in_(("chat_schedules", "chat_queues")),
                EntityRow.chat_session_id.in_(sorted(chats)),
            )
            .limit(1)
        )
        return found is not None

    async def _record(
        self,
        claims: list[Claim],
        audited: set[tuple[str, str]],
        workers: Mapping[str, tuple[str | None, str, str | None]],
    ) -> list[Claim]:
        """Keep observations of unproven claims; report violations past grace."""

        open_claims = {
            (claim.kind, claim.entity_id): claim
            for claim in claims
            if claim.outcome != PROVEN and claim.durable
        }
        reported: list[Claim] = []
        async with self.database.session() as session:
            now = await _clock_ms(session)
            existing = {
                (row.claim_kind, row.entity_id): row
                for row in await session.scalars(select(StateAuditObservationRow))
            }
            for key, row in existing.items():
                if key in open_claims:
                    continue
                scope = "*" if row.claim_kind == "project_execution" else row.project_id
                if (row.claim_kind, scope) in audited:
                    # Proven now, or gone: its proof inputs changed.
                    await session.delete(row)
            for key, claim in open_claims.items():
                row = existing.get(key)
                digest = claim.proof_digest
                evidence = {**dict(claim.evidence), "proof": dict(claim.proof)}
                if row is None or row.proof_digest != digest:
                    if row is not None:
                        await session.delete(row)
                        await session.flush()
                    row = StateAuditObservationRow(
                        claim_kind=claim.kind,
                        entity_id=claim.entity_id,
                        project_id=claim.project_id,
                        runtime_id=claim.runtime_id,
                        outcome=claim.outcome,
                        reason=claim.reason[:_REASON_LIMIT],
                        proof_digest=digest,
                        first_seen_at_ms=now,
                        last_seen_at_ms=now,
                        grace_ms=self.grace_ms,
                        reported_at_ms=None,
                        evidence=evidence,
                    )
                    session.add(row)
                else:
                    # Same proof inputs: write only what changed, and refresh
                    # last_seen at most every LAST_SEEN_REFRESH_MS, so a
                    # standing violation costs no write on most passes.
                    reason = claim.reason[:_REASON_LIMIT]
                    if row.runtime_id != claim.runtime_id:
                        row.runtime_id = claim.runtime_id
                    if row.reason != reason:
                        row.reason = reason
                    if row.evidence != evidence:
                        row.evidence = evidence
                    if now - row.last_seen_at_ms >= LAST_SEEN_REFRESH_MS:
                        row.last_seen_at_ms = now
                if (
                    claim.outcome == VIOLATION
                    and row.reported_at_ms is None
                    and now - row.first_seen_at_ms >= row.grace_ms
                ):
                    row.reported_at_ms = now
                    reported.append(claim)
            by_runtime: dict[str, list[Claim]] = {}
            for claim in claims:
                if claim.runtime_id is not None:
                    by_runtime.setdefault(claim.runtime_id, []).append(claim)
            current = {
                row.runtime_id: row
                for row in await session.scalars(select(StateAuditWorkerRow))
            }
            for runtime_id, row in current.items():
                if runtime_id not in workers:
                    await session.delete(row)
            for runtime_id, (state, reason, project_id) in workers.items():
                tally = Counter(
                    claim.outcome for claim in by_runtime.get(runtime_id, ())
                )
                values = {
                    "project_id": project_id,
                    "execution_state": state,
                    "reason": reason[:_REASON_LIMIT],
                    "observed_at_ms": now,
                    "unproven": tally[VIOLATION],
                    "unknown": tally[UNKNOWN],
                    "counts": _counts(by_runtime.get(runtime_id, ())),
                }
                row = current.get(runtime_id)
                if row is None:
                    session.add(StateAuditWorkerRow(runtime_id=runtime_id, **values))
                else:
                    for name, value in values.items():
                        setattr(row, name, value)
        _log_violations(reported)
        return reported


def _log_violations(reported: list[Claim]) -> None:
    """One error line per (claim kind, project) per pass; entities at debug.

    A first pass past grace can report thousands of standing violations (tool
    calls the ledger keeps running after a crash, say). One line each would
    push every other error out of the bounded recent-errors window, so the
    error carries the count and a few sample IDs; the per-entity evidence
    stays in ``state_audit_observations`` and at debug level.
    """

    groups: dict[tuple[str, str], list[Claim]] = {}
    for claim in reported:
        groups.setdefault((claim.kind, claim.project_id), []).append(claim)
    for (kind, project_id), group in groups.items():
        samples = [claim.entity_id for claim in group[:VIOLATION_SAMPLES]]
        reasons = Counter(claim.reason for claim in group)
        label = kind.replace("_", " ")
        record_diagnostic(
            "error",
            "runtime",
            "runtime.state_audit.violation",
            f"{len(group)} unproven {label} claim(s) past grace: "
            + reasons.most_common(1)[0][0],
            outcome="failure",
            stage="state-audit",
            project_id=project_id or None,
            execution_id=group[0].runtime_id,
            metadata={
                "claim_kind": kind,
                "violations": len(group),
                "sample_entity_ids": samples,
                "reasons": dict(reasons.most_common(VIOLATION_SAMPLES)),
                "sample_evidence": {
                    **dict(group[0].evidence),
                    "proof": dict(group[0].proof),
                },
            },
        )
        for claim in group:
            record_diagnostic(
                "debug",
                "runtime",
                "runtime.state_audit.violation_entity",
                f"Unproven {label} claim: {claim.reason}",
                stage="state-audit",
                project_id=project_id or None,
                session_id=claim.session_id,
                execution_id=claim.runtime_id,
                metadata={
                    "claim_kind": kind,
                    "entity_id": claim.entity_id,
                    "evidence": {**dict(claim.evidence), "proof": dict(claim.proof)},
                },
            )
