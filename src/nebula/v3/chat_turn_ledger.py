"""Normalized, append-only provider turn history and deterministic checkpoints."""

from __future__ import annotations

from .async_utils import call_async

from .async_utils import MaybeAsync

import hashlib
import json
import math
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping
from uuid import uuid4

from sqlalchemy import and_, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .context import _reasoning_text, estimate_tokens
from .database import ChatTurnCheckpointRow, ChatTurnStepEventRow, Database
from .domain import ChatTurn, utc_now
from .tool_activity import clipped, lookup_identifiers, result_summary, step_brief
from .tool_results import without_results_api_key

# The checkpoint advances in blocks: once this many steps, or this many
# tokens of them, have left the recent window since the last advance.
CHECKPOINT_STEP_INTERVAL = 16
CHECKPOINT_TOKEN_TRIGGER = 24_000
# Every advance changes the request from the checkpoint on, so the provider
# resends the checkpoint and the recent window uncached. Where cached input
# is much cheaper than uncached, folding less often costs less: the trigger
# grows to the size that balances those rewrites against the cached tokens
# the unfolded steps add (``checkpoint_token_trigger``), up to this ceiling,
# which bounds how long a request may grow between advances.
CHECKPOINT_TOKEN_TRIGGER_CEILING = 96_000
# The receipts' byte bound. It grows with the model's input capacity, from
# this floor to the ceiling: a 1M-token model can hold far more of a long
# turn's index than a 32K one, and the floor is what every model had before.
CHECKPOINT_BYTE_LIMIT = 16 * 1024
CHECKPOINT_BYTE_CEILING = 64 * 1024
# The share of input capacity the receipts may take, and the bytes one
# estimated token stands for (``context.estimate_tokens`` counts 3).
_CHECKPOINT_CAPACITY_SHARE = 0.03
_BYTES_PER_TOKEN = 3
# The floor is 5,400 tokens: most of an 8K model's input, and on a long turn
# the receipts outgrew a small window's capacity by themselves. Below about
# 36,000 tokens of working capacity (where this share reaches the floor) the
# receipts take at most this share of it instead, never less than the
# minimum: about a dozen of the newest receipts, since the oldest successful
# ones go first and failures last.
_SMALL_WINDOW_CHECKPOINT_SHARE = 0.15
CHECKPOINT_MIN_BYTES = 2 * 1024
RECENT_RESPONSE_GROUPS = 8
# A window of eight groups was a window of eight steps until models began
# batching calls. Counted in groups alone, a model that batches five calls
# per response kept about forty steps out of every checkpoint; once they
# outgrew the request they were cleared in place, and what they found never
# reached a receipt. The window still holds eight steps whatever their size
# (one call per response is unchanged), and more only while they fit a share
# of the model's working input capacity, counted as the route is sent them.
RECENT_WINDOW_STEPS = RECENT_RESPONSE_GROUPS
RECENT_WINDOW_CAPACITY_SHARE = 0.25
RECENT_WINDOW_MIN_TOKENS = 2_000
CHECKPOINT_SCHEMA = "nebula.chat-turn-checkpoint/v3"
_CHECKPOINT_STEP_FIELDS = [
    "number",
    "tool_index",
    "state",
    "did",
    "summary",
    "artifacts",
    "failure",
]
_RECEIPT_SUMMARY_CHARS = 200
# A v1 checkpoint, written while failed and denied steps were replayed whole
# on every request, never covered one of them.
_V1_UNCOVERED_STATUSES = frozenset({"failed", "denied"})
# A step still waiting on the operator or a callback is never folded.
PENDING_STATUSES = frozenset({"waiting_approval", "waiting_callback"})
# Replay fields every row of one step repeats: the issuing response's
# reasoning and prose and the call's own signature. The step's first row keeps
# them; a later row that repeats them verbatim names that row
# (``replay_from``).
SHARED_REPLAY_FIELDS = ("reasoning_state", "response_text", "provider_metadata")
_REPLAY_FROM = "replay_from"
_FAILURE_SCHEMA = "nebula.tool-failure/v1"
_RESTART_UNKNOWN_SCHEMA = "nebula.restart-uncertain/v1"
# Turns whose folded history one ledger keeps in memory. A routing step reads
# its turn's history several times; the rows it already folded never change.
HISTORY_CACHE_TURNS = 16


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")


def _token_estimate(value: Any) -> int:
    """Tokens ``value`` costs as JSON, counted as every request estimate is."""

    return estimate_tokens(_canonical(value).decode("utf-8"))


def _group_wire_tokens(entries: list[dict[str, Any]]) -> int:
    """What one response group costs a request, as the route is sent it.

    Its prose and its reasoning once, whatever number of calls it made, then
    each call and its result (``context.replay_wire_form``). The ledger
    copies a group's reasoning into every call's row and keeps it in two
    fields, so counting the rows as stored overcounted a reasoning batch
    several times over and would have folded it far too early.
    """

    first = entries[0]
    state = first.get("reasoning_state")
    form: dict[str, Any] = {
        "calls": [
            {"name": entry.get("name"), "arguments": entry.get("arguments")}
            for entry in entries
        ],
        "results": [entry.get("provider_result") for entry in entries],
    }
    if isinstance(first.get("response_text"), str):
        form["text"] = first["response_text"]
    if isinstance(state, dict):
        form["reasoning"] = _reasoning_text(state)
    return _token_estimate(form)


def checkpoint_token_trigger(
    rewrite_tokens: int, step_tokens: float, cache_discount: float | None
) -> int:
    """Unfolded tokens that advance the checkpoint, for the route's prices.

    An advance resends ``rewrite_tokens`` (the advanced checkpoint and the
    recent window) uncached; between advances, each step resends the unfolded
    steps from the cache, about half the trigger on average. Both are counted
    as the route is sent them. With uncached input
    ``cache_discount`` times the cached price and ``step_tokens`` added per
    step, the cost per step is lowest at sqrt(2 * rewrite * step * discount).
    Never below ``CHECKPOINT_TOKEN_TRIGGER``, which suits a route without a
    cache discount, nor above ``CHECKPOINT_TOKEN_TRIGGER_CEILING``.
    """

    if (
        cache_discount is None
        or cache_discount <= 1
        or rewrite_tokens <= 0
        or step_tokens <= 0
    ):
        return CHECKPOINT_TOKEN_TRIGGER
    balanced = math.sqrt(2 * rewrite_tokens * step_tokens * cache_discount)
    return int(
        min(CHECKPOINT_TOKEN_TRIGGER_CEILING, max(CHECKPOINT_TOKEN_TRIGGER, balanced))
    )


def _receipt(item: dict[str, Any], tool_index: int) -> list[Any]:
    """One folded step's checkpoint receipt (``CHECKPOINT_STEP_FIELDS``)."""

    receipt: list[Any] = [
        _step(item),
        tool_index,
        str(item.get("status") or "complete")[:40],
    ]
    # What the call acted on, beside what came of it: a receipt that
    # says only "completed" cannot tell the model which file it read.
    brief = step_brief(item.get("arguments"))
    outcome = result_summary(item.get("result_summary"), _RECEIPT_SUMMARY_CHARS)
    # A folded lookup keeps what it found, so its receipt still answers.
    found = lookup_identifiers(
        item.get("name"), item.get("arguments"), item.get("provider_result")
    )
    if found:
        outcome = clipped(
            "; ".join(part for part in (outcome, "found " + ", ".join(found)) if part),
            _RECEIPT_SUMMARY_CHARS,
        )
    references = [
        str(ref.get("artifact_id"))[:120]
        for ref in item.get("artifacts") or []
        if isinstance(ref, dict) and ref.get("artifact_id")
    ][:8]
    if item.get("result_artifact_id"):
        references.insert(0, str(item["result_artifact_id"])[:120])
    failure = _failure_facts(item)
    # Only a recorded problem repeats the summary; an entry with
    # neither (a step left running) must not match on two Nones.
    if (
        failure
        and "problem" in failure
        and failure["problem"] == item.get("result_summary")
    ):
        del failure["problem"]
    # Trailing fields are left off; an empty placeholder keeps the
    # position of a later one.
    trailing: list[Any] = [brief, outcome, references, failure]
    while trailing and not trailing[-1]:
        trailing.pop()
    receipt.extend(
        value if value else ([] if index == 2 else "")
        for index, value in enumerate(trailing)
    )
    return receipt


def _advanced_checkpoint_tokens(
    checkpoint: TurnCheckpoint | None,
    entries: list[dict[str, Any]],
    byte_limit: int,
) -> int:
    """The checkpoint an advance now would send, in estimated tokens.

    An advance resends the new checkpoint, not the one it replaces: that one
    plus a receipt for each step it folds, the receipts bounded by
    ``byte_limit`` and the working notes it carries outside that bound.
    Before the first advance there is no checkpoint, yet the advance sends
    one. Never below the current checkpoint.
    """

    current = checkpoint.token_estimate if checkpoint is not None else 0
    tools = set(checkpoint.summary.get("tools") or []) if checkpoint else set()
    added = 0
    for entry in entries:
        tool = str(entry.get("name") or "unknown")[:80]
        if tool not in tools:
            tools.add(tool)
            added += _token_estimate(tool)
        added += _token_estimate(_receipt(entry, len(tools) - 1))
    notes = checkpoint.summary.get("working_notes") if checkpoint else None
    bound = math.ceil(byte_limit / _BYTES_PER_TOKEN) + (
        _token_estimate(notes) if notes else 0
    )
    return max(current, min(bound, current + added))


def _wire_tokens(
    entries: list[dict[str, Any]], group: Callable[[dict[str, Any]], str]
) -> int:
    """``entries`` as the route is sent them, one response group at a time."""

    members: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        members.setdefault(group(entry), []).append(entry)
    return sum(_group_wire_tokens(batch) for batch in members.values())


def recent_window_tokens(input_capacity: int) -> int:
    """The recent window's token bound for a working input capacity.

    Callers pass ``ContextLimits.working_input_capacity``: past the working
    ceiling a larger window buys a larger recent window no more than it
    buys a larger request.
    """

    return max(
        RECENT_WINDOW_MIN_TOKENS,
        int(input_capacity * RECENT_WINDOW_CAPACITY_SHARE),
    )


def checkpoint_byte_limit(input_capacity: int) -> int:
    """The receipts' byte bound for a model with ``input_capacity`` tokens.

    3% of the capacity between ``CHECKPOINT_BYTE_LIMIT`` and
    ``CHECKPOINT_BYTE_CEILING``, and never more than 15% of it, down to
    ``CHECKPOINT_MIN_BYTES``.
    """

    scaled = int(input_capacity * _CHECKPOINT_CAPACITY_SHARE) * _BYTES_PER_TOKEN
    limit = max(CHECKPOINT_BYTE_LIMIT, min(CHECKPOINT_BYTE_CEILING, scaled))
    small = int(input_capacity * _SMALL_WINDOW_CHECKPOINT_SHARE) * _BYTES_PER_TOKEN
    return max(CHECKPOINT_MIN_BYTES, min(limit, small))


def _without_callback_key(entry: dict[str, Any]) -> dict[str, Any]:
    """``entry`` without the callback key its waiting receipt once carried.

    Rows recorded before the key left the receipt keep it at rest; neither
    the model, the operator's tool card nor any API reads it back.
    """

    result = entry.get("provider_result")
    scrubbed = without_results_api_key(result)
    return entry if scrubbed is result else {**entry, "provider_result": scrubbed}


def _event_type(entry: dict[str, Any]) -> str:
    return str(entry.get("status") or "recorded")[:80]


def _step(entry: Mapping[str, Any]) -> int:
    return int(entry.get("step", 0))


def _step_ranges(steps: Iterable[int]) -> list[list[int]]:
    """``steps`` as sorted, inclusive ``[first, last]`` runs."""

    ranges: list[list[int]] = []
    for step in sorted(set(steps)):
        if ranges and ranges[-1][1] == step - 1:
            ranges[-1][1] = step
        else:
            ranges.append([step, step])
    return ranges


def _decoded(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    try:
        decoded = json.loads(value)
    except (
        json.JSONDecodeError
    ):  # diagnostic-expected: a legacy result has no failure facts to fold
        return None
    return decoded if isinstance(decoded, dict) else None


def _failure_facts(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    """What a folded failure still tells the model, without its output.

    The arguments digest identifies the exact call that failed; the rest is
    Core's own classification from the failure envelope (never tool text),
    so the model can tell a correctable input from an effect it must not
    repeat.
    """

    if str(entry.get("status") or "complete") == "complete":
        return None
    facts: dict[str, Any] = {
        "arguments_sha256": hashlib.sha256(
            _canonical(entry.get("arguments") or {})
        ).hexdigest()[:16]
    }
    result = _decoded(entry.get("provider_result")) or {}
    if result.get("schema") == _FAILURE_SCHEMA:
        for key in ("category", "problem", "invalid_input", "side_effects"):
            value = result.get(key)
            if isinstance(value, str) and value:
                facts[key] = value[:120]
        if isinstance(result.get("retry_safe"), bool):
            facts["retry_safe"] = result["retry_safe"]
    if (
        entry.get("recovered_from_restart_unknown") is True
        or result.get("schema") == _RESTART_UNKNOWN_SCHEMA
        # A step folded while still marked running never recorded how it
        # ended, so its effect is as uncertain as a restart-unknown one.
        or entry.get("status") == "running"
    ):
        facts.update(
            {
                "category": "outcome_unknown",
                "side_effects": "unknown",
                "retry_safe": False,
            }
        )
    return facts


def _copied(value: Any) -> Any:
    """A private copy of decoded JSON, so a caller cannot alter the cache."""

    if isinstance(value, dict):
        return {key: _copied(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_copied(item) for item in value]
    return value


@dataclass
class _FoldedHistory:
    """The latest row per step for one turn, through ``through_sequence``."""

    through_sequence: int = 0
    latest: dict[int, tuple[int, dict[str, Any]]] = field(default_factory=dict)


@dataclass(frozen=True)
class TurnCheckpoint:
    through_step: int
    summary: dict[str, Any]
    digest: str
    token_estimate: int

    def covers(self, entry: Mapping[str, Any]) -> bool:
        """Whether ``entry`` is folded into this checkpoint rather than replayed."""

        step = _step(entry)
        ranges = self.summary.get("covered_steps")
        if isinstance(ranges, list):
            return any(
                isinstance(item, list)
                and len(item) == 2
                and isinstance(item[0], int)
                and isinstance(item[1], int)
                and item[0] <= step <= item[1]
                for item in ranges
            )
        # v1: every step through the boundary except the ones it replayed.
        return step <= self.through_step and entry.get("status") not in (
            PENDING_STATUSES | _V1_UNCOVERED_STATUSES
        )


class ChatTurnLedger:
    """Single storage boundary for provider-visible tool history.

    Each row carries the complete latest projection of one step. Updating a
    paused step appends a new row; folding by step therefore reconstructs the
    authoritative history without mutating earlier evidence.
    """

    def __init__(self, database: Database) -> None:
        self.database = database
        self._folded: OrderedDict[str, _FoldedHistory] = OrderedDict()
        self._folded_lock = threading.Lock()

    async def _rows(self, turn_id: str) -> list[ChatTurnStepEventRow]:
        async with self.database.session() as session:
            return list(
                (
                    await session.scalars(
                        select(ChatTurnStepEventRow)
                        .where(ChatTurnStepEventRow.turn_id == turn_id)
                        .order_by(ChatTurnStepEventRow.sequence)
                    )
                )
            )

    async def has_events(self, turn_id: str) -> bool:
        async with self.database.session() as session:
            return bool(
                (
                    await session.scalar(
                        select(func.count())
                        .select_from(ChatTurnStepEventRow)
                        .where(ChatTurnStepEventRow.turn_id == turn_id)
                    )
                )
            )

    async def next_provider_group(self, turn_id: str) -> int:
        """Ordinal for the turn's next routing response, counted from 1.

        Steps carry it in ``provider_group``, so the ledger groups the calls
        one provider response issued, across pauses and restarts.
        """

        async with self.database.session() as session:
            return (
                int(
                    (
                        await session.scalar(
                            select(
                                func.coalesce(
                                    func.max(ChatTurnStepEventRow.provider_group), 0
                                )
                            ).where(ChatTurnStepEventRow.turn_id == turn_id)
                        )
                    )
                    or 0
                )
                + 1
            )

    async def import_legacy(self, turn: ChatTurn) -> None:
        if not turn.tool_history or (await self.has_events(turn.id)):
            return
        for entry in turn.tool_history:
            if isinstance(entry, dict):
                (
                    await self.append(
                        turn.id,
                        entry,
                        idempotency_key=f"legacy:{int(entry.get('step', 0))}:0",
                        event_type="legacy_imported",
                    )
                )

    @staticmethod
    async def _stored_payload(
        session: AsyncSession, turn_id: str, step: int, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """``payload`` without the replay state its step already holds.

        A step is recorded as an intent before the broker runs it and again
        with its result, and both carry the issuing response's reasoning.
        The first copy is kept; a later row that repeats it names that row,
        so the reasoning is stored once however often the step changes.
        """

        payload.pop(_REPLAY_FROM, None)
        shared = {
            field: payload[field] for field in SHARED_REPLAY_FIELDS if field in payload
        }
        if not shared:
            return payload
        holder = await session.scalar(
            select(ChatTurnStepEventRow)
            .where(
                ChatTurnStepEventRow.turn_id == turn_id,
                ChatTurnStepEventRow.step == step,
            )
            .order_by(ChatTurnStepEventRow.sequence.desc())
            .limit(1)
        )
        reference = holder.payload.get(_REPLAY_FROM) if holder is not None else None
        if isinstance(reference, int) and not isinstance(reference, bool):
            holder = await session.scalar(
                select(ChatTurnStepEventRow).where(
                    ChatTurnStepEventRow.turn_id == turn_id,
                    ChatTurnStepEventRow.sequence == reference,
                )
            )
        if holder is None:
            return payload
        held = {
            field: holder.payload[field]
            for field in SHARED_REPLAY_FIELDS
            if field in holder.payload
        }
        if held != shared:
            return payload
        stored = {
            key: value
            for key, value in payload.items()
            if key not in SHARED_REPLAY_FIELDS
        }
        stored[_REPLAY_FROM] = holder.sequence
        return stored

    @staticmethod
    def _resolved(
        payload: Mapping[str, Any], rows: Mapping[int, ChatTurnStepEventRow]
    ) -> dict[str, Any]:
        """A stored row as the step entry it records, shared replay state included."""

        entry = dict(payload)
        reference = entry.pop(_REPLAY_FROM, None)
        holder = rows.get(reference) if isinstance(reference, int) else None
        if holder is not None:
            for field in SHARED_REPLAY_FIELDS:
                if field in holder.payload and field not in entry:
                    entry[field] = holder.payload[field]
        return _without_callback_key(entry)

    async def _lock_turn(self, session: AsyncSession, turn_id: str) -> None:
        """Serialize sequence/checkpoint decisions across newly yielding writers."""
        connection = await session.connection()
        if connection.dialect.name == "postgresql":
            await session.execute(
                text(
                    "SELECT pg_advisory_xact_lock(hashtext('nebula:turn-ledger'), hashtext(:turn_id))"
                ),
                {"turn_id": turn_id},
            )
        elif connection.dialect.name == "sqlite":
            raw = await connection.get_raw_connection()
            assert raw.driver_connection is not None
            if not raw.driver_connection.in_transaction:
                await session.execute(text("BEGIN IMMEDIATE"))

    async def append(
        self,
        turn_id: str,
        entry: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        event_type: str | None = None,
    ) -> int:
        entry = _without_callback_key(entry)
        step = int(entry.get("step", 0))
        # Serialised once, before the session opens: in a worker the session
        # holds the runtime's writer key, and an entry carries its tool result.
        canonical = _canonical(entry)
        key = idempotency_key or (
            f"step:{step}:{event_type or _event_type(entry)}:"
            f"{hashlib.sha256(canonical).hexdigest()[:24]}"
        )
        stored = json.loads(canonical)
        async with self.database.session() as session:
            await self._lock_turn(session, turn_id)
            existing = await session.scalar(
                select(ChatTurnStepEventRow).where(
                    ChatTurnStepEventRow.turn_id == turn_id,
                    ChatTurnStepEventRow.idempotency_key == key,
                )
            )
            if existing is not None:
                return existing.sequence
            sequence = (
                int(
                    (
                        await session.scalar(
                            select(
                                func.coalesce(
                                    func.max(ChatTurnStepEventRow.sequence), 0
                                )
                            ).where(ChatTurnStepEventRow.turn_id == turn_id)
                        )
                    )
                    or 0
                )
                + 1
            )
            row = ChatTurnStepEventRow(
                id=str(uuid4()),
                turn_id=turn_id,
                sequence=sequence,
                step=step,
                provider_group=(
                    int(entry["provider_group"])
                    if isinstance(entry.get("provider_group"), int)
                    else None
                ),
                event_type=(event_type or _event_type(entry)),
                tool_call_id=(
                    str(entry["tool_call_id"]) if entry.get("tool_call_id") else None
                ),
                payload=(await self._stored_payload(session, turn_id, step, stored)),
                occurred_at=utc_now(),
                idempotency_key=key,
            )
            session.add(row)
            try:
                (await session.flush())
            except IntegrityError:
                # Another callback may have appended the identical transition.
                (await session.rollback())
                async with self.database.session() as retry:
                    winner = await retry.scalar(
                        select(ChatTurnStepEventRow).where(
                            ChatTurnStepEventRow.turn_id == turn_id,
                            ChatTurnStepEventRow.idempotency_key == key,
                        )
                    )
                    if winner is None:
                        raise
                    return winner.sequence
            return sequence

    async def _rows_after(
        self, turn_id: str, sequence: int
    ) -> list[tuple[int, int, Any]]:
        with self.database.read_only():
            async with self.database.session() as session:
                rows = await session.execute(
                    select(
                        ChatTurnStepEventRow.sequence,
                        ChatTurnStepEventRow.step,
                        ChatTurnStepEventRow.payload,
                    )
                    .where(
                        ChatTurnStepEventRow.turn_id == turn_id,
                        ChatTurnStepEventRow.sequence > sequence,
                    )
                    .order_by(ChatTurnStepEventRow.sequence)
                )
                return [(row.sequence, row.step, row.payload) for row in rows]

    async def history(self, turn: ChatTurn) -> list[dict[str, Any]]:
        """The latest projection of every step, in the order it was recorded.

        Rows are append-only and their sequences commit in order, so a fold
        already read stays valid: each call reads only the rows after it.
        """

        return (await self.history_snapshot(turn))[1]

    async def history_snapshot(
        self, turn: ChatTurn
    ) -> tuple[int, list[dict[str, Any]]]:
        """Return one consistent folded history and its committed watermark."""

        with self._folded_lock:
            cached = self._folded.get(turn.id)
            if cached is not None:
                self._folded.move_to_end(turn.id)
            folded = (
                _FoldedHistory(cached.through_sequence, dict(cached.latest))
                if cached is not None
                else _FoldedHistory()
            )
        rows = await self._rows_after(turn.id, folded.through_sequence)
        if not rows and not folded.latest:
            return 0, [
                _without_callback_key(dict(item))
                for item in turn.tool_history
                if isinstance(item, dict)
            ]
        read = {sequence: payload for sequence, _, payload in rows}
        for sequence, step, payload in rows:
            entry = dict(payload)
            reference = entry.pop(_REPLAY_FROM, None)
            if isinstance(reference, int) and not isinstance(reference, bool):
                # The shared replay state is held by an earlier row of the
                # same step: in this read, or already folded into the step.
                held: Mapping[str, Any] | None = (
                    read[reference]
                    if reference in read
                    else folded.latest[step][1]
                    if step in folded.latest
                    else (await self._payload_at(turn.id, reference))
                )
                for name in SHARED_REPLAY_FIELDS:
                    if held is not None and name in held and name not in entry:
                        entry[name] = held[name]
            folded.latest[step] = (sequence, _without_callback_key(entry))
            folded.through_sequence = max(folded.through_sequence, sequence)
        if rows:
            with self._folded_lock:
                current = self._folded.get(turn.id)
                if (
                    current is None
                    or current.through_sequence <= folded.through_sequence
                ):
                    self._folded[turn.id] = folded
                    self._folded.move_to_end(turn.id)
                while len(self._folded) > HISTORY_CACHE_TURNS:
                    self._folded.popitem(last=False)
        return folded.through_sequence, [
            _copied(entry)
            for _, entry in sorted(folded.latest.values(), key=lambda item: item[0])
        ]

    async def latest_sequence(self, turn_id: str) -> int:
        """The committed projection watermark, without trusting a turn snapshot."""

        async with self.database.session() as session:
            return int(
                await session.scalar(
                    select(
                        func.coalesce(func.max(ChatTurnStepEventRow.sequence), 0)
                    ).where(ChatTurnStepEventRow.turn_id == turn_id)
                )
                or 0
            )

    async def _payload_at(self, turn_id: str, sequence: int) -> dict[str, Any] | None:
        with self.database.read_only():
            async with self.database.session() as session:
                row = await session.scalar(
                    select(ChatTurnStepEventRow).where(
                        ChatTurnStepEventRow.turn_id == turn_id,
                        ChatTurnStepEventRow.sequence == sequence,
                    )
                )
                return dict(row.payload) if row is not None else None

    async def event(self, turn_id: str, idempotency_key: str) -> dict[str, Any] | None:
        """The step entry one row recorded, shared replay state included."""

        async with self.database.session() as session:
            row = await session.scalar(
                select(ChatTurnStepEventRow).where(
                    ChatTurnStepEventRow.turn_id == turn_id,
                    ChatTurnStepEventRow.idempotency_key == idempotency_key,
                )
            )
            if row is None:
                return None
            reference = row.payload.get(_REPLAY_FROM)
            holder = (
                (
                    await session.scalar(
                        select(ChatTurnStepEventRow).where(
                            ChatTurnStepEventRow.turn_id == turn_id,
                            ChatTurnStepEventRow.sequence == reference,
                        )
                    )
                )
                if isinstance(reference, int) and not isinstance(reference, bool)
                else None
            )
            rows = {holder.sequence: holder} if holder is not None else {}
            return self._resolved(row.payload, rows)

    async def tail(
        self, turn_id: str, count: int
    ) -> tuple[int, list[dict[str, Any]]] | None:
        """The step count and last ``count`` steps of ``history``, read
        without the rest; None when the turn has no ledger rows."""

        async with self.database.session() as session:
            steps = list(
                (
                    await session.scalars(
                        select(ChatTurnStepEventRow.step)
                        .where(ChatTurnStepEventRow.turn_id == turn_id)
                        .distinct()
                        .order_by(ChatTurnStepEventRow.step.desc())
                        .limit(count)
                    )
                )
            )
            if not steps:
                return None
            rows = list(
                (
                    await session.scalars(
                        select(ChatTurnStepEventRow)
                        .where(
                            ChatTurnStepEventRow.turn_id == turn_id,
                            ChatTurnStepEventRow.step >= min(steps),
                        )
                        .order_by(ChatTurnStepEventRow.sequence)
                    )
                )
            )
        # A row naming its step's first row for shared replay state finds it
        # here: that row belongs to the same step.
        by_sequence = {row.sequence: row for row in rows}
        latest: dict[int, ChatTurnStepEventRow] = {}
        for row in rows:
            latest[row.step] = row
        return max(steps) + 1, [
            self._resolved(row.payload, by_sequence)
            for row in sorted(latest.values(), key=lambda row: row.sequence)
        ]

    async def tails(
        self, turn_ids: Iterable[str], count: int
    ) -> dict[str, tuple[int, list[dict[str, Any]]]]:
        """``tail`` of each turn, by turn, read in one query per 500 turns.

        A turn with no ledger rows is left out, where ``tail`` returns None.
        """

        ids = sorted({turn_id for turn_id in turn_ids if turn_id})
        found: dict[str, tuple[int, list[dict[str, Any]]]] = {}
        if not ids or count < 1:
            return found
        turn, step = ChatTurnStepEventRow.turn_id, ChatTurnStepEventRow.step
        grouped: dict[str, tuple[int, list[ChatTurnStepEventRow]]] = {}
        async with self.database.session() as session:
            for start in range(0, len(ids), 500):
                # Each turn's last ``count`` distinct steps, as ``tail`` reads
                # them one turn at a time.
                ranked = (
                    select(
                        turn.label("turn_id"),
                        step.label("step"),
                        func.dense_rank()
                        .over(partition_by=turn, order_by=step.desc())
                        .label("rank"),
                    )
                    .where(turn.in_(ids[start : start + 500]))
                    .subquery()
                )
                bounds = (
                    select(
                        ranked.c.turn_id,
                        func.min(ranked.c.step).label("low"),
                        func.max(ranked.c.step).label("high"),
                    )
                    .where(ranked.c.rank <= count)
                    .group_by(ranked.c.turn_id)
                    .subquery()
                )
                for row, high in await session.execute(
                    select(ChatTurnStepEventRow, bounds.c.high)
                    .join(
                        bounds,
                        and_(turn == bounds.c.turn_id, step >= bounds.c.low),
                    )
                    .order_by(turn, ChatTurnStepEventRow.sequence)
                ):
                    grouped.setdefault(row.turn_id, (int(high), []))[1].append(row)
        for turn_id, (high, rows) in grouped.items():
            by_sequence = {row.sequence: row for row in rows}
            latest: dict[int, ChatTurnStepEventRow] = {}
            for row in rows:
                latest[row.step] = row
            found[turn_id] = (
                high + 1,
                [
                    self._resolved(row.payload, by_sequence)
                    for row in sorted(latest.values(), key=lambda row: row.sequence)
                ],
            )
        return found

    async def tool_call_ids(self, turn: ChatTurn) -> list[str]:
        ids = [
            str(entry["tool_call_id"])
            for entry in (await self.history(turn))
            if entry.get("tool_call_id")
        ]
        if turn.tool_call_ids and not (await self.has_events(turn.id)):
            # A turn from before the ledger kept its calls in this list.
            return list(dict.fromkeys([*turn.tool_call_ids, *ids]))
        return ids

    async def latest_checkpoint(self, turn_id: str) -> TurnCheckpoint | None:
        async with self.database.session() as session:
            row = await session.scalar(
                select(ChatTurnCheckpointRow)
                .where(ChatTurnCheckpointRow.turn_id == turn_id)
                .order_by(ChatTurnCheckpointRow.through_step.desc())
                .limit(1)
            )
            if row is None:
                return None
            return TurnCheckpoint(
                through_step=row.through_step,
                summary=dict(row.summary),
                digest=row.digest,
                token_estimate=row.token_estimate,
            )

    @classmethod
    def _recent_groups(
        cls,
        history: list[dict[str, Any]],
        recent_groups: int,
        recent_tokens: int | None,
        min_groups: int = 1,
    ) -> set[str]:
        """The response groups the recent window keeps whole.

        At most ``recent_groups`` of them, newest first. With
        ``recent_tokens``, a group that would take the window past
        ``RECENT_WINDOW_STEPS`` steps is kept only while the whole window
        fits the token bound; the newest ``min_groups`` are kept whatever
        their size, since they are what the model is deciding on.
        """

        if recent_groups <= 0:
            return set()
        members: dict[str, list[dict[str, Any]]] = {}
        for entry in history:
            members.setdefault(cls._group(entry), []).append(entry)
        kept: set[str] = set()
        steps = 0
        used = 0
        for group in reversed(list(members)):
            if len(kept) >= recent_groups:
                break
            if recent_tokens is not None:
                size = _group_wire_tokens(members[group])
                if (
                    len(kept) >= min_groups
                    and steps + len(members[group]) > RECENT_WINDOW_STEPS
                    and used + size > recent_tokens
                ):
                    break
                used += size
            steps += len(members[group])
            kept.add(group)
        return kept

    @staticmethod
    def _group(entry: dict[str, Any]) -> str:
        return str(
            entry.get("response_group")
            or entry.get("provider_group")
            or f"step:{entry.get('step', 0)}"
        )

    async def compacted_history(
        self,
        turn: ChatTurn,
        *,
        advance: bool = False,
        byte_limit: int = CHECKPOINT_BYTE_LIMIT,
        working_notes: (MaybeAsync[[], dict[str, Any] | None] | None) = None,
        recent_groups: int = RECENT_RESPONSE_GROUPS,
        recent_tokens: int | None = None,
        min_groups: int = 1,
        cache_discount: float | None = None,
    ) -> tuple[TurnCheckpoint | None, list[dict[str, Any]]]:
        """The turn's checkpoint and the entries replayed whole after it.

        Every step outside the latest ``RECENT_RESPONSE_GROUPS`` response
        groups, failed and denied ones included, can be folded into compact
        receipts; only a step still waiting stays whole. The checkpoint
        advances in blocks, when ``CHECKPOINT_STEP_INTERVAL`` steps or
        ``CHECKPOINT_TOKEN_TRIGGER`` tokens of them are left unfolded, or
        when ``advance`` asks because the request outgrew its target. Between
        advances the checkpoint and every replayed entry stay byte-identical,
        so each request extends the one before it and a provider's prefix
        cache keeps serving all but the newest step.

        A checkpoint that advances bounds its receipts by ``byte_limit`` and
        carries the session's working notes as ``working_notes`` returns them
        then: a folded ``notes.write`` call no longer replays its content.

        An advance with fewer ``recent_groups`` folds deeper, for a request
        that no longer fits even with every result cleared. Coverage only
        grows: later calls with the default window keep replaying just what
        the deeper checkpoint left out.

        ``recent_tokens`` (``recent_window_tokens``) bounds a window of
        batched calls: past ``RECENT_WINDOW_STEPS`` steps, whole groups are
        kept newest first only while they fit it, never fewer than the
        newest ``min_groups`` (those the model has not seen yet). It only decides which steps may fold; they still fold in
        blocks, so the prefix stays stable between advances.

        ``cache_discount`` (how many times cheaper the route bills cached
        input) raises both block sizes in step (``checkpoint_token_trigger``):
        on a route with cheap cache reads, an advance's uncached rewrite costs
        more than replaying a few more steps from the cache. There the
        unfolded steps are counted as the route is sent them, as the trigger
        is, which only ever folds later than counting them as stored.
        """

        history = await self.history(turn)
        if not history:
            return None, []
        keep_groups = self._recent_groups(
            history, recent_groups, recent_tokens, min_groups
        )
        fold = [
            entry
            for entry in history
            if self._group(entry) not in keep_groups
            and entry.get("status") not in PENDING_STATUSES
        ]
        checkpoint = await self.latest_checkpoint(turn.id)
        uncheckpointed = [
            entry
            for entry in fold
            if checkpoint is None or not checkpoint.covers(entry)
        ]
        token_trigger, step_interval = (
            CHECKPOINT_TOKEN_TRIGGER,
            CHECKPOINT_STEP_INTERVAL,
        )
        # The balanced trigger is in tokens as the route is sent them, so the
        # unfolded steps are counted that way too. As stored, every call of a
        # batch repeats its response's reasoning, in more than one field,
        # beside bookkeeping the route never sees: counted so, a turn folded
        # well before the balance.
        as_sent = False
        if cache_discount is not None and uncheckpointed and not advance:
            kept = [entry for entry in history if self._group(entry) in keep_groups]
            window = _wire_tokens(kept, self._group)
            # An advance resends everything from the checkpoint on uncached:
            # the checkpoint as it advances, then the recent window.
            rewrite = window + _advanced_checkpoint_tokens(
                checkpoint, uncheckpointed, byte_limit
            )
            token_trigger = checkpoint_token_trigger(
                rewrite, window / max(1, len(keep_groups)), cache_discount
            )
            step_interval = math.ceil(
                CHECKPOINT_STEP_INTERVAL * token_trigger / CHECKPOINT_TOKEN_TRIGGER
            )
            as_sent = cache_discount > 1
        should_checkpoint = bool(uncheckpointed) and (
            advance
            or len(uncheckpointed) >= step_interval
            or (
                _wire_tokens(uncheckpointed, self._group)
                if as_sent
                else _token_estimate(uncheckpointed)
            )
            >= token_trigger
        )
        if should_checkpoint:
            checkpoint = await self._write_checkpoint(
                turn.id,
                fold,
                byte_limit=byte_limit,
                notes=await call_async(working_notes)
                if working_notes is not None
                else None,
            )
        if checkpoint is None:
            return None, history
        return checkpoint, [entry for entry in history if not checkpoint.covers(entry)]

    async def _write_checkpoint(
        self,
        turn_id: str,
        entries: Iterable[dict[str, Any]],
        *,
        byte_limit: int = CHECKPOINT_BYTE_LIMIT,
        notes: dict[str, Any] | None = None,
    ) -> TurnCheckpoint:
        entries = list(entries)
        through_step = max(_step(item) for item in entries)
        tools: list[str] = []
        steps: list[list[Any]] = []
        for item in entries:
            tool = str(item.get("name") or "unknown")[:80]
            if tool not in tools:
                tools.append(tool)
            steps.append(_receipt(item, tools.index(tool)))
        digest = hashlib.sha256(_canonical(entries)).hexdigest()
        summary: dict[str, Any] = {
            "schema": CHECKPOINT_SCHEMA,
            "through_step": through_step,
            "covered_steps": _step_ranges(_step(item) for item in entries),
            "step_count": len(steps),
            "tools": tools,
            "step_fields": list(_CHECKPOINT_STEP_FIELDS),
            "steps": steps,
            "integrity_sha256": digest,
            "note": (
                "Each receipt says what its step acted on and how it ended. "
                "Full outputs remain readable with tool_output.read through "
                "their artifact references. A failure's arguments_sha256 "
                "identifies the exact arguments that failed."
            ),
        }
        # Over the bound, the oldest successful receipts go first: a failure
        # is what the model must not repeat blindly.
        excess = len(_canonical(summary)) - byte_limit
        if excess > 0:
            failed = len(_CHECKPOINT_STEP_FIELDS)
            order = [i for i, item in enumerate(steps) if len(item) < failed] + [
                i for i, item in enumerate(steps) if len(item) == failed
            ]
            # The count that replaces the dropped receipts costs a few bytes.
            excess += len(f',"omitted_steps":{len(steps)}')
            dropped: set[int] = set()
            for index in order:
                if excess <= 0:
                    break
                dropped.add(index)
                excess -= len(_canonical(steps[index])) + 1
            summary["steps"] = [
                item for index, item in enumerate(steps) if index not in dropped
            ]
            summary["omitted_steps"] = len(dropped)
        if notes and notes.get("content"):
            # The notes are bounded by their own tool, outside the receipts'
            # bound: dropping receipts to make room for them would trade one
            # memory for the other.
            summary["working_notes"] = dict(notes)
        token_estimate = _token_estimate(summary)
        checkpoint = TurnCheckpoint(through_step, summary, digest, token_estimate)
        async with self.database.session() as session:
            await self._lock_turn(session, turn_id)
            exists = await session.scalar(
                select(ChatTurnCheckpointRow).where(
                    ChatTurnCheckpointRow.turn_id == turn_id,
                    ChatTurnCheckpointRow.through_step == through_step,
                )
            )
            if exists is not None:
                # The boundary is already recorded; replay keeps using that
                # record so every request after it stays identical.
                return TurnCheckpoint(
                    through_step=exists.through_step,
                    summary=dict(exists.summary),
                    digest=exists.digest,
                    token_estimate=exists.token_estimate,
                )
            session.add(
                ChatTurnCheckpointRow(
                    id=str(uuid4()),
                    turn_id=turn_id,
                    through_step=through_step,
                    summary=summary,
                    digest=digest,
                    token_estimate=token_estimate,
                    created_at=utc_now(),
                )
            )
        return checkpoint


async def turn_history(database: Database, turn: ChatTurn) -> list[dict[str, Any]]:
    """Compatibility helper for readers outside ChatService."""

    return await ChatTurnLedger(database).history(turn)
