"""Continue or pause idle running goals on harness conversations.

A running harness goal with no claim, no live turn, no working subagent and
no queued follow-up has nothing that will move it again. When two consecutive
passes see the same goal revision and latest turn, the pass continues it
after a completed turn (or none), retries it once after an armed transient
failure, and otherwise pauses it with the reason. A start or resume saved on
the goal that no later turn followed was lost before its turn existed (Core
stopped while preparing it): the pass starts that turn, with its instruction,
however the turn before it ended.

The second pass lets a continuation this process is still preparing win.
A goal whose latest turn completed under an earlier owner of the project
has none: a harness turn completes only in the process that ran it, and
its settle, which dispatches the next turn, ran or was lost with that
process (a deployment eviction or a crash between the completion and the
next turn's insert). Nothing else would continue such a goal, so the pass
continues it on the first pass. The turn's creating fencing token
(``turn_incarnation``) tells which owner that was. Only a completed turn
qualifies: this process's own startup recovery settles an earlier owner's
interrupted turn and arms its retry, so an interrupted or failed turn keeps
the two passes.

A goal whose subagent reports were posted to the conversation but never
reached the harness model is continued on its first pass too. It uses the
ordinary continue instruction, so the pause after repeated tool-free
continuations still applies. The latest turn ended
before those reports arrived, so the delivery that posted the last of them
owned the continuation, and it tries once: a start refused by a busy
database or a concurrent writer, or lost with its process, leaves nothing
else to continue the goal. ``reported_at`` stays unset until a vendor accepts
the prompt carrying a report, so a posted report without it is owed to the
next turn, which receives it whichever way it starts.

The pass starts every goal's action at once and then waits for all of them.
Starting a harness turn reads and writes many rows; on a busy database one
start can take a minute. Taken one after another, a pass that retried many
goals interrupted by a deployment kept every later goal waiting for the sum
of those starts, so goals whose turns had completed stayed idle for twenty
minutes. Each goal is a separate conversation, and ``dispatch_running_goal``
still refuses a second start for a conversation already starting one, so a
goal is never dispatched twice.

Every skip and outcome is counted in the always-on performance telemetry
(``/diagnostics/performance``, ``goal_reconcile.harness.*``), as the provider
reconciler's are: they are not errors, and production records only errors.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

from .domain import (
    CHAT_SUBAGENT_TERMINAL_STATUSES,
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatQueue,
    ChatSession,
    ChatSubagent,
    ChatTurn,
    ChatTurnStatus,
    HarnessTurn,
    HarnessTurnStatus,
)
from .execution_scope import current_execution_lease
from .runtime_coordination import ProjectLease
from .storage import ConflictError, NotFoundError
from .turn_incarnation import created_by_earlier_owner

if TYPE_CHECKING:
    from .domain import OperationEvent
    from .harnesses import HarnessRuntimeService

# Status and coordination reads that cannot advance a goal by themselves. A
# continuation that calls only these, such as checking for peer messages, made
# no progress: three in a row pause the goal like tool-free ones. Reads of
# files, commands and every write still count as activity.
GOAL_IDLE_READ_TOOLS = frozenset(
    {
        "agent.list",
        "agent.read",
        "subagent.list",
        "work.agents",
        "work.get",
        "work.list",
    }
)
_GOAL_IDLE_READ_GATEWAY_TOOLS = frozenset(
    name.replace(".", "_") for name in GOAL_IDLE_READ_TOOLS
)


def _idle_read(payload: dict) -> bool:
    return (
        payload.get("server_id") == "nebula"
        and payload.get("tool_name") in _GOAL_IDLE_READ_GATEWAY_TOOLS
    )


def status_read_events_only(events: list[OperationEvent]) -> bool:
    """Whether a turn's activity events are all Nebula status reads.

    Streamed tool input or progress (Claude ``input_json_delta``, Codex MCP
    progress) names no tool, only its ``item_id``. It belongs to the status
    read whose start or completion event names the same item; every other
    unnamed event still counts as activity.
    """

    idle_items = {
        event.payload["item_id"]
        for event in events
        if event.payload.get("item_id") and _idle_read(event.payload)
    }
    return all(
        _idle_read(event.payload)
        or (
            event.payload.get("type") == "output_delta"
            and event.payload.get("server_id") is None
            and event.payload.get("tool_name") is None
            and event.payload.get("item_id") in idle_items
        )
        for event in events
    )


_LIVE_HARNESS_TURN_STATUSES = frozenset(
    {
        HarnessTurnStatus.QUEUED,
        HarnessTurnStatus.RUNNING,
        HarnessTurnStatus.WAITING_APPROVAL,
    }
)


def _count(runtime: HarnessRuntimeService, name: str) -> None:
    runtime.store.database.performance.record(f"goal_reconcile.harness.{name}", 0.0)


def _completed_under_earlier_owner(
    latest: ChatTurn | None, lease: ProjectLease | None
) -> bool:
    """Whether ``latest`` completed in an earlier owner's process.

    A single-process Core has no lease and no earlier owner, so its goals
    keep the two passes.
    """
    return (
        lease is not None
        and latest is not None
        and latest.status == ChatTurnStatus.COMPLETE
        and created_by_earlier_owner(latest, lease)
    )


async def reconcile_idle_harness_goals(runtime: HarnessRuntimeService) -> list[str]:
    """One pass: act on each goal idle for two passes, all at once.

    A goal whose latest turn completed under an earlier owner, or that owes
    its harness posted subagent reports, is continued on its first pass.
    """

    from .chat_goals import saved_goal_dispatch
    from .harnesses import (
        _HARNESS_GOAL_CONTINUE_INSTRUCTION,
        _HARNESS_GOAL_RETRY_INSTRUCTION,
        _goal_retry_armed,
    )

    lease = current_execution_lease()
    observed: dict[str, tuple[int, str | None, int | None]] = {}
    actions = []
    with runtime.store.database.read_only():
        candidates = await idle_harness_goal_candidates(runtime)
    for goal, latest in candidates:
        if goal.session_id in runtime._dispatching_goal_sessions:
            _count(runtime, "dispatching")
            continue
        dispatch = saved_goal_dispatch(goal)
        if (
            dispatch is not None
            and latest is not None
            and latest.created_at.timestamp() >= dispatch[0]
        ):
            # A harness turn leaves the saved start on the goal; it is spent.
            dispatch = None
        instruction = (
            dispatch[1] if dispatch is not None else _HARNESS_GOAL_CONTINUE_INSTRUCTION
        )
        key = (
            goal.revision,
            latest.id if latest is not None else None,
            latest.revision if latest is not None else None,
        )
        if runtime._idle_goal_observations.get(goal.id) != key:
            if _completed_under_earlier_owner(latest, lease):
                _count(runtime, "first_pass.earlier_owner")
            elif latest is not None and latest.status == ChatTurnStatus.COMPLETE:
                # Read with the other goals' actions, not before them.
                actions.append(
                    _continue_if_reports_owed(
                        runtime,
                        goal,
                        instruction,
                        lambda goal_id=goal.id, key=key: observed.__setitem__(
                            goal_id, key
                        ),
                    )
                )
                continue
            else:
                observed[goal.id] = key
                _count(runtime, "awaiting_second_pass")
                continue
        if (
            latest is None
            or latest.status == ChatTurnStatus.COMPLETE
            or dispatch is not None
        ):
            actions.append(_dispatch(runtime, goal, instruction, "continue"))
        elif _goal_retry_armed(goal, latest):
            actions.append(_retry(runtime, goal, _HARNESS_GOAL_RETRY_INSTRUCTION))
        else:
            actions.append(_pause(runtime, goal, latest))
    results = await asyncio.gather(*actions, return_exceptions=True)
    runtime._idle_goal_observations = observed
    failure = next((item for item in results if isinstance(item, BaseException)), None)
    if failure is not None:
        # The caller records a failed pass; every other goal was still acted on.
        raise failure
    return [goal_id for goal_id in results if isinstance(goal_id, str)]


async def _owes_posted_reports(runtime: HarnessRuntimeService, goal: ChatGoal) -> bool:
    """Whether a finished child's posted report has not reached the harness.

    Called only for a goal with no working subagent, so every child here
    has finished. A provider parent reads a posted report from its history,
    and a report the operator retracted is never delivered.
    """

    from .chat_subagents import _retracted

    return any(
        record.status in CHAT_SUBAGENT_TERMINAL_STATUSES
        and record.result_message_id is not None
        and record.reported_at is None
        and record.parent_backend == ChatBackend.HARNESS
        and not _retracted(record)
        for record in await runtime.store.find_entities(
            ChatSubagent,
            {"parent_session_id": goal.session_id},
            engagement_id=goal.engagement_id,
        )
    )


async def _continue_if_reports_owed(
    runtime: HarnessRuntimeService,
    goal: ChatGoal,
    instruction: str,
    observe: Callable[[], None],
) -> str | None:
    """Continue now a goal that owes posted reports; otherwise observe it."""

    with runtime.store.database.read_only():
        owes_reports = await _owes_posted_reports(runtime, goal)
    if owes_reports:
        _count(runtime, "first_pass.posted_reports")
        return await _dispatch(runtime, goal, instruction, "continue")
    observe()
    _count(runtime, "awaiting_second_pass")
    return None


async def _dispatch(
    runtime: HarnessRuntimeService, goal: ChatGoal, instruction: str, name: str
) -> str | None:
    if await runtime.dispatch_running_goal(goal.session_id, instruction):
        _count(runtime, f"{name}d")
        return goal.id
    # Not an error: a concurrent sender, a busy database, a pending runtime
    # switch or a queued follow-up won. The goal stays idle and the next
    # passes see it again.
    _count(runtime, f"{name}_not_started")
    return None


async def _retry(
    runtime: HarnessRuntimeService, goal: ChatGoal, instruction: str
) -> str | None:
    from .harnesses import is_held  # read at call time, as the runtime does

    with runtime.store.database.read_only():
        held = await is_held(runtime.store, goal.engagement_id, goal.session_id)
    if held:
        # The hold pauses the goal; its release resumes it.
        _count(runtime, "held")
        return None
    return await _dispatch(runtime, goal, instruction, "retrie")


async def _pause(
    runtime: HarnessRuntimeService, goal: ChatGoal, latest: ChatTurn
) -> str:
    await runtime._pause_goal(
        goal.session_id,
        # An operator's message at a spent limit runs without the goal; how it
        # ended says nothing about why the goal stops.
        goal.spent_limit_reason()
        or f"The goal's latest response ended {latest.status.value} and "
        "nothing is running for it. Review that response, then resume the goal.",
        settling_turn_id=latest.id,
    )
    _count(runtime, "paused")
    return goal.id


async def idle_harness_goal_candidates(
    runtime: HarnessRuntimeService,
) -> list[tuple[ChatGoal, ChatTurn | None]]:
    """Harness goals with no turn, child, or queued follow-up to await."""

    from .chat_goals import ChatGoalService
    from .chat import ChatHistoryConflict
    from .chat_queue import follow_up_goes_first

    store = runtime.store
    goals = ChatGoalService(store)
    found: list[tuple[ChatGoal, ChatTurn | None]] = []
    async for goal in store.iter_readable_entities(
        ChatGoal, {"status": ChatGoalStatus.RUNNING.value}
    ):
        if goal.execution_claim_id is not None:
            _count(runtime, "skip.claimed")
            continue
        if goal.session_id in runtime._dispatching_goal_sessions:
            _count(runtime, "skip.dispatching")
            continue
        try:
            session = await store.get(ChatSession, goal.session_id)
            if (
                session.backend != ChatBackend.HARNESS
                or "archived_at" in session.metadata
            ):
                _count(runtime, "skip.not_harness_or_archived")
                continue
            await runtime._assert_chat_turn_available(goal.session_id)
            if await goals.has_working_subagents(goal.session_id):
                # Working subagents report back and continue the goal.
                _count(runtime, "skip.working_subagents")
                continue
            try:
                queue = await store.get(ChatQueue, "chat-queue-" + goal.session_id)
            except (
                NotFoundError
            ):  # diagnostic-expected: most chats have no follow-up queue
                queue = None
            if queue and (
                follow_up_goes_first(queue)
                or any(
                    item["status"] in {"claiming", "sending"} for item in queue.items
                )
            ):
                _count(runtime, "skip.queued_follow_up")
                continue
            latest = await store.list_session_entities(
                ChatTurn, goal.session_id, newest_first=True, limit=1
            )
            if latest and latest[0].harness_turn_id:
                harness_turn_id = latest[0].harness_turn_id
                task = runtime._chat_turn_tasks.get(harness_turn_id)
                if task is not None and not task.done():
                    _count(runtime, "skip.turn_task_running")
                    continue
                harness_turn = await store.get(HarnessTurn, harness_turn_id)
                if harness_turn.status in _LIVE_HARNESS_TURN_STATUSES:
                    _count(runtime, "skip.live_harness_turn")
                    continue
        except (NotFoundError, ChatHistoryConflict, ConflictError):
            # diagnostic-expected: a concurrent writer or missing record is not evidence of an idle goal.
            # A concurrent send, removed record, or inconsistent child
            # graph needs its own recovery path; never infer an idle goal.
            # An active response in the conversation is the usual cause.
            _count(runtime, "skip.busy_or_unreadable")
            continue
        found.append((goal, latest[0] if latest else None))
    return found
