"""Move a harness chat to another Claude account when one stops at a usage limit.

A Claude chat turn that stops at a usage or rate limit continues on another
Claude profile with the project's Claude failover runtime
(``AssistantDefaults.harness_failover``, on by default). A Codex chat turn that
stops at a limit also continues on Claude. Codex is never a failover target:
the operator keeps Codex for independent review. The chat stays on the account
it moved to; the operator moves it back. See docs/design/harness-failover.md.

Rules:

* **Same writer.** The switch is ``update_chat_assistant_config``, the
  Assistant settings writer, with the chat's MCP selection kept; the new
  harness session receives the conversation through the ordinary handoff.
* **One hop.** A turn this module started never fails over again, so two
  spent accounts end in one clear error rather than a loop.
* **Ready target only.** The fallback profile must be enabled, signed in,
  verified by a successful turn, and advertise the configured model. A
  profile whose last turn stopped at a limit is not verified, so a spent
  account is never chosen.
* **Routing first.** A goal owned by goal runtime routing keeps routing's own
  fallback; Butler's scheduled checks keep their own account fallback.
* **Butler stays on Claude.** A limited Butler chat moves to another Claude
  account with its own model and effort, and Butler's shared runtime follows.
* **Continue, never replay.** The rerun is a new instruction to continue
  from the saved conversation, not a resend of the failed prompt.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from .runtime_holds import routable
from .diagnostics import record_caught_exception, record_diagnostic
from .domain import (
    ChatBackend,
    ChatGoalStatus,
    ChatQueue,
    ChatSession,
    ChatTurn,
    Engagement,
    FailoverRuntime,
    HarnessFailover,
    HarnessKind,
    HarnessProfile,
    HarnessTurn,
    HarnessTurnOrigin,
    HarnessTurnStatus,
    utc_now,
)
from .goal_runtime_routing import ROUTING_KEY, is_rate_limit_failure, operator_pinned
from .storage import ConflictError, NebulaStore, NotFoundError, revise_latest

FAILOVER_KEY = "harness_failover"
"""Chat metadata: the failovers Core applied to this chat (latest last)."""
TURN_MARK = "harness_failover_of"
"""Harness turn metadata on a failover turn: the limited turn it continues."""
EVENT_TYPE = "chat.harness_failover"
EVENT_LIMIT = 20

# Where a limited chat continues: always on Claude. Codex is review-only.
_PAIR = {
    HarnessKind.CODEX_APP_SERVER: HarnessKind.CLAUDE_AGENT_SDK,
    HarnessKind.CLAUDE_AGENT_SDK: HarnessKind.CLAUDE_AGENT_SDK,
}
_LABEL = {
    HarnessKind.CODEX_APP_SERVER: "Codex",
    HarnessKind.CLAUDE_AGENT_SDK: "Claude",
}


def failover_instruction(source: str, target: str, model: str) -> str:
    """The visible continuation message of a failover turn."""

    return (
        f"{source} stopped at a usage or rate limit, so Core moved this chat to "
        f"{target}, {model}. Review the conversation so far and continue the "
        "last request from where it stopped. Do not repeat work that already "
        "finished."
    )


def runtime_for(settings: HarnessFailover, kind: HarnessKind) -> FailoverRuntime:
    return settings.codex if kind == HarnessKind.CODEX_APP_SERVER else settings.claude


def _is_butler_chat(session: ChatSession) -> bool:
    return session.metadata.get("control_assistant") is True


def _eligible_chat(session: ChatSession) -> bool:
    metadata = session.metadata
    return not (
        # A Butler check keeps its own account fallback (butler_recovery).
        metadata.get("butler_recovery_case_id")
        or session.parent_session_id
        or metadata.get("side_chat")
        or metadata.get("temporary_assistant")
        or metadata.get("archived_at")
    )


def fallback_problem(
    profile: HarnessProfile, runtime: FailoverRuntime, limited: HarnessProfile
) -> str | None:
    """Why ``profile`` cannot take over from ``limited``, or None when it can."""

    caps = profile.capabilities
    if not profile.enabled:
        return f"{profile.name} is turned off"
    if not routable(profile):
        return f"{profile.name} is on hold"
    if caps.authentication_state == "failed":
        return f"{profile.name} is signed out"
    if caps.turn_state != "verified":
        return (
            f"{profile.name} has no successful turn since its last failure "
            f"({caps.last_turn_failure_reason or caps.turn_state})"
        )
    for model in (runtime.model, runtime.subagent_model):
        if caps.models and model not in caps.models:
            return f"{profile.name} does not offer {model}"
    if limited.privacy.local_only and not profile.privacy.local_only:
        return f"{profile.name} is not local-only like {limited.name}"
    if not profile.privacy.local_only and not (
        profile.privacy.permits_sensitive_data
        and profile.privacy.auto_share_tool_results
    ):
        # The continuation runs unattended, so nobody confirms sharing Core's
        # tool results with this vendor; only standing consent allows it.
        return (
            f"{profile.name} has no standing consent to receive tool results; "
            "turn on automatic tool-result sharing for it"
        )
    return None


async def _butler_runtime(store: NebulaStore, session: ChatSession) -> FailoverRuntime:
    """Butler keeps its own model and effort on the next Claude account.

    The project's failover runtime is for ordinary chats; Butler moves to
    another account of the same harness with the runtime it already uses.
    """

    from .chat_assistant_config import chat_assistant_config

    config = await chat_assistant_config(store, session, butler_default=False)
    model = str(config.get("model") or session.model)
    effort = config.get("harness_reasoning_effort")
    same_kind_children = (
        config.get("subagent_harness_profile_id") == session.harness_profile_id
    )
    child_model = config.get("subagent_model") if same_kind_children else None
    return FailoverRuntime(
        model=model,
        reasoning_effort=effort if isinstance(effort, str) else None,
        subagent_model=child_model
        if isinstance(child_model, str) and child_model
        else model,
        subagent_reasoning_effort=(
            config.get("subagent_reasoning_effort")
            if same_kind_children
            and isinstance(config.get("subagent_reasoning_effort"), str)
            else "low"
        ),
    )


async def _share_butler_runtime(store: NebulaStore, session: ChatSession) -> None:
    """Point the shared Butler runtimes that mirror this chat at its new account.

    Scheduled checks and other projects read Butler's runtime from these rows,
    so they stop starting on the spent account too.
    """

    from .butler_sessions import record_focus_runtime
    from .domain import ButlerFocusRuntime

    try:
        focuses = [
            row.focus_project
            async for row in store.iter_readable_entities(ButlerFocusRuntime)
            if row.session_id == session.id
        ]
        for focus in focuses:
            await record_focus_runtime(store, session, focus)
    except Exception as exc:
        # The chat already continues on the new account; a later Butler turn
        # or check records the runtime again.
        record_caught_exception(
            "chat",
            "chat.harness_failover_butler_runtime_share_failed",
            "Butler moved to another Claude account, but its shared runtime "
            "could not be updated yet.",
            exc,
            stage="harness-failover",
        )


async def pick_fallback(
    store: NebulaStore,
    runtime: FailoverRuntime,
    kind: HarnessKind,
    limited: HarnessProfile,
) -> tuple[HarnessProfile | None, str | None]:
    """The profile to continue on, or None with the reason none can.

    Both are None when no profile of ``kind`` exists.
    """

    if runtime.harness_profile_id:
        if runtime.harness_profile_id == limited.id:
            return (
                None,
                f"the failover profile is {limited.name}, which is the one limited",
            )
        try:
            profile = await store.get(HarnessProfile, runtime.harness_profile_id)
        except NotFoundError:
            # diagnostic-expected: a deleted profile is reported as the reason.
            return None, f"failover profile {runtime.harness_profile_id} is missing"
        if profile.kind != kind:
            return None, f"{profile.name} is not a {_LABEL[kind]} harness"
        problem = fallback_problem(profile, runtime, limited)
        return (None, problem) if problem else (profile, None)
    problems: list[str] = []
    candidates: list[HarnessProfile] = []
    async for profile in store.iter_readable_entities(HarnessProfile):
        if profile.kind != kind or profile.id == limited.id:
            continue
        problem = fallback_problem(profile, runtime, limited)
        if problem:
            problems.append(problem)
        else:
            candidates.append(profile)
    if candidates:
        return min(candidates, key=lambda item: (item.name.lower(), item.id)), None
    # No profile of that kind at all: this Core has nothing to fail over to,
    # which is not worth an event on every limit.
    return None, "; ".join(problems) or None


def config_patch(
    profile: HarnessProfile, runtime: FailoverRuntime, current: dict[str, Any]
) -> Any:
    """The Assistant settings change that moves the chat onto ``profile``."""

    from .chat_assistant_config import ChatAssistantConfigPatch

    return ChatAssistantConfigPatch(
        backend=ChatBackend.HARNESS,
        profile_id=profile.id,
        model=runtime.model,
        harness_reasoning_effort=runtime.reasoning_effort,
        harness_service_tier=None,
        harness_mode=None,
        harness_cyber_access_program=runtime.cyber_access_program or "automatic",
        # The chat's MCP selection is the operator's; a failover never drops it.
        mcp_server_ids=list(current.get("mcp_server_ids") or []),
        allow_subagents=True,
        subagent_provider_id=None,
        subagent_harness_profile_id=profile.id,
        subagent_model=runtime.subagent_model,
        subagent_reasoning_effort=runtime.subagent_reasoning_effort,
    )


async def _record(
    store: NebulaStore, session: ChatSession, entry: dict[str, Any]
) -> ChatSession:
    def plan(latest: ChatSession) -> dict[str, Any]:
        events = [*(latest.metadata.get(FAILOVER_KEY) or []), entry][-EVENT_LIMIT:]
        return {"metadata": {**latest.metadata, FAILOVER_KEY: events}}

    saved = await revise_latest(store, ChatSession, session.id, plan)
    record_diagnostic(
        "warning",
        "chat",
        "chat.harness_failover",
        str(entry["summary"])[:500],
        outcome="degraded" if entry["action"] == "switched" else "failure",
        session_id=session.id,
        metadata={"reason_code": "quota_exhausted", "result": entry["action"]},
    )
    try:
        await _project_event(store, session, entry)
    except Exception as exc:
        record_caught_exception(
            "chat",
            "chat.harness_failover_event_failed",
            "A harness failover could not be added to the project events.",
            exc,
            stage="harness-failover",
        )
    return saved


async def _project_event(
    store: NebulaStore, session: ChatSession, entry: dict[str, Any]
) -> None:
    from .butler_oversight import ButlerEventPayload, _append_project_event

    metrics: dict[str, str | int | float | bool | None] = {
        key: str(entry[key])[:200]
        for key in ("action", "from", "to", "model")
        if entry.get(key) is not None
    }
    async with store.transaction() as transaction:
        await _append_project_event(
            transaction,
            engagement_id=session.engagement_id,
            event_type=EVENT_TYPE,
            payload=ButlerEventPayload(
                project_id=session.engagement_id,
                goal_id=entry.get("goal_id"),
                session_id=session.id,
                source="core",
                actor_role="core",
                summary=str(entry["summary"])[:500],
                metrics=metrics,
                verification_state="core_observed",
            ),
            idempotency_key=f"harness-failover:{entry['id']}",
            now=utc_now(),
        )


async def _queue_waiting(store: NebulaStore, session_id: str) -> bool:
    try:
        queue = await store.get(ChatQueue, "chat-queue-" + session_id)
    except NotFoundError:  # diagnostic-expected: no follow-up queue exists yet
        return False
    return not queue.paused and any(
        item["status"] in {"queued", "claiming", "sending"} for item in queue.items
    )


async def run_turn_on_other_harness(runtime: Any, harness_turn_id: str) -> bool:
    """Continue a limit-stopped harness chat turn on the other harness.

    Returns whether the chat continues there (the caller then skips its own
    goal settlement). Any refusal leaves the failure as it was.
    """

    from .chat_assistant_config import update_chat_assistant_config
    from .chat_goals import ChatGoalService, GoalWrite

    store: NebulaStore = runtime.store
    turn = await store.get(HarnessTurn, harness_turn_id)
    if (
        turn.origin != HarnessTurnOrigin.CHAT
        or turn.status not in {HarnessTurnStatus.FAILED, HarnessTurnStatus.INTERRUPTED}
        or not turn.chat_turn_id
        or not turn.chat_session_id
        or not is_rate_limit_failure(turn)
    ):
        return False
    session = await store.get(ChatSession, turn.chat_session_id)
    if session.backend != ChatBackend.HARNESS or not _eligible_chat(session):
        return False
    if turn.metadata.get("butler_recovery_case_id"):
        return False
    butler = _is_butler_chat(session)
    routing = session.metadata.get(ROUTING_KEY)
    if isinstance(routing, dict) and routing.get("owned") is True:
        # Goal runtime routing governs this goal's runtime and its fallback.
        return False
    if operator_pinned(routing):
        # The operator pinned this goal's runtime; it waits on its own account.
        return False
    if not session.harness_profile_id:
        return False
    limited = await store.get(HarnessProfile, session.harness_profile_id)
    target_kind = _PAIR.get(limited.kind)
    if target_kind is None or (
        # Butler moves between Claude accounts only; it never leaves its harness.
        butler and limited.kind != HarnessKind.CLAUDE_AGENT_SDK
    ):
        return False
    project = await store.get(Engagement, session.engagement_id)
    settings = project.assistant_defaults.harness_failover
    if not settings.enabled:
        return False
    owner = await store.get(ChatTurn, turn.chat_turn_id)
    goal = None
    if owner.goal_id:
        goals = ChatGoalService(store)
        try:
            goal = await goals.get(session.id)
        except NotFoundError:  # diagnostic-expected: the goal was removed
            return False
        if goal.id != owner.goal_id or not (
            goal.status == ChatGoalStatus.RUNNING
            or (
                goal.status == ChatGoalStatus.PAUSED
                and goal.blocked_reason == turn.error
            )
        ):
            return False
    source, target = _LABEL[limited.kind], _LABEL[target_kind]
    target_runtime = (
        await _butler_runtime(store, session)
        if butler
        else runtime_for(settings, target_kind)
    )
    entry: dict[str, Any] = {
        "id": uuid4().hex,
        "at": utc_now().isoformat(),
        "turn_id": turn.id,
        "goal_id": goal.id if goal is not None else None,
        "from": limited.id,
        "model": target_runtime.model,
    }
    if isinstance(turn.metadata.get(TURN_MARK), str):
        # This turn already continued another limit; both accounts are spent.
        await _record(
            store,
            session,
            {
                **entry,
                "action": "exhausted",
                "summary": (
                    f"{source} ({limited.name}) also stopped at a usage or rate limit "
                    "after Core moved this chat from another account. Both accounts "
                    "are limited; the chat waits for the operator."
                ),
            },
        )
        return False
    switcher = store.runtime_switch_service
    if switcher is not None and await switcher.reason(session):
        # A pending switch must not wait behind this turn's own recovery.
        return False
    profile, problem = await pick_fallback(store, target_runtime, target_kind, limited)
    if profile is None and problem is None:
        return False
    if profile is None:
        await _record(
            store,
            session,
            {
                **entry,
                "action": "unavailable",
                "summary": (
                    f"{source} stopped at a usage or rate limit and the chat could not "
                    f"move to {target}: {problem}."
                ),
            },
        )
        return False
    from .chat_assistant_config import chat_assistant_config
    from .goal_runtime_routing import _workspace_resolver

    current = await chat_assistant_config(store, session)
    try:
        session = await update_chat_assistant_config(
            store,
            session,
            config_patch(profile, target_runtime, current),
            expected_revision=session.revision,
            workspace_resolver=_workspace_resolver(store),
            preserve_selection=True,
        )
    except Exception as exc:
        record_caught_exception(
            "chat",
            "chat.harness_failover_switch_failed",
            "A limit-stopped harness chat could not move to the other harness.",
            exc,
            stage="harness-failover",
        )
        await _record(
            store,
            session,
            {
                **entry,
                "action": "unavailable",
                "to": profile.id,
                "summary": (
                    f"{source} stopped at a usage or rate limit and the chat could not "
                    f"move to {profile.name}: {exc}"
                ),
            },
        )
        return False
    session = await _record(
        store,
        session,
        {
            **entry,
            "action": "switched",
            "to": profile.id,
            "summary": (
                f"{source} ({limited.name}) stopped at a usage or rate limit; the chat "
                f"continues on {target} ({profile.name}, {target_runtime.model})."
            ),
        },
    )
    if butler:
        await _share_butler_runtime(store, session)
    instruction = failover_instruction(
        f"{source} ({limited.name})", f"{target} ({profile.name})", target_runtime.model
    )
    if goal is not None:
        goals = ChatGoalService(store)
        goal = await goals.get(session.id)
        if goal.status == ChatGoalStatus.PAUSED:
            try:
                await goals.write(
                    session.id,
                    GoalWrite(expected_revision=goal.revision, action="resume"),
                )
            except (ConflictError, NotFoundError, ValueError):
                # diagnostic-expected: an operator action on the goal wins; it
                # stays on the new harness and resumes from there.
                return False
        dispatched = await runtime.dispatch_running_goal(
            session.id, instruction, failover_of=turn.id
        )
        return (
            dispatched is not None
            or (await goals.get(session.id)).status == ChatGoalStatus.RUNNING
        )
    if await _queue_waiting(store, session.id):
        # The operator's queued message is the next turn, now on the new harness.
        return True
    return await runtime.dispatch_failover_chat_turn(session.id, instruction, turn.id)
