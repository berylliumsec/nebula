"""``revise_latest`` for records whose every transition has an operation event."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from .storage import EntityT, NebulaStore, StoreTransaction, revise_latest


@dataclass(frozen=True)
class _Event:
    operation_kind: str
    engagement_id: str
    event_type: str
    event_payload: dict[str, Any]
    actor_id: str


@dataclass(frozen=True)
class _EventedTransaction:
    transaction: StoreTransaction
    event: _Event

    async def lock_shared_rows(self) -> bool:
        return await self.transaction.lock_shared_rows()

    async def get_locked(self, model: type[EntityT], entity_id: str) -> EntityT:
        return await self.transaction.get_locked(model, entity_id)

    async def update(
        self,
        model: type[EntityT],
        entity_id: str,
        changes: dict[str, Any],
        *,
        expected_revision: int,
    ) -> EntityT:
        updated = await self.transaction.update(
            model, entity_id, changes, expected_revision=expected_revision
        )
        await self.transaction.append_operation_event(
            entity_id,
            self.event.operation_kind,
            self.event.engagement_id,
            self.event.event_type,
            self.event.event_payload,
            actor_id=self.event.actor_id,
        )
        return updated


@dataclass(frozen=True)
class _EventedStore:
    store: NebulaStore
    event: _Event

    async def get(self, model: type[EntityT], entity_id: str) -> EntityT:
        return await self.store.get(model, entity_id)

    async def update(
        self,
        model: type[EntityT],
        entity_id: str,
        changes: dict[str, Any],
        *,
        expected_revision: int,
    ) -> EntityT:
        updated, _ = await self.store.update_with_operation_event(
            model,
            entity_id,
            changes,
            expected_revision=expected_revision,
            operation_id=entity_id,
            operation_kind=self.event.operation_kind,
            engagement_id=self.event.engagement_id,
            event_type=self.event.event_type,
            event_payload=self.event.event_payload,
            actor_id=self.event.actor_id,
        )
        return updated

    @asynccontextmanager
    async def transaction(
        self, *, immediate: bool = False
    ) -> AsyncIterator[_EventedTransaction]:
        async with self.store.transaction(immediate=immediate) as transaction:
            yield _EventedTransaction(transaction, self.event)


async def revise_latest_with_event(
    store: NebulaStore,
    model: type[EntityT],
    entity_id: str,
    plan: Callable[[EntityT], Mapping[str, Any] | None],
    *,
    operation_kind: str,
    engagement_id: str,
    event_type: str,
    event_payload: dict[str, Any],
    actor_id: str,
) -> EntityT:
    """``revise_latest`` that saves the record's operation event with each write.

    Nothing is recorded when ``plan`` finds the record already as wanted.
    """

    event = _Event(operation_kind, engagement_id, event_type, event_payload, actor_id)
    return await revise_latest(_EventedStore(store, event), model, entity_id, plan)
