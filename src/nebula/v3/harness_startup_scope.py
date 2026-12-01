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
"""

from __future__ import annotations

from typing import Any

from .database import ProjectHandoffRow
from .execution_scope import current_execution_lease
from .turn_incarnation import created_by_earlier_owner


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
    """Whether startup recovery owns ``turn``'s settlement."""
    if _held_by_this_process(service, turn.id):
        return False
    if not created_by_earlier_owner(turn, current_execution_lease()):
        return False
    kept = await _handoff_admitted_turn_ids(service.store, turn.engagement_id)
    return not ({turn.id, turn.chat_turn_id} & kept)
