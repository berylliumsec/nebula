"""Durable marks for operator pause and stop recorded while recovery was held.

Restart recovery continues interrupted work on its own. These marks keep it
from continuing work the operator paused or stopped before the project's
recovery finished; only the operator's own resume continues it.

It also names what interrupted work: a Core restart, or a stop of only the
project runtime while Core kept running (for example a deployment handoff).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

# ChatGoal.metadata key: the goal was paused by the operator during recovery.
OPERATOR_RECOVERY_PAUSE = "operator_paused_during_recovery"
# ChatTurn.request_snapshot key: the operator asked to stop this response.
OPERATOR_RECOVERY_STOP = "operator_stop_requested_at"
# ChatGoal.metadata key: a transient provider or harness failure ended this
# goal's turn and Core is continuing it on its own. Every such failure is
# continued; a completed turn or an operator resume clears the mark.
GOAL_PROVIDER_RETRY = "provider_auto_retry"
# ChatGoal.metadata key: the last explicit resume and its dispatch instruction.
# An idle worker can continue it if the latest turn predates that request.
GOAL_RESUME_DISPATCH = "resume_dispatch"
# Goal metadata: the turn whose end paused the goal, and that pause's time. A
# later pause has another time, so the entry never names an operator's pause.
GOAL_PAUSED_BY_TURN = "paused_by_turn"


def paused_by_turn(turn_id: str, paused_at: datetime) -> dict[str, dict[str, str]]:
    return {
        GOAL_PAUSED_BY_TURN: {"turn_id": turn_id, "paused_at": paused_at.isoformat()}
    }


# Goal metadata: a completed answer reported no token usage, so a token limit
# cannot be kept; or a stopped turn was charged an estimate of its prompt.
GOAL_USAGE_UNKNOWN = "usage_unknown"
GOAL_USAGE_ESTIMATED = "usage_estimated"
# ChatGoal.metadata key: when Core continued this goal by itself after its
# runtime stopped mid-turn (a deployment handoff, a lost lease, a crash or a
# Core restart). Recent entries are a record only: every stop is continued,
# with no cap. An operator resume clears them.
GOAL_RUNTIME_STOP_CONTINUES = "runtime_stop_continues"
RUNTIME_STOP_CONTINUE_WINDOW_SECONDS = 3600
# Pause-reason suffix of the former runtime-stop cap. Core no longer adds it;
# goals paused with it before that change still wait for Butler's review of
# their saved reply, and goal hygiene never resumes them on its own.
RUNTIME_STOP_REVIEW_SUFFIX = (
    " Core already continued it after recent runtime stops, so it now waits for review."
)
# ChatTurn.request_snapshot key: this failed turn's goal was retried
# automatically; a provider turn's saved outcome note says so.
TURN_GOAL_AUTO_RETRY = "goal_auto_retry"
# ChatTurn.request_snapshot key, saved with a goal turn's failure: it was
# transient, so the goal is due a retry even if Core stops before arming it.
TURN_GOAL_RETRY_DUE = "goal_retry_due"
# ChatGoal.metadata key: Core interrupted one of this goal's turns because its
# callback wait made no progress, and resumed it. A record only: every stall is
# resumed. A completed turn or an operator resume clears the mark.
GOAL_CALLBACK_STALL = "callback_stall_recovered"
# ChatTurn.request_snapshot key: Core's stall watchdog interrupted this turn's
# callback wait. Every stall of the turn is recovered the same way.
TURN_CALLBACK_STALL = "callback_stall"
# ChatTurn.request_snapshot key: Core ended this turn's subagent wait because a
# follow-up was queued for its conversation. The subagents keep running; the
# follow-up is delivered once the response ends.
TURN_FOLLOW_UP_WAKE = "follow_up_wake"
# Recovery cause the stall watchdog records; it resumes by itself. The
# repeated cause is no longer written; turns that already carry it are left
# for the operator.
CALLBACK_STALL_CAUSE = "callback_stall"
CALLBACK_STALL_REPEATED_CAUSE = "callback_stall_repeated"
# Recovery cause of a response interrupted because its project runtime (the
# project's worker process) stopped while Core kept running: a deployment
# handoff that evicted the worker, a crash, or an OOM kill. Core resumes it by
# itself, as after a Core restart.
PROJECT_RUNTIME_STOP_CAUSE = "project_runtime_stop"
# Operator-facing causes ``_interrupt_orphaned_turn`` records for that stop.
PROJECT_RUNTIME_STOPPED = "Project runtime stopped"
PROJECT_RUNTIME_STOPPED_FOR_DEPLOYMENT = (
    "Project runtime stopped for a deployment handoff"
)
# HarnessTurn.metadata key: dead-owner reconciliation found this harness turn
# unfinished on a project runtime that stopped while Core kept running. The
# new worker's startup settlement says so instead of reporting a Core restart.
HARNESS_RUNTIME_STOP = "project_runtime_stop"

# Goal pause reasons the harness startup settlement records. Butler goal
# hygiene classifies them by these exact prefixes (butler_goal_hygiene.py).
HARNESS_CORE_RESTART_PAUSE = (
    "Core restarted during a harness goal turn. Review the saved reply before resuming."
)
HARNESS_QUEUED_CORE_RESTART_PAUSE = (
    "Core restarted before the harness goal turn started. Review it before resuming."
)
HARNESS_RUNTIME_STOP_PAUSE_PREFIX = (
    "Project runtime stopped during a harness goal turn;"
)
HARNESS_DEPLOYMENT_STOP_PAUSE_PREFIX = (
    "Project runtime stopped for a deployment handoff during a harness goal turn;"
)
HARNESS_QUEUED_RUNTIME_STOP_PAUSE_PREFIX = (
    "Project runtime stopped before the harness goal turn started;"
)
HARNESS_QUEUED_DEPLOYMENT_STOP_PAUSE_PREFIX = (
    "Project runtime stopped for a deployment handoff before the harness goal "
    "turn started;"
)

# HarnessTurn.metadata["interrupted_reason"] of a turn Core's own stop ended.
CORE_SHUTDOWN_CAUSE = "core_shutdown"
CORE_RESTART_CAUSE = "core_restart"
_CORE_STOP_CAUSES = frozenset(
    {CORE_SHUTDOWN_CAUSE, CORE_RESTART_CAUSE, PROJECT_RUNTIME_STOP_CAUSE}
)
HARNESS_SHUTDOWN_ERROR = "Nebula Core shut down during the turn"
HARNESS_UNCERTAIN_ERROR = "while the harness outcome was uncertain"


class _MarkedTurn(Protocol):
    @property
    def metadata(self) -> Mapping[str, Any]: ...


class _EndedTurn(_MarkedTurn, Protocol):
    @property
    def error(self) -> str | None: ...


def ended_by_core_stop(turn: _EndedTurn) -> bool:
    """Whether an interrupted harness turn was cut off by Core or its worker.

    Earlier versions saved no reason for a turn that had started, only the
    error text.
    """

    reason = turn.metadata.get("interrupted_reason")
    if reason is not None:
        return reason in _CORE_STOP_CAUSES
    error = turn.error or ""
    return error == HARNESS_SHUTDOWN_ERROR or error.endswith(HARNESS_UNCERTAIN_ERROR)


@dataclass(frozen=True, slots=True)
class HarnessStopCause:
    """How a harness turn's settlement after its producer died describes it."""

    subject: str
    reason: str
    goal_pause: str
    queued_goal_pause: str


def harness_stop_cause(turn: _MarkedTurn) -> HarnessStopCause:
    """Name what stopped an unfinished harness turn found at worker startup.

    Without the dead-owner reconciliation mark the previous Core stopped with
    it. With the mark only the project runtime stopped; Core kept running,
    and a deployment handoff is named when the mark records one. The harness
    outcome stays uncertain either way, so the goal waits for review.
    """

    mark = turn.metadata.get(HARNESS_RUNTIME_STOP)
    if not isinstance(mark, Mapping):
        return HarnessStopCause(
            subject="Nebula Core restarted",
            reason=CORE_RESTART_CAUSE,
            goal_pause=HARNESS_CORE_RESTART_PAUSE,
            queued_goal_pause=HARNESS_QUEUED_CORE_RESTART_PAUSE,
        )
    deployment = mark.get("deployment_handoff") is True
    return HarnessStopCause(
        subject=(
            "The project runtime stopped for a deployment handoff"
            if deployment
            else "The project runtime stopped"
        ),
        reason=PROJECT_RUNTIME_STOP_CAUSE,
        goal_pause=(
            HARNESS_DEPLOYMENT_STOP_PAUSE_PREFIX
            if deployment
            else HARNESS_RUNTIME_STOP_PAUSE_PREFIX
        )
        + " Core did not restart. Review the saved reply before resuming.",
        queued_goal_pause=(
            HARNESS_QUEUED_DEPLOYMENT_STOP_PAUSE_PREFIX
            if deployment
            else HARNESS_QUEUED_RUNTIME_STOP_PAUSE_PREFIX
        )
        + " Core did not restart. Review it before resuming.",
    )
