"""Persisted project authority and bounded Butler action dispatch.

Only Core's reviewed decisions can reach this service. Standing authority can
permit bounded project actions, but never direct child messaging or arbitrary
model text. Action bodies are fixed Core templates and go through phase-1 controls.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from fastapi import APIRouter, HTTPException
from pydantic import Field, model_validator

from .stored_entities import decode_stored
from .diagnostics import record_caught_exception
from .butler_oversight import (
    ButlerEventPayload,
    ButlerEvidenceRef,
    _append_project_event,
    project_state_id,
    project_stream_id,
)
from .domain import (
    ButlerAction,
    ButlerAgentReport,
    ButlerAuthorityPolicy,
    ButlerDecision,
    ButlerProjectState,
    ChatGoal,
    ChatPlanDirective,
    ChatGoalStatus,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Entity,
    Engagement,
    EngagementStatus,
    NebulaModel,
    OperationEvent,
    ToolCall,
    ToolCallStatus,
    utc_now,
)
from .storage import ConflictError, NebulaStore, NotFoundError

from .butler_precedent import read_precedents

if TYPE_CHECKING:
    from .butler_memory import ButlerMemoryService
    from .control_assistant_work import ControlAssistantWork


Authority = Literal["watch", "steer", "delegate", "act"]
DelegateAction = Literal["pause_urgent_machine_blocker", "force_one_task_plan"]
SUPPORTED_ACTIONS = (
    "request_parent_plan_reassessment",
    "pause_urgent_machine_blocker",
    "force_one_task_plan",
    "investigate_and_repair",
)


class UnusableDecision(ConflictError):
    """A saved decision or its event can never authorize an action.

    Both are written once, so a mismatch between them is permanent, unlike a
    revision conflict or a closing worker.
    """


def policy_id(project_id: str) -> str:
    return "butler-authority:" + hashlib.sha256(project_id.encode()).hexdigest()


def action_id(decision_id: str, kind: str) -> str:
    return (
        "butler-action:" + hashlib.sha256(f"{decision_id}\0{kind}".encode()).hexdigest()
    )


def plan_directive_id(action_key: str) -> str:
    return "butler-plan-directive:" + action_key.removeprefix("butler-action:")


class AuthorityWrite(NebulaModel):
    authority: Authority
    delegate_actions: list[DelegateAction] = Field(default_factory=list, max_length=2)
    expected_revision: int = Field(ge=0)

    @model_validator(mode="after")
    def grant_requires_delegate(self) -> "AuthorityWrite":
        if self.authority not in {"delegate", "act"} and self.delegate_actions:
            raise ValueError("delegated actions require Delegate or Act authority")
        if len(self.delegate_actions) != len(set(self.delegate_actions)):
            raise ValueError("delegated actions must be unique")
        return self


def _effective_actions(policy: ButlerAuthorityPolicy | None) -> list[str]:
    if policy is None or policy.authority == "watch":
        return []
    actions = ["request_parent_plan_reassessment"]
    if policy.authority in {"delegate", "act"}:
        actions.extend(policy.delegate_actions)
    if policy.authority == "act":
        actions.append("investigate_and_repair")
    return actions


def authority_view(project_id: str, policy: ButlerAuthorityPolicy | None) -> dict:
    return {
        "project_id": project_id,
        "authority": policy.authority if policy else "watch",
        "delegate_actions": list(policy.delegate_actions) if policy else [],
        "revision": policy.revision if policy else 0,
        "supported_actions": list(SUPPORTED_ACTIONS),
        "effective_actions": _effective_actions(policy),
    }


EntityT = TypeVar("EntityT", bound=Entity)


async def _entity(
    transaction: Any, model: type[EntityT], entity_id: str
) -> EntityT | None:
    from .database import EntityRow

    row = await transaction.session.get(EntityRow, entity_id)
    if row is None:
        return None
    if row.kind != model.entity_kind:
        raise ConflictError("Butler action entity kind changed")
    return decode_stored(model, row.payload)


class ButlerAuthorityService:
    """One project lease owns action planning; durable rows survive restart."""

    def __init__(
        self,
        store: NebulaStore,
        work: ControlAssistantWork,
        *,
        memory_service: ButlerMemoryService | None = None,
    ) -> None:
        self.store = store
        self.work = work
        self.memory_service = memory_service
        # Actions whose dispatch this process has started but not yet settled.
        self._dispatching: set[str] = set()

    async def get(self, project_id: str) -> dict:
        (await self.store.get(Engagement, project_id))
        return authority_view(
            project_id,
            (
                await self.store.find_entity(
                    ButlerAuthorityPolicy, "engagement_id", project_id
                )
            ),
        )

    async def _repeat_still_current(
        self, project_id: str, goal: ChatGoal, event_payload: ButlerEventPayload
    ) -> bool:
        refs = [ref for ref in event_payload.evidence_refs if ref.kind == "tool_call"]
        if len(refs) != 3 or any(ref.project_id != project_id for ref in refs):
            return False
        try:
            last = await self.store.get(ToolCall, refs[-1].id)
        except NotFoundError:
            # diagnostic-expected: missing cited evidence invalidates this pending action.
            return False
        if (
            last.engagement_id != project_id
            or last.chat_session_id != goal.session_id
            or last.status != ToolCallStatus.FAILED
        ):
            return False
        # The event is durable historical evidence. A later different, active,
        # or successful tool call means the exact repeat is no longer current.
        for call in await self.store.list_session_entities(
            ToolCall, goal.session_id, newest_first=True, limit=50
        ):
            if call.id == last.id:
                return True
            if (
                call.engagement_id != project_id
                or call.status != ToolCallStatus.FAILED
                or call.tool_name != last.tool_name
                or call.arguments != last.arguments
                or call.risk_class != last.risk_class
                or (
                    isinstance(call.result, dict)
                    and call.result.get("side_effects") == "unknown"
                )
                or not call.chat_turn_id
            ):
                return False
            try:
                turn = await self.store.get(ChatTurn, call.chat_turn_id)
            except NotFoundError:
                # diagnostic-expected: a missing cited turn cancels the stale request.
                return False
            if (
                turn.engagement_id != project_id
                or turn.goal_id != goal.id
                or turn.status != ChatTurnStatus.COMPLETE
            ):
                return False
        return False

    async def write(self, project_id: str, request: AuthorityWrite) -> dict:
        project = await self.store.get(Engagement, project_id)
        if project.status == EngagementStatus.ARCHIVED:
            raise ConflictError("Restore the project before changing Butler authority")
        async with self.store.transaction(immediate=True) as transaction:
            previous = await _entity(
                transaction, ButlerAuthorityPolicy, policy_id(project_id)
            )
            actual_revision = previous.revision if previous else 0
            if request.expected_revision != actual_revision:
                raise ConflictError("Butler authority changed; reload before saving")
            if previous is None:
                saved = ButlerAuthorityPolicy(
                    id=policy_id(project_id),
                    engagement_id=project_id,
                    authority=request.authority,
                    delegate_actions=request.delegate_actions,
                )
                (await transaction.add(saved))
            else:
                saved = await transaction.update(
                    ButlerAuthorityPolicy,
                    previous.id,
                    {
                        "authority": request.authority,
                        "delegate_actions": request.delegate_actions,
                    },
                    expected_revision=previous.revision,
                )
            (
                await _append_project_event(
                    transaction,
                    engagement_id=project_id,
                    event_type="butler.authority_changed",
                    payload=ButlerEventPayload(
                        project_id=project_id,
                        source="core",
                        actor_role="core",
                        summary=f"Operator set Butler authority to {saved.authority}.",
                        metrics={
                            "authority": saved.authority,
                            "revision": saved.revision,
                            "delegate_pause_granted": (
                                "pause_urgent_machine_blocker" in saved.delegate_actions
                            ),
                        },
                        verification_state="core_observed",
                    ),
                    idempotency_key=f"authority:{saved.id}:revision:{saved.revision}",
                    now=utc_now(),
                )
            )
        return authority_view(project_id, saved)

    async def _can_act_in_project(self, project_id: str) -> bool:
        project = await self.store.get(Engagement, project_id)
        return project.status != EngagementStatus.ARCHIVED and project.work_enabled

    async def _source_event(
        self, project_id: str, decision: ButlerDecision
    ) -> OperationEvent:
        events = await self.store.replay_operation_events(
            project_stream_id(project_id),
            after_sequence=decision.source_sequence - 1,
            through_sequence=decision.source_sequence,
            limit=1,
        )
        if len(events) != 1 or events[0].id != decision.source_event_id:
            raise UnusableDecision("Butler decision source event is unavailable")
        event = events[0]
        if (
            event.engagement_id != project_id
            or event.event_type != decision.source_event_type
        ):
            raise UnusableDecision(
                "Butler decision source event does not match its project"
            )
        payload = ButlerEventPayload.model_validate(event.payload)
        if (
            payload.project_id != project_id
            or payload.goal_id != decision.goal_id
            or payload.session_id != decision.session_id
            or payload.actor_role != decision.actor_role
            or payload.verification_state != decision.source_verification_state
        ):
            raise UnusableDecision("Butler decision source does not match its goal")
        return event

    async def _proposal(
        self,
        project_id: str,
        decision: ButlerDecision,
        policy: ButlerAuthorityPolicy | None,
    ) -> ButlerAction | None:
        if decision.engagement_id != project_id or decision.status != "reviewed":
            return None
        if not (await self._can_act_in_project(project_id)):
            return None
        if not _effective_actions(policy):
            return None
        event = await self._source_event(project_id, decision)
        # A standing grant applies to subsequent observations only. Replaying
        # old Watch decisions after an upgrade or changing authority cannot
        # authorize a previously observed event retroactively.
        if policy is None or event.occurred_at < policy.updated_at:
            return None
        payload = ButlerEventPayload.model_validate(event.payload)
        goal = await self.store.get(ChatGoal, decision.goal_id)
        session = await self.store.get(ChatSession, decision.session_id)
        if (
            goal.engagement_id != project_id
            or session.engagement_id != project_id
            or goal.session_id != session.id
            or goal.status != ChatGoalStatus.RUNNING
        ):
            return None
        kind: (
            Literal[
                "request_parent_status",
                "request_parent_plan_reassessment",
                "pause_urgent_machine_blocker",
                "force_one_task_plan",
            ]
            | None
        ) = None
        report_id: str | None = None
        if (
            event.event_type == "goal.plan_changed"
            and decision.choice == "steer"
            and payload.verification_state == "core_observed"
            and payload.metrics.get("plan_changed") is True
            and payload.metrics.get("goal_revision") == goal.revision
            and len(decision.why_now.strip()) >= 20
            and any(
                ref.get("kind") == "goal"
                and ref.get("id") == goal.id
                and ref.get("project_id") == project_id
                for ref in decision.evidence_refs
            )
        ):
            kind = (
                "force_one_task_plan"
                if policy is not None
                and policy.authority in {"delegate", "act"}
                and "force_one_task_plan" in policy.delegate_actions
                else "request_parent_plan_reassessment"
            )
        elif (
            event.event_type == "goal.read_only_tool_failures_repeated"
            and decision.choice == "steer"
            and payload.verification_state == "core_observed"
            and payload.metrics.get("attempts") == 3
            and payload.metrics.get("goal_revision") == goal.revision
            and len(decision.why_now.strip()) >= 20
            and any(
                ref.get("kind") == "tool_call"
                and ref.get("project_id") == project_id
                and any(
                    source.kind == "tool_call" and source.id == ref.get("id")
                    for source in payload.evidence_refs
                )
                for ref in decision.evidence_refs
            )
            and (await self._repeat_still_current(project_id, goal, payload))
        ):
            kind = "request_parent_plan_reassessment"
        elif (
            event.event_type == "agent.attention_reported"
            and decision.choice == "steer"
            and payload.verification_state == "agent_reported"
            and decision.actor_role == "main_agent"
            and policy is not None
            and policy.authority in {"delegate", "act"}
            and "pause_urgent_machine_blocker" in policy.delegate_actions
        ):
            refs = [ref for ref in payload.evidence_refs if ref.kind == "agent_report"]
            if len(refs) != 1:
                return None
            report = await self.store.get(ButlerAgentReport, refs[0].id)
            if (
                report.engagement_id != project_id
                or report.goal_id != goal.id
                or report.session_id != session.id
                or report.report_type != "attention"
                or report.details.get("condition")
                not in {"machine_down", "machine_unreachable"}
                or report.details.get("urgency") != "urgent"
            ):
                return None
            kind = "pause_urgent_machine_blocker"
            report_id = report.id
        if kind is None:
            return None
        return ButlerAction(
            id=action_id(decision.id, kind),
            engagement_id=project_id,
            decision_id=decision.id,
            source_event_id=event.id,
            goal_id=goal.id,
            source_session_id=session.id,
            action_type=kind,
            status="planned",
            idempotency_key=action_id(decision.id, kind),
            report_id=report_id,
            verification_state=payload.verification_state,
            summary=(
                "Ask the parent main agent for a progress checkpoint."
                if kind == "request_parent_status"
                else (
                    "Ask the parent main agent to reassess the repeated read-only tool failure."
                    if event.event_type == "goal.read_only_tool_failures_repeated"
                    else "Ask the parent main agent to reassess the changed goal plan."
                    if kind == "request_parent_plan_reassessment"
                    else "Ask the changed goal to share one task plan."
                    if kind == "force_one_task_plan"
                    else "Pause the main goal after an urgent agent-reported machine blocker."
                )
            ),
        )

    async def _event_decision(
        self, project_id: str, event: OperationEvent
    ) -> ButlerDecision:
        payload = ButlerEventPayload.model_validate(event.payload)
        refs = [ref for ref in payload.evidence_refs if ref.kind == "decision"]
        if (
            event.engagement_id != project_id
            or payload.project_id != project_id
            or len(refs) != 1
        ):
            raise UnusableDecision("invalid Butler decision event")
        decision = await self.store.get(ButlerDecision, refs[0].id)
        if decision.engagement_id != project_id:
            raise UnusableDecision("Butler decision belongs to another project")
        return decision

    async def plan_next(self, project_id: str, worker_id: str) -> bool:
        state = await self.store.find_entity(
            ButlerProjectState, "engagement_id", project_id
        )
        if (
            state is None
            or state.lease_owner != worker_id
            or not state.lease_expires_at
            or state.lease_expires_at <= utc_now()
        ):
            return False
        events = await self.store.replay_operation_events(
            project_stream_id(project_id),
            after_sequence=state.last_action_event_sequence,
            event_types=["butler.decision_recorded"],
            limit=1,
        )
        if not events:
            return False
        event = events[0]
        policy = await self.store.find_entity(
            ButlerAuthorityPolicy, "engagement_id", project_id
        )
        try:
            decision = await self._event_decision(project_id, event)
            proposal = await self._proposal(project_id, decision, policy)
        except (NotFoundError, UnusableDecision) as exc:
            # Its goal, chat or decision was deleted, or it never matched. No
            # later pass can use it, so the cursor moves past it.
            record_caught_exception(
                "butler",
                "butler.authority.decision_skipped",
                "A Butler decision can no longer be acted on and was skipped.",
                exc,
                stage="authority",
                metadata={"event_id": event.id},
            )
            proposal = None
        async with self.store.transaction(immediate=True) as transaction:
            current = await _entity(
                transaction, ButlerProjectState, project_state_id(project_id)
            )
            if (
                current is None
                or current.lease_owner != worker_id
                or not current.lease_expires_at
                or current.lease_expires_at <= utc_now()
                or current.last_action_event_sequence >= event.sequence
            ):
                return False
            current_policy = await _entity(
                transaction, ButlerAuthorityPolicy, policy_id(project_id)
            )
            if proposal is not None and (
                current_policy is None
                or policy is None
                or current_policy.revision != policy.revision
                or proposal.action_type not in _effective_actions(current_policy)
            ):
                proposal = None
            if (
                proposal is not None
                and (await _entity(transaction, ButlerAction, proposal.id)) is None
            ):
                (await transaction.add(proposal))
                (
                    await _append_project_event(
                        transaction,
                        engagement_id=project_id,
                        event_type="butler.action_planned",
                        payload=self._action_event_payload(proposal, "planned"),
                        idempotency_key=f"action:{proposal.id}:planned",
                        now=utc_now(),
                    )
                )
            (
                await transaction.update(
                    ButlerProjectState,
                    current.id,
                    {"last_action_event_sequence": event.sequence},
                    expected_revision=current.revision,
                )
            )
        return True

    def _pause_reason(self, action: ButlerAction) -> str:
        return (
            f"Butler action {action.id}: paused under this project's explicit "
            "delegation after an urgent, agent-reported machine blocker. "
            "The machine status is not independently verified."
        )

    async def _queue_item(self, action: ButlerAction) -> dict | None:
        if not action.target_session_id:
            return None
        queue = await self.work.queue.get(action.target_session_id)
        return next(
            (item for item in queue.items if item.get("key") == action.idempotency_key),
            None,
        )

    def _action_event_payload(
        self, action: ButlerAction, status: str
    ) -> ButlerEventPayload:
        return ButlerEventPayload(
            project_id=action.engagement_id,
            goal_id=action.goal_id,
            session_id=action.source_session_id,
            source="core",
            actor_role="core",
            summary=f"Butler {action.action_type} is {status}.",
            metrics={"action_type": action.action_type, "status": status},
            verification_state="core_observed",
            evidence_refs=[
                ButlerEvidenceRef(
                    kind="action", id=action.id, project_id=action.engagement_id
                ),
                ButlerEvidenceRef(
                    kind="decision",
                    id=action.decision_id,
                    project_id=action.engagement_id,
                ),
            ],
        )

    async def _cancel(self, action: ButlerAction, reason: str) -> None:
        async with self.store.transaction(immediate=True) as transaction:
            current = await _entity(transaction, ButlerAction, action.id)
            if current is None or current.status != "planned":
                return
            updated = await transaction.update(
                ButlerAction,
                current.id,
                {
                    "status": "cancelled",
                    "outcome": {"reason": reason, "delivered": False},
                    "finished_at": utc_now(),
                },
                expected_revision=current.revision,
            )
            (
                await _append_project_event(
                    transaction,
                    engagement_id=updated.engagement_id,
                    event_type="butler.action_cancelled",
                    payload=self._action_event_payload(updated, "cancelled"),
                    idempotency_key=f"action:{updated.id}:cancelled",
                    now=utc_now(),
                )
            )

    async def _hold(self, action: ButlerAction, reason: str) -> None:
        async with self.store.transaction(immediate=True) as transaction:
            current = await _entity(transaction, ButlerAction, action.id)
            if current is None or current.status != "planned":
                return
            updated = await transaction.update(
                ButlerAction,
                current.id,
                {
                    "status": "held",
                    "outcome": {"reason": reason, "delivered": False},
                    "finished_at": utc_now(),
                },
                expected_revision=current.revision,
            )
            (
                await _append_project_event(
                    transaction,
                    engagement_id=updated.engagement_id,
                    event_type="butler.action_held",
                    payload=self._action_event_payload(updated, "held"),
                    idempotency_key=f"action:{updated.id}:held",
                    now=utc_now(),
                )
            )

    async def _defer_for_memory(self, action: ButlerAction) -> None:
        """Keep a known-undelivered action retryable while memory is unavailable."""

        async with self.store.transaction(immediate=True) as transaction:
            current = await _entity(transaction, ButlerAction, action.id)
            if current is None or current.status != "planned":
                return
            outcome = {"reason": "memory_unavailable", "delivered": False}
            if current.outcome == outcome:
                return
            updated = await transaction.update(
                ButlerAction,
                current.id,
                {"outcome": outcome},
                expected_revision=current.revision,
            )
            (
                await _append_project_event(
                    transaction,
                    engagement_id=updated.engagement_id,
                    event_type="butler.action_waiting_memory",
                    payload=self._action_event_payload(updated, "waiting for memory"),
                    idempotency_key=f"action:{updated.id}:waiting-memory",
                    now=utc_now(),
                )
            )

    async def _cancel_for_changed_precedent(
        self, action: ButlerAction, decision: ButlerDecision, digest: str
    ) -> None:
        """Cancel before delivery and enqueue a fresh cited semantic review."""

        source = await self._source_event(action.engagement_id, decision)
        original = ButlerEventPayload.model_validate(source.payload)
        async with self.store.transaction(immediate=True) as transaction:
            current = await _entity(transaction, ButlerAction, action.id)
            if current is None or current.status != "planned":
                return
            updated = await transaction.update(
                ButlerAction,
                current.id,
                {
                    "status": "cancelled",
                    "outcome": {
                        "reason": "precedent_changed_re_review_requested",
                        "delivered": False,
                    },
                    "finished_at": utc_now(),
                },
                expected_revision=current.revision,
            )
            (
                await _append_project_event(
                    transaction,
                    engagement_id=updated.engagement_id,
                    event_type="butler.action_cancelled",
                    payload=self._action_event_payload(updated, "cancelled"),
                    idempotency_key=f"action:{updated.id}:cancelled",
                    now=utc_now(),
                )
            )
            # Preserve the original source type, actor and verification state.
            # This is a Core re-review request, never a new agent observation.
            (
                await _append_project_event(
                    transaction,
                    engagement_id=updated.engagement_id,
                    event_type=source.event_type,
                    payload=ButlerEventPayload(
                        project_id=updated.engagement_id,
                        goal_id=original.goal_id,
                        session_id=original.session_id,
                        source="core_recovery",
                        causal_event_id=source.id,
                        actor_role=original.actor_role,
                        parent_goal_id=original.parent_goal_id,
                        summary="Butler is reviewing the cited condition again because saved precedent changed.",
                        metrics={
                            **dict(list(original.metrics.items())[:15]),
                            "precedent_recheck": True,
                        },
                        verification_state=original.verification_state,
                        evidence_refs=original.evidence_refs,
                        incident_key=original.incident_key,
                    ),
                    idempotency_key=f"precedent-recheck:{updated.id}:{digest}",
                    now=utc_now(),
                )
            )

    async def _finish(
        self, action: ButlerAction, status: str, outcome: dict[str, Any]
    ) -> None:
        async with self.store.transaction(immediate=True) as transaction:
            current = await _entity(transaction, ButlerAction, action.id)
            if current is None or current.status != "dispatching":
                return
            updated = await transaction.update(
                ButlerAction,
                current.id,
                {"status": status, "outcome": outcome, "finished_at": utc_now()},
                expected_revision=current.revision,
            )
            (
                await _append_project_event(
                    transaction,
                    engagement_id=updated.engagement_id,
                    event_type=f"butler.action_{status}",
                    payload=self._action_event_payload(updated, status),
                    idempotency_key=f"action:{updated.id}:{status}",
                    now=utc_now(),
                )
            )

    async def _reconcile(self, action: ButlerAction) -> None:
        if action.action_type == "force_one_task_plan":
            try:
                directive = await self.store.get(
                    ChatPlanDirective, plan_directive_id(action.idempotency_key)
                )
            except NotFoundError:
                # diagnostic-expected: a missing dispatch receipt is persisted as uncertain.
                (
                    await self._finish(
                        action, "uncertain", {"reason": "dispatch_interrupted"}
                    )
                )
            else:
                if directive.engagement_id == action.engagement_id:
                    (
                        await self._finish(
                            action,
                            "applied",
                            {"directive_id": directive.id, "status": directive.status},
                        )
                    )
                else:
                    (
                        await self._finish(
                            action, "uncertain", {"reason": "directive_mismatch"}
                        )
                    )
            return
        if action.action_type in {
            "request_parent_status",
            "request_parent_plan_reassessment",
        }:
            item = await self._queue_item(action)
            if item is not None:
                (
                    await self._finish(
                        action, "dispatched", {"queue_item_id": item["id"]}
                    )
                )
            else:
                (
                    await self._finish(
                        action, "uncertain", {"reason": "dispatch_interrupted"}
                    )
                )
            return
        goal = await self.store.get(ChatGoal, action.goal_id)
        if (
            goal.engagement_id == action.engagement_id
            and goal.status == ChatGoalStatus.PAUSED
            and goal.blocked_reason == self._pause_reason(action)
        ):
            (await self._finish(action, "applied", {"goal_id": goal.id}))
        else:
            (
                await self._finish(
                    action, "uncertain", {"reason": "dispatch_interrupted"}
                )
            )

    async def dispatch(self, action: ButlerAction, worker_id: str) -> None:
        if action.status == "dispatching":
            (await self._reconcile(action))
            return
        if action.status != "planned":
            return
        policy = await self.store.find_entity(
            ButlerAuthorityPolicy, "engagement_id", action.engagement_id
        )
        if not (await self._can_act_in_project(action.engagement_id)):
            (await self._cancel(action, "project_not_active"))
            return
        if action.action_type not in _effective_actions(policy):
            (await self._cancel(action, "authority_changed"))
            return
        try:
            decision = await self.store.get(ButlerDecision, action.decision_id)
            proposal = await self._proposal(action.engagement_id, decision, policy)
        except (NotFoundError, ConflictError):
            # diagnostic-expected: source changes cancel the saved action below.
            proposal = None
        if (
            proposal is None
            or proposal.id != action.id
            or proposal.action_type != action.action_type
        ):
            (await self._cancel(action, "source_changed"))
            return
        if self.memory_service is not None:
            try:
                current_precedent = await read_precedents(
                    self.memory_service,
                    action.engagement_id,
                    decision.source_event_type,
                )
            except Exception:
                # diagnostic-expected: a failed precedent read durably defers this action.
                (await self._defer_for_memory(action))
                return
            if decision.precedent_digest != current_precedent.digest:
                (
                    await self._cancel_for_changed_precedent(
                        action, decision, current_precedent.digest
                    )
                )
                return
        goal = await self.store.get(ChatGoal, action.goal_id)
        detail = await self.work.chat_detail(
            action.engagement_id, action.source_session_id
        )
        target = detail.get("message_via_session_id")
        if action.action_type in {
            "request_parent_status",
            "request_parent_plan_reassessment",
        }:
            if not target:
                (await self._hold(action, "main_agent_unavailable"))
                return
            target_detail = await self.work.chat_detail(action.engagement_id, target)
            if target_detail.get("kind") != "main":
                (await self._hold(action, "main_agent_unavailable"))
                return
        elif action.action_type == "force_one_task_plan":
            target = goal.session_id
        else:
            if detail.get("kind") != "main" or goal.parent_goal_id:
                (await self._cancel(action, "main_goal_required"))
                return
            target = goal.session_id
        # From its dispatching commit until its outcome is saved, an action's
        # receipt exists only in this process. A project handoff waits for it
        # (ProjectHandoffAgent), so its next owner never has to guess.
        key = action.id
        self._dispatching.add(key)
        try:
            async with self.store.transaction(immediate=True) as transaction:
                state = await _entity(
                    transaction,
                    ButlerProjectState,
                    project_state_id(action.engagement_id),
                )
                current = await _entity(transaction, ButlerAction, action.id)
                current_policy = await _entity(
                    transaction, ButlerAuthorityPolicy, policy_id(action.engagement_id)
                )
                if (
                    state is None
                    or state.lease_owner != worker_id
                    or not state.lease_expires_at
                    or state.lease_expires_at <= utc_now()
                    or current is None
                    or current.status != "planned"
                    or current_policy is None
                    or policy is None
                    or current_policy.revision != policy.revision
                    or action.action_type not in _effective_actions(current_policy)
                ):
                    return
                action = await transaction.update(
                    ButlerAction,
                    current.id,
                    {
                        "status": "dispatching",
                        "target_session_id": target,
                        "started_at": utc_now(),
                    },
                    expected_revision=current.revision,
                )
            await self._deliver(action, goal, decision, target)
        finally:
            self._dispatching.discard(key)

    async def _deliver(
        self,
        action: ButlerAction,
        goal: ChatGoal,
        decision: ButlerDecision,
        target: str,
    ) -> None:
        """Run a started action once and save the outcome it observed."""

        try:
            if action.action_type == "force_one_task_plan":
                receipt = await self.work.require_plan(
                    action.engagement_id,
                    {
                        "session_id": goal.session_id,
                        "target_kind": "goal",
                        "target_id": goal.id,
                        "expected_revision": goal.revision,
                        "reason": decision.why_now,
                        "_directive_id": plan_directive_id(action.idempotency_key),
                    },
                )
                directive = await self.store.get(
                    ChatPlanDirective, receipt["directive"]["id"]
                )
                (
                    await self._finish(
                        action,
                        "applied",
                        {"directive_id": directive.id, "status": directive.status},
                    )
                )
            elif action.action_type in {
                "request_parent_status",
                "request_parent_plan_reassessment",
            }:
                subject = (
                    "a child goal" if decision.actor_role == "subagent" else "the goal"
                )
                if action.action_type == "request_parent_status":
                    text = (
                        f"Butler observed that {subject} missed a scheduled progress checkpoint "
                        f"(goal {goal.id}). Please report what changed, evidence gained, "
                        "the next step, blockers, and when the next checkpoint is expected. "
                        "Keep the work within its existing objective and approval boundaries."
                    )
                else:
                    if (
                        decision.source_event_type
                        == "goal.read_only_tool_failures_repeated"
                    ):
                        text = (
                            f"Butler observed that the same read-only tool invocation for {subject} "
                            f"(goal {goal.id}) failed in three separate completed turns. "
                            "Inspect the saved tool outcomes before repeating that exact call. "
                            "Choose a bounded alternative or explain why another attempt is warranted, "
                            "then report the next checkpoint to Core. This does not establish that "
                            "the wider goal failed. Route any child guidance through the parent main "
                            "agent and keep existing approval boundaries."
                        )
                    else:
                        text = (
                            f"Butler reviewed a saved plan change for {subject} (goal {goal.id}). "
                            "Before continuing, compare the current plan with the existing "
                            "objective and evidence. If a step is repeating without new evidence, "
                            "stop that step and choose one bounded alternative. Report the revised "
                            "next step and checkpoint to Core. Route any child guidance through "
                            "the parent main agent and keep existing approval boundaries."
                        )
                receipt = await self.work.message_chat(
                    action.engagement_id,
                    {"session_id": target, "text": text, "delivery": "immediate"},
                    idempotency_key=action.idempotency_key,
                )
                if receipt["delivery"] == "held":
                    (
                        await self._finish(
                            action,
                            "held",
                            {"reason": receipt["reason"], "delivered": False},
                        )
                    )
                else:
                    (
                        await self._finish(
                            action,
                            "dispatched",
                            {
                                "turn_id": receipt["turn_id"],
                                "delivery": receipt["delivery"],
                            },
                        )
                    )
            else:
                await self.work.goal_action(
                    action.engagement_id,
                    {
                        "session_id": goal.session_id,
                        "expected_revision": goal.revision,
                        "action": "pause",
                        "reason": self._pause_reason(action),
                    },
                )
                (await self._reconcile(action))
        except Exception:
            # The control may have committed immediately before the exception.
            # diagnostic-expected: reconcile records the observed outcome or uncertainty;
            # never blindly retry an uncertain external side effect.
            (await self._reconcile(action))

    async def process_project(self, project_id: str, worker_id: str) -> None:
        for _ in range(20):
            if not (await self.plan_next(project_id, worker_id)):
                break
        actions = await self.store.find_entities(
            ButlerAction,
            {"status": ["planned", "dispatching"]},
            engagement_id=project_id,
            limit=20,
        )
        for action in actions:
            await self.dispatch(action, worker_id)


def authority_router(service: ButlerAuthorityService) -> APIRouter:
    router = APIRouter(tags=["butler"])

    @router.get("/engagements/{project_id}/butler/authority")
    async def get_authority(project_id: str) -> dict:
        return await service.get(project_id)

    @router.put("/engagements/{project_id}/butler/authority")
    async def put_authority(project_id: str, request: AuthorityWrite) -> dict:
        try:
            return await service.write(project_id, request)
        except ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return router
