"""Core's durable hold on all chat work in one project.

A deployment that stops Core, migrates non-additively or retires a pinned
worker needs a project with no work running. Asking agents to wind down is
not enough: subagent reports, goal continuations and Butler's own checks keep
starting new turns. A hold is enforced by Core itself:

* Placing it pauses every running goal with the hold's mark. Every producer
  of chat work refuses or defers in a held project (``project_hold_gate``),
  and no one but this hold's release can resume the goals it paused.
* Running turns may finish for ``grace_seconds``. After that Core's periodic
  pass stops what is still active, through the same stop an operator uses,
  and the hold becomes ``held`` once no turn is active. Placing a hold and
  reading it never stop turns: a stop waits for the turn's in-flight step and
  its subagents to unwind, so a request that stopped turns would hold the
  project's command lane for as long as every stop took. The periodic pass
  stops turns concurrently, outside the project's lock.
* Release resumes exactly the goals carrying its mark, then wakes the
  subagent deliveries and queued follow-ups it deferred. A response the hold
  stopped does not send the follow-ups behind it to review; a queue the
  operator paused, or whose response the operator stopped, still waits for
  them. Each resumed goal's next turn starts in the background, all at once,
  after the project's lock is free: preparing a turn can take a minute in a
  busy project, and a request that waited for every one held the project's
  command lane for the sum of them (releasing 30 chats once took 17 minutes).

The record keeps what the hold paused, stopped and restored, so a deployment
record reads it from Core instead of from an agent's summary.

A chat hold (``session_id`` set) does the same for one chat and the subagent
and goal-child chats beneath it, so an operator whose priorities shift can
freeze current research and keep starting new work in the project. Chat holds
placed together share a ``batch_id`` and release together. A goal whose hold
is released while another hold still covers it moves to that hold instead of
losing its mark.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from fastapi import APIRouter
from pydantic import BaseModel, Field

from .async_utils import cancel_and_join
from .butler_check_summary import TERMINAL_STATUSES
from .chat import core_resumes_turn
from .chat_goals import ChatGoalService, saved_goal_dispatch
from .diagnostics import create_diagnostic_task, record_caught_exception
from .domain import (
    ButlerRecoveryCase,
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatQueue,
    ChatSession,
    ChatSubagent,
    ChatSubagentStatus,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    ProjectHold,
    ProjectHoldGoal,
    ProjectHoldRestore,
    ProjectHoldTurn,
    utc_now,
)
from .project_hold_gate import (
    HOLD_MARKER,
    active_hold,
    active_holds,
    hold_chain,
)
from .recovery_markers import OPERATOR_RECOVERY_PAUSE
from .storage import ConflictError, NotFoundError, revise_latest

ACTIVE_TURN_STATUSES = [
    ChatTurnStatus.QUEUED.value,
    ChatTurnStatus.ROUTING.value,
    ChatTurnStatus.WAITING_APPROVAL.value,
    ChatTurnStatus.WAITING_CALLBACK.value,
    ChatTurnStatus.FINALIZING.value,
]
STOP_REASON = "Stopped by a project hold"
MAX_CHAT_HOLDS = 200
# Turns one pass stops at the same time. Each stop mostly waits for its own
# turn to unwind, so a few run together without loading the store.
STOP_CONCURRENCY = 8
# How long shutdown lets a cancelled start or stop unwind before it cancels again.
UNWIND_SECONDS = 10.0


class HoldPlace(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    deployment_id: str | None = Field(default=None, max_length=200)
    grace_seconds: int = Field(default=180, ge=0, le=3600)


class HoldRelease(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class ChatHoldPlace(BaseModel):
    """Hold chosen chats, or every chat with work running now."""

    session_ids: list[str] = Field(default_factory=list, max_length=MAX_CHAT_HOLDS)
    all_active: bool = False
    reason: str = Field(default="Priorities changed", min_length=1, max_length=500)
    grace_seconds: int = Field(default=180, ge=0, le=3600)


class ChatHoldRelease(BaseModel):
    """Release a batch, or the holds on chosen chats (both may be given)."""

    batch_id: str | None = Field(default=None, max_length=200)
    session_ids: list[str] = Field(default_factory=list, max_length=MAX_CHAT_HOLDS)
    reason: str | None = Field(default=None, max_length=500)
    # The operator's Release also resumes each released chat's own goal when
    # it was already paused or blocked: a hold restores only what it paused.
    resume_paused: bool = False


class ProjectHoldService:
    def __init__(
        self,
        store: Any,
        *,
        stop_provider_turn: Callable[[str], Awaitable[Any]],
        stop_harness_turn: Callable[[str, str], Awaitable[Any]],
        dispatch_goal: Callable[[str, str], Awaitable[Any]] | None = None,
        wake_subagents: Callable[[str], Awaitable[None]] | None = None,
        wake_queues: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.goals = ChatGoalService(store)
        self.stop_provider_turn = stop_provider_turn
        self.stop_harness_turn = stop_harness_turn
        self.dispatch_goal = dispatch_goal
        self.wake_subagents = wake_subagents
        self.wake_queues = wake_queues
        self._locks: dict[str, asyncio.Lock] = {}
        # Turns a pass is stopping now, so an overlapping pass skips them.
        self._stopping: set[str] = set()
        # The periodic pass per project, so a slow one is never started twice.
        self._passes: dict[str, asyncio.Task[Any]] = {}
        # Background starts of goals a release resumed.
        self._dispatches: set[asyncio.Task[Any]] = set()
        self._closed = False

    def startup(self) -> None:
        self._closed = False

    async def shutdown(self) -> None:
        """End the background goal starts and passes before their services stop.

        Neither loses work: a resume saves its turn on the goal, which the
        idle-goal passes start after the restart, and a hold's next pass stops
        what this one left. Only the record of the turns the ended pass had
        already stopped (``interrupted_turns``) can be missing.
        """

        self._closed = True
        tasks = [
            task
            for task in (*self._dispatches, *self._passes.values())
            if not task.done()
        ]
        # A database driver can lose one cancellation. Cancelling again too soon
        # would cut short the cleanup of a start or stop that did receive it.
        await asyncio.gather(
            *(cancel_and_join(task, interval=UNWIND_SECONDS) for task in tasks),
            return_exceptions=True,
        )

    def _lock(self, project_id: str) -> asyncio.Lock:
        return self._locks.setdefault(project_id, asyncio.Lock())

    async def _active_turns(self, project_id: str) -> list[ChatTurn]:
        return await self.store.find_entities(
            ChatTurn, {"status": ACTIVE_TURN_STATUSES}, engagement_id=project_id
        )

    async def _running_goals(self, project_id: str) -> list[ChatGoal]:
        return await self.store.find_entities(
            ChatGoal,
            {"status": ChatGoalStatus.RUNNING.value},
            engagement_id=project_id,
        )

    async def view(self, project_id: str) -> dict[str, Any]:
        # A read refreshes statuses but never waits on stops.
        hold = await self.tick(project_id, stop=False)
        latest = hold
        if latest is None:
            recent = await self.store.find_entities(
                ProjectHold, {}, engagement_id=project_id, newest_first=True, limit=1
            )
            latest = recent[0] if recent else None
        chat_holds = [
            item.model_dump(mode="json")
            for item in await active_holds(self.store, project_id)
            if item.session_id
        ]
        return {
            "project_id": project_id,
            "held": hold is not None,
            "hold": latest.model_dump(mode="json") if latest is not None else None,
            "chat_holds": chat_holds,
            "active_turns": len(await self._active_turns(project_id)),
            "running_goals": len(await self._running_goals(project_id)),
        }

    async def chat_view(self, session_id: str) -> dict[str, Any]:
        """Whether this chat is held, and by which hold (its own or a parent's)."""

        session = await self.store.get(ChatSession, session_id)
        await self.tick(session.engagement_id, stop=False)
        hold = await active_hold(self.store, session.engagement_id, session_id)
        return {
            "session_id": session_id,
            "project_id": session.engagement_id,
            "held": hold is not None,
            "hold": hold.model_dump(mode="json") if hold is not None else None,
        }

    async def place(self, project_id: str, body: HoldPlace) -> ProjectHold:
        await self.store.get(Engagement, project_id)
        async with self._lock(project_id):
            existing = await active_hold(self.store, project_id)
            if existing is not None:
                if body.deployment_id and existing.deployment_id == body.deployment_id:
                    return existing
                raise ConflictError(
                    f"Project already has hold {existing.id} ({existing.reason})"
                )
            hold = await self.store.create(
                ProjectHold(
                    engagement_id=project_id,
                    reason=body.reason,
                    deployment_id=body.deployment_id,
                    grace_seconds=body.grace_seconds,
                    grace_until=utc_now() + timedelta(seconds=body.grace_seconds),
                )
            )
            hold = await self._pause_running_goals(hold)
        return await self.tick(project_id, stop=False) or hold

    async def place_chats(
        self, project_id: str, body: ChatHoldPlace
    ) -> tuple[str, list[ProjectHold]]:
        """Hold each chosen chat (with its subagents); one batch, no prompt."""

        await self.store.get(Engagement, project_id)
        if body.all_active:
            targets = await self._active_roots(project_id)
        else:
            targets = list(dict.fromkeys(body.session_ids))
            for session_id in targets:
                session = await self.store.get(ChatSession, session_id)
                if session.engagement_id != project_id:
                    raise NotFoundError(f"chat_sessions entity not found: {session_id}")
        batch_id = str(uuid4())
        holds: list[ProjectHold] = []
        async with self._lock(project_id):
            existing = {
                item.session_id: item
                for item in await active_holds(self.store, project_id)
                if item.session_id
            }
            for session_id in targets:
                hold = existing.get(session_id)
                if hold is None:
                    hold = await self.store.create(
                        ProjectHold(
                            engagement_id=project_id,
                            session_id=session_id,
                            batch_id=batch_id,
                            reason=body.reason,
                            grace_seconds=body.grace_seconds,
                            grace_until=utc_now()
                            + timedelta(seconds=body.grace_seconds),
                        )
                    )
                    hold = await self._pause_running_goals(hold)
                holds.append(hold)
        await self.tick(project_id, stop=False)
        return batch_id, [await self.store.get(ProjectHold, hold.id) for hold in holds]

    async def release_chats(
        self, project_id: str, body: ChatHoldRelease
    ) -> list[ProjectHold]:
        """Release the chat holds in a batch and/or on the chosen chats."""

        wanted = set(body.session_ids)
        chosen = [
            hold
            for hold in await active_holds(self.store, project_id)
            if hold.session_id
            and (
                (body.batch_id is not None and hold.batch_id == body.batch_id)
                or hold.session_id in wanted
            )
        ]
        released: list[ProjectHold] = []
        starts: list[tuple[str, str]] = []
        for hold in chosen:
            released_hold = await self._release(
                project_id, hold.id, HoldRelease(reason=body.reason), starts
            )
            if body.resume_paused:
                released_hold = await self._resume_released_chat(
                    released_hold, starts
                )
            released.append(released_hold)
        self._start_dispatches(starts)
        if chosen:
            await self._wake(project_id)
        return released

    def _start_dispatches(self, starts: list[tuple[str, str]]) -> None:
        """Start the resumed goals' next turns together, without waiting.

        The release is saved before this runs, so a slow or failed start never
        holds the request, the project's lock or its command lane.
        """

        if not starts or self.dispatch_goal is None or self._closed:
            return
        task = create_diagnostic_task(
            self._dispatch_all(starts),
            feature="chat",
            event_code="chat.project_hold.dispatch",
            failure_message="Goals resumed by a released hold could not start.",
            name="project-hold-dispatch",
        )
        self._dispatches.add(task)
        task.add_done_callback(self._dispatches.discard)

    async def _dispatch_all(self, starts: list[tuple[str, str]]) -> None:
        # ``return_exceptions`` makes a cancelled gather wait for every start to
        # unwind; without it the first one to end would leave the rest running.
        await asyncio.gather(
            *(self._dispatch_one(session_id, text) for session_id, text in starts),
            return_exceptions=True,
        )

    async def _dispatch_one(self, session_id: str, instruction: str) -> None:
        assert self.dispatch_goal is not None
        try:
            await self.dispatch_goal(session_id, instruction)
        except Exception as exc:
            # diagnostic-expected: the goal stays running and the outcome
            # is recorded; the operator sees it in the chat.
            record_caught_exception(
                "chat",
                "chat.project_hold.dispatch_failed",
                "A goal resumed by a released hold could not start its next turn.",
                exc,
                stage="project-hold",
                metadata={"session_id": session_id},
            )

    async def settle_dispatches(self) -> None:
        """Wait for the background goal starts begun so far (tests)."""

        while self._dispatches:
            await asyncio.gather(*list(self._dispatches), return_exceptions=True)

    async def _resume_released_chat(
        self, hold: ProjectHold, starts: list[tuple[str, str]]
    ) -> ProjectHold:
        """Resume the released chat's own paused or blocked goal.

        Only when no other hold still covers it and the hold did not already
        resume it. The outcome joins the hold's ``restored_goals``, so a goal
        Core could not resume (a spent budget, say) is reported, not hidden.
        """

        if not hold.session_id:
            return hold
        try:
            goal = await self.goals.get(hold.session_id)
        except NotFoundError:
            return hold
        if (
            goal.status not in {ChatGoalStatus.PAUSED, ChatGoalStatus.BLOCKED}
            or goal.metadata.get(HOLD_MARKER) is not None
            or any(item.goal_id == goal.id for item in hold.restored_goals)
            or await active_hold(self.store, goal.engagement_id, goal.session_id)
            is not None
        ):
            return hold
        try:
            await self._require_open_check(goal)
            interrupted = await self._resumed_by_core(goal)
            if interrupted is None or interrupted.goal_id != goal.id:
                resumed = await self.goals.write_latest(goal.session_id, "resume")
                starts.append((goal.session_id, _resume_turn(resumed)))
            # Otherwise recovery resumes it with its interrupted response.
            outcome = "resumed"
        except Exception as exc:
            # diagnostic-expected: the refusal is the outcome the operator sees.
            outcome = f"left paused: {str(exc)[:300] or type(exc).__name__}"
        restore = ProjectHoldRestore(goal_id=goal.id, outcome=outcome)
        return await revise_latest(
            self.store,
            ProjectHold,
            hold.id,
            lambda latest: {"restored_goals": [*latest.restored_goals, restore][-1000:]},
        )

    async def _active_roots(self, project_id: str) -> list[str]:
        """Top chats of every chat with a running goal or an active turn."""

        sessions = {goal.session_id for goal in await self._running_goals(project_id)}
        sessions.update(
            turn.session_id for turn in await self._active_turns(project_id)
        )
        roots: list[str] = []
        for session_id in sorted(sessions):
            root = (await hold_chain(self.store, session_id))[-1]
            if root not in roots:
                roots.append(root)
        return roots

    async def _covered(
        self, hold: ProjectHold, session_id: str, chains: dict[str, list[str]]
    ) -> bool:
        if not hold.session_id:
            return True
        if session_id not in chains:
            chains[session_id] = await hold_chain(self.store, session_id)
        return hold.session_id in chains[session_id]

    async def _pause_running_goals(
        self,
        hold: ProjectHold,
        *,
        running: list[ChatGoal] | None = None,
        chains: dict[str, list[str]] | None = None,
        taken: set[str] | None = None,
    ) -> ProjectHold:
        """Pause every running goal it covers with this hold's mark; record each.

        Child goals are paused before their parents: a parent's pause pauses
        its children without a mark, and release would then leave them paused.
        A pass over many holds passes one read of the running goals, the
        chats' lineage, and the goals an earlier hold of the pass already
        paused (``taken``), instead of reading them again for every hold.
        """

        paused = {item.goal_id for item in hold.paused_goals}
        added: list[ProjectHoldGoal] = []
        chains = {} if chains is None else chains
        taken = set() if taken is None else taken
        if running is None:
            running = await self._running_goals(hold.engagement_id)
        for goal in sorted(running, key=lambda item: -_goal_depth(item, running)):
            if goal.id in paused or goal.id in taken:
                continue
            if not await self._covered(hold, goal.session_id, chains):
                continue
            try:
                await self.goals.write_latest(
                    goal.session_id,
                    "pause",
                    reason=f"Paused by a project hold: {hold.reason}",
                    hold_id=hold.id,
                    check=lambda latest: _require_running(latest),
                )
            except (ConflictError, NotFoundError):
                # diagnostic-expected: the goal stopped running on its own.
                taken.add(goal.id)
                continue
            taken.add(goal.id)
            added.append(ProjectHoldGoal(goal_id=goal.id, session_id=goal.session_id))
        if not added:
            return hold

        def plan(latest: ProjectHold) -> dict[str, Any]:
            known = {item.goal_id for item in latest.paused_goals}
            return {
                "paused_goals": [
                    *latest.paused_goals,
                    *(item for item in added if item.goal_id not in known),
                ]
            }

        return await revise_latest(self.store, ProjectHold, hold.id, plan)

    async def tick(self, project_id: str, *, stop: bool = True) -> ProjectHold | None:
        """Advance every active hold in the project.

        One pass reads the project's running goals and active turns once and
        shares the chats' lineage across its holds. With ``stop`` it stops the
        covered turns whose grace has ended, concurrently and outside the
        project's lock, so placement, release and reads never wait for a stop
        to unwind. Reads and placement pass ``stop=False``.

        Returns the project-wide hold, or None when only chat holds (or none)
        are active.
        """

        chains: dict[str, list[str]] = {}
        async with self._lock(project_id):
            holds = await self._pause_for_holds(project_id, chains)
            covered = await self._covered_by_hold(project_id, holds, chains)
            due: dict[str, list[ChatTurn]] = {}
            if stop:
                now = utc_now()
                for hold in holds:
                    turns = [
                        turn
                        for turn in covered[hold.id]
                        if turn.id not in self._stopping
                    ]
                    if turns and now >= _grace_until(hold):
                        due[hold.id] = turns
            if not due:
                return await self._settle_statuses(holds, covered)
            targets = {turn.id: turn for turns in due.values() for turn in turns}
            self._stopping.update(targets)
        try:
            outcomes = await self._stop_turns(list(targets.values()))
        finally:
            self._stopping.difference_update(targets)
        async with self._lock(project_id):
            subagents = await self.store.find_entities(
                ChatSubagent,
                {"status": ChatSubagentStatus.RUNNING.value},
                engagement_id=project_id,
            )
            recorded: list[ProjectHold] = []
            for hold in holds:
                if hold.id in due:
                    hold = await self._record_stops(
                        hold, due[hold.id], outcomes, subagents, chains
                    )
                recorded.append(hold)
            covered = await self._covered_by_hold(project_id, recorded, chains)
            return await self._settle_statuses(recorded, covered)

    async def _pause_for_holds(
        self, project_id: str, chains: dict[str, list[str]]
    ) -> list[ProjectHold]:
        # A goal started or resumed in the moment before a hold existed is
        # caught here and paused under that hold as well.
        holds = await active_holds(self.store, project_id)
        if not holds:
            return []
        running = await self._running_goals(project_id)
        taken: set[str] = set()
        return [
            await self._pause_running_goals(
                hold, running=running, chains=chains, taken=taken
            )
            for hold in holds
        ]

    async def _covered_by_hold(
        self,
        project_id: str,
        holds: list[ProjectHold],
        chains: dict[str, list[str]],
    ) -> dict[str, list[ChatTurn]]:
        active = await self._active_turns(project_id) if holds else []
        covered: dict[str, list[ChatTurn]] = {}
        for hold in holds:
            covered[hold.id] = [
                turn
                for turn in active
                if await self._covered(hold, turn.session_id, chains)
            ]
        return covered

    async def _settle_statuses(
        self, holds: list[ProjectHold], covered: dict[str, list[ChatTurn]]
    ) -> ProjectHold | None:
        project_hold: ProjectHold | None = None
        for hold in holds:
            status = "holding" if covered[hold.id] else "held"
            if status != hold.status:
                hold = await revise_latest(
                    self.store, ProjectHold, hold.id, _status_change(status)
                )
            if not hold.session_id:
                project_hold = hold
        return project_hold

    async def _stop_turns(self, turns: list[ChatTurn]) -> dict[str, str]:
        """Stop each turn, a few at a time; return each turn's outcome.

        A stop waits for its turn's in-flight step and subagents to unwind,
        so stops run together instead of one after another.
        """

        limit = asyncio.Semaphore(STOP_CONCURRENCY)
        sessions = {turn.session_id for turn in turns}

        async def stop_one(turn: ChatTurn) -> tuple[str, str]:
            async with limit:
                marked = False
                try:
                    if await self._hold_interrupts(turn, sessions):
                        marked = await self._resume_queue_after(turn, True)
                    if turn.backend == ChatBackend.HARNESS and turn.harness_turn_id:
                        await self.stop_harness_turn(turn.harness_turn_id, STOP_REASON)
                    else:
                        await self.stop_provider_turn(turn.id)
                    return turn.id, "stopped"
                except Exception as exc:
                    record_caught_exception(
                        "chat",
                        "chat.project_hold.stop_failed",
                        "A project hold could not stop a running turn; the next tick retries.",
                        exc,
                        stage="project-hold",
                    )
                    if marked:
                        await self._resume_queue_after(turn, False)
                    return turn.id, f"stop failed: {type(exc).__name__}"

        # Joined as in ``_dispatch_all``: a cancelled pass leaves no stop running.
        outcomes = await asyncio.gather(
            *(stop_one(turn) for turn in turns), return_exceptions=True
        )
        stopped: dict[str, str] = {}
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
            stopped[outcome[0]] = outcome[1]
        return stopped

    async def _hold_interrupts(self, turn: ChatTurn, stopping: set[str]) -> bool:
        """Whether this pass, not the operator, is what ends ``turn``.

        A turn that ended while it waited its place in the pass was stopped by
        the operator, unless the pass is stopping a chat above it: that stop
        ends its subagents' turns too.
        """

        try:
            latest = await self.store.get(ChatTurn, turn.id)
        except NotFoundError:  # diagnostic-expected: the chat was removed; it has no follow-ups to send
            return False
        if latest.status.value in ACTIVE_TURN_STATUSES:
            return True
        parents = (await hold_chain(self.store, turn.session_id))[1:]
        return not stopping.isdisjoint(parents)

    async def _resume_queue_after(self, turn: ChatTurn, stopping: bool) -> bool:
        """Let the chat's follow-ups go on from a response this hold stops.

        The queue otherwise reads the stop as the operator's and waits for
        review. Its own pause is left as it is. Saved before the stop, so a
        release or a restart while the turn unwinds finds it; taken back when
        the stop failed and the turn still runs, because the operator may be
        the one who stops it then. Returns whether the queue was changed.
        """

        changed = False

        def plan(latest: ChatQueue) -> dict[str, Any] | None:
            nonlocal changed
            changed = (latest.resume_after_turn_id == turn.id) != stopping
            if not changed:
                return None
            return {"resume_after_turn_id": turn.id if stopping else None}

        try:
            if not stopping:
                latest_turn = await self.store.get(ChatTurn, turn.id)
                if latest_turn.status.value not in ACTIVE_TURN_STATUSES:
                    return False
            await revise_latest(
                self.store, ChatQueue, f"chat-queue-{turn.session_id}", plan
            )
        except NotFoundError:  # diagnostic-expected: the chat has no follow-up queue
            return False
        except Exception as exc:
            # The hold still stops the turn; its follow-ups wait for review.
            record_caught_exception(
                "chat",
                "chat.project_hold.follow_ups_failed",
                "A project hold could not mark the follow-ups behind a response it stops.",
                exc,
                stage="project-hold",
                metadata={"session_id": turn.session_id},
            )
            return False
        return changed

    async def _record_stops(
        self,
        hold: ProjectHold,
        turns: list[ChatTurn],
        outcomes: dict[str, str],
        subagents: list[ChatSubagent],
        chains: dict[str, list[str]],
    ) -> ProjectHold:
        stopped = [
            ProjectHoldTurn(
                turn_id=turn.id, session_id=turn.session_id, outcome=outcomes[turn.id]
            )
            for turn in turns
        ]
        covered_subagents = [
            record.id
            for record in subagents
            if await self._covered(hold, record.parent_session_id, chains)
        ]

        def plan(latest: ProjectHold) -> dict[str, Any]:
            seen = {(item.turn_id, item.outcome) for item in latest.interrupted_turns}
            return {
                "interrupted_turns": [
                    *latest.interrupted_turns,
                    *(
                        item
                        for item in stopped
                        if (item.turn_id, item.outcome) not in seen
                    ),
                ][-5000:],
                "stopped_subagents": sorted(
                    {*latest.stopped_subagents, *covered_subagents}
                )[:5000],
            }

        return await revise_latest(self.store, ProjectHold, hold.id, plan)

    async def release(
        self, project_id: str, hold_id: str, body: HoldRelease
    ) -> ProjectHold:
        starts: list[tuple[str, str]] = []
        hold = await self._release(project_id, hold_id, body, starts)
        self._start_dispatches(starts)
        await self._wake(project_id)
        return hold

    async def _release(
        self,
        project_id: str,
        hold_id: str,
        body: HoldRelease,
        starts: list[tuple[str, str]],
    ) -> ProjectHold:
        """Save the release and resume its goals; ``starts`` collects their turns."""

        async with self._lock(project_id):
            hold = await self.store.get(ProjectHold, hold_id)
            if hold.engagement_id != project_id:
                raise NotFoundError(f"project_holds entity not found: {hold_id}")
            if hold.status != "released":
                # Released first: the goal gate admits resumes only once no
                # hold is active, and only for goals carrying this hold's mark.
                hold = await revise_latest(
                    self.store,
                    ProjectHold,
                    hold.id,
                    lambda latest: (
                        None
                        if latest.status == "released"
                        else {
                            "status": "released",
                            "released_at": utc_now(),
                            "release_reason": body.reason,
                        }
                    ),
                )
            restored = await self._restore_goals(hold, starts)
            if restored:
                hold = await revise_latest(
                    self.store,
                    ProjectHold,
                    hold.id,
                    lambda latest: {
                        "restored_goals": [*latest.restored_goals, *restored][-1000:]
                    },
                )
        return hold

    async def _restore_goals(
        self, hold: ProjectHold, starts: list[tuple[str, str]]
    ) -> list[ProjectHoldRestore]:
        """Resume every goal still carrying this hold's mark, and only those.

        Parents resume before their children. A goal another active hold still
        covers moves to that hold, whose release resumes it. Each resumed
        goal's next turn joins ``starts``; the caller starts them after the
        project's lock is free.
        """

        restored: list[ProjectHoldRestore] = []
        marked = await self.store.find_entities(
            ChatGoal,
            {f"metadata.{HOLD_MARKER}": hold.id},
            engagement_id=hold.engagement_id,
        )
        for goal in sorted(marked, key=lambda item: _goal_depth(item, marked)):
            other = await active_hold(self.store, goal.engagement_id, goal.session_id)
            if other is not None and other.id != hold.id:
                outcome = await self._move_mark(goal, hold.id, other)
                restored.append(ProjectHoldRestore(goal_id=goal.id, outcome=outcome))
                continue
            try:
                await self._require_open_check(goal)
                interrupted = await self._resumed_by_core(goal)
                if interrupted is not None and interrupted.goal_id == goal.id:
                    # Recovery resumes the goal together with its own response.
                    # Resuming it here would start it without that response.
                    await self._clear_mark(goal.id, hold.id, interrupted.error)
                else:
                    resumed = await self.goals.write_latest(
                        goal.session_id,
                        "resume",
                        hold_id=hold.id,
                        allow_pending_recovery=interrupted is not None,
                        check=lambda latest: _require_resumable(latest, hold.id),
                    )
                    if interrupted is None:
                        starts.append((goal.session_id, _resume_turn(resumed)))
                    # Otherwise the goal continues, with the instruction its
                    # resume saved, once Core has finished that response.
                outcome = "resumed"
            except Exception as exc:
                # diagnostic-expected: the refusal is recorded in the hold's
                # restored_goals. A goal that cannot resume (a spent budget,
                # say) stays paused without the mark, so its operator can
                # resume it normally.
                outcome = f"left paused: {str(exc)[:300] or type(exc).__name__}"
                await self._clear_mark(goal.id, hold.id)
            restored.append(ProjectHoldRestore(goal_id=goal.id, outcome=outcome))
        return restored

    async def _require_open_check(self, goal: ChatGoal) -> None:
        """Refuse to resume a Butler check's goal once that check has closed.

        A hold that stops a scheduled check closes its case while the goal is
        paused. Only the case continues its goal, so a resumed one would never
        run again, yet still count as a running check and block every later one.
        """

        case_id = goal.metadata.get("butler_check_case_id")
        if not isinstance(case_id, str):
            return
        case = await self.store.find_entity(ButlerRecoveryCase, "id", case_id)
        if case is not None and case.status in TERMINAL_STATUSES:
            raise ConflictError("its scheduled Butler check already ended")

    async def _resumed_by_core(self, goal: ChatGoal) -> ChatTurn | None:
        """The interrupted response of the goal's chat that recovery resumes.

        Usually the goal's own, which resumes the goal with it.
        """

        for turn in await self.store.list_session_entities(
            ChatTurn, goal.session_id, statuses=[ChatTurnStatus.INTERRUPTED.value]
        ):
            if core_resumes_turn(turn, goal if turn.goal_id == goal.id else None):
                return turn
        return None

    async def _move_mark(self, goal: ChatGoal, hold_id: str, other: ProjectHold) -> str:
        def plan(latest: ChatGoal) -> dict[str, Any] | None:
            if latest.metadata.get(HOLD_MARKER) != hold_id:
                return None
            return {"metadata": {**latest.metadata, HOLD_MARKER: other.id}}

        try:
            await revise_latest(self.store, ChatGoal, goal.id, plan)
            await revise_latest(
                self.store,
                ProjectHold,
                other.id,
                lambda latest: (
                    None
                    if any(item.goal_id == goal.id for item in latest.paused_goals)
                    else {
                        "paused_goals": [
                            *latest.paused_goals,
                            ProjectHoldGoal(
                                goal_id=goal.id, session_id=goal.session_id
                            ),
                        ]
                    }
                ),
            )
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.project_hold.mark_move_failed",
                "A goal could not move to the hold that still covers it; release again to retry.",
                exc,
                stage="project-hold",
            )
            return f"move failed: {type(exc).__name__}"
        return f"still held by {other.id}"

    async def _clear_mark(
        self, goal_id: str, hold_id: str, reason: str | None = None
    ) -> None:
        """Take the hold's mark off a goal it leaves paused, for ``reason``."""

        def plan(latest: ChatGoal) -> dict[str, Any] | None:
            if latest.metadata.get(HOLD_MARKER) != hold_id:
                return None
            return {
                "metadata": {
                    key: value
                    for key, value in latest.metadata.items()
                    if key != HOLD_MARKER
                },
                **({"blocked_reason": reason} if reason else {}),
            }

        try:
            await revise_latest(self.store, ChatGoal, goal_id, plan)
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.project_hold.mark_clear_failed",
                "A goal kept a released hold's mark; release the hold again to clear it.",
                exc,
                stage="project-hold",
            )

    async def _wake(self, project_id: str) -> None:
        if self.wake_subagents is not None:
            await self.wake_subagents(project_id)
        if self.wake_queues is not None:
            self.wake_queues()

    async def tick_all(self) -> None:
        """Start a pass for every project with an active hold.

        Called from Core's periodic chat pass. Each project's pass runs in the
        background: stopping turns can take minutes, and the schedules and
        recovery that share the periodic loop must not wait for it. A project
        whose previous pass is still running is not started again.
        """

        holds = await self.store.find_entities(
            ProjectHold, {"status": ["holding", "held"]}
        )
        if self._closed:  # Core began stopping while the holds were read.
            return
        for project_id in sorted({hold.engagement_id for hold in holds}):
            previous = self._passes.get(project_id)
            if previous is not None and not previous.done():
                continue
            self._passes[project_id] = create_diagnostic_task(
                self._tick_recorded(project_id),
                feature="chat",
                event_code="chat.project_hold.pass",
                failure_message="A project hold pass stopped unexpectedly.",
                name=f"nebula-project-hold-{project_id}",
            )

    async def wait_for_passes(self) -> None:
        """Wait for the background passes ``tick_all`` started."""

        running = [task for task in self._passes.values() if not task.done()]
        if running:
            await asyncio.gather(*running, return_exceptions=True)

    async def _tick_recorded(self, project_id: str) -> None:
        try:
            await self.tick(project_id)
        except Exception as exc:
            record_caught_exception(
                "chat",
                "chat.project_hold.tick_failed",
                "A project hold pass failed; the next pass retries.",
                exc,
                stage="project-hold",
            )


def _status_change(
    status: str,
) -> Callable[[ProjectHold], dict[str, Any] | None]:
    def plan(latest: ProjectHold) -> dict[str, Any] | None:
        if latest.status in {"released", status}:
            return None
        return {"status": status, "held_at": utc_now() if status == "held" else None}

    return plan


def _grace_until(hold: ProjectHold) -> datetime:
    return hold.grace_until or hold.created_at + timedelta(seconds=hold.grace_seconds)


def _resume_turn(goal: ChatGoal) -> str:
    """The instruction the resume saved on the goal, with what it answers."""

    saved = saved_goal_dispatch(goal)
    return saved[1] if saved is not None else goal.resume_instruction


def _goal_depth(goal: ChatGoal, goals: list[ChatGoal]) -> int:
    """How many of ``goals`` are ancestors of ``goal`` (0 for a top goal)."""

    by_id = {item.id: item for item in goals}
    depth = 0
    parent = goal.parent_goal_id
    while parent in by_id and depth < len(goals):
        depth += 1
        parent = by_id[parent].parent_goal_id
    return depth


def _require_running(goal: ChatGoal) -> None:
    if goal.status != ChatGoalStatus.RUNNING:
        raise ConflictError("goal is no longer running")


def _require_resumable(goal: ChatGoal, hold_id: str) -> None:
    if goal.metadata.get(HOLD_MARKER) != hold_id:
        raise ConflictError("goal no longer carries this hold's mark")
    if goal.metadata.get(OPERATOR_RECOVERY_PAUSE):
        raise ConflictError("the operator paused this goal during project recovery")


def project_holds_router(service: ProjectHoldService) -> APIRouter:
    router = APIRouter(tags=["project-holds"])

    @router.get("/engagements/{project_id}/hold")
    async def read_hold(project_id: str) -> dict[str, Any]:
        return await service.view(project_id)

    @router.post("/engagements/{project_id}/hold")
    async def place_hold(project_id: str, body: HoldPlace) -> dict[str, Any]:
        await service.place(project_id, body)
        return await service.view(project_id)

    @router.post("/engagements/{project_id}/holds")
    async def place_chat_holds(project_id: str, body: ChatHoldPlace) -> dict[str, Any]:
        batch_id, holds = await service.place_chats(project_id, body)
        return {
            "batch_id": batch_id,
            "holds": [hold.model_dump(mode="json") for hold in holds],
            **await service.view(project_id),
        }

    @router.post("/engagements/{project_id}/holds/release")
    async def release_chat_holds(
        project_id: str, body: ChatHoldRelease
    ) -> dict[str, Any]:
        released = await service.release_chats(project_id, body)
        return {
            "released": [hold.model_dump(mode="json") for hold in released],
            **await service.view(project_id),
        }

    @router.get("/chat-sessions/{session_id}/hold")
    async def read_chat_hold(session_id: str) -> dict[str, Any]:
        return await service.chat_view(session_id)

    @router.post("/engagements/{project_id}/hold/{hold_id}/release")
    async def release_hold(
        project_id: str, hold_id: str, body: HoldRelease
    ) -> dict[str, Any]:
        await service.release(project_id, hold_id, body)
        return await service.view(project_id)

    return router
