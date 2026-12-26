"""Which projects have saved work that only their worker finishes, unasked.

Nobody has to open or ask for this work: a worker that starts takes it up by
itself, so without one it would wait for an unrelated reason to start the
project. It is what "Running work continues" means for an archived project and,
except for the first entry, does not depend on an open chat:

- a running goal, which also carries its due schedules, its monitors and its
  armed retry, and a follow-up queue that sends the next message. Neither
  starts a worker while its chat is archived. Core leaves such a goal alone; a
  worker that is there still sends the follow-ups, so they keep it;
- a response that runs or that Core resumes after it stopped, a harness turn
  and a subagent;
- a Mission that is due and not settled. A run no service of the worker takes
  up or can cancel does not count: it stays open for ever and would keep a
  worker with it;
- a document still being indexed and an export still being built.

A Mission scheduled for later starts no worker until its time: it would hold
the memory of a project the operator opens meanwhile.

Work that waits for the operator starts none either: a paused goal or queue, a
response or Mission waiting for an approval, and a goal, follow-up or subagent
whose chat waits for one. The decision itself starts the worker. A response
parked on subagents that still run waits like them; one parked on a command
counts, because its worker notices the command's end. A harness approval is
different. It ends with the process that asked, and recovery then continues the
goal by itself, so that turn counts.

Follow-ups under a project or chat hold wait for its release. They neither
start a worker nor keep one; they count again once the hold is released.

A record that fails validation does not count: every service skips it, so no
worker would ever finish it.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, NamedTuple

from sqlalchemy import and_, func, literal, or_, select, union_all

from .database import ChatTurnStepEventRow, EntityRow, ProjectOwnershipRow
from .domain import (
    ENTITY_MODEL_BY_KIND,
    AgentRun,
    ChatBackend,
    ChatGoal,
    ChatQueue,
    ChatSession,
    ChatSubagent,
    ChatTurn,
    ChatTurnStatus,
    HarnessTurn,
    RunBackend,
    RunStatus,
    utc_now,
)
from .project_hold_gate import ACTIVE_HOLD_STATUSES, MAX_HOLD_DEPTH, is_child_chat
from .query_predicates import open_claim_row
from .storage import readable_entities

_CLAIMS = (
    "chat_goals",
    "harness_turns",
    "chat_subagents",
    "runs",
    "knowledge",
    "engagement_exports",
)
# A worker's own stop check reads these from their rows alone, so an owned
# project needs their payload only here.
_READ_WHILE_OWNED = {"chat_queues", "knowledge", "engagement_exports"}
_READ_BATCH = 500


class OwnWork(NamedTuple):
    """Two answers about the same open rows, as sets of project ids."""

    starts: set[str]
    """Projects without a live worker whose work needs one now."""
    keeps: set[str]
    """Projects whose worker would refuse to stop, or would be needed again."""


@dataclass(frozen=True)
class _Work:
    """What one saved revision of an open record says."""

    counts: bool = True
    due: datetime | None = None
    chat: str | None = None
    parent: str | None = None
    waits: bool = False
    parked: bool = False


def _work(record: Any) -> _Work:
    match record:
        case ChatGoal():
            return _Work(chat=record.session_id)
        case ChatSubagent():
            return _Work(chat=record.child_session_id, parent=record.parent_session_id)
        case ChatQueue():
            # The chat modules import this module's callers.
            from .chat_queue import follow_up_goes_first

            return _Work(counts=follow_up_goes_first(record), chat=record.session_id)
        case ChatTurn():
            waits = record.status == ChatTurnStatus.WAITING_APPROVAL
            return _Work(
                counts=not waits,
                chat=record.session_id,
                waits=waits and record.backend != ChatBackend.HARNESS,
                parked=record.status == ChatTurnStatus.WAITING_CALLBACK,
            )
        case HarnessTurn():
            # A Mission's stages are saved with it, long before it is due.
            return _Work(counts=record.run_id is None)
        case AgentRun():
            return _run_work(record)
    return _Work()


def _run_work(run: AgentRun) -> _Work:
    if run.backend != RunBackend.HARNESS and (
        # The mission service leaves a native run it did not create alone.
        run.metadata.get("origin") != "api" or run.status == RunStatus.WAITING_APPROVAL
    ):
        return _Work(counts=False)
    due = None
    if run.status == RunStatus.QUEUED:
        try:
            due = datetime.fromisoformat(run.metadata.get("scheduled_for"))
        except (TypeError, ValueError):
            # diagnostic-expected: a run without a usable time is due now.
            pass
    return _Work(due=due if due is not None and due.tzinfo else None)


def _kind(kind: str):
    # Literal, so the planner can match the partial indexes.
    return EntityRow.kind == literal(kind, literal_execute=True)


class ProjectOwnWork:
    """Reads the projects with work of their own, from the open rows only.

    Settled history is never read: each kind has an index over its open rows.
    Each saved revision of a record is validated once. That covers a follow-up
    queue, which keeps its sent messages and can hold a megabyte, and leaves
    out the running records of a live worker, which change with every step.
    """

    def __init__(self) -> None:
        # Record id: its project, its revision's key and what that says.
        self._known: dict[str, tuple[str | None, tuple, _Work | None]] = {}

    async def projects(
        self, session, now_ms: int, project_id: str | None = None
    ) -> OwnWork:
        """The projects with own work, or ``project_id`` alone."""

        rows = await self._open_rows(session, project_id)
        live = select(ProjectOwnershipRow.project_id).where(
            ProjectOwnershipRow.runtime_id.is_not(None),
            ProjectOwnershipRow.lease_expires_at_ms > now_ms,
        )
        if project_id is not None:
            live = live.where(ProjectOwnershipRow.project_id == project_id)
        owned = set(await session.scalars(live))
        work = await self._read(
            session,
            [
                row
                for row in rows
                if row.kind in _READ_WHILE_OWNED or row.engagement_id not in owned
            ],
            project_id,
        )
        held = await self._held_queues(session, rows, work)

        keeps: set[str] = set()
        candidates = []
        waiting: set[str | None] = set()
        parents: set[str | None] = set()
        subagents: set[str] = set()
        now = utc_now()
        for row in rows:
            if row.id in held:
                continue
            item = work.get(row.id)
            counts = item is not None and item.counts
            if counts or row.kind not in _READ_WHILE_OWNED:
                keeps.add(row.engagement_id)
            if item is None or row.engagement_id in owned:
                continue
            if item.waits:
                waiting.add(item.chat)
            if row.kind == "chat_subagents":
                parents.add(item.parent)
                subagents.add(row.id)
            if counts and (item.due is None or item.due <= now):
                candidates.append((row, item))

        delegated = await self._waits_for_subagents(
            session,
            [
                row.id
                for row, item in candidates
                if item.parked and item.chat in parents
            ],
            subagents,
        )
        delegating = {item.chat for row, item in candidates if row.id in delegated}

        starts: set[str] = set()
        in_chat: dict[str, set[str]] = defaultdict(set)
        for row, item in candidates:
            if row.id in delegated:
                continue
            if row.kind == "chat_subagents" and item.chat in delegating:
                # It waits for subagents of its own, which count themselves.
                continue
            if row.kind in {"chat_goals", "chat_queues", "chat_subagents"}:
                if item.chat in waiting:
                    continue
                # Its running subagents continue the goal; they count, or
                # wait, themselves.
                if row.kind == "chat_goals" and item.chat in parents:
                    continue
            if row.kind in {"chat_goals", "chat_queues"}:
                in_chat[item.chat].add(row.engagement_id)
            else:
                starts.add(row.engagement_id)
        chats = [chat for chat, projects in in_chat.items() if not projects <= starts]
        for start in range(0, len(chats), _READ_BATCH):
            # A chat can be archived without a write to its goal or queue.
            for chat in await session.scalars(
                select(EntityRow.id).where(
                    EntityRow.id.in_(chats[start : start + _READ_BATCH]),
                    EntityRow.kind == "chat_sessions",
                    EntityRow.payload["metadata"]["archived_at"].as_string().is_(None),
                )
            ):
                starts |= in_chat[chat]
        starts.discard(None)
        keeps.discard(None)
        return OwnWork(starts, keeps)

    async def _held_queues(self, session, rows, work) -> set[str]:
        """Queues with a follow-up that a project or chat hold stops.

        The same rule as ``active_hold``, which the queue service asks, for
        many chats at once.
        """

        queues = [
            row
            for row in rows
            if row.kind == "chat_queues"
            and (item := work.get(row.id)) is not None
            and item.counts
        ]
        if not queues:
            return set()
        projects: set[str] = set()
        chats: dict[str, set[str]] = defaultdict(set)
        for project, chat in await session.execute(
            select(
                EntityRow.engagement_id,
                EntityRow.payload["session_id"].as_string(),
            ).where(
                _kind("project_holds"),
                EntityRow.engagement_id.in_({row.engagement_id for row in queues}),
                EntityRow.payload["status"].as_string().in_(ACTIVE_HOLD_STATUSES),
            )
        ):
            if chat:
                chats[project].add(chat)
            else:
                projects.add(project)
        held = {row.id for row in queues if row.engagement_id in projects}
        # The chat each remaining queue is looked up by, then its parents.
        climbing = {
            row.id: (row.engagement_id, work[row.id].chat)
            for row in queues
            if row.id not in held and row.engagement_id in chats
        }
        for _ in range(MAX_HOLD_DEPTH + 1):
            for queue, (project, chat) in list(climbing.items()):
                if chat in chats[project]:
                    held.add(queue)
                    del climbing[queue]
            if not climbing:
                break
            stored = await session.execute(
                select(
                    EntityRow.id,
                    EntityRow.payload["parent_session_id"].as_string(),
                    EntityRow.payload["metadata"],
                ).where(
                    EntityRow.id.in_({chat for _, chat in climbing.values()}),
                    EntityRow.kind == "chat_sessions",
                )
            )
            parents = {
                chat: parent
                for chat, parent, metadata in stored
                if is_child_chat(ChatSession.model_construct(metadata=metadata))
            }
            climbing = {
                queue: (project, parent)
                for queue, (project, chat) in climbing.items()
                if (parent := parents.get(chat))
            }
        return held

    async def _waits_for_subagents(
        self, session, turns: list[str], running: set[str]
    ) -> set[str]:
        """The parked ``turns`` whose saved wait ends with a running subagent.

        The turn's last recorded step says what it is parked on: subagents, a
        reply or a command.
        """

        step = (
            select(ChatTurnStepEventRow.payload)
            .where(ChatTurnStepEventRow.turn_id == EntityRow.id)
            .order_by(ChatTurnStepEventRow.sequence.desc())
            .limit(1)
            .scalar_subquery()
        )
        waiting = set()
        for start in range(0, len(turns), _READ_BATCH):
            for turn, entry in await session.execute(
                select(EntityRow.id, step).where(
                    EntityRow.id.in_(turns[start : start + _READ_BATCH])
                )
            ):
                wait = (entry or {}).get("subagent_wait")
                if not isinstance(wait, dict) or wait.get("reply_to"):
                    continue
                runs = [str(item) in running for item in wait.get("ids") or []]
                # As in ``wait_satisfied``: one that ended can end the wait.
                if runs and (all if wait.get("mode") == "any" else any)(runs):
                    waiting.add(turn)
        return waiting

    async def _open_rows(self, session, project_id: str | None):
        dialect = session.bind.dialect.name

        def rows(*conditions):
            statement = select(
                EntityRow.id,
                EntityRow.kind,
                EntityRow.revision,
                EntityRow.updated_at,
                EntityRow.engagement_id,
            ).where(*conditions)
            if project_id is not None:
                statement = statement.where(EntityRow.engagement_id == project_id)
            return statement

        queues = [_kind("chat_queues")]
        if dialect == "postgresql":
            queues.append(func.nebula_chat_queue_has_work(EntityRow.payload))
        return list(
            await session.execute(
                union_all(
                    *(
                        rows(open_claim_row(EntityRow, kind, dialect))
                        for kind in _CLAIMS
                    ),
                    rows(
                        _kind("chat_turns"),
                        or_(
                            EntityRow.chat_turn_status.in_(
                                (
                                    "queued",
                                    "routing",
                                    "finalizing",
                                    "waiting_callback",
                                    "waiting_approval",
                                )
                            ),
                            and_(
                                EntityRow.chat_turn_status == "interrupted",
                                EntityRow.chat_turn_core_resume_pending.is_(True),
                            ),
                        ),
                    ),
                    rows(*queues),
                )
            )
        )

    async def _read(self, session, rows, project_id: str | None):
        """What each row says; None for one that fails validation."""

        # The time tells a recreated record from the one that was deleted.
        keys = {row.id: (row.revision, row.updated_at) for row in rows}
        work: dict[str, _Work | None] = {}
        changed = []
        for row in rows:
            known = self._known.get(row.id)
            if known is not None and known[1] == keys[row.id]:
                work[row.id] = known[2]
            else:
                changed.append(row.id)
        for start in range(0, len(changed), _READ_BATCH):
            batch = changed[start : start + _READ_BATCH]
            stored = list(
                await session.scalars(select(EntityRow).where(EntityRow.id.in_(batch)))
            )
            # Off the event loop: the first read can parse many megabytes.
            work.update(dict.fromkeys(batch))
            work.update(await asyncio.to_thread(_validated, stored))
        # Forget what has no open work left or no longer exists.
        for identity, known in list(self._known.items()):
            if identity not in keys and project_id in {None, known[0]}:
                self._known.pop(identity, None)
        for row in rows:
            self._known[row.id] = (row.engagement_id, keys[row.id], work[row.id])
        return work


def _validated(stored: list[EntityRow]) -> dict[str, _Work]:
    by_kind: dict[str, list[EntityRow]] = defaultdict(list)
    for row in stored:
        by_kind[row.kind].append(row)
    return {
        record.id: _work(record)
        for kind, rows in by_kind.items()
        for record in readable_entities(rows, ENTITY_MODEL_BY_KIND[kind])
    }
