"""Which harness turns startup recovery may settle.

Startup recovery settles harness turns whose producer died with an earlier
process. It runs while the worker activates, after provider-chat startup,
and that startup can already have created and started a harness turn of its
own (a running goal continued when a subagent's report is delivered). Such
a turn is queued and its producer waits for activation to finish; settling
it as "Core restarted before the harness turn started" left that producer to
fail with "harness turn is not queued".

A turn is left alone when:

- this process holds its producer (a detached chat task or the active turn
  of a session);
- the current project owner created it: it carries this lease's runtime and
  fencing token, not an earlier token (``turn_incarnation``);
- the project's handoff keeps it as admitted work, which restoration resumes
  on purpose.

Turns without a creation stamp (saved before it was recorded) and every turn
of a single-process Core, which has no lease, still settle as before unless
this process holds their producer.

A turn left alone because it is this worker's own, or because this process
held its producer, is checked once more after activation finishes: one still
queued with no live producer never starts, so it is settled then rather than
left reserving its chat and goal until a later owner.
"""

from __future__ import annotations

import asyncio
from typing import Any
from weakref import WeakKeyDictionary

from .database import ProjectHandoffRow
from .diagnostics import create_diagnostic_task, record_caught_exception
from .domain import HarnessTurn, HarnessTurnOrigin, HarnessTurnStatus
from .execution_scope import current_execution_lease
from .turn_incarnation import created_by_earlier_owner

PRODUCER_LOST = "The harness turn's producer stopped before it started."
# Per harness runtime: the turns startup left alone, and the task that checks
# them again once activation has finished.
_RECHECKS: WeakKeyDictionary[Any, tuple[set[str], asyncio.Task[None]]] = (
    WeakKeyDictionary()
)


def _held_by_this_process(service: Any, turn_id: str) -> bool:
    task = getattr(service, "_chat_turn_tasks", {}).get(turn_id)
    if task is not None and not task.done():
        return True
    return any(
        getattr(active, "turn_id", None) == turn_id
        for active in getattr(service, "_active", {}).values()
    )


async def _handoff_admitted_turn_ids(store: Any, project_id: str) -> set[str]:
    async with store.database.session() as session:
        handoff = await session.get(ProjectHandoffRow, project_id)
        return set(handoff.admitted_turn_ids or ()) if handoff is not None else set()


async def startup_may_settle(service: Any, turn: Any) -> bool:
    """Whether startup recovery owns ``turn``'s settlement now.

    A turn of this process or this owner is left alone, and checked again
    once activation has finished (``_recheck_after_activation``).
    """
    if _held_by_this_process(service, turn.id) or not created_by_earlier_owner(
        turn, current_execution_lease()
    ):
        _recheck_after_activation(service, turn.id)
        return False
    kept = await _handoff_admitted_turn_ids(service.store, turn.engagement_id)
    return not ({turn.id, turn.chat_turn_id} & kept)


def _recheck_after_activation(service: Any, turn_id: str) -> None:
    entry = _RECHECKS.get(service)
    if entry is None or entry[1].done():
        identities: set[str] = set()
        task = create_diagnostic_task(
            _recheck(service, identities),
            feature="harnesses",
            event_code="harnesses.restart_recovery.recheck",
            failure_message="Harness turns kept at startup could not be checked again.",
            name="harness-startup-recheck",
        )
        entry = _RECHECKS[service] = (identities, task)
    entry[0].add(turn_id)


async def _recheck(service: Any, identities: set[str]) -> None:
    """Settle a kept turn that is still queued and has no live producer."""
    complete = getattr(service, "startup_complete", None)
    if complete is not None:
        await complete.wait()
    for turn_id in sorted(identities):
        try:
            turn = await service.store.get(HarnessTurn, turn_id)
            if (
                turn.status != HarnessTurnStatus.QUEUED
                or turn.origin == HarnessTurnOrigin.MISSION
                or _held_by_this_process(service, turn_id)
            ):
                continue
            await service._settle_orphaned_queued_turn(
                turn, PRODUCER_LOST, reason="producer_cancelled"
            )
        except Exception as exc:
            record_caught_exception(
                "harnesses",
                "harnesses.restart_recovery.recheck_failed",
                "A harness turn kept at startup could not be settled after activation.",
                exc,
                stage="startup-recovery",
            )
