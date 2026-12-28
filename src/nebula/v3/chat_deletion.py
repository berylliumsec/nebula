"""Clear what a deleted conversation leaves behind, in short transactions.

A long conversation owns tens of thousands of tool calls and hook runs.
Deleting them in the transaction that deletes the conversation held the lock
every other write of the project waits for until the last one was gone.

``NebulaStore.delete_chat_session`` still removes the conversation, its
messages, turns and goals in one transaction, so it is there or it is gone.
When it owns more than ``CHAT_RECORD_BATCH`` of the kinds in
``DEFERRED_CHAT_KINDS``, that transaction leaves them and writes a
``ChatDeletion`` that names the conversations. ``EventHistoryPurger`` then
clears them here, and a restarted worker resumes from the same record.
"""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable

from sqlalchemy import delete, select

from .async_utils import MaybeAsync
from .database import Database, EntityRow
from .domain import ChatDeletion, ToolCallStatus

# Finished history nothing reads once its conversation is gone.
DEFERRED_CHAT_KINDS = ("tool_calls", "native_hook_executions")
SETTLED_TOOL_CALLS = tuple(
    status.value
    for status in (
        ToolCallStatus.DENIED,
        ToolCallStatus.CANCELLED,
        ToolCallStatus.FAILED,
        ToolCallStatus.COMPLETE,
    )
)
# Records per transaction; a conversation with no more goes in one.
CHAT_RECORD_BATCH = 500


async def _delete_batch(
    database: Database, session_ids: list[str], kind: str, batch_size: int
) -> int:
    async with database.session() as session:
        # A conversation restored under its old id keeps its records.
        restored = set(
            await session.scalars(
                select(EntityRow.id).where(
                    EntityRow.kind == "chat_sessions", EntityRow.id.in_(session_ids)
                )
            )
        )
        gone = [item for item in session_ids if item not in restored]
        if not gone:
            return 0
        ids = list(
            await session.scalars(
                select(EntityRow.id)
                .where(EntityRow.kind == kind, EntityRow.chat_session_id.in_(gone))
                .limit(batch_size)
            )
        )
        if ids:
            await session.execute(
                delete(EntityRow)
                .where(EntityRow.id.in_(ids))
                .execution_options(synchronize_session=False)
            )
        return len(ids)


async def clear_deleted_chats(
    database: Database,
    *,
    batch_size: int = CHAT_RECORD_BATCH,
    pause: MaybeAsync[[], None] | None = None,
    stop: threading.Event | None = None,
) -> int:
    """Remove what deleted conversations left; return how many records went.

    Each batch commits on its own. ``stop`` ends the work after the current
    batch and keeps the ``ChatDeletion``, so the next call continues.
    """

    stopped: Callable[[], bool] = stop.is_set if stop is not None else lambda: False
    with database.read_only():
        async with database.session() as session:
            pending = [
                (row.id, list(row.payload["session_ids"]))
                for row in await session.execute(
                    select(EntityRow.id, EntityRow.payload)
                    .where(EntityRow.kind == ChatDeletion.entity_kind)
                    .order_by(EntityRow.created_at, EntityRow.id)
                )
            ]
    removed = 0
    for deletion_id, session_ids in pending:
        for kind in DEFERRED_CHAT_KINDS:
            while not stopped():
                count = await _delete_batch(database, session_ids, kind, batch_size)
                removed += count
                if count < batch_size:
                    break
                if pause is not None:
                    result = pause()
                    if inspect.isawaitable(result):
                        await result
        if stopped():
            break
        async with database.session() as session:
            await session.execute(
                delete(EntityRow).where(
                    EntityRow.id == deletion_id,
                    EntityRow.kind == ChatDeletion.entity_kind,
                )
            )
    return removed
