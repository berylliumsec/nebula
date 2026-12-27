"""Execution writes chat frames before any replaceable viewer can see them."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
from uuid import uuid4

from .async_utils import finish_cleanup
from .diagnostics import record_caught_exception
from .domain import ChatTurn
from .database import (
    OUTAGE_RETRY_MAX_SECONDS,
    EntityRow,
    RuntimeResourceRow,
    transient_database_error,
)
from .execution_scope import current_execution_lease
from .runtime_coordination import (
    CoordinationConflict,
    LeaseLost,
    STREAM_EPOCH,
    StreamFrame,
)
from .runtime_chat_acceptance import bind_stream_cursor
from .runtime_delivery import SSE_KEEPALIVE, SSE_KEEPALIVE_SECONDS

SEGMENT_END = "runtime_stream_end"


@dataclass
class _ReplayRead:
    task: asyncio.Task[list[StreamFrame]]
    viewers: int = 0


class RuntimeChatJournal:
    def __init__(self, coordination, store, *, outage_remaining=None):
        self.coordination, self.store = coordination, store
        # Seconds the owning worker may still wait for unreachable SQL.
        self.outage_remaining = outage_remaining
        self._reads: dict[tuple[str, int, float], _ReplayRead] = {}

    async def publish(
        self, turn_id, events, *, batch_key=None, apply=None, command_id=None
    ):
        lease = current_execution_lease()
        if lease is None:
            raise LeaseLost("Chat publication requires exact project ownership")
        # One key for every attempt: a batch whose commit was acknowledged
        # nowhere is found again by its key instead of being appended twice.
        batch_key = batch_key or uuid4().hex

        async def publication(session, frames):
            if command_id is not None:
                await bind_stream_cursor(
                    session,
                    command_id=command_id,
                    turn_id=turn_id,
                    after=frames[0].sequence - 1,
                )
            if apply is not None:
                await apply(session, frames)

        return await self._committed(
            lambda: self.coordination.append_stream_batch(
                lease, turn_id, batch_key=batch_key, events=events, apply=publication
            )
        )

    async def _committed(self, write):
        """Finish one idempotent journal transaction, waiting out lost SQL."""

        async def commit():
            delay, retried = 0.1, False
            while True:
                try:
                    return await write()
                except Exception as error:
                    remaining = self.outage_remaining
                    if (
                        remaining is None
                        or not transient_database_error(error)
                        or remaining() <= delay
                    ):
                        raise
                    if not retried:
                        retried = True
                        record_caught_exception(
                            "chat",
                            "chat.stream.publication_retrying",
                            "A response batch lost its SQL connection; it is retried "
                            "under the same key while the project lease is provable.",
                            error,
                            stage="stream",
                        )
                await asyncio.sleep(delay)
                delay = min(delay * 2, OUTAGE_RETRY_MAX_SECONDS)

        return await finish_cleanup(commit())

    async def accept_existing(self, turn_id, segment, *, command_id, after):
        lease = current_execution_lease()
        if lease is None:
            raise LeaseLost("Chat attachment requires exact project ownership")
        async with self.coordination.fenced(lease) as session:
            resource = await session.get(
                RuntimeResourceRow, self.resource_id(turn_id, segment)
            )
            if resource is None or (
                resource.project_id,
                resource.runtime_id,
                resource.fencing_token,
            ) != (lease.project_id, lease.runtime_id, lease.fencing_token):
                raise CoordinationConflict("The active stream belongs to another owner")
            await bind_stream_cursor(
                session, command_id=command_id, turn_id=turn_id, after=after
            )

    async def has_history(self, turn_id):
        return bool(await self.coordination.replay_stream(turn_id, limit=1))

    @staticmethod
    def resource_id(turn_id, segment):
        return (
            "provider-turn:"
            + hashlib.sha256((turn_id + "\0" + segment).encode()).hexdigest()
        )

    async def begin(self, turn_id, segment):
        lease = current_execution_lease()
        if lease is None:
            raise LeaseLost("Chat admission requires exact project ownership")
        async with self.coordination.fenced(lease) as session:
            turn = await session.get(EntityRow, turn_id)
            if (
                turn is None
                or turn.kind != "chat_turns"
                or turn.engagement_id != lease.project_id
            ):
                raise CoordinationConflict(
                    "The provider turn does not belong to this project"
                )
            key = self.resource_id(turn_id, segment)
            if await session.get(RuntimeResourceRow, key) is not None:
                raise CoordinationConflict(
                    "This provider segment already has an execution owner"
                )
            session.add(
                RuntimeResourceRow(
                    id=key,
                    project_id=lease.project_id,
                    runtime_id=lease.runtime_id,
                    fencing_token=lease.fencing_token,
                    kind="provider_turn",
                    state="active",
                    restoration="durable",
                    detail="An accepted provider turn is finishing on its current runtime",
                    checkpoint={"turn_id": turn_id, "segment": segment},
                    updated_at_ms=await self.coordination._clock_ms(session),
                )
            )

    @staticmethod
    def end_events(turn_id, segment, *, failed=False):
        frames = []
        if failed:
            frames.append(
                (
                    "error",
                    {
                        "type": "error",
                        "turn_id": turn_id,
                        "code": "chat_stream_failed",
                        "detail": "The response ended before completion. Review its saved state before retrying.",
                    },
                )
            )
        frames.append(
            (SEGMENT_END, {"type": SEGMENT_END, "turn_id": turn_id, "segment": segment})
        )
        return frames

    async def close(self, turn_id, segment, *, failed=False):
        frames = self.end_events(turn_id, segment, failed=failed)
        lease = current_execution_lease()

        async def release(session, frames):
            resource = await session.get(
                RuntimeResourceRow, self.resource_id(turn_id, segment)
            )
            if resource is not None:
                if lease is None or (
                    resource.project_id,
                    resource.runtime_id,
                    resource.fencing_token,
                ) != (lease.project_id, lease.runtime_id, lease.fencing_token):
                    raise LeaseLost(
                        "The provider segment belongs to another execution owner"
                    )
                resource.state = "closed"
                resource.updated_at_ms = await self.coordination._clock_ms(session)

        try:
            await self.publish(
                turn_id, frames, batch_key="stream-end/" + segment, apply=release
            )
        except LeaseLost:
            raise
        except CoordinationConflict:
            # Its conversation was deleted once the answer was saved, before
            # this end. No reader is left for the frame, but an open resource
            # would keep the project from being handed over or recovered.
            async def release_deleted():
                async with self.coordination.fenced(lease) as session:
                    if await session.get(EntityRow, turn_id) is not None:
                        return False
                    await release(session, [])
                    return True

            # diagnostic-expected: only a deleted turn is settled here; any other conflict is re-raised.
            if not await self._committed(release_deleted):
                raise

    async def validate_cursor(self, turn_id, *, after_sequence=0, epoch=None):
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("Chat stream cursor must be a nonnegative integer")
        cursor = after_sequence if epoch in (None, STREAM_EPOCH) else 0
        await self.store.get(ChatTurn, turn_id)
        head = await self.coordination.stream_head(turn_id)
        if head is not None and cursor > head.sequence:
            raise CoordinationConflict(
                "The saved chat cursor is ahead of its journal; reload the conversation"
            )
        return head

    async def _replay(
        self, turn_id: str, cursor: int, delay: float
    ) -> list[StreamFrame]:
        # Followers retain independent cursors. Those waiting at the same cursor
        # share one timer and one committed journal read.
        async def read() -> list[StreamFrame]:
            if delay:
                await asyncio.sleep(delay)
            return await self.coordination.replay_stream(turn_id, after_sequence=cursor)

        key = (turn_id, cursor, delay)
        flight = self._reads.get(key)
        if flight is None or flight.task.done():
            flight = _ReplayRead(asyncio.create_task(read()))
            self._reads[key] = flight
        flight.viewers += 1
        try:
            return await asyncio.shield(flight.task)
        finally:
            flight.viewers -= 1
            if not flight.viewers:
                if self._reads.get(key) is flight:
                    self._reads.pop(key)
                if not flight.task.done():

                    async def stop_read() -> None:
                        flight.task.cancel()
                        await asyncio.gather(flight.task, return_exceptions=True)

                    await finish_cleanup(stop_read())
                elif not flight.task.cancelled():
                    flight.task.exception()

    async def follow(self, turn_id, *, after_sequence=0, epoch=None, poll_interval=0.1):
        if not 0.01 <= poll_interval <= 2:
            raise ValueError("Chat polling must remain bounded")
        cursor = after_sequence if epoch in (None, STREAM_EPOCH) else 0
        # Resolve the durable turn before exposing any journal content.
        head = await self.validate_cursor(
            turn_id, after_sequence=after_sequence, epoch=epoch
        )
        if (
            head is not None
            and head.sequence == cursor
            and head.event_type == SEGMENT_END
        ):
            return
        delay = 0.0
        while True:
            frames = await self._replay(turn_id, cursor, delay)
            for index, frame in enumerate(frames):
                cursor = frame.sequence
                if frame.event_type == SEGMENT_END:
                    # A resumed turn can have several committed segments. An
                    # old end marker must not hide a newer segment on reconnect.
                    if index + 1 == len(
                        frames
                    ) and not await self.coordination.replay_stream(
                        turn_id, after_sequence=cursor, limit=1
                    ):
                        return
                    continue
                yield (
                    frame.event_type,
                    {
                        **frame.payload,
                        "sequence": frame.sequence,
                        "epoch": STREAM_EPOCH,
                    },
                )
            # A terminal turn row can commit just before its final frame. Only
            # the committed segment end proves publication has finished.
            delay = 0.0 if frames else poll_interval

    async def sse(self, turn_id, *, after_sequence=0, epoch=None):
        iterator = aiter(
            self.follow(turn_id, after_sequence=after_sequence, epoch=epoch)
        )
        pending = None
        try:
            while True:
                if pending is None:
                    # diagnostic-expected: the result is read below; iterator exhaustion is expected and cleanup joins pending work.
                    pending = asyncio.create_task(anext(iterator))
                done, _ = await asyncio.wait({pending}, timeout=SSE_KEEPALIVE_SECONDS)
                if not done:
                    yield SSE_KEEPALIVE
                    continue
                try:
                    kind, payload = pending.result()
                except StopAsyncIteration:
                    # diagnostic-expected: the committed stream end exhausts the iterator normally.
                    return
                pending = None
                encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                yield f"id: {payload['sequence']}\nevent: {kind}\ndata: {encoded}\n\n".encode()
        finally:

            async def cleanup():
                if pending is not None:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                await iterator.aclose()

            await finish_cleanup(cleanup())
