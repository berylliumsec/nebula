"""Which project worker incarnation created a turn.

A turn's ``execution_owner_id`` is a per-service label, not an owner
identity. A project execution worker runs under an exact lease: its runtime
ID and the project's fencing token, which strictly increases with every new
owner. Storage stamps that pair on every chat and harness turn a worker
saves, so recovery can tell a turn the current owner created from one an
earlier owner left behind.
"""

from __future__ import annotations

from typing import Any

from .domain import ChatTurn, HarnessTurn
from .execution_scope import current_execution_lease
from .runtime_coordination import ProjectLease

_STAMPED = (ChatTurn, HarnessTurn)


def stamp_creating_incarnation(entity: Any) -> None:
    """Record the current worker incarnation on a turn about to be inserted.

    Only for the project the worker's lease owns. An insert always creates
    the turn, so a stamp copied from another turn (a retry built from a
    stored turn) is replaced by the incarnation that saves it.
    """
    if not isinstance(entity, _STAMPED):
        return
    lease = current_execution_lease()
    if lease is None or lease.project_id != entity.engagement_id:
        return
    entity.created_fencing_token = lease.fencing_token
    entity.created_runtime_id = lease.runtime_id


def created_by_current_owner(turn: Any, lease: ProjectLease | None) -> bool:
    """Whether ``turn`` was created by the owner that holds ``lease``."""
    return (
        lease is not None
        and turn.engagement_id == lease.project_id
        and turn.created_runtime_id == lease.runtime_id
        and turn.created_fencing_token == lease.fencing_token
    )


def created_by_earlier_owner(turn: Any, lease: ProjectLease | None) -> bool:
    """Whether ``turn`` was created under an earlier fencing token than ``lease``.

    A turn without a stamp predates this record, or was saved outside a
    worker; it counts as earlier, as every turn did before. Without a lease
    (a single-process Core) there is no incarnation to compare, so every turn
    counts as earlier, as it did before.
    """
    if lease is None or turn.created_fencing_token is None:
        return True
    if turn.engagement_id != lease.project_id:
        return True
    return turn.created_fencing_token < lease.fencing_token
