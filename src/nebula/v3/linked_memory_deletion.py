"""Remove linked memory with the project or chat it was curated from.

See "Retention and deletion" in docs/design/linked-memory.md. These run inside
the transaction that deletes the project or chat, so a card never outlives the
conversation it quotes.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .database import (
    LinkedMemoryCardRow,
    LinkedMemoryCardSourceRow,
    LinkedMemoryCursorRow,
    LinkedMemoryGoalRunRow,
    LinkedMemoryLinkRow,
    LinkedMemorySettingsRow,
)

# Bound parameters per statement; SQLite and PostgreSQL both limit them.
_BATCH = 500


async def delete_project_linked_memory(session: AsyncSession, project_id: str) -> None:
    """Remove everything linked memory stored for a project being deleted."""

    for table in (
        LinkedMemoryLinkRow,
        LinkedMemoryCardSourceRow,
        LinkedMemoryCardRow,
        LinkedMemoryGoalRunRow,
        LinkedMemoryCursorRow,
        LinkedMemorySettingsRow,
    ):
        await session.execute(delete(table).where(table.engagement_id == project_id))


async def delete_chat_linked_memory(
    session: AsyncSession,
    project_id: str,
    session_ids: Sequence[str],
    goal_ids: Sequence[str],
) -> None:
    """Remove what linked memory quotes from the chats being deleted.

    A card another chat or source also supports stays, without the deleted
    chats' quotes. A card left without a source goes with its links. The
    deleted goals' curation runs go too, so a chunk still being curated finds
    its run gone and cannot write cards afterwards.
    """

    quoted = (
        LinkedMemoryCardSourceRow.engagement_id == project_id,
        LinkedMemoryCardSourceRow.ref["session_id"].as_string().in_(session_ids),
    )
    card_ids = sorted(
        set(
            await session.scalars(
                select(LinkedMemoryCardSourceRow.card_id).where(*quoted)
            )
        )
    )
    await session.execute(delete(LinkedMemoryCardSourceRow).where(*quoted))
    for start in range(0, len(card_ids), _BATCH):
        batch = card_ids[start : start + _BATCH]
        supported = set(
            await session.scalars(
                select(LinkedMemoryCardSourceRow.card_id).where(
                    LinkedMemoryCardSourceRow.card_id.in_(batch)
                )
            )
        )
        orphans = [card_id for card_id in batch if card_id not in supported]
        if not orphans:
            continue
        await session.execute(
            delete(LinkedMemoryLinkRow).where(
                LinkedMemoryLinkRow.engagement_id == project_id,
                or_(
                    LinkedMemoryLinkRow.from_card.in_(orphans),
                    LinkedMemoryLinkRow.to_card.in_(orphans),
                ),
            )
        )
        await session.execute(
            delete(LinkedMemoryCardRow).where(
                LinkedMemoryCardRow.engagement_id == project_id,
                LinkedMemoryCardRow.id.in_(orphans),
            )
        )
    if goal_ids:
        await session.execute(
            delete(LinkedMemoryGoalRunRow).where(
                LinkedMemoryGoalRunRow.engagement_id == project_id,
                LinkedMemoryGoalRunRow.goal_id.in_(goal_ids),
            )
        )
