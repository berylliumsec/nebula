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
"""

from __future__ import annotations

import asyncio
from typing import Any

from .diagnostics import record_caught_exception

IDLE_GOAL_RECONCILE_SECONDS = 15.0


async def reconcile_idle_goals(provider_chat: Any, harness_runtime: Any) -> None:
    """Run one pass of both reconcilers; each fails alone and the next pass retries."""

    if not provider_chat.shutting_down:
        try:
            await provider_chat.reconcile_idle_running_goals()
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.goal_recovery_tick_failed",
                "A running-goal reconciliation pass failed; the next pass retries.",
                exc,
                stage="goal-recovery",
            )
    try:
        await harness_runtime.reconcile_idle_running_goals()
    except Exception as exc:
        record_caught_exception(
            "harnesses",
            "harnesses.goal_recovery_tick_failed",
            "A running harness goal reconciliation pass failed; the next pass retries.",
            exc,
            stage="goal-recovery",
        )


async def run_idle_goal_reconcile(
    provider_chat: Any,
    harness_runtime: Any,
    *,
    started: asyncio.Event,
    period: float = IDLE_GOAL_RECONCILE_SECONDS,
) -> None:
    """Reconcile idle running goals every ``period`` seconds once Core started."""

    await started.wait()
    while True:
        await asyncio.sleep(period)
        await reconcile_idle_goals(provider_chat, harness_runtime)
