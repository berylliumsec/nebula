"""Durable task plans, with advisory planning for new chat turns."""

from __future__ import annotations

import asyncio

from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from pydantic import Field, model_validator

from .domain import (
    ChatPlanDirective,
    ChatSession,
    ChatTaskPlan,
    ChatTurn,
    NebulaModel,
    RiskClass,
    ScopePolicy,
)
from .runtime_platform import RuntimeToolComponents
from .storage import NebulaStore, NotFoundError
from .tool_results import ToolOutputAccessError, WorkspaceOutputService
from .tools import ToolExecutionResult, ToolInvocation, ToolSpec
from .domain import Approval


DISCOVERY_TOOL_NAMES = frozenset(
    {"workspace.find", "workspace.search", "workspace.read"}
)
MAX_DISCOVERY_CALLS = 12
MAX_PLANNING_ROUNDS = 16


class PlanStep(NebulaModel):
    action: str = Field(min_length=1, max_length=1000)
    expected_outcome: str = Field(min_length=1, max_length=1000)


class PlanSubmission(NebulaModel):
    steps: list[PlanStep] = Field(min_length=1, max_length=30)
    tool_names: list[str] = Field(default_factory=list, max_length=128)
    native_categories: list[str] = Field(default_factory=list, max_length=32)
    files: list[str] = Field(default_factory=list, max_length=200)
    no_file_work: bool = False
    unresolved_dependencies: list[str] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def coherent(self) -> "PlanSubmission":
        if self.no_file_work and self.files:
            raise ValueError("no_file_work cannot be combined with listed files")
        for field in ("tool_names", "native_categories", "files"):
            values = getattr(self, field)
            if len(values) != len(set(values)):
                raise ValueError(f"{field} contains duplicates")
        if len(self.model_dump_json()) > 24_000:
            raise ValueError("task plan exceeds the bounded execution context")
        return self


class PlanningBlocked(RuntimeError):
    """A task is pending a plan or chose an undeclared capability."""

    _nebula_before_execution = True


def plan_id(turn_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"nebula:task-plan:{turn_id}"))


def _verified_path(workspace: Path, value: str) -> str:
    if not value or "\x00" in value:
        raise ValueError("planned file path is empty or invalid")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts or value == ".":
        raise ValueError("planned files must be workspace-relative paths")
    service = WorkspaceOutputService(workspace)
    try:
        candidate = service._safe_path(value, directory=False)
    except ToolOutputAccessError:
        # A file the task will create is valid only when its existing parent
        # is inside the linked workspace and none of its components is a link.
        parent = service._safe_path(str(relative.parent), directory=True)
        candidate = parent / relative.name
        if candidate.exists() or candidate.is_symlink():
            raise ValueError("planned file path is not a regular workspace file")
    return candidate.relative_to(service.workspace).as_posix()


class ChatPlanService:
    def __init__(self, store: NebulaStore) -> None:
        self.store = store

    async def for_turn(self, turn_id: str) -> ChatTaskPlan | None:
        try:
            with self.store.database.read_only():
                return await self.store.get(ChatTaskPlan, plan_id(turn_id))
        except NotFoundError:
            # diagnostic-expected: no saved plan means this turn still needs discovery.
            return None

    async def pending_directive(
        self, turn: ChatTurn, session: ChatSession
    ) -> ChatPlanDirective | None:
        child_id = session.metadata.get("subagent_id")
        with self.store.database.read_only():
            directives = await self.store.list_session_entities(
                ChatPlanDirective, session.id
            )
        for item in directives:
            if item.status != "pending":
                continue
            if item.deferred_after_turn_id == turn.id:
                continue
            if (
                (item.target_kind == "agent" and item.target_id == session.id)
                or (item.target_kind == "goal" and item.target_id == turn.goal_id)
                or (item.target_kind == "child" and item.target_id == child_id)
                or (item.target_kind == "turn" and item.target_id == turn.id)
            ):
                return item
        return None

    async def required(self, turn: ChatTurn, session: ChatSession) -> bool:
        # Existing in-flight enforced turns retain their saved contract. New
        # turns explicitly select advisory planning and never enter this gate.
        if turn.request_snapshot.get("plan_behavior") == "advisory":
            return False
        # A delegated child executes the main agent's plan. An old child turn
        # may still carry a planning snapshot or directive from before this
        # rule; neither may start a second planner or gate its tools.
        if isinstance(session.metadata.get("subagent_id"), str):
            return False
        return bool(
            turn.request_snapshot.get("planning_enabled")
            or (await self.for_turn(turn.id))
            or (await self.pending_directive(turn, session))
        )

    async def requested(self, turn: ChatTurn, session: ChatSession) -> bool:
        return bool(
            turn.request_snapshot.get("planning_enabled")
            or (await self.for_turn(turn.id))
            or (await self.pending_directive(turn, session))
        )

    async def ensure(
        self, turn: ChatTurn, session: ChatSession, *, voluntary: bool = False
    ) -> ChatTaskPlan | None:
        if (
            isinstance(session.metadata.get("subagent_id"), str)
            and turn.request_snapshot.get("plan_behavior") != "advisory"
        ):
            return None
        if not voluntary and not (await self.requested(turn, session)):
            return None
        existing = await self.for_turn(turn.id)
        directive = await self.pending_directive(turn, session)
        if existing is not None:
            if directive is not None:
                async with self.store.transaction() as transaction:
                    existing = await transaction.update(
                        ChatTaskPlan,
                        existing.id,
                        {
                            "phase": "replanning"
                            if existing.phase == "execution"
                            else existing.phase,
                            "plan_version": existing.plan_version + 1
                            if existing.phase == "execution"
                            else existing.plan_version,
                            "reason": (
                                "Butler requested a fresh plan: "
                                if turn.request_snapshot.get("plan_behavior")
                                == "advisory"
                                else "Butler required a fresh plan: "
                            )
                            + directive.reason,
                            "directive_id": directive.id,
                        },
                        expected_revision=existing.revision,
                    )
                    (
                        await transaction.update(
                            ChatPlanDirective,
                            directive.id,
                            {"status": "applied", "turn_id": turn.id},
                            expected_revision=directive.revision,
                        )
                    )
            return existing
        record = ChatTaskPlan(
            id=plan_id(turn.id),
            engagement_id=turn.engagement_id,
            session_id=turn.session_id,
            turn_id=turn.id,
            harness_turn_id=turn.harness_turn_id,
            goal_id=turn.goal_id,
            subagent_id=session.metadata.get("subagent_id"),
            directive_id=directive.id if directive else None,
        )
        async with self.store.transaction() as transaction:
            (await transaction.add(record))
            if directive is not None:
                (
                    await transaction.update(
                        ChatPlanDirective,
                        directive.id,
                        {"status": "applied", "turn_id": turn.id},
                        expected_revision=directive.revision,
                    )
                )
        return record

    async def record_discovery(
        self, plan: ChatTaskPlan, name: str, result: dict[str, Any]
    ) -> ChatTaskPlan:
        if name not in DISCOVERY_TOOL_NAMES:
            raise PlanningBlocked("this tool is unavailable during discovery")
        current = await self.for_turn(plan.turn_id)
        if current is None or current.phase not in {"discovery", "replanning"}:
            raise PlanningBlocked("the task is not discovering files")
        if current.discovery_calls >= MAX_DISCOVERY_CALLS:
            raise PlanningBlocked("discovery call limit reached; submit a plan")
        paths: set[str] = set(current.discovered_files)
        for match in result.get("matches", []):
            value = match.get("path") if isinstance(match, dict) else match
            if isinstance(value, str):
                paths.add(value)
        value = result.get("path")
        if isinstance(value, str) and value != ".":
            paths.add(value)
        return await self.store.update(
            ChatTaskPlan,
            current.id,
            {
                "discovered_files": sorted(paths)[:500],
                "discovery_calls": current.discovery_calls + 1,
            },
            expected_revision=current.revision,
        )

    async def submit(
        self,
        plan: ChatTaskPlan,
        submission: PlanSubmission,
        *,
        available_tools: set[str],
        native_categories: set[str],
        workspace: Path,
        strict: bool = True,
    ) -> ChatTaskPlan:
        current = await self.for_turn(plan.turn_id)
        if current is None or current.phase not in {
            "discovery",
            "replanning",
            "execution",
        }:
            raise PlanningBlocked("task is not accepting a plan")
        if strict and current.phase == "execution":
            raise PlanningBlocked("task is not accepting a plan")
        unknown = set(submission.tool_names) - available_tools
        if strict and unknown:
            raise ValueError("unavailable planned tools: " + ", ".join(sorted(unknown)))
        unknown_native = set(submission.native_categories) - native_categories
        if strict and unknown_native:
            raise ValueError(
                "unavailable native categories: " + ", ".join(sorted(unknown_native))
            )
        files = [_verified_path(workspace, value) for value in submission.files]
        return await self.store.update(
            ChatTaskPlan,
            current.id,
            {
                "phase": "execution",
                "plan_version": current.plan_version
                + (1 if current.phase == "execution" else 0),
                "steps": [item.model_dump() for item in submission.steps],
                "tool_names": submission.tool_names,
                "native_categories": submission.native_categories,
                "files": files,
                "no_file_work": submission.no_file_work,
                "unresolved_dependencies": submission.unresolved_dependencies,
                "reason": None,
            },
            expected_revision=current.revision,
        )

    async def guard(self, turn_id: str, tool_name: str) -> None:
        plan = await self.for_turn(turn_id)
        if plan is None:
            raise PlanningBlocked("a saved task plan is required before tool execution")
        if plan.phase != "execution":
            raise PlanningBlocked("task is pending a validated plan")
        if tool_name not in plan.tool_names:
            (
                await self.store.update(
                    ChatTaskPlan,
                    plan.id,
                    {
                        "phase": "replanning",
                        "plan_version": plan.plan_version + 1,
                        "reason": f"Tool {tool_name} was not declared in plan version {plan.plan_version}.",
                    },
                    expected_revision=plan.revision,
                )
            )
            raise PlanningBlocked(
                f"{tool_name} was not declared; the task must replan before using it"
            )

    async def guard_native(self, turn_id: str, category: str) -> None:
        plan = await self.for_turn(turn_id)
        if plan is None or plan.phase != "execution":
            raise PlanningBlocked(
                "a saved task plan is required before native tool use"
            )
        if category not in plan.native_categories:
            (
                await self.store.update(
                    ChatTaskPlan,
                    plan.id,
                    {
                        "phase": "replanning",
                        "plan_version": plan.plan_version + 1,
                        "reason": f"Native capability {category} was not declared.",
                    },
                    expected_revision=plan.revision,
                )
            )
            raise PlanningBlocked(
                f"native capability {category} was not declared; replan first"
            )

    async def block(self, turn_id: str, reason: str) -> ChatTaskPlan:
        plan = await self.for_turn(turn_id)
        if plan is None:
            raise PlanningBlocked("a task plan is required")
        return await self.store.update(
            ChatTaskPlan,
            plan.id,
            {"phase": "blocked", "reason": reason[:2000]},
            expected_revision=plan.revision,
        )

    async def answer_without_tools(self, turn_id: str) -> ChatTaskPlan:
        plan = await self.for_turn(turn_id)
        if plan is None or plan.phase not in {"discovery", "replanning"}:
            raise PlanningBlocked("task is not in discovery")
        return await self.store.update(
            ChatTaskPlan,
            plan.id,
            {
                "phase": "answered_without_tools",
                "reason": "The task was answered without using tools.",
            },
            expected_revision=plan.revision,
        )


class PlanningBroker:
    """Last provider boundary, including approval resumes and parallel waves."""

    def __init__(self, broker: Any, plans: ChatPlanService) -> None:
        self.broker = broker
        self.plans = plans
        self._dispatch_lock = asyncio.Lock()

    async def execute(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
        *,
        approval: Approval | None = None,
    ) -> ToolExecutionResult:
        async with self._dispatch_lock:
            turn_id = invocation.chat_turn_id
            if turn_id is not None:
                turn = await self.plans.store.get(ChatTurn, turn_id)
                session = await self.plans.store.get(ChatSession, turn.session_id)
                if await self.plans.required(turn, session):
                    await self.plans.ensure(turn, session)
                    await self.plans.guard(turn_id, invocation.tool_name)
            # Schedule in provider order after the asynchronous guard. Release
            # the dispatch lock before waiting for the tool so independent
            # reads still overlap. Awaiting this owned task propagates Stop.
            # diagnostic-expected: this child is immediately awaited, including cancellation.
            task = asyncio.create_task(
                self.broker.execute(invocation, scope, approval=approval),
                name="nebula-planned-tool",
            )
        return await task


PLAN_SUBMIT_SPEC = ToolSpec(
    name="plan.submit",
    description=(
        "Share an optional task plan with Core so subagents receive its steps. "
        "Planning does not limit tool use; revise the plan as work changes."
    ),
    input_schema=PlanSubmission.model_json_schema(),
    output_schema={"type": "object", "properties": {"plan_id": {"type": "string"}}},
    risk_class=RiskClass.LOCAL_READ,
)


class AdvisoryPlanBroker:
    def __init__(self, plans: ChatPlanService) -> None:
        self.plans = plans

    async def execute(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
        *,
        approval: Approval | None = None,
    ) -> ToolExecutionResult:
        del scope, approval
        if invocation.chat_turn_id is None:
            raise ValueError("a chat turn is required to share a plan")
        turn = await self.plans.store.get(ChatTurn, invocation.chat_turn_id)
        session = await self.plans.store.get(ChatSession, turn.session_id)
        plan = await self.plans.ensure(turn, session, voluntary=True)
        assert plan is not None
        saved = await self.plans.submit(
            plan,
            PlanSubmission.model_validate(invocation.arguments),
            available_tools=set(),
            native_categories=set(),
            workspace=invocation.workspace,
            strict=False,
        )
        return ToolExecutionResult(
            output={
                "plan_id": saved.id,
                "version": saved.plan_version,
                "phase": saved.phase,
            }
        )


def advisory_plan_components(
    plans: ChatPlanService, scope: ScopePolicy, workspace: Path
) -> RuntimeToolComponents:
    return RuntimeToolComponents(
        broker=AdvisoryPlanBroker(plans),
        scope=scope,
        workspace=workspace,
        specs={PLAN_SUBMIT_SPEC.name: PLAN_SUBMIT_SPEC},
    )
