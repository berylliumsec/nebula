"""Project-scoped Work records shared by the UI and built-in MCP gateway."""

from __future__ import annotations

import asyncio
import builtins
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json
from threading import Lock
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5
from weakref import WeakKeyDictionary

from pydantic import Field, field_validator, model_validator

from .domain import (
    AgentRun,
    ChatSession,
    ChatTurnStatus,
    Engagement,
    EngagementStatus,
    MAX_STAGE_SUMMARY_LENGTH,
    MAX_WORK_KINDS,
    MAX_WORK_OUTCOME_REASON_LENGTH,
    MAX_WORK_OUTCOMES,
    MAX_WORK_STAGES,
    NebulaModel,
    RiskClass,
    ScopePolicy,
    WORK_STAGE_KEY_PATTERN,
    WorkItem,
    WorkKind,
    WorkOutcome,
    WorkStage,
    WorkUpdate,
    validate_work_schema,
)
from .checkin_fabrication_guard import FabricationRejected, GuardResult, check_text
from .diagnostics import record_caught_exception, record_diagnostic
from .execution_scope import read_work_stage_parent
from .runtime_platform import RuntimeToolComponents, require_project_scope
from .setup import create_engagement_with_default_scope
from .storage import ConflictError, NebulaStore, NotFoundError
from .tool_results import MAX_EXCERPT_BYTES, model_result_bytes
from .tools import (
    IdempotencyBehavior,
    ToolExecutionResult,
    ToolInvocation,
    ToolNotPermitted,
    ToolSpec,
)
from pathlib import Path

WorkStatus = Literal["backlog", "ready", "in_progress", "blocked", "review", "done"]
WorkPriority = Literal["low", "normal", "high", "urgent"]


class WorkCreate(NebulaModel):
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=20_000)
    status: WorkStatus = "backlog"
    priority: WorkPriority = "normal"
    assignee_session_id: str | None = Field(default=None, max_length=200)
    source_kind: Literal["chat", "mission", "manual", "import"] = "manual"
    source_id: str | None = Field(default=None, max_length=200)
    stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    kind: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    parent_item_id: str | None = Field(default=None, min_length=1, max_length=200)
    outcome: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    outcome_reason: str | None = Field(
        default=None, max_length=MAX_WORK_OUTCOME_REASON_LENGTH
    )
    request_id: str | None = Field(default=None, min_length=1, max_length=200)
    # Names the work itself (for example one defect's signature), not this
    # caller's retry: every caller in the project gets the one item it names.
    dedupe_key: str | None = Field(default=None, min_length=1, max_length=200)


WORK_DEDUPE_KEY_DESCRIPTION = (
    "A project-wide name for this work, such as the defect's error signature. "
    "When an item with this key exists in the project, Core returns it with "
    "existing=true instead of creating another; read it and check in there."
)


def work_dedupe_item_id(engagement_id: str, dedupe_key: str) -> str:
    """The one item ID a project-wide dedupe key names, whoever creates it."""

    return str(uuid5(NAMESPACE_URL, f"nebula:work-dedupe:{engagement_id}:{dedupe_key}"))


MAX_CHECK_IN_SUMMARY = 4_000
# Work items with this title are operator action requests ("Needs you").
NEEDS_YOU_TITLE_PREFIX = "Needs you:"
NEEDS_YOU_REOPEN_REFUSAL = (
    "This Needs-you request is closed, and an agent cannot reopen it. Post "
    "progress on your own Work item; if the operator is needed again, open a "
    "new request."
)


def is_needs_you_title(title: str) -> bool:
    return title.strip().casefold().startswith(NEEDS_YOU_TITLE_PREFIX.casefold())


# Only the typed request tools write a Needs-you item: one an agent titles by
# hand has no typed record, so the board can neither approve it nor auto-check it.
NEEDS_YOU_CREATE_REFUSAL = (
    "Work tools cannot open a Needs-you request: a hand-titled item has no "
    "typed record, so the operator cannot approve or deny it. Butler: use "
    "nebula.supervisor.request_operator_action (approve_change for a yes/no "
    "approval such as a code change). A goal agent: use "
    "goal.request_operator_action. Otherwise title the item as your own task."
)


def refuse_agent_needs_you(title: str) -> None:
    """Refuse an agent-created Work item that would pose as a Needs-you request."""

    if is_needs_you_title(title):
        raise ConflictError(NEEDS_YOU_CREATE_REFUSAL)


class WorkCheckIn(NebulaModel):
    summary: str = Field(min_length=1, max_length=MAX_CHECK_IN_SUMMARY)
    next_step: str | None = Field(default=None, max_length=2_000)
    blocker: str | None = Field(default=None, max_length=2_000)
    status: WorkStatus | None = None
    # Moves the item to this stage with the update; omitted keeps its stage.
    stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    # Records this project-defined outcome; a final one closes the item at
    # its stage and needs outcome_reason. reopen clears a recorded outcome.
    outcome: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    outcome_reason: str | None = Field(
        default=None, max_length=MAX_WORK_OUTCOME_REASON_LENGTH
    )
    reopen: bool = False
    request_id: str | None = Field(default=None, min_length=1, max_length=200)
    expected_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def reopen_or_outcome(self) -> "WorkCheckIn":
        if self.reopen and self.outcome is not None:
            raise ValueError("send either outcome or reopen, not both")
        return self


class WorkSettingPatch(NebulaModel):
    enabled: bool
    expected_revision: int | None = Field(default=None, ge=1)


class WorkStagesPatch(NebulaModel):
    """Replace a project's Work schema; items keep their keys.

    ``kinds`` and ``outcomes`` are optional: omitting one keeps the project's
    saved list, so a stages-only caller does not erase them.
    """

    stages: list[WorkStage] = Field(max_length=MAX_WORK_STAGES)
    kinds: list[WorkKind] | None = Field(default=None, max_length=MAX_WORK_KINDS)
    outcomes: list[WorkOutcome] | None = Field(
        default=None, max_length=MAX_WORK_OUTCOMES
    )
    expected_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def unique_keys(self) -> "WorkStagesPatch":
        validate_work_schema(self.stages, self.kinds or [], self.outcomes or [])
        return self


class ButlerStageSummariesWrite(NebulaModel):
    expected_revision: int = Field(ge=1)
    summaries: dict[
        Annotated[str, Field(pattern=WORK_STAGE_KEY_PATTERN)],
        Annotated[str, Field(min_length=1, max_length=MAX_STAGE_SUMMARY_LENGTH)],
    ] = Field(min_length=1, max_length=MAX_WORK_STAGES)

    @field_validator("summaries")
    @classmethod
    def concise_summaries(cls, values: dict[str, str]) -> dict[str, str]:
        summaries = {key: " ".join(value.split()) for key, value in values.items()}
        if not all(summaries.values()):
            raise ValueError("Stage summaries cannot be blank")
        return summaries


class WorkListRequest(NebulaModel):
    # Models often send "" for an unused optional; it means this project.
    project_name: str | None = Field(default=None, max_length=300)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class WorkGetRequest(NebulaModel):
    item_id: str = Field(min_length=1, max_length=200)
    description_offset: int = Field(default=0, ge=0)


class WorkPatch(NebulaModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=20_000)
    priority: WorkPriority | None = None
    assignee_session_id: str | None = Field(default=None, max_length=200)
    # An explicit null clears the stage, kind, parent or outcome; clearing a
    # final outcome reopens the item.
    stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    kind: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    parent_item_id: str | None = Field(default=None, min_length=1, max_length=200)
    outcome: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    outcome_reason: str | None = Field(
        default=None, max_length=MAX_WORK_OUTCOME_REASON_LENGTH
    )
    expected_revision: int | None = Field(default=None, ge=1)


class WorkImportUpdate(NebulaModel):
    summary: str = Field(min_length=1, max_length=4_000)
    next_step: str | None = Field(default=None, max_length=2_000)
    blocker: str | None = Field(default=None, max_length=2_000)
    status: WorkStatus | None = None
    # The source's identity for this update. A later import with a new
    # update_id posts another update; without one an item gets only its first.
    update_id: str | None = Field(default=None, min_length=1, max_length=200)


class WorkImportItem(NebulaModel):
    external_id: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=20_000)
    status: WorkStatus = "backlog"
    priority: WorkPriority = "normal"
    # The source owns an imported item's stage, kind, parent and outcome:
    # each import that sends one sets it.
    stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    kind: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    # The parent's external_id in the same import project; it must come
    # earlier in this batch or have been imported before.
    parent_external_id: str | None = Field(default=None, min_length=1, max_length=200)
    outcome: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    outcome_reason: str | None = Field(
        default=None, max_length=MAX_WORK_OUTCOME_REASON_LENGTH
    )
    update: WorkImportUpdate | None = None


class WorkImportProject(NebulaModel):
    external_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=20_000)
    status: EngagementStatus = EngagementStatus.DRAFT
    engagement_id: str | None = None
    parent_engagement_id: str | None = None
    workspace_path: str | None = Field(default=None, max_length=4096)
    items: list[WorkImportItem] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def unique_items(self) -> "WorkImportProject":
        if self.engagement_id is not None and self.workspace_path is not None:
            raise ValueError(
                "workspace_path cannot change an existing project during import"
            )
        if self.engagement_id is not None and self.parent_engagement_id is not None:
            raise ValueError("use the project batch API to link an existing project")
        ids = [item.external_id for item in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("import item external IDs must be unique in each project")
        return self


class WorkImportBatch(NebulaModel):
    source: str = Field(min_length=1, max_length=100)
    projects: list[WorkImportProject] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def bounded_unique_projects(self) -> "WorkImportBatch":
        ids = [project.external_id for project in self.projects]
        if len(ids) != len(set(ids)):
            raise ValueError("import project external IDs must be unique in each batch")
        if sum(len(project.items) for project in self.projects) > 500:
            raise ValueError("an import batch may contain at most 500 items")
        return self


class WorkImportItemResult(NebulaModel):
    external_id: str
    item_id: str
    update_id: str | None = None


class WorkImportProjectResult(NebulaModel):
    external_id: str
    engagement_id: str
    items: list[WorkImportItemResult]


class WorkImportResult(NebulaModel):
    projects: list[WorkImportProjectResult]


class WorkProjectBatchUpdate(NebulaModel):
    project_ids: list[str] = Field(min_length=1, max_length=100)
    parent_engagement_id: str | None = None
    work_enabled: bool | None = None

    @model_validator(mode="after")
    def valid_batch(self) -> "WorkProjectBatchUpdate":
        if len(self.project_ids) != len(set(self.project_ids)):
            raise ValueError("project IDs must be unique")
        if self.parent_engagement_id is None and self.work_enabled is None:
            raise ValueError("parent_engagement_id or work_enabled is required")
        return self


class WorkProjectBatchResult(NebulaModel):
    updated: int


class WorkAgentActivity(NebulaModel):
    session_id: str
    engagement_id: str
    title: str
    state: Literal["working", "waiting"]
    turn_id: str


class WorkAgentItem(NebulaModel):
    id: str
    title: str
    status: WorkStatus
    last_update_at: datetime | None


class WorkAgentRosterEntry(WorkAgentActivity):
    # A recorded assignment or chat link, not proof of the agent's exact focus.
    work_item: WorkAgentItem | None = None


class WorkChangeFeed:
    """In-process signals; clients reread Core after connecting or a change."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[str]]] = (
            set()
        )

    def subscribe(self) -> asyncio.Queue[str]:
        subscriber = (asyncio.get_running_loop(), asyncio.Queue[str](maxsize=1))
        with self._lock:
            self._subscribers.add(subscriber)
        return subscriber[1]

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        with self._lock:
            self._subscribers = {
                subscriber
                for subscriber in self._subscribers
                if subscriber[1] is not queue
            }

    def publish(self, kind: Literal["work", "projects"] = "work") -> None:
        with self._lock:
            subscribers = tuple(self._subscribers)
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(self._enqueue, queue, kind)
            except (
                RuntimeError
            ):  # diagnostic-expected: the subscriber event loop has closed.
                self.unsubscribe(queue)

    @staticmethod
    def _enqueue(queue: asyncio.Queue[str], kind: str) -> None:
        if queue.full() and queue.get_nowait() == "projects":
            kind = "projects"
        queue.put_nowait(kind)


_feeds_lock = Lock()
_feeds: WeakKeyDictionary[NebulaStore, WorkChangeFeed] = WeakKeyDictionary()


def work_change_feed(store: NebulaStore) -> WorkChangeFeed:
    with _feeds_lock:
        feed = _feeds.get(store)
        if feed is None:
            feed = WorkChangeFeed()
            _feeds[store] = feed
            store.on_chat_activity_change(feed.publish)
        return feed


# Butler's own Work tools send this header so an edit's history names Butler.
WORK_ACTOR_HEADER = "X-Nebula-Work-Actor"


class WorkRuleError(ValueError):
    """A Work write the project's schema refuses; the API answers 422."""


OPEN_WORK_STATUSES = ("backlog", "ready", "in_progress", "blocked", "review")
_SCHEMA_FIELDS = ("kind", "parent_item_id", "stage", "outcome", "outcome_reason")


@dataclass(frozen=True)
class WorkSchema:
    """A project's effective Work schema and the project that defines it."""

    stages: tuple[WorkStage, ...]
    kinds: tuple[WorkKind, ...]
    outcomes: tuple[WorkOutcome, ...]
    owner_id: str | None

    def stage_index(self, key: str | None) -> int | None:
        for index, stage in enumerate(self.stages):
            if stage.key == key:
                return index
        return None

    def stage_label(self, key: str | None) -> str:
        index = self.stage_index(key)
        return self.stages[index].label if index is not None else (key or "none")

    def kind(self, key: str | None) -> WorkKind | None:
        return next((kind for kind in self.kinds if kind.key == key), None)

    def outcome(self, key: str | None) -> WorkOutcome | None:
        return next((item for item in self.outcomes if item.key == key), None)

    def outcome_label(self, key: str | None) -> str:
        found = self.outcome(key)
        return found.label if found is not None else (key or "none")

    def closes(self, key: str | None) -> bool:
        found = self.outcome(key)
        return found is not None and found.final

    def agent_view(
        self, *, text_limit: int | None = None, labels: bool = True
    ) -> dict[str, object]:
        """The schema as agents read it: keys, labels and entry criteria.

        ``text_limit`` shortens criteria and descriptions, marked with "…".
        """

        def entry(values: dict[str, object], text_key: str) -> dict[str, object]:
            text = str(values.pop(text_key, "") or "")
            if text_limit is not None and len(text) > text_limit:
                text = f"{text[:text_limit]}…" if text_limit else ""
            if not labels:
                values.pop("label", None)
            return values | ({text_key: text} if text else {})

        return {
            "stages": [
                entry(
                    {
                        "key": stage.key,
                        "label": stage.label,
                        "criteria": stage.criteria,
                    },
                    "criteria",
                )
                for stage in self.stages
            ],
            "kinds": [
                entry(
                    kind.model_dump(mode="json", exclude_defaults=True), "description"
                )
                for kind in self.kinds
            ],
            "outcomes": [
                {"key": item.key}
                | ({"label": item.label} if labels else {})
                | {"final": item.final}
                for item in self.outcomes
            ],
        }

    def agent_envelopes(self) -> Iterator[dict[str, object]]:
        """What work.list says about the schema, whole first, then ever shorter.

        A schema within its documented limits can exceed a whole agent result.
        A shortened one keeps every key and leaves half the result for items.
        """

        if not self.stages:
            yield {}
            return
        yield {**self.agent_view(), "schema_rules": WORK_SCHEMA_RULES}
        rules = f"{WORK_SCHEMA_RULES} {WORK_SCHEMA_SHORTENED}"
        for text_limit in (240, 120, 60, 0):
            shortened = {
                **self.agent_view(text_limit=text_limit),
                "schema_truncated": True,
                "schema_rules": rules,
            }
            if model_result_bytes(shortened) <= MAX_EXCERPT_BYTES // 2:
                yield shortened
        yield {
            **self.agent_view(text_limit=0, labels=False),
            "schema_truncated": True,
            "schema_rules": rules,
        }


def _keys(entries: "builtins.list[WorkStage] | tuple[object, ...]") -> str:
    return ", ".join(getattr(entry, "key") for entry in entries) or "none"


class WorkStageCount(NebulaModel):
    stage: str | None
    kind: str | None
    open: int
    closed: int


class WorkStageLead(NebulaModel):
    id: str
    engagement_id: str
    title: str
    kind: str | None


class WorkStageRollup(NebulaModel):
    """A project's stage, derived from its open items, with per-stage counts.

    ``stage`` is the most advanced stage any open item of the project or its
    inheriting sub-projects holds; null when no open item has a known stage.
    ``finished`` is true when the project has items and none is open.
    """

    engagement_id: str
    schema_owner_id: str | None
    stage: str | None
    leads: builtins.list[WorkStageLead]
    counts: builtins.list[WorkStageCount]
    open_items: int
    closed_items: int
    finished: bool


class WorkService:
    def __init__(self, store: NebulaStore) -> None:
        self.store = store
        self.changes = work_change_feed(store)

    async def enabled(self, engagement_id: str) -> bool:
        with self.store.database.read_only():
            return (await self.store.get(Engagement, engagement_id)).work_enabled

    async def active_agents(
        self, engagement_id: str | None = None, *, include_butler: bool = True
    ) -> list[WorkAgentActivity]:
        """The live Work roster used by the operator view and agent tool.

        ``include_butler=False`` leaves out Butler's own chats (its check
        chats): agents' work tools refuse them, so listing them only sent
        Butler to read chats it can never open.
        """

        if engagement_id is not None:
            project = await self.store.get(Engagement, engagement_id)
            if project.status == EngagementStatus.ARCHIVED:
                return []
        active_statuses = [
            ChatTurnStatus.QUEUED,
            ChatTurnStatus.ROUTING,
            ChatTurnStatus.WAITING_APPROVAL,
            ChatTurnStatus.WAITING_CALLBACK,
            ChatTurnStatus.FINALIZING,
            ChatTurnStatus.INTERRUPTED,
        ]
        turns = await self.store.chat_turn_status_rows(
            active_statuses,
            engagement_id=engagement_id,
        )
        turns = [
            turn
            for turn in turns
            if turn.status != ChatTurnStatus.INTERRUPTED or turn.recovery_visible
        ]
        sessions = {
            session.id: session
            for session in (
                await self.store.chat_session_agent_rows(
                    session_ids={turn.session_id for turn in turns},
                    include_temporary=True,
                )
            )
        }
        activity: list[WorkAgentActivity] = []
        project_statuses: dict[str, EngagementStatus] = {}
        for turn in turns:
            session = sessions.get(turn.session_id)
            if session is None:
                raise NotFoundError(
                    f"chat_sessions entity not found: {turn.session_id}"
                )
            if engagement_id is not None and session.engagement_id != engagement_id:
                continue
            if session.metadata.get("temporary_assistant") or session.metadata.get(
                "side_chat"
            ):
                continue
            if not include_butler and session.metadata.get("control_assistant") is True:
                continue
            if engagement_id is None:
                project_status = project_statuses.get(session.engagement_id)
                if project_status is None:
                    project_status = (
                        await self.store.get(Engagement, session.engagement_id)
                    ).status
                    project_statuses[session.engagement_id] = project_status
                if project_status == EngagementStatus.ARCHIVED:
                    continue
            waiting = not isinstance(session.metadata.get("subagent_id"), str) and (
                turn.status == ChatTurnStatus.WAITING_APPROVAL
                or turn.status == ChatTurnStatus.INTERRUPTED
                and not turn.core_resume_pending
            )
            activity.append(
                WorkAgentActivity(
                    session_id=session.id,
                    engagement_id=session.engagement_id,
                    title=session.title,
                    state="waiting" if waiting else "working",
                    turn_id=turn.id,
                )
            )
        return activity

    async def agent_roster(self, engagement_id: str) -> list[WorkAgentRosterEntry]:
        """Read this project's live agents and their recorded open Work links."""

        activity = await self.active_agents(engagement_id, include_butler=False)
        if not activity:
            return []
        items: list[WorkItem] = []
        offset = 0
        while page := (
            await self.store.list_entities(
                WorkItem,
                engagement_id=engagement_id,
                offset=offset,
                limit=1_000,
                newest_first=True,
            )
        ):
            items.extend(page)
            offset += len(page)
        open_items = [item for item in items if item.status != "done"]
        roster: list[WorkAgentRosterEntry] = []
        for agent in activity:
            linked = next(
                (
                    item
                    for item in open_items
                    if item.assignee_session_id == agent.session_id
                    or item.source_kind == "chat"
                    and item.source_id == agent.session_id
                ),
                None,
            )
            roster.append(
                WorkAgentRosterEntry(
                    **agent.model_dump(),
                    work_item=(
                        WorkAgentItem(
                            id=linked.id,
                            title=linked.title,
                            status=linked.status,
                            last_update_at=linked.last_update_at,
                        )
                        if linked is not None
                        else None
                    ),
                )
            )
        return roster

    async def set_enabled(
        self, engagement_id: str, enabled: bool, *, expected_revision: int | None = None
    ) -> Engagement:
        for _ in range(3):
            project = await self.store.get(Engagement, engagement_id)
            if expected_revision is not None and project.revision != expected_revision:
                raise ConflictError(
                    "project Work setting changed; read its current revision"
                )
            if project.work_enabled == enabled:
                return project
            try:
                updated = await self.store.update(
                    Engagement,
                    engagement_id,
                    {"work_enabled": enabled},
                    expected_revision=project.revision,
                )
                self.changes.publish("projects")
                return updated
            except ConflictError:
                if expected_revision is not None:
                    raise
                # diagnostic-expected: concurrent settings edits are retried.
                continue
        raise ConflictError("project Work setting changed concurrently; retry")

    async def _session(
        self,
        engagement_id: str,
        session_id: str | None,
        *,
        allow_parent: bool = False,
    ) -> None:
        if session_id is None:
            return
        session = await self.store.get(ChatSession, session_id)
        if session.engagement_id == engagement_id:
            return
        if (
            allow_parent
            and (await self.store.get(Engagement, engagement_id)).parent_engagement_id
            == session.engagement_id
        ):
            return
        raise NotFoundError("conversation does not belong to this project")

    async def agent_project(
        self, engagement_id: str, project_name: str | None = None
    ) -> str:
        """Resolve this project or one directly linked child for a Work tool."""
        if not (await self.enabled(engagement_id)):
            raise ValueError("Work is off for this project")
        if not project_name:
            return engagement_id
        projects = await self.store.find_entities(
            Engagement,
            {"name": project_name, "parent_engagement_id": engagement_id},
            limit=2,
        )
        if not projects:
            raise NotFoundError("linked Work project not found")
        if len(projects) != 1:
            raise ConflictError("linked Work project name is ambiguous")
        if not projects[0].work_enabled:
            raise ValueError("Work is off for this project")
        return projects[0].id

    async def agent_item_project(self, engagement_id: str, item_id: str) -> str:
        """Allow a Work tool to use an item in its project or a direct child."""
        if not (await self.enabled(engagement_id)):
            raise ValueError("Work is off for this project")
        item = await self.store.get(WorkItem, item_id)
        if item.engagement_id == engagement_id:
            return engagement_id
        project = await self.store.get(Engagement, item.engagement_id)
        if project.parent_engagement_id != engagement_id:
            raise NotFoundError("work item does not belong to this project")
        if not project.work_enabled:
            raise ValueError("Work is off for this project")
        return project.id

    async def get(self, engagement_id: str, item_id: str) -> WorkItem:
        item = await self.store.get(WorkItem, item_id)
        if item.engagement_id != engagement_id:
            raise NotFoundError("work item does not belong to this project")
        return item

    async def list(
        self, engagement_id: str, *, offset: int = 0, limit: int = 500
    ) -> list[WorkItem]:
        (await self.store.get(Engagement, engagement_id))
        return await self.store.list_entities(
            WorkItem,
            engagement_id=engagement_id,
            offset=offset,
            limit=limit,
            newest_first=True,
        )

    async def agent_list_page(
        self,
        engagement_id: str,
        *,
        offset: int = 0,
        limit: int = 20,
        envelope: dict[str, object] | None = None,
        schema: WorkSchema | None = None,
    ) -> dict[str, object]:
        """A byte-fitted page of Work summaries for either agent transport.

        A ``schema`` too long to leave room for an item is shortened to fit.
        """

        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("offset must be nonnegative and limit between 1 and 100")
        rows = await self.list(engagement_id, offset=offset, limit=limit + 1)
        summaries: list[dict[str, object]] = []
        for item in rows[:limit]:
            summary = item.model_dump(mode="json", exclude={"description"})
            for key in _SCHEMA_FIELDS:
                # Unused schema fields only cost the agent page room.
                if summary.get(key) is None:
                    summary.pop(key, None)
            summary["description_preview"] = item.description[:256]
            summary["description_truncated"] = len(item.description) > 256
            summaries.append(summary)

        def page(described: dict[str, object], count: int) -> dict[str, object]:
            return {
                **(envelope or {}),
                **described,
                "items": summaries[:count],
                "offset": offset,
                "next_offset": offset + count if len(rows) > count else None,
            }

        for described in schema.agent_envelopes() if schema else iter([{}]):
            count = 0
            while (
                count < len(summaries)
                and model_result_bytes(page(described, count + 1)) <= MAX_EXCERPT_BYTES
            ):
                count += 1
            result = page(described, count)
            if count or (not rows and model_result_bytes(result) <= MAX_EXCERPT_BYTES):
                return result
        raise ValueError("Work item summary exceeds the model-delivery bound")

    async def agent_get_item(
        self,
        engagement_id: str,
        item_id: str,
        *,
        description_offset: int = 0,
        envelope: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Read a Work item with its description in byte-fitted chunks."""

        item = await self.get(engagement_id, item_id)
        envelope = envelope or {}
        description = item.description
        if not 0 <= description_offset <= len(description):
            raise ValueError("description_offset is outside this item's description")
        base = item.model_dump(mode="json", exclude={"description"})

        def chunk(length: int) -> dict[str, object]:
            end = description_offset + length
            return {
                **envelope,
                "item": {**base, "description": description[description_offset:end]},
                "description_offset": description_offset,
                "next_description_offset": end if end < len(description) else None,
            }

        remaining = min(4096, len(description) - description_offset)
        low, high = 0, remaining
        while low < high:
            middle = (low + high + 1) // 2
            if model_result_bytes(chunk(middle)) <= MAX_EXCERPT_BYTES:
                low = middle
            else:
                high = middle - 1
        result = chunk(low)
        if model_result_bytes(result) > MAX_EXCERPT_BYTES or remaining > 0 and low == 0:
            raise ValueError("Work item metadata exceeds the model-delivery bound")
        return result

    async def updates(
        self, engagement_id: str, item_id: str, *, limit: int = 200
    ) -> builtins.list[WorkUpdate]:
        (await self.get(engagement_id, item_id))
        return await self.store.find_entities(
            WorkUpdate,
            {"item_id": item_id},
            engagement_id=engagement_id,
            limit=limit,
            newest_first=True,
        )

    async def agent_updates_page(
        self,
        engagement_id: str,
        item_id: str,
        *,
        offset: int = 0,
        limit: int = 20,
        envelope: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Page every saved check-in with compact, byte-fitted summaries."""

        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("offset must be nonnegative and limit between 1 and 100")
        (await self.get(engagement_id, item_id))
        envelope = envelope or {}
        rows = await self.store.find_entities(
            WorkUpdate,
            {"item_id": item_id},
            engagement_id=engagement_id,
            offset=offset,
            limit=limit + 1,
            newest_first=True,
        )
        updates: list[dict[str, object]] = []
        for update in rows[:limit]:
            summary = update.model_dump(
                mode="json", exclude={"summary", "next_step", "blocker"}
            )
            summary["summary_preview"] = update.summary[:256]
            summary["summary_truncated"] = len(update.summary) > 256
            next_count = len(updates) + 1
            candidate = {
                **envelope,
                "updates": [*updates, summary],
                "offset": offset,
                "next_offset": offset + next_count if len(rows) > next_count else None,
            }
            if model_result_bytes(candidate) > MAX_EXCERPT_BYTES:
                break
            updates.append(summary)
        if rows and not updates:
            raise ValueError("Work check-in summary exceeds the model-delivery bound")
        return {
            **envelope,
            "updates": updates,
            "offset": offset,
            "next_offset": offset + len(updates) if len(rows) > len(updates) else None,
        }

    async def agent_get_update(
        self,
        engagement_id: str,
        item_id: str,
        update_id: str,
        *,
        field: Literal["summary", "next_step", "blocker"] = "summary",
        content_offset: int = 0,
        envelope: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Read exact check-in text in byte-fitted chunks."""

        (await self.get(engagement_id, item_id))
        update = await self.store.get(WorkUpdate, update_id)
        if update.engagement_id != engagement_id or update.item_id != item_id:
            raise NotFoundError("work check-in does not belong to this item")
        if field not in {"summary", "next_step", "blocker"}:
            raise ValueError("field must be summary, next_step, or blocker")
        content = getattr(update, field)
        if not 0 <= content_offset <= len(content or ""):
            raise ValueError("content_offset is outside this check-in field")
        envelope = envelope or {}
        base = update.model_dump(
            mode="json", exclude={"summary", "next_step", "blocker"}
        )

        def chunk(length: int) -> dict[str, object]:
            end = content_offset + length
            return {
                **envelope,
                "update": {
                    **base,
                    field: content[content_offset:end] if content is not None else None,
                },
                "field": field,
                "content_offset": content_offset,
                "content_length": len(content or ""),
                "next_content_offset": end
                if content is not None and end < len(content)
                else None,
            }

        remaining = min(4096, len(content or "") - content_offset)
        low, high = 0, remaining
        while low < high:
            middle = (low + high + 1) // 2
            if model_result_bytes(chunk(middle)) <= MAX_EXCERPT_BYTES:
                low = middle
            else:
                high = middle - 1
        result = chunk(low)
        if model_result_bytes(result) > MAX_EXCERPT_BYTES or remaining > 0 and low == 0:
            raise ValueError("Work check-in metadata exceeds the model-delivery bound")
        return result

    async def create(
        self,
        engagement_id: str,
        data: WorkCreate,
        *,
        actor_id: str,
        source_session_id: str | None = None,
        notify: bool = True,
    ) -> WorkItem:
        item, _created = await self.create_with_outcome(
            engagement_id,
            data,
            actor_id=actor_id,
            source_session_id=source_session_id,
            notify=notify,
        )
        return item

    async def create_with_outcome(
        self,
        engagement_id: str,
        data: WorkCreate,
        *,
        actor_id: str,
        source_session_id: str | None = None,
        notify: bool = True,
    ) -> tuple[WorkItem, bool]:
        """Create the item, or return the one its request or dedupe key names.

        The flag is False when an existing item was returned.
        """

        (await self.store.get(Engagement, engagement_id))
        (await self._session(engagement_id, data.assignee_session_id))
        (await self._session(engagement_id, source_session_id))
        if data.source_kind == "chat" and data.source_id:
            (await self._session(engagement_id, data.source_id))
        if data.source_kind == "mission" and data.source_id:
            run = await self.store.get(AgentRun, data.source_id)
            if run.engagement_id != engagement_id:
                raise NotFoundError("mission does not belong to this project")
        if source_session_id is not None:
            data = data.model_copy(
                update={
                    "source_kind": "chat",
                    "source_id": source_session_id,
                    "assignee_session_id": data.assignee_session_id
                    or source_session_id,
                }
            )
        item_id = (
            work_dedupe_item_id(engagement_id, data.dedupe_key)
            if data.dedupe_key
            else str(
                uuid5(
                    NAMESPACE_URL,
                    f"nebula:work:{engagement_id}:{actor_id}:{data.request_id}",
                )
            )
            if data.request_id
            else None
        )
        if item_id:
            try:
                return await self.get(engagement_id, item_id), False
            except NotFoundError:
                # diagnostic-expected: an unused request ID has no existing item.
                pass
        state = await self._checked(
            engagement_id,
            None,
            {
                "status": data.status,
                **{key: getattr(data, key) for key in _SCHEMA_FIELDS},
            },
        )
        fields = {
            "engagement_id": engagement_id,
            "title": data.title,
            "description": data.description,
            "priority": data.priority,
            "assignee_session_id": data.assignee_session_id,
            "source_kind": data.source_kind,
            "source_id": data.source_id,
            **state,
        }
        item = WorkItem(id=item_id, **fields) if item_id else WorkItem(**fields)
        try:
            created = await self.store.create(item)
            if notify:
                self.changes.publish()
            return created, True
        except ConflictError:
            if item_id:
                return await self.get(engagement_id, item_id), False
            raise

    async def patch(
        self,
        engagement_id: str,
        item_id: str,
        data: WorkPatch,
        *,
        actor_kind: Literal["operator", "agent", "import"] = "operator",
        actor_id: str = "operator",
    ) -> WorkItem:
        """Edit an item; a stage or outcome change also records an update."""

        changes = {
            key: value
            for key, value in data.model_dump(
                exclude_unset=True, exclude={"expected_revision"}
            ).items()
            if value is not None
            or key in {"assignee_session_id", "stage", *_SCHEMA_FIELDS}
        }
        (await self._session(engagement_id, changes.get("assignee_session_id")))
        for _ in range(1 if data.expected_revision is not None else 3):
            item = await self.get(engagement_id, item_id)
            if (
                data.expected_revision is not None
                and item.revision != data.expected_revision
            ):
                raise ConflictError("work item changed; read its current revision")
            if not changes:
                return item
            # Rules and history depend on the item just read, so a retry derives
            # them again instead of saving what an earlier attempt worked out.
            applied = changes
            touched = [key for key in _SCHEMA_FIELDS if key in changes]
            history: WorkUpdate | None = None
            if touched:
                schema = await self._schema_for(engagement_id)
                state = await self._checked(
                    engagement_id,
                    item,
                    {
                        "status": item.status,
                        **{key: getattr(item, key) for key in _SCHEMA_FIELDS},
                        **{key: changes[key] for key in touched},
                    },
                    schema,
                )
                applied = {
                    **changes,
                    **{
                        key: value
                        for key, value in state.items()
                        if value != getattr(item, key)
                    },
                }
                summary = self._history_summary(schema, item, state)
                if summary is not None:
                    history = WorkUpdate(
                        engagement_id=engagement_id,
                        item_id=item_id,
                        summary=summary,
                        status=state["status"],  # type: ignore[arg-type]
                        stage=state.get("stage"),  # type: ignore[arg-type]
                        effective_stage=state.get("stage"),  # type: ignore[arg-type]
                        previous_stage=item.stage,
                        outcome=state.get("outcome"),  # type: ignore[arg-type]
                        previous_outcome=item.outcome,
                        outcome_reason=state.get("outcome_reason"),  # type: ignore[arg-type]
                        actor_kind=actor_kind,
                        actor_id=actor_id,
                    )
                    applied["last_update_at"] = history.created_at
            try:
                if history is None:
                    updated = await self.store.update(
                        WorkItem, item_id, applied, expected_revision=item.revision
                    )
                else:
                    async with self.store.transaction() as transaction:
                        (await transaction.add(history))
                        updated = await transaction.update(
                            WorkItem, item_id, applied, expected_revision=item.revision
                        )
                self.changes.publish()
                return updated
            except ConflictError:
                if data.expected_revision is not None:
                    raise
                # diagnostic-expected: a concurrent edit retries with the latest revision.
                continue
        raise ConflictError("work item changed concurrently; retry")

    async def _fabrication_guard(
        self, engagement_id: str, data: WorkCheckIn
    ) -> GuardResult | None:
        """Check an agent check-in's text; a guard failure never blocks it."""

        text = "\n".join(
            part for part in (data.summary, data.next_step, data.blocker) if part
        )
        try:
            return await asyncio.to_thread(check_text, engagement_id, text)
        except Exception as exc:
            record_caught_exception(
                "projects",
                "projects.fabrication_guard_failed",
                "The Work check-in fabrication guard failed; the check-in continues.",
                exc,
                stage="work-check-in",
            )
            return None

    @staticmethod
    def _flagged_check_in(data: WorkCheckIn, guard: GuardResult) -> WorkCheckIn:
        """Append the guard's finding to the summary within its length bound."""

        note = guard.note()
        room = MAX_CHECK_IN_SUMMARY - len(note) - 2
        summary = (
            data.summary
            if len(data.summary) <= room
            else data.summary[: max(0, room - 1)].rstrip() + "…"
        )
        return data.model_copy(
            update={"summary": f"{summary}\n\n{note}"[:MAX_CHECK_IN_SUMMARY]}
        )

    async def check_in(
        self,
        engagement_id: str,
        item_id: str,
        data: WorkCheckIn,
        *,
        actor_kind: Literal["operator", "agent", "import"],
        actor_id: str,
        source_session_id: str | None = None,
        source_turn_id: str | None = None,
        source_run_id: str | None = None,
        allow_parent_source_session: bool = False,
        notify: bool = True,
    ) -> WorkUpdate:
        update, _guard = await self.check_in_guarded(
            engagement_id,
            item_id,
            data,
            actor_kind=actor_kind,
            actor_id=actor_id,
            source_session_id=source_session_id,
            source_turn_id=source_turn_id,
            source_run_id=source_run_id,
            allow_parent_source_session=allow_parent_source_session,
            notify=notify,
        )
        return update

    async def check_in_guarded(
        self,
        engagement_id: str,
        item_id: str,
        data: WorkCheckIn,
        *,
        actor_kind: Literal["operator", "agent", "import"],
        actor_id: str,
        source_session_id: str | None = None,
        source_turn_id: str | None = None,
        source_run_id: str | None = None,
        allow_parent_source_session: bool = False,
        notify: bool = True,
    ) -> tuple[WorkUpdate, GuardResult | None]:
        """Record a check-in; agent text first passes the fabrication guard.

        ``flag`` mode appends the finding to the stored summary and records a
        diagnostic; ``reject`` mode raises :class:`FabricationRejected`.
        """

        (
            await self._session(
                engagement_id,
                source_session_id,
                allow_parent=allow_parent_source_session,
            )
        )
        source_engagement_id = (
            (await self.store.get(ChatSession, source_session_id)).engagement_id
            if source_session_id is not None
            else None
        )
        update_id = (
            str(
                uuid5(
                    NAMESPACE_URL,
                    f"nebula:work-update:{engagement_id}:{actor_id}:{data.request_id}",
                )
            )
            if data.request_id
            else None
        )
        if update_id:
            try:
                existing = await self.store.get(WorkUpdate, update_id)
                if (
                    existing.engagement_id == engagement_id
                    and existing.item_id == item_id
                ):
                    return existing, None
                raise ConflictError("request_id is already used for another work item")
            except NotFoundError:
                # diagnostic-expected: an unused request ID has no existing update.
                pass
        guard = (
            await self._fabrication_guard(engagement_id, data)
            if actor_kind == "agent"
            else None
        )
        if guard is not None and guard.flagged:
            record_diagnostic(
                "warning",
                "projects",
                "projects.work_checkin_fabrication_flagged",
                "A Work check-in cited commits or sign-offs the guard could not find: "
                + guard.note(),
                project_id=engagement_id,
                outcome="denied" if guard.mode == "reject" else "degraded",
                stage="work-check-in",
                metadata={
                    "mode": guard.mode,
                    "count": len(guard.phantom_hashes),
                    "warning_count": len(guard.forged_signoffs),
                    "entity_id": item_id,
                },
            )
            if guard.mode == "reject":
                raise FabricationRejected(guard.phantom_hashes, guard.forged_signoffs)
            data = self._flagged_check_in(data, guard)
        for _ in range(3):
            item = await self.get(engagement_id, item_id)
            if (
                data.expected_revision is not None
                and item.revision != data.expected_revision
            ):
                raise ConflictError("work item changed; read its current revision")
            status = "blocked" if data.blocker else (data.status or item.status)
            if (
                actor_kind == "agent"
                and item.status == "done"
                and status != "done"
                and is_needs_you_title(item.title)
            ):
                # A goal that used a closed request as its progress log put it
                # back on the operator's Needs-you list with nothing to do.
                raise ConflictError(NEEDS_YOU_REOPEN_REFUSAL)
            stage = data.stage or item.stage
            schema = await self._schema_for(engagement_id)
            outcome_set = data.outcome is not None
            state = await self._checked(
                engagement_id,
                item,
                {
                    "status": status,
                    "kind": item.kind,
                    "parent_item_id": item.parent_item_id,
                    "stage": stage,
                    "outcome": (
                        data.outcome
                        if outcome_set
                        else None
                        if data.reopen
                        else item.outcome
                    ),
                    "outcome_reason": (
                        item.outcome_reason
                        if outcome_set
                        and data.outcome == item.outcome
                        and data.outcome_reason is None
                        else data.outcome_reason
                        if outcome_set
                        else None
                        if data.reopen
                        else item.outcome_reason
                    ),
                },
                schema,
            )
            if data.reopen and state["status"] == "done" and item.status == "done":
                state = await self._checked(
                    engagement_id, item, {**state, "status": "in_progress"}, schema
                )
            status = state["status"]  # type: ignore[assignment]
            stage = state["stage"]  # type: ignore[assignment]
            history = {
                "previous_stage": item.stage,
                "outcome": state["outcome"],
                "previous_outcome": item.outcome,
                "outcome_reason": state["outcome_reason"],
            }
            update = (
                WorkUpdate(
                    id=update_id,
                    engagement_id=engagement_id,
                    item_id=item_id,
                    summary=data.summary,
                    next_step=data.next_step,
                    blocker=data.blocker,
                    status=status,
                    stage=data.stage,
                    effective_stage=stage,
                    actor_kind=actor_kind,
                    actor_id=actor_id,
                    source_session_id=source_session_id,
                    source_engagement_id=source_engagement_id,
                    source_turn_id=source_turn_id,
                    source_run_id=source_run_id,
                    **history,
                )
                if update_id
                else WorkUpdate(
                    engagement_id=engagement_id,
                    item_id=item_id,
                    summary=data.summary,
                    next_step=data.next_step,
                    blocker=data.blocker,
                    status=status,
                    stage=data.stage,
                    effective_stage=stage,
                    actor_kind=actor_kind,
                    actor_id=actor_id,
                    source_session_id=source_session_id,
                    source_engagement_id=source_engagement_id,
                    source_turn_id=source_turn_id,
                    source_run_id=source_run_id,
                    **history,
                )
            )
            try:
                async with self.store.transaction() as transaction:
                    (await transaction.add(update))
                    (
                        await transaction.update(
                            WorkItem,
                            item.id,
                            {
                                "status": status,
                                "stage": stage,
                                "outcome": state["outcome"],
                                "outcome_reason": state["outcome_reason"],
                                "last_update_at": update.created_at,
                            },
                            expected_revision=item.revision,
                        )
                    )
                if notify:
                    self.changes.publish()
                if status == "done" and is_needs_you_title(item.title):
                    # The board's Done and Cancel close a request this way.
                    from .operator_action_requests import (
                        settle_needs_you_checks_safely,
                    )

                    await settle_needs_you_checks_safely(self.store)
                return update, guard
            except ConflictError:
                # diagnostic-expected: concurrent check-ins retry after an ID lookup.
                if update_id:
                    try:
                        return await self.store.get(WorkUpdate, update_id), guard
                    except NotFoundError:
                        # diagnostic-expected: the conflicting write was another item edit.
                        pass
                if data.expected_revision is not None:
                    raise
        raise ConflictError("work item changed concurrently; retry")

    async def effective_stages(
        self, engagement: Engagement
    ) -> tuple[builtins.list[WorkStage], Engagement | None]:
        """A project's own stages, else its nearest ancestor's and that ancestor."""

        owner = await self._schema_owner(engagement)
        if owner is None:
            return [], None
        return owner.work_stages, (None if owner.id == engagement.id else owner)

    async def effective_schema(self, engagement: Engagement) -> WorkSchema:
        """The stages, kinds and outcomes a project uses, from one owner."""

        owner = await self._schema_owner(engagement)
        if owner is None:
            return WorkSchema((), (), (), None)
        return WorkSchema(
            tuple(owner.work_stages),
            tuple(owner.work_kinds),
            tuple(owner.work_outcomes),
            owner.id,
        )

    async def _schema_owner(self, engagement: Engagement) -> Engagement | None:
        """The project itself when it has stages, else its nearest such ancestor."""

        current: Engagement | None = engagement
        seen: set[str] = set()
        while current is not None and current.id not in seen:
            seen.add(current.id)
            if current.work_stages:
                return current
            if current.parent_engagement_id is None:
                break
            try:
                with (
                    self.store.database.read_only(),
                    read_work_stage_parent(current.parent_engagement_id),
                ):
                    current = await self.store.get(
                        Engagement, current.parent_engagement_id
                    )
            except NotFoundError:
                # diagnostic-expected: a removed parent leaves the project without stages.
                break
        return None

    async def _schema_for(self, engagement_id: str) -> WorkSchema:
        return await self.effective_schema(
            await self.store.get(Engagement, engagement_id)
        )

    async def _open_children(
        self, engagement_id: str, item_id: str
    ) -> builtins.list[WorkItem]:
        return await self.store.find_entities(
            WorkItem,
            {"parent_item_id": item_id, "status": list(OPEN_WORK_STATUSES)},
            engagement_id=engagement_id,
            limit=6,
        )

    async def _checked(
        self,
        engagement_id: str,
        before: WorkItem | None,
        after: dict[str, object],
        schema: WorkSchema | None = None,
    ) -> dict[str, object]:
        """Apply the project's Work schema to an item's next state.

        ``after`` holds the item's next ``status`` and schema fields. Returns
        it with the status and outcome the rules imply: a final outcome closes
        the item (status done); clearing a final outcome, or moving a closed
        item off done, reopens it. A key the item already held is not
        rechecked, so a schema edit never strands existing items.
        """

        schema = schema or await self._schema_for(engagement_id)
        state = dict(after)

        def changed(field: str) -> bool:
            return before is None or getattr(before, field) != state.get(field)

        stage = state.get("stage")
        if (
            isinstance(stage, str)
            and changed("stage")
            and schema.stages
            and schema.stage_index(stage) is None
        ):
            raise WorkRuleError(
                f"Unknown Work stage {stage!r}. This project's stages: "
                f"{_keys(schema.stages)}."
            )
        kind_key = state.get("kind")
        kind = schema.kind(kind_key if isinstance(kind_key, str) else None)
        if isinstance(kind_key, str) and kind is None and changed("kind"):
            raise WorkRuleError(
                f"Unknown Work kind {kind_key!r}. This project's kinds: "
                f"{_keys(schema.kinds)}."
            )
        if (
            kind is not None
            and isinstance(stage, str)
            and (changed("stage") or changed("kind"))
            and schema.stage_index(stage) is not None
        ):
            index = schema.stage_index(stage)
            first = schema.stage_index(kind.first_stage)
            last = schema.stage_index(kind.last_stage)
            if (first is not None and index < first) or (
                last is not None and index > last
            ):
                raise WorkRuleError(
                    f"A {kind.label} uses stages "
                    f"{schema.stage_label(kind.first_stage or schema.stages[0].key)}"
                    f" to {schema.stage_label(kind.last_stage or schema.stages[-1].key)};"
                    f" {schema.stage_label(stage)} is outside that range."
                )

        outcome_key = state.get("outcome")
        outcome = schema.outcome(outcome_key if isinstance(outcome_key, str) else None)
        if isinstance(outcome_key, str) and outcome is None and changed("outcome"):
            raise WorkRuleError(
                f"Unknown Work outcome {outcome_key!r}. This project's outcomes: "
                f"{_keys(schema.outcomes)}."
            )
        was_closed_by_outcome = before is not None and schema.closes(before.outcome)
        if outcome is not None and outcome.final and changed("outcome"):
            reason = state.get("outcome_reason")
            if not (isinstance(reason, str) and reason.strip()):
                raise WorkRuleError(
                    f"The {outcome.label} outcome closes the item and needs a reason."
                )
            state["status"] = "done"
        elif (
            was_closed_by_outcome
            and not changed("outcome")
            and state.get("status") != "done"
        ):
            # Moving a closed item off done reopens it and clears its outcome.
            state["outcome"] = None
            state["outcome_reason"] = None
        elif was_closed_by_outcome and changed("outcome"):
            # A cleared or non-final outcome reopens a closed item.
            if state.get("status") == "done":
                state["status"] = "in_progress"
        if state.get("outcome") is None:
            state["outcome_reason"] = None

        parent_id = state.get("parent_item_id")
        is_open = state.get("status") != "done"
        reopening = before is not None and before.status == "done" and is_open
        if isinstance(parent_id, str) and (
            changed("parent_item_id") or changed("kind") or reopening
        ):
            if before is not None and parent_id == before.id:
                raise WorkRuleError("A Work item cannot be its own parent.")
            try:
                parent = await self.get(engagement_id, parent_id)
            except NotFoundError as exc:
                raise WorkRuleError(
                    "The parent item is not a Work item of this project."
                ) from exc
            if (
                kind is not None
                and kind.parent_kind is not None
                and parent.kind != kind.parent_kind
            ):
                parent_kind = schema.kind(kind.parent_kind)
                raise WorkRuleError(
                    f"A {kind.label}'s parent must be a "
                    f"{parent_kind.label if parent_kind else kind.parent_kind}."
                )
            ancestor: WorkItem | None = parent
            for _ in range(64):
                if ancestor is None or ancestor.parent_item_id is None:
                    break
                if before is not None and ancestor.parent_item_id == before.id:
                    raise WorkRuleError(
                        "That parent would put this item inside itself."
                    )
                try:
                    ancestor = await self.get(engagement_id, ancestor.parent_item_id)
                except NotFoundError:
                    # diagnostic-expected: a deleted ancestor ends the chain.
                    break
            if is_open and parent.status == "done":
                raise WorkRuleError(
                    f"The parent item {parent.title!r} is closed. Reopen it first."
                )
        closing = state.get("status") == "done" and (
            before is None or before.status != "done"
        )
        if closing and before is not None:
            children = await self._open_children(engagement_id, before.id)
            if children:
                names = ", ".join(repr(child.title) for child in children[:5])
                more = " and more" if len(children) > 5 else ""
                raise ConflictError(
                    "A parent stays open while any child is open. Close or move "
                    f"these first: {names}{more}."
                )
        return state

    @staticmethod
    def _history_summary(
        schema: WorkSchema, before: WorkItem, state: dict[str, object]
    ) -> str | None:
        """A plain line for a stage or outcome change, or None."""

        parts: builtins.list[str] = []
        if state.get("stage") != before.stage:
            parts.append(
                f"Stage: {schema.stage_label(before.stage)} → "
                f"{schema.stage_label(state.get('stage'))}."  # type: ignore[arg-type]
            )
        if state.get("outcome") != before.outcome:
            if state.get("outcome") is None:
                parts.append(f"Reopened (was {schema.outcome_label(before.outcome)}).")
            else:
                reason = str(state.get("outcome_reason") or "no reason given").strip()
                parts.append(
                    f"Outcome: {schema.outcome_label(state.get('outcome'))}"  # type: ignore[arg-type]
                    f" — {reason}{'' if reason.endswith(('.', '!', '?')) else '.'}"
                )
        return " ".join(parts) if parts else None

    async def set_stages(
        self,
        engagement_id: str,
        stages: builtins.list[WorkStage],
        *,
        kinds: builtins.list[WorkKind] | None = None,
        outcomes: builtins.list[WorkOutcome] | None = None,
        expected_revision: int | None = None,
    ) -> Engagement:
        """Save a project's Work schema; item keys are left unchanged.

        Omitted ``kinds`` or ``outcomes`` keep the project's saved lists. An
        empty stage list clears the whole schema, so the project inherits
        again.
        """

        for _ in range(1 if expected_revision is not None else 3):
            project = await self.store.get(Engagement, engagement_id)
            if expected_revision is not None and project.revision != expected_revision:
                raise ConflictError(
                    "project Work stages changed; read its current revision"
                )
            next_kinds = (
                [] if not stages else project.work_kinds if kinds is None else kinds
            )
            next_outcomes = (
                []
                if not stages
                else project.work_outcomes
                if outcomes is None
                else outcomes
            )
            validate_work_schema(stages, next_kinds, next_outcomes)
            if (
                project.work_stages == stages
                and project.work_kinds == next_kinds
                and project.work_outcomes == next_outcomes
            ):
                return project
            try:
                updated = await self.store.update(
                    Engagement,
                    engagement_id,
                    {
                        "work_stages": [
                            stage.model_dump(mode="json") for stage in stages
                        ],
                        "work_kinds": [
                            kind.model_dump(mode="json") for kind in next_kinds
                        ],
                        "work_outcomes": [
                            item.model_dump(mode="json") for item in next_outcomes
                        ],
                    },
                    expected_revision=project.revision,
                )
                self.changes.publish("projects")
                return updated
            except ConflictError:
                if expected_revision is not None:
                    raise
                # diagnostic-expected: concurrent settings edits are retried.
                continue
        raise ConflictError("project Work stages changed concurrently; retry")

    async def _inheriting_tree(self, project: Engagement) -> builtins.list[str]:
        """The project and every descendant that uses its Work schema.

        A descendant with stages of its own starts a separate schema, so it and
        its subtree are left out. Archived projects are left out too.
        """

        ids = [project.id]
        frontier = [project.id]
        seen = {project.id}
        while frontier:
            children = await self.store.find_entities(
                Engagement, {"parent_engagement_id": frontier}
            )
            frontier = []
            for child in children:
                if (
                    child.id in seen
                    or child.work_stages
                    or child.status == EngagementStatus.ARCHIVED
                ):
                    continue
                seen.add(child.id)
                ids.append(child.id)
                frontier.append(child.id)
        return ids

    async def stage_rollup(self, engagement_id: str) -> WorkStageRollup:
        """The project's stage: the most advanced stage of any open item."""

        project = await self.store.get(Engagement, engagement_id)
        schema = await self.effective_schema(project)
        ids = await self._inheriting_tree(project)
        totals: dict[tuple[str | None, str | None], list[int]] = {}
        open_items = closed_items = 0
        best: int | None = None
        for stage, kind, is_open, count in await self.store.work_stage_counts(ids):
            entry = totals.setdefault((stage, kind), [0, 0])
            entry[0 if is_open else 1] += count
            if is_open:
                open_items += count
                index = schema.stage_index(stage)
                if index is not None and (best is None or index > best):
                    best = index
            else:
                closed_items += count
        stage_key = schema.stages[best].key if best is not None else None
        leads = (
            await self.store.open_work_items_at_stage(ids, stage_key, limit=3)
            if stage_key is not None
            else []
        )
        return WorkStageRollup(
            engagement_id=engagement_id,
            schema_owner_id=schema.owner_id,
            stage=stage_key,
            leads=[
                WorkStageLead(
                    id=item.id,
                    engagement_id=item.engagement_id,
                    title=item.title,
                    kind=item.kind,
                )
                for item in leads
            ],
            counts=[
                WorkStageCount(stage=stage, kind=kind, open=values[0], closed=values[1])
                for (stage, kind), values in sorted(
                    totals.items(),
                    key=lambda entry: (
                        schema.stage_index(entry[0][0])
                        if schema.stage_index(entry[0][0]) is not None
                        else len(schema.stages),
                        entry[0][0] or "",
                        entry[0][1] or "",
                    ),
                )
            ],
            open_items=open_items,
            closed_items=closed_items,
            finished=open_items == 0 and closed_items > 0,
        )

    async def save_butler_stage_summaries(
        self, engagement_id: str, data: ButlerStageSummariesWrite
    ) -> Engagement:
        project = await self.store.get(Engagement, engagement_id)
        if data.expected_revision != project.revision:
            raise ConflictError(
                "Project changed; read Work stages before updating summaries"
            )
        stages, _ = await self.effective_stages(project)
        keys = {stage.key for stage in stages}
        invalid = data.summaries.keys() - keys
        if invalid:
            raise ValueError(f"Unknown Work stage keys: {', '.join(sorted(invalid))}")
        saved = {
            **{
                key: note
                for key, note in project.butler_stage_summaries.items()
                if key in keys
            },
            **data.summaries,
        }
        if saved == project.butler_stage_summaries:
            return project
        updated = await self.store.update(
            Engagement,
            engagement_id,
            {"butler_stage_summaries": saved},
            expected_revision=project.revision,
        )
        self.changes.publish("projects")
        return updated

    async def import_item(
        self,
        engagement_id: str,
        *,
        source: str,
        project_external_id: str,
        entry: WorkImportItem,
    ) -> WorkImportItemResult:
        """Create or resync one source item: its stage follows the source."""

        identity = json.dumps(
            [project_external_id, entry.external_id], separators=(",", ":")
        )
        request_id = sha256(identity.encode("utf-8")).hexdigest()
        actor_id = f"import:{source}"
        parent_item_id = (
            self.import_item_id(
                engagement_id, project_external_id, actor_id, entry.parent_external_id
            )
            if entry.parent_external_id is not None
            else None
        )
        owned = {
            key: value
            for key, value in {
                "stage": entry.stage,
                "kind": entry.kind,
                "parent_item_id": parent_item_id,
                "outcome": entry.outcome,
                "outcome_reason": entry.outcome_reason,
            }.items()
            if ("parent_external_id" if key == "parent_item_id" else key)
            in entry.model_fields_set
        }
        item, created = await self.create_with_outcome(
            engagement_id,
            WorkCreate(
                title=entry.title,
                description=entry.description,
                status=entry.status,
                priority=entry.priority,
                source_kind="import",
                source_id=entry.external_id,
                request_id=request_id,
                **owned,
            ),
            actor_id=actor_id,
            notify=False,
        )
        drift = {
            key: value for key, value in owned.items() if getattr(item, key) != value
        }
        if not created and drift:
            # The source owns these fields: a reimport moves them, through the
            # same rules and history as any other edit.
            item = await self.patch(
                engagement_id,
                item.id,
                WorkPatch(**drift),
                actor_kind="import",
                actor_id=actor_id,
            )
        update_id = None
        if entry.update is not None:
            update_request = (
                sha256(
                    json.dumps(
                        [
                            project_external_id,
                            entry.external_id,
                            entry.update.update_id,
                        ],
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()
                if entry.update.update_id is not None
                else request_id
            )
            update = await self.check_in(
                engagement_id,
                item.id,
                WorkCheckIn(
                    summary=entry.update.summary,
                    next_step=entry.update.next_step,
                    blocker=entry.update.blocker,
                    status=entry.update.status,
                    request_id=update_request,
                ),
                actor_kind="import",
                actor_id=actor_id,
                notify=False,
            )
            update_id = update.id
        return WorkImportItemResult(
            external_id=entry.external_id, item_id=item.id, update_id=update_id
        )

    @staticmethod
    def import_item_id(
        engagement_id: str, project_external_id: str, actor_id: str, external_id: str
    ) -> str:
        """The item ID an import gives one source item (see ``import_item``)."""

        identity = json.dumps([project_external_id, external_id], separators=(",", ":"))
        request_id = sha256(identity.encode("utf-8")).hexdigest()
        return str(
            uuid5(NAMESPACE_URL, f"nebula:work:{engagement_id}:{actor_id}:{request_id}")
        )

    async def import_batch(self, batch: WorkImportBatch) -> WorkImportResult:
        """Create source-identified projects and Work without overwriting later edits."""

        results: list[WorkImportProjectResult] = []
        for project in batch.projects:
            if project.engagement_id is not None:
                engagement = await self.store.get(Engagement, project.engagement_id)
            else:
                identity = json.dumps(
                    [batch.source, project.external_id], separators=(",", ":")
                )
                project_id = str(
                    uuid5(NAMESPACE_URL, f"nebula:work-import-project:{identity}")
                )
                try:
                    engagement = await self.store.get(Engagement, project_id)
                except NotFoundError:
                    # diagnostic-expected: this source project has not been imported yet.
                    candidate = Engagement(
                        id=project_id,
                        name=project.name,
                        description=project.description,
                        status=project.status,
                        parent_engagement_id=project.parent_engagement_id,
                        workspace_path=project.workspace_path,
                        metadata={
                            "work_import": {
                                "source": batch.source,
                                "external_id": project.external_id,
                            }
                        },
                    )
                    if project.parent_engagement_id is not None:
                        (await self.store.get(Engagement, project.parent_engagement_id))
                    try:
                        engagement = await create_engagement_with_default_scope(
                            self.store, candidate
                        )
                    except ConflictError:
                        # diagnostic-expected: another importer created this source project.
                        engagement = await self.store.get(Engagement, project_id)
                if engagement.metadata.get("work_import") != {
                    "source": batch.source,
                    "external_id": project.external_id,
                }:
                    raise ConflictError(
                        "import project ID belongs to a different source"
                    )
            item_results = [
                await self.import_item(
                    engagement.id,
                    source=batch.source,
                    project_external_id=project.external_id,
                    entry=entry,
                )
                for entry in project.items
            ]
            results.append(
                WorkImportProjectResult(
                    external_id=project.external_id,
                    engagement_id=engagement.id,
                    items=item_results,
                )
            )
        self.changes.publish("projects")
        return WorkImportResult(projects=results)

    async def update_projects(
        self, batch: WorkProjectBatchUpdate
    ) -> WorkProjectBatchResult:
        """Link existing projects in bounded, atomic batches."""

        parent_id = batch.parent_engagement_id
        if parent_id is not None:
            (await self.store.get(Engagement, parent_id))
        projects = [
            (await self.store.get(Engagement, project_id))
            for project_id in batch.project_ids
        ]
        if parent_id is not None:
            for project in projects:
                if project.id == parent_id:
                    raise ConflictError("a project cannot be its own parent")
                ancestor_id: str | None = parent_id
                seen: set[str] = set()
                while ancestor_id is not None:
                    if ancestor_id == project.id or ancestor_id in seen:
                        raise ConflictError("project hierarchy would contain a cycle")
                    seen.add(ancestor_id)
                    ancestor_id = (
                        await self.store.get(Engagement, ancestor_id)
                    ).parent_engagement_id
        updated = 0
        async with self.store.transaction() as transaction:
            for project in projects:
                changes: dict[str, str | bool] = {}
                if parent_id is not None and project.parent_engagement_id != parent_id:
                    changes["parent_engagement_id"] = parent_id
                if (
                    batch.work_enabled is not None
                    and project.work_enabled != batch.work_enabled
                ):
                    changes["work_enabled"] = batch.work_enabled
                if changes:
                    (
                        await transaction.update(
                            Engagement,
                            project.id,
                            changes,
                            expected_revision=project.revision,
                        )
                    )
                    updated += 1
        if updated:
            self.changes.publish("projects")
        return WorkProjectBatchResult(updated=updated)


WORK_AVAILABLE_INSTRUCTIONS = (
    "Project Work is available. Use work_list to find tasks, work_create to create "
    "a task, and work_check_in to post an update when appropriate. Start work_list "
    "without offset; repeat it with the returned next_offset until next_offset is "
    "null. For a linked child project, repeat project_name on each page. Use "
    "work_get with an item_id for the full description; repeat it with each "
    "next_description_offset until null."
)
WORK_ROSTER_INSTRUCTIONS = (
    "Use work_agents to see which conversations are working or waiting in this "
    "project and their linked open Work items. An unlinked conversation has no "
    "recorded task; a link is an assignment, not proof of its exact current focus."
)


class WorkRosterBroker:
    def __init__(self, service: WorkService) -> None:
        self.service = service

    async def execute(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
        *,
        approval: object | None = None,
    ) -> ToolExecutionResult:
        del approval
        if invocation.tool_name != "work_agents":
            raise ValueError("unknown Work roster tool")
        if invocation.engagement_id != scope.engagement_id:
            raise ToolNotPermitted(
                "Work roster is limited to this project", rule="work.roster.project"
            )
        if invocation.chat_session_id is not None:
            session = await self.service.store.get(
                ChatSession, invocation.chat_session_id
            )
            if session.engagement_id != invocation.engagement_id:
                raise ToolNotPermitted(
                    "Work roster is limited to this project", rule="work.roster.project"
                )
        return ToolExecutionResult(
            output={
                "agents": [
                    agent.model_dump(mode="json")
                    for agent in (
                        await self.service.agent_roster(invocation.engagement_id)
                    )
                ]
            }
        )


def work_roster_components(
    service: WorkService,
    engagement_id: str,
    workspace: Path,
    scope: ScopePolicy | None = None,
) -> RuntimeToolComponents:
    return RuntimeToolComponents(
        broker=WorkRosterBroker(service),
        scope=require_project_scope(scope, "Work roster"),
        workspace=workspace,
        specs={
            "work_agents": ToolSpec(
                name="work_agents",
                description=(
                    "List this project's live working and waiting agents, with their "
                    "linked open Work item when recorded. Blocked, idle and finished "
                    "conversations are omitted, so absence here does not mean a chat "
                    "does not exist. Available even when Work posting and peer "
                    "messaging are off."
                ),
                input_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                output_schema={"type": "object", "additionalProperties": True},
                risk_class=RiskClass.LOCAL_READ,
                idempotency=IdempotencyBehavior.SAFE,
                budget_class="artifact_query",
                uses_execution_capacity=False,
            )
        },
        runtime_digest="work-roster-v1",
    )


WORK_SCHEMA_RULES = (
    "Stages, kinds and outcomes come from this project's Work schema "
    "(work_list returns it). An item's stage is the stage it reached; an "
    "outcome ends or pauses it without moving it. A final outcome closes the "
    "item and needs outcome_reason. A parent stays open while any child is open."
)
WORK_SCHEMA_SHORTENED = (
    "This project's schema is too long for one result: long criteria and "
    "descriptions are cut (…) or left out here. Ask the operator for the full "
    "text when a stage decision depends on it."
)
# Item fields an agent may set on create (also used by Butler and the gateway).
WORK_ITEM_SCHEMA_PROPERTIES: dict[str, dict[str, object]] = {
    "kind": {
        "type": "string",
        "pattern": WORK_STAGE_KEY_PATTERN,
        "description": "A kind key from the project's Work schema.",
    },
    "parent_item_id": {
        "type": "string",
        "minLength": 1,
        "maxLength": 200,
        "description": "The Work item this one belongs under, such as the track a candidate came from.",
    },
}
# Outcome fields for create and check-in.
WORK_OUTCOME_PROPERTIES: dict[str, dict[str, object]] = {
    "outcome": {
        "type": "string",
        "pattern": WORK_STAGE_KEY_PATTERN,
        "description": "An outcome key from the project's Work schema. A final outcome closes the item at its current stage.",
    },
    "outcome_reason": {
        "type": "string",
        "maxLength": MAX_WORK_OUTCOME_REASON_LENGTH,
        "description": "Why; required for a final outcome. Cite the evidence.",
    },
}
WORK_REOPEN_PROPERTY: dict[str, dict[str, object]] = {
    "reopen": {
        "type": "boolean",
        "description": "Clear the item's recorded outcome and reopen it at its stage.",
    }
}


class WorkBroker:
    def __init__(self, service: WorkService) -> None:
        self.service = service

    async def execute(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
        *,
        approval: object | None = None,
    ) -> ToolExecutionResult:
        del scope, approval
        if not (await self.service.enabled(invocation.engagement_id)):
            raise ValueError("Work is off for this project")
        actor_id = invocation.chat_session_id or invocation.run_id
        if invocation.tool_name == "work_list":
            list_request = WorkListRequest.model_validate(invocation.arguments)
            target_id = await self.service.agent_project(
                invocation.engagement_id,
                list_request.project_name,
            )
            schema = await self.service.effective_schema(
                await self.service.store.get(Engagement, target_id)
            )
            return ToolExecutionResult(
                output=(
                    await self.service.agent_list_page(
                        target_id,
                        offset=list_request.offset,
                        limit=list_request.limit,
                        schema=schema,
                    )
                )
            )
        if invocation.tool_name == "work_get":
            get_request = WorkGetRequest.model_validate(invocation.arguments)
            target_id = await self.service.agent_item_project(
                invocation.engagement_id, get_request.item_id
            )
            return ToolExecutionResult(
                output=(
                    await self.service.agent_get_item(
                        target_id,
                        get_request.item_id,
                        description_offset=get_request.description_offset,
                    )
                )
            )
        if invocation.tool_name == "work_create":
            target_id = await self.service.agent_project(
                invocation.engagement_id,
                invocation.arguments.get("project_name"),
            )
            data = WorkCreate.model_validate(
                {k: v for k, v in invocation.arguments.items() if k != "project_name"}
            )
            refuse_agent_needs_you(data.title)
            item, created = await self.service.create_with_outcome(
                target_id,
                data,
                actor_id=actor_id,
                source_session_id=(
                    invocation.chat_session_id
                    if target_id == invocation.engagement_id
                    else None
                ),
            )
            return ToolExecutionResult(
                output={
                    "item": item.model_dump(mode="json"),
                    **({"existing": True} if data.dedupe_key and not created else {}),
                }
            )
        if invocation.tool_name == "work_check_in":
            item_id = str(invocation.arguments["item_id"])
            target_id = await self.service.agent_item_project(
                invocation.engagement_id, item_id
            )
            check_in_data = WorkCheckIn.model_validate(
                {
                    key: value
                    for key, value in invocation.arguments.items()
                    if key != "item_id"
                }
            )
            update, guard = await self.service.check_in_guarded(
                target_id,
                item_id,
                check_in_data,
                actor_kind="agent",
                actor_id=actor_id,
                source_session_id=invocation.chat_session_id,
                source_turn_id=invocation.chat_turn_id,
                source_run_id=None if invocation.chat_session_id else invocation.run_id,
                allow_parent_source_session=True,
            )
            output: dict[str, object] = {"update": update.model_dump(mode="json")}
            if guard is not None:
                output["fabrication_guard"] = guard.as_dict()
            return ToolExecutionResult(output=output)
        raise ValueError("unknown Work tool")


def work_components(
    service: WorkService,
    engagement_id: str,
    workspace: Path,
    scope: ScopePolicy | None = None,
) -> RuntimeToolComponents:
    fields = {
        "work_list": (
            "List Work summaries. Start without offset, then call again with each returned next_offset until it is null; repeat project_name for a linked child. Use work_get for a full description.",
            {
                "project_name": {
                    "type": "string",
                    "maxLength": 300,
                    "description": "A linked child project; omit it for this project.",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Use the previous result's next_offset; omit for the first page.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 20,
                    "description": "Maximum items requested; Core may return fewer to fit the byte bound.",
                },
            },
            [],
        ),
        "work_get": (
            "Read one Work item. Start with item_id only, then repeat with each returned next_description_offset as description_offset until it is null. Concatenate description chunks in order.",
            {
                "item_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "description_offset": {
                    "type": "integer",
                    "minimum": 0,
                    "default": 0,
                    "description": "Use the previous result's next_description_offset; omit for the first chunk.",
                },
            },
            ["item_id"],
        ),
        "work_create": (
            "Create a Work item. Give request_id for retry safety.",
            {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "description": {"type": "string", "maxLength": 20000},
                "status": {
                    "type": "string",
                    "enum": [
                        "backlog",
                        "ready",
                        "in_progress",
                        "blocked",
                        "review",
                        "done",
                    ],
                },
                "priority": {
                    "type": "string",
                    "enum": ["low", "normal", "high", "urgent"],
                },
                "request_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "dedupe_key": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 200,
                    "description": WORK_DEDUPE_KEY_DESCRIPTION,
                },
                "project_name": {"type": "string", "minLength": 1, "maxLength": 300},
                "stage": {
                    "type": "string",
                    "pattern": WORK_STAGE_KEY_PATTERN,
                    "description": "A stage key from work_list's stages, when the project defines stages.",
                },
                **WORK_ITEM_SCHEMA_PROPERTIES,
                **WORK_OUTCOME_PROPERTIES,
            },
            ["title"],
        ),
        "work_check_in": (
            "Post progress to this project's item or a linked child project's item. Send stage and outcome by key from work_list's schema. A blocker saves the item as blocked, whatever status you pass; leave blocker out unless the work cannot continue. Give request_id for retry safety.",
            {
                "item_id": {"type": "string", "minLength": 1, "maxLength": 200},
                "summary": {"type": "string", "minLength": 1, "maxLength": 4000},
                "next_step": {"type": "string", "maxLength": 2000},
                "blocker": {
                    "type": "string",
                    "maxLength": 2000,
                    "description": "Only when the work cannot continue; any blocker saves the item as blocked whatever status is given.",
                },
                "status": {
                    "type": "string",
                    "enum": [
                        "backlog",
                        "ready",
                        "in_progress",
                        "blocked",
                        "review",
                        "done",
                    ],
                },
                "stage": {
                    "type": "string",
                    "pattern": WORK_STAGE_KEY_PATTERN,
                    "description": "Move the item to this stage key from work_list's stages, when the project defines stages.",
                },
                **WORK_OUTCOME_PROPERTIES,
                **WORK_REOPEN_PROPERTY,
                "request_id": {"type": "string", "minLength": 1, "maxLength": 200},
            },
            ["item_id", "summary"],
        ),
    }
    specs = {
        name: ToolSpec(
            name=name,
            description=description,
            input_schema={
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
            output_schema={"type": "object", "additionalProperties": True},
            risk_class=RiskClass.LOCAL_READ,
            idempotency=IdempotencyBehavior.SAFE
            if name in {"work_list", "work_get"}
            else IdempotencyBehavior.KEY_REQUIRED,
            budget_class="artifact_query",
            uses_execution_capacity=False,
        )
        for name, (description, properties, required) in fields.items()
    }
    return RuntimeToolComponents(
        broker=WorkBroker(service),
        scope=require_project_scope(scope, "Work"),
        workspace=workspace,
        specs=specs,
        runtime_digest="work-v4",
    )
