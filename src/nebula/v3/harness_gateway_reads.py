"""Cheap reads for the harness MCP gateway's per-call preflight.

Every Nebula tool a Codex or Claude harness calls through the gateway first
checks that the tool is in the turn's offered catalog, then reads the turn,
its session and its chat turn before the tool runs. In a project worker each
ordinary transaction takes the runtime's exclusive advisory lock, so those
plain reads queued behind every write the worker made and a 1 s command took
about 30 s end to end. The helpers here keep the preflight's reads off that
lock and read each record once per catalog build.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, TypeVar

from .domain import ChatTurn

if TYPE_CHECKING:
    from .domain import HarnessTurn
    from .storage import NebulaStore

_T = TypeVar("_T")


@contextmanager
def gateway_reads(store: NebulaStore) -> Iterator[None]:
    """Run pure gateway reads without the worker's exclusive runtime key.

    Only for code that never writes: a write inside is refused. Outside an
    execution worker it changes nothing.
    """

    with store.database.read_only():
        yield


async def read_only_or_write(
    store: NebulaStore, call: Callable[[], Awaitable[_T]]
) -> _T:
    """Run ``call`` lock-free, and on the writer path again only if it wrote.

    For preflight that normally only reads but can save a first-use snapshot
    (the command-runtime snapshot of a new session, say).
    """

    return await store.database.read_only_or_write(call)


def catalog_chat_turn_reader(
    store: NebulaStore, turn: HarnessTurn | None
) -> Callable[[], Awaitable[ChatTurn]]:
    """``turn``'s chat turn, read at most once per catalog build.

    The catalog asked for it once per core tool spec, each a separate read.
    Call it only for a turn that has a chat turn.
    """

    cached: list[ChatTurn] = []

    async def chat_turn() -> ChatTurn:
        assert turn is not None and turn.chat_turn_id is not None
        if not cached:
            cached.append(await store.get(ChatTurn, turn.chat_turn_id))
        return cached[0]

    return chat_turn
