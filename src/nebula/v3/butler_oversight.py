"""Durable project-scoped Watch foundation for conversation goals.

Core records goal transitions before waking this worker. The immutable project
stream is an operation-event stream whose operation ID is derived from the
project ID; no chat transcript or raw tool result is copied into its packets.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
from contextlib import suppress
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, TypeVar
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import Field, field_validator, model_validator
from sqlalchemy import select

from .runtime_holds import routable
from .stored_entities import decode_stored
from .project_hold_gate import is_held
from .database import EntityRow
from .diagnostics import create_diagnostic_task, record_caught_exception
from .domain import (
    Artifact,
    GOAL_COMPLETION_PROPOSAL_KEY,
    ButlerAccountCredit,
    ButlerAction,
    ButlerAgentReport,
    ButlerAuthorityPolicy,
    ButlerDecision,
    ButlerGoalWatch,
    ButlerHarnessQuota,
    ButlerIncident,
    ButlerProjectState,
    ButlerRecoveryCase,
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatMessage,
    ChatRole,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Entity,
    Engagement,
    HarnessTurn,
    HarnessProfile,
    NebulaModel,
    OperationEvent,
    ProviderProfile,
    utc_now,
)
from .recovery_markers import RUNTIME_STOP_REVIEW_SUFFIX
from .storage import ConflictError, ModelSafeConflict, NebulaStore, NotFoundError

if TYPE_CHECKING:
    from .butler_authority import ButlerAuthorityService
    from .butler_recovery import ButlerRecoveryService
    from .butler_memory import ButlerMemoryService
    from .butler_review import ButlerReviewer
    from .storage import StoreTransaction


PROJECT_STREAM_KIND = "butler_project"
LEASE_DURATION = timedelta(seconds=60)
PROJECT_RECHECK_SECONDS = 30.0
OVERVIEW_PAGE_SIZE = 50


def _stable_id(prefix: str, value: str) -> str:
    return f"{prefix}:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


def project_stream_id(engagement_id: str) -> str:
    return _stable_id("butler-project", engagement_id)


def watch_id(goal_id: str) -> str:
    return _stable_id("butler-watch", goal_id)


def project_state_id(engagement_id: str) -> str:
    return _stable_id("butler-state", engagement_id)


def incident_id(engagement_id: str, incident_key: str) -> str:
    return _stable_id("butler-incident", f"{engagement_id}\0{incident_key}")


def _progress_incident_key(goal_id: str) -> str:
    return f"goal-progress-overdue:{goal_id}"


class ButlerEvidenceRef(NebulaModel):
    kind: Literal[
        "goal",
        "chat_turn",
        "harness_turn",
        "tool_call",
        "approval",
        "harness_interaction",
        "chat_queue",
        "mission",
        "artifact",
        "resource",
        "agent_report",
        "incident",
        "decision",
        "action",
    ]
    id: str = Field(min_length=1, max_length=200)
    project_id: str = Field(min_length=1, max_length=200)


class ButlerEventPayload(NebulaModel):
    schema_version: Literal["nebula.butler-event/v1"] = "nebula.butler-event/v1"
    project_id: str = Field(min_length=1, max_length=200)
    goal_id: str | None = Field(default=None, max_length=200)
    session_id: str | None = Field(default=None, max_length=200)
    source: Literal[
        "core",
        "core_recovery",
        "agent",
        "harness",
        "provider",
        "openrouter_credits_api",
    ]
    causal_event_id: str | None = Field(default=None, max_length=200)
    actor_id: str | None = Field(default=None, max_length=200)
    actor_role: Literal["main_agent", "subagent", "core"]
    parent_goal_id: str | None = Field(default=None, max_length=200)
    summary: str = Field(min_length=1, max_length=500)
    metrics: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    verification_state: Literal[
        "core_observed",
        "agent_reported",
        "provider_observed",
        "vendor_reported",
        "verified",
        "unknown",
    ]
    evidence_refs: list[ButlerEvidenceRef] = Field(default_factory=list, max_length=10)
    incident_key: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def bounded_project_packet(self) -> "ButlerEventPayload":
        if any(ref.project_id != self.project_id for ref in self.evidence_refs):
            raise ValueError("event evidence must belong to its project")
        if len(self.metrics) > 16 or any(
            len(key) > 80 or isinstance(value, str) and len(value) > 200
            for key, value in self.metrics.items()
        ):
            raise ValueError("event metrics exceed the compact packet limit")
        return self


class ReportEvidenceRef(NebulaModel):
    """An agent-selected reference; Core resolves its project before storage."""

    kind: Literal["goal", "chat_turn", "harness_turn", "artifact"]
    id: str = Field(min_length=1, max_length=200)


class GoalProgressReport(NebulaModel):
    what_changed: str = Field(min_length=1, max_length=500)
    evidence_gained: list[str] = Field(min_length=1, max_length=8)
    criterion_advanced: str = Field(min_length=1, max_length=300)
    next_step: str = Field(min_length=1, max_length=500)
    blockers: list[str] = Field(default_factory=list, max_length=8)
    evidence_refs: list[ReportEvidenceRef] = Field(default_factory=list, max_length=8)
    # The goal plan entry (0-based) the agent is now working on.
    plan_index: int | None = Field(default=None, ge=0, le=199)

    @field_validator("evidence_gained", "blockers")
    @classmethod
    def bounded_lines(cls, values: list[str]) -> list[str]:
        if any(not value.strip() or len(value) > 300 for value in values):
            raise ValueError("report entries must contain 1 to 300 characters")
        return values


class GoalAttentionReport(NebulaModel):
    condition: Literal["machine_unreachable", "machine_down", "other"]
    machine: str | None = Field(default=None, max_length=253)
    symptom: str = Field(min_length=1, max_length=500)
    impact: str = Field(min_length=1, max_length=500)
    evidence: list[str] = Field(min_length=1, max_length=8)
    attempted_recovery: str = Field(min_length=1, max_length=500)
    urgency: Literal["routine", "soon", "urgent"]
    help_requested: str = Field(min_length=1, max_length=500)
    evidence_refs: list[ReportEvidenceRef] = Field(default_factory=list, max_length=8)

    @field_validator("evidence")
    @classmethod
    def bounded_evidence(cls, values: list[str]) -> list[str]:
        if any(not value.strip() or len(value) > 300 for value in values):
            raise ValueError("report evidence must contain 1 to 300 characters")
        return values

    @model_validator(mode="after")
    def machine_condition_has_identity(self) -> "GoalAttentionReport":
        if self.condition in {"machine_unreachable", "machine_down"}:
            if not self.machine:
                raise ValueError("machine reports require a hostname or IP address")
            normalize_machine(self.machine)
        return self


class IncidentAcknowledgeRequest(NebulaModel):
    expected_revision: int = Field(ge=1)


def normalize_machine(value: str) -> str:
    """Canonicalize only explicit host/IP identity, without network lookups."""

    candidate = value.strip().lower().rstrip(".")
    address = (
        candidate[1:-1]
        if candidate.startswith("[") and candidate.endswith("]")
        else candidate
    )
    try:
        return ipaddress.ip_address(address).compressed
    except ValueError:
        # diagnostic-expected: non-IP text is checked as a hostname below.
        pass
    if len(candidate) > 253 or not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*",
        candidate,
    ):
        raise ValueError("machine must be a hostname or IP address")
    return candidate


EntityT = TypeVar("EntityT", bound=Entity)


async def _entity_in_transaction(
    transaction: StoreTransaction, model: type[EntityT], entity_id: str
) -> EntityT | None:
    row = await transaction.session.get(EntityRow, entity_id)
    if row is None:
        return None
    if row.kind != model.entity_kind:
        raise ConflictError(f"entity {entity_id} has an unexpected kind")
    return decode_stored(model, row.payload)


def _coverage_reason() -> str:
    return (
        "Completed goal turns receive bounded semantic review. Structured harness "
        "progress reports are not connected yet."
    )


async def _ensure_project_state(
    transaction: StoreTransaction, engagement_id: str
) -> None:
    if (
        await _entity_in_transaction(
            transaction, ButlerProjectState, project_state_id(engagement_id)
        )
    ) is None:
        (
            await transaction.add(
                ButlerProjectState(
                    id=project_state_id(engagement_id), engagement_id=engagement_id
                )
            )
        )


def _watch_for_goal(goal: ChatGoal, *, recovered: bool = False) -> ButlerGoalWatch:
    running = goal.status == ChatGoalStatus.RUNNING
    return ButlerGoalWatch(
        id=watch_id(goal.id),
        engagement_id=goal.engagement_id,
        goal_id=goal.id,
        session_id=goal.session_id,
        parent_goal_id=goal.parent_goal_id,
        status=goal.status,
        deadline_generation=1 if running else 0,
        report_capability="turn_output_only",
        coverage_reason=(
            "Watch was restored from the current goal after Core restart; "
            "earlier goal events may be unavailable. " + _coverage_reason()
            if recovered
            else _coverage_reason()
        )[:500],
    )


async def _append_project_event(
    transaction: StoreTransaction,
    *,
    engagement_id: str,
    event_type: str,
    payload: ButlerEventPayload,
    idempotency_key: str,
    now: datetime,
) -> OperationEvent:
    if payload.project_id != engagement_id:
        raise ValueError("oversight event project does not match its stream")
    stream_id = project_stream_id(engagement_id)
    (await transaction.lock_operation_stream(stream_id, project_id=engagement_id))
    (await _ensure_project_state(transaction, engagement_id))
    event = await transaction.append_operation_event(
        stream_id,
        PROJECT_STREAM_KIND,
        engagement_id,
        event_type,
        payload.model_dump(mode="json"),
        idempotency_key=idempotency_key,
        occurred_at=now,
    )
    transaction.oversight_projects_changed.add(engagement_id)
    return event


async def _resolve_progress_incident(
    transaction: StoreTransaction, *, goal: ChatGoal, reason: str, now: datetime
) -> None:
    key = _progress_incident_key(goal.id)
    record_id = incident_id(goal.engagement_id, key)
    incident = await _entity_in_transaction(transaction, ButlerIncident, record_id)
    if incident is None or incident.status == "resolved":
        return
    (
        await transaction.update(
            ButlerIncident,
            incident.id,
            {"status": "resolved", "resolved_at": now},
            expected_revision=incident.revision,
        )
    )
    (
        await _append_project_event(
            transaction,
            engagement_id=goal.engagement_id,
            event_type="incident.resolved",
            payload=ButlerEventPayload(
                project_id=goal.engagement_id,
                goal_id=goal.id,
                session_id=goal.session_id,
                source="core",
                actor_role="core",
                summary=reason,
                verification_state="core_observed",
                evidence_refs=[
                    ButlerEvidenceRef(
                        kind="incident", id=incident.id, project_id=goal.engagement_id
                    ),
                    ButlerEvidenceRef(
                        kind="goal", id=goal.id, project_id=goal.engagement_id
                    ),
                ],
                incident_key=key,
            ),
            idempotency_key=f"progress-overdue-resolved:{incident.id}:{incident.revision + 1}",
            now=now,
        )
    )


def _goal_transition_summary(action: str, goal: ChatGoal) -> str:
    """The event summary, carrying the completion a reviewer must judge."""

    if action == "completion_review_requested":
        proposal = goal.metadata.get(GOAL_COMPLETION_PROPOSAL_KEY) or {}
        claimed = " ".join(str(proposal.get("completion_summary") or "").split())
        return (
            "Agent proposed completion; Core holds it for closure review. "
            "Agent-reported, not verified: " + claimed
        )[:500]
    if action == "runtime_stop_review_requested":
        reason = " ".join((goal.blocked_reason or "").split())
        return ("Goal paused for review after repeated runtime stops. " + reason)[:500]
    if action == "completed" and goal.completion_summary:
        claimed = " ".join(goal.completion_summary.split())
        return ("Goal completed. Summary: " + claimed)[:500]
    return f"Goal {action}."


async def record_goal_transition(
    transaction: StoreTransaction, before: ChatGoal, after: ChatGoal
) -> None:
    """Record a changed goal status and its Watch in the goal write transaction."""

    if before.id != after.id or before.engagement_id != after.engagement_id:
        raise ValueError("goal transition changed identity or project")
    if before.status == after.status:
        return
    now = utc_now()
    prior = await _entity_in_transaction(
        transaction, ButlerGoalWatch, watch_id(after.id)
    )
    if prior is None:
        watch = _watch_for_goal(after)
        (await transaction.add(watch))
    else:
        running = after.status == ChatGoalStatus.RUNNING
        watch = await transaction.update(
            ButlerGoalWatch,
            prior.id,
            {
                "status": after.status,
                "progress_due_at": None,
                "deadline_generation": (
                    prior.deadline_generation + 1
                    if running
                    else prior.deadline_generation
                ),
                "closed_at": None,
                "report_capability": "turn_output_only",
                "coverage_reason": _coverage_reason(),
            },
            expected_revision=prior.revision,
        )
    action = (
        "started"
        if after.status == ChatGoalStatus.RUNNING
        and before.status == ChatGoalStatus.DRAFT
        else "resumed"
        if after.status == ChatGoalStatus.RUNNING
        # The agent proposed completion and Core held it for closure review;
        # this is a decision for the reviewer, not an operational blocker.
        else "completion_review_requested"
        if after.awaiting_completion_review
        # Core stopped continuing the goal after repeated runtime stops; its
        # saved reply needs a review before anything resumes it.
        else "runtime_stop_review_requested"
        if after.status == ChatGoalStatus.PAUSED
        and (after.blocked_reason or "").endswith(RUNTIME_STOP_REVIEW_SUFFIX)
        else after.status.value
    )
    if after.status in {ChatGoalStatus.COMPLETED, ChatGoalStatus.CANCELLED}:
        (
            await _resolve_progress_incident(
                transaction,
                goal=after,
                reason="Goal stopped waiting for a progress checkpoint.",
                now=now,
            )
        )
    payload = ButlerEventPayload(
        project_id=after.engagement_id,
        goal_id=after.id,
        session_id=after.session_id,
        source="core",
        actor_role="subagent" if after.parent_goal_id else "main_agent",
        parent_goal_id=after.parent_goal_id,
        summary=_goal_transition_summary(action, after),
        metrics={
            "goal_revision": after.revision,
            "watch_generation": watch.deadline_generation,
        },
        verification_state="core_observed",
        evidence_refs=[
            ButlerEvidenceRef(kind="goal", id=after.id, project_id=after.engagement_id)
        ],
    )
    (
        await _append_project_event(
            transaction,
            engagement_id=after.engagement_id,
            event_type=f"goal.{action}",
            payload=payload,
            idempotency_key=f"goal:{after.id}:revision:{after.revision}:status",
            now=now,
        )
    )


async def record_goal_plan_change(
    transaction: StoreTransaction, before: ChatGoal, after: ChatGoal
) -> None:
    """Wake semantic review only for a material edit to a watched goal."""

    if before.id != after.id or before.engagement_id != after.engagement_id:
        raise ValueError("goal edit changed identity or project")
    if before.status == ChatGoalStatus.DRAFT or not any(
        (
            before.objective != after.objective,
            before.completion_criteria != after.completion_criteria,
            before.plan != after.plan,
        )
    ):
        return
    now = utc_now()
    (
        await _append_project_event(
            transaction,
            engagement_id=after.engagement_id,
            event_type="goal.plan_changed",
            payload=ButlerEventPayload(
                project_id=after.engagement_id,
                goal_id=after.id,
                session_id=after.session_id,
                source="core",
                actor_role="subagent" if after.parent_goal_id else "main_agent",
                parent_goal_id=after.parent_goal_id,
                summary="Goal objective, criteria, or plan changed.",
                metrics={
                    "goal_revision": after.revision,
                    "objective_changed": before.objective != after.objective,
                    "criteria_changed": before.completion_criteria
                    != after.completion_criteria,
                    "plan_changed": before.plan != after.plan,
                },
                verification_state="core_observed",
                evidence_refs=[
                    ButlerEvidenceRef(
                        kind="goal", id=after.id, project_id=after.engagement_id
                    )
                ],
            ),
            idempotency_key=f"goal:{after.id}:plan:{after.revision}",
            now=now,
        )
    )


async def _report_evidence(
    transaction: StoreTransaction,
    *,
    project_id: str,
    references: list[ReportEvidenceRef],
) -> list[ButlerEvidenceRef]:
    resolved: list[ButlerEvidenceRef] = []
    for reference in references:
        record: ChatGoal | ChatTurn | HarnessTurn | Artifact | None
        if reference.kind == "goal":
            record = await _entity_in_transaction(transaction, ChatGoal, reference.id)
        elif reference.kind == "chat_turn":
            record = await _entity_in_transaction(transaction, ChatTurn, reference.id)
        elif reference.kind == "harness_turn":
            record = await _entity_in_transaction(
                transaction, HarnessTurn, reference.id
            )
        else:
            record = await _entity_in_transaction(transaction, Artifact, reference.id)
        if record is None or record.engagement_id != project_id:
            # The agent chose this reference: name it so it can correct it.
            # Whether it is absent or foreign is not disclosed.
            raise ModelSafeConflict(
                f"report evidence {reference.kind} {reference.id!r} is missing "
                "or belongs to another project",
                next_action=(
                    f"Remove or replace the evidence_refs entry {reference.kind} "
                    f"{reference.id!r} with the id of a {reference.kind} from "
                    "this goal's project, then send the report again."
                ),
                field="evidence_refs",
            )
        resolved.append(
            ButlerEvidenceRef(
                kind=reference.kind, id=reference.id, project_id=project_id
            )
        )
    return resolved


async def _machine_incident(
    transaction: StoreTransaction,
    *,
    goal: ChatGoal,
    report: ButlerAgentReport,
    details: GoalAttentionReport,
    evidence_refs: list[ButlerEvidenceRef],
    now: datetime,
) -> tuple[ButlerIncident, str]:
    assert details.machine is not None
    machine = normalize_machine(details.machine)
    key = f"machine:{machine}"
    record_id = incident_id(goal.engagement_id, key)
    previous = await _entity_in_transaction(transaction, ButlerIncident, record_id)
    # The report's prose is retained as an attributed claim. The incident
    # heading is Core-generated so untrusted content cannot pose as a finding.
    heading = f"Agent reports {machine} is down or unreachable."

    def claim_line(label: str, value: str) -> str:
        compact = re.sub(r"\s+", " ", value).strip()
        return f"Agent-reported {label}: {compact}"[:300]

    new_evidence_summary = [
        claim_line("symptom", details.symptom),
        *(claim_line("evidence", value) for value in details.evidence[:6]),
        claim_line("recovery attempt", details.attempted_recovery),
    ]
    report_ref = ButlerEvidenceRef(
        kind="agent_report", id=report.id, project_id=goal.engagement_id
    )
    new_refs = [report_ref, *evidence_refs]
    if previous is None:
        incident = ButlerIncident(
            id=record_id,
            engagement_id=goal.engagement_id,
            incident_key=key,
            source="agent_report",
            verification_state="agent_reported",
            summary=heading,
            impact=details.impact,
            next_action=details.help_requested,
            evidence_refs=[ref.model_dump() for ref in new_refs],
            evidence_summary=new_evidence_summary,
            goal_ids=[goal.id],
            session_ids=[goal.session_id],
            observed_at=now,
        )
        (await transaction.add(incident))
        event_type = "incident.opened"
    else:
        prior_refs = [
            ButlerEvidenceRef.model_validate(value) for value in previous.evidence_refs
        ]
        refs = list(
            {(ref.kind, ref.id): ref for ref in [*prior_refs, *new_refs]}.values()
        )[-20:]
        incident = await transaction.update(
            ButlerIncident,
            previous.id,
            {
                "status": "open" if previous.status == "resolved" else previous.status,
                "resolved_at": None,
                "acknowledged_at": (
                    None if previous.status == "resolved" else previous.acknowledged_at
                ),
                "summary": heading,
                "impact": details.impact,
                "next_action": details.help_requested,
                "evidence_refs": [ref.model_dump() for ref in refs],
                "evidence_summary": list(
                    dict.fromkeys([*previous.evidence_summary, *new_evidence_summary])
                )[-8:],
                "goal_ids": list(dict.fromkeys([*previous.goal_ids, goal.id]))[-100:],
                "session_ids": list(
                    dict.fromkeys([*previous.session_ids, goal.session_id])
                )[-100:],
            },
            expected_revision=previous.revision,
        )
        event_type = (
            "incident.reopened" if previous.status == "resolved" else "incident.updated"
        )
    (
        await _append_project_event(
            transaction,
            engagement_id=goal.engagement_id,
            event_type=event_type,
            payload=ButlerEventPayload(
                project_id=goal.engagement_id,
                goal_id=goal.id,
                session_id=goal.session_id,
                source="core",
                actor_role="core",
                summary=heading,
                metrics={"incident_status": incident.status},
                verification_state="agent_reported",
                evidence_refs=[
                    ButlerEvidenceRef(
                        kind="incident", id=incident.id, project_id=goal.engagement_id
                    ),
                    report_ref,
                ],
                incident_key=key,
            ),
            idempotency_key=f"incident:{incident.id}:report:{report.id}",
            now=now,
        )
    )
    return incident, key


async def ingest_agent_report(
    store: NebulaStore,
    *,
    turn_id: str,
    idempotency_key: str,
    body: GoalProgressReport | GoalAttentionReport,
    source: Literal["provider_tool", "harness_adapter"],
    expected_project_id: str | None = None,
    expected_session_id: str | None = None,
) -> tuple[ButlerAgentReport, ButlerIncident | None]:
    """Bind an agent report to Core's turn, then commit facts and alert together."""

    if not idempotency_key or len(idempotency_key) > 300:
        raise ValueError("a bounded report idempotency key is required")
    report_type: Literal["progress", "attention"] = (
        "progress" if isinstance(body, GoalProgressReport) else "attention"
    )
    report_id = _stable_id("butler-report", f"{turn_id}\0{idempotency_key}")
    details = body.model_dump(mode="json")
    if details.get("plan_index", 0) is None:
        # Reports written before the field existed replay with equal details.
        del details["plan_index"]
    async with store.transaction(immediate=True) as transaction:
        turn = await _entity_in_transaction(transaction, ChatTurn, turn_id)
        if turn is None or turn.goal_id is None:
            raise ConflictError("agent report requires a Core-owned goal turn")
        if (
            expected_project_id is not None
            and turn.engagement_id != expected_project_id
            or expected_session_id is not None
            and turn.session_id != expected_session_id
        ):
            raise ConflictError("agent report turn does not match its Core invocation")
        if (
            source == "provider_tool"
            and turn.backend != ChatBackend.PROVIDER
            or source == "harness_adapter"
            and turn.backend != ChatBackend.HARNESS
        ):
            raise ConflictError("agent report source does not match the turn runtime")
        (
            await transaction.lock_operation_stream(
                project_stream_id(turn.engagement_id), project_id=turn.engagement_id
            )
        )
        existing = await _entity_in_transaction(
            transaction, ButlerAgentReport, report_id
        )
        if existing is not None:
            if (
                existing.turn_id != turn_id
                or existing.idempotency_key != idempotency_key
                or existing.report_type != report_type
                or existing.details != details
                or existing.source != source
            ):
                raise ConflictError("report key was reused with different content")
            incident = (
                (
                    await _entity_in_transaction(
                        transaction,
                        ButlerIncident,
                        incident_id(
                            existing.engagement_id,
                            f"machine:{normalize_machine(body.machine)}",
                        ),
                    )
                )
                if isinstance(body, GoalAttentionReport)
                and body.condition in {"machine_unreachable", "machine_down"}
                and body.machine
                else None
            )
            return existing, incident
        if source == "provider_tool" and (
            not turn.tools_enabled
            or turn.status
            not in {
                ChatTurnStatus.ROUTING,
                ChatTurnStatus.WAITING_CALLBACK,
                ChatTurnStatus.FINALIZING,
            }
        ):
            raise ConflictError("new provider reports require an active tool turn")
        goal = await _entity_in_transaction(transaction, ChatGoal, turn.goal_id)
        session = await _entity_in_transaction(
            transaction, ChatSession, turn.session_id
        )
        watch = await _entity_in_transaction(
            transaction, ButlerGoalWatch, watch_id(turn.goal_id)
        )
        if (
            goal is None
            or session is None
            or watch is None
            or goal.session_id != turn.session_id
            or goal.engagement_id != turn.engagement_id
            or session.engagement_id != turn.engagement_id
            or watch.engagement_id != turn.engagement_id
            or watch.session_id != turn.session_id
        ):
            raise ConflictError(
                "agent report goal, session, or Watch binding is invalid"
            )
        if goal.status not in {ChatGoalStatus.RUNNING, ChatGoalStatus.BLOCKED}:
            raise ConflictError("agent report requires an active goal")
        if report_type == "progress" and goal.status != ChatGoalStatus.RUNNING:
            raise ConflictError("progress reports require a running goal")
        plan_index = body.plan_index if isinstance(body, GoalProgressReport) else None
        if plan_index is not None and plan_index >= len(goal.plan):
            raise ConflictError(
                f"plan_index {plan_index} is outside the goal plan of "
                f"{len(goal.plan)} steps"
            )
        now = utc_now()
        evidence_refs = await _report_evidence(
            transaction,
            project_id=goal.engagement_id,
            references=body.evidence_refs,
        )
        report = ButlerAgentReport(
            id=report_id,
            engagement_id=goal.engagement_id,
            goal_id=goal.id,
            session_id=goal.session_id,
            turn_id=turn.id,
            report_type=report_type,
            source=source,
            actor_role="subagent" if goal.parent_goal_id else "main_agent",
            idempotency_key=idempotency_key,
            details=details,
            evidence_refs=[ref.model_dump() for ref in evidence_refs],
            reported_at=now,
        )
        (await transaction.add(report))
        coverage_changes = {
            "report_capability": "validated",
            "coverage_reason": (
                "Core accepted a schema-checked report from this goal; its claims remain agent-reported."
            ),
        }
        incident = None
        key = None
        if isinstance(body, GoalProgressReport):
            (
                await transaction.update(
                    ButlerGoalWatch,
                    watch.id,
                    {
                        **coverage_changes,
                        "last_progress_at": now,
                    },
                    expected_revision=watch.revision,
                )
            )
            (
                await _resolve_progress_incident(
                    transaction,
                    goal=goal,
                    reason="Core received a schema-checked progress report for this goal.",
                    now=now,
                )
            )
            if plan_index is not None and plan_index != goal.active_plan_index:
                (
                    await transaction.update(
                        ChatGoal,
                        goal.id,
                        {"active_plan_index": plan_index},
                        expected_revision=goal.revision,
                    )
                )
        else:
            (
                await transaction.update(
                    ButlerGoalWatch,
                    watch.id,
                    coverage_changes,
                    expected_revision=watch.revision,
                )
            )
            if body.condition in {"machine_unreachable", "machine_down"}:
                incident, key = await _machine_incident(
                    transaction,
                    goal=goal,
                    report=report,
                    details=body,
                    evidence_refs=evidence_refs,
                    now=now,
                )
        (
            await _append_project_event(
                transaction,
                engagement_id=goal.engagement_id,
                event_type=f"agent.{report_type}_reported",
                payload=ButlerEventPayload(
                    project_id=goal.engagement_id,
                    goal_id=goal.id,
                    session_id=goal.session_id,
                    source="agent",
                    actor_role=report.actor_role,
                    parent_goal_id=goal.parent_goal_id,
                    summary=f"Agent submitted a {report_type} report.",
                    metrics={"report_type": report_type},
                    verification_state="agent_reported",
                    evidence_refs=[
                        ButlerEvidenceRef(
                            kind="agent_report",
                            id=report.id,
                            project_id=goal.engagement_id,
                        ),
                        *evidence_refs,
                    ],
                    incident_key=key,
                ),
                idempotency_key=f"report:{report.id}",
                now=now,
            )
        )
    return report, incident


STORAGE_INCIDENT_EVENT = "storage.incident_reported"


def _storage_incident_key(storage_incident_id: str) -> str:
    return f"storage:{storage_incident_id}"


def _clip(value: str | None, limit: int = 200) -> str | None:
    if value is None:
        return None
    compact = re.sub(r"\s+", " ", value).strip()
    return compact[:limit] or None


async def record_storage_incident(
    transaction: StoreTransaction,
    *,
    engagement_id: str,
    storage_incident_id: str,
    source_name: str,
    event_id: str,
    state: str,
    worsened: bool,
    device_label: str,
    volume_label: str,
    volume_path: str | None,
    free_bytes: int | None,
    total_bytes: int | None,
    now: datetime,
) -> ButlerIncident:
    """Tell Butler a storage source reported a volume opening or worsening.

    The incident heading is Core-generated; device and volume labels and the
    path come from the storage source and travel only as bounded metrics and
    attributed evidence lines, never as the summary.
    """

    key = _storage_incident_key(storage_incident_id)
    record_id = incident_id(engagement_id, key)
    previous = await _entity_in_transaction(transaction, ButlerIncident, record_id)
    source = _clip(source_name, 120) or "storage source"
    heading = f"Storage source {source} reports a volume {state}" + (
        " (worsened)." if worsened else "."
    )
    free_ratio = (
        round(free_bytes / total_bytes, 4)
        if free_bytes is not None and total_bytes
        else None
    )
    evidence = [
        line[:300]
        for line in (
            f"Source-reported device: {_clip(device_label)}",
            f"Source-reported volume: {_clip(volume_label)}"
            + (f" at {_clip(volume_path)}" if volume_path else ""),
            f"State {state}; free {free_bytes} of {total_bytes} bytes"
            if total_bytes is not None
            else f"State {state}; capacity unknown",
        )
    ]
    if previous is None:
        incident = ButlerIncident(
            id=record_id,
            engagement_id=engagement_id,
            incident_key=key,
            source="storage_source",
            verification_state="vendor_reported",
            summary=heading,
            impact="Work on the affected host can fail when the volume fills.",
            next_action=(
                "Check the volume on its host and free space safely, or raise "
                "an operator action if it needs the operator."
            ),
            evidence_summary=evidence,
            observed_at=now,
        )
        (await transaction.add(incident))
        event_type = "incident.opened"
    else:
        incident = await transaction.update(
            ButlerIncident,
            previous.id,
            {
                "status": "open",
                "resolved_at": None,
                "acknowledged_at": None,
                "summary": heading,
                "evidence_summary": list(
                    dict.fromkeys([*previous.evidence_summary, *evidence])
                )[-8:],
            },
            expected_revision=previous.revision,
        )
        event_type = "incident.updated"
    ref = ButlerEvidenceRef(kind="incident", id=incident.id, project_id=engagement_id)
    metrics: dict[str, str | int | float | bool | None] = {
        "storage_incident_id": storage_incident_id,
        "state": state,
        "worsened": worsened,
        "device": _clip(device_label),
        "volume": _clip(volume_label),
        "path": _clip(volume_path),
        "free_bytes": free_bytes,
        "total_bytes": total_bytes,
        "free_ratio": free_ratio,
    }
    for kind in (event_type, STORAGE_INCIDENT_EVENT):
        (
            await _append_project_event(
                transaction,
                engagement_id=engagement_id,
                event_type=kind,
                payload=ButlerEventPayload(
                    project_id=engagement_id,
                    source="core",
                    actor_role="core",
                    summary=heading,
                    metrics=metrics,
                    verification_state="vendor_reported",
                    evidence_refs=[ref],
                    incident_key=key,
                ),
                idempotency_key=f"storage:{storage_incident_id}:{event_id}:{kind}",
                now=now,
            )
        )
    return incident


async def resolve_storage_incident(
    transaction: StoreTransaction,
    *,
    storage_incident_id: str,
    event_id: str,
    now: datetime,
) -> None:
    """Resolve Butler's storage incident when its source reports it healthy.

    A source moved to another project while its volume was bad leaves the
    incident open in each project that heard of it, so all of them settle.
    """

    rows = await transaction.session.scalars(
        select(EntityRow)
        .where(
            EntityRow.kind == ButlerIncident.entity_kind,
            EntityRow.payload["incident_key"].as_string()
            == _storage_incident_key(storage_incident_id),
        )
        .order_by(EntityRow.engagement_id)
    )
    for row in list(rows):
        previous = decode_stored(ButlerIncident, row.payload)
        if previous.status != "resolved":
            await _resolve_storage_incident_in_project(
                transaction,
                previous,
                storage_incident_id=storage_incident_id,
                event_id=event_id,
                now=now,
            )


async def _resolve_storage_incident_in_project(
    transaction: StoreTransaction,
    previous: ButlerIncident,
    *,
    storage_incident_id: str,
    event_id: str,
    now: datetime,
) -> None:
    engagement_id = previous.engagement_id
    (
        await transaction.update(
            ButlerIncident,
            previous.id,
            {"status": "resolved", "resolved_at": now},
            expected_revision=previous.revision,
        )
    )
    (
        await _append_project_event(
            transaction,
            engagement_id=engagement_id,
            event_type="incident.resolved",
            payload=ButlerEventPayload(
                project_id=engagement_id,
                source="core",
                actor_role="core",
                summary="The storage source reports the volume healthy again.",
                metrics={"storage_incident_id": storage_incident_id},
                verification_state="vendor_reported",
                evidence_refs=[
                    ButlerEvidenceRef(
                        kind="incident", id=previous.id, project_id=engagement_id
                    )
                ],
                incident_key=previous.incident_key,
            ),
            idempotency_key=f"storage:{storage_incident_id}:{event_id}:resolved",
            now=now,
        )
    )


async def resolve_unused_incident(
    transaction: StoreTransaction,
    incident: ButlerIncident,
    *,
    source: Literal["harness", "openrouter_credits_api"],
    summary: str,
) -> None:
    """Resolve an incident about a runtime the project's goals no longer use."""

    now = utc_now()
    await transaction.update(
        ButlerIncident,
        incident.id,
        {"status": "resolved", "resolved_at": now},
        expected_revision=incident.revision,
    )
    await _append_project_event(
        transaction,
        engagement_id=incident.engagement_id,
        event_type="incident.resolved",
        payload=ButlerEventPayload(
            project_id=incident.engagement_id,
            source=source,
            actor_role="core",
            summary=summary,
            verification_state="core_observed",
            evidence_refs=[
                ButlerEvidenceRef(
                    kind="incident", id=incident.id, project_id=incident.engagement_id
                )
            ],
            incident_key=incident.incident_key,
        ),
        idempotency_key=f"incident-unused:{incident.id}:{incident.revision}",
        now=now,
    )


async def acknowledge_incident(
    store: NebulaStore,
    *,
    engagement_id: str,
    record_id: str,
    expected_revision: int,
) -> ButlerIncident:
    """Acknowledge one project incident; repeat submissions return the saved state."""

    (await store.get(Engagement, engagement_id))
    async with store.transaction(immediate=True) as transaction:
        (
            await transaction.lock_operation_stream(
                project_stream_id(engagement_id), project_id=engagement_id
            )
        )
        incident = await _entity_in_transaction(transaction, ButlerIncident, record_id)
        if incident is None or incident.engagement_id != engagement_id:
            raise NotFoundError("Butler incident not found in this project")
        if incident.status == "acknowledged":
            return incident
        if incident.status != "open":
            raise ConflictError("only an open incident can be acknowledged")
        if incident.revision != expected_revision:
            raise ConflictError("incident changed; refresh before acknowledging")
        now = utc_now()
        updated = await transaction.update(
            ButlerIncident,
            incident.id,
            {"status": "acknowledged", "acknowledged_at": now},
            expected_revision=incident.revision,
        )
        (
            await _append_project_event(
                transaction,
                engagement_id=engagement_id,
                event_type="incident.acknowledged",
                payload=ButlerEventPayload(
                    project_id=engagement_id,
                    source="core",
                    actor_role="core",
                    summary="Operator acknowledged a Butler incident.",
                    verification_state="core_observed",
                    evidence_refs=[
                        ButlerEvidenceRef(
                            kind="incident", id=incident.id, project_id=engagement_id
                        )
                    ],
                    incident_key=incident.incident_key,
                ),
                idempotency_key=f"incident:{incident.id}:ack:{updated.revision}",
                now=now,
            )
        )
    return updated


class ButlerOversightService:
    """Replay project events and fire one-shot deadlines without a browser tab."""

    def __init__(
        self,
        store: NebulaStore,
        reviewer: ButlerReviewer | None = None,
        memory_service: ButlerMemoryService | None = None,
    ) -> None:
        self.store = store
        self.reviewer = reviewer
        self.memory_service = memory_service
        self.authority_service: ButlerAuthorityService | None = None
        self.recovery_service: ButlerRecoveryService | None = None
        self.improvement_service: Any | None = None
        self.worker_id = f"butler-worker-{uuid4()}"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._issue_tasks: dict[str, asyncio.Task[None]] = {}
        self._review_tasks: dict[str, asyncio.Task[None]] = {}
        self._signals: dict[str, asyncio.Event] = {}
        self.store.on_project_oversight_change(self.notify)

    def notify(self, engagement_id: str) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._wake_on_loop, engagement_id)

    def _wake_on_loop(self, engagement_id: str) -> None:
        signal = self._signals.setdefault(engagement_id, asyncio.Event())
        signal.set()
        if engagement_id not in self._tasks or self._tasks[engagement_id].done():
            self._tasks[engagement_id] = create_diagnostic_task(
                self._run_project(engagement_id),
                feature="butler",
                event_code="butler.project_worker_failed",
                failure_message="Project oversight stopped unexpectedly.",
                name=f"nebula-butler-{engagement_id[:32]}",
            )

    async def startup(self) -> None:
        self._loop = asyncio.get_running_loop()
        await self.reconcile_watches()
        from .butler_attention import reconcile_attention

        await reconcile_attention(self.store)
        async for state in self.store.iter_readable_entities(ButlerProjectState):
            self._wake_on_loop(state.engagement_id)

    async def shutdown(self) -> None:
        self._loop = None
        tasks = (
            list(self._tasks.values())
            + list(self._issue_tasks.values())
            + list(self._review_tasks.values())
        )
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        if self.recovery_service is not None:
            await self.recovery_service.shutdown()
        self._tasks.clear()
        self._issue_tasks.clear()
        self._review_tasks.clear()
        self._signals.clear()

    async def reconcile_watches(self) -> None:
        """Restore missing watches from current goal state without inventing history."""

        async for goal in self.store.iter_readable_entities(
            ChatGoal,
            {"status": ["running", "paused", "blocked"]},
        ):
            if await self.store.find_entity(ButlerGoalWatch, "goal_id", goal.id):
                continue
            async with self.store.transaction() as transaction:
                current = await _entity_in_transaction(transaction, ChatGoal, goal.id)
                if current is None or current.status not in {
                    ChatGoalStatus.RUNNING,
                    ChatGoalStatus.PAUSED,
                    ChatGoalStatus.BLOCKED,
                }:
                    continue
                if await _entity_in_transaction(
                    transaction, ButlerGoalWatch, watch_id(goal.id)
                ):
                    continue
                now = utc_now()
                (
                    await transaction.lock_operation_stream(
                        project_stream_id(goal.engagement_id),
                        project_id=goal.engagement_id,
                    )
                )
                (await transaction.add(_watch_for_goal(current, recovered=True)))
                (
                    await _append_project_event(
                        transaction,
                        engagement_id=current.engagement_id,
                        event_type="goal.watch_recovered",
                        payload=ButlerEventPayload(
                            project_id=current.engagement_id,
                            goal_id=current.id,
                            session_id=current.session_id,
                            source="core_recovery",
                            actor_role=(
                                "subagent" if current.parent_goal_id else "main_agent"
                            ),
                            parent_goal_id=current.parent_goal_id,
                            summary="Watch restored from the current goal state; earlier events may be missing.",
                            metrics={"goal_revision": current.revision},
                            verification_state="core_observed",
                            evidence_refs=[
                                ButlerEvidenceRef(
                                    kind="goal",
                                    id=current.id,
                                    project_id=current.engagement_id,
                                )
                            ],
                        ),
                        idempotency_key=f"goal:{current.id}:watch-recovered",
                        now=now,
                    )
                )

    async def _claim_project(self, engagement_id: str) -> ButlerProjectState | None:
        state_id = project_state_id(engagement_id)
        async with self.store.transaction() as transaction:
            state = await _entity_in_transaction(
                transaction, ButlerProjectState, state_id
            )
            if state is None:
                return None
            now = utc_now()
            if (
                state.lease_owner not in {None, self.worker_id}
                and state.lease_expires_at is not None
                and state.lease_expires_at > now
            ):
                return None
            return await transaction.update(
                ButlerProjectState,
                state.id,
                {
                    "lease_owner": self.worker_id,
                    "lease_expires_at": now + LEASE_DURATION,
                },
                expected_revision=state.revision,
            )

    async def replay_project(self, engagement_id: str) -> bool:
        """Advance a durable cursor; terminal watches close only after their event."""

        try:
            state = await self._claim_project(engagement_id)
        except ConflictError:
            # diagnostic-expected: another worker owns the project lease.
            return False
        if state is None:
            return False
        while True:
            page = await self.store.replay_operation_events(
                project_stream_id(engagement_id),
                after_sequence=state.last_event_sequence,
                limit=100,
            )
            if not page:
                return True
            async with self.store.transaction() as transaction:
                current = await _entity_in_transaction(
                    transaction, ButlerProjectState, project_state_id(engagement_id)
                )
                now = utc_now()
                if (
                    current is None
                    or current.lease_owner != self.worker_id
                    or current.lease_expires_at is None
                    or current.lease_expires_at <= now
                ):
                    return False
                # Renew by CAS before applying the page. A stale worker cannot
                # commit a cursor or watch change after another Core takes over.
                state = await transaction.update(
                    ButlerProjectState,
                    current.id,
                    {"lease_expires_at": now + LEASE_DURATION},
                    expected_revision=current.revision,
                )
                for event in page:
                    if (
                        event.engagement_id != engagement_id
                        or event.operation_kind != PROJECT_STREAM_KIND
                    ):
                        raise ValueError("project stream contains a foreign event")
                    payload = ButlerEventPayload.model_validate(event.payload)
                    if payload.project_id != engagement_id:
                        raise ValueError("project event payload has a foreign project")
                    if (
                        event.event_type in {"goal.completed", "goal.cancelled"}
                        and payload.goal_id
                    ):
                        watch = await _entity_in_transaction(
                            transaction, ButlerGoalWatch, watch_id(payload.goal_id)
                        )
                        if (
                            watch is not None
                            and watch.closed_at is None
                            and watch.status
                            in {
                                ChatGoalStatus.COMPLETED,
                                ChatGoalStatus.CANCELLED,
                            }
                        ):
                            (
                                await transaction.update(
                                    ButlerGoalWatch,
                                    watch.id,
                                    {"closed_at": utc_now()},
                                    expected_revision=watch.revision,
                                )
                            )
                state = await transaction.update(
                    ButlerProjectState,
                    state.id,
                    {
                        "last_event_sequence": page[-1].sequence,
                        "lease_expires_at": utc_now() + LEASE_DURATION,
                    },
                    expected_revision=state.revision,
                )

    async def _settle_unused_resources(self, engagement_id: str) -> None:
        from .butler_harness_resources import settle_unused_harness_incidents
        from .butler_resources import settle_unused_credit_incidents

        try:
            await settle_unused_harness_incidents(self.store, engagement_id)
            await settle_unused_credit_incidents(self.store, engagement_id)
        except Exception as exc:
            record_caught_exception(
                "butler",
                "butler.resource_settle_failed",
                "Unused harness and credit incidents will be settled on the next project check.",
                exc,
                stage="resource-settle",
            )

    async def _run_improvements(self, engagement_id: str) -> None:
        if self.improvement_service is None:
            return
        try:
            await self.improvement_service.process_project(engagement_id)
        except Exception as exc:
            record_caught_exception(
                "butler",
                "butler.issue_review_failed",
                "Butler issue review is held until the next project check.",
                exc,
                stage="issue-review",
            )

    async def _run_review(self, engagement_id: str) -> None:
        from .butler_review import review_pending

        try:
            decision = await review_pending(
                self.store,
                engagement_id,
                self.worker_id,
                self.reviewer,
                self.memory_service,
            )
        except Exception as exc:
            record_caught_exception(
                "butler",
                "butler.semantic_review_failed",
                "Butler semantic review will retry on the next project check.",
                exc,
                stage="semantic-review",
            )
            return
        if decision is not None:
            # More events may be waiting, and authority acts on the new
            # decision: run the next project pass now rather than at recheck.
            self._signals.setdefault(engagement_id, asyncio.Event()).set()

    def _schedule_review(self, engagement_id: str) -> None:
        task = self._review_tasks.get(engagement_id)
        if task is not None and not task.done():
            return
        self._review_tasks[engagement_id] = create_diagnostic_task(
            self._run_review(engagement_id),
            feature="butler",
            event_code="butler.review_worker_failed",
            failure_message="Butler semantic review stopped unexpectedly.",
            name=f"nebula-butler-review-{engagement_id[:32]}",
        )

    def _schedule_improvements(self, engagement_id: str) -> None:
        if self.improvement_service is None:
            return
        task = self._issue_tasks.get(engagement_id)
        if task is not None and not task.done():
            return
        self._issue_tasks[engagement_id] = create_diagnostic_task(
            self._run_improvements(engagement_id),
            feature="butler",
            event_code="butler.issue_worker_failed",
            failure_message="Project issue review stopped unexpectedly.",
            name=f"nebula-butler-issues-{engagement_id[:32]}",
        )

    async def _run_project(self, engagement_id: str) -> None:
        signal = self._signals[engagement_id]
        while True:
            signal.clear()
            try:
                owned = await self.replay_project(engagement_id)
                # A held project's work is stopped on purpose: Butler neither
                # reviews nor acts on it, so nothing it does is lost or failed.
                if owned and await is_held(self.store, engagement_id):
                    owned = False
                if owned:
                    await self._settle_unused_resources(engagement_id)
                    # The semantic review waits on a model, so it runs beside
                    # this loop: authority, recovery and memory work never wait
                    # for it, and each pass here renews the lease it writes under.
                    self._schedule_review(engagement_id)
                    if self.authority_service is not None:
                        try:
                            await self.authority_service.process_project(
                                engagement_id, self.worker_id
                            )
                        except Exception as exc:
                            record_caught_exception(
                                "butler",
                                "butler.authority_failed",
                                "Butler authority will retry without stopping project oversight.",
                                exc,
                                stage="authority",
                            )
                    if self.recovery_service is not None:
                        try:
                            await self.recovery_service.process_project(
                                engagement_id, self.worker_id
                            )
                        except Exception as exc:
                            record_caught_exception(
                                "butler",
                                "butler.recovery_failed",
                                "Butler recovery will retry without stopping project oversight.",
                                exc,
                                stage="recovery",
                            )
                    if self.memory_service is not None:
                        try:
                            for _ in range(5):
                                consumed = await self.memory_service.capture_pivotal_project_events(
                                    self.store,
                                    engagement_id,
                                    limit=100,
                                )
                                if consumed < 100:
                                    break
                        except Exception as exc:
                            record_caught_exception(
                                "butler",
                                "butler.memory_capture_failed",
                                "Butler memory will retry without stopping project oversight.",
                                exc,
                                stage="memory_capture",
                            )
                    self._schedule_improvements(engagement_id)
                wait_seconds = PROJECT_RECHECK_SECONDS
            except Exception as exc:
                record_caught_exception(
                    "butler",
                    "butler.project_replay_failed",
                    "Project oversight will retry after a bounded delay.",
                    exc,
                    stage="oversight",
                )
                wait_seconds = PROJECT_RECHECK_SECONDS
            try:
                await asyncio.wait_for(signal.wait(), timeout=wait_seconds)
            except TimeoutError:
                # diagnostic-expected: the deadline elapsed; the next loop checks due work.
                pass


def butler_router(service: ButlerOversightService) -> APIRouter:
    router = APIRouter(tags=["butler"])

    @router.get("/engagements/{engagement_id}/butler/overview")
    async def overview(
        engagement_id: str,
        watch_offset: int = 0,
        incident_offset: int = 0,
        resource_offset: int = 0,
        decision_offset: int = 0,
        action_offset: int = 0,
        recovery_offset: int = 0,
    ) -> dict:
        (await service.store.get(Engagement, engagement_id))
        if any(
            offset < 0
            for offset in (
                watch_offset,
                incident_offset,
                resource_offset,
                decision_offset,
                action_offset,
                recovery_offset,
            )
        ):
            raise HTTPException(422, "overview offsets must be nonnegative")
        watch_filter = {"closed_at": None}
        watch_count = await service.store.count_entities(
            ButlerGoalWatch, watch_filter, engagement_id=engagement_id
        )
        watches = await service.store.find_entities(
            ButlerGoalWatch,
            watch_filter,
            engagement_id=engagement_id,
            offset=watch_offset,
            limit=OVERVIEW_PAGE_SIZE,
            newest_first=True,
        )
        watched_goals = []
        for watch in watches:
            if watch.closed_at is not None:
                continue
            try:
                goal = await service.store.get(ChatGoal, watch.goal_id)
            except NotFoundError:
                # diagnostic-expected: a deleted goal cannot appear in the overview.
                continue
            if goal.engagement_id != engagement_id:
                raise ConflictError("watch points outside its project")
            watched_goals.append(
                {
                    "goal_id": goal.id,
                    "session_id": goal.session_id,
                    "parent_goal_id": goal.parent_goal_id,
                    "actor_role": "subagent" if goal.parent_goal_id else "main_agent",
                    "objective": goal.objective[:300],
                    "status": goal.status.value,
                    "coverage": {
                        "report_capability": watch.report_capability,
                        "reason": watch.coverage_reason,
                    },
                }
            )
        incident_counts = {
            status: (
                await service.store.count_entities(
                    ButlerIncident, {"status": status}, engagement_id=engagement_id
                )
            )
            for status in ("open", "acknowledged", "resolved")
        }
        incident_total = incident_counts["open"] + incident_counts["acknowledged"]
        incidents = []
        if incident_offset < incident_counts["open"]:
            incidents = await service.store.find_entities(
                ButlerIncident,
                {"status": "open"},
                engagement_id=engagement_id,
                offset=incident_offset,
                limit=OVERVIEW_PAGE_SIZE,
                newest_first=True,
            )
        remaining = OVERVIEW_PAGE_SIZE - len(incidents)
        if remaining > 0 and incident_offset + len(incidents) < incident_total:
            acknowledged_offset = max(0, incident_offset - incident_counts["open"])
            incidents.extend(
                (
                    await service.store.find_entities(
                        ButlerIncident,
                        {"status": "acknowledged"},
                        engagement_id=engagement_id,
                        offset=acknowledged_offset,
                        limit=remaining,
                        newest_first=True,
                    )
                )
            )
        account_count = await service.store.count_entities(
            ButlerAccountCredit, engagement_id=engagement_id
        )
        quota_count = await service.store.count_entities(
            ButlerHarnessQuota, engagement_id=engagement_id
        )
        resource_count = account_count + quota_count
        account_states = (
            (
                await service.store.find_entities(
                    ButlerAccountCredit,
                    {},
                    engagement_id=engagement_id,
                    offset=resource_offset,
                    limit=OVERVIEW_PAGE_SIZE,
                    newest_first=True,
                )
            )
            if resource_offset < account_count
            else []
        )
        remaining_resources = OVERVIEW_PAGE_SIZE - len(account_states)
        quota_states = (
            (
                await service.store.find_entities(
                    ButlerHarnessQuota,
                    {},
                    engagement_id=engagement_id,
                    offset=max(0, resource_offset - account_count),
                    limit=remaining_resources,
                    newest_first=True,
                )
            )
            if remaining_resources > 0
            and resource_offset + len(account_states) < resource_count
            else []
        )
        resources = []
        for resource in account_states:
            profile = None
            for provider_id in resource.provider_ids:
                try:
                    candidate = await service.store.get(ProviderProfile, provider_id)
                except NotFoundError:
                    # diagnostic-expected: removed profiles are omitted from resource labels.
                    continue
                if (
                    candidate.enabled
                    and candidate.provider_type == "openrouter"
                    and candidate.openrouter_management_secret_ref
                    and hashlib.sha256(
                        candidate.openrouter_management_secret_ref.encode("utf-8")
                    ).hexdigest()
                    == resource.account_key
                ):
                    profile = candidate
                    break
            resources.append(
                {
                    "kind": "openrouter_account",
                    "provider_id": profile.id if profile else resource.provider_id,
                    "provider_name": profile.name if profile else "OpenRouter account",
                    "status": "observed" if profile else "unavailable",
                    "remaining_usd": resource.remaining_usd if profile else None,
                    "observed_at": resource.observed_at if profile else None,
                    "threshold_state": resource.threshold_state
                    if profile
                    else "unknown",
                }
            )
        for quota in quota_states:
            try:
                harness_profile = await service.store.get(
                    HarnessProfile, quota.harness_profile_id
                )
                available = routable(harness_profile)
            except NotFoundError:
                # diagnostic-expected: a removed harness is shown as unavailable.
                harness_profile = None
                available = False
            resources.append(
                {
                    "kind": "harness_quota",
                    "harness_profile_id": quota.harness_profile_id,
                    "harness_name": harness_profile.name
                    if harness_profile
                    else "Harness quota",
                    "status": "observed" if available else "unavailable",
                    "remaining_percent": quota.remaining_percent if available else None,
                    "observed_at": quota.observed_at if available else None,
                    "threshold_state": quota.threshold_state
                    if available
                    else "unknown",
                    "window_id": quota.window_id,
                    "window_label": quota.window_label,
                    "resets_at": quota.resets_at if available else None,
                    "source": quota.source,
                }
            )
        state = await service.store.find_entity(
            ButlerProjectState, "engagement_id", engagement_id
        )
        decision_count = await service.store.count_entities(
            ButlerDecision, engagement_id=engagement_id
        )
        decisions = await service.store.find_entities(
            ButlerDecision,
            {},
            engagement_id=engagement_id,
            offset=decision_offset,
            limit=OVERVIEW_PAGE_SIZE,
            newest_first=True,
        )
        action_count = await service.store.count_entities(
            ButlerAction, engagement_id=engagement_id
        )
        actions = await service.store.find_entities(
            ButlerAction,
            {},
            engagement_id=engagement_id,
            offset=action_offset,
            limit=OVERVIEW_PAGE_SIZE,
            newest_first=True,
        )
        recovery_count = await service.store.count_entities(
            ButlerRecoveryCase, engagement_id=engagement_id
        )
        recovery_cases = await service.store.find_entities(
            ButlerRecoveryCase,
            {},
            engagement_id=engagement_id,
            offset=recovery_offset,
            limit=OVERVIEW_PAGE_SIZE,
            newest_first=True,
        )
        recovery_attention = await service.store.count_entities(
            ButlerRecoveryCase,
            {"status": ["needs_attention", "uncertain"]},
            engagement_id=engagement_id,
        )
        recovery_active = await service.store.count_entities(
            ButlerRecoveryCase,
            {"status": ["observed", "investigating", "verifying"]},
            engagement_id=engagement_id,
        )
        from .butler_authority import authority_view

        policy = await service.store.find_entity(
            ButlerAuthorityPolicy, "engagement_id", engagement_id
        )
        authority = authority_view(engagement_id, policy)
        return {
            "project_id": engagement_id,
            "authority": authority["authority"],
            "authority_revision": authority["revision"],
            "global_instructions": (
                (await service.recovery_service.global_status(engagement_id))
                if service.recovery_service is not None
                else {"status": "unavailable", "path": None}
            ),
            "delegate_actions": authority["delegate_actions"],
            "effective_actions": authority["effective_actions"],
            "watched_goals": watched_goals,
            "incidents": [item.model_dump(mode="json") for item in incidents],
            "resources": resources,
            "decisions": [item.model_dump(mode="json") for item in decisions],
            "actions": [item.model_dump(mode="json") for item in actions],
            "recovery_cases": [
                {
                    **item.model_dump(mode="json"),
                    "recovery_goals": [
                        {
                            "id": recovery_goal.id,
                            "project_id": recovery_goal.engagement_id,
                            "session_id": recovery_goal.session_id,
                            "source_goal_id": recovery_goal.metadata.get(
                                "butler_recovery_source_goal_id"
                            ),
                            "objective": recovery_goal.objective,
                            "status": recovery_goal.status.value,
                            "current_step": recovery_goal.current_step,
                            "updated_at": recovery_goal.updated_at.isoformat(),
                            "report": (
                                recovery_goal.completion_summary
                                or recovery_goal.blocked_reason
                                or next(
                                    (
                                        message.content
                                        for message in (
                                            await service.store.list_session_entities(
                                                ChatMessage,
                                                recovery_goal.session_id,
                                                newest_first=True,
                                                limit=10,
                                            )
                                        )
                                        if message.role == ChatRole.ASSISTANT
                                        and not message.metadata.get("retracted_at")
                                        and message.content.strip()
                                    ),
                                    "",
                                )
                            )[:1000],
                        }
                        for goal_id in item.recovery_goal_ids
                        if (
                            recovery_goal := (
                                await service.store.find_entity(ChatGoal, "id", goal_id)
                            )
                        )
                        is not None
                    ],
                }
                for item in recovery_cases
            ],
            "last_event_sequence": state.last_event_sequence if state else 0,
            "summary": {
                "watched_goals": watch_count,
                "open_incidents": incident_counts["open"],
                "acknowledged_incidents": incident_counts["acknowledged"],
                "resolved_incidents": incident_counts["resolved"],
                "account_resources": account_count,
                "harness_quota_resources": quota_count,
                "decisions": decision_count,
                "actions": action_count,
                "recovery_cases": recovery_count,
                "recovery_attention": recovery_attention,
                "recovery_active": recovery_active,
            },
            "next_watch_offset": (
                watch_offset + len(watches)
                if watch_offset + len(watches) < watch_count
                else None
            ),
            "next_incident_offset": (
                incident_offset + len(incidents)
                if incident_offset + len(incidents) < incident_total
                else None
            ),
            "next_resource_offset": (
                resource_offset + len(resources)
                if resource_offset + len(resources) < resource_count
                else None
            ),
            "next_decision_offset": (
                decision_offset + len(decisions)
                if decision_offset + len(decisions) < decision_count
                else None
            ),
            "next_action_offset": (
                action_offset + len(actions)
                if action_offset + len(actions) < action_count
                else None
            ),
            "next_recovery_offset": (
                recovery_offset + len(recovery_cases)
                if recovery_offset + len(recovery_cases) < recovery_count
                else None
            ),
            "capabilities": {
                "authority_levels": ["watch", "steer", "delegate", "act"],
                "supported_actions": authority["supported_actions"],
                "incidents": True,
                "decisions": True,
                "actions": True,
                "recovery": service.recovery_service is not None,
                "agent_reports": True,
                "machine_alerts": True,
                "resource_alerts": True,
                "live_events": False,
            },
            "coverage_gaps": [
                "Agent reporting requires a goal turn with verified provider tools; harness report adapters are not connected yet.",
                "OpenRouter account checks require a separate management key and run after provider setup or use and manual refresh; external spending is not polled periodically.",
                "Harness quota alerts require reported Codex, Claude or Grok account windows or numeric Claude in-turn notices; missing percentages remain unavailable.",
                "Semantic review uses a project goal's provider when background evidence sharing is permitted; unsupported runtimes and model failures produce explicit unavailable decisions. Steer and Delegate use only explicitly advertised bounded actions.",
                "Live event push is not connected yet.",
            ],
        }

    @router.post(
        "/engagements/{engagement_id}/butler/incidents/{record_id}/acknowledge"
    )
    async def acknowledge(
        engagement_id: str, record_id: str, body: IncidentAcknowledgeRequest
    ) -> ButlerIncident:
        return await acknowledge_incident(
            service.store,
            engagement_id=engagement_id,
            record_id=record_id,
            expected_revision=body.expected_revision,
        )

    @router.get("/engagements/{engagement_id}/butler/events")
    async def events(
        engagement_id: str, after_sequence: int = 0, limit: int = 100
    ) -> dict:
        (await service.store.get(Engagement, engagement_id))
        if after_sequence < 0 or not 1 <= limit <= 100:
            raise HTTPException(422, "invalid Butler event page")
        page = await service.store.replay_operation_events(
            project_stream_id(engagement_id),
            after_sequence=after_sequence,
            limit=limit,
        )
        for event in page:
            if (
                event.engagement_id != engagement_id
                or event.operation_kind != PROJECT_STREAM_KIND
            ):
                raise ConflictError("project stream contains a foreign event")
            payload = ButlerEventPayload.model_validate(event.payload)
            if payload.project_id != engagement_id:
                raise ConflictError("project event payload has a foreign project")
        return {
            "project_id": engagement_id,
            "events": [
                {
                    "id": event.id,
                    "sequence": event.sequence,
                    "type": event.event_type,
                    "occurred_at": event.occurred_at,
                    "payload": event.payload,
                }
                for event in page
            ],
            "next_sequence": page[-1].sequence if page else after_sequence,
        }

    return router
