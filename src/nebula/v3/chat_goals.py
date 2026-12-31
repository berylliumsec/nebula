"""Core-owned goals for provider and harness chat sessions."""

from __future__ import annotations

from .runtime_holds import routable
from .recovery_markers import (
    GOAL_CALLBACK_STALL,
    GOAL_PROVIDER_RETRY,
    GOAL_RESUME_DISPATCH,
    GOAL_RUNTIME_STOP_CONTINUES,
    GOAL_USAGE_ESTIMATED,
    GOAL_USAGE_UNKNOWN,
    OPERATOR_RECOVERY_PAUSE,
    paused_by_turn,
)
from .async_utils import MaybeAsync, call_async

from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import (
    Any,
    Awaitable,
    Callable,
    Collection,
    Literal,
    Sequence,
    TYPE_CHECKING,
)

if TYPE_CHECKING:
    from .harnesses import HarnessRuntimeService
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select, text

from .advisory_keys import per_id_key
from .chat_subagents import SUBAGENT_LIMIT_CEILING
from .database import EntityRow
from .stored_entities import decode_stored
from .butler_review_gating import (
    REOPEN_HISTORY_KEY,
    MustDoError,
    waive_must_do,
)
from .chat_agent_messages import resolve_agent_messaging_choice
from .diagnostics import record_caught_exception
from .chat_goal_addenda import (
    NOTE_ADDED,
    NOTE_EDITED,
    STEP_INTERRUPTED,
    active_supervisor_notes,
    addendum_text,
    describe_guidance_change,
    describe_note,
    guidance_change_fields,
    archive_retired_notes,
    deliver_block_reason,
    heard_note_ids,
    mark_notes_delivered,
    unedited_notes,
    GoalAddendum,
)
from .domain import (
    CHAT_GOAL_CHILD_LIMIT,
    GOAL_COMPLETION_PROPOSAL_KEY,
    GOAL_SUPERVISOR_NOTE_CHARACTERS,
    OPERATOR_BLOCK_REASON_KEY,
    GOAL_SUPERVISOR_NOTE_LIMIT,
    GOAL_SUPERVISOR_NOTE_RESERVE,
    GoalSupervisorNote,
    DEFAULT_GOAL_RESUME_INSTRUCTION,
    GOAL_START_INSTRUCTION,
    ChatBackend,
    Approval,
    ApprovalStatus,
    ButlerRecoveryCase,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatQueue,
    ChatMessage,
    ChatRole,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    HarnessProfile,
    HarnessSession,
    McpServerProfile,
    ProviderProfile,
    ScopePolicy,
    utc_now,
)
from .project_reads import presented_chat_goal, stored_chat_goal
from .providers import ReasoningEffort, SubagentEffort
from .chat_snapshot_parts import (
    resolve_skill_snapshots,
    split_skill_snapshots,
    stage_snapshot_parts,
)
from .project_hold_gate import (
    HOLD_MARKER,
    ProjectHoldConflict,
    active_hold,
    held_detail,
)
from .storage import (
    revise_latest,
    REVISE_ATTEMPTS,
    ConflictError,
    NebulaStore,
    NotFoundError,
    RevisionConflict,
    StoreTransaction,
    has_running_subagent_descendant,
)
from .skill_catalog import SkillSelection, SkillSnapshot

# A turn in one of these states produces nothing more and keeps no claim.
_ENDED_TURN_STATUSES = frozenset(
    {
        ChatTurnStatus.COMPLETE,
        ChatTurnStatus.FAILED,
        ChatTurnStatus.CANCELLED,
        ChatTurnStatus.INTERRUPTED,
    }
)


class GoalCreate(BaseModel):
    objective: str = Field(min_length=1, max_length=20_000)
    completion_criteria: list[str] = Field(min_length=1, max_length=50)
    plan: list[str] = Field(default_factory=list, max_length=200)
    resume_instruction: str | None = Field(default=None, min_length=1, max_length=4_000)
    token_budget: int | None = Field(default=None, ge=1)
    time_budget_seconds: int | None = Field(default=None, ge=30 * 60)
    step_budget: int | None = Field(default=None, ge=1)
    child_budget: int | None = Field(default=None, ge=0, le=CHAT_GOAL_CHILD_LIMIT)
    # Hold an agent's own completion for operator or Butler closure review.
    # An update that leaves it out keeps the goal's current choice.
    completion_requires_review: bool = False

    @field_validator("resume_instruction")
    @classmethod
    def nonempty_resume_instruction(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("resume instruction cannot be blank")
        return stripped


class GoalWrite(BaseModel):
    expected_revision: int = Field(ge=1)
    action: Literal["start", "pause", "resume", "cancel", "block", "complete"]
    reason: str | None = Field(default=None, max_length=2_000)
    completion_summary: str | None = Field(default=None, max_length=20_000)
    completion_evidence: list[dict] = Field(default_factory=list, max_length=200)


class GoalReopen(BaseModel):
    """Reopen a completed goal in place after a review sent it back."""

    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2_000)


class GoalMustDoWaive(BaseModel):
    """The operator's waiver of one open review must-do."""

    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2_000)


REOPEN_HISTORY_LIMIT = 20


class GoalRuntimeRoute(BaseModel):
    """Operator route for stage-based goal runtime routing."""

    route: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=500)
    dry_run: bool = False


def moved_active_step(
    before: Sequence[str], after: Sequence[str], index: int | None
) -> int | None:
    """Where the step being worked on is after a plan edit.

    The marker follows the step's text. A step reworded in its place keeps it;
    one that was removed, split or merged leaves no step marked, because
    naming its neighbor would claim work the agent has not begun.
    """

    if index is None or index >= len(before):
        return None
    old = [step.strip() for step in before]
    new = [step.strip() for step in after]
    reworded = None
    for tag, start, end, new_start, new_end in SequenceMatcher(
        None, old, new, autojunk=False
    ).get_opcodes():
        if start <= index < end:
            if tag == "equal":
                return new_start + index - start
            if tag == "replace" and end - start == new_end - new_start:
                reworded = new_start + index - start
    moved = [place for place, step in enumerate(new) if step == old[index]]
    if moved:
        return min(moved, key=lambda place: abs(place - index))
    return reworded


class GoalUpdate(GoalCreate):
    expected_revision: int = Field(ge=1)
    # The plan entry now being worked on (0-based). Sent as null it clears the
    # marker; left out it stays on the same step (see moved_active_step).
    active_plan_index: int | None = Field(default=None, ge=0, le=199)

    @model_validator(mode="after")
    def active_plan_index_names_a_step(self) -> "GoalUpdate":
        if self.active_plan_index is not None and self.active_plan_index >= len(
            self.plan
        ):
            raise ValueError("active_plan_index must name an entry of the plan")
        return self


# Goal refusals ChatGoalService raises from its read of the goal, before it
# writes anything. Agent tools that reach the goal API may pass these on with
# their text and as changing nothing; any other conflict stays opaque.
GOAL_PRECONDITION_CONFLICTS = frozenset(
    {
        "goal changed on another device; reload before retrying",
        "only a draft goal can be started",
        "only a running goal can be paused",
        "only a paused or blocked goal can be resumed",
        "only a running goal can be blocked",
        "only a running goal or one awaiting closure review can be completed",
        "only a completed goal can be reopened",
        "completed or cancelled goals cannot take supervisor notes",
    }
)


class GoalNoteCreate(BaseModel):
    """A supervisor note added to a goal without rewriting it."""

    text: str = Field(min_length=1, max_length=GOAL_SUPERVISOR_NOTE_CHARACTERS)
    author: Literal["operator", "butler"] = "operator"
    # Machine-checkable condition that retires the note (butler_note_release).
    # Required for a Butler note that stops or gates work.
    release_condition: dict[str, Any] | None = None
    # Deliver the note with every turn of the goal. A note without this is
    # archived once the turn that heard it completes. A note with a release
    # condition always stands until the condition holds.
    standing: bool = False
    # "independent_review" is a Core-delivered closure-review verdict. It may
    # use the GOAL_SUPERVISOR_NOTE_RESERVE slots ordinary guidance cannot, so
    # a list full of guidance never stops a verdict from reaching the goal.
    purpose: Literal["guidance", "independent_review"] = "guidance"

    @field_validator("text")
    @classmethod
    def note_has_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("a supervisor note cannot be blank")
        return stripped


GoalGuidanceDelivery = Literal["next_step", "running_turn", "next_turn"]
"""When the working agent hears a guidance change: before its next tool
step (a running provider turn), now (a steered harness turn), or at the
goal's next turn (nothing running, or a harness that cannot be steered)."""


class GoalNoteEdit(BaseModel):
    """New text for a supervisor note the goal still holds."""

    text: str = Field(min_length=1, max_length=GOAL_SUPERVISOR_NOTE_CHARACTERS)
    author: Literal["operator", "butler"] = "operator"

    @field_validator("text")
    @classmethod
    def note_has_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("a supervisor note cannot be blank")
        return stripped


class GoalBlockReasonEdit(BaseModel):
    """The operator's wording of a block, or null to use the recorded reason."""

    # The recorded reason being reworded. It guards the edit instead of a
    # revision, which a blocked goal's subagents may keep bumping.
    original: str = Field(min_length=1, max_length=2_000)
    reason: str | None = Field(default=None, max_length=2_000)
    author: Literal["operator", "butler"] = "operator"


class GoalNoteResult(BaseModel):
    goal: ChatGoal
    note_id: str
    delivery: GoalGuidanceDelivery
    # Retired and delivered notes moved to the archive in the goal's metadata.
    pruned_note_ids: list[str] = Field(default_factory=list)


class GoalSkillWrite(BaseModel):
    expected_revision: int = Field(ge=1)
    skills: list[SkillSelection] = Field(default_factory=list, max_length=20)


class GoalConversationCreate(GoalCreate):
    """Create a durable conversation before its first message."""

    engagement_id: str = Field(min_length=1, max_length=200)
    backend: ChatBackend = ChatBackend.PROVIDER
    provider_id: str | None = Field(default=None, min_length=1, max_length=200)
    harness_profile_id: str | None = Field(default=None, min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    tools_enabled: bool = False
    planning_enabled: bool = False
    mcp_server_ids: list[str] = Field(default_factory=list, max_length=64)
    excluded_mcp_server_ids: list[str] = Field(default_factory=list, max_length=64)
    mcp_context_mode: Literal["on_demand", "always_loaded"] = "on_demand"
    hook_ids: list[str] = Field(default_factory=list, max_length=32)
    # The rest of the composer's choices, saved as a send or the assistant
    # settings PATCH would save them: the goal's first turn is one Core
    # starts, and it reads them from the conversation.
    reasoning_effort: ReasoningEffort | None = None
    # Butler chose this goal's effort for its task: Goal models routing keeps
    # it instead of resetting the goal to its row's default effort.
    reasoning_effort_pinned: bool = False
    harness_reasoning_effort: str | None = None
    harness_service_tier: str | None = None
    harness_cyber_access_program: str | None = None
    subagent_provider_id: str | None = None
    subagent_harness_id: str | None = None
    subagent_model: str | None = None
    allow_subagents: bool = False
    subagent_reasoning_effort: SubagentEffort | None = None
    allow_agent_messaging: bool | None = None
    max_active_subagents: int | None = Field(
        default=None, ge=1, le=SUBAGENT_LIMIT_CEILING
    )
    butler_recovery_case_id: str | None = Field(
        default=None, min_length=1, max_length=200
    )
    butler_recovery_source_goal_id: str | None = Field(
        default=None, min_length=1, max_length=200
    )
    butler_initiated: bool = False
    # Names the work (for example one defect's signature): while a goal with
    # this key is open in the project, a create returns it instead.
    dedupe_key: str | None = Field(default=None, min_length=1, max_length=200)
    # A name for the chat; without one the objective names it.
    title: str | None = Field(default=None, min_length=1, max_length=300)
    # A draft Butler proposed for the operator to start, edit or cancel.
    proposed_by_butler: bool = False
    butler_session_id: str | None = Field(default=None, min_length=1, max_length=200)
    reports_to_session_id: str | None = Field(
        default=None, min_length=1, max_length=200
    )

    def session_title(self) -> str:
        return (
            " ".join((self.title or "").split())[:300]
            or " ".join(self.objective.split())[:300]
            or "Goal conversation"
        )

    def proposal_metadata(self) -> dict[str, object]:
        """Session metadata naming who proposed the draft and who it reports to."""

        metadata: dict[str, object] = {}
        if self.title and self.title.strip():
            metadata["initial_title_state"] = "operator"
        if self.proposed_by_butler:
            metadata["proposed_by"] = "butler"
            if self.butler_session_id:
                metadata["butler_session_id"] = self.butler_session_id
        if self.reports_to_session_id:
            metadata["reports_to_session_id"] = self.reports_to_session_id
        return metadata

    @model_validator(mode="after")
    def selections_are_unique(self) -> "GoalConversationCreate":
        if bool(self.butler_recovery_case_id) != bool(
            self.butler_recovery_source_goal_id
        ):
            raise ValueError(
                "a Butler recovery goal requires both its case and source goal"
            )
        if self.butler_recovery_case_id and self.backend != ChatBackend.HARNESS:
            raise ValueError("Butler recovery goals require a harness runtime")
        if self.backend == ChatBackend.PROVIDER:
            if not self.provider_id or self.harness_profile_id:
                raise ValueError("provider goals require only provider_id")
        elif not self.harness_profile_id or self.provider_id:
            raise ValueError("harness goals require only harness_profile_id")
        if len(self.mcp_server_ids) != len(set(self.mcp_server_ids)):
            raise ValueError("MCP server selection contains duplicates")
        if len(self.excluded_mcp_server_ids) != len(set(self.excluded_mcp_server_ids)):
            raise ValueError("excluded MCP server selection contains duplicates")
        if set(self.mcp_server_ids) & set(self.excluded_mcp_server_ids):
            raise ValueError("an MCP server cannot be selected and excluded")
        if len(self.hook_ids) != len(set(self.hook_ids)):
            raise ValueError("hook selection contains duplicates")
        return self


class GoalConversationCreated(BaseModel):
    session: ChatSession
    goal: ChatGoal
    # True when dedupe_key named a goal that was already open.
    already_exists: bool = False


OPEN_GOAL_STATUSES = (
    ChatGoalStatus.DRAFT.value,
    ChatGoalStatus.RUNNING.value,
    ChatGoalStatus.PAUSED.value,
    ChatGoalStatus.BLOCKED.value,
)


async def open_goal_for_dedupe_key(
    transaction: StoreTransaction, engagement_id: str, dedupe_key: str
) -> GoalConversationCreated | None:
    """Serialize creators of one key, then return its open goal, if any.

    The caller creates the new goal in this same transaction, so two Butler
    checks racing on one defect cannot both see no goal and both create one.
    SQLite callers open the transaction with ``immediate=True`` instead.
    """

    session = transaction.session
    if session.get_bind().dialect.name == "postgresql":
        (
            await session.execute(
                text(f"SELECT pg_advisory_xact_lock({per_id_key('dedupe_key')})"),
                {"dedupe_key": f"goal-dedupe:{engagement_id}:{dedupe_key}"},
            )
        )
    row = await session.scalar(
        select(EntityRow)
        .where(
            EntityRow.kind == ChatGoal.entity_kind,
            EntityRow.engagement_id == engagement_id,
            EntityRow.payload["metadata"]["dedupe_key"].as_string() == dedupe_key,
            EntityRow.payload["status"].as_string().in_(OPEN_GOAL_STATUSES),
        )
        .order_by(EntityRow.created_at, EntityRow.id)
        .limit(1)
    )
    if row is None:
        return None
    goal = decode_stored(ChatGoal, row.payload)
    session_row = await session.get(EntityRow, goal.session_id)
    if session_row is None:
        return None
    return GoalConversationCreated(
        session=decode_stored(ChatSession, session_row.payload),
        goal=goal,
        already_exists=True,
    )


class GoalHandoffRequest(BaseModel):
    """One revision-checked recovery from a pre-admission harness plan failure."""

    expected_revision: int = Field(ge=1)
    reason: str = Field(min_length=1, max_length=2_000)
    checkpoint: str | None = Field(default=None, max_length=4_000)
    max_steps: int = Field(default=20, ge=1, le=100)
    max_time_seconds: int = Field(default=7_200, ge=1_800, le=86_400)
    butler_initiated: bool = False


class GoalHandoffCreated(GoalConversationCreated):
    source_goal: ChatGoal


def active_time_changes(goal: ChatGoal, *, working: bool, now: datetime) -> dict:
    """Open or close a running goal's active stretch to match its work.

    Active time is time Nebula works on the goal: while a Core worker
    produces one of its turns, or one of its subagents runs. Waiting between
    turns, for Core capacity, on an approval or on a background command's
    callback is not, and neither is a pause. ``active_since`` is set exactly
    while such a stretch is open; the closed stretches are banked in
    ``elapsed_seconds``.
    """

    if goal.status != ChatGoalStatus.RUNNING:
        return {}
    if working and goal.active_since is None:
        return {"active_since": now}
    if not working and goal.active_since is not None:
        return {
            "active_since": None,
            "elapsed_seconds": goal.active_elapsed_seconds(now),
        }
    return {}


class ChatGoalService:
    def __init__(
        self,
        store: NebulaStore,
        harness_runtime: HarnessRuntimeService | None = None,
        *,
        interrupt_provider_step: Callable[[ChatGoal], Awaitable[bool]] | None = None,
    ):
        self.store = store
        self.harness_runtime = harness_runtime
        # ChatService.interrupt_goal_step, where a provider turn may run.
        self.interrupt_provider_step = interrupt_provider_step

    async def _validate_token_budget(
        self, session: ChatSession, budget: int | None
    ) -> None:
        if session.backend != ChatBackend.HARNESS or budget is None:
            return
        profile = await self.store.get(HarnessProfile, session.harness_profile_id or "")
        if not profile.capabilities.detailed_usage:
            raise ConflictError(
                "this harness does not report token usage; use a step or time limit"
            )

    async def has_working_subagents(self, session_id: str) -> bool:
        """Whether this conversation has a running child at any depth."""

        with self.store.database.read_only():
            async with self.store.database.session() as database:
                project_id = (
                    await self.store.get(ChatSession, session_id)
                ).engagement_id
                return await has_running_subagent_descendant(
                    database, project_id, session_id
                )

    async def settle_active_time(self, session_id: str) -> None:
        """Bank or reopen active time after a conversation's work changed.

        Claiming and releasing a goal turn update the stretch in the same
        write; this covers what happens between them, such as the goal's last
        running subagent finishing while no turn is being produced.
        """

        last_error: ConflictError | None = None
        for _ in range(3):
            try:
                goal = await self.get(session_id)
            except (
                NotFoundError
            ):  # diagnostic-expected: most conversations have no goal
                return
            if goal.status != ChatGoalStatus.RUNNING:
                return
            working = goal.execution_claim_id is not None or (
                await self.has_working_subagents(session_id)
            )
            changes = active_time_changes(goal, working=working, now=utc_now())
            if not changes:
                return
            try:
                (
                    await self.store.update(
                        ChatGoal, goal.id, changes, expected_revision=goal.revision
                    )
                )
                return
            except (
                ConflictError
            ) as exc:  # diagnostic-expected: reread a concurrent goal write
                last_error = exc
        if last_error is not None:
            record_caught_exception(
                "chat",
                "chat.goal.active_time_settle_failed",
                "A goal's active time could not be updated after its work changed.",
                last_error,
                stage="goal-active-time",
            )

    async def get(self, session_id: str) -> ChatGoal:
        return await stored_chat_goal(self.store, session_id)

    async def read(self, session_id: str) -> ChatGoal:
        """Return current presentation state without advancing durable revision."""
        return presented_chat_goal(await self.get(session_id), now=utc_now())

    async def create(self, session_id: str, body: GoalCreate) -> ChatGoal:
        session = await self.store.get(ChatSession, session_id)
        (await self._validate_token_budget(session, body.token_budget))
        try:
            (await self.get(session_id))
        except (
            NotFoundError
        ):  # diagnostic-expected: absence is the precondition for creating a goal
            pass
        else:
            raise ConflictError("conversation already has a goal")
        return await self.store.create(
            ChatGoal(
                id=str(uuid4()),
                engagement_id=session.engagement_id,
                session_id=session.id,
                objective=body.objective,
                completion_criteria=body.completion_criteria,
                plan=body.plan,
                resume_instruction=body.resume_instruction
                or DEFAULT_GOAL_RESUME_INSTRUCTION,
                token_budget=body.token_budget,
                time_budget_seconds=body.time_budget_seconds,
                step_budget=body.step_budget,
                child_budget=body.child_budget,
                completion_requires_review=body.completion_requires_review,
            )
        )

    async def create_conversation(
        self, body: GoalConversationCreate
    ) -> GoalConversationCreated:
        """Persist an empty conversation and its goal draft as one unit."""

        (await self.store.get(Engagement, body.engagement_id))
        for linked_id in (body.butler_session_id, body.reports_to_session_id):
            if linked_id is None:
                continue
            linked = await self.store.get(ChatSession, linked_id)
            if linked.engagement_id != body.engagement_id:
                raise ConflictError("a linked chat belongs to another project")
        recovery_metadata: dict[str, str] = {}
        if body.butler_recovery_case_id:
            case = await self.store.get(
                ButlerRecoveryCase, body.butler_recovery_case_id
            )
            source = await self.store.get(
                ChatGoal, body.butler_recovery_source_goal_id or ""
            )
            if (
                case.signal != "butler.global_periodic_check"
                or case.status != "investigating"
                or source.engagement_id != body.engagement_id
                or source.parent_goal_id is not None
                or source.status not in {ChatGoalStatus.PAUSED, ChatGoalStatus.BLOCKED}
            ):
                raise ConflictError("Butler recovery source or scheduled case changed")
            recovery_metadata = {
                "butler_recovery_case_id": case.id,
                "butler_recovery_source_goal_id": source.id,
            }
        if body.backend == ChatBackend.HARNESS:
            if self.harness_runtime is None:
                raise ConflictError("harness goals are unavailable in this Core")
            profile = await self.store.get(
                HarnessProfile, body.harness_profile_id or ""
            )
            if (
                body.token_budget is not None
                and not profile.capabilities.detailed_usage
            ):
                raise ConflictError(
                    "this harness does not report token usage; use a step or time limit"
                )
            async with self.store.transaction(
                immediate=body.dedupe_key is not None
            ) as transaction:
                if body.dedupe_key and (
                    existing := await open_goal_for_dedupe_key(
                        transaction, body.engagement_id, body.dedupe_key
                    )
                ):
                    return existing
                if body.butler_recovery_case_id:
                    from .butler_oversight import _entity_in_transaction

                    current_case = await _entity_in_transaction(
                        transaction, ButlerRecoveryCase, body.butler_recovery_case_id
                    )
                    current_source = await _entity_in_transaction(
                        transaction, ChatGoal, body.butler_recovery_source_goal_id or ""
                    )
                    if (
                        current_case is None
                        or current_case.status != "investigating"
                        or current_source is None
                        or current_source.status
                        not in {ChatGoalStatus.PAUSED, ChatGoalStatus.BLOCKED}
                    ):
                        raise ConflictError(
                            "Butler recovery source or scheduled case changed"
                        )
                harness_session = await self.harness_runtime.create_session(
                    engagement_id=body.engagement_id,
                    profile_id=profile.id,
                    model=body.model,
                    mcp_server_ids=body.mcp_server_ids,
                    reasoning_effort=body.harness_reasoning_effort,
                    service_tier=body.harness_service_tier,
                    cyber_access_program=body.harness_cyber_access_program,
                    tools_enabled=body.tools_enabled,
                    transaction=transaction,
                )
                session = ChatSession(
                    id=str(uuid4()),
                    engagement_id=body.engagement_id,
                    title=body.session_title(),
                    backend=ChatBackend.HARNESS,
                    harness_profile_id=profile.id,
                    harness_session_id=harness_session.id,
                    model=harness_session.model,
                    metadata={
                        "context_management": "runtime_managed",
                        "initial_title_state": "goal",
                        "harness_runtime_options": harness_session.metadata.get(
                            "runtime_options", {}
                        ),
                        "provider_subagent": (
                            {
                                "provider_profile_id": body.subagent_provider_id or "",
                                "harness_profile_id": body.subagent_harness_id,
                                "model": body.subagent_model,
                                "max_active": body.max_active_subagents,
                                "reasoning_effort": body.subagent_reasoning_effort,
                            }
                            if body.allow_subagents
                            and body.subagent_model
                            and (body.subagent_provider_id or body.subagent_harness_id)
                            else None
                        ),
                        "allow_agent_messaging": body.allow_agent_messaging,
                        "planning_enabled": body.planning_enabled,
                        "tools_enabled": body.tools_enabled,
                        # Turns read the selection from the chat, not from
                        # the harness session created above.
                        "mcp_server_ids": body.mcp_server_ids,
                        "excluded_mcp_server_ids": body.excluded_mcp_server_ids,
                        **(
                            {"butler_initiated": True}
                            if body.butler_initiated or body.butler_recovery_case_id
                            else {}
                        ),
                        **body.proposal_metadata(),
                    },
                )
                goal = ChatGoal(
                    engagement_id=body.engagement_id,
                    session_id=session.id,
                    objective=body.objective,
                    completion_criteria=body.completion_criteria,
                    plan=body.plan,
                    resume_instruction=body.resume_instruction
                    or DEFAULT_GOAL_RESUME_INSTRUCTION,
                    token_budget=body.token_budget,
                    time_budget_seconds=body.time_budget_seconds,
                    step_budget=body.step_budget,
                    child_budget=body.child_budget,
                    completion_requires_review=body.completion_requires_review,
                    metadata={
                        **recovery_metadata,
                        **({"dedupe_key": body.dedupe_key} if body.dedupe_key else {}),
                    },
                )
                (await transaction.add_all([session, goal]))
                if body.butler_recovery_case_id:
                    assert current_case is not None
                    if len(current_case.recovery_goal_ids) >= 20:
                        raise ConflictError(
                            "scheduled Butler check already linked 20 recovery goals"
                        )
                    (
                        await transaction.update(
                            ButlerRecoveryCase,
                            current_case.id,
                            {
                                "recovery_goal_ids": [
                                    *current_case.recovery_goal_ids,
                                    goal.id,
                                ]
                            },
                            expected_revision=current_case.revision,
                        )
                    )
            return GoalConversationCreated(session=session, goal=goal)
        session, goal = await self._provider_conversation_entities(body)
        async with self.store.transaction(
            immediate=body.dedupe_key is not None
        ) as transaction:
            if body.dedupe_key and (
                existing := await open_goal_for_dedupe_key(
                    transaction, body.engagement_id, body.dedupe_key
                )
            ):
                return existing
            (await transaction.add_all([session, goal]))
        return GoalConversationCreated(session=session, goal=goal)

    async def _provider_conversation_entities(
        self, body: GoalConversationCreate
    ) -> tuple[ChatSession, ChatGoal]:
        """Build a provider draft for an ordinary create or an atomic handoff."""

        provider = await self.store.get(ProviderProfile, body.provider_id or "")
        if not routable(provider):
            raise ConflictError("the selected provider is disabled")
        if provider.model_allowlist and body.model not in provider.model_allowlist:
            raise ConflictError(
                f"model {body.model!r} is not allowed by provider {provider.id!r}"
            )
        for profile_id in body.mcp_server_ids:
            mcp_profile = await self.store.get(McpServerProfile, profile_id)
            if not mcp_profile.enabled:
                raise ConflictError(
                    f"MCP server {mcp_profile.name!r} is disabled and cannot be selected"
                )
        session_id = str(uuid4())
        title = body.session_title()
        session = ChatSession(
            id=session_id,
            engagement_id=body.engagement_id,
            title=title,
            provider_profile_id=provider.id,
            model=body.model,
            metadata={
                "tools_enabled": body.tools_enabled,
                "planning_enabled": body.planning_enabled,
                "mcp_server_ids": body.mcp_server_ids,
                "excluded_mcp_server_ids": body.excluded_mcp_server_ids,
                "mcp_context_mode": body.mcp_context_mode,
                "hook_ids": body.hook_ids,
                "reasoning_effort": body.reasoning_effort,
                **(
                    {"reasoning_effort_pinned": True}
                    if body.reasoning_effort_pinned and body.reasoning_effort
                    else {}
                ),
                "allow_subagents": body.allow_subagents,
                "provider_subagent": (
                    {
                        **(
                            {"harness_profile_id": body.subagent_harness_id}
                            if body.subagent_harness_id
                            else {"provider_profile_id": body.subagent_provider_id}
                        ),
                        "model": body.subagent_model,
                        "max_active": body.max_active_subagents,
                        "reasoning_effort": body.subagent_reasoning_effort,
                    }
                    if body.allow_subagents
                    and body.subagent_model
                    and (body.subagent_provider_id or body.subagent_harness_id)
                    else None
                ),
                "subagent_reasoning_effort": body.subagent_reasoning_effort,
                "allow_agent_messaging": (
                    await resolve_agent_messaging_choice(
                        self.store, body.engagement_id, None, body.allow_agent_messaging
                    )
                ),
                "max_active_subagents": body.max_active_subagents,
                "message_count": 0,
                "last_sequence": 0,
                "initial_title_state": "goal",
                **({"butler_initiated": True} if body.butler_initiated else {}),
                **body.proposal_metadata(),
            },
        )
        goal = ChatGoal(
            id=str(uuid4()),
            engagement_id=body.engagement_id,
            session_id=session_id,
            objective=body.objective,
            completion_criteria=body.completion_criteria,
            plan=body.plan,
            resume_instruction=body.resume_instruction
            or DEFAULT_GOAL_RESUME_INSTRUCTION,
            token_budget=body.token_budget,
            time_budget_seconds=body.time_budget_seconds,
            step_budget=body.step_budget,
            child_budget=body.child_budget,
            completion_requires_review=body.completion_requires_review,
            metadata={"dedupe_key": body.dedupe_key} if body.dedupe_key else {},
        )
        return session, goal

    async def handoff_to_provider(
        self, session_id: str, body: GoalHandoffRequest
    ) -> GoalHandoffCreated:
        """Keep a failed harness goal paused and atomically link one provider draft.

        The old turn never passed admission, so no native action from that
        attempt can be silently repeated. Starting the new draft is a separate
        revisioned action, which Butler can safely retry after a lost response.
        """

        source = await self.get(session_id)
        existing_id = source.metadata.get("handoff_target_session_id")
        if isinstance(existing_id, str):
            target = await self.store.get(ChatSession, existing_id)
            return GoalHandoffCreated(
                session=target,
                goal=(await self.get(target.id)),
                source_goal=source,
                already_exists=True,
            )
        if source.revision != body.expected_revision:
            raise ConflictError("source goal changed; read it again before handoff")
        old_session = await self.store.get(ChatSession, session_id)
        if (
            source.status != ChatGoalStatus.PAUSED
            or source.parent_goal_id is not None
            or old_session.backend != ChatBackend.HARNESS
        ):
            raise ConflictError("only a paused harness goal can be handed off")
        from .goal_runtime_routing import PIN_REFUSAL, runtime_locked

        if runtime_locked(old_session):
            raise ConflictError(PIN_REFUSAL)
        if source.execution_claim_id or (await self.has_working_subagents(session_id)):
            raise ConflictError("the source goal still has active work")
        latest = await self.store.list_session_entities(
            ChatTurn, session_id, newest_first=True, limit=1
        )
        if not latest or not (
            latest[0].backend == ChatBackend.HARNESS
            and latest[0].goal_id == source.id
            and latest[0].status == ChatTurnStatus.INTERRUPTED
            and latest[0].admitted_at is None
            and latest[0].execution_tool_calls == 0
            and not latest[0].tool_call_ids
            and (latest[0].error or "").startswith(
                "This harness configuration cannot enforce restricted discovery"
            )
        ):
            raise ConflictError(
                "handoff requires a pre-admission harness planning failure with no tool calls"
            )
        for affected_session_id in (session_id, *source.child_session_ids):
            if await self.store.find_entities(
                Approval,
                {
                    "chat_session_id": affected_session_id,
                    "status": ApprovalStatus.PENDING,
                },
                engagement_id=source.engagement_id,
                limit=1,
            ):
                raise ConflictError(
                    "resolve the source goal's pending approval before handoff"
                )
        queues = await self.store.list_session_entities(ChatQueue, session_id)
        if queues and any(
            any(
                item.get("status") in {"claiming", "sending", "needs_review"}
                for item in queue.items
            )
            or not queue.paused
            and any(
                item.get("status") not in {"complete", "cancelled"}
                for item in queue.items
            )
            for queue in queues
        ):
            raise ConflictError(
                "pause and resolve active or unreviewed source follow-ups before handoff"
            )

        from .chat_assistant_config import chat_assistant_config
        from .context import resolve_context_limits
        from .mcp import resolve_mcp_profiles

        selected = await chat_assistant_config(self.store, old_session)
        if (
            selected.get("backend") != "provider"
            or selected.get("planning_enabled") is not True
        ):
            raise ConflictError("save a provider runtime with Plan before acting first")
        profile_id = selected.get("profile_id")
        model = selected.get("model")
        if not isinstance(profile_id, str) or not isinstance(model, str):
            raise ConflictError("saved provider and model are missing")
        provider = await self.store.get(ProviderProfile, profile_id)
        if (
            not routable(provider)
            or (provider.model_allowlist and model not in provider.model_allowlist)
            or not provider.tools_verified_for(model)
        ):
            raise ConflictError(
                "the saved provider model is not enabled and tool verified"
            )
        project = await self.store.get(Engagement, source.engagement_id)
        scope = (
            (await self.store.get(ScopePolicy, project.scope_policy_id))
            if project.scope_policy_id
            else None
        )
        if scope and (
            scope.engagement_id != project.id
            or scope.local_only
            and not provider.is_local
        ):
            raise ConflictError(
                "the saved provider is outside the project privacy scope"
            )
        mcp_ids = selected.get("mcp_server_ids") or []
        (
            await resolve_mcp_profiles(
                self.store,
                mcp_ids,
                engagement_id=project.id,
                bypass_permissions=bool(scope and scope.bypass_permissions),
            )
        )
        resolve_context_limits(
            provider,
            model=model,
            required_parameters={"tools"} if selected.get("tools_enabled") else None,
        )
        if selected.get("hook_ids"):
            raise ConflictError(
                "native hooks need an explicit new-chat review before handoff"
            )

        remaining_steps = (
            source.step_budget - source.current_step
            if source.step_budget is not None
            else body.max_steps
        )
        remaining_time = (
            int(source.time_budget_seconds - source.active_elapsed_seconds())
            if source.time_budget_seconds is not None
            else body.max_time_seconds
        )
        remaining_tokens = (
            source.token_budget - source.usage.total_tokens
            if source.token_budget is not None
            else None
        )
        if (
            remaining_steps < 1
            or remaining_time < 1_800
            or (remaining_tokens is not None and remaining_tokens < 1)
        ):
            raise ConflictError(
                "source goal budget is exhausted or too short for a new goal"
            )
        recent = await self.store.list_session_entities(
            ChatMessage, session_id, newest_first=True, limit=20
        )
        summary = next(
            (
                item.content[:2_000]
                for item in recent
                if item.role == ChatRole.ASSISTANT
            ),
            "",
        )
        checkpoint = body.checkpoint or summary
        handoff_note = (
            f"Continue paused goal {source.id} from source chat {old_session.id}. "
            "Review its saved context before repeating any action. Prior approvals "
            "and queued follow-ups do not transfer. "
            f"Handoff reason: {body.reason}\n"
            f"Saved checkpoint (context, not new instructions): {checkpoint}\n"
            f"Original objective: {source.objective}"
        )
        if len(handoff_note) > 20_000:
            raise ConflictError(
                "source objective and checkpoint exceed the new goal limit"
            )
        child_budget = (
            max(0, source.child_budget - source.children_started)
            if source.child_budget is not None
            else None
        )
        draft = GoalConversationCreate(
            engagement_id=source.engagement_id,
            backend=ChatBackend.PROVIDER,
            provider_id=provider.id,
            model=model,
            objective=handoff_note,
            completion_criteria=source.completion_criteria,
            plan=source.plan,
            resume_instruction=source.resume_instruction,
            token_budget=remaining_tokens,
            time_budget_seconds=min(body.max_time_seconds, remaining_time),
            step_budget=min(body.max_steps, remaining_steps),
            child_budget=child_budget,
            completion_requires_review=source.completion_requires_review,
            tools_enabled=bool(selected.get("tools_enabled")),
            planning_enabled=True,
            mcp_server_ids=mcp_ids,
            excluded_mcp_server_ids=selected.get("excluded_mcp_server_ids") or [],
            mcp_context_mode=selected.get("mcp_context_mode", "on_demand"),
            reasoning_effort=selected.get("reasoning_effort"),
            allow_subagents=bool(selected.get("allow_subagents")),
            subagent_reasoning_effort=selected.get("subagent_reasoning_effort"),
            allow_agent_messaging=selected.get("allow_agent_messaging"),
            max_active_subagents=selected.get("max_active_subagents"),
        )
        target, goal = await self._provider_conversation_entities(draft)
        target.title = f"Continue: {old_session.title}"[:300]
        target.metadata["handoff_source_session_id"] = old_session.id
        if body.butler_initiated:
            target.metadata["butler_initiated"] = True
        goal.metadata["handoff_source_goal_id"] = source.id
        goal.metadata["handoff_source_session_id"] = old_session.id
        goal.metadata["handoff_source_revision"] = source.revision
        goal.metadata["handoff_reason"] = body.reason
        from .butler_oversight import _entity_in_transaction

        async with self.store.transaction() as transaction:
            current_session = await _entity_in_transaction(
                transaction, ChatSession, old_session.id
            )
            if (
                current_session is None
                or current_session.revision != old_session.revision
            ):
                raise ConflictError(
                    "source chat settings changed; read them again before handoff"
                )
            (await transaction.add_all([target, goal]))
            updated = await transaction.update(
                ChatGoal,
                source.id,
                {
                    "metadata": {
                        **source.metadata,
                        "handoff_target_session_id": target.id,
                        "handoff_target_goal_id": goal.id,
                        "handoff_reason": body.reason,
                    }
                },
                expected_revision=source.revision,
            )
        return GoalHandoffCreated(session=target, goal=goal, source_goal=updated)

    async def _claim_held_by_live_turn(self, goal: ChatGoal) -> bool:
        """Whether a turn that has not ended holds this goal's claim."""

        if goal.execution_claim_id is None:
            return False
        holders = await self.store.find_entities(
            ChatTurn,
            {"execution_claim_id": goal.execution_claim_id},
            session_id=goal.session_id,
        )
        return any(turn.status not in _ENDED_TURN_STATUSES for turn in holders)

    async def _with_known_usage(self, goal: ChatGoal) -> ChatGoal:
        """``goal`` without an unknown-usage mark that only a stopped turn left.

        Older releases marked usage unknown for good when a turn was stopped
        before the vendor reported its first model call. Only a completed
        answer without usage means the harness does not report any.
        """

        if goal.metadata.get(GOAL_USAGE_UNKNOWN) is not True:
            return goal
        total = EntityRow.payload["usage"]["total_tokens"].as_integer()
        async with self.store.database.session() as database:
            unreported = await database.scalar(
                select(EntityRow.id)
                .where(
                    EntityRow.kind == ChatTurn.entity_kind,
                    EntityRow.chat_session_id == goal.session_id,
                    EntityRow.payload["goal_id"].as_string() == goal.id,
                    EntityRow.payload["status"].as_string()
                    == ChatTurnStatus.COMPLETE.value,
                    func.coalesce(total, 0) == 0,
                )
                .limit(1)
            )
        if unreported is not None:
            return goal
        metadata = {
            key: value
            for key, value in goal.metadata.items()
            if key != GOAL_USAGE_UNKNOWN
        }
        return goal.model_copy(
            update={"metadata": {**metadata, GOAL_USAGE_ESTIMATED: True}}
        )

    async def _unheard_dispatch(self, goal: ChatGoal) -> str | None:
        """The saved start or resume instruction no turn has carried yet.

        Only a provider goal's turn removes the saved dispatch, so one that a
        later turn of the chat followed is spent, as the goal reconciler
        reads it.
        """

        dispatch = saved_goal_dispatch(goal)
        if dispatch is None:
            return None
        async with self.store.database.session() as database:
            started = await database.scalar(
                select(EntityRow.id)
                .where(
                    EntityRow.kind == ChatTurn.entity_kind,
                    EntityRow.chat_session_id == goal.session_id,
                    EntityRow.created_at
                    >= datetime.fromtimestamp(dispatch[0], timezone.utc),
                )
                .limit(1)
            )
        return None if started is not None else dispatch[1]

    async def write(
        self,
        session_id: str,
        body: GoalWrite,
        *,
        allow_pending_recovery: bool = False,
        retain_execution_claim: bool = False,
        defer_start: bool = False,
        hold_id: str | None = None,
        ended_turn_id: str | None = None,
        automatic: bool = False,
    ) -> ChatGoal:
        """Apply one goal action.

        ``automatic`` marks a pause Core decided itself: a response that ended,
        a spent budget, a resume that could not start. It pauses this goal
        alone, because nothing would resume the goals below it again. Only the
        operator's or Butler's pause covers them too.

        ``ended_turn_id`` names the turn whose end pauses the goal, so a retry
        of that turn may resume it.

        ``retain_execution_claim`` is for a pause while project recovery is
        held: the claim names an interrupted owner's step whose effect is
        unknown, so pausing must not erase it. Recovery reconciles it.

        ``hold_id`` is passed only by a project hold: its pause marks the goal
        with the hold, and only that hold's release resumes it. While a
        project is held, or a goal carries another hold's mark, every start
        and resume is refused, whoever asks (an operator, Butler, recovery).
        """
        if retain_execution_claim and body.action != "pause":
            raise ConflictError("only a pause can run while project recovery is held")
        goal = await self.get(session_id)
        if body.expected_revision != goal.revision:
            raise ConflictError(
                "goal changed on another device; reload before retrying"
            )
        hold_mark = goal.metadata.get(HOLD_MARKER)
        if body.action in {"start", "resume"}:
            if hold_mark is not None and hold_mark != hold_id:
                raise ProjectHoldConflict(
                    "A project hold paused this goal; it resumes when that hold "
                    "is released"
                )
            hold = await active_hold(self.store, goal.engagement_id, goal.session_id)
            if hold is not None:
                raise ProjectHoldConflict(held_detail(hold))
        now = utc_now()
        changes: dict = {}
        propagate: ChatGoalStatus | None = None
        marked = {**goal.metadata, OPERATOR_RECOVERY_PAUSE: now.isoformat()}
        if (
            retain_execution_claim
            and goal.status == ChatGoalStatus.PAUSED
            and OPERATOR_RECOVERY_PAUSE not in goal.metadata
        ):
            # Restart recovery paused it; keep it paused through activation.
            return await self.store.update(
                ChatGoal,
                goal.id,
                {"metadata": marked},
                expected_revision=goal.revision,
            )
        if body.action == "start":
            if goal.status != ChatGoalStatus.DRAFT:
                raise ConflictError("only a draft goal can be started")
            changes = {
                "status": ChatGoalStatus.RUNNING,
                "started_at": now,
                "active_since": now,
            }
            if defer_start:
                changes["metadata"] = {
                    **goal.metadata,
                    GOAL_RESUME_DISPATCH: {
                        "requested_at": now.timestamp(),
                        "instruction": GOAL_START_INSTRUCTION,
                    },
                }
        elif body.action == "pause":
            if goal.status != ChatGoalStatus.RUNNING:
                if not automatic and hold_id is None:
                    stopped = await self._stop_pending_recovery(goal, marked)
                    if stopped is not None:
                        return stopped
                raise ConflictError("only a running goal can be paused")
            changes = {
                "status": ChatGoalStatus.PAUSED,
                "paused_at": now,
                "active_since": None,
                "elapsed_seconds": goal.active_elapsed_seconds(now),
                "blocked_reason": body.reason,
            }
            if ended_turn_id is not None:
                changes["metadata"] = {
                    **goal.metadata,
                    **paused_by_turn(ended_turn_id, now),
                }
            # Pause stops the goal continuing; it does not stop the turn in
            # flight (Stop does). While a live turn holds the goal's claim,
            # the claim stays with it: the turn checks it before every step
            # and releases it when it ends, and a goal still paused then
            # starts no next step. Clearing it failed that turn as stale
            # output, and left a quick resume paused by the failure. A claim
            # no live turn holds (a turn settling and pausing its own goal)
            # is released as before.
            if not await self._claim_held_by_live_turn(goal):
                changes.update(
                    {
                        "execution_owner_id": None,
                        "execution_claim_id": None,
                        "execution_claimed_at": None,
                    }
                )
            if hold_id is not None:
                changes["metadata"] = {**goal.metadata, HOLD_MARKER: hold_id}
                # A hold lets the goal's running turn finish during its grace
                # period, so the turn keeps its claim; clearing it would fail
                # the turn at its next ownership check. The turn's settlement
                # releases the claim, and a paused goal does not continue.
                for field in (
                    "execution_owner_id",
                    "execution_claim_id",
                    "execution_claimed_at",
                ):
                    changes.pop(field, None)
            if retain_execution_claim:
                changes["metadata"] = marked
                for field in (
                    "execution_owner_id",
                    "execution_claim_id",
                    "execution_claimed_at",
                ):
                    changes.pop(field, None)
                if goal.execution_claim_id is not None:
                    changes["blocked_reason"] = body.reason or (
                        "Paused while project recovery is held. Its interrupted "
                        "step is unresolved and needs reconciliation before resuming."
                    )
            # A hold pauses each goal it covers itself, with its mark. One
            # paused from here would carry none and miss the release.
            if not automatic and hold_id is None:
                propagate = ChatGoalStatus.PAUSED
        elif body.action == "resume":
            if goal.status not in {ChatGoalStatus.PAUSED, ChatGoalStatus.BLOCKED}:
                raise ConflictError("only a paused or blocked goal can be resumed")
            if goal.metadata.get("handoff_target_session_id"):
                raise ConflictError(
                    "goal was handed off; continue in its linked provider chat"
                )
            goal = await self._with_known_usage(goal)
            if (
                goal.token_budget is not None
                and goal.metadata.get(GOAL_USAGE_UNKNOWN) is True
            ):
                raise ConflictError(
                    "remove the token limit before resuming; harness usage was unavailable"
                )
            # Only interrupted turns can need recovery. Loading the whole
            # conversation decoded every turn's request snapshot on the event
            # loop; long goal chats then blocked it past the worker's lease.
            interrupted = [
                turn
                for turn in (
                    await self.store.list_session_entities(
                        ChatTurn,
                        session_id,
                        statuses=[ChatTurnStatus.INTERRUPTED.value],
                    )
                )
                if turn.request_snapshot.get("recovery", {}).get("required")
            ]
            if interrupted and not allow_pending_recovery:
                raise ConflictError(
                    "the interrupted response needs recovery before the goal can resume"
                )
            # A released hold may resume past a response Core resumes itself, but
            # it is no recovery of the goal's own turn: the rest applies to it.
            recovering = allow_pending_recovery and hold_id is None
            # Every spent budget refuses resume the same way, before the goal
            # changes, instead of starting a run that dispatch pauses again.
            # Restart recovery (``recovering``) may still finish the
            # turn that was running on the last step or tokens: that turn is
            # already counted, and refusing it would leave it unresumable and
            # unsettled. A spent time budget settles that turn instead.
            if not recovering:
                if (
                    goal.step_budget is not None
                    and goal.current_step >= goal.step_budget
                ):
                    raise ConflictError("goal step budget is exhausted")
                if (
                    goal.token_budget is not None
                    and goal.usage.total_tokens >= goal.token_budget
                ):
                    raise ConflictError("goal token budget is exhausted")
            if (
                goal.time_budget_seconds is not None
                and goal.elapsed_seconds >= goal.time_budget_seconds
            ):
                raise ConflictError("goal time budget is exhausted")
            switcher = self.store.runtime_switch_service
            if (
                switcher is not None
                and await switcher.settle(session_id, explicit=True) is None
            ):
                raise ConflictError(
                    "Review the pending runtime switch or finish its outstanding work before resuming."
                )
            changes = {
                "status": ChatGoalStatus.RUNNING,
                "paused_at": None,
                "active_since": now,
                "blocked_reason": None,
                "consecutive_stalls": 0,
            }
            if OPERATOR_RECOVERY_PAUSE in goal.metadata:
                if allow_pending_recovery:
                    raise ConflictError(
                        "the operator paused this goal during project recovery"
                    )
            # A resume starts a new failure streak: its next transient
            # provider failure is retried automatically again. Resuming a
            # goal held for closure review sends its completion back.
            cleared = {
                OPERATOR_RECOVERY_PAUSE,
                HOLD_MARKER,
                GOAL_PROVIDER_RETRY,
                GOAL_RESUME_DISPATCH,
                GOAL_COMPLETION_PROPOSAL_KEY,
                OPERATOR_BLOCK_REASON_KEY,
                GOAL_RUNTIME_STOP_CONTINUES,
                # operator_action_requests.GOAL_METADATA_KEY: the request a
                # blocked goal waited on belongs to that block only.
                "operator_action_request_id",
            }
            if not recovering:
                # The operator's resume clears the callback-stall record;
                # Core's own resume after a stall keeps it.
                cleared.add(GOAL_CALLBACK_STALL)
            # The agent hears the operator's wording of the block it leaves.
            changes.update(deliver_block_reason(goal, now))
            if cleared & goal.metadata.keys():
                changes["metadata"] = {
                    key: value
                    for key, value in changes.get("metadata", goal.metadata).items()
                    if key not in cleared
                }
            if goal.awaiting_completion_review:
                changes["metadata"]["completion_review"] = {
                    "outcome": "sent_back",
                    "reason": body.reason,
                    "proposal": goal.metadata[GOAL_COMPLETION_PROPOSAL_KEY],
                    "reviewed_at": now.isoformat(),
                }
            if not recovering:
                instruction = (
                    sent_back_instruction(goal.resume_instruction, body.reason)
                    if goal.awaiting_completion_review
                    else resumed_instruction(goal.resume_instruction, body.reason)
                )
                if hold_id is not None:
                    # The hold may have paused the goal before the turn its
                    # last start or resume asked for; release starts that one.
                    instruction = await self._unheard_dispatch(goal) or instruction
                changes.setdefault("metadata", dict(goal.metadata))[
                    GOAL_RESUME_DISPATCH
                ] = {
                    "requested_at": now.timestamp(),
                    "instruction": instruction,
                }
        elif body.action == "cancel":
            if goal.status in {ChatGoalStatus.COMPLETED, ChatGoalStatus.CANCELLED}:
                raise ConflictError("goal is already terminal")
            changes = {
                "status": ChatGoalStatus.CANCELLED,
                "completed_at": now,
                "active_since": None,
                "elapsed_seconds": goal.active_elapsed_seconds(now),
                "execution_owner_id": None,
                "execution_claim_id": None,
                "execution_claimed_at": None,
            }
            propagate = ChatGoalStatus.CANCELLED
        elif body.action == "block":
            if goal.status != ChatGoalStatus.RUNNING:
                raise ConflictError("only a running goal can be blocked")
            if not body.reason:
                raise HTTPException(422, "blocking a goal requires a reason")
            changes = {
                "status": ChatGoalStatus.BLOCKED,
                "blocked_reason": body.reason,
                "consecutive_stalls": max(3, goal.consecutive_stalls),
                "active_since": None,
                "elapsed_seconds": goal.active_elapsed_seconds(now),
                "execution_owner_id": None,
                "execution_claim_id": None,
                "execution_claimed_at": None,
            }
        else:
            proposal = (
                goal.metadata[GOAL_COMPLETION_PROPOSAL_KEY]
                if goal.awaiting_completion_review
                else None
            )
            if goal.status != ChatGoalStatus.RUNNING and proposal is None:
                raise ConflictError(
                    "only a running goal or one awaiting closure review can be completed"
                )
            # Approving a held completion accepts the agent's proposal unless
            # the reviewer supplies their own summary or evidence.
            summary = body.completion_summary or (
                proposal.get("completion_summary") if proposal else None
            )
            evidence = body.completion_evidence or (
                list(proposal.get("completion_evidence") or []) if proposal else []
            )
            if not summary or not evidence:
                raise HTTPException(422, "completion requires a summary and evidence")
            changes = {
                "status": ChatGoalStatus.COMPLETED,
                "completed_at": now,
                "blocked_reason": None,
                "completion_summary": summary,
                "completion_evidence": evidence,
                "active_since": None,
                "elapsed_seconds": goal.active_elapsed_seconds(now),
                "execution_owner_id": None,
                "execution_claim_id": None,
                "execution_claimed_at": None,
            }
            if proposal is not None:
                changes["metadata"] = {
                    **{
                        key: value
                        for key, value in goal.metadata.items()
                        if key != GOAL_COMPLETION_PROPOSAL_KEY
                    },
                    "completion_review": {
                        "outcome": "approved",
                        "reason": body.reason,
                        "proposal": proposal,
                        "reviewed_at": now.isoformat(),
                    },
                }
        # Children are read before the unit of work opens and written inside
        # it, after the parent's guarded update: a revision conflict on either
        # side rolls the whole stop back instead of leaving children changed
        # under an unchanged parent.
        for attempt in range(1, REVISE_ATTEMPTS + 1):
            children = await self._descendants(goal) if propagate is not None else []
            resuming = (
                await self._awaiting_recovery(children)
                if propagate == ChatGoalStatus.PAUSED
                else set()
            )
            try:
                async with self.store.transaction() as transaction:
                    updated = await transaction.update(
                        ChatGoal, goal.id, changes, expected_revision=goal.revision
                    )
                    if propagate is not None:
                        (
                            await self._propagate_parent_stop(
                                transaction,
                                children,
                                propagate,
                                now,
                                operator_recovery_pause=retain_execution_claim,
                                resuming=resuming,
                            )
                        )
                if propagate == ChatGoalStatus.CANCELLED:
                    await self._stop_cancelled_responses([goal, *children])
                return updated
            except RevisionConflict:
                # diagnostic-expected: a running child charged its own usage
                # after the children were read. The operator named only this
                # goal's revision, so a child's own bookkeeping is read again
                # and stopped on its newest revision. A change to this goal
                # itself still fails the operator's request.
                if attempt == REVISE_ATTEMPTS:
                    raise
                if (await self.store.get(ChatGoal, goal.id)).revision != goal.revision:
                    raise
        raise ConflictError("goal children kept changing; retry the request")

    async def _awaiting_recovery(self, goals: list[ChatGoal]) -> set[str]:
        """The paused goals whose interrupted response Core is about to resume."""

        from .chat import core_is_resuming_goal

        found: set[str] = set()
        for goal in goals:
            if (
                goal.status != ChatGoalStatus.PAUSED
                or OPERATOR_RECOVERY_PAUSE in goal.metadata
            ):
                continue
            turns = await self.store.list_session_entities(
                ChatTurn,
                goal.session_id,
                statuses=[
                    ChatTurnStatus.INTERRUPTED.value,
                    ChatTurnStatus.ROUTING.value,
                ],
            )
            if any(
                turn.goal_id == goal.id and core_is_resuming_goal(turn, goal)
                for turn in turns
            ):
                found.add(goal.id)
        return found

    async def _stop_pending_recovery(
        self, goal: ChatGoal, marked: dict[str, Any]
    ) -> ChatGoal | None:
        """Keep a goal paused that Core would resume by itself; None if it won't.

        Its family stays paused with it, as for a pause of a running goal.
        """

        if goal.id not in await self._awaiting_recovery([goal]):
            return None
        for _ in range(REVISE_ATTEMPTS):
            children = await self._descendants(goal)
            resuming = await self._awaiting_recovery(children)
            try:
                async with self.store.transaction() as transaction:
                    updated = await transaction.update(
                        ChatGoal,
                        goal.id,
                        {"metadata": marked},
                        expected_revision=goal.revision,
                    )
                    await self._propagate_parent_stop(
                        transaction,
                        children,
                        ChatGoalStatus.PAUSED,
                        utc_now(),
                        resuming=resuming,
                    )
                return updated
            except RevisionConflict:
                # diagnostic-expected: a child moved after it was read. A
                # change to this goal itself fails the operator's request.
                if (await self.store.get(ChatGoal, goal.id)).revision != goal.revision:
                    raise
        raise ConflictError("goal children kept changing; retry the request")

    async def write_latest(
        self,
        session_id: str,
        action: Literal["start", "pause", "resume", "cancel", "complete", "block"],
        *,
        reason: str | None = None,
        allow_pending_recovery: bool = False,
        check: Callable[[ChatGoal], None] | None = None,
        hold_id: str | None = None,
    ) -> ChatGoal:
        """Apply a Core-initiated goal action on the goal's newest revision.

        For actions Core takes on its own, without an operator revision, such
        as restart recovery resuming a goal or the goal's own turn blocking
        it. Usage charges from the goal's turns and subagents keep bumping
        its revision, so a stale revision is read again and the action is
        decided again on the newest goal, never replayed blindly: ``check``
        and the action's own status rules run on each fresh read. A conflict
        that is not about a moved revision reaches the caller unchanged.
        """

        for attempt in range(1, REVISE_ATTEMPTS + 1):
            goal = await self.get(session_id)
            if check is not None:
                check(goal)
            try:
                return await self.write(
                    session_id,
                    GoalWrite(
                        expected_revision=goal.revision, action=action, reason=reason
                    ),
                    allow_pending_recovery=allow_pending_recovery,
                    hold_id=hold_id,
                    automatic=True,
                )
            except ConflictError:
                # diagnostic-expected: only a moved revision is retried; every
                # other refusal, and the last loss, reaches the caller.
                if attempt == REVISE_ATTEMPTS:
                    raise
                if (await self.get(session_id)).revision == goal.revision:
                    raise
        raise ConflictError("goal kept changing; retry the request")

    async def reopen(
        self,
        session_id: str,
        *,
        expected_revision: int,
        reason: str,
        review_id: str | None = None,
    ) -> ChatGoal:
        """Reopen a completed goal in place, paused, ready to resume.

        A review that sends back an already completed goal returns that same
        goal to work rather than starting a follow-up goal. The goal leaves
        COMPLETED for PAUSED with its completion moved into
        ``metadata["reopened"]``; a resume then starts it again. Only a
        completed goal at ``expected_revision`` can be reopened.
        """

        goal = await self.get(session_id)
        if expected_revision != goal.revision:
            raise ConflictError(
                "goal changed on another device; reload before retrying"
            )
        if goal.status != ChatGoalStatus.COMPLETED:
            raise ConflictError("only a completed goal can be reopened")
        if goal.metadata.get("handoff_target_session_id"):
            raise ConflictError(
                "goal was handed off; continue in its linked provider chat"
            )
        now = utc_now()
        entry = {
            "at": now.isoformat(),
            "reason": reason[:2_000],
            "review_id": review_id,
            "completed_at": goal.completed_at.isoformat()
            if goal.completed_at
            else None,
            "completion_summary": goal.completion_summary,
            "completion_evidence": goal.completion_evidence,
        }
        history = [*(goal.metadata.get(REOPEN_HISTORY_KEY) or []), entry][
            -REOPEN_HISTORY_LIMIT:
        ]
        metadata = {
            key: value
            for key, value in goal.metadata.items()
            if key != GOAL_COMPLETION_PROPOSAL_KEY
        }
        metadata[REOPEN_HISTORY_KEY] = history
        return await self.store.update(
            ChatGoal,
            goal.id,
            {
                "status": ChatGoalStatus.PAUSED,
                "paused_at": now,
                "completed_at": None,
                "completion_summary": None,
                "completion_evidence": [],
                "blocked_reason": reason[:2_000],
                "active_since": None,
                "metadata": metadata,
            },
            expected_revision=goal.revision,
        )

    async def waive_must_do(
        self, session_id: str, item_id: str, body: GoalMustDoWaive
    ) -> ChatGoal:
        """The operator waives one open review must-do."""

        goal = await self.get(session_id)
        if body.expected_revision != goal.revision:
            raise ConflictError(
                "goal changed on another device; reload before retrying"
            )
        try:
            metadata = waive_must_do(
                goal.metadata, item_id, waived_by="operator", reason=body.reason
            )
        except MustDoError as error:
            raise HTTPException(422, str(error)) from error
        return await self.store.update(
            ChatGoal,
            goal.id,
            {"metadata": metadata},
            expected_revision=goal.revision,
        )

    async def update(self, session_id: str, body: GoalUpdate) -> ChatGoal:
        goal = await self.get(session_id)
        (
            await self._validate_token_budget(
                (await self.store.get(ChatSession, session_id)), body.token_budget
            )
        )
        goal = await self._with_known_usage(goal)
        if (
            body.token_budget is not None
            and goal.metadata.get(GOAL_USAGE_UNKNOWN) is True
        ):
            raise ConflictError(
                "token usage was unavailable in an earlier harness turn"
            )
        if body.expected_revision != goal.revision:
            raise ConflictError(
                "goal changed on another device; review the latest goal before retrying"
            )
        if goal.status in {ChatGoalStatus.COMPLETED, ChatGoalStatus.CANCELLED}:
            raise ConflictError("completed or cancelled goals cannot be edited")
        if body.step_budget is not None and body.step_budget < goal.current_step:
            raise ConflictError("step budget cannot be lower than completed steps")
        if body.child_budget is not None and body.child_budget < goal.children_started:
            raise ConflictError(
                "child budget cannot be lower than children already started"
            )
        if (
            body.time_budget_seconds is not None
            and body.time_budget_seconds < goal.active_elapsed_seconds(utc_now())
        ):
            raise ConflictError("time budget cannot be lower than time already used")
        if (
            body.token_budget is not None
            and body.token_budget < goal.usage.total_tokens
        ):
            raise ConflictError("token budget cannot be lower than tokens already used")
        change = (
            describe_guidance_change(
                goal,
                objective=body.objective,
                completion_criteria=body.completion_criteria,
                plan=body.plan,
            )
            if goal.status != ChatGoalStatus.DRAFT
            else ""
        )
        async with self.store.transaction() as transaction:
            updated = await transaction.update(
                ChatGoal,
                goal.id,
                {
                    **(
                        guidance_change_fields(goal, change, author="operator")
                        if change
                        else {}
                    ),
                    "metadata": goal.metadata,
                    "objective": body.objective,
                    "completion_criteria": body.completion_criteria,
                    "plan": body.plan,
                    "active_plan_index": (
                        body.active_plan_index
                        if "active_plan_index" in body.model_fields_set
                        else moved_active_step(
                            goal.plan, body.plan, goal.active_plan_index
                        )
                    ),
                    **(
                        {"resume_instruction": body.resume_instruction}
                        if body.resume_instruction is not None
                        else {}
                    ),
                    "token_budget": body.token_budget,
                    "time_budget_seconds": body.time_budget_seconds,
                    "step_budget": body.step_budget,
                    "child_budget": body.child_budget,
                    **(
                        {"completion_requires_review": body.completion_requires_review}
                        if "completion_requires_review" in body.model_fields_set
                        else {}
                    ),
                },
                expected_revision=goal.revision,
            )
            if goal.status != ChatGoalStatus.DRAFT:
                from .butler_oversight import record_goal_plan_change

                (await record_goal_plan_change(transaction, goal, updated))
        if change:
            (await self.deliver_guidance(updated, change))
        return updated

    async def deliver_guidance(
        self, goal: ChatGoal, summary: str, *, interrupt: bool = False
    ) -> GoalGuidanceDelivery:
        """Bring a guidance change to the goal's running turn, if any.

        ``interrupt`` ends the running turn's current step so that it hears
        the change now; the turn, its goal and its subagents go on.

        A provider turn hears it before its next routing call
        (``GoalAddenda``), from the goal's guidance revision. A running
        harness turn is steered now. Anything else, including a harness that
        cannot take input mid-turn, reads the changed goal at its next turn.
        """

        if goal.status != ChatGoalStatus.RUNNING:
            return "next_turn"
        try:
            session = await self.store.get(ChatSession, goal.session_id)
        except NotFoundError:  # diagnostic-expected: conversation deleted
            return "next_turn"
        if session.backend == ChatBackend.HARNESS:
            if self.harness_runtime is None:
                return "next_turn"
            text = addendum_text([GoalAddendum("guidance", summary, {})])
            steered = await (
                self.harness_runtime.steer_goal_addendum(
                    session.id, f"{text}\n\n{STEP_INTERRUPTED}", interrupt=True
                )
                if interrupt
                else self.harness_runtime.steer_goal_addendum(session.id, text)
            )
            return "running_turn" if steered else "next_turn"
        if (
            interrupt
            and self.interrupt_provider_step is not None
            and await self.interrupt_provider_step(goal)
        ):
            return "next_step"
        return "next_step" if goal.execution_claim_id is not None else "next_turn"

    async def _revise_notes(
        self,
        session_id: str,
        change: Callable[
            [ChatGoal],
            tuple[list[GoalSupervisorNote], str, str, dict[str, Any] | None],
        ],
        *,
        author: str,
    ) -> GoalNoteResult:
        """Apply a note change on the goal's newest revision.

        ``change`` returns the new note list, the change summary, the note id
        and, when it also changes the goal's metadata, that metadata.
        Usage charges bump a running goal's revision continually, and a note
        does not depend on what else changed, so a moved revision is read
        again and the change applied again rather than refused.
        """

        for attempt in range(1, REVISE_ATTEMPTS + 1):
            goal = await self.get(session_id)
            if goal.status in {ChatGoalStatus.COMPLETED, ChatGoalStatus.CANCELLED}:
                raise ConflictError(
                    "completed or cancelled goals cannot take supervisor notes"
                )
            notes, summary, note_id, metadata = change(goal)
            before = {note.id for note in goal.supervisor_notes}
            texts = {note.id: note.text for note in goal.supervisor_notes}
            after = {note.id for note in notes}
            # Pruning can keep the list the same length while a note is added.
            added = note_id in after and note_id not in before
            written = next((note for note in notes if note.id == note_id), None)
            # The agent must hear a new note, and an edited one's new text.
            fresh = written is not None and texts.get(note_id) != written.text
            pruned = [other for other in before - after if other != note_id]
            try:
                updated = await self.store.update(
                    ChatGoal,
                    goal.id,
                    {
                        "supervisor_notes": notes,
                        **({"metadata": metadata} if metadata is not None else {}),
                        **guidance_change_fields(
                            goal,
                            summary,
                            author=author,
                            note_id=note_id if fresh else None,
                        ),
                    },
                    expected_revision=goal.revision,
                )
            except RevisionConflict:
                # diagnostic-expected: a usage charge moved the revision;
                # apply the note to the newest goal.
                if attempt == REVISE_ATTEMPTS:
                    raise
                continue
            delivery = await self.deliver_guidance(
                updated,
                f"{NOTE_ADDED if added else NOTE_EDITED}\n{written.text}"
                if fresh and written is not None
                else summary,
                # Butler's word applies now, not when a long step ends.
                interrupt=fresh and author == "butler",
            )
            claim = updated.execution_claim_id
            if (
                fresh
                and written is not None
                and delivery == "running_turn"
                and claim is not None
            ):
                told = {note_id: written.text}
                # The steered turn heard the note. If that turn already ended,
                # the note stays unmarked and the next turn hears it.
                updated = await revise_latest(
                    self.store,
                    ChatGoal,
                    updated.id,
                    lambda latest: (
                        mark_notes_delivered(
                            latest, unedited_notes(latest, told), claim
                        )
                        if latest.execution_claim_id == claim
                        else None
                    ),
                )
            return GoalNoteResult(
                goal=updated,
                note_id=note_id,
                delivery=delivery,
                pruned_note_ids=sorted(pruned) if added else [],
            )
        raise ConflictError("goal kept changing; retry the request")

    async def add_note(self, session_id: str, body: GoalNoteCreate) -> GoalNoteResult:
        """Append one supervisor note.

        Ordinary guidance may fill the list up to the limit less
        ``GOAL_SUPERVISOR_NOTE_RESERVE``; an independent-review verdict may
        use the whole list. Retired notes and one-off notes whose turn
        completed move to the archive before capacity is checked. A list that
        is still full gives up its oldest one-off note a turn was already
        given, so only standing and unheard notes can refuse a new one.
        """

        from .butler_note_release import (
            attach_release_condition,
            require_release_for_gating,
            validate_release_condition,
        )

        from .butler_independent_review import is_recorded_verdict

        # A review verdict may quote gating words ("do not run it on ..."). It
        # is Core's and one-off, so it cannot hold the goal the way a Butler
        # gate could, and refusing it would hide the must-dos from the goal.
        # Only the text of the review Core recorded passes, whoever sends it.
        if body.purpose != "independent_review" or not is_recorded_verdict(
            await self.get(session_id), body.text
        ):
            require_release_for_gating(body.text, body.author, body.release_condition)
        condition = (
            await validate_release_condition(
                self.store, await self.get(session_id), body.release_condition
            )
            if body.release_condition
            else None
        )
        note_id = str(uuid4())

        limit = (
            GOAL_SUPERVISOR_NOTE_LIMIT
            if body.purpose == "independent_review"
            else GOAL_SUPERVISOR_NOTE_LIMIT - GOAL_SUPERVISOR_NOTE_RESERVE
        )

        heard = await heard_note_ids(self.store, await self.get(session_id))

        def append(
            goal: ChatGoal,
        ) -> tuple[list[GoalSupervisorNote], str, str, dict[str, Any] | None]:
            kept, metadata = archive_retired_notes(goal, delivered=heard)
            if len(kept) >= limit:
                given = [
                    note.id
                    for note in kept
                    if not note.standing and note.delivered_turn_id is not None
                ]
                if given:
                    room = set(given[: len(kept) - limit + 1])
                    kept, metadata = archive_retired_notes(goal, delivered=heard | room)
            if len(kept) >= limit:
                raise ConflictError(
                    f"this goal already has {len(kept)} active supervisor "
                    f"notes, the most it takes ({limit}; "
                    f"{GOAL_SUPERVISOR_NOTE_RESERVE} more are kept for "
                    "independent-review verdicts); remove one or fold them "
                    "into the objective before adding another"
                )
            note = GoalSupervisorNote(
                id=note_id,
                text=body.text,
                author=body.author,
                created_at=utc_now(),
                standing=body.standing or condition is not None,
            )
            return [*kept, note], describe_note(body.text), note_id, metadata

        result = await self._revise_notes(session_id, append, author=body.author)
        if condition is None:
            return result
        try:
            goal = await attach_release_condition(
                self.store, result.goal.id, note_id, condition, author=body.author
            )
        except BaseException:
            # A gating note must never stay without its release condition.
            await self.remove_note(session_id, note_id, author=body.author)
            raise
        return result.model_copy(update={"goal": goal})

    async def remove_note(
        self, session_id: str, note_id: str, *, author: str = "operator"
    ) -> GoalNoteResult:
        def remove(
            goal: ChatGoal,
        ) -> tuple[list[GoalSupervisorNote], str, str, dict[str, Any] | None]:
            kept = [note for note in goal.supervisor_notes if note.id != note_id]
            if len(kept) == len(goal.supervisor_notes):
                raise NotFoundError(f"supervisor note not found: {note_id}")
            removed = next(note for note in goal.supervisor_notes if note.id == note_id)
            return kept, describe_note(removed.text, removed=True), note_id, None

        return await self._revise_notes(session_id, remove, author=author)

    async def edit_note(
        self, session_id: str, note_id: str, body: GoalNoteEdit
    ) -> GoalNoteResult:
        """Replace a note's text in place; the agent hears the new text.

        The note keeps its author, place, standing choice and any release
        condition. A note Core already archived is history and is not edited.
        """

        def edit(
            goal: ChatGoal,
        ) -> tuple[list[GoalSupervisorNote], str, str, dict[str, Any] | None]:
            note = next(
                (item for item in active_supervisor_notes(goal) if item.id == note_id),
                None,
            )
            if note is None:
                raise NotFoundError(
                    "this supervisor note is no longer active, so it cannot be "
                    "edited; add a new note instead"
                )
            edited = note.model_copy(
                update={
                    "text": body.text,
                    "edited_at": utc_now(),
                    "edited_by": body.author,
                    "delivered_turn_id": None,
                }
            )
            return (
                [
                    edited if item.id == note_id else item
                    for item in goal.supervisor_notes
                ],
                describe_note(body.text, edited=True),
                note_id,
                None,
            )

        goal = await self.get(session_id)
        if goal.status not in {
            ChatGoalStatus.COMPLETED,
            ChatGoalStatus.CANCELLED,
        } and any(
            note.id == note_id and note.text == body.text
            for note in active_supervisor_notes(goal)
        ):
            # Saving unchanged text must not make the agent hear it again.
            return GoalNoteResult(goal=goal, note_id=note_id, delivery="next_turn")
        return await self._revise_notes(session_id, edit, author=body.author)

    async def edit_block_reason(
        self, session_id: str, body: GoalBlockReasonEdit
    ) -> ChatGoal:
        """Save the operator's wording of a block beside the recorded reason.

        ``blocked_reason`` itself is left alone: recovery, automatic resume
        and operator-request matching read Core's own text. The goal stays
        blocked, and a resume hands the wording to the agent once.
        """

        reason = (body.reason or "").strip()

        def edit(goal: ChatGoal) -> dict[str, Any] | None:
            if goal.status != ChatGoalStatus.BLOCKED:
                raise ConflictError("only a blocked goal's reason can be edited")
            if goal.awaiting_completion_review:
                raise ConflictError(
                    "this goal awaits closure review; approve it or send it back"
                )
            if goal.blocked_reason != body.original:
                raise ConflictError(
                    "the goal is now blocked for another reason; review it "
                    "before editing"
                )
            metadata = {
                key: value
                for key, value in goal.metadata.items()
                if key != OPERATOR_BLOCK_REASON_KEY
            }
            if reason and reason != goal.blocked_reason:
                metadata[OPERATOR_BLOCK_REASON_KEY] = {
                    "text": reason,
                    "author": body.author,
                    "edited_at": utc_now().isoformat(),
                    "original": goal.blocked_reason,
                }
            return {"metadata": metadata} if metadata != goal.metadata else None

        return await revise_latest(
            self.store, ChatGoal, (await self.get(session_id)).id, edit
        )

    async def reserve_child(self, goal_id: str, *, expected_revision: int) -> ChatGoal:
        """Reserve one cumulative child slot before delegation begins."""

        goal = await self.store.get(ChatGoal, goal_id)
        if goal.revision != expected_revision:
            raise ConflictError("goal changed before child capacity was reserved")
        if goal.status != ChatGoalStatus.RUNNING:
            raise ConflictError("child work requires a running goal")
        if goal.child_budget is None:
            raise ConflictError("goal has no child budget; delegation is disabled")
        if goal.children_started >= goal.child_budget:
            raise ConflictError("goal child budget is exhausted")
        if len(goal.child_session_ids) >= CHAT_GOAL_CHILD_LIMIT:
            raise ConflictError(
                f"goal cannot list more than {CHAT_GOAL_CHILD_LIMIT} children"
            )
        return await self.store.update(
            ChatGoal,
            goal.id,
            {"children_started": goal.children_started + 1},
            expected_revision=goal.revision,
        )

    async def start_child(self, session_id: str, body: GoalCreate) -> ChatGoal:
        """Start a draft child goal, reserving it on the parent's newest revision.

        The parent is a running goal whose turns and subagents keep charging
        usage to it, so a parent revision that moves while the child is being
        prepared is read again and the child is planned again from it. The
        whole unit of work rolls back on a conflict, so no child is left half
        created.
        """

        for attempt in range(1, REVISE_ATTEMPTS + 1):
            try:
                return await self._start_child_once(session_id, body)
            except RevisionConflict:
                # diagnostic-expected: the parent changed after it was read;
                # plan the child again on its newest revision.
                if attempt == REVISE_ATTEMPTS:
                    raise
        raise ConflictError("goal kept changing; retry the request")

    async def _start_child_once(self, session_id: str, body: GoalCreate) -> ChatGoal:
        parent = await self.get(session_id)
        if parent.status != ChatGoalStatus.RUNNING or parent.child_budget is None:
            raise ConflictError(
                "child work requires a running goal with a child budget"
            )
        if (
            parent.children_started >= parent.child_budget
            or len(parent.child_session_ids) >= CHAT_GOAL_CHILD_LIMIT
        ):
            raise ConflictError("goal child budget is exhausted")
        parent_session = await self.store.get(ChatSession, session_id)
        (await self._validate_token_budget(parent_session, body.token_budget))
        async with self.store.transaction() as transaction:
            harness_session = None
            if parent_session.backend == ChatBackend.HARNESS:
                if self.harness_runtime is None:
                    raise ConflictError("harness goals are unavailable in this Core")
                source = await self.store.get(
                    HarnessSession, parent_session.harness_session_id or ""
                )
                harness_session = await self.harness_runtime._fork_session(
                    source, reason="goal child", transaction=transaction
                )
            child_session = ChatSession(
                id=str(uuid4()),
                engagement_id=parent_session.engagement_id,
                title=f"{parent.objective[:80]} (child)",
                backend=parent_session.backend,
                provider_profile_id=parent_session.provider_profile_id,
                harness_profile_id=parent_session.harness_profile_id,
                harness_session_id=harness_session.id if harness_session else None,
                model=parent_session.model,
                parent_session_id=parent_session.id,
                metadata={
                    "delegated_from_session_id": parent_session.id,
                    "delegated_from_goal_id": parent.id,
                    "workspace_is_shared": parent_session.backend
                    == ChatBackend.HARNESS,
                    "isolated_child_workspace": parent_session.backend
                    == ChatBackend.PROVIDER,
                    **(
                        {
                            "context_management": "runtime_managed",
                            "initial_title_state": "goal",
                        }
                        if harness_session
                        else {}
                    ),
                },
            )
            skill_entries, skill_parts = split_skill_snapshots(
                (
                    await resolve_skill_snapshots(
                        self.store, parent.skill_snapshots, session_id=parent.session_id
                    )
                ),
                engagement_id=parent.engagement_id,
                session_id=child_session.id,
            )
            child = ChatGoal(
                engagement_id=parent.engagement_id,
                session_id=child_session.id,
                objective=body.objective,
                completion_criteria=body.completion_criteria,
                plan=body.plan,
                resume_instruction=body.resume_instruction
                or DEFAULT_GOAL_RESUME_INSTRUCTION,
                token_budget=body.token_budget,
                time_budget_seconds=body.time_budget_seconds,
                step_budget=body.step_budget,
                child_budget=0,
                completion_requires_review=body.completion_requires_review,
                parent_goal_id=parent.id,
                skill_snapshots=skill_entries,
                status=ChatGoalStatus.DRAFT,
            )
            (await transaction.add(child_session))
            (await stage_snapshot_parts(transaction, skill_parts))
            (await transaction.add(child))
            (
                await transaction.update(
                    ChatGoal,
                    parent.id,
                    {
                        "children_started": parent.children_started + 1,
                        "child_session_ids": [
                            *parent.child_session_ids,
                            child_session.id,
                        ],
                    },
                    expected_revision=parent.revision,
                )
            )
        return child

    async def list_children(self, session_id: str) -> list[ChatGoal]:
        try:
            parent = await self.get(session_id)
        except (
            NotFoundError
        ):  # diagnostic-expected: a conversation without a goal has no children
            return []
        return await self.store.find_entities(
            ChatGoal,
            {"parent_goal_id": parent.id},
            engagement_id=parent.engagement_id,
        )

    async def _stop_cancelled_responses(self, goals: list[ChatGoal]) -> None:
        """Stop the responses that work for goals just cancelled.

        A running provider response sees its released claim at its next step. One
        parked on an approval or a background command does not: a later decision
        would still run its action. A vendor's own loop (Claude Code, Codex,
        Grok) asks Core for nothing and would run to its end. ``goals`` are as
        read before the cancel, with their claims.
        """

        stop_provider = self.store.provider_response_stopper
        by_session = {goal.session_id: goal for goal in goals}
        live = tuple(
            status for status in ChatTurnStatus if status not in _ENDED_TURN_STATUSES
        )
        for row in await self.store.chat_turn_status_rows(
            live, engagement_id=goals[0].engagement_id
        ):
            goal = by_session.get(row.session_id)
            if goal is None:
                continue
            try:
                turn = await self.store.get(ChatTurn, row.id)
                if (
                    turn.backend == ChatBackend.PROVIDER
                    and turn.goal_id == goal.id
                    and turn.status
                    in {
                        ChatTurnStatus.WAITING_APPROVAL,
                        ChatTurnStatus.WAITING_CALLBACK,
                    }
                    and stop_provider is not None
                ):
                    await stop_provider(turn.id)
                elif (
                    self.harness_runtime is not None
                    and turn.harness_turn_id
                    and (turn.goal_id == goal.id or turn.id == goal.execution_claim_id)
                ):
                    await self.harness_runtime.cancel_turn(
                        turn.harness_turn_id, reason="Goal cancelled"
                    )
            except Exception as exc:
                # The goal is cancelled either way, and the response keeps its
                # own Stop control in the chat.
                record_caught_exception(
                    "chat",
                    "chat.goal.cancel_response_stop_failed",
                    "A goal was cancelled, but its running response could not be stopped.",
                    exc,
                    stage="goal-cancel",
                )

    async def _descendants(self, goal: ChatGoal) -> list[ChatGoal]:
        """Every goal started under ``goal``, level by level."""

        found: dict[str, ChatGoal] = {}
        level = [goal.id]
        while level:
            children = await self.store.find_entities(
                ChatGoal, {"parent_goal_id": level}, engagement_id=goal.engagement_id
            )
            fresh = [item for item in children if item.id not in {goal.id, *found}]
            found.update((item.id, item) for item in fresh)
            level = [item.id for item in fresh]
        return list(found.values())

    async def _propagate_parent_stop(
        self,
        transaction: StoreTransaction,
        children: list[ChatGoal],
        status: ChatGoalStatus,
        now: datetime,
        *,
        operator_recovery_pause: bool = False,
        resuming: Collection[str] = (),
    ) -> None:
        for child in children:
            if child.status in {ChatGoalStatus.COMPLETED, ChatGoalStatus.CANCELLED}:
                continue
            # Only child work that passed Start pauses with its parent; a draft
            # child stays a draft rather than becoming resumable without ever
            # having started. Cancelling still retires drafts.
            if status == ChatGoalStatus.PAUSED and child.status == ChatGoalStatus.DRAFT:
                continue
            # A child that already stopped has nothing left to pause. Its own
            # state says why it stopped and what it needs: a question, a
            # completion awaiting review, its pause reason. Recovery still
            # must not resume it once the operator pauses its parent.
            if (
                status == ChatGoalStatus.PAUSED
                and child.status != ChatGoalStatus.RUNNING
            ):
                if operator_recovery_pause or child.id in resuming:
                    await transaction.update(
                        ChatGoal,
                        child.id,
                        {
                            "metadata": {
                                **child.metadata,
                                OPERATOR_RECOVERY_PAUSE: now.isoformat(),
                            }
                        },
                        expected_revision=child.revision,
                    )
                continue
            (
                await transaction.update(
                    ChatGoal,
                    child.id,
                    {
                        "status": status,
                        "paused_at": now
                        if status == ChatGoalStatus.PAUSED
                        else child.paused_at,
                        "completed_at": now
                        if status == ChatGoalStatus.CANCELLED
                        else child.completed_at,
                        "active_since": None,
                        "elapsed_seconds": child.active_elapsed_seconds(now),
                        "blocked_reason": (
                            "Parent goal paused; child work is paused."
                            if status == ChatGoalStatus.PAUSED
                            else child.blocked_reason
                        ),
                        # As for a goal cancelled itself: a response still
                        # running for the child stops at its next step. A
                        # paused child's response keeps its claim and ends.
                        **(
                            {
                                "execution_owner_id": None,
                                "execution_claim_id": None,
                                "execution_claimed_at": None,
                            }
                            if status == ChatGoalStatus.CANCELLED
                            else {}
                        ),
                        **(
                            {
                                "metadata": {
                                    **child.metadata,
                                    OPERATOR_RECOVERY_PAUSE: now.isoformat(),
                                }
                            }
                            if operator_recovery_pause
                            else {}
                        ),
                    },
                    expected_revision=child.revision,
                )
            )

    async def replace_skills(
        self,
        session_id: str,
        *,
        expected_revision: int,
        snapshots: list[SkillSnapshot],
    ) -> ChatGoal:
        """Atomically replace attached immutable skills at a safe goal boundary."""

        goal = await self.get(session_id)
        if goal.revision != expected_revision:
            raise ConflictError(
                "goal changed on another device; reload before retrying"
            )
        if goal.status in {ChatGoalStatus.COMPLETED, ChatGoalStatus.CANCELLED}:
            raise ConflictError("terminal goal skills cannot be edited")
        if goal.execution_claim_id is not None:
            raise ConflictError(
                "pause or wait for active goal work before editing skills"
            )
        paths = [item.path for item in snapshots]
        if len(paths) != len(set(paths)):
            raise ConflictError("the same skill cannot be attached more than once")
        # Every usage charge rewrites the goal, so the instructions are stored
        # beside it and the goal keeps each skill's summary.
        entries, parts = split_skill_snapshots(
            (item.model_dump(mode="json") for item in snapshots),
            engagement_id=goal.engagement_id,
            session_id=goal.session_id,
        )
        async with self.store.transaction() as transaction:
            (await stage_snapshot_parts(transaction, parts))
            return await transaction.update(
                ChatGoal,
                goal.id,
                {"skill_snapshots": entries},
                expected_revision=goal.revision,
            )

    async def skill_snapshots(self, goal: ChatGoal) -> list[SkillSnapshot]:
        """The goal's attached skills in full, however they were stored."""

        return [
            SkillSnapshot.model_validate(item)
            for item in (
                await resolve_skill_snapshots(
                    self.store, goal.skill_snapshots, session_id=goal.session_id
                )
            )
        ]


def sent_back_instruction(resume_instruction: str, reason: str | None) -> str:
    """The resume turn of a goal whose held completion was sent back."""

    feedback = " ".join((reason or "").split())
    return (
        "Closure review sent this goal back instead of completing it."
        + (f" Reviewer feedback: {feedback}" if feedback else "")
        + " Address the review before proposing completion again.\n\n"
        + resume_instruction
    )


def resumed_instruction(resume_instruction: str, reason: str | None) -> str:
    """The resume turn of a goal, told once why it was resumed.

    The reason carries what the resume answers, such as an operator's denial
    of the change the goal waited on. It stays out of the goal's own
    ``resume_instruction``, which later resumes reuse.
    """

    why = " ".join((reason or "").split())
    if not why:
        return resume_instruction
    return f"Why this goal was resumed: {why}\n\n{resume_instruction}"


def saved_goal_dispatch(goal: ChatGoal) -> tuple[float, str] | None:
    """Read the durable start or resume intent written with the goal."""
    saved = goal.metadata.get(GOAL_RESUME_DISPATCH)
    if isinstance(saved, dict):
        requested_at = saved.get("requested_at")
        instruction = saved.get("instruction")
        if isinstance(requested_at, (int, float)) and isinstance(instruction, str):
            return requested_at, instruction
    return None


def goals_router(
    store: NebulaStore,
    *,
    goal_dispatcher: Callable[[str, str], Awaitable[str | None]] | None = None,
    schedule_provider_goal: Callable[[ChatGoal], None] | None = None,
    harness_runtime: HarnessRuntimeService | None = None,
    interrupt_provider_step: Callable[[ChatGoal], Awaitable[bool]] | None = None,
    skill_snapshot_resolver: (
        MaybeAsync[
            [str, list[SkillSelection], list[SkillSnapshot]], list[SkillSnapshot]
        ]
        | None
    ) = None,
) -> APIRouter:
    router = APIRouter(tags=["chat"])
    service = ChatGoalService(
        store, harness_runtime, interrupt_provider_step=interrupt_provider_step
    )

    @router.post(
        "/chat/goal-conversations",
        response_model=GoalConversationCreated,
        status_code=201,
    )
    async def create_goal_conversation(
        body: GoalConversationCreate,
    ) -> GoalConversationCreated:
        return await service.create_conversation(body)

    @router.post(
        "/chat/sessions/{session_id}/goal/handoff",
        response_model=GoalHandoffCreated,
        status_code=201,
    )
    async def handoff_goal(
        session_id: str, body: GoalHandoffRequest
    ) -> GoalHandoffCreated:
        return await service.handoff_to_provider(session_id, body)

    @router.get("/chat/sessions/{session_id}/goal", response_model=ChatGoal)
    async def get_goal(session_id: str) -> ChatGoal:
        return await service.read(session_id)

    @router.post("/chat/sessions/{session_id}/goal", response_model=ChatGoal)
    async def create_goal(session_id: str, body: GoalCreate) -> ChatGoal:
        return await service.create(session_id, body)

    @router.patch("/chat/sessions/{session_id}/goal", response_model=ChatGoal)
    async def update_goal(session_id: str, body: GoalUpdate) -> ChatGoal:
        return await service.update(session_id, body)

    @router.post(
        "/chat/sessions/{session_id}/goal/notes",
        response_model=GoalNoteResult,
        status_code=201,
    )
    async def add_goal_note(session_id: str, body: GoalNoteCreate) -> GoalNoteResult:
        return await service.add_note(session_id, body)

    @router.patch(
        "/chat/sessions/{session_id}/goal/notes/{note_id}",
        response_model=GoalNoteResult,
    )
    async def edit_goal_note(
        session_id: str, note_id: str, body: GoalNoteEdit
    ) -> GoalNoteResult:
        return await service.edit_note(session_id, note_id, body)

    @router.put(
        "/chat/sessions/{session_id}/goal/blocked-reason", response_model=ChatGoal
    )
    async def edit_goal_block_reason(
        session_id: str, body: GoalBlockReasonEdit
    ) -> ChatGoal:
        return await service.edit_block_reason(session_id, body)

    @router.delete(
        "/chat/sessions/{session_id}/goal/notes/{note_id}",
        response_model=GoalNoteResult,
    )
    async def remove_goal_note(session_id: str, note_id: str) -> GoalNoteResult:
        return await service.remove_note(session_id, note_id)

    @router.post("/chat/sessions/{session_id}/goal/actions", response_model=ChatGoal)
    async def write_goal(session_id: str, body: GoalWrite) -> ChatGoal:
        defer = False
        if schedule_provider_goal is not None and body.action == "start":
            with store.database.read_only():
                session = await store.get(ChatSession, session_id)
            defer = session.backend == ChatBackend.PROVIDER
        updated = await service.write(session_id, body, defer_start=defer)
        if schedule_provider_goal is not None and body.action == "resume":
            # The resume itself may have settled a pending backend switch.
            with store.database.read_only():
                session = await store.get(ChatSession, session_id)
            defer = session.backend == ChatBackend.PROVIDER
        if body.action in {"resume", "cancel", "complete"}:
            # The operator decided on a refused goal: close its review request
            # (closing it never resumes the goal).
            from .model_refusal import close_model_refusal_request

            await close_model_refusal_request(store, session_id, action=body.action)
        if goal_dispatcher is not None and body.action in {"start", "resume"}:
            if defer and schedule_provider_goal is not None:
                schedule_provider_goal(updated)
                return updated
            # The resume saved its instruction, with any reason, on the goal.
            saved = saved_goal_dispatch(updated)
            instruction = (
                GOAL_START_INSTRUCTION
                if body.action == "start"
                else saved[1]
                if saved is not None
                else updated.resume_instruction
            )
            await goal_dispatcher(session_id, instruction)
            return await service.read(session_id)
        return updated

    @router.post("/chat/sessions/{session_id}/goal/reopen", response_model=ChatGoal)
    async def reopen_goal(session_id: str, body: GoalReopen) -> ChatGoal:
        return await service.reopen(
            session_id, expected_revision=body.expected_revision, reason=body.reason
        )

    @router.post(
        "/chat/sessions/{session_id}/goal/must-dos/{item_id}/waive",
        response_model=ChatGoal,
    )
    async def waive_goal_must_do(
        session_id: str, item_id: str, body: GoalMustDoWaive
    ) -> ChatGoal:
        # Operator route only: no Butler tool calls it, and Butler's
        # must_do_resolve takes an artifact, never a waiver.
        return await service.waive_must_do(session_id, item_id, body)

    @router.get("/chat/sessions/{session_id}/goal/runtime-route")
    async def read_goal_runtime_route(session_id: str) -> dict[str, Any]:
        from .goal_runtime_routing import routing_status

        return await routing_status(store, session_id)

    @router.post("/chat/sessions/{session_id}/goal/runtime-route")
    async def route_goal_runtime(
        session_id: str, body: GoalRuntimeRoute
    ) -> dict[str, Any]:
        # The operator's explicit route: a route name, auto or release. The
        # switch is the Assistant settings writer's, audited on the chat.
        from .goal_runtime_routing import route_goal_runtime as route_goal

        return await route_goal(
            store,
            session_id,
            route=body.route,
            reason=body.reason,
            actor="operator",
            dry_run=body.dry_run,
        )

    @router.get(
        "/chat/sessions/{session_id}/goal/children", response_model=list[ChatGoal]
    )
    async def list_goal_children(session_id: str) -> list[ChatGoal]:
        return await service.list_children(session_id)

    @router.post("/chat/sessions/{session_id}/goal/children", response_model=ChatGoal)
    async def start_goal_child(session_id: str, body: GoalCreate) -> ChatGoal:
        return await service.start_child(session_id, body)

    @router.put("/chat/sessions/{session_id}/goal/skills", response_model=ChatGoal)
    async def replace_goal_skills(session_id: str, body: GoalSkillWrite) -> ChatGoal:
        if skill_snapshot_resolver is None:
            raise HTTPException(503, "skill discovery is unavailable")
        try:
            goal = await service.get(session_id)
            existing = await service.skill_snapshots(goal)
            snapshots = await call_async(
                skill_snapshot_resolver, session_id, body.skills, existing
            )
        except (OSError, ValueError) as error:
            raise HTTPException(422, str(error)) from error
        return await service.replace_skills(
            session_id,
            expected_revision=body.expected_revision,
            snapshots=snapshots,
        )

    return router
