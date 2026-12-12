"""Core-owned coverage contract for Nebula-wide scheduled Butler checks."""

from __future__ import annotations

from typing import Any

from .domain import ButlerRecoveryCase, ChatGoal
from .execution_scope import global_check_reads
from .project_hold_gate import HOLD_MARKER, active_hold
from .storage import NebulaStore


VERDICTS = frozenset(
    {"no_action_needed", "action_taken", "needs_follow_up", "operator_required"}
)


async def goal_is_held(store: NebulaStore, goal: ChatGoal) -> bool:
    """A hold-marked or currently held chat is outside scheduled work."""

    return bool(goal.metadata.get(HOLD_MARKER)) or (
        await active_hold(store, goal.engagement_id, goal.session_id)
    ) is not None


async def missing_goal_ids(store: NebulaStore, case: ButlerRecoveryCase) -> list[str]:
    """The frozen eligible goals that still need a review, excluding new holds."""

    missing, _ = await checklist_state(store, case)
    return missing


async def checklist_state(
    store: NebulaStore, case: ButlerRecoveryCase
) -> tuple[list[str], list[str]]:
    """Return missing reviews and goals exempted by a hold added mid-check."""

    missing: list[str] = []
    exempted: list[str] = []
    with global_check_reads():
        for item in case.goal_checklist:
            if item.get("review") is not None:
                continue
            goal = await store.find_entity(ChatGoal, "id", item["goal_id"])
            if goal is not None and await goal_is_held(store, goal):
                exempted.append(item["goal_id"])
                continue
            missing.append(item["goal_id"])
    return missing, exempted


async def coverage(store: NebulaStore, case: ButlerRecoveryCase) -> dict[str, Any]:
    missing, exempted = await checklist_state(store, case)
    return {
        "total": len(case.goal_checklist),
        "reviewed": sum(item.get("review") is not None for item in case.goal_checklist),
        "held_excluded": case.held_goal_count + len(exempted),
        "unprioritized_excluded": case.unprioritized_goal_count,
        "missing_goal_ids": missing,
    }
