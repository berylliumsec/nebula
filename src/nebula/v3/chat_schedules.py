"""Recurring provider-chat occurrences using Core's existing scheduler contract."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal, NamedTuple, cast
from uuid import uuid4

from pydantic import BaseModel, Field

from .runtime_holds import routable
from .chat_snapshot_parts import resolve_request_snapshot
from .chat_subagents import subagent_limit
from .environments import enabled_snapshot_ssh_ids
from .providers import (
    REASONING_EFFORTS,
    SUBAGENT_EFFORTS,
    ReasoningEffort,
    SubagentEffort,
)
from .domain import (
    ChatSchedule,
    ChatSession,
    ChatTurn,
    McpServerProfile,
    ProviderProfile,
    utc_now,
)
from .storage import ConflictError, NebulaStore, NotFoundError, revise_latest

ARCHIVED_SKIP_REASON = "Conversation is archived; unarchive it to resume the schedule."


class ScheduledTurnSettings(NamedTuple):
    """The settings a turn Core starts on its own sends, mirroring a manual send."""

    tools_enabled: bool
    mcp_server_ids: list[str]
    excluded_mcp_server_ids: list[str]
    mcp_context_mode: Literal["on_demand", "always_loaded"]
    ssh_environment_ids: list[str] | None
    hook_ids: list[str]
    reasoning_effort: ReasoningEffort | None
    allow_subagents: bool
    allow_agent_messaging: bool
    max_active_subagents: int | None
    subagent_reasoning_effort: SubagentEffort | None
    allow_cloud_tool_results: bool
    # The newest turn's knowledge choice. A turn that turns knowledge off in
    # a harness conversation that had it on changes the native tool list,
    # which replaces the conversation's vendor session.
    include_knowledge: bool = False
    allow_cloud_knowledge: bool = False


class ScheduleCreate(BaseModel):
    interval_seconds: int = Field(ge=3_600, le=30 * 24 * 3_600)


class ScheduleWrite(BaseModel):
    expected_revision: int = Field(ge=1)
    enabled: bool | None = None


class ChatScheduleService:
    def __init__(self, store: NebulaStore) -> None:
        self.store = store

    async def get(self, session_id: str) -> ChatSchedule:
        (await self.store.get(ChatSession, session_id))
        matches = await self.store.list_session_entities(ChatSchedule, session_id)
        if not matches:
            raise NotFoundError(f"chat schedule not found for session: {session_id}")
        return matches[0]

    async def create(self, session_id: str, body: ScheduleCreate) -> ChatSchedule:
        session = await self.store.get(ChatSession, session_id)
        if session.backend.value != "provider" or not session.provider_profile_id:
            raise ConflictError("schedules require a provider conversation")
        try:
            (await self.get(session_id))
        except (
            NotFoundError
        ):  # diagnostic-expected: absence is the precondition for creating a schedule
            pass
        else:
            raise ConflictError("conversation already has a schedule")
        return await self.store.create(
            ChatSchedule(
                id=str(uuid4()),
                engagement_id=session.engagement_id,
                session_id=session.id,
                provider_profile_id=session.provider_profile_id,
                model=session.model,
                interval_seconds=body.interval_seconds,
                next_run_at=utc_now() + timedelta(seconds=body.interval_seconds),
            )
        )

    async def write(self, session_id: str, body: ScheduleWrite) -> ChatSchedule:
        schedule = await self.get(session_id)
        if schedule.revision != body.expected_revision:
            raise ConflictError(
                "schedule changed on another device; reload before retrying"
            )
        changes: dict = {}
        if body.enabled is not None:
            changes["enabled"] = body.enabled
            # An operator's explicit choice replaces any archive-driven pause.
            changes["paused_by"] = None
            if body.enabled:
                changes["skip_reason"] = None
                changes["next_run_at"] = utc_now() + timedelta(
                    seconds=schedule.interval_seconds
                )
        updated = await self.store.update(
            ChatSchedule, schedule.id, changes, expected_revision=schedule.revision
        )
        if body.enabled:
            # Enabling a schedule is a write to the conversation: like sending
            # or queueing a message, it returns an archived chat to the list so
            # the occurrences it produces are visible.
            from .chat import unarchive_chat_session

            (await unarchive_chat_session(self.store, session_id))
        return updated

    async def pause_for_archive(self, session_id: str) -> None:
        """Park an enabled schedule while its conversation is archived."""

        try:
            schedule = await self.get(session_id)
        except (
            NotFoundError
        ):  # diagnostic-expected: most conversations have no schedule to pause
            return
        if not schedule.enabled:
            return
        (
            await self.store.update(
                ChatSchedule,
                schedule.id,
                {
                    "enabled": False,
                    "paused_by": "archive",
                    "skip_reason": ARCHIVED_SKIP_REASON,
                },
                expected_revision=schedule.revision,
            )
        )

    async def resume_after_unarchive(self, session_id: str) -> None:
        """Resume a schedule that archiving paused; leave an operator's pause alone."""

        try:
            schedule = await self.get(session_id)
        except (
            NotFoundError
        ):  # diagnostic-expected: most conversations have no schedule to resume
            return
        if schedule.enabled or schedule.paused_by != "archive":
            return
        (
            await self.store.update(
                ChatSchedule,
                schedule.id,
                {
                    "enabled": True,
                    "paused_by": None,
                    "skip_reason": None,
                    "next_run_at": utc_now()
                    + timedelta(seconds=schedule.interval_seconds),
                },
                expected_revision=schedule.revision,
            )
        )

    async def turn_settings(self, session_id: str) -> ScheduledTurnSettings:
        """Settings for a turn Core starts: what the operator last chose.

        Goal dispatch, goal continuation and scheduled occurrences have no
        composer to read. The conversation holds the operator's current MCP
        servers, hooks, reasoning effort and subagents, saved as they change
        and by every send. A turn writes its settings back there, so copying
        an older turn would undo a later choice. The newest turn's snapshot
        supplies the tools toggle and SSH hosts, which only a send records,
        and any setting an older conversation never saved; before any turn,
        the conversation's saved tools toggle applies. Servers and hosts
        removed or disabled since are dropped rather than failing every turn.
        """

        session = await self.store.get(ChatSession, session_id)
        saved = session.metadata
        # Read newest first and stop at the first turn with a snapshot: a long
        # goal conversation decoded whole blocked the worker past its lease.
        latest: ChatTurn | None = None
        before: ChatTurn | None = None
        while latest is None:
            page = await self.store.list_session_entities(
                ChatTurn, session_id, newest_first=True, limit=20, before=before
            )
            latest = next((item for item in page if item.request_snapshot), None)
            if len(page) < 20:
                break
            before = page[-1]
        snapshot = (
            (
                await resolve_request_snapshot(
                    self.store, latest.request_snapshot, session_id=latest.session_id
                )
            )
            if latest is not None
            else {}
        )
        if latest is None:
            tools_enabled = bool(saved.get("tools_enabled", False))
        else:
            tools_enabled = bool(snapshot.get("include_oci_tools", False))

        def chosen(key: str) -> Any:
            return saved[key] if key in saved else snapshot.get(key)

        mcp_server_ids: list[str] = []
        for server_id in chosen("mcp_server_ids") or []:
            if not isinstance(server_id, str):
                continue
            try:
                server = await self.store.get(McpServerProfile, server_id)
            except NotFoundError:  # diagnostic-expected: the server was removed since it was chosen; the turn runs without it
                continue
            if server.enabled:
                mcp_server_ids.append(server_id)
        hosts = snapshot.get("ssh_environment_snapshot")
        ssh_environment_ids = (
            (await enabled_snapshot_ssh_ids(self.store, hosts))
            if isinstance(hosts, list)
            else None
        )
        effort = saved.get("reasoning_effort")
        return ScheduledTurnSettings(
            tools_enabled=tools_enabled,
            mcp_server_ids=mcp_server_ids,
            excluded_mcp_server_ids=list(chosen("excluded_mcp_server_ids") or []),
            mcp_context_mode=(
                "always_loaded"
                if chosen("mcp_context_mode") == "always_loaded"
                else "on_demand"
            ),
            ssh_environment_ids=ssh_environment_ids,
            hook_ids=[
                item for item in saved.get("hook_ids") or [] if isinstance(item, str)
            ],
            reasoning_effort=(
                cast(ReasoningEffort, effort) if effort in REASONING_EFFORTS else None
            ),
            allow_subagents=bool(chosen("allow_subagents")),
            allow_agent_messaging=bool(chosen("allow_agent_messaging")),
            max_active_subagents=subagent_limit(chosen("max_active_subagents")),
            subagent_reasoning_effort=(
                cast(SubagentEffort, chosen("subagent_reasoning_effort"))
                if chosen("subagent_reasoning_effort") in SUBAGENT_EFFORTS
                else None
            ),
            # The operator already confirmed tool-result transfer for the turn
            # this occurrence continues, as subagent goal continuation does.
            allow_cloud_tool_results=tools_enabled,
            include_knowledge=snapshot.get("knowledge_enabled") is True,
            allow_cloud_knowledge=snapshot.get("cloud_knowledge_confirmed") is True,
        )

    async def started(self) -> list[ChatSchedule]:
        """Schedules whose latest occurrence has no recorded outcome yet."""

        return [
            item
            async for item in self.store.iter_readable_entities(ChatSchedule)
            if item.last_status == "started" and item.last_turn_id
        ]

    async def due(self) -> list[ChatSchedule]:
        # Read every scheduler tick: an unreadable schedule is skipped and
        # recorded instead of stopping every other schedule from firing.
        now = utc_now()
        return [
            item
            async for item in self.store.iter_readable_entities(ChatSchedule)
            if item.enabled and item.next_run_at <= now
        ]

    async def skip(self, schedule: ChatSchedule, reason: str) -> ChatSchedule:
        def plan(latest: ChatSchedule) -> dict[str, Any]:
            return {
                "skip_reason": reason,
                "last_status": "skipped",
                "last_run_at": utc_now(),
                "next_run_at": utc_now() + timedelta(seconds=latest.interval_seconds),
            }

        return await revise_latest(self.store, ChatSchedule, schedule.id, plan)

    async def record_run(
        self, schedule: ChatSchedule, *, turn_id: str, status: str
    ) -> ChatSchedule:
        """Record the occurrence that just started on the schedule's newest revision.

        The turn has already started. The previous occurrence's outcome, or
        an operator edit, can save the schedule after the tick read it, and
        the start must still be recorded: otherwise the schedule stays due
        and the new turn's outcome is never attached. Only this bookkeeping
        is planned again; the turn is never started twice.
        """

        def plan(latest: ChatSchedule) -> dict[str, Any]:
            return {
                "last_turn_id": turn_id,
                "last_status": status,
                "last_run_at": utc_now(),
                "skip_reason": None,
                "next_run_at": utc_now() + timedelta(seconds=latest.interval_seconds),
            }

        return await revise_latest(self.store, ChatSchedule, schedule.id, plan)

    async def record_outcome(
        self, schedule_id: str, *, turn_id: str, status: str
    ) -> ChatSchedule | None:
        """Record how the occurrence ``record_run`` started has settled.

        A later occurrence or a removed schedule owns the row by then, so the
        outcome of an older turn is not written over it.
        """

        def plan(latest: ChatSchedule) -> dict[str, Any] | None:
            if latest.last_turn_id != turn_id or latest.last_status == status:
                return None
            changes: dict[str, Any] = {"last_status": status}
            if status == "failed":
                changes["skip_reason"] = (
                    "Scheduled occurrence failed; it was not retried overlapping."
                )
            return changes

        try:
            # An operator edit can save the schedule at the same moment.
            schedule = await revise_latest(self.store, ChatSchedule, schedule_id, plan)
        except (
            NotFoundError
        ):  # diagnostic-expected: the schedule was removed while its occurrence ran
            return None
        return schedule if schedule.last_turn_id == turn_id else None

    async def reconcile(self, schedule: ChatSchedule) -> ChatSchedule | None:
        """Retire a schedule whose conversation is gone; pause one whose provider is.

        Older releases left schedule rows behind when their conversation was
        deleted, and a provider profile can be removed after a schedule was
        created. Neither may raise out of the scheduler tick, which would stop
        every other schedule from firing.
        """

        try:
            session = await self.store.get(ChatSession, schedule.session_id)
        except NotFoundError:  # diagnostic-expected: the conversation was deleted; its schedule has nothing to run
            (await self.store.delete(ChatSchedule, schedule.id))
            return None
        if (
            session.backend.value == "provider"
            and session.provider_profile_id
            and (
                session.provider_profile_id != schedule.provider_profile_id
                or session.model != schedule.model
            )
        ):
            # The schedule follows the conversation: an operator who picks
            # another model or provider in the chat expects occurrences to use
            # it, and the UI offers no other way to repoint the schedule.
            schedule = await self.store.update(
                ChatSchedule,
                schedule.id,
                {
                    "provider_profile_id": session.provider_profile_id,
                    "model": session.model,
                },
                expected_revision=schedule.revision,
            )
        try:
            (await self.store.get(ProviderProfile, schedule.provider_profile_id))
        except NotFoundError:  # diagnostic-expected: the provider was removed; keep the schedule for the operator to repoint
            return await self.store.update(
                ChatSchedule,
                schedule.id,
                {
                    "enabled": False,
                    "last_status": "skipped",
                    "skip_reason": "Provider was removed; choose a provider for this conversation and enable the schedule again.",
                },
                expected_revision=schedule.revision,
            )
        return schedule

    async def revalidate(self, schedule: ChatSchedule) -> str | None:
        session = await self.store.get(ChatSession, schedule.session_id)
        if "archived_at" in session.metadata:
            return ARCHIVED_SKIP_REASON
        if session.backend.value != "provider" or not session.provider_profile_id:
            return "Conversation no longer runs on a provider; the schedule is paused until it does."
        profile = await self.store.get(ProviderProfile, schedule.provider_profile_id)
        if not profile.enabled:
            return "Provider is disabled; the schedule is paused until it is enabled."
        if not routable(profile):
            return "Provider is on hold; the schedule is paused until the hold is released."
        return None
