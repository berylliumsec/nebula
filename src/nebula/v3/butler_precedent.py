"""Bounded, project-authorized memory context for Butler review and action guards."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Literal

from pydantic import Field

from .domain import NebulaModel

if TYPE_CHECKING:
    from .butler_memory import ButlerMemoryService


_QUERIES = {
    "agent.progress_reported": "investigation progress evidence next checkpoint lesson",
    "agent.attention_reported": "urgent machine unreachable blocker pause parent agent lesson",
    "agent.plan_changed": "investigation plan change correction precedent lesson",
    "agent.turn_completed": "completed investigation result evidence follow up lesson",
    # Core no longer emits overdue checkpoints; recovery cases opened by an
    # earlier build still read precedent while they finish.
    "goal.progress_overdue": "progress checkpoint overdue parent agent status lesson",
    "goal.plan_changed": "investigation plan change correction precedent lesson",
    "goal.blocked": "blocked investigation recovery parent agent precedent lesson",
    "goal.completion_review_requested": "goal completion closure review evidence criteria premature lesson",
    "goal.completed": "goal completion closure review evidence criteria premature lesson",
    "goal.runtime_stop_review_requested": "runtime stopped repeatedly deployment crash memory interrupted harness turn resume review lesson",
    "goal.read_only_tool_failures_repeated": "repeated read only tool failure parent agent reassessment lesson",
    "storage.incident_reported": "storage volume full disk space cleanup host lesson",
    "goal.recoverable_refusal": "recoverable refusal tool gate remedy open continue goal lesson",
    "agent.subagent_start_failed": "subagent start refusal harness provider runtime recovery parent lesson",
    "butler.periodic_check": "running goal stalled work blocker provider tools parent agent lesson",
    "review.agent_requested": "agent review request blocker decision parent agent lesson",
    "review.approval_requested": "approval request tool permission decision lesson",
    "review.question_requested": "agent question answer decision parent agent lesson",
    "review.queue_requested": "queued follow up review parent agent decision lesson",
}
# A check for a signal without its own query still gets relevant precedent
# rather than failing before Butler starts.
_DEFAULT_QUERY = "blocked work recovery parent agent decision lesson"


class ButlerPrecedent(NebulaModel):
    id: str = Field(min_length=1, max_length=200)
    scope: Literal["global_preference", "global_lesson", "project_lesson"]
    content: str = Field(min_length=1, max_length=400)
    source_label: str = Field(max_length=100)
    revision: int = Field(ge=1)
    updated_at: str = Field(min_length=1, max_length=50)


class ButlerPrecedentSnapshot(NebulaModel):
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    index_state: Literal["vector_ready", "lexical_fallback"]
    items: list[ButlerPrecedent] = Field(max_length=4)


async def read_precedents(
    memory: ButlerMemoryService, project_id: str, event_type: str
) -> ButlerPrecedentSnapshot:
    """Read only selected-project memories; foreign source refs never enter packets."""

    query = _QUERIES.get(event_type, _DEFAULT_QUERY)
    recent = await memory.list(project_id, limit=40)
    relevant = await memory.search(project_id, query, limit=3)
    selected = [item for item in recent.items if item.scope == "global_preference"][:2]
    selected.extend(
        item
        for item in relevant.items
        if item.id not in {known.id for known in selected}
    )
    entries = [
        ButlerPrecedent(
            id=item.id,
            scope=item.scope,
            content=item.content[:400],
            source_label=item.source_label[:100],
            revision=item.revision,
            updated_at=item.updated_at.isoformat(),
        )
        for item in selected[:4]
    ]
    basis = {
        "index_state": relevant.index_status.state,
        "items": [item.model_dump(mode="json") for item in entries],
    }
    digest = hashlib.sha256(
        json.dumps(basis, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return ButlerPrecedentSnapshot(
        digest=digest,
        index_state=relevant.index_status.state,
        items=entries,
    )
