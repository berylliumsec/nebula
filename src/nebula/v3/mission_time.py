"""What counts toward a Mission's time limit (``budget.max_duration_seconds``).

Time in which a Mission only waits for the operator to decide an approval does
not count. The wait counts again for any part of it in which a hold covered the
Mission or other work of the Mission ran, so running work never escapes the
limit. Each kind of Mission says when it only waits:

- a native Mission is parked on the approval: its whole batch of tasks ended;
- a harness Mission has as many open tool calls or subagents as pending
  approvals, so each of them is one of the calls being asked about;
- a delegated Mission has no supervisor or subagent response working.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select

from .database import EntityRow
from .domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    CommandExecution,
    CommandExecutionStatus,
    HarnessTurn,
    ProjectHold,
    utc_now,
)
from .storage import NebulaStore, revise_latest
from .turn_timing import HARNESS_COMMAND_KINDS

if TYPE_CHECKING:
    from .harnesses import HarnessEvent

# HarnessTurn.metadata key: seconds of the stage that do not count.
STAGE_WAIT_KEY = "approval_wait_seconds"
# AgentRun.metadata key: a delegated Mission's approval waits.
RUN_WAIT_KEY = "approval_wait"
_RUNNING_COMMANDS = (
    CommandExecutionStatus.QUEUED.value,
    CommandExecutionStatus.RUNNING.value,
)
_ENDED_ITEMS = frozenset({"completed", "failed", "cancelled", "interrupted"})
_OPENING_EVENTS = frozenset({"item_started", "tool_started", "item_upsert"})
_CLOSING_EVENTS = frozenset({"item_completed", "tool_completed"})


def parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _covered_seconds(
    spans: Iterable[tuple[datetime, datetime]], start: datetime, end: datetime
) -> float:
    """Seconds of ``start``..``end`` inside any span, overlaps counted once."""

    total, reached = 0.0, start
    for left, right in sorted(spans):
        left, right = max(left, reached), min(right, end)
        if right > left:
            total += (right - left).total_seconds()
            reached = right
    return total


async def counted_wait_seconds(
    store: NebulaStore,
    run: AgentRun,
    start: datetime,
    end: datetime,
    *,
    command_owners: Sequence[str],
) -> float:
    """Seconds of the approval wait ``start``..``end`` that still count.

    Both reads are limited to records that changed since the wait began or are
    still open: a hold on the Mission's project or supervisor chat, and a
    command one of ``command_owners`` started during this run.
    """

    if end <= start:
        return 0.0
    payload = EntityRow.payload
    chat = run.metadata.get("supervisor_chat_session_id")
    hold_chat = payload["session_id"].as_string()
    status = payload["status"].as_string()
    holds = select(
        payload["created_at"].as_string(), payload["released_at"].as_string()
    ).where(
        EntityRow.kind == ProjectHold.entity_kind,
        EntityRow.engagement_id == run.engagement_id,
        or_(EntityRow.updated_at >= start, status != "released"),
        or_(hold_chat.is_(None), hold_chat == chat) if chat else hold_chat.is_(None),
    )
    commands = select(
        payload["started_at"].as_string(), payload["completed_at"].as_string()
    ).where(
        EntityRow.kind == CommandExecution.entity_kind,
        EntityRow.engagement_id == run.engagement_id,
        EntityRow.created_at >= (run.started_at or run.created_at),
        or_(EntityRow.updated_at >= start, status.in_(_RUNNING_COMMANDS)),
        status != CommandExecutionStatus.WAITING_APPROVAL.value,
        payload["metadata"]["owner_id"].as_string().in_(list(command_owners)),
    )
    spans: list[tuple[datetime, datetime]] = []
    with store.database.read_only():
        async with store.database.session() as database:
            for query in (holds, commands):
                for began, ended in (await database.execute(query)).all():
                    left = parse_time(began)
                    if left is not None:
                        spans.append((left, parse_time(ended) or end))
    return _covered_seconds(spans, start, end)


class OpenHarnessWork:
    """The tool calls and subagents a harness turn has open, from its events."""

    def __init__(self) -> None:
        # Item -> (its parent, the event sources that still hold it open).
        self._open: dict[str, tuple[str | None, set[str]]] = {}

    def note(self, event: HarnessEvent) -> None:
        source, parent = event.item_id, event.parent_item_id
        if not source or event.item_kind not in HARNESS_COMMAND_KINDS:
            return
        item = source
        if event.type == "item_upsert" and event.item_kind == "subagent" and parent:
            # A vendor reports a subagent's progress beside the call that
            # started it, and may outlive that call: both are one piece of work.
            item, parent = parent, None
        if event.type in _CLOSING_EVENTS or event.item_status in _ENDED_ITEMS:
            _, sources = self._open.get(item, (None, set()))
            sources.discard(source)
            if not sources:
                self._open.pop(item, None)
        elif event.type in _OPENING_EVENTS:
            known, sources = self._open.setdefault(item, (parent, set()))
            sources.add(source)
            if known is None and parent is not None:
                self._open[item] = (parent, sources)

    def only_waits(self, pending_approvals: int) -> bool:
        """Whether every open item is one the operator is asked about.

        An item that contains another open one waits for it, so only the
        innermost items count. Each approval blocks one of them.
        """

        parents = {parent for parent, _ in self._open.values()}
        innermost = sum(item not in parents for item in self._open)
        return 0 < pending_approvals and innermost <= pending_approvals


async def pending_approvals(
    store: NebulaStore, owner_id: str, project_id: str
) -> list[Approval]:
    """What the operator is asked about for one Mission or chat turn."""

    return await store.find_entities(
        Approval,
        {"run_id": owner_id, "status": ApprovalStatus.PENDING.value},
        engagement_id=project_id,
        limit=100,
    )


class MissionTimeLimit:
    """A harness Mission's running limit, stopped while it only waits.

    The timer uses the event loop's clock, which never moves backwards. What a
    wait excluded is saved on its stage, so a Mission a restart continues at
    its next stage has the same time left. A stage that was running when Core
    stopped is never continued, so an unfinished wait needs no record.
    """

    def __init__(self, store: NebulaStore, run: AgentRun, allowed: float | None):
        self._store = store
        self._run = run
        self._limited = allowed is not None
        self._timeout = asyncio.timeout(allowed)
        self._entered = False
        self._lock = asyncio.Lock()
        self._pending = 0
        self._left = 0.0
        self._waiting_since: datetime | None = None

    async def __aenter__(self) -> MissionTimeLimit:
        await self._timeout.__aenter__()
        self._entered = True
        return self

    async def __aexit__(self, *error: Any) -> bool | None:
        self._entered = False
        return await self._timeout.__aexit__(*error)

    def expired(self) -> bool:
        return self._timeout.expired()

    def _reschedule(self, when: float | None) -> None:
        if self._entered and not self._timeout.expired():
            self._timeout.reschedule(when)

    async def update(
        self, turn_id: str, work: OpenHarnessWork | None, *, recount: bool = False
    ) -> None:
        """Stop or restart the clock after an approval or open work changed.

        ``work`` is None once the stage has ended.
        """

        if not self._limited or not (recount or work is None or self._pending):
            return
        async with self._lock:
            if work is None:
                self._pending = 0
            elif recount:
                self._pending = len(
                    await pending_approvals(
                        self._store, self._run.id, self._run.engagement_id
                    )
                )
            waits = work is not None and work.only_waits(self._pending)
            now = asyncio.get_running_loop().time()
            since = self._waiting_since
            if waits and since is None and self._entered and not self.expired():
                self._left = max(0.0, (self._timeout.when() or now) - now)
                self._waiting_since = utc_now()
                self._reschedule(None)
            elif not waits and since is not None:
                self._waiting_since = None
                self._reschedule(now + self._left)
                await self._save_wait(turn_id, since, now + self._left)

    async def _save_wait(self, turn_id: str, since: datetime, ends: float) -> None:
        until = utc_now()
        counted = await counted_wait_seconds(
            self._store,
            self._run,
            since,
            until,
            command_owners=[self._run.id, self._run.harness_session_id or ""],
        )
        if counted:
            self._reschedule(ends - counted)
        # Wall time, like the stage's own start and end: when the clock was
        # set back meanwhile, this is negative and the two cancel out.
        excluded = (until - since).total_seconds() - counted
        await revise_latest(
            self._store,
            HarnessTurn,
            turn_id,
            lambda latest: {
                "metadata": {
                    **latest.metadata,
                    STAGE_WAIT_KEY: float(latest.metadata.get(STAGE_WAIT_KEY) or 0)
                    + excluded,
                }
            },
        )


def stage_seconds(turn: HarnessTurn) -> float:
    """What a finished stage used of its Mission's time limit."""

    if turn.started_at is None or turn.completed_at is None:
        return 0.0
    elapsed = (turn.completed_at - turn.started_at).total_seconds()
    return max(0.0, elapsed - float(turn.metadata.get(STAGE_WAIT_KEY) or 0))


class DelegatedMissionClock:
    """A delegated Mission's used time, kept by its watcher.

    The wait is saved on the run when it begins and added up when it ends, in
    one write each, so a restart neither loses it nor counts it twice.
    """

    def __init__(self, store: NebulaStore) -> None:
        self._store = store
        # Used seconds at the last look, the event loop's time, and whether
        # the Mission only waited: a clock set back never lowers what was used.
        self._seen: tuple[float, float, bool] | None = None

    async def look(
        self,
        run: AgentRun,
        waits_on: Sequence[Approval],
        *,
        settled_at: datetime,
        command_owners: Sequence[str],
    ) -> tuple[AgentRun, float]:
        """The run and its used seconds, after saving a wait that changed.

        ``waits_on`` holds the pending approvals while nothing else of the
        Mission works, else nothing. ``settled_at`` is when its work last
        changed; it dates a wait whose beginning no watcher saw.
        """

        assert run.started_at is not None
        now = utc_now()
        saved = run.metadata.get(RUN_WAIT_KEY)
        wait = dict(saved) if isinstance(saved, dict) else {}
        excluded = float(wait.get("seconds") or 0)
        since = parse_time(wait.get("since"))
        ids = list(wait.get("approval_ids") or [])
        pending = {item.id for item in waits_on}
        changed = False
        if since is not None and not (pending and pending.issuperset(ids)):
            until = await self._decided_at(ids) or now
            # A clock set back during the wait puts its end before its start;
            # the used time below went back as far, and the two cancel out.
            counted = await counted_wait_seconds(
                self._store, run, since, until, command_owners=command_owners
            )
            excluded += (until - since).total_seconds() - counted
            wait = {"seconds": excluded, "until": until.isoformat()}
            since, changed = None, True
        if since is None and pending:
            since = now
            if self._seen is None:
                began = [settled_at, *(item.requested_at for item in waits_on)]
                last = parse_time(wait.get("until"))
                since = min(now, max([*began, run.started_at, last or settled_at]))
            wait = {
                "seconds": excluded,
                "since": since.isoformat(),
                "approval_ids": sorted(pending),
            }
            changed = True
        if changed:
            run = await revise_latest(
                self._store,
                AgentRun,
                run.id,
                lambda latest: {"metadata": {**latest.metadata, RUN_WAIT_KEY: wait}},
            )
        used = (now - run.started_at).total_seconds() - excluded
        if since is not None:
            used -= (now - since).total_seconds()
        clock = asyncio.get_running_loop().time()
        if self._seen is not None:
            before, seen_at, waited = self._seen
            used = max(used, before + (0.0 if waited else clock - seen_at))
        self._seen = (used, clock, since is not None)
        return run, used

    async def _decided_at(self, approval_ids: Sequence[str]) -> datetime | None:
        """When the first of the approvals a wait was for was decided."""

        found = [
            item.decided_at
            for item in (await self._store.get_many(Approval, approval_ids)).values()
            if item.decided_at is not None
        ]
        return min(found, default=None)
