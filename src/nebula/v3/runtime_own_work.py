"""Which projects have saved work that only their worker finishes, unasked.

Nobody has to open or ask for this work: a worker that starts takes it up by
itself, so without one it would wait for an unrelated reason to start the
project. It is what "Running work continues" means for an archived project and
does not depend on an open chat:

- a running goal, which also carries its due schedules, its monitors and its
  armed retry, and a follow-up queue that sends the next message. Core moves
  neither on while their chat is archived, so then they do not count;
- a response that runs or that Core resumes after it stopped, a harness turn
  and a subagent;
- a Mission that is not settled, including one scheduled for later. A run no
  service of the worker takes up or can cancel does not count: it stays open
  for ever and would keep a worker with it;
- a document still being indexed and an export still being built.

Work that waits for the operator (a paused goal or queue, a response waiting
for an approval) is not included: the decision itself starts the worker.
"""

from __future__ import annotations

from sqlalchemy import and_, func, literal, or_, select, union
from sqlalchemy.orm import aliased

from .database import EntityRow
from .domain import ChatQueue, RunBackend
from .query_predicates import open_claim_row
from .storage import readable_entities

_UNASKED_CLAIMS = (
    "harness_turns",
    "chat_subagents",
    "knowledge",
    "engagement_exports",
)


def _kind(kind: str):
    # Literal, so the planner can match the partial indexes.
    return EntityRow.kind == literal(kind, literal_execute=True)


class ProjectOwnWork:
    """Reads the projects with work of their own, from the open rows only.

    Settled history is never read: each kind has an index over its open rows.
    A follow-up queue keeps its sent messages and can hold a megabyte, so each
    saved revision of one is parsed once.
    """

    def __init__(self) -> None:
        self._sending: dict[str, tuple[int, bool]] = {}

    async def projects(self, session, project_id: str | None = None) -> set[str]:
        """The ids of the projects with own work, or of ``project_id`` alone."""

        dialect = session.bind.dialect.name

        def scoped(statement):
            if project_id is None:
                return statement
            return statement.where(EntityRow.engagement_id == project_id)

        def owners(*conditions):
            return scoped(select(EntityRow.engagement_id).where(*conditions))

        found = set(
            await session.scalars(
                union(
                    *(
                        owners(open_claim_row(EntityRow, kind, dialect))
                        for kind in _UNASKED_CLAIMS
                    ),
                    owners(
                        open_claim_row(EntityRow, "chat_goals", dialect),
                        _in_open_chat(EntityRow.chat_session_id),
                    ),
                    owners(
                        _kind("chat_turns"),
                        or_(
                            EntityRow.chat_turn_status.in_(
                                ("queued", "routing", "finalizing", "waiting_callback")
                            ),
                            and_(
                                EntityRow.chat_turn_status == "interrupted",
                                EntityRow.chat_turn_core_resume_pending.is_(True),
                            ),
                        ),
                    ),
                )
            )
        )
        runs = await session.execute(
            scoped(
                select(EntityRow.engagement_id, EntityRow.payload).where(
                    open_claim_row(EntityRow, "runs", dialect)
                )
            )
        )
        found |= {owner for owner, run in runs if _worker_finishes_run(run)}
        found |= await self._sending_queues(session, scoped, everything=not project_id)
        found.discard(None)
        return found

    async def _sending_queues(self, session, scoped, *, everything: bool) -> set[str]:
        conditions = [_kind("chat_queues")]
        if session.bind.dialect.name == "postgresql":
            conditions.append(func.nebula_chat_queue_has_work(EntityRow.payload))
        rows = list(
            await session.execute(
                scoped(
                    select(
                        EntityRow.id, EntityRow.revision, EntityRow.engagement_id
                    ).where(*conditions)
                )
            )
        )
        changed = [
            row.id
            for row in rows
            if self._sending.get(row.id, (None,))[0] != row.revision
        ]
        if everything:
            # Forget queues that have no work left or no longer exist.
            self._sending = {
                row.id: self._sending[row.id] for row in rows if row.id in self._sending
            }
        if changed:
            # The chat modules import this module's callers.
            from .chat_queue import follow_up_goes_first

            revisions = {row.id: row.revision for row in rows}
            stored = await session.scalars(
                select(EntityRow).where(EntityRow.id.in_(changed))
            )
            # An unreadable queue sends nothing; it is recorded once.
            self._sending.update(
                {identity: (revisions[identity], False) for identity in changed}
            )
            for queue in readable_entities(stored, ChatQueue):
                self._sending[queue.id] = (queue.revision, follow_up_goes_first(queue))
        sending = [row for row in rows if self._sending[row.id][1]]
        if not sending:
            return set()
        # The queue's chat can be archived without a write to the queue.
        return set(
            await session.scalars(
                select(EntityRow.engagement_id).where(
                    EntityRow.id.in_([row.id for row in sending]),
                    _in_open_chat(EntityRow.chat_session_id),
                )
            )
        )


def _worker_finishes_run(run: dict) -> bool:
    # The mission service leaves a native run it did not create alone.
    return (
        run.get("backend") == RunBackend.HARNESS.value
        or (run.get("metadata") or {}).get("origin") == "api"
    )


def _in_open_chat(session_id):
    chat = aliased(EntityRow)
    return (
        select(chat.id)
        .where(
            chat.id == session_id,
            chat.kind == "chat_sessions",
            chat.payload["metadata"]["archived_at"].as_string().is_(None),
        )
        .exists()
    )
