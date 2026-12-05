"""Where a chat turn's wall clock went, derived from what Core already saves.

A turn's elapsed time splits into the time it waited for capacity, the time
the model took, the time its tools (or a harness's commands) ran, the time it
waited for an operator approval, and the rest: Core's own context assembly,
saving and routing. Every part is a union of intervals clipped to the turn, so
parallel tool calls and overlapping commands are counted once. The rest is
what is left of the elapsed time after the measured parts; it is never
negative.

The functions here are pure: callers read the turn, its work steps, tool
calls and harness activity, and pass them in.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Literal, Mapping, Sequence

from pydantic import Field

from .domain import NebulaModel

TURN_TIMING_SCHEMA = "nebula.turn-timing/v1"
# The metadata key a completed answer keeps its final provider request's
# timing under, for a tool-free turn whose model call has no work step.
ANSWER_TIMING_KEY = "answer_timing"
# Harness item kinds whose duration is the harness running something, as
# opposed to the vendor model thinking or writing.
HARNESS_COMMAND_KINDS = frozenset(
    {
        "command",
        "file_change",
        "tool",
        "web_search",
        "browser",
        "image",
        "skill",
        "subagent",
        "hook",
    }
)

Interval = tuple[datetime, datetime]


class SlowestStep(NebulaModel):
    name: str = Field(max_length=200)
    ms: int = Field(ge=0)


class TurnTimingParts(NebulaModel):
    queued: int = Field(default=0, ge=0)
    model: int = Field(default=0, ge=0)
    tools: int = Field(default=0, ge=0)
    approval: int = Field(default=0, ge=0)
    nebula: int = Field(default=0, ge=0)


class TurnTiming(NebulaModel):
    """The breakdown the transcript and the Performance view show."""

    schema_version: Literal["nebula.turn-timing/v1"] = TURN_TIMING_SCHEMA
    turn_id: str
    backend: Literal["provider", "harness"]
    status: str
    complete: bool
    total_ms: int = Field(ge=0)
    parts: TurnTimingParts
    # Provider turns: model responses; harness turns: vendor responses.
    model_calls: int = Field(default=0, ge=0)
    # The streamed answer's time to its first output, when it was measured.
    first_token_ms: int | None = Field(default=None, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    slowest_tool: SlowestStep | None = None
    approvals: int = Field(default=0, ge=0)
    harness_kind: str | None = None


def _aware(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            # diagnostic-expected: an unreadable stamp only loses its share
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _ms(start: datetime, end: datetime) -> int:
    return max(0, round((end - start).total_seconds() * 1000))


def _clipped(
    intervals: Iterable[Interval], start: datetime, end: datetime
) -> list[Interval]:
    out: list[Interval] = []
    for left, right in intervals:
        left, right = max(left, start), min(right, end)
        if right > left:
            out.append((left, right))
    return out


def union_ms(intervals: Iterable[Interval]) -> int:
    """Milliseconds covered by ``intervals``, overlaps counted once."""

    total = 0
    current: Interval | None = None
    for left, right in sorted(intervals):
        if current is None:
            current = (left, right)
        elif left <= current[1]:
            current = (current[0], max(current[1], right))
        else:
            total += _ms(*current)
            current = (left, right)
    if current is not None:
        total += _ms(*current)
    return total


def _minus(intervals: list[Interval], taken: list[Interval]) -> list[Interval]:
    """``intervals`` with every part already covered by ``taken`` removed."""

    out: list[Interval] = []
    for left, right in intervals:
        pieces = [(left, right)]
        for cut_left, cut_right in taken:
            next_pieces: list[Interval] = []
            for piece_left, piece_right in pieces:
                if cut_right <= piece_left or cut_left >= piece_right:
                    next_pieces.append((piece_left, piece_right))
                    continue
                if cut_left > piece_left:
                    next_pieces.append((piece_left, cut_left))
                if cut_right < piece_right:
                    next_pieces.append((cut_right, piece_right))
            pieces = next_pieces
        out.extend(pieces)
    return out


@dataclass(frozen=True)
class ToolSpan:
    name: str
    started_at: datetime | None
    completed_at: datetime | None


@dataclass(frozen=True)
class ApprovalSpan:
    requested_at: datetime
    decided_at: datetime | None


def _parts(
    *,
    start: datetime,
    end: datetime,
    queued: list[Interval],
    model: list[Interval],
    tools: list[Interval],
    approval: list[Interval],
) -> TurnTimingParts:
    """Each part as the time it alone held, in priority order.

    An approval wait can sit inside a tool's span (a harness asks mid
    command), so approval is taken first, then queue, model and tools; the
    rest of the elapsed time is Core's own.
    """

    total = _ms(start, end)
    taken: list[Interval] = []
    values: dict[str, int] = {}
    for name, intervals in (
        ("approval", approval),
        ("queued", queued),
        ("model", model),
        ("tools", tools),
    ):
        own = _minus(_clipped(intervals, start, end), taken)
        values[name] = union_ms(own)
        taken.extend(own)
    measured = sum(values.values())
    return TurnTimingParts(**values, nebula=max(0, total - measured))


def _slowest(spans: Sequence[ToolSpan], end: datetime) -> SlowestStep | None:
    best: SlowestStep | None = None
    for span in spans:
        if span.started_at is None:
            continue
        ms = _ms(span.started_at, span.completed_at or end)
        if best is None or ms > best.ms:
            best = SlowestStep(name=span.name[:200] or "tool", ms=ms)
    return best


def provider_turn_timing(
    *,
    turn_id: str,
    status: str,
    complete: bool,
    started_at: datetime,
    ended_at: datetime,
    queued_at: datetime | None,
    admitted_at: datetime | None,
    work_steps: Sequence[Mapping[str, Any]],
    tool_calls: Sequence[ToolSpan],
    approvals: Sequence[ApprovalSpan],
    answer_timing: Mapping[str, Any] | None = None,
) -> TurnTiming:
    """The breakdown of one provider turn from its saved records.

    ``work_steps`` are the turn's model responses (``started_at`` when the
    request left, ``ended_at`` when its response was recorded,
    ``first_output_at`` when a streamed one first produced output).
    ``answer_timing`` is the final request of a turn whose answer has no work
    step (a tool-free reply): ``requested_at`` and ``first_output_at``; its
    model time runs to the end of the turn.
    """

    queue: list[Interval] = []
    queue_start = _aware(queued_at)
    queue_end = _aware(admitted_at)
    if queue_start and queue_end and queue_end > queue_start:
        queue.append((queue_start, queue_end))

    model: list[Interval] = []
    first_token_ms: int | None = None
    for step in work_steps:
        left = _aware(step.get("started_at"))
        right = _aware(step.get("ended_at"))
        if left and right and right > left:
            model.append((left, right))
        first = _aware(step.get("first_output_at"))
        if left and first and first >= left:
            first_token_ms = _ms(left, first)
    model_calls = len(work_steps)
    if answer_timing and not work_steps:
        left = _aware(answer_timing.get("requested_at"))
        if left is not None:
            model.append((left, ended_at))
            model_calls += 1
            first = _aware(answer_timing.get("first_output_at"))
            if first and first >= left:
                first_token_ms = _ms(left, first)

    tools = [
        (span.started_at, span.completed_at or ended_at)
        for span in tool_calls
        if span.started_at is not None
    ]
    waits = [(item.requested_at, item.decided_at or ended_at) for item in approvals]
    return TurnTiming(
        turn_id=turn_id,
        backend="provider",
        status=status,
        complete=complete,
        total_ms=_ms(started_at, ended_at),
        parts=_parts(
            start=started_at,
            end=ended_at,
            queued=queue,
            model=model,
            tools=tools,
            approval=waits,
        ),
        model_calls=model_calls,
        first_token_ms=first_token_ms,
        tool_calls=len(tool_calls),
        slowest_tool=_slowest(tool_calls, ended_at),
        approvals=len(approvals),
    )


def harness_turn_timing(
    *,
    turn_id: str,
    status: str,
    complete: bool,
    started_at: datetime,
    ended_at: datetime,
    queued_at: datetime | None,
    admitted_at: datetime | None,
    harness_started_at: datetime | None,
    harness_completed_at: datetime | None,
    events: Sequence[Mapping[str, Any]],
    harness_kind: str | None = None,
) -> TurnTiming:
    """The breakdown of one harness turn from its activity events.

    ``events`` are harness activity events (``type``, ``item_id``,
    ``item_kind``, ``occurred_at``, ``tool_name``, ``title``,
    ``approval_id``). A command's span pairs its
    ``item_started`` (or ``tool_started``) with the matching completion. The
    harness's own time is its running span less commands and approvals: the
    vendor model reading, thinking and writing.
    """

    # Only Core's capacity queue counts as queued. A direct-lane turn never
    # queues; preparing it until the harness starts is Nebula's own time.
    queue: list[Interval] = []
    queue_start = _aware(queued_at)
    queue_end = _aware(admitted_at)
    if queue_start and queue_end and queue_end > queue_start:
        queue.append((queue_start, queue_end))
    run_start = _aware(harness_started_at)
    run_end = _aware(harness_completed_at) or ended_at

    opened: dict[str, tuple[datetime, str, str]] = {}
    commands: list[ToolSpan] = []
    waits: list[Interval] = []
    waiting: dict[str, datetime] = {}
    for event in events:
        kind = str(event.get("type") or "")
        at = _aware(event.get("occurred_at"))
        if at is None:
            continue
        item_id = str(event.get("item_id") or "")
        item_kind = str(event.get("item_kind") or "")
        if kind in {"item_started", "tool_started"} and item_id:
            name = str(
                event.get("tool_name") or event.get("title") or item_kind or "tool"
            )
            opened.setdefault(item_id, (at, item_kind, name))
        elif kind in {"item_completed", "tool_completed"} and item_id:
            begun = opened.pop(item_id, None)
            if begun is None:
                continue
            if begun[1] in HARNESS_COMMAND_KINDS or kind == "tool_completed":
                commands.append(ToolSpan(begun[2], begun[0], at))
        elif kind == "approval_required":
            waiting[str(event.get("approval_id") or item_id or len(waiting))] = at
        elif kind == "approval":
            key = str(event.get("approval_id") or item_id or "")
            if key not in waiting:
                key = next(iter(waiting), "")
            begun_wait = waiting.pop(key, None)
            if begun_wait is not None:
                waits.append((begun_wait, at))
    for begun_at, item_kind, name in opened.values():
        if item_kind in HARNESS_COMMAND_KINDS:
            commands.append(ToolSpan(name, begun_at, None))
    waits.extend((begun_at, run_end) for begun_at in waiting.values())

    command_spans = [
        (span.started_at, span.completed_at or run_end)
        for span in commands
        if span.started_at is not None
    ]
    model = [(run_start, run_end)] if run_start and run_end > run_start else []
    return TurnTiming(
        turn_id=turn_id,
        backend="harness",
        status=status,
        complete=complete,
        total_ms=_ms(started_at, ended_at),
        # The harness's span less what commands and approvals held is the
        # vendor model's: commands take priority over it below.
        parts=_harness_parts(
            start=started_at,
            end=ended_at,
            queued=queue,
            harness=model,
            commands=command_spans,
            approval=waits,
        ),
        tool_calls=len(commands),
        slowest_tool=_slowest(commands, run_end),
        approvals=len(waits),
        harness_kind=harness_kind,
    )


def _harness_parts(
    *,
    start: datetime,
    end: datetime,
    queued: list[Interval],
    harness: list[Interval],
    commands: list[Interval],
    approval: list[Interval],
) -> TurnTimingParts:
    total = _ms(start, end)
    taken: list[Interval] = []
    values: dict[str, int] = {}
    for name, intervals in (
        ("approval", approval),
        ("queued", queued),
        ("tools", commands),
        ("model", harness),
    ):
        own = _minus(_clipped(intervals, start, end), taken)
        values[name] = union_ms(own)
        taken.extend(own)
    measured = sum(values.values())
    return TurnTimingParts(**values, nebula=max(0, total - measured))


def _percentile(values: list[int], share: float) -> int:
    ordered = sorted(values)
    if not ordered:
        return 0
    index = min(len(ordered) - 1, max(0, round(share * (len(ordered) - 1))))
    return ordered[index]


PART_NAMES = ("queued", "model", "tools", "approval", "nebula")


def summarize_turns(timings: Sequence[TurnTiming]) -> dict[str, Any]:
    """p50, p95, max and share of the elapsed time for each part."""

    rows: dict[str, dict[str, Any]] = {}
    totals = [item.total_ms for item in timings]
    grand = sum(totals)

    def row(values: list[int], share: bool) -> dict[str, Any]:
        return {
            "p50_ms": _percentile(values, 0.5),
            "p95_ms": _percentile(values, 0.95),
            "max_ms": max(values) if values else 0,
            "share": (round(sum(values) / grand, 4) if share and grand else None),
            "count": len(values),
        }

    rows["total"] = row(totals, share=False)
    first = [item.first_token_ms for item in timings if item.first_token_ms is not None]
    rows["first_token"] = row(first, share=False)
    for name in PART_NAMES:
        rows[name] = row([getattr(item.parts, name) for item in timings], share=True)
    return {
        "schema_version": "nebula.turn-timing-summary/v1",
        "turns": len(timings),
        "provider_turns": sum(item.backend == "provider" for item in timings),
        "harness_turns": sum(item.backend == "harness" for item in timings),
        "rows": rows,
    }
