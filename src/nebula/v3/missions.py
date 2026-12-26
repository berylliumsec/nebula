"""Bounded API-facing lifecycle for analysis-only Nebula missions."""

from __future__ import annotations

from .runtime_holds import routable
from .project_hold_gate import ProjectHoldConflict, active_hold, held_detail
from .async_utils import finish_cleanup, MaybeAsync, call_async

from typing import AsyncIterator

from .host_load import HostLoadGate
from .host_admission import save_host_wait

from .diagnostics import (
    create_diagnostic_task,
    gather_diagnostic,
    record_caught_exception,
)

import asyncio
import re
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .browser_automation import BrowserAutonomyRequestModel
from .context import default_output_tokens
from .mission_recurrence import (
    RECURRENCE_PENDING,
    active_series_runs,
    clear_recurrence_failure,
    next_occurrence_id,
    next_occurrence_time,
    record_recurrence_failure,
    record_series_end,
    recurrence_stalled,
)
from .domain import (
    AgentAttempt,
    AgentRun,
    Approval,
    ApprovalStatus,
    Engagement,
    McpApprovalMode,
    ProjectHold,
    ProviderProfile,
    RiskClass,
    RunBudget,
    RunBackend,
    RunStatus,
    ScopePolicy,
    Task,
    TaskStatus,
    ToolCall,
    ToolCallStatus,
    utc_now,
)
from .orchestration import (
    LatestCheckpointSqliteSaver,
    MissionNotCheckpointed,
    MissionRuntime,
    MissionPlan,
    ModelSpecialist,
    PlannedTask,
    Specialist,
    SpecialistResult,
    SpecialistRole,
    StaticSupervisor,
    Supervisor,
    sqlite_mission_runtime,
)
from .providers import ModelProvider, ProviderError, provider_from_profile
from .privacy import ProviderPrivacyViolation, validate_engagement_provider_privacy
from .mcp import McpProbeError, mcp_tool_runtime_name, resolve_mcp_profiles
from .storage import (
    REVISE_ATTEMPTS,
    ConflictError,
    CorruptRecordError,
    NebulaStore,
    NotFoundError,
    revise_latest,
)

MAX_API_MISSION_TOKENS = 200_000
MAX_API_MISSION_COST_USD = 100.0
MAX_API_MISSION_RETRIES = 2
# A scheduled occurrence that fires at capacity re-checks this often. The run
# stays QUEUED (and cancellable) rather than running past the concurrency cap.
SCHEDULED_CAPACITY_RETRY_SECONDS = 5.0
# A due run waiting for a project hold's release checks for it this often.
HELD_MISSION_RECHECK_SECONDS = 5.0

# Who the runtime records as having cancelled an approval, not an operator.
MISSION_RUNTIME_ACTOR = "mission-runtime"

_TERMINAL_RUN_STATUSES = {
    RunStatus.COMPLETE,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
    RunStatus.INTERRUPTED,
}
# Runs nothing resumes. An INTERRUPTED run is terminal for the operator but
# still continues from its checkpoint once its effects are reconciled.
_FINISHED_RUN_STATUSES = {
    RunStatus.COMPLETE,
    RunStatus.FAILED,
    RunStatus.CANCELLED,
}
_TERMINAL_TASK_STATUSES = {
    TaskStatus.COMPLETE,
    TaskStatus.BLOCKED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
}


class MissionServiceError(RuntimeError):
    """Base class for operator-safe lifecycle errors."""


class MissionConfigurationError(MissionServiceError):
    """The requested provider, model, or budget is not configured safely."""


class MissionCapacityError(MissionServiceError):
    """The local Core has reached its bounded background mission capacity."""


class MissionStateError(MissionServiceError):
    """The requested lifecycle transition is not valid for the durable run."""


class MissionPausing(MissionStateError):
    """The Mission's worker is still pausing; it applies a saved decision itself."""


class MissionServiceUnavailable(MissionServiceError):
    """The local mission service cannot accept work."""


class ExplicitStageSupervisor(StaticSupervisor):
    """Turn an operator-authored stage list into a durable sequential graph."""

    def __init__(self, stages: list[dict[str, str]]) -> None:
        self.stages = stages

    async def plan(
        self, objective: str, context: Mapping[str, object], budget: RunBudget
    ) -> MissionPlan:
        del context, budget
        tasks: list[PlannedTask] = []
        previous: list[str] = []
        for stage in self.stages:
            task = PlannedTask(
                role=SpecialistRole.SCOPE_PLANNING,
                title=stage["title"],
                instructions=(
                    f"Overall mission objective: {objective}\n"
                    f"Current stage objective: {stage['objective']}"
                ),
                depends_on=previous,
                risk_class=RiskClass.LOCAL_READ,
            )
            tasks.append(task)
            previous = [task.id]
        return MissionPlan(
            summary="Execute the operator-authored mission stages in order",
            rationale="Stage boundaries and ordering were explicitly selected by the operator.",
            tasks=tasks,
        )

    async def synthesize(
        self,
        objective: str,
        plan: MissionPlan,
        results: Mapping[str, SpecialistResult],
    ) -> str:
        sections = ["## Mission result", objective]
        by_id = {task.id: task for task in plan.tasks}
        for task_id, result in results.items():
            task = by_id.get(task_id)
            sections.extend([f"### {task.title if task else 'Stage'}", result.summary])
        return "\n\n".join(item for item in sections if item)


ProviderFactory = Callable[[ProviderProfile], ModelProvider]
RuntimeFactory = Callable[..., AbstractAsyncContextManager[MissionRuntime]]


@dataclass(frozen=True)
class MissionComponents:
    """Fully validated runtime capabilities for one durable mission."""

    supervisor: Supervisor
    specialists: Mapping[SpecialistRole, Specialist]
    context: dict[str, object] = field(default_factory=dict)


ToolComponentsFactory = MaybeAsync[[AgentRun, ModelProvider], MissionComponents]


def default_checkpoint_path(store: NebulaStore) -> Path | None:
    """Keep local mission checkpoints beside the authoritative SQLite database."""

    if store.database.engine.dialect.name != "sqlite":
        return None
    database_path = store.database.engine.url.database
    if not database_path or database_path == ":memory:":
        return None
    return (
        Path(database_path).expanduser().resolve().with_name("mission-checkpoints.db")
    )


class MissionService:
    """Own tracked background missions and make every transition durable."""

    def __init__(
        self,
        store: NebulaStore,
        *,
        checkpoint_path: str | Path | None = None,
        provider_factory: ProviderFactory = provider_from_profile,
        runtime_factory: RuntimeFactory = sqlite_mission_runtime,
        tool_components_factory: ToolComponentsFactory | None = None,
        browser_automation_service: Any | None = None,
        max_active_missions: int = 4,
        cancellation_timeout_seconds: float = 5.0,
    ) -> None:
        if max_active_missions < 1:
            raise ValueError("max_active_missions must be positive")
        if cancellation_timeout_seconds <= 0:
            raise ValueError("cancellation_timeout_seconds must be positive")
        self.store = store
        self.host_load: HostLoadGate | None = None
        self.checkpoint_path = (
            Path(checkpoint_path).expanduser().resolve()
            if checkpoint_path is not None
            else default_checkpoint_path(store)
        )
        self.provider_factory = provider_factory
        self.runtime_factory = runtime_factory
        self.tool_components_factory = tool_components_factory
        self.browser_automation_service = browser_automation_service
        self.max_active_missions = max_active_missions
        self.cancellation_timeout_seconds = cancellation_timeout_seconds
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._scheduled_tasks: dict[str, asyncio.Task[None]] = {}
        # Runs still sleeping until their time or a hold's release. _scheduled_tasks
        # also holds starting, recovering and capacity-waiting runs; only
        # these have run nothing and live wholly in SQL.
        self._sleeping_schedules: set[str] = set()
        self._cancel_reasons: dict[str, tuple[str, str]] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def active_run_ids(self) -> frozenset[str]:
        return frozenset(self._tasks)

    def restorable_handles(self) -> dict[str, set[str]]:
        """Resident entries a later project owner restores from SQL alone.

        A scheduled occurrence still sleeping has run nothing: its run stays
        queued with ``scheduled_for`` and startup re-arms it on the new owner.
        If the timer wakes on the source after transfer, every source
        transaction is fenced, so only the new owner can start the run.
        """

        return {
            "_scheduled_tasks": {
                run_id
                for run_id in self._sleeping_schedules
                if run_id in self._scheduled_tasks
                and not self._scheduled_tasks[run_id].done()
            }
        }

    async def startup(self) -> None:
        """Reclaim stale API missions from their last durable checkpoint."""

        async with self._lock:
            if self._closed:
                raise MissionServiceUnavailable("mission service is shut down")
            self._discard_finished_tasks()
            owned_run_ids = set(self._tasks)

        stalled_series: list[AgentRun] = []
        failed_series: list[str] = []
        recoveries: list[AgentRun] = []
        # Only readable runs: one unreadable row must not keep Core from
        # starting and recovering the others.
        async for run in self.store.iter_readable_entities(AgentRun):
            if run.backend != RunBackend.NATIVE:
                continue
            if run.metadata.get("supervisor_mode") == "conversation":
                # Its chat turn and children have a separate durable recovery
                # owner; the fixed-plan MissionRuntime must not replay it.
                continue
            if run.metadata.get("origin") == "api" and recurrence_stalled(run):
                stalled_series.append(run)
                continue
            if run.status == RunStatus.FAILED and run.metadata.get(RECURRENCE_PENDING):
                failed_series.append(run.id)
                continue
            if (
                run.metadata.get("origin") == "api"
                and run.id not in owned_run_ids
                and await self._never_started(run)
            ):
                # A run without a schedule is due now, and waits for capacity
                # like a schedule that came due.
                scheduled_for = run.metadata.get("scheduled_for")
                due = (
                    datetime.fromisoformat(scheduled_for)
                    if isinstance(scheduled_for, str)
                    else run.created_at
                )
                try:
                    profile = await self.store.get(
                        ProviderProfile, run.supervisor_provider_id or ""
                    )
                    provider = self.provider_factory(profile)
                    task = create_diagnostic_task(
                        self._scheduled_execute(run.id, provider, due),
                        feature="missions",
                        event_code="missions.scheduled",
                        failure_message="A queued Mission failed before start.",
                        name=f"nebula-scheduled-mission-{run.id}",
                    )
                    self._scheduled_tasks[run.id] = task
                    continue
                except Exception as exc:
                    # diagnostic-expected: the durable run is finalized with the safe failure.
                    (
                        await self._finalize_failed(
                            run.id,
                            f"queued mission could not be restored: {self._safe_error(exc)}",
                        )
                    )
                    failed_series.append(run.id)
                    continue
            if (
                run.id in owned_run_ids
                or (
                    run.status in _TERMINAL_RUN_STATUSES
                    and run.status != RunStatus.INTERRUPTED
                )
                or run.metadata.get("origin") != "api"
            ):
                continue
            try:
                reconciled = await self._reconcile_interrupted_run(run.id)
            except Exception as exc:
                # One run whose records cannot be read must not keep Core from
                # starting or the other runs from recovering.
                record_caught_exception(
                    "missions",
                    "missions.restart_recovery.reconcile_failed",
                    "An interrupted Mission could not be reconciled at startup.",
                    exc,
                    stage="startup-recovery",
                )
                continue
            # A run the operator had asked to stop is finalized as
            # cancelled by reconciliation; only a still-active run needs a
            # recovery worker.
            if reconciled.status not in _TERMINAL_RUN_STATUSES:
                recoveries.append(reconciled)
        await self._discard_finished_checkpoints()
        for run in recoveries:
            try:
                profile = await self.store.get(
                    ProviderProfile, run.supervisor_provider_id or ""
                )
                provider = self.provider_factory(profile)
                task = create_diagnostic_task(
                    self._scheduled_recover(run.id, provider),
                    feature="missions",
                    event_code="missions.restart_recovery",
                    failure_message="Automatic Mission restart recovery stopped unexpectedly.",
                    name=f"nebula-mission-recovery-{run.id}",
                )
                self._scheduled_tasks[run.id] = task
            except Exception as exc:
                record_caught_exception(
                    "missions",
                    "missions.restart_recovery.schedule_failed",
                    "Automatic Mission restart recovery could not be scheduled.",
                    exc,
                    stage="startup-recovery",
                )
                latest = await self.store.get(AgentRun, run.id)
                if latest.status not in _TERMINAL_RUN_STATUSES:
                    (
                        await self._finalize_failed(
                            latest.id,
                            f"automatic restart recovery could not start: {self._safe_error(exc)}",
                        )
                    )
                    failed_series.append(latest.id)
        for run_id in failed_series:
            await self._record_series_end(run_id)
        for run in stalled_series:
            # The previous Core could not schedule the next occurrence (capacity,
            # configuration, or a missing profile), or stopped first. Retry now
            # that the series owner is known to be idle; a persistent failure
            # is recorded again.
            series_id = str(run.metadata.get("series_id") or run.id)
            if await active_series_runs(self.store, series_id, exclude_run_id=run.id):
                continue
            try:
                await self._schedule_recurrence(run)
            except Exception as exc:
                record_caught_exception(
                    "missions",
                    "missions.recurrence.startup_retry_failed",
                    "A stalled recurring mission series could not be retried at startup.",
                    exc,
                    stage="startup",
                )

    async def start_mission(
        self,
        *,
        engagement_id: str,
        name: str | None = None,
        objective: str,
        provider_id: str,
        model: str,
        budget: RunBudget,
        stages: list[dict[str, str]] | None = None,
        scheduled_for: datetime | None = None,
        repeat_interval_seconds: int | None = None,
        retry_of_run_id: str | None = None,
        recurrence_of_run_id: str | None = None,
        series_id: str | None = None,
        tool_names: list[str] | None = None,
        mcp_server_ids: list[str] | None = None,
        allow_cloud_tool_results: bool = False,
        browser_autonomy: Any | None = None,
        actor_id: str = "system",
        run_id: str | None = None,
    ) -> AgentRun:
        """Validate, queue, and schedule one explicit analysis-only mission.

        ``run_id`` names a run only one caller may create, as the next
        occurrence of a series is; the others get the run that was saved.
        """

        if scheduled_for is None or scheduled_for <= utc_now():
            # A Mission that would start now is refused; a future occurrence
            # is saved and waits for the release when it comes due.
            hold = await active_hold(self.store, engagement_id)
            if hold is not None:
                raise ProjectHoldConflict(held_detail(hold))
        clean_objective = objective.strip()
        clean_provider_id = provider_id.strip()
        clean_model = model.strip()
        selected_tools = list(dict.fromkeys(tool_names or ()))
        selected_stages = [
            {"title": item["title"].strip(), "objective": item["objective"].strip()}
            for item in (stages or [])
            if item.get("title", "").strip() and item.get("objective", "").strip()
        ]
        if scheduled_for is not None and scheduled_for.tzinfo is None:
            raise MissionConfigurationError(
                "scheduled mission time must include a timezone"
            )
        if repeat_interval_seconds is not None and repeat_interval_seconds < 3_600:
            raise MissionConfigurationError(
                "repeating missions must be at least one hour apart"
            )
        engagement = await self.store.get(Engagement, engagement_id)
        scope = (
            (await self.store.get(ScopePolicy, engagement.scope_policy_id))
            if engagement.scope_policy_id
            else ScopePolicy(engagement_id=engagement.id)
        )
        try:
            mcp_profiles = await resolve_mcp_profiles(
                self.store,
                list(dict.fromkeys(mcp_server_ids or ())),
                bypass_permissions=scope.bypass_permissions,
                engagement_id=engagement_id,
            )
        except (McpProbeError, ValueError) as exc:
            raise MissionConfigurationError(str(exc)) from exc
        selected_mcp_tools = [
            mcp_tool_runtime_name(profile.id, tool.name)
            for profile in mcp_profiles
            for tool in profile.capabilities.tools
            if (not profile.enabled_tools or tool.name in profile.enabled_tools)
            and tool.name not in profile.disabled_tools
            and (
                scope.bypass_permissions
                or profile.tool_overrides.get(tool.name) != McpApprovalMode.DENY
            )
        ]
        selected_action_tools = [*selected_tools, *selected_mcp_tools]
        if not clean_objective:
            raise MissionConfigurationError("mission objective cannot be empty")
        if not clean_provider_id or not clean_model:
            raise MissionConfigurationError(
                "missions require an explicit provider and model"
            )
        if any(
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z][a-z0-9_.-]{1,127}", name)
            for name in selected_tools
        ):
            raise MissionConfigurationError("mission tool names are invalid")
        self._validate_budget(budget, tool_names=selected_action_tools)
        if self.checkpoint_path is None:
            raise MissionServiceUnavailable(
                "API missions require a file-backed local SQLite checkpoint store"
            )

        profile = await self.store.get(ProviderProfile, clean_provider_id)
        # Standing profile consent stands in for the per-mission confirmation.
        allow_cloud_tool_results = (
            allow_cloud_tool_results or profile.privacy.auto_share_tool_results
        )
        if not routable(profile):
            raise MissionConfigurationError(
                f"provider profile {clean_provider_id!r} is disabled"
            )
        if profile.model_allowlist and clean_model not in profile.model_allowlist:
            raise MissionConfigurationError(
                f"model {clean_model!r} is outside the provider profile allowlist"
            )
        try:
            provider = self.provider_factory(profile)
        except (ProviderError, ValueError) as exc:
            record_caught_exception(
                "missions",
                "missions.missions.caught_failure_001",
                "A handled missions operation raised an exception.",
                exc,
                stage="missions",
            )
            raise MissionConfigurationError(str(exc)) from exc
        if provider.config.id != profile.id:
            raise MissionConfigurationError(
                "provider runtime identity does not match the selected profile"
            )
        if not provider.config.enabled:
            raise MissionConfigurationError(
                f"provider profile {clean_provider_id!r} is disabled"
            )
        if selected_action_tools:
            if not profile.tools_verified_for(clean_model):
                raise MissionConfigurationError(
                    "executable missions require reliable strict structured tool calling "
                    "and successful verification for "
                    f"the exact selected model {clean_model!r}"
                )
            if not engagement.scope_policy_id:
                raise MissionConfigurationError(
                    "executable missions require an engagement scope policy"
                )
            scope = await self.store.get(ScopePolicy, engagement.scope_policy_id)
            if scope.engagement_id != engagement.id:
                raise MissionConfigurationError(
                    "engagement scope policy ownership is inconsistent"
                )
            if budget.max_concurrency > scope.max_concurrency:
                raise MissionConfigurationError(
                    "mission concurrency exceeds the engagement scope policy"
                )
        try:
            (
                await validate_engagement_provider_privacy(
                    self.store, engagement, provider
                )
            )
        except ProviderPrivacyViolation as exc:
            record_caught_exception(
                "missions",
                "missions.missions.caught_failure_002",
                "A handled missions operation raised an exception.",
                exc,
                stage="missions",
            )
            raise MissionConfigurationError(str(exc)) from exc
        if mcp_profiles and not provider.config.local:
            if not profile.privacy.permits_sensitive_data:
                raise MissionConfigurationError(
                    "provider profile does not permit MCP result transfer"
                )
            if not allow_cloud_tool_results:
                raise MissionConfigurationError(
                    "cloud MCP result transfer requires explicit confirmation"
                )

        run = AgentRun(
            id=run_id or str(uuid4()),
            engagement_id=engagement_id,
            objective=clean_objective,
            status=RunStatus.QUEUED,
            supervisor_provider_id=profile.id,
            supervisor_model=clean_model,
            budget=budget,
            runtime_snapshot={
                "mcp_server_ids": [item.id for item in mcp_profiles],
                "mcp_snapshot": [item.model_dump(mode="json") for item in mcp_profiles],
                "remote_mcp_confirmed": allow_cloud_tool_results,
            },
            metadata={
                "name": name.strip() if name and name.strip() else clean_objective,
                "analysis_only": not selected_action_tools,
                "origin": "api",
                **({"stages": selected_stages} if selected_stages else {}),
                **(
                    {"scheduled_for": scheduled_for.isoformat()}
                    if scheduled_for
                    else {}
                ),
                **(
                    {
                        "repeat_interval_seconds": repeat_interval_seconds,
                        RECURRENCE_PENDING: True,
                    }
                    if repeat_interval_seconds
                    else {}
                ),
                **({"retry_of_run_id": retry_of_run_id} if retry_of_run_id else {}),
                **(
                    {"recurrence_of_run_id": recurrence_of_run_id}
                    if recurrence_of_run_id
                    else {}
                ),
                **({"series_id": series_id} if series_id else {}),
                **(
                    {
                        "tool_names": selected_action_tools,
                        "command_tool_names": selected_tools,
                        "mcp_tool_names": selected_mcp_tools,
                    }
                    if selected_action_tools
                    else {}
                ),
                **(
                    {
                        "browser_autonomy": (
                            browser_autonomy.model_dump(mode="json")
                            if hasattr(browser_autonomy, "model_dump")
                            else dict(browser_autonomy)
                        )
                    }
                    if browser_autonomy is not None
                    else {}
                ),
            },
        )
        if selected_action_tools:
            if self.tool_components_factory is None:
                raise MissionServiceUnavailable(
                    "tool mission runtime is not configured"
                )
            try:
                # Build the locked registry before persistence so arbitrary
                # capability names and unavailable runners fail as explicit
                # configuration errors rather than queued background work.
                await call_async(self.tool_components_factory, run, provider)
            except MissionServiceError as caught_error:
                record_caught_exception(
                    "missions",
                    "missions.missions.caught_failure_003",
                    "A handled missions operation raised an exception.",
                    caught_error,
                    stage="missions",
                )
                raise
            except Exception as exc:
                record_caught_exception(
                    "missions",
                    "missions.missions.caught_failure_004",
                    "A handled missions operation raised an exception.",
                    exc,
                    stage="missions",
                )
                raise MissionConfigurationError(
                    f"tool mission preflight failed: {self._safe_error(exc)}"
                ) from exc

        async with self._lock:
            if self._closed:
                raise MissionServiceUnavailable("mission service is shutting down")
            self._discard_finished_tasks()
            # A mission for later uses no capacity now, and waits for it when
            # due (_scheduled_execute). Refusing it here would end a series.
            if (scheduled_for is None or scheduled_for <= utc_now()) and len(
                self._tasks
            ) >= self.max_active_missions:
                raise MissionCapacityError(
                    "local mission concurrency limit has been reached"
                )
            try:
                run, _ = await self.store.create_with_event(
                    run,
                    run_id=run.id,
                    event_type="run.queued",
                    project_workspace_binding=(
                        engagement.id,
                        engagement.workspace_path,
                    ),
                    event_payload={
                        "objective": clean_objective,
                        "provider_id": profile.id,
                        "model": clean_model,
                        "budget": budget.model_dump(mode="json"),
                        "analysis_only": not selected_action_tools,
                        **(
                            {
                                "tool_names": selected_action_tools,
                                "command_tool_names": selected_tools,
                                "mcp_server_ids": [item.id for item in mcp_profiles],
                            }
                            if selected_action_tools
                            else {}
                        ),
                    },
                    actor_id=actor_id,
                    idempotency_key="run:queued",
                )
            except ConflictError:
                if run_id is None:
                    raise
                # diagnostic-expected: another worker saved this occurrence
                # first and owns its lease and timer.
                try:
                    return await self.store.get(AgentRun, run_id)
                except (
                    NotFoundError
                ):  # diagnostic-expected: the conflict was not about this run
                    pass
                raise
            if browser_autonomy is not None:
                if self.browser_automation_service is None:
                    raise MissionServiceUnavailable(
                        "browser automation runtime is not configured"
                    )
                try:
                    await self.browser_automation_service.create_lease(
                        run.id,
                        engagement_id,
                        browser_autonomy,
                        actor_id,
                        # The approved duration covers the run, not its wait.
                        starts_at=scheduled_for or utc_now(),
                    )
                except Exception as exc:
                    (
                        await self._finalize_failed(
                            run.id,
                            f"browser automation lease could not be created: {self._safe_error(exc)}",
                        )
                    )
                    raise MissionConfigurationError(
                        f"browser automation lease could not be created: {self._safe_error(exc)}"
                    ) from exc
            if scheduled_for is not None and scheduled_for > utc_now():
                task = create_diagnostic_task(
                    self._scheduled_execute(run.id, provider, scheduled_for),
                    feature="missions",
                    event_code="missions.scheduled",
                    failure_message="A scheduled Mission failed before start.",
                    name=f"nebula-scheduled-mission-{run.id}",
                )
                self._scheduled_tasks[run.id] = task
            else:
                task = create_diagnostic_task(
                    self._execute(run, provider),
                    feature="missions",
                    event_code="missions.run",
                    failure_message="A mission background task stopped unexpectedly.",
                    name=f"nebula-mission-{run.id}",
                )
                self._scheduled_tasks[run.id] = task
            return run

    async def _scheduled_execute(
        self, run_id: str, provider: ModelProvider, scheduled_for: datetime
    ) -> None:
        try:
            delay = max(0.0, (scheduled_for - utc_now()).total_seconds())
            if delay:
                self._sleeping_schedules.add(run_id)
                try:
                    await asyncio.sleep(delay)
                finally:
                    # Cleared before the first read after waking: from here
                    # the timer may start the run and pins its project again.
                    self._sleeping_schedules.discard(run_id)
            run = await self.store.get(AgentRun, run_id)
            if run.status != RunStatus.QUEUED or self._closed:
                return
            series_id = str(run.metadata.get("series_id") or "")
            if series_id:
                active = await active_series_runs(
                    self.store, series_id, exclude_run_id=run.id
                )
                if active:
                    (
                        await self._finalize_cancelled(
                            run_id,
                            "Skipped because the previous occurrence is still active.",
                            "system",
                        )
                    )
                    latest = await self.store.get(AgentRun, run_id)
                    (
                        await self.store.update(
                            AgentRun,
                            latest.id,
                            {
                                "metadata": {
                                    **latest.metadata,
                                    "skipped": True,
                                    "skip_reason": "previous occurrence is still active",
                                }
                            },
                            expected_revision=latest.revision,
                        )
                    )
                    return
            deferred = False
            while True:
                async with self._lock:
                    if self._closed:
                        return
                    self._discard_finished_tasks()
                    if len(self._tasks) < self.max_active_missions:
                        self._scheduled_tasks.pop(run_id, None)
                        self._tasks[run_id] = asyncio.current_task()  # type: ignore[assignment]
                        break
                # Scheduled occurrences are not counted against the cap while
                # they sleep, so the cap must be enforced when they fire.
                if not deferred:
                    deferred = True
                    (await self._record_capacity_deferral(run_id))
                await asyncio.sleep(SCHEDULED_CAPACITY_RETRY_SECONDS)
                run = await self.store.get(AgentRun, run_id)
                if run.status != RunStatus.QUEUED or self._closed:
                    return
            await self._execute(run, provider)
        except asyncio.CancelledError:
            # diagnostic-expected: cancellation is translated into durable mission state below.
            if not self._closed:
                latest = await self.store.get(AgentRun, run_id)
                if latest.status == RunStatus.CANCELLING:
                    reason, actor = self._cancel_reasons.get(
                        run_id, ("Stopped before scheduled start", "operator")
                    )
                    (await self._finalize_cancelled(run_id, reason, actor))
            return
        finally:
            self._scheduled_tasks.pop(run_id, None)

    async def stop_mission(
        self,
        run_id: str,
        *,
        reason: str = "Stopped by operator",
        actor_id: str = "system",
    ) -> AgentRun:
        """Cancel actual work or durably cancel a dormant non-terminal run."""

        clean_reason = reason.strip() or "Stopped by operator"
        run = await self.store.get(AgentRun, run_id)
        if run.status in _TERMINAL_RUN_STATUSES:
            raise MissionStateError(
                f"run {run.id} is already terminal ({run.status.value})"
            )
        await self._revoke_browser_control(run.id, clean_reason, actor_id)
        async with self._lock:
            task = self._tasks.get(run.id) or self._scheduled_tasks.get(run.id)
        if (task is None or task.done()) and run.metadata.get("origin") != "api":
            raise MissionStateError(
                "run is not owned by this API mission service; cancellation "
                "cannot be confirmed"
            )
        # The mission's own task keeps saving the run (status, dispatch
        # counters) while Stop is requested. The stop request is saved on the
        # run's newest revision, so that bookkeeping never loses the Stop and
        # leaves the mission running to completion.
        for attempt in range(1, REVISE_ATTEMPTS + 1):
            if run.status == RunStatus.CANCELLING:
                break
            try:
                run, _ = await self.store.update_with_event(
                    AgentRun,
                    run.id,
                    {"status": RunStatus.CANCELLING},
                    expected_revision=run.revision,
                    run_id=run.id,
                    event_type="run.stop_requested",
                    event_payload={"reason": clean_reason},
                    actor_id=actor_id,
                    idempotency_key="run:stop_requested",
                )
                break
            except ConflictError as exc:
                latest = await self.store.get(AgentRun, run.id)
                if latest.status in _TERMINAL_RUN_STATUSES:
                    raise MissionStateError(
                        f"run {run.id} is already terminal ({latest.status.value})"
                    ) from exc
                if latest.revision != run.revision and attempt < REVISE_ATTEMPTS:
                    # diagnostic-expected: request Stop again on the newest run.
                    run = latest
                    continue
                record_caught_exception(
                    "missions",
                    "missions.missions.caught_failure_005",
                    "A handled missions operation raised an exception.",
                    exc,
                    stage="missions",
                )
                raise

        async with self._lock:
            task = self._tasks.get(run.id) or self._scheduled_tasks.get(run.id)
            if task is not None and not task.done():
                self._cancel_reasons[run.id] = (clean_reason, actor_id)
                task.cancel()

        if task is None or task.done():
            cancelled = await self._finalize_cancelled(run.id, clean_reason, actor_id)
            await self._discard_finished_checkpoints([run.id])
            return cancelled
        try:
            await asyncio.wait_for(
                asyncio.shield(task), timeout=self.cancellation_timeout_seconds
            )
        except asyncio.CancelledError:
            # diagnostic-expected: operator cancellation is finalized as the requested state.
            return await self._finalize_cancelled(run.id, clean_reason, actor_id)
        except asyncio.TimeoutError as caught_error:
            # CANCELLING is truthful while a provider ignores cancellation.
            record_caught_exception(
                "missions",
                "missions.missions.caught_failure_006",
                "A handled missions operation raised an exception.",
                caught_error,
                stage="missions",
            )
            return await self.store.get(AgentRun, run.id)
        return await self.store.get(AgentRun, run.id)

    async def deliver_decision(self, approval: Approval, *, actor_id: str) -> None:
        """Resume the run a saved decision was made for, unless its worker does.

        The worker that pauses a run reads the approval again once the pause
        is saved, so either side may see the decision first. Only one resumes.
        """

        try:
            await self.resume_after_approval(approval, actor_id=actor_id)
        except (
            MissionPausing
        ):  # diagnostic-expected: the pausing worker reads the saved decision next
            return
        except ProjectHoldConflict:
            raise
        except (MissionStateError, ConflictError):
            if await self.approval_resume_pending(approval):
                raise
            # diagnostic-expected: the worker already resumed it.

    async def _resume_if_decided(self, run_id: str, approval_id: str | None) -> None:
        """Apply a decision saved while the run was still pausing on it.

        The decision route resumes only a run it finds waiting. One decided
        while the run was recovering, or between its interrupt and the saved
        pause, has no other caller. Called after the worker released the run.
        """

        if approval_id is None or self._closed:
            return
        try:
            approval = await self.store.get(Approval, approval_id)
            run = await self.store.get(AgentRun, run_id)
            if run.status != RunStatus.WAITING_APPROVAL:
                return
            actor = approval.decided_by or "system"
            if approval.status == ApprovalStatus.CANCELLED:
                if actor != MISSION_RUNTIME_ACTOR:
                    await self.stop_mission(
                        run_id,
                        reason=approval.decision_note
                        or "Stopped from an approval decision",
                        actor_id=actor,
                    )
            elif approval.status in {
                ApprovalStatus.APPROVED,
                ApprovalStatus.EDITED,
                ApprovalStatus.REJECTED,
            }:
                await self.resume_after_approval(
                    approval, actor_id=actor, interrupted_again=True
                )
        except (
            MissionStateError,
            MissionServiceUnavailable,
            ConflictError,
            NotFoundError,
        ):  # diagnostic-expected: the decision route resumed it first, or a hold or shutdown keeps it waiting
            return
        except Exception as exc:
            # The run keeps waiting; posting the same decision again resumes it.
            record_caught_exception(
                "missions",
                "missions.approval.resume_after_pause_failed",
                "A Mission could not resume from a decision saved while it paused.",
                exc,
                stage="approval-resume",
            )

    @staticmethod
    def _interrupted_approval_id(state: Any) -> str | None:
        """The approval a paused graph is waiting on."""

        for item in state.get("__interrupt__") or ():
            value = getattr(item, "value", None)
            card = value.get("approval") if isinstance(value, dict) else None
            if isinstance(card, dict) and isinstance(card.get("id"), str):
                return card["id"]
        return None

    async def resume_after_approval(
        self,
        approval: Approval,
        *,
        actor_id: str = "system",
        interrupted_again: bool = False,
    ) -> AgentRun:
        """Resume the durable graph using only the persisted operator decision.

        ``interrupted_again`` is set by the worker whose graph has just paused
        on this approval. That proves an earlier resume was never consumed
        (Core stopped first), so its event does not refuse this one.
        """

        if approval.status not in {
            ApprovalStatus.APPROVED,
            ApprovalStatus.EDITED,
            ApprovalStatus.REJECTED,
            ApprovalStatus.CANCELLED,
        }:
            raise MissionStateError("approval does not contain a terminal decision")
        run = await self.store.get(AgentRun, approval.run_id)
        if run.status != RunStatus.WAITING_APPROVAL:
            raise MissionStateError(
                f"run {run.id} is not waiting for approval ({run.status.value})"
            )
        if not run.supervisor_provider_id:
            raise MissionStateError("approval run has no provider profile")
        hold = await active_hold(
            self.store,
            run.engagement_id,
            run.metadata.get("supervisor_chat_session_id"),
        )
        if hold is not None:
            # The decision stays recorded; posting it again after the hold
            # is released resumes the Mission.
            raise ProjectHoldConflict(held_detail(hold))
        resume_key = f"run:{run.id}:approval:{approval.id}:resume"
        if await self._approval_resume_recorded(run.id, approval.id):
            if not interrupted_again:
                raise MissionStateError(
                    f"approval {approval.id} already resumed run {run.id}"
                )
            resume_key = f"{resume_key}:{run.revision}"
        profile = await self.store.get(ProviderProfile, run.supervisor_provider_id)
        provider = self.provider_factory(profile)
        response: dict[str, object] = {
            "approval_id": approval.id,
            "status": approval.status.value,
            "decided_by": approval.decided_by,
            "decided_at": (
                approval.decided_at.isoformat() if approval.decided_at else None
            ),
        }
        async with self._lock:
            if self._closed:
                raise MissionServiceUnavailable("mission service is shutting down")
            self._discard_finished_tasks()
            if run.id in self._tasks:
                raise MissionPausing("mission already has active work")
            # A waiting run already holds its logical slot: it was admitted
            # under the cap when it started. Refusing the resume here would
            # strand a run whose operator decision is already durable.
            resumed, _ = await self.store.update_with_event(
                AgentRun,
                run.id,
                {
                    "status": RunStatus.RUNNING,
                    "metadata": {**run.metadata, "waiting_approval": False},
                },
                expected_revision=run.revision,
                run_id=run.id,
                event_type="run.approval_resume_queued",
                event_payload={"approval_id": approval.id},
                actor_id=actor_id,
                idempotency_key=resume_key,
            )
            task = create_diagnostic_task(
                self._resume_execute(resumed, provider, response),
                feature="missions",
                event_code="missions.resume",
                failure_message="A resumed mission task stopped unexpectedly.",
                name=f"nebula-mission-resume-{run.id}",
            )
            self._tasks[run.id] = task
            return resumed

    async def approval_resume_pending(self, approval: Approval) -> bool:
        """True while the run still waits and this decision never resumed it."""

        run = await self.store.get(AgentRun, approval.run_id)
        if run.status != RunStatus.WAITING_APPROVAL:
            return False
        return not (await self._approval_resume_recorded(run.id, approval.id))

    async def _approval_resume_recorded(self, run_id: str, approval_id: str) -> bool:
        key = f"run:{run_id}:approval:{approval_id}:resume"
        after_sequence = 0
        while True:
            page = await self.store.replay_events(
                run_id, after_sequence=after_sequence, limit=1_000
            )
            if any(event.idempotency_key == key for event in page):
                return True
            if len(page) < 1_000:
                return False
            after_sequence = page[-1].sequence

    async def shutdown(self) -> None:
        """Stop local workers while leaving their durable runs restartable."""

        async with self._lock:
            if self._closed:
                return
            self._closed = True
            scheduled = [
                task for task in self._scheduled_tasks.values() if not task.done()
            ]
            self._scheduled_tasks.clear()
            run_ids = [
                run_id for run_id, task in self._tasks.items() if not task.done()
            ]
        for task in scheduled:
            task.cancel()
        if scheduled:
            await gather_diagnostic(
                *scheduled,
                feature="missions",
                event_code="missions.shutdown.scheduled",
                failure_message="A scheduled Mission timer did not stop cleanly.",
                stage="shutdown",
            )
        active = [self._tasks[run_id] for run_id in run_ids if run_id in self._tasks]
        for task in active:
            task.cancel()
        if active:
            await gather_diagnostic(
                *active,
                feature="missions",
                event_code="missions.shutdown.worker_stop_failed",
                failure_message="A Mission worker did not stop cleanly during Core shutdown.",
                stage="shutdown",
            )

    async def _wait_for_start(self, run_id: str) -> None:
        # Waiting tasks remain owned for cancellation/shutdown, but consume no
        # mission execution capacity until pressure and the local cap permit it.
        async def wait_unowned() -> None:
            async with self._lock:
                task = asyncio.current_task()
                if self._tasks.get(run_id) is task:
                    self._tasks.pop(run_id, None)
                self._scheduled_tasks[run_id] = task  # type: ignore[assignment]

        async def deferred(reason: str | None) -> None:
            await save_host_wait(self.store, AgentRun, run_id, reason)

        await wait_unowned()
        held = False
        while True:
            if self.host_load is not None:
                await self.host_load.wait(deferred)
            if held:
                run, hold = await self._start_hold(run_id)
                if hold is not None:
                    await deferred(held_detail(hold))
                    await self._sleep_while_held(run)
                    continue
            async with self._lock:
                if self._closed:
                    raise asyncio.CancelledError
                self._discard_finished_tasks()
                starting = len(self._tasks) < self.max_active_missions
                if starting:
                    self._scheduled_tasks.pop(run_id, None)
                    self._tasks[run_id] = asyncio.current_task()  # type: ignore[assignment]
            if starting:
                # Checked with the slot taken, so a starting run always counts
                # toward the limit. A held one gives the slot back and waits.
                _run, hold = await self._start_hold(run_id)
                if hold is None:
                    await deferred(None)
                    return
                held = True
                await wait_unowned()
                continue
            await deferred("Waiting for mission capacity")
            await asyncio.sleep(0.1)

    async def _start_hold(self, run_id: str) -> tuple[AgentRun, ProjectHold | None]:
        """The run, and the hold that keeps it from starting if there is one."""

        run = await self.store.get(AgentRun, run_id)
        if run.status != RunStatus.QUEUED:
            return run, None
        return run, await active_hold(
            self.store,
            run.engagement_id,
            run.metadata.get("supervisor_chat_session_id"),
        )

    async def _sleep_while_held(self, run: AgentRun) -> None:
        """Wait before checking the hold again, without pinning the project.

        A run that never started lives wholly in SQL while it waits, like an
        occurrence whose time has not come, so a later owner re-arms it.
        """

        if run.started_at is not None:
            await asyncio.sleep(HELD_MISSION_RECHECK_SECONDS)
            return
        self._sleeping_schedules.add(run.id)
        try:
            await asyncio.sleep(HELD_MISSION_RECHECK_SECONDS)
        finally:
            self._sleeping_schedules.discard(run.id)

    async def _execute(self, queued: AgentRun, provider: ModelProvider) -> None:
        paused_on: str | None = None
        try:
            await self._wait_for_start(queued.id)
            if await self._claim_start(queued.id) is None:
                return
            components = await self._components(queued, provider)
            await self._begin_browser_control(queued)
            assert self.checkpoint_path is not None
            async with self.runtime_factory(
                checkpoint_path=self.checkpoint_path,
                store=self.store,
                supervisor=components.supervisor,
                specialists=components.specialists,
            ) as runtime:
                try:
                    state = await runtime.start(
                        engagement_id=queued.engagement_id,
                        objective=queued.objective,
                        budget=queued.budget,
                        run_id=queued.id,
                        provider_id=queued.supervisor_provider_id,
                        model=queued.supervisor_model,
                        context=components.context,
                    )
                except asyncio.CancelledError as exc:
                    # LangGraph attaches its background-executor exit task to the
                    # cancellation. It must finish before the saver connection
                    # leaves this context or deferred checkpoint writes race a
                    # closed SQLite handle.
                    record_caught_exception(
                        "missions",
                        "missions.missions.caught_failure_007",
                        "A handled missions operation raised an exception.",
                        exc,
                        stage="missions",
                    )
                    await self._await_graph_cleanup(exc)
                    raise
            latest = await self.store.get(AgentRun, queued.id)
            if latest.status not in _TERMINAL_RUN_STATUSES:
                if state.get("__interrupt__"):
                    metadata = dict(latest.metadata)
                    metadata["waiting_approval"] = True
                    (
                        await self.store.update_with_event(
                            AgentRun,
                            latest.id,
                            {
                                "status": RunStatus.WAITING_APPROVAL,
                                "metadata": metadata,
                            },
                            expected_revision=latest.revision,
                            run_id=latest.id,
                            event_type="run.waiting_approval",
                            event_payload={
                                "reason": "mission requires an operator decision"
                            },
                            actor_id="system",
                            idempotency_key="run:waiting_approval",
                        )
                    )
                    paused_on = self._interrupted_approval_id(state)
                else:
                    (
                        await self._finalize_failed(
                            latest.id, "mission ended without a terminal result"
                        )
                    )
        except asyncio.CancelledError as caught_error:
            record_caught_exception(
                "missions",
                "missions.missions.caught_failure_008",
                "A handled missions operation raised an exception.",
                caught_error,
                stage="missions",
            )
            if not self._closed:
                reason, actor = self._cancel_reasons.get(
                    queued.id, ("Mission background task was cancelled", "system")
                )
                (await self._finalize_cancelled(queued.id, reason, actor))
        except Exception as exc:
            record_caught_exception(
                "missions",
                "missions.missions.caught_failure_009",
                "A handled missions operation raised an exception.",
                exc,
                stage="missions",
            )
            latest = await self.store.get(AgentRun, queued.id)
            if latest.status == RunStatus.CANCELLING:
                reason, actor = self._cancel_reasons.get(
                    queued.id, ("Stopped by operator", "operator")
                )
                (await self._finalize_cancelled(queued.id, reason, actor))
            elif latest.status not in _TERMINAL_RUN_STATUSES:
                (await self._finalize_failed(queued.id, self._safe_error(exc)))
        finally:
            # Settled while this task is still owned, so a shutdown waits for it.
            try:
                await self._discard_finished_checkpoints([queued.id])
                await finish_cleanup(self._settle_finished_run(queued.id))
            finally:
                async with self._lock:
                    current_task = asyncio.current_task()
                    if self._tasks.get(queued.id) is current_task:
                        self._tasks.pop(queued.id, None)
                    self._scheduled_tasks.pop(queued.id, None)
                    self._cancel_reasons.pop(queued.id, None)
        await self._resume_if_decided(queued.id, paused_on)

    async def _claim_start(self, run_id: str) -> AgentRun | None:
        """Take a queued run for this worker; None when it is not ours to start.

        A run another worker already started, or that ended meanwhile, is left
        as it is: failing it here would end that worker's mission.
        """

        for _ in range(REVISE_ATTEMPTS):
            current = await self.store.get(AgentRun, run_id)
            if current.status == RunStatus.CANCELLING:
                reason, actor = self._cancel_reasons.get(
                    run_id, ("Stopped before mission start", "operator")
                )
                await self._finalize_cancelled(run_id, reason, actor)
                return None
            if current.status != RunStatus.QUEUED:
                return None
            try:
                return await self.store.update(
                    AgentRun,
                    current.id,
                    {"status": RunStatus.PLANNING, "started_at": utc_now()},
                    expected_revision=current.revision,
                )
            except ConflictError:  # diagnostic-expected: decide again on the newest run
                continue
        raise MissionStateError(f"run {run_id} kept changing while it started")

    async def _settle_finished_run(self, run_id: str) -> None:
        """Release a finished run's browser and save its next occurrence.

        Every way a run finishes ends here: its first start, the resume after
        an approval, and the recovery after a restart. Repeating it is safe.
        """

        run = await self.store.get(AgentRun, run_id)
        if run.status not in _FINISHED_RUN_STATUSES:
            return
        await self._revoke_browser_control(
            run.id, f"Mission reached terminal state: {run.status.value}", "system"
        )
        if run.status == RunStatus.COMPLETE and not self._closed:
            await self._schedule_recurrence(run)
        elif run.status == RunStatus.FAILED:
            await self._record_series_end(run.id)

    async def _record_series_end(self, run_id: str) -> None:
        try:
            await record_series_end(self.store, run_id)
        except Exception as exc:
            # The run's own outcome is saved; the next start says it again.
            record_caught_exception(
                "missions",
                "missions.recurrence.series_end_failed",
                "The end of a recurring mission series could not be recorded.",
                exc,
                stage="recurrence",
            )

    async def _never_started(self, run: AgentRun) -> bool:
        """Whether a queued run is proven never to have started.

        ``started_at`` is saved with the claim that starts a run, before its
        graph; a run queued again for recovery keeps it.
        """

        return (
            run.status == RunStatus.QUEUED
            and run.started_at is None
            and await self._nothing_ran(run)
        )

    async def _nothing_ran(self, run: AgentRun) -> bool:
        """Whether no plan, attempt, tool call or checkpoint of the run exists.

        The plan saves its tasks before any of them is dispatched, so a run
        without tasks has had no effect. Records that cannot be read prove
        nothing, and the run is then recovered instead of started.
        """

        try:
            for model in (Task, AgentAttempt, ToolCall):
                if await self.store.find_entities(
                    model, {"run_id": run.id}, engagement_id=run.engagement_id, limit=1
                ):
                    return False
            path = self.checkpoint_path
            if path is None or not path.exists():
                return True
            async with LatestCheckpointSqliteSaver.from_conn_string(
                str(path)
            ) as checkpointer:
                return (
                    await checkpointer.aget_tuple(
                        {"configurable": {"thread_id": run.id}}
                    )
                    is None
                )
        except Exception as exc:
            record_caught_exception(
                "missions",
                "missions.restart_recovery.records_unreadable",
                "A Mission's saved work could not be read, so it is not started anew.",
                exc,
                stage="startup-recovery",
            )
            return False

    async def _begin_browser_control(self, run: AgentRun) -> None:
        """Start the browser lease the operator approved, now the run starts."""

        if (
            self.browser_automation_service is None
            or run.metadata.get("browser_autonomy") is None
        ):
            return
        try:
            await self.browser_automation_service.begin_lease(run.id)
        except Exception as exc:
            raise MissionConfigurationError(
                f"browser automation lease could not start: {self._safe_error(exc)}"
            ) from exc

    async def _schedule_recurrence(self, prior: AgentRun) -> None:
        interval = prior.metadata.get("repeat_interval_seconds")
        if not isinstance(interval, int) or interval < 3_600:
            return
        try:
            successor = await self._start_recurrence(prior, interval)
        except (MissionServiceError, NotFoundError, ConflictError) as exc:
            # The occurrence itself completed; a scheduling failure must end the
            # series visibly on that run instead of failing the finished task.
            record_caught_exception(
                "missions",
                "missions.recurrence.schedule_failed",
                "The next occurrence of a recurring mission could not be scheduled.",
                exc,
                stage="recurrence",
            )
            (
                await record_recurrence_failure(
                    self.store, prior.id, self._safe_error(exc)
                )
            )
            return
        (await clear_recurrence_failure(self.store, prior.id, successor.id))

    async def _start_recurrence(self, prior: AgentRun, interval: int) -> AgentRun:
        successor_id, existing = await next_occurrence_id(self.store, prior)
        if existing is not None:
            return existing
        return await self.start_mission(
            run_id=successor_id,
            engagement_id=prior.engagement_id,
            name=str(prior.metadata.get("name") or prior.objective),
            objective=prior.objective,
            provider_id=prior.supervisor_provider_id or "",
            model=prior.supervisor_model or "",
            budget=prior.budget,
            stages=prior.metadata.get("stages")
            if isinstance(prior.metadata.get("stages"), list)
            else [],
            scheduled_for=next_occurrence_time(prior, interval),
            repeat_interval_seconds=interval,
            recurrence_of_run_id=prior.id,
            series_id=str(prior.metadata.get("series_id") or prior.id),
            tool_names=list(prior.metadata.get("command_tool_names") or []),
            mcp_server_ids=list(prior.runtime_snapshot.get("mcp_server_ids") or []),
            allow_cloud_tool_results=prior.runtime_snapshot.get("remote_mcp_confirmed")
            is True,
            browser_autonomy=(
                BrowserAutonomyRequestModel.model_validate(
                    prior.metadata["browser_autonomy"]
                )
                if isinstance(prior.metadata.get("browser_autonomy"), dict)
                else None
            ),
            actor_id="system",
        )

    async def _resume_execute(
        self,
        run: AgentRun,
        provider: ModelProvider,
        response: dict[str, object],
    ) -> None:
        paused_on: str | None = None
        try:
            components = await self._components(run, provider)
            assert self.checkpoint_path is not None
            async with self.runtime_factory(
                checkpoint_path=self.checkpoint_path,
                store=self.store,
                supervisor=components.supervisor,
                specialists=components.specialists,
            ) as runtime:
                try:
                    state = await runtime.resume(run.id, response)
                except asyncio.CancelledError as exc:
                    record_caught_exception(
                        "missions",
                        "missions.missions.caught_failure_010",
                        "A handled missions operation raised an exception.",
                        exc,
                        stage="missions",
                    )
                    await self._await_graph_cleanup(exc)
                    raise
            latest = await self.store.get(AgentRun, run.id)
            if latest.status not in _TERMINAL_RUN_STATUSES:
                if state.get("__interrupt__"):
                    (
                        await self.store.update_with_event(
                            AgentRun,
                            latest.id,
                            {
                                "status": RunStatus.WAITING_APPROVAL,
                                "metadata": {
                                    **latest.metadata,
                                    "waiting_approval": True,
                                },
                            },
                            expected_revision=latest.revision,
                            run_id=latest.id,
                            event_type="run.waiting_approval",
                            event_payload={
                                "reason": "mission requires another operator decision"
                            },
                            actor_id="system",
                            idempotency_key=(
                                f"run:{latest.id}:waiting_approval:"
                                f"{response.get('approval_id')}"
                            ),
                        )
                    )
                    paused_on = self._interrupted_approval_id(state)
                else:
                    (
                        await self._finalize_failed(
                            latest.id, "resumed mission ended without a terminal result"
                        )
                    )
        except asyncio.CancelledError as caught_error:
            record_caught_exception(
                "missions",
                "missions.missions.caught_failure_011",
                "A handled missions operation raised an exception.",
                caught_error,
                stage="missions",
            )
            if not self._closed:
                reason, actor = self._cancel_reasons.get(
                    run.id, ("Mission background task was cancelled", "system")
                )
                (await self._finalize_cancelled(run.id, reason, actor))
        except Exception as exc:
            record_caught_exception(
                "missions",
                "missions.missions.caught_failure_012",
                "A handled missions operation raised an exception.",
                exc,
                stage="missions",
            )
            latest = await self.store.get(AgentRun, run.id)
            if latest.status == RunStatus.CANCELLING:
                reason, actor = self._cancel_reasons.get(
                    run.id, ("Stopped by operator", "operator")
                )
                (await self._finalize_cancelled(run.id, reason, actor))
            elif latest.status not in _TERMINAL_RUN_STATUSES:
                (await self._finalize_failed(run.id, self._safe_error(exc)))
        finally:
            try:
                await self._discard_finished_checkpoints([run.id])
                await finish_cleanup(self._settle_finished_run(run.id))
            finally:
                async with self._lock:
                    current_task = asyncio.current_task()
                    if self._tasks.get(run.id) is current_task:
                        self._tasks.pop(run.id, None)
                    self._cancel_reasons.pop(run.id, None)
        await self._resume_if_decided(run.id, paused_on)

    async def _components(
        self, run: AgentRun, provider: ModelProvider
    ) -> MissionComponents:
        tool_names = run.metadata.get("tool_names", [])
        if tool_names:
            if self.tool_components_factory is None:
                raise MissionServiceUnavailable(
                    "tool mission runtime is not configured"
                )
            components = await call_async(self.tool_components_factory, run, provider)
            if not components.specialists:
                raise MissionConfigurationError(
                    "tool mission did not produce any bounded specialists"
                )
            if run.metadata.get("stages"):
                components.context["stages"] = run.metadata["stages"]
            return components
        specialist = ModelSpecialist(
            provider,
            model=run.supervisor_model,
            max_output_tokens=(
                await default_output_tokens(
                    self.store,
                    run.supervisor_provider_id,
                    run.supervisor_model or provider.config.default_model,
                    token_budget=run.budget.max_tokens,
                )
            ),
        )
        stages = run.metadata.get("stages")
        return MissionComponents(
            supervisor=(
                ExplicitStageSupervisor(stages)
                if isinstance(stages, list) and stages
                else StaticSupervisor()
            ),
            specialists={SpecialistRole.SCOPE_PLANNING: specialist},
        )

    async def _all_runs(self) -> AsyncIterator[AgentRun]:
        """Every readable run, one bounded page at a time (no 1,000-row horizon).

        Read at startup and when a series schedules its next occurrence; an
        unreadable run is skipped and recorded instead of stopping either.
        """

        async for _entity in self.store.iter_readable_entities(AgentRun):
            yield _entity

    async def _record_capacity_deferral(self, run_id: str) -> None:
        latest = await self.store.get(AgentRun, run_id)
        if latest.status != RunStatus.QUEUED:
            return
        try:
            (
                await self.store.update_with_event(
                    AgentRun,
                    latest.id,
                    {"metadata": {**latest.metadata, "capacity_deferred": True}},
                    expected_revision=latest.revision,
                    run_id=latest.id,
                    event_type="run.scheduled_start_deferred",
                    event_payload={
                        "reason": "local mission concurrency limit has been reached"
                    },
                    actor_id="system",
                    idempotency_key="run:scheduled_start_deferred",
                )
            )
        except ConflictError as exc:
            # A concurrent stop request wins; the deferral note is only advisory.
            record_caught_exception(
                "missions",
                "missions.scheduled.deferral_note_conflict",
                "A scheduled mission changed while its capacity deferral was recorded.",
                exc,
                stage="scheduled",
            )

    async def _finalize_cancelled(
        self, run_id: str, reason: str, actor_id: str
    ) -> AgentRun:
        run = await self.store.get(AgentRun, run_id)
        if run.status == RunStatus.CANCELLED:
            return run
        if run.status in {RunStatus.COMPLETE, RunStatus.FAILED}:
            return run
        await self._revoke_browser_control(run.id, reason, actor_id)
        (await self._cancel_open_work(run, reason))
        run = await self.store.get(AgentRun, run_id)
        cancelled, _ = await self.store.update_with_event(
            AgentRun,
            run.id,
            {"status": RunStatus.CANCELLED, "completed_at": utc_now()},
            expected_revision=run.revision,
            run_id=run.id,
            event_type="run.cancelled",
            event_payload={"reason": reason},
            actor_id=actor_id,
            idempotency_key="run:cancelled",
        )
        return cancelled

    async def _finalize_failed(self, run_id: str, error: str) -> AgentRun:
        run = await self.store.get(AgentRun, run_id)
        if run.status in _TERMINAL_RUN_STATUSES:
            return run
        await self._revoke_browser_control(run.id, error, "system")
        (await self._fail_open_work(run, error))
        run = await self.store.get(AgentRun, run_id)
        failed, _ = await self.store.update_with_event(
            AgentRun,
            run.id,
            {
                "status": RunStatus.FAILED,
                "completed_at": utc_now(),
                "metadata": {**run.metadata, "error": error},
            },
            expected_revision=run.revision,
            run_id=run.id,
            event_type="run.failed",
            event_payload={"summary": "mission failed", "error": error},
            actor_id="system",
            idempotency_key="run:service_failed",
        )
        return failed

    async def _revoke_browser_control(
        self, run_id: str, reason: str, actor_id: str
    ) -> None:
        """Fail closed when a run leaves the state in which native control is valid."""

        if self.browser_automation_service is None:
            return
        try:
            await self.browser_automation_service.revoke_run(run_id, reason, actor_id)
        except Exception as exc:
            # The run transition remains authoritative, but retain a diagnostic so
            # an operator can investigate a native worker that did not acknowledge
            # the durable revocation.
            record_caught_exception(
                "missions",
                "missions.browser_automation.revoke_failed",
                "A browser automation lease could not be revoked during mission cleanup.",
                exc,
                stage="browser-automation-revoke",
            )

    async def _reconcile_interrupted_run(self, run_id: str) -> AgentRun:
        error = (
            "Nebula Core restarted while this API mission was active; "
            "the latest durable checkpoint will continue automatically"
        )
        for _ in range(3):
            current = await self.store.get(AgentRun, run_id)
            if (
                current.status in _TERMINAL_RUN_STATUSES
                and current.status != RunStatus.INTERRUPTED
            ):
                return current
            if current.metadata.get("origin") != "api":
                return current
            if current.status == RunStatus.CANCELLING:
                # The operator asked to stop this run before Core restarted.
                # Honour that decision instead of resurrecting the checkpoint.
                return await self._finalize_cancelled(
                    current.id,
                    "Stopped by operator before Nebula Core restarted",
                    "operator",
                )
            try:
                prior = current.metadata.get("restart_recovery")
                prior = dict(prior) if isinstance(prior, dict) else {}
                # A fresh Core start that re-queues an already-queued recovery
                # keeps its generation, so the queue is idempotent. A run that
                # was recovered and then interrupted again starts a new
                # generation, so its recovery events do not collide with the
                # previous cycle's under a reused idempotency key.
                requeue_same_cycle = (
                    current.status == RunStatus.QUEUED
                    and prior.get("state") == "queued"
                )
                generation = int(prior.get("generation") or 0) + (
                    0 if requeue_same_cycle else 1
                )
                unresolved = [
                    call
                    async for call in self._run_tool_calls(current)
                    if self._mission_effect_unknown(call)
                ]
                interrupted_at = utc_now().isoformat()
                recovery = {
                    "required": False,
                    "automatic": True,
                    "state": "queued",
                    "generation": generation,
                    "reason": error,
                    "interrupted_at": interrupted_at,
                    "unresolved_tool_call_ids": [],
                    "auto_continued_unknown_tool_call_ids": [
                        call.id for call in unresolved
                    ],
                    "effects": [
                        {
                            "tool_call_id": call.id,
                            "tool_name": call.tool_name,
                            "risk_class": call.risk_class.value,
                            "status_at_restart": call.status.value,
                        }
                        for call in unresolved
                    ],
                    "decisions": [
                        {
                            "tool_call_id": call.id,
                            "outcome": "unknown",
                            "source": "automatic_restart_recovery",
                            "detail": (
                                "No trustworthy terminal receipt was present at restart. "
                                "The original ledger slot remains authoritative and the "
                                "checkpoint will continue without replaying it."
                            ),
                            "actor_id": "system",
                            "recorded_at": interrupted_at,
                        }
                        for call in unresolved
                    ],
                }
                queued, _ = await self.store.update_with_event(
                    AgentRun,
                    current.id,
                    {
                        "status": RunStatus.QUEUED,
                        "completed_at": None,
                        "metadata": {
                            **current.metadata,
                            "restart_recovery": recovery,
                        },
                    },
                    expected_revision=current.revision,
                    run_id=current.id,
                    event_type="run.recovery_queued",
                    event_payload={
                        "summary": "mission queued for automatic restart recovery",
                        "unknown_tool_call_ids": recovery[
                            "auto_continued_unknown_tool_call_ids"
                        ],
                    },
                    actor_id="system",
                    idempotency_key=(
                        f"run:automatic_restart_recovery_queued:{generation}"
                    ),
                )
                return queued
            except ConflictError as caught_error:
                record_caught_exception(
                    "missions",
                    "missions.missions.caught_failure_013",
                    "A handled missions operation raised an exception.",
                    caught_error,
                    stage="missions",
                )
                continue
        raise MissionServiceUnavailable(
            f"could not reconcile interrupted API mission {run_id!r}"
        )

    async def _scheduled_recover(self, run_id: str, provider: ModelProvider) -> None:
        """Wait for a bounded worker slot, then continue a restart checkpoint."""

        moved_to_active = False
        paused_on: str | None = None
        try:
            while True:
                async with self._lock:
                    if self._closed:
                        return
                    self._discard_finished_tasks()
                    if len(self._tasks) < self.max_active_missions:
                        self._scheduled_tasks.pop(run_id, None)
                        self._tasks[run_id] = asyncio.current_task()  # type: ignore[assignment]
                        moved_to_active = True
                        break
                current = await self.store.get(AgentRun, run_id)
                if current.status != RunStatus.QUEUED:
                    return
                await asyncio.sleep(0.1)
            await self._wait_for_start(run_id)
            paused_on = await self._recover_execute(run_id, provider)
        except asyncio.CancelledError:
            # diagnostic-expected: as for a run that was never recovered, the
            # work itself records its stop. The stopping request may no longer
            # wait for it.
            if not self._closed:
                await finish_cleanup(self._finalize_stopped(run_id))
            raise
        finally:
            try:
                await self._discard_finished_checkpoints([run_id])
                await finish_cleanup(self._settle_finished_run(run_id))
            finally:
                async with self._lock:
                    self._scheduled_tasks.pop(run_id, None)
                    if (
                        moved_to_active
                        and self._tasks.get(run_id) is asyncio.current_task()
                    ):
                        self._tasks.pop(run_id, None)
        await self._resume_if_decided(run_id, paused_on)

    async def _finalize_stopped(self, run_id: str) -> None:
        """Save the stop an operator asked for once the run's work has ended."""

        latest = await self.store.get(AgentRun, run_id)
        if latest.status == RunStatus.CANCELLING:
            reason, actor = self._cancel_reasons.pop(
                run_id, ("Stopped by operator", "operator")
            )
            await self._finalize_cancelled(run_id, reason, actor)

    async def _claim_recovery(self, run_id: str, attempt: int) -> AgentRun | None:
        """Take a run queued for recovery; None when another worker has it."""

        for _ in range(REVISE_ATTEMPTS):
            current = await self.store.get(AgentRun, run_id)
            if current.status != RunStatus.QUEUED:
                return None
            recovery = current.metadata.get("restart_recovery")
            recovery = dict(recovery) if isinstance(recovery, dict) else {}
            generation = int(recovery.get("generation") or 0)
            try:
                claimed, _ = await self.store.update_with_event(
                    AgentRun,
                    current.id,
                    {
                        "status": RunStatus.RUNNING,
                        "started_at": current.started_at or utc_now(),
                        "metadata": {
                            **current.metadata,
                            "restart_recovery": {
                                **recovery,
                                "state": "running",
                                "attempt": attempt,
                                "started_at": utc_now().isoformat(),
                            },
                        },
                    },
                    expected_revision=current.revision,
                    run_id=current.id,
                    event_type="run.recovery_started",
                    event_payload={
                        "summary": "automatic restart recovery resumed the durable checkpoint",
                        "attempt": attempt,
                    },
                    actor_id="system",
                    idempotency_key=(
                        f"run:automatic_restart_recovery_started:{generation}:{attempt}"
                    ),
                )
                return claimed
            except ConflictError:  # diagnostic-expected: decide again on the newest run
                continue
        raise MissionStateError(f"run {run_id} kept changing while it recovered")

    async def _recover_execute(
        self, run_id: str, provider: ModelProvider
    ) -> str | None:
        """Resume one Mission checkpoint; never ask the operator to classify effects.

        Returns the approval the recovered run now waits for, if any.
        """

        for attempt in range(1, 4):
            current = await self._claim_recovery(run_id, attempt)
            if current is None:
                return None
            recovery = dict(current.metadata["restart_recovery"])
            generation = int(recovery.get("generation") or 0)
            try:
                components = await self._components(current, provider)
                await self._begin_browser_control(current)
                assert self.checkpoint_path is not None
                async with self.runtime_factory(
                    checkpoint_path=self.checkpoint_path,
                    store=self.store,
                    supervisor=components.supervisor,
                    specialists=components.specialists,
                ) as runtime:
                    try:
                        state = await runtime.recover(current.id)
                    except MissionNotCheckpointed:
                        # diagnostic-expected: Core stopped after the claim and
                        # before the graph began. Starting is safe only when
                        # no work of the run exists.
                        if not await self._nothing_ran(current):
                            raise
                        state = await runtime.start(
                            engagement_id=current.engagement_id,
                            objective=current.objective,
                            budget=current.budget,
                            run_id=current.id,
                            provider_id=current.supervisor_provider_id,
                            model=current.supervisor_model,
                            context=components.context,
                        )
                latest = await self.store.get(AgentRun, current.id)
                if latest.status in _TERMINAL_RUN_STATUSES:
                    latest_recovery = latest.metadata.get("restart_recovery")
                    latest_recovery = (
                        dict(latest_recovery)
                        if isinstance(latest_recovery, dict)
                        else {}
                    )
                    (
                        await self.store.update_with_event(
                            AgentRun,
                            latest.id,
                            {
                                "metadata": {
                                    **latest.metadata,
                                    "restart_recovery": {
                                        **latest_recovery,
                                        "state": latest.status.value,
                                        "finished_at": utc_now().isoformat(),
                                    },
                                }
                            },
                            expected_revision=latest.revision,
                            run_id=latest.id,
                            event_type="run.recovery_finished",
                            event_payload={
                                "summary": "automatic restart recovery finished",
                                "status": latest.status.value,
                            },
                            actor_id="system",
                            idempotency_key=(
                                f"run:automatic_restart_recovery_finished:{generation}"
                            ),
                        )
                    )
                    return None
                if latest.status not in _TERMINAL_RUN_STATUSES:
                    if state.get("__interrupt__"):
                        (
                            await self.store.update_with_event(
                                AgentRun,
                                latest.id,
                                {
                                    "status": RunStatus.WAITING_APPROVAL,
                                    "metadata": {
                                        **latest.metadata,
                                        "waiting_approval": True,
                                        "restart_recovery": {
                                            **dict(
                                                latest.metadata.get("restart_recovery")
                                                or {}
                                            ),
                                            "state": "waiting_approval",
                                        },
                                    },
                                },
                                expected_revision=latest.revision,
                                run_id=latest.id,
                                event_type="run.waiting_approval",
                                event_payload={
                                    "reason": "recovered mission requires a new operator decision"
                                },
                                actor_id="system",
                                idempotency_key=(
                                    f"run:restart_recovery_waiting_approval:{generation}"
                                ),
                            )
                        )
                        return self._interrupted_approval_id(state)
                    (
                        await self._finalize_failed(
                            latest.id,
                            "automatic restart recovery ended without a terminal result",
                        )
                    )
                return None
            except asyncio.CancelledError:
                if self._closed:
                    return None
                raise
            except Exception as exc:
                record_caught_exception(
                    "missions",
                    "missions.restart_recovery.attempt_failed",
                    "An automatic Mission restart recovery attempt failed.",
                    exc,
                    stage="startup-recovery",
                )
                latest = await self.store.get(AgentRun, run_id)
                if latest.status in _TERMINAL_RUN_STATUSES:
                    return None
                if latest.status == RunStatus.CANCELLING:
                    await self._finalize_stopped(run_id)
                    return None
                if attempt < 3:
                    recovery = latest.metadata.get("restart_recovery")
                    recovery = dict(recovery) if isinstance(recovery, dict) else {}
                    (
                        await self.store.update(
                            AgentRun,
                            latest.id,
                            {
                                "status": RunStatus.QUEUED,
                                "metadata": {
                                    **latest.metadata,
                                    "restart_recovery": {
                                        **recovery,
                                        "state": "retrying",
                                        "attempt": attempt,
                                        "last_error": self._safe_error(exc),
                                    },
                                },
                            },
                            expected_revision=latest.revision,
                        )
                    )
                    await asyncio.sleep(0)
                    continue
                (
                    await self._finalize_failed(
                        latest.id,
                        f"automatic restart recovery failed after 3 attempts: {self._safe_error(exc)}",
                    )
                )
                return None
        return None

    async def reconcile_restart_effect(
        self,
        run_id: str,
        tool_call_id: str,
        *,
        outcome: str,
        detail: str,
        expected_revision: int,
        actor_id: str,
    ) -> AgentRun:
        """Resolve one interrupted Mission effect without replaying it."""

        if outcome not in {"complete", "failed"}:
            raise MissionStateError("reconciled outcome must be complete or failed")
        note = detail.strip()
        if not note:
            raise MissionStateError("reconciliation requires an operator note")
        run = await self.store.get(AgentRun, run_id)
        if run.revision != expected_revision:
            raise ConflictError("mission changed; reload before reconciling")
        recovery = run.metadata.get("restart_recovery")
        recovery = dict(recovery) if isinstance(recovery, dict) else {}
        unresolved = list(recovery.get("unresolved_tool_call_ids") or [])
        if (
            run.status != RunStatus.INTERRUPTED
            or recovery.get("required") is not True
            or tool_call_id not in unresolved
        ):
            raise ConflictError(
                "tool call is not an unresolved outcome for this interrupted mission"
            )
        call = await self.store.get(ToolCall, tool_call_id)
        if call.run_id != run.id:
            raise ConflictError("tool call does not belong to this mission")
        terminal = not self._mission_effect_unknown(call)
        observed_outcome = (
            "complete" if call.status == ToolCallStatus.COMPLETE else "failed"
        )
        source = "ledger" if terminal else "operator"
        if not terminal:
            call_status = (
                ToolCallStatus.COMPLETE
                if outcome == "complete"
                else ToolCallStatus.FAILED
            )
            assertion = {
                "schema": "nebula.operator-reconciliation/v1",
                "status": outcome,
                "detail": note,
                "verified": False,
            }
            call = await self.store.update(
                ToolCall,
                call.id,
                {
                    "status": call_status,
                    "completed_at": utc_now(),
                    "result": assertion,
                    "error": note if outcome == "failed" else None,
                    "metadata": {
                        **call.metadata,
                        "reconciled_after_restart": True,
                        "reconciled_by": actor_id,
                        "operator_reconciliation": assertion,
                    },
                },
                expected_revision=call.revision,
            )
            observed_outcome = outcome
        remaining = [item for item in unresolved if item != tool_call_id]
        decisions = list(recovery.get("decisions") or [])
        decisions.append(
            {
                "tool_call_id": tool_call_id,
                "outcome": observed_outcome,
                "source": source,
                "detail": note,
                "actor_id": actor_id,
                "recorded_at": utc_now().isoformat(),
            }
        )
        next_recovery = {
            **recovery,
            "required": bool(remaining),
            "unresolved_tool_call_ids": remaining,
            "decisions": decisions,
        }
        updated, _ = await self.store.update_with_event(
            AgentRun,
            run.id,
            {"metadata": {**run.metadata, "restart_recovery": next_recovery}},
            expected_revision=run.revision,
            run_id=run.id,
            event_type="run.effect_reconciled",
            event_payload={
                "tool_call_id": tool_call_id,
                "outcome": observed_outcome,
                "source": source,
                "remaining": len(remaining),
            },
            actor_id=actor_id,
            idempotency_key=f"run:effect_reconciled:{tool_call_id}",
        )
        return updated

    @staticmethod
    def _mission_effect_unknown(call: ToolCall) -> bool:
        """Whether the ledger lacks evidence for an effect that may have started."""

        if call.status == ToolCallStatus.RUNNING:
            return True
        if call.status in {
            ToolCallStatus.COMPLETE,
            ToolCallStatus.FAILED,
            ToolCallStatus.CANCELLED,
        }:
            return call.started_at is not None and call.result is None
        return False

    async def _cancel_open_approvals(self, run: AgentRun, reason: str) -> None:
        """Retire the cards of a run that ended; no decision can reach it."""

        for pending in await self.store.find_entities(
            Approval,
            {"run_id": run.id, "status": ApprovalStatus.PENDING.value},
            engagement_id=run.engagement_id,
        ):
            await revise_latest(
                self.store,
                Approval,
                pending.id,
                lambda latest: (
                    {
                        "status": ApprovalStatus.CANCELLED,
                        "decided_by": MISSION_RUNTIME_ACTOR,
                        "decided_at": utc_now(),
                        "decision_note": reason,
                    }
                    if latest.status == ApprovalStatus.PENDING
                    else None
                ),
            )

    async def _cancel_open_work(self, run: AgentRun, reason: str) -> None:
        await self._cancel_open_approvals(run, reason)
        async for task in self._run_tasks(run):
            if task.run_id != run.id or task.status in _TERMINAL_TASK_STATUSES:
                continue
            (
                await self.store.update_with_event(
                    Task,
                    task.id,
                    {"status": TaskStatus.CANCELLED, "completed_at": utc_now()},
                    expected_revision=task.revision,
                    run_id=run.id,
                    event_type="task.cancelled",
                    event_payload={"task_id": task.id, "reason": reason},
                    actor_id="system",
                    idempotency_key=f"task:{task.id}:service_cancelled",
                )
            )
        async for attempt in self._run_attempts(run):
            if attempt.run_id != run.id or attempt.status in _TERMINAL_TASK_STATUSES:
                continue
            (
                await self.store.update(
                    AgentAttempt,
                    attempt.id,
                    {
                        "status": TaskStatus.CANCELLED,
                        "completed_at": utc_now(),
                        "error": reason,
                    },
                    expected_revision=attempt.revision,
                )
            )
        async for call in self._run_tool_calls(run):
            if call.status in {
                ToolCallStatus.COMPLETE,
                ToolCallStatus.FAILED,
                ToolCallStatus.DENIED,
                ToolCallStatus.CANCELLED,
            }:
                continue
            (
                await self.store.update_with_event(
                    ToolCall,
                    call.id,
                    {
                        "status": ToolCallStatus.CANCELLED,
                        "completed_at": utc_now(),
                        "error": reason,
                    },
                    expected_revision=call.revision,
                    run_id=run.id,
                    event_type="tool.cancelled",
                    event_payload={"tool_call_id": call.id, "reason": reason},
                    actor_id="system",
                    idempotency_key=f"tool:{call.id}:mission_cancelled",
                )
            )

    async def _fail_open_work(self, run: AgentRun, error: str) -> None:
        await self._cancel_open_approvals(run, error)
        async for task in self._run_tasks(run):
            if task.run_id != run.id or task.status in _TERMINAL_TASK_STATUSES:
                continue
            (
                await self.store.update_with_event(
                    Task,
                    task.id,
                    {"status": TaskStatus.FAILED, "completed_at": utc_now()},
                    expected_revision=task.revision,
                    run_id=run.id,
                    event_type="task.failed",
                    event_payload={"task_id": task.id, "error": error},
                    actor_id="system",
                    idempotency_key=f"task:{task.id}:service_failed",
                )
            )
        async for attempt in self._run_attempts(run):
            if attempt.run_id != run.id or attempt.status in _TERMINAL_TASK_STATUSES:
                continue
            (
                await self.store.update(
                    AgentAttempt,
                    attempt.id,
                    {
                        "status": TaskStatus.FAILED,
                        "completed_at": utc_now(),
                        "error": error,
                    },
                    expected_revision=attempt.revision,
                )
            )

    async def _run_tasks(self, run: AgentRun) -> AsyncIterator[Task]:
        offset = 0
        while True:
            page = await self.store.list_entities(
                Task,
                engagement_id=run.engagement_id,
                offset=offset,
                limit=1_000,
            )
            for _entity in (task for task in page if task.run_id == run.id):
                yield _entity
            if len(page) < 1_000:
                return
            offset += len(page)

    async def _run_attempts(self, run: AgentRun) -> AsyncIterator[AgentAttempt]:
        offset = 0
        while True:
            page = await self.store.list_entities(
                AgentAttempt,
                engagement_id=run.engagement_id,
                offset=offset,
                limit=1_000,
            )
            for _entity in (attempt for attempt in page if attempt.run_id == run.id):
                yield _entity
            if len(page) < 1_000:
                return
            offset += len(page)

    async def _run_tool_calls(self, run: AgentRun) -> AsyncIterator[ToolCall]:
        offset = 0
        while True:
            page = await self.store.list_entities(
                ToolCall,
                engagement_id=run.engagement_id,
                offset=offset,
                limit=1_000,
            )
            for _entity in (call for call in page if call.run_id == run.id):
                yield _entity
            if len(page) < 1_000:
                return
            offset += len(page)

    async def _discard_finished_checkpoints(
        self, run_ids: list[str] | None = None
    ) -> None:
        """Delete the LangGraph checkpoints of runs nothing will resume.

        A run whose graph reached its end releases its own thread. A run that
        finished another way (cancelled, failed by the service, or finalized
        across a Core restart) is released here: when its worker ends, and by
        a sweep of every thread at startup. A run that is not readable, or not
        finished, keeps its checkpoint.
        """

        path = self.checkpoint_path
        if path is None or not path.exists():
            return
        try:
            async with LatestCheckpointSqliteSaver.from_conn_string(
                str(path)
            ) as checkpointer:
                candidates = (
                    run_ids if run_ids is not None else await checkpointer.athread_ids()
                )
                for run_id in candidates:
                    try:
                        run = await self.store.get(AgentRun, run_id)
                    except (
                        NotFoundError,
                        CorruptRecordError,
                    ):  # diagnostic-expected: a thread without a readable run keeps its checkpoint
                        continue
                    if run.status in _FINISHED_RUN_STATUSES:
                        await checkpointer.adelete_thread(run_id)
        except Exception as exc:
            # A finished run's leftover checkpoint is only storage; the next
            # sweep removes it.
            record_caught_exception(
                "missions",
                "missions.checkpoints.discard_failed",
                "Checkpoints of finished Missions could not be removed.",
                exc,
                stage="checkpoint",
            )

    def _discard_finished_tasks(self) -> None:
        for run_id, task in list(self._tasks.items()):
            if task.done():
                self._tasks.pop(run_id, None)
                self._cancel_reasons.pop(run_id, None)

    @staticmethod
    async def _await_graph_cleanup(exc: asyncio.CancelledError) -> None:
        for value in exc.args:
            if not isinstance(value, asyncio.Future):
                continue
            try:
                await asyncio.shield(value)
            except (asyncio.CancelledError, Exception) as caught_error:
                # Cancellation remains authoritative; cleanup failures are
                # handled by durable run/task terminalization below.
                record_caught_exception(
                    "missions",
                    "missions.missions.caught_failure_014",
                    "A handled missions operation raised an exception.",
                    caught_error,
                    stage="missions",
                )
                pass

    def _validate_budget(self, budget: RunBudget, *, tool_names: list[str]) -> None:
        if tool_names:
            if self.tool_components_factory is None:
                raise MissionConfigurationError(
                    "executable mission tools are unavailable in this Core"
                )
            if budget.max_tool_calls is not None and budget.max_tool_calls < 1:
                raise MissionConfigurationError(
                    "executable missions require a positive tool-call budget"
                )
            if budget.max_tool_calls is not None and budget.max_tool_calls > 100:
                raise MissionConfigurationError("mission tool-call budget exceeds 100")
            if budget.max_concurrency > 2 or budget.max_delegation_depth != 1:
                raise MissionConfigurationError(
                    "executable missions allow concurrency up to 2 and delegation depth 1"
                )
        elif (
            budget.max_tool_calls not in {0, None}
            or budget.max_concurrency != 1
            or budget.max_delegation_depth != 0
        ):
            raise MissionConfigurationError(
                "analysis-only missions require zero tools and one non-delegating task"
            )
        if budget.max_tokens is not None and budget.max_tokens > MAX_API_MISSION_TOKENS:
            raise MissionConfigurationError(
                "mission token budget exceeds the API limit"
            )
        if (
            budget.max_cost_usd is not None
            and budget.max_cost_usd > MAX_API_MISSION_COST_USD
        ):
            raise MissionConfigurationError("mission cost budget exceeds the API limit")
        if budget.max_retries > MAX_API_MISSION_RETRIES:
            raise MissionConfigurationError(
                "mission retry budget exceeds the API limit"
            )

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        text = " ".join(str(exc).split()) or exc.__class__.__name__
        return text[:1_000]


__all__ = [
    "MAX_API_MISSION_COST_USD",
    "MAX_API_MISSION_RETRIES",
    "MAX_API_MISSION_TOKENS",
    "MissionCapacityError",
    "MissionConfigurationError",
    "MissionComponents",
    "MissionService",
    "MissionServiceError",
    "MissionServiceUnavailable",
    "MissionStateError",
    "default_checkpoint_path",
]
