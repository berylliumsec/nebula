"""Host-owned Butler memory with authoritative SQL fenced to its producer.

The optional vector index is derived. It is touched only in the host process,
after committed SQL; workers use the explicit private-memory protocol.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
from pathlib import Path
from uuid import uuid4

from pydantic import Field
from sqlalchemy import delete, or_, select, text
from sqlalchemy.exc import IntegrityError

from .butler_memory import (
    ButlerMemoryItem,
    ButlerMemoryList,
    ButlerMemoryService,
    MemoryConflictError,
    MemoryNotFoundError,
    MemoryRow,
    MemoryScope,
    _list_limit,
    _search_bounds,
)
from .database import ButlerMemoryCursorRow, ButlerMemoryItemRow, EntityRow
from .deployment_protocol import BUTLER_HOME_PROJECT, RESERVED_PROJECT_IDS
from .domain import NebulaModel
from .execution_scope import current_execution_lease
from .runtime_coordination import LeaseLost, RuntimeCoordination


class MemoryWrite(NebulaModel):
    source_project_id: str = Field(min_length=1, max_length=200)
    scope: MemoryScope
    content: str = Field(min_length=8, max_length=800, repr=False)
    source_kind: str = Field(min_length=1, max_length=100)
    source_label: str = Field(min_length=1, max_length=500)
    source_ref: str | None = Field(default=None, max_length=1000, repr=False)
    project_name: str = Field(default="", max_length=500)


def _data(row: ButlerMemoryItemRow) -> dict:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


class SharedButlerMemory(ButlerMemoryService):
    def __init__(
        self,
        coordination: RuntimeCoordination,
        index_path: Path,
        *,
        embedding_index=None,
    ):
        # The compatibility path is never opened. Base helpers retain cleaning,
        # visibility, capture, ranking and derived-index behavior.
        super().__init__(
            index_path / "unused-compatibility.sqlite3",
            index_path=index_path,
            embedding_index=embedding_index,
        )
        self.coordination = coordination

    async def _ensure_ready(self):
        # Schema ownership belongs to the supervisor, not to a memory caller.
        return

    @staticmethod
    def _caller(project_id: str, *, read: bool = False):
        lease = current_execution_lease()
        # Butler's home worker may READ another project's memories (global
        # ones plus that project's lessons) for the project a Butler session
        # is about. Writes, edits, deletes and cursors keep exact ownership.
        home_read = (
            read
            and lease is not None
            and lease.project_id == BUTLER_HOME_PROJECT
            and project_id not in RESERVED_PROJECT_IDS
        )
        if lease is None or (lease.project_id != project_id and not home_read):
            raise LeaseLost("Shared Butler memory requires exact project ownership")
        return lease

    @asynccontextmanager
    async def _authority(self, project_id: str):
        lease = self._caller(project_id)
        async with self.coordination.fenced(lease) as session:
            # Global preferences and lessons can deduplicate across two projects.
            # Serialize their uniqueness and edits even on different project rows.
            if session.bind.dialect.name == "postgresql":
                await session.execute(
                    text(
                        "SELECT pg_advisory_xact_lock(hashtext(current_database()), "
                        "hashtext(current_schema() || ':nebula:shared-memory:v1'))"
                    )
                )
            yield session

    async def _save(
        self,
        *,
        source_project_id: str,
        scope: MemoryScope,
        content: str,
        source_kind: str,
        source_label: str,
        source_ref: str | None,
        project_name: str = "",
    ) -> ButlerMemoryItem:
        request = MemoryWrite(
            source_project_id=source_project_id,
            scope=scope,
            content=content,
            source_kind=source_kind,
            source_label=source_label,
            source_ref=source_ref,
            project_name=project_name,
        )
        value = self._clean(
            request.content,
            global_lesson=scope == "global_lesson",
            project_name=project_name,
        )
        scope_key = source_project_id if scope == "project_lesson" else "global"
        digest = hashlib.sha256(value.casefold().encode()).hexdigest()
        async with self._lock:
            async with self._authority(source_project_id) as session:
                row = await session.scalar(
                    select(ButlerMemoryItemRow).where(
                        ButlerMemoryItemRow.scope == scope,
                        ButlerMemoryItemRow.scope_key == scope_key,
                        ButlerMemoryItemRow.content_hash == digest,
                    )
                )
                if row is None:
                    now = self._utc()
                    row = ButlerMemoryItemRow(
                        id=str(uuid4()),
                        scope=scope,
                        scope_key=scope_key,
                        source_project_id=source_project_id,
                        content=value,
                        content_hash=digest,
                        source_kind=source_kind,
                        source_label=source_label,
                        source_ref=source_ref,
                        created_at=now,
                        updated_at=now,
                        revision=1,
                    )
                    session.add(row)
                    await session.flush()
                saved = _data(row)
            await asyncio.to_thread(self._index_one, saved)
        return self._public(saved, source_project_id)

    @staticmethod
    def _visible_rows(engagement_id: str):
        return (
            select(ButlerMemoryItemRow)
            .where(
                or_(
                    ButlerMemoryItemRow.scope.in_(
                        ("global_preference", "global_lesson")
                    ),
                    (ButlerMemoryItemRow.scope == "project_lesson")
                    & (ButlerMemoryItemRow.scope_key == engagement_id),
                )
            )
            .order_by(ButlerMemoryItemRow.updated_at.desc())
            .limit(5000)
        )

    async def _authorized_rows(self, engagement_id: str) -> list[MemoryRow]:
        self._caller(engagement_id, read=True)
        return await self._committed_rows(engagement_id)

    async def _committed_rows(self, engagement_id: str) -> list[MemoryRow]:
        # Reads change nothing, so they take no project fence or memory lock.
        # The fence locks the ownership row FOR UPDATE behind every open
        # transaction of a busy worker; an idle project has no worker at all.
        async with self.coordination.database.session() as session:
            return [
                _data(row)
                for row in await session.scalars(self._visible_rows(engagement_id))
            ]

    async def operator_list(
        self, engagement_id: str, *, limit: int = 100
    ) -> ButlerMemoryList:
        _list_limit(limit)
        return self._listed(
            await self._committed_rows(engagement_id), engagement_id, limit
        )

    async def operator_search(
        self, engagement_id: str, query: str, *, limit: int = 20
    ) -> ButlerMemoryList:
        _search_bounds(query, limit)
        rows = await self._committed_rows(engagement_id)
        return await asyncio.to_thread(
            self._search_rows, engagement_id, query, limit, rows
        )

    async def _review_lesson_contents(self, project_id: str) -> list[str]:
        async with self._authority(project_id) as session:
            return list(
                await session.scalars(
                    select(ButlerMemoryItemRow.content)
                    .where(
                        ButlerMemoryItemRow.scope == "project_lesson",
                        ButlerMemoryItemRow.scope_key == project_id,
                        ButlerMemoryItemRow.source_kind == "butler_review_candidate",
                    )
                    .order_by(ButlerMemoryItemRow.updated_at.desc())
                    .limit(100)
                )
            )

    async def _read_event_cursor(self, project_id: str) -> int:
        async with self._authority(project_id) as session:
            row = await session.get(ButlerMemoryCursorRow, project_id)
            return row.last_event_sequence if row else 0

    async def _advance_event_cursor(self, project_id: str, sequence: int) -> None:
        if type(sequence) is not int or not 0 <= sequence < 2**63:
            raise ValueError("Memory event cursor must be a nonnegative SQL sequence")
        async with self._authority(project_id) as session:
            row = await session.get(
                ButlerMemoryCursorRow, project_id, with_for_update=True
            )
            if row is None:
                session.add(
                    ButlerMemoryCursorRow(
                        project_id=project_id, last_event_sequence=sequence
                    )
                )
            else:
                row.last_event_sequence = max(row.last_event_sequence, sequence)

    async def update(
        self, engagement_id: str, item_id: str, content: str, *, expected_revision: int
    ) -> ButlerMemoryItem:
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("Memory editing requires its current revision")
        async with self._lock:
            try:
                async with self._authority(engagement_id) as session:
                    row = await session.get(
                        ButlerMemoryItemRow, item_id, with_for_update=True
                    )
                    if row is None or not self._visible(_data(row), engagement_id):
                        raise MemoryNotFoundError(
                            "Memory is not available in this project"
                        )
                    if row.revision != expected_revision:
                        raise MemoryConflictError(
                            "Memory changed; refresh before editing"
                        )
                    project = await session.scalar(
                        select(EntityRow.payload["name"].as_string()).where(
                            EntityRow.id == row.source_project_id,
                            EntityRow.kind == "engagements",
                        )
                    )
                    value = self._clean_edit(_data(row), content, project or "")
                    row.content, row.content_hash = (
                        value,
                        hashlib.sha256(value.casefold().encode()).hexdigest(),
                    )
                    row.updated_at, row.revision = self._utc(), row.revision + 1
                    await session.flush()
                    saved = _data(row)
            except IntegrityError as error:
                raise MemoryConflictError(
                    "An identical memory already exists"
                ) from error
            await asyncio.to_thread(self._index_one, saved)
        return self._public(saved, engagement_id)

    async def delete(
        self, engagement_id: str, item_id: str, *, expected_revision: int
    ) -> None:
        if type(expected_revision) is not int or expected_revision < 1:
            raise ValueError("Memory deletion requires its current revision")
        async with self._lock:
            async with self._authority(engagement_id) as session:
                row = await session.get(
                    ButlerMemoryItemRow, item_id, with_for_update=True
                )
                if row is None or not self._visible(_data(row), engagement_id):
                    raise MemoryNotFoundError("Memory is not available in this project")
                if row.revision != expected_revision:
                    raise MemoryConflictError("Memory changed; refresh before deleting")
                await session.delete(row)
            await asyncio.to_thread(self._delete_from_index, item_id)

    async def delete_project(self, project_id: str) -> int:
        async with self._lock:
            async with self._authority(project_id) as session:
                removed = list(
                    await session.scalars(
                        delete(ButlerMemoryItemRow)
                        .where(
                            ButlerMemoryItemRow.scope == "project_lesson",
                            ButlerMemoryItemRow.scope_key == project_id,
                        )
                        .returning(ButlerMemoryItemRow.id)
                        .execution_options(synchronize_session=False)
                    )
                )
                await session.execute(
                    delete(ButlerMemoryCursorRow)
                    .where(ButlerMemoryCursorRow.project_id == project_id)
                    .execution_options(synchronize_session=False)
                )
            if removed:
                await asyncio.to_thread(self._delete_from_index, *removed)
        return len(removed)
