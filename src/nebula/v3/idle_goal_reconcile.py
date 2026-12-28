"""Continue or pause idle running goals on their own periodic task.

A running goal with no claim, no pending turn and no working subagent is
continued or paused by ``reconcile_idle_running_goals`` once two consecutive
passes see the same idle state. That pass used to run at the end of the chat
schedule loop, after the recovery tick's scans. On a large project those
scans can take far longer than the loop's period, and goals then stayed
"running" with nothing running for them. This loop runs the provider and
harness reconcilers on their own period, so other recovery work cannot delay
them. Each reconciler keeps its own observations, so the two-pass
confirmation is unchanged.

Both reconcilers skip a goal that holds an execution claim. A claim that no
live turn holds, left behind when its turn ended without releasing it, would
keep a goal "running" forever; ``LeakedGoalClaims`` releases it first, so the
reconcilers then continue or pause the goal as usual.
"""

from __future__ import annotations

import asyncio
from typing import Any

from .chat_goals import _ENDED_TURN_STATUSES, ChatGoalService, active_time_changes
from .diagnostics import record_caught_exception, record_diagnostic
from .domain import ChatGoal, ChatGoalStatus, ChatTurnStatus, utc_now
from .storage import ConflictError, NebulaStore

IDLE_GOAL_RECONCILE_SECONDS = 15.0
_LIVE_TURN_STATUSES = tuple(
    status for status in ChatTurnStatus if status not in _ENDED_TURN_STATUSES
)


class LeakedGoalClaims:
    """Release running goals' execution claims that no live turn holds.

    Every claim is written in the same transaction as the turn that holds it
    (the harness turn insert, the provider turn claim), so a committed claim
    always names a turn that has not ended until that turn releases it. The
    turn's settlement and the goal's release are not always one write, so a
    claim is released only when two consecutive passes see the same goal
    revision and claim with no live turn in its conversation, and only at
    that revision: a release, continuation or pause that lands first wins.
    """

    def __init__(self, store: NebulaStore) -> None:
        self.store = store
        # Goal id -> (revision, claim) seen leaked by the previous pass.
        self._observed: dict[str, tuple[int, str]] = {}
        # Goal id -> (revision, claim) whose claim a turn was found to hold.
        self._held: dict[str, tuple[int, str]] = {}

    async def release(self) -> list[str]:
        """Release the claims seen leaked on two passes; return their goal ids."""

        with self.store.database.read_only():
            claimed = [
                goal
                async for goal in self.store.iter_readable_entities(
                    ChatGoal, {"status": ChatGoalStatus.RUNNING.value}
                )
                if goal.execution_claim_id is not None
            ]
            live_sessions: set[str] = set()
            for project in sorted({goal.engagement_id for goal in claimed}):
                # Indexed status columns only; no turn payload is read.
                rows = await self.store.chat_turn_status_rows(
                    _LIVE_TURN_STATUSES, engagement_id=project
                )
                live_sessions.update(row.session_id for row in rows)
        observed: dict[str, tuple[int, str]] = {}
        held: dict[str, tuple[int, str]] = {}
        released: list[str] = []
        goals = ChatGoalService(self.store)
        for goal in claimed:
            if goal.session_id in live_sessions:
                continue
            key = (goal.revision, goal.execution_claim_id or "")
            if self._held.get(goal.id) == key:
                held[goal.id] = key
                continue
            if self._observed.get(goal.id) != key:
                observed[goal.id] = key
                continue
            # A turn without a projected status (written before the column)
            # is found only by its payload; confirm before releasing.
            with self.store.database.read_only():
                if await goals._claim_held_by_live_turn(goal):
                    held[goal.id] = key
                    continue
                working = await goals.has_working_subagents(goal.session_id)
            try:
                await self.store.update(
                    ChatGoal,
                    goal.id,
                    {
                        "execution_owner_id": None,
                        "execution_claim_id": None,
                        "execution_claimed_at": None,
                        **active_time_changes(goal, working=working, now=utc_now()),
                    },
                    expected_revision=goal.revision,
                )
            except (
                ConflictError
            ):  # diagnostic-expected: the goal changed first; the next pass rereads it
                continue
            released.append(goal.id)
        self._observed = observed
        self._held = held
        return released


async def reconcile_idle_goals(
    provider_chat: Any,
    harness_runtime: Any,
    claims: LeakedGoalClaims | None = None,
) -> None:
    """Run one pass of both reconcilers; each fails alone and the next pass retries.

    Outcomes are counted in the always-on performance telemetry
    (``/diagnostics/performance``): they are not errors, and production
    records only errors. A failed pass leaves goals unreconciled, so its
    failure is recorded as an operation failure whatever its cause.
    """

    performance = provider_chat.store.database.performance

    def count(name: str, amount: int = 1) -> None:
        for _ in range(amount):
            performance.record(f"goal_reconcile.{name}", 0.0)

    with performance.span("goal_reconcile.pass"):
        if claims is not None and not provider_chat.shutting_down:
            try:
                released = await claims.release()
            except Exception as exc:
                count("claims.failed")
                record_caught_exception(
                    "chat",
                    "chat.goal_claim_release_failed",
                    "Leaked goal claims could not be released; the next pass retries.",
                    exc,
                    stage="goal-recovery",
                    operation_failed=True,
                )
            else:
                count("claims.released", len(released))
                for goal_id in released:
                    record_diagnostic(
                        "warning",
                        "chat",
                        "chat.goal.leaked_claim_released",
                        "A running goal's claim that no live turn held was released.",
                        outcome="recovered",
                        stage="goal-recovery",
                        metadata={"goal_id": goal_id},
                    )
        if not provider_chat.shutting_down:
            try:
                await provider_chat.reconcile_idle_running_goals()
            except Exception as exc:
                count("provider.failed")
                record_caught_exception(
                    "chat",
                    "chat.goal_recovery_tick_failed",
                    "A running-goal reconciliation pass failed; the next pass retries.",
                    exc,
                    stage="goal-recovery",
                    operation_failed=True,
                )
        try:
            acted = await harness_runtime.reconcile_idle_running_goals()
        except Exception as exc:
            count("harness.failed")
            record_caught_exception(
                "harnesses",
                "harnesses.goal_recovery_tick_failed",
                "A running harness goal reconciliation pass failed; the next pass retries.",
                exc,
                stage="goal-recovery",
                operation_failed=True,
            )
        else:
            count("harness.acted", len(acted or []))


async def run_idle_goal_reconcile(
    provider_chat: Any,
    harness_runtime: Any,
    *,
    started: asyncio.Event,
    period: float = IDLE_GOAL_RECONCILE_SECONDS,
) -> None:
    """Reconcile idle running goals every ``period`` seconds once Core started."""

    await started.wait()
    claims = LeakedGoalClaims(provider_chat.store)
    orphans_freed = False
    while True:
        await asyncio.sleep(period)
        if not orphans_freed and not provider_chat.shutting_down:
            # Deleting a parent frees its children now; this is for the ones
            # an earlier version left. Once per start is enough.
            try:
                await provider_chat.store.free_orphaned_child_goals()
                orphans_freed = True
            except Exception as exc:
                record_caught_exception(
                    "chat",
                    "chat.goal_orphans_failed",
                    "Goals whose parent was deleted could not be listed; the next pass retries.",
                    exc,
                    stage="goal-recovery",
                    operation_failed=True,
                )
        history = provider_chat.store.event_history
        if history.chats_unfinished and not provider_chat.shutting_down:
            # Conversations deleted before a restart, or whose clearing failed.
            history.clear_chats()
        await reconcile_idle_goals(provider_chat, harness_runtime, claims)
