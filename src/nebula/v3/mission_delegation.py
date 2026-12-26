"""Durable Mission supervision through the same child tools as Conversations."""

from __future__ import annotations

from .async_utils import async_any

from .async_utils import async_done_callback
from .project_hold_gate import is_held

import asyncio
from collections import deque
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from .chat import ChatCompletionRequest, ChatRequestMessage, ChatRole, ChatService
from .chat_subagents import restart_recovery_pending
from .diagnostics import create_diagnostic_task, record_caught_exception
from .domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    ChatBackend,
    ChatMessage,
    ChatSession,
    ChatSubagent,
    ChatSubagentStatus,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    ProviderProfile,
    RunBackend,
    RunBudget,
    RunStatus,
    Task,
    TaskStatus,
    utc_now,
)
from .harnesses import HarnessRuntimeService
from .mission_time import DelegatedMissionClock, pending_approvals
from .missions import MissionConfigurationError
from .providers import provider_from_profile, usage_cost_usd
from .recovery_markers import OPERATOR_RECOVERY_STOP
from .storage import (
    REVISE_ATTEMPTS,
    NebulaStore,
    RevisionConflict,
    revise_latest,
)

_TERMINAL_TURNS = {
    ChatTurnStatus.COMPLETE,
    ChatTurnStatus.FAILED,
    ChatTurnStatus.CANCELLED,
    ChatTurnStatus.INTERRUPTED,
}
# How often a Mission waiting on a project hold checks for its release.
HELD_RECHECK_SECONDS = 5.0
# How long an interrupted supervisor turn may take to start once Core marked its
# resume as attempted. A resume still unfinished then was lost with its Core.
RESUME_START_GRACE = timedelta(minutes=5)

_TERMINAL_RUNS = {
    RunStatus.COMPLETE,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
    RunStatus.INTERRUPTED,
}
_TERMINAL_CHILDREN = {
    ChatSubagentStatus.COMPLETED,
    ChatSubagentStatus.FAILED,
    ChatSubagentStatus.STOPPED,
    ChatSubagentStatus.INTERRUPTED,
}


def core_still_resumes(turn: ChatTurn) -> bool:
    """Whether Core will continue this interrupted supervisor turn by itself.

    Its recovery waits for a project hold to end and retries a resume that
    could not start, so the Mission is not over. A turn the operator stopped,
    or a harness turn, is never continued.
    """

    if (
        turn.backend != ChatBackend.PROVIDER
        or not restart_recovery_pending(turn)
        or turn.request_snapshot.get(OPERATOR_RECOVERY_STOP)
    ):
        return False
    attempted = turn.request_snapshot["recovery"].get("auto_resume_attempted_at")
    return (
        not attempted
        or utc_now() - datetime.fromisoformat(str(attempted)) < RESUME_START_GRACE
    )


class _MissionStopping(Exception):
    """The Mission was stopped while its final turn was being prepared."""


class DelegatedMissionService:
    """Mirror a supervisor conversation and its dynamic children into a Mission.

    The chat and subagent records remain execution authority. Mission rows are
    durable projections for status, task history, budgets and the operator UI.
    """

    def __init__(
        self, store: NebulaStore, chat: ChatService, harness: HarnessRuntimeService
    ) -> None:
        self.store = store
        self.chat = chat
        self.harness = harness
        self._watchers: dict[str, asyncio.Task[None]] = {}
        self._harness_costs: dict[str, tuple[int, float]] = {}

    async def startup(self) -> None:
        async for run in self.store.iter_readable_entities(AgentRun):
            if run.metadata.get("supervisor_mode") != "conversation":
                continue
            if run.status not in _TERMINAL_RUNS:
                # A stop saved before Core ended is finished, not watched past.
                self._watch(
                    run.id, stopping=isinstance(run.metadata.get("stop_request"), dict)
                )
            elif run.metadata.get("recovery_detail"):
                # An earlier Core's startup ended this run without its tasks.
                try:
                    await self._sync(run)
                except Exception as exc:
                    record_caught_exception(
                        "missions",
                        "missions.delegated_supervisor.settle_failed",
                        "The tasks of an interrupted delegated Mission could not be settled.",
                        exc,
                        stage="startup-recovery",
                    )

    async def shutdown(self) -> None:
        watchers = list(self._watchers.values())
        for watcher in watchers:
            watcher.cancel()
        if watchers:
            await asyncio.gather(*watchers, return_exceptions=True)
        self._watchers.clear()

    @staticmethod
    def _prompt(objective: str, stages: list[dict[str, str]]) -> str:
        parts = [
            "Supervise this Mission and produce a final result with evidence:",
            objective,
            "You can create child tasks as work emerges. First inspect subagent.capabilities; "
            "assign each child's enabled project tools, MCP servers, skills, hooks, "
            "knowledge, command runtime and further delegation as its work requires. "
            "Use subagent.start and wait/list to collect results. Apply the existing "
            "approval policy. Wait for every child before reporting completion.",
        ]
        if stages:
            parts.append("Operator checkpoints, in order:")
            parts.extend(f"{item['title']}: {item['objective']}" for item in stages)
        return "\n\n".join(parts)

    async def start(
        self,
        *,
        engagement_id: str,
        name: str,
        objective: str,
        backend: RunBackend,
        provider_id: str | None,
        harness_profile_id: str | None,
        harness_session_id: str | None,
        model: str,
        subagent_provider_id: str | None,
        subagent_model: str | None,
        mcp_server_ids: list[str],
        stages: list[dict[str, str]],
        budget: RunBudget,
        tools_enabled: bool,
        allow_cloud_tool_results: bool,
        harness_reasoning_effort: str | None = None,
        harness_service_tier: str | None = None,
        retry_of_run_id: str | None = None,
    ) -> AgentRun:
        (await self.store.get(Engagement, engagement_id))
        if not objective.strip():
            raise MissionConfigurationError("mission objective cannot be empty")
        prompt = self._prompt(objective, stages)
        if backend == RunBackend.NATIVE:
            profile = await self.store.get(ProviderProfile, provider_id or "")
            if not profile.tools_verified_for(model):
                raise MissionConfigurationError(
                    "supervisor delegation requires verified tool calling for the selected model"
                )
            prepared = await self.chat.prepare_owned(
                ChatCompletionRequest(
                    engagement_id=engagement_id,
                    provider_id=profile.id,
                    model=model,
                    messages=[ChatRequestMessage(role=ChatRole.USER, content=prompt)],
                    mcp_server_ids=mcp_server_ids,
                    tools_enabled=tools_enabled,
                    allow_subagents=True,
                    max_active_subagents=budget.max_concurrency,
                    max_artifact_queries=budget.max_artifact_queries,
                    max_tool_calls=budget.max_tool_calls,
                    allow_cloud_knowledge=allow_cloud_tool_results,
                    allow_cloud_tool_results=allow_cloud_tool_results,
                    stream=True,
                )
            )
            session = prepared.session or prepared.pending_session
            turn = prepared.turn
            if session is None or turn is None:
                raise ValueError("supervisor conversation was not persisted")
            harness_turn = None
        else:
            if not subagent_provider_id or not subagent_model:
                raise MissionConfigurationError(
                    "harness Mission subagents require a provider and model"
                )
            session, turn, harness_turn = await self.harness.prepare_chat(
                engagement_id=engagement_id,
                profile_id=harness_profile_id or "",
                model=model,
                prompt=prompt,
                chat_session_id=None,
                harness_session_id=harness_session_id,
                mcp_server_ids=mcp_server_ids,
                title=name,
                allow_remote_mcp=allow_cloud_tool_results,
                allow_cloud_knowledge=allow_cloud_tool_results,
                max_artifact_queries=budget.max_artifact_queries,
                max_tool_calls=budget.max_tool_calls,
                harness_reasoning_effort=harness_reasoning_effort,
                harness_service_tier=harness_service_tier,
                provider_subagent={
                    "provider_profile_id": subagent_provider_id,
                    "model": subagent_model,
                    "max_active": budget.max_concurrency,
                },
            )
        run = AgentRun(
            id=str(uuid4()),
            engagement_id=engagement_id,
            objective=objective.strip(),
            status=RunStatus.RUNNING,
            backend=backend,
            supervisor_provider_id=provider_id
            if backend == RunBackend.NATIVE
            else None,
            supervisor_model=model,
            harness_profile_id=harness_profile_id
            if backend == RunBackend.HARNESS
            else None,
            harness_session_id=session.harness_session_id
            if backend == RunBackend.HARNESS
            else None,
            budget=budget,
            started_at=utc_now(),
            runtime_snapshot={
                "mcp_server_ids": mcp_server_ids,
                "remote_mcp_confirmed": allow_cloud_tool_results,
                "subagent_provider_id": subagent_provider_id,
                "subagent_model": subagent_model,
                "tools_enabled": tools_enabled,
                "runtime_options": {
                    "reasoning_effort": harness_reasoning_effort,
                    "service_tier": harness_service_tier,
                },
            },
            metadata={
                "name": name.strip() or objective.strip(),
                "origin": "api",
                "supervisor_mode": "conversation",
                "supervisor_chat_session_id": session.id,
                "supervisor_chat_turn_id": turn.id,
                "stages": stages,
                "total_tasks": 1,
                "completed_tasks": 0,
                **({"retry_of_run_id": retry_of_run_id} if retry_of_run_id else {}),
            },
        )
        task = Task(
            id=f"supervisor-{run.id}",
            engagement_id=engagement_id,
            run_id=run.id,
            specialist_role="supervisor",
            title="Mission supervisor",
            instructions=objective,
            status=TaskStatus.RUNNING,
            started_at=run.started_at,
            metadata={"chat_session_id": session.id},
        )
        # The Mission and its supervisor's admission are saved together: Core
        # stopping before the start leaves both, or a closed turn and neither.
        async with self.store.transaction() as transaction:
            await transaction.add(run)
            await transaction.add(task)
            if harness_turn is None:
                await self.chat.provider_scheduler.enqueue(turn)
        (
            await self.store.append_event(
                run.id,
                "run.started",
                {"summary": "Mission supervisor started."},
                actor_id="system",
            )
        )
        (
            await self.store.append_event(
                run.id,
                "task.started",
                {
                    "task_id": f"supervisor-{run.id}",
                    "summary": "Mission supervisor started.",
                },
                actor_id="system",
            )
        )
        if harness_turn is None:
            (await self.chat.start_provider_turn(prepared))
        else:
            (await self.harness.start_chat_turn(harness_turn.id))
        self._watch(run.id)
        return run

    def _watch(self, run_id: str, *, stopping: bool = False) -> None:
        existing = self._watchers.get(run_id)
        if existing is not None and not existing.done():
            return
        task = create_diagnostic_task(
            self._run_watch(run_id, stopping=stopping),
            feature="missions",
            event_code="missions.delegated_supervisor",
            failure_message="A delegated Mission supervisor watcher failed.",
            name=f"nebula-delegated-mission-{run_id}",
        )
        self._watchers[run_id] = task
        task.add_done_callback(
            async_done_callback(
                lambda done: (
                    self._watchers.pop(run_id, None)
                    if self._watchers.get(run_id) is done
                    else None
                )
            )
        )

    async def _children(
        self, root_session_id: str
    ) -> list[tuple[ChatSubagent, str | None]]:
        queue: deque[tuple[str, str | None]] = deque([(root_session_id, None)])
        seen = {root_session_id}
        result: list[tuple[ChatSubagent, str | None]] = []
        while queue:
            session_id, parent_id = queue.popleft()
            for child in await self.store.find_entities(
                ChatSubagent, {"parent_session_id": session_id}
            ):
                if child.child_session_id in seen:
                    raise ValueError("Mission child graph has a cycle")
                seen.add(child.child_session_id)
                result.append((child, parent_id))
                queue.append((child.child_session_id, child.id))
        return result

    async def _sync(
        self, run: AgentRun
    ) -> tuple[AgentRun, ChatTurn, list[tuple[ChatSubagent, str | None]]]:
        # The tasks are read before the work they describe. A stop that ends
        # them meanwhile then fails this pass's guarded write, instead of
        # having its ended tasks set back to running.
        tasks = {
            task.id: task
            for task in await self.store.find_entities(
                Task, {"run_id": run.id}, engagement_id=run.engagement_id
            )
        }
        run = await self.store.get(AgentRun, run.id)
        session_id = str(run.metadata["supervisor_chat_session_id"])
        root_turn_id = str(run.metadata["supervisor_chat_turn_id"])
        root_turn = await self.store.get(ChatTurn, root_turn_id)
        children = await self._children(session_id)
        for child, parent_id in children:
            task_id = f"mission-child-{child.id}"
            status = {
                ChatSubagentStatus.RUNNING: TaskStatus.RUNNING,
                ChatSubagentStatus.COMPLETED: TaskStatus.COMPLETE,
                ChatSubagentStatus.FAILED: TaskStatus.FAILED,
                ChatSubagentStatus.STOPPED: TaskStatus.CANCELLED,
                ChatSubagentStatus.INTERRUPTED: TaskStatus.BLOCKED,
            }[child.status]
            child_metadata = {
                "chat_session_id": child.child_session_id,
                "capabilities": child.parent_request.get("capabilities", {}),
                "result": child.result,
                "error": child.error,
            }
            child_changes: dict[str, Any] = {
                "status": status,
                "completed_at": child.finished_at,
                "metadata": child_metadata,
            }
            task = tasks.get(task_id)
            if task is None:
                (
                    await self.store.create(
                        Task(
                            id=task_id,
                            engagement_id=run.engagement_id,
                            run_id=run.id,
                            parent_task_id=f"mission-child-{parent_id}"
                            if parent_id
                            else f"supervisor-{run.id}",
                            specialist_role="subagent",
                            title=child.name,
                            instructions=child.task,
                            started_at=child.started_at,
                            status=status,
                            completed_at=child.finished_at,
                            metadata=child_metadata,
                        )
                    )
                )
                (
                    await self.store.append_event(
                        run.id,
                        "task.started",
                        {
                            "task_id": task_id,
                            "summary": f"Subagent {child.name} started.",
                        },
                        actor_id="system",
                        idempotency_key=f"delegated:{task_id}:started",
                    )
                )
                if status in {
                    TaskStatus.COMPLETE,
                    TaskStatus.FAILED,
                    TaskStatus.CANCELLED,
                    TaskStatus.BLOCKED,
                }:
                    (
                        await self.store.append_event(
                            run.id,
                            f"task.{status.value}",
                            {
                                "task_id": task_id,
                                "summary": (
                                    child.result
                                    or child.error
                                    or f"Subagent {child.name} {status.value}."
                                )[:4_000],
                            },
                            actor_id="system",
                            idempotency_key=f"delegated:{task_id}:{status.value}",
                        )
                    )
            else:
                if task.status != status or task.metadata != child_metadata:
                    (
                        await self.store.update(
                            Task,
                            task.id,
                            child_changes,
                            expected_revision=task.revision,
                        )
                    )
                    if task.status != status:
                        (
                            await self.store.append_event(
                                run.id,
                                f"task.{status.value}",
                                {
                                    "task_id": task_id,
                                    "summary": (
                                        child.result
                                        or child.error
                                        or f"Subagent {child.name} {status.value}."
                                    )[:4_000],
                                },
                                actor_id="system",
                                idempotency_key=f"delegated:{task_id}:{status.value}",
                            )
                        )
        supervisor = tasks[f"supervisor-{run.id}"]
        supervisor_status = {
            ChatTurnStatus.COMPLETE: TaskStatus.COMPLETE,
            ChatTurnStatus.FAILED: TaskStatus.FAILED,
            ChatTurnStatus.CANCELLED: TaskStatus.CANCELLED,
            ChatTurnStatus.INTERRUPTED: TaskStatus.RUNNING
            if core_still_resumes(root_turn)
            else TaskStatus.BLOCKED,
        }.get(
            root_turn.status,
            TaskStatus.WAITING_APPROVAL
            if root_turn.status == ChatTurnStatus.WAITING_APPROVAL
            else TaskStatus.RUNNING,
        )
        if (
            root_turn.status == ChatTurnStatus.COMPLETE
            and children
            and (
                any(child.status == ChatSubagentStatus.RUNNING for child, _ in children)
                or not run.metadata.get("synthesis_started")
            )
        ):
            # Its last step is still to come, unless the Mission ended first.
            stop = run.metadata.get("stop_request")
            ended = stop["status"] if isinstance(stop, dict) else run.status
            supervisor_status = {
                RunStatus.CANCELLED: TaskStatus.CANCELLED,
                RunStatus.FAILED: TaskStatus.FAILED,
                RunStatus.INTERRUPTED: TaskStatus.BLOCKED,
            }.get(RunStatus(ended), TaskStatus.RUNNING)
        if supervisor.status != supervisor_status:
            (
                await self.store.update(
                    Task,
                    supervisor.id,
                    {
                        "status": supervisor_status,
                        "completed_at": utc_now()
                        if supervisor_status
                        in {
                            TaskStatus.COMPLETE,
                            TaskStatus.FAILED,
                            TaskStatus.CANCELLED,
                            TaskStatus.BLOCKED,
                        }
                        else None,
                    },
                    expected_revision=supervisor.revision,
                )
            )
            if supervisor_status in {
                TaskStatus.COMPLETE,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
                TaskStatus.BLOCKED,
            }:
                (
                    await self.store.append_event(
                        run.id,
                        f"task.{supervisor_status.value}",
                        {
                            "task_id": supervisor.id,
                            "summary": f"Mission supervisor {supervisor_status.value}.",
                        },
                        actor_id="system",
                        idempotency_key=f"delegated:{supervisor.id}:{supervisor_status.value}",
                    )
                )
        completed = int(supervisor_status == TaskStatus.COMPLETE) + sum(
            child.status == ChatSubagentStatus.COMPLETED for child, _ in children
        )
        total = 1 + len(children)
        waiting = root_turn.status == ChatTurnStatus.WAITING_APPROVAL or (
            await async_any(
                (await self.store.get(ChatTurn, child.child_turn_id)).status
                == ChatTurnStatus.WAITING_APPROVAL
                for child, _ in children
                if child.child_turn_id and child.status == ChatSubagentStatus.RUNNING
            )
        )
        metadata = {**run.metadata, "completed_tasks": completed, "total_tasks": total}
        run_status = RunStatus.WAITING_APPROVAL if waiting else RunStatus.RUNNING
        run_changes: dict[str, Any] = {}
        if metadata != run.metadata:
            run_changes["metadata"] = metadata
        if (
            run_status != run.status
            and run.status not in _TERMINAL_RUNS
            and run.status != RunStatus.CANCELLING
        ):
            run_changes["status"] = run_status
        if run_changes:
            run = await self.store.update(
                AgentRun, run.id, run_changes, expected_revision=run.revision
            )
        return run, root_turn, children

    async def _usage(
        self, run: AgentRun, children: list[tuple[ChatSubagent, str | None]]
    ) -> tuple[int, float, int, int]:
        sessions = [
            str(run.metadata["supervisor_chat_session_id"]),
            *(child.child_session_id for child, _ in children),
        ]
        tokens = calls = artifact_queries = 0
        cost = 0.0
        for session_id in sessions:
            for turn in await self.store.list_session_entities(ChatTurn, session_id):
                tokens += turn.usage.total_tokens
                calls += turn.execution_tool_calls
                artifact_queries += turn.artifact_queries
                if turn.provider_profile_id:
                    profile = await self.store.get(
                        ProviderProfile, turn.provider_profile_id
                    )
                    cost += usage_cost_usd(
                        provider_from_profile(profile).config, turn.model, turn.usage
                    )
                elif turn.harness_turn_id:
                    cursor, reported_cost = self._harness_costs.get(
                        turn.harness_turn_id, (0, 0.0)
                    )
                    while True:
                        activity = await self.harness.activity_events(
                            turn.harness_turn_id, after_sequence=cursor
                        )
                        for event in activity.events:
                            detailed = event.detailed_usage
                            if detailed is not None and detailed.cost_usd is not None:
                                reported_cost = detailed.cost_usd
                        if activity.next_sequence == cursor:
                            break
                        cursor = activity.next_sequence
                        if len(activity.events) < 1_000:
                            break
                    self._harness_costs[turn.harness_turn_id] = (cursor, reported_cost)
                    cost += reported_cost
        return tokens, cost, calls, artifact_queries

    async def _seconds_used(
        self,
        run: AgentRun,
        clock: DelegatedMissionClock,
        root_turn: ChatTurn,
        children: list[tuple[ChatSubagent, str | None]],
    ) -> tuple[AgentRun, float]:
        """What the Mission used of its time limit, approval waits left out."""

        turns = [] if root_turn.status == ChatTurnStatus.COMPLETE else [root_turn]
        settled = [root_turn.updated_at]
        owners = [str(run.metadata["supervisor_chat_session_id"])]
        if run.harness_session_id:
            owners.append(run.harness_session_id)
        for child, _ in children:
            owners.append(child.child_session_id)
            settled.append(child.updated_at)
            if child.status == ChatSubagentStatus.RUNNING and child.child_turn_id:
                turn = await self.store.get(ChatTurn, child.child_turn_id)
                turns.append(turn)
                settled.append(turn.updated_at)
        waits_on = await self._only_waits_on(turns)
        if waits_on and await is_held(self.store, run.engagement_id, owners[0]):
            waits_on = []  # Time in a hold counts, whatever else happens.
        return await clock.look(
            run, waits_on, settled_at=max(settled), command_owners=owners
        )

    async def _only_waits_on(self, turns: list[ChatTurn]) -> list[Approval]:
        """The approvals the unfinished ``turns`` wait for, if none of them works.

        A turn parked for a callback does nothing itself: its subagents are
        among ``turns``, and a command it left running counts on its own.
        """

        waits_on: list[Approval] = []
        for turn in turns:
            if turn.status == ChatTurnStatus.WAITING_CALLBACK:
                continue
            if turn.status != ChatTurnStatus.WAITING_APPROVAL:
                return []
            if turn.harness_turn_id:
                pending = await pending_approvals(
                    self.store, turn.id, turn.engagement_id
                )
                work = self.harness.open_work(turn.harness_turn_id)
                if work is None or not work.only_waits(len(pending)):
                    return []
            else:
                asked = [turn.approval_id] if turn.approval_id else []
                found = await self.store.get_many(Approval, asked)
                pending = [
                    item
                    for item in found.values()
                    if item.status == ApprovalStatus.PENDING
                ]
            if not pending:
                return []
            waits_on.extend(pending)
        return waits_on

    async def _run_watch(self, run_id: str, *, stopping: bool = False) -> None:
        clock = DelegatedMissionClock(self.store)
        try:
            if stopping:
                # The saved request's own reason and status are the ones kept.
                await self.stop(run_id, reason="Mission stopped")
                return
            while True:
                run = await self.store.get(AgentRun, run_id)
                if run.status in _TERMINAL_RUNS:
                    return
                try:
                    run, root_turn, children = await self._sync(run)
                except RevisionConflict:
                    # diagnostic-expected: a stop saved the run or a task
                    # first; the next pass reads what it left.
                    continue
                tokens, cost, calls, artifact_queries = await self._usage(run, children)
                limit_reason = None
                seconds = 0.0
                if run.budget.max_duration_seconds is not None and run.started_at:
                    run, seconds = await self._seconds_used(
                        run, clock, root_turn, children
                    )
                if (
                    run.budget.max_duration_seconds is not None
                    and seconds >= run.budget.max_duration_seconds
                ):
                    limit_reason = "Mission duration limit reached"
                elif (
                    run.budget.max_tokens is not None
                    and tokens >= run.budget.max_tokens
                ):
                    limit_reason = "Mission token limit reached"
                elif (
                    run.budget.max_cost_usd is not None
                    and cost >= run.budget.max_cost_usd
                ):
                    limit_reason = "Mission cost limit reached"
                elif (
                    run.budget.max_tool_calls is not None
                    # Using every allowed call is within the limit: the turn
                    # is offered no further call and answers instead.
                    and calls > run.budget.max_tool_calls
                ):
                    limit_reason = "Mission execution call limit reached"
                elif (
                    run.budget.max_artifact_queries is not None
                    and artifact_queries > run.budget.max_artifact_queries
                ):
                    limit_reason = "Mission artifact query limit reached"
                if limit_reason:
                    await self.stop(
                        run_id, reason=limit_reason, status=RunStatus.FAILED
                    )
                    return
                if root_turn.status in _TERMINAL_TURNS and not core_still_resumes(
                    root_turn
                ):
                    # A turn of a Core that stopped before the harness saw it
                    # is asked for again: the Mission's first or its last.
                    unsent = bool(
                        root_turn.harness_turn_id
                    ) and await self.harness.never_reached_vendor(root_turn)
                    first = unsent and not run.metadata.get("synthesis_started")
                    if root_turn.status != ChatTurnStatus.COMPLETE and not unsent:
                        status = (
                            RunStatus.INTERRUPTED
                            if root_turn.status == ChatTurnStatus.INTERRUPTED
                            else RunStatus.CANCELLED
                            if root_turn.status == ChatTurnStatus.CANCELLED
                            else RunStatus.FAILED
                        )
                        await self.stop(
                            run_id,
                            reason=root_turn.error or "Mission supervisor stopped",
                            status=status,
                        )
                        return
                    if all(child.status in _TERMINAL_CHILDREN for child, _ in children):
                        if isinstance(run.metadata.get("stop_request"), dict):
                            # Nothing is left to stop. The Mission ends as
                            # asked, without a final turn.
                            await self.stop(run_id, reason="Mission stopped")
                            return
                        # A child may have finished after the parent response. A
                        # fresh supervisor turn incorporates those late reports.
                        if first or (
                            children
                            and (unsent or not run.metadata.get("synthesis_started"))
                        ):
                            if await is_held(
                                self.store,
                                run.engagement_id,
                                run.metadata.get("supervisor_chat_session_id"),
                            ):
                                # Synthesis waits for the project hold's
                                # release instead of failing the Mission.
                                await asyncio.sleep(HELD_RECHECK_SECONDS)
                                continue
                            if (
                                await self.chat.pending_turn(
                                    str(run.metadata["supervisor_chat_session_id"])
                                )
                                is not None
                            ):
                                # The operator asked something in this chat;
                                # the last turn follows that answer.
                                await asyncio.sleep(0.25)
                                continue
                            try:
                                await self._synthesize(
                                    run,
                                    calls=calls,
                                    artifact_queries=artifact_queries,
                                    first=first,
                                )
                            except _MissionStopping:
                                # diagnostic-expected: a stop came first and
                                # the prepared turn is ended; the next pass
                                # finishes the Mission as asked.
                                pass
                            continue
                        final_turn = await self.store.get(
                            ChatTurn, str(run.metadata["supervisor_chat_turn_id"])
                        )
                        if final_turn.final_message_id:
                            summary = (
                                await self.store.get(
                                    ChatMessage, final_turn.final_message_id
                                )
                            ).content
                        else:
                            summary = (
                                final_turn.content or "Mission supervisor completed."
                            )
                        (await self._finish(run, RunStatus.COMPLETE, summary))
                        return
                await asyncio.sleep(0.25)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            record_caught_exception(
                "missions",
                "missions.delegated_supervisor.failed",
                "Delegated Mission tracking failed.",
                exc,
                stage="mission-supervision",
            )
            run = await self.store.get(AgentRun, run_id)
            if run.status not in _TERMINAL_RUNS:
                reason = "Mission tracking stopped unexpectedly. Review the saved state and retry."
                try:
                    await self.stop(run_id, reason=reason, status=RunStatus.INTERRUPTED)
                except Exception as stop_error:
                    record_caught_exception(
                        "missions",
                        "missions.delegated_supervisor.stop_failed",
                        "A delegated Mission could not stop its work after tracking failed.",
                        stop_error,
                        stage="mission-supervision",
                    )
                    (await self._finish(run, RunStatus.INTERRUPTED, reason))

    async def _synthesize(
        self, run: AgentRun, *, calls: int, artifact_queries: int, first: bool = False
    ) -> None:
        """Start the Mission's last turn, or with ``first`` its unsent first one."""

        # The last turn may use what the Mission has left, never a new allowance.
        calls_left = (
            None
            if run.budget.max_tool_calls is None
            else max(0, run.budget.max_tool_calls - calls)
        )
        queries_left = (
            None
            if run.budget.max_artifact_queries is None
            else max(0, run.budget.max_artifact_queries - artifact_queries)
        )
        session_id = str(run.metadata["supervisor_chat_session_id"])
        # The operator may have moved this chat to another model or account, which
        # also gives it another harness session.
        chat = await self.store.get(ChatSession, session_id)
        cloud_confirmed = run.runtime_snapshot.get("remote_mcp_confirmed", False)
        prompt = "All delegated work has settled. Review the child reports in this conversation and give the final Mission result with evidence and unresolved issues. This turn ends the Mission, so start no further subagents."
        if first:
            prompt = self._prompt(run.objective, run.metadata.get("stages") or [])
        if chat.backend == ChatBackend.PROVIDER:
            request = ChatCompletionRequest(
                engagement_id=run.engagement_id,
                session_id=session_id,
                provider_id=chat.provider_profile_id,
                model=chat.model,
                messages=[ChatRequestMessage(role=ChatRole.USER, content=prompt)],
                mcp_server_ids=run.runtime_snapshot.get("mcp_server_ids", []),
                tools_enabled=run.runtime_snapshot.get("tools_enabled", False),
                # The first turn's choices: the chat keeps what its last
                # turn was sent with, and project knowledge needs the
                # operator's consent again.
                allow_subagents=True,
                max_active_subagents=run.budget.max_concurrency,
                max_tool_calls=calls_left,
                max_artifact_queries=queries_left,
                allow_cloud_knowledge=cloud_confirmed,
                allow_cloud_tool_results=cloud_confirmed,
                stream=True,
            )
            request._subagents_closed = not first
            prepared = await self.chat.prepare_owned(request)
            turn = prepared.turn
            if turn is None:
                raise ValueError("Mission synthesis turn was not persisted")
            await self._link_supervisor_turn(run.id, turn, last=not first, admit=True)
            (await self.chat.start_provider_turn(prepared))
        else:
            # The last turn keeps what the chat saved; an unsent first turn saved
            # its runtime options and its subagents' runtime only on the run.
            snapshot = run.runtime_snapshot
            options = snapshot.get("runtime_options") or {}
            same_runtime = chat.harness_profile_id == run.harness_profile_id
            first_choices: dict[str, Any] = (
                {
                    "harness_reasoning_effort": options.get("reasoning_effort")
                    if same_runtime
                    else None,
                    "harness_service_tier": options.get("service_tier")
                    if same_runtime
                    else None,
                    "provider_subagent": {
                        "provider_profile_id": snapshot.get("subagent_provider_id"),
                        "model": snapshot.get("subagent_model"),
                        "max_active": run.budget.max_concurrency,
                    },
                }
                if first
                else {}
            )
            session, turn, harness_turn = await self.harness.prepare_chat(
                engagement_id=run.engagement_id,
                profile_id=chat.harness_profile_id or "",
                model=chat.model,
                prompt=prompt,
                chat_session_id=session_id,
                harness_session_id=chat.harness_session_id,
                mcp_server_ids=run.runtime_snapshot.get("mcp_server_ids", []),
                allow_remote_mcp=cloud_confirmed,
                allow_cloud_knowledge=cloud_confirmed,
                max_tool_calls=calls_left,
                max_artifact_queries=queries_left,
                subagents_closed=not first,
                **first_choices,
            )
            # Linked first: a stop after the start would have it written twice.
            await self._link_supervisor_turn(run.id, turn, last=not first)
            (await self.harness.start_chat_turn(harness_turn.id))

    async def _link_supervisor_turn(
        self, run_id: str, turn: ChatTurn, *, last: bool, admit: bool = False
    ) -> None:
        """Name a Mission's new turn, admitting a provider's with it."""

        async with self.store.transaction(immediate=True) as transaction:
            current = await transaction.get_locked(AgentRun, run_id)
            stopping = current.status in _TERMINAL_RUNS or isinstance(
                current.metadata.get("stop_request"), dict
            )
            if not stopping:
                await transaction.update(
                    AgentRun,
                    run_id,
                    {
                        "metadata": {
                            **current.metadata,
                            **({"synthesis_started": True} if last else {}),
                            "supervisor_chat_turn_id": turn.id,
                        }
                    },
                    expected_revision=current.revision,
                )
                if admit:
                    await self.chat.provider_scheduler.enqueue(turn)
        if stopping:
            # The stop could not know this turn, so it is ended here.
            if turn.harness_turn_id:
                await self.harness.cancel_turn(
                    turn.harness_turn_id, reason="Mission stopped"
                )
            else:
                await self.chat.stop_provider_turn(turn.id)
            raise _MissionStopping(run_id)

    async def _finish(self, run: AgentRun, status: RunStatus, summary: str) -> AgentRun:
        latest = await self.store.get(AgentRun, run.id)
        if latest.status in _TERMINAL_RUNS:
            return latest
        tokens, cost, calls, artifact_queries = await self._usage(
            latest,
            (await self._children(str(latest.metadata["supervisor_chat_session_id"]))),
        )
        updated, _ = await self.store.update_with_event(
            AgentRun,
            latest.id,
            {
                "status": status,
                "completed_at": utc_now(),
                "metadata": {
                    **latest.metadata,
                    "final_summary": summary[:20_000],
                    "spent_usd": cost,
                    "tokens_used": tokens,
                    "tool_calls_used": calls,
                    "artifact_queries_used": artifact_queries,
                },
            },
            expected_revision=latest.revision,
            run_id=latest.id,
            event_type=(
                "run.completed"
                if status == RunStatus.COMPLETE
                else "run.cancelled"
                if status == RunStatus.CANCELLED
                else "run.failed"
            ),
            event_payload={"summary": summary[:20_000]},
            actor_id="system",
            idempotency_key="delegated:finished",
        )
        return updated

    async def stop(
        self, run_id: str, *, reason: str, status: RunStatus = RunStatus.CANCELLED
    ) -> AgentRun:
        """Stop the Mission's children and supervisor turn, then finish the run.

        The first stop request is saved on the run before any work is
        stopped. The run's watcher notices the stopped supervisor turn and
        stops the run too; it adopts that saved request, so the operator's
        reason and status are the ones recorded, not "response stopped".
        The watcher's own bookkeeping may save the run and its tasks while
        this stop syncs them; the sync and finish are then decided again on
        the newest records. Children and turns are never stopped twice.
        """

        def request_stop(latest: AgentRun) -> dict[str, Any] | None:
            if latest.status in _TERMINAL_RUNS or isinstance(
                latest.metadata.get("stop_request"), dict
            ):
                return None
            return {
                "metadata": {
                    **latest.metadata,
                    "stop_request": {"reason": reason, "status": status.value},
                }
            }

        run = await revise_latest(self.store, AgentRun, run_id, request_stop)
        if run.status in _TERMINAL_RUNS:
            return run
        requested = run.metadata["stop_request"]
        reason = str(requested.get("reason") or reason)
        status = RunStatus(requested.get("status") or status.value)
        for child, _ in reversed(
            (await self._children(str(run.metadata["supervisor_chat_session_id"])))
        ):
            if child.status == ChatSubagentStatus.RUNNING:
                await self.chat.subagents.stop(child.id, reason=reason)
        turn = await self.store.get(
            ChatTurn, str(run.metadata["supervisor_chat_turn_id"])
        )
        if turn.status not in _TERMINAL_TURNS or core_still_resumes(turn):
            # An interrupted turn Core would resume is stopped too, or it would
            # run on without its Mission.
            if run.backend == RunBackend.HARNESS and turn.harness_turn_id:
                await self.harness.cancel_turn(turn.harness_turn_id, reason=reason)
            else:
                await self.chat.stop_provider_turn(turn.id)
        for attempt in range(1, REVISE_ATTEMPTS + 1):
            latest = await self.store.get(AgentRun, run_id)
            if latest.status in _TERMINAL_RUNS:
                return latest
            try:
                (await self._sync(latest))
                return await self._finish(latest, status, reason)
            except RevisionConflict:
                # diagnostic-expected: the watcher saved the run or a task
                # first; sync and finish again on the newest records.
                if attempt == REVISE_ATTEMPTS:
                    raise
        raise RevisionConflict("Mission kept changing while it was stopped")
