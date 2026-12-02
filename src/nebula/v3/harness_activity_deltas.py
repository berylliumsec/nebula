"""Cap and join a harness turn's streamed activity fragments before they are saved.

Every yielded event costs one durable activity-ledger insert, made serially by
the turn's consumer. Fragments of one stream are joined into fewer, larger
events, and live command output is bounded per command, so a burst of output
cannot queue hours of inserts ahead of the turn's completion.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .harnesses import HarnessEvent

ACTIVITY_DELTA_FLUSH_SECONDS = 0.1
ACTIVITY_DELTA_FLUSH_CHARS = 16 * 1024
# Streamed fragments that share one durable activity row per flush window.
# Assistant text arrives a few characters per token; one row per token made
# each fragment cost a synchronous ledger insert and a full event envelope.
COALESCED_DELTA_TYPES = frozenset({"message_delta", "output_delta"})
# Live command output kept in the activity ledger per command. Codex hands its
# model the first 64 KiB of a command's output, while a sub-second command can
# stream megabytes that Core would otherwise store fragment by fragment.
HARNESS_COMMAND_OUTPUT_LIMIT = 64 * 1024
HARNESS_COMMAND_OUTPUT_TRUNCATED = (
    "\n[Output truncated: Nebula keeps the first {limit:,} characters.]\n"
)


_DeltaStream = tuple[str, str | None, str | None, str | None, str | None, str | None]


def _delta_stream(event: HarnessEvent) -> _DeltaStream:
    return (
        event.type,
        event.vendor,
        event.item_id,
        event.parent_item_id,
        event.stream,
        event.external_turn_id,
    )


@dataclass
class _UndeliveredDelta:
    """The coalesced fragments a consumer has not received yet, by stream."""

    events: dict[_DeltaStream, HarnessEvent] = field(default_factory=dict)

    def message_text(self) -> str:
        """Answer text still held, in the order its streams started."""

        return "".join(
            event.delta or ""
            for event in self.events.values()
            if event.type == "message_delta"
        )


async def _cap_command_output(
    source: AsyncIterator[HarnessEvent],
) -> AsyncGenerator[HarnessEvent, None]:
    """Keep at most ``HARNESS_COMMAND_OUTPUT_LIMIT`` streamed characters per command.

    The fragment that crosses the limit is cut and ends with one truncation
    note; later output of that command is dropped. Every other event passes
    through unchanged, including the command's own completion.
    """

    kept: dict[tuple[str | None, str | None], int] = {}
    async for event in source:
        if (
            event.type != "output_delta"
            or event.item_kind != "command"
            or not event.delta
        ):
            yield event
            continue
        key = (event.external_turn_id, event.item_id)
        used = kept.get(key, 0)
        if used > HARNESS_COMMAND_OUTPUT_LIMIT:
            continue
        room = HARNESS_COMMAND_OUTPUT_LIMIT - used
        if len(event.delta) <= room:
            kept[key] = used + len(event.delta)
            yield event
            continue
        kept[key] = HARNESS_COMMAND_OUTPUT_LIMIT + 1
        yield event.model_copy(
            update={
                "delta": event.delta[:room]
                + HARNESS_COMMAND_OUTPUT_TRUNCATED.format(
                    limit=HARNESS_COMMAND_OUTPUT_LIMIT
                )
            }
        )


async def _coalesce_activity_deltas(
    source: AsyncIterator[HarnessEvent],
    undelivered: _UndeliveredDelta | None = None,
) -> AsyncGenerator[HarnessEvent, None]:
    """Bound write amplification while keeping live output perceptibly immediate.

    Text and output fragments are joined per stream (item, output stream and
    turn) for at most ``ACTIVITY_DELTA_FLUSH_SECONDS`` or
    ``ACTIVITY_DELTA_FLUSH_CHARS``. Streams are held side by side: parallel
    commands deliver their output interleaved, and joining only consecutive
    fragments of one stream turned each vendor fragment into its own ledger
    write, and the turn's ``turn/completed`` queued behind every one of those
    serial inserts. Any other event
    flushes every held stream first, in the order the streams started, so each
    stream's text and its order relative to other events are unchanged. Held
    fragments stay in ``undelivered`` until yielded, so a consumer that is
    cancelled mid-window can still keep them.
    """

    held = undelivered if undelivered is not None else _UndeliveredDelta()
    held.events.clear()
    iterator = source.__aiter__()
    pending_since = 0.0
    # diagnostic-expected: this iterator-owned task is cancelled and awaited in finally.
    next_event: asyncio.Future[HarnessEvent] | None = asyncio.ensure_future(
        anext(iterator)
    )
    try:
        while next_event is not None:
            timeout: float | None = None
            if held.events:
                timeout = max(
                    0.0,
                    ACTIVITY_DELTA_FLUSH_SECONDS
                    - (asyncio.get_running_loop().time() - pending_since),
                )
            done, _ = await asyncio.wait({next_event}, timeout=timeout)
            if not done:
                while held.events:
                    yield held.events.pop(next(iter(held.events)))
                continue
            try:
                event = next_event.result()
            except (
                StopAsyncIteration
            ):  # diagnostic-expected: normal async iterator exhaustion
                next_event = None
                break
            # diagnostic-expected: this iterator-owned task is cancelled and awaited in finally.
            next_event = asyncio.ensure_future(anext(iterator))
            if event.type not in COALESCED_DELTA_TYPES or not event.delta:
                while held.events:
                    yield held.events.pop(next(iter(held.events)))
                yield event
                continue
            key = _delta_stream(event)
            pending = held.events.get(key)
            if pending is not None:
                joined = pending.model_copy(
                    update={"delta": (pending.delta or "") + event.delta}
                )
                held.events[key] = joined
            else:
                if not held.events:
                    pending_since = asyncio.get_running_loop().time()
                held.events[key] = joined = event
            if len(joined.delta or "") >= ACTIVITY_DELTA_FLUSH_CHARS:
                yield held.events.pop(key)
        while held.events:
            yield held.events.pop(next(iter(held.events)))
    finally:
        if next_event is not None and not next_event.done():
            next_event.cancel()
            with suppress(asyncio.CancelledError, StopAsyncIteration):
                await next_event
        elif next_event is not None and not next_event.cancelled():
            # A consumer that stops after the last event leaves the eager read
            # finished (usually StopAsyncIteration). Retrieve it so the loop
            # never reports it as an unhandled task exception.
            next_event.exception()
