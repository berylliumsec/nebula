"""Butler monitors: standing instructions that wake a Butler thread.

An operator asks Butler, in a Butler thread, to keep an eye on goal work and
act when something is true ("watch this goal until it writes a report, then
open it for review", "keep me posted on this project"). A monitor keeps that
instruction. See ``docs/design/butler-monitors.md``.

Rules:

* **Target.** One goal, or every goal of a project, in the thread's project
  (its focus project for a Butler home thread) or one of that project's
  sub-projects. Only a home thread can reach sub-projects: it runs on Butler's
  own worker, which may read any project's committed rows. A project-local
  Butler thread can watch only its own project.
* **Activity.** Any write to a watched goal (each goal turn, check-in, plan or
  status change bumps the goal) after ``seen_through`` is new activity. A goal
  target that completes, is cancelled or is deleted has ended.
* **One wake per thread.** A pass queues at most one follow-up into a thread
  (``chat_queue.py``), covering every monitor of that thread with new
  activity, and queues no other until that one settles. Activity that arrives
  meanwhile joins the next wake. This only removes duplicates; there is no
  minimum interval.
* **Verdict.** Butler resolves each monitor in the wake with
  ``nebula.monitors.resolve``: ``continue`` or ``done``. A wake that settles
  without a verdict counts as ``continue`` so the same activity is not offered
  forever; the history records ``no_verdict``. A target that ended closes the
  monitor ``target_ended`` after its final wake unless Butler said ``done``.
* **Lifecycle.** Archiving or deleting the thread cancels its monitors.
  Cancelling withdraws a check still queued for the monitor. Holds
  and deploys need nothing here: the wake is a durable queue item and the
  monitor is a row.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import nullcontext
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from .chat_goals import OPEN_GOAL_STATUSES
from .database import EntityRow
from .deployment_protocol import BUTLER_HOME_PROJECT
from .diagnostics import record_caught_exception
from .domain import (
    MONITOR_DEFAULT_EVENTS,
    MONITOR_EVENTS,
    ButlerMonitor,
    ChatAgentMessage,
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatMessage,
    ChatQueue,
    ChatRole,
    ChatSession,
    ChatSubagent,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    EngagementStatus,
    HarnessInteraction,
    HarnessInteractionStatus,
    HarnessProfile,
    ProviderProfile,
    RiskClass,
    utc_now,
)
from .execution_scope import observer_reads
from .storage import ConflictError, NebulaStore, NotFoundError
from .tools import AnalysisTool, IdempotencyBehavior, ToolSpec

MONITOR_CONTEXT_KIND = "butler_monitor"
WAKE_KEY_PREFIX = "butler-monitor-wake:"  # chat_queue.MONITOR_WAKE_KEY_PREFIX
ACTIVE_LIMIT_PER_THREAD = 20
SUB_PROJECT_LIMIT = 500
CHANGED_GOALS_SHOWN = 8
EXCERPT_CHARACTERS = 800
HISTORY_LIMIT = 20
# Turns without progress before a goal counts as stalled.
STALL_TURNS = 3
# Wakes that could not run before Core moves past that activity.
FAILED_WAKE_LIMIT = 3
# Goals whose marks a project monitor keeps.
MARKS_LIMIT = 500
EVENT_LABELS = {
    "status": "status changed",
    "started": "goal started",
    "step": "moved to another plan step",
    "blocked": "blocked or block reason changed",
    "completion": "claimed completion or awaits completion review",
    "evidence": "recorded new evidence",
    "subgoals": "started or ended a sub-goal",
    "stalled": f"no progress for {STALL_TURNS} turns",
    "needs_you": "waiting for the operator's approval",
    "quiet_subagent": (
        "a bulk subagent made many tool calls without a report (bulk check-in; "
        "it keeps running)"
    ),
    "replies": "new reply",
    "deleted": "goal deleted",
    "subagent_met": "the subagent declared its goal met",
    "subagent_blocked": "the subagent declared its goal blocked",
    "subagent_not_met": "the subagent stopped before its goal was met",
}
ENDED_GOAL_STATUSES = {ChatGoalStatus.COMPLETED.value, ChatGoalStatus.CANCELLED.value}
MONITOR_ACTION_NAMES = frozenset(
    {
        "nebula.monitors.list",
        "nebula.monitors.targets",
        "nebula.monitors.create",
        "nebula.monitors.update",
        "nebula.monitors.cancel",
        "nebula.monitors.resolve",
    }
)

WAKE_INSTRUCTIONS = (
    "Core sent this because an event the operator's monitor watches happened "
    "(each goal lists its events). It is not an operator message. For each "
    "monitor below, judge "
    "the operator's instruction against the new activity; read the goal "
    "further (its chat, Work or reports) when the summary is not enough. When "
    "the instruction's condition is met, do what it asks, including any step "
    "you added to it for yourself; a step you promised in an earlier reply in "
    "this thread whose condition is now met is yours to take too. Then resolve every "
    "monitor listed with nebula.monitors.resolve through "
    "nebula.capabilities.change: verdict 'done' when the instruction is "
    "complete, otherwise 'continue', with a one-line note. If there is nothing "
    "new for the operator, reply in one short line. "
    "A monitor stopped after this check was queued is gone from "
    "nebula.monitors.list: do not act on its instruction. A bulk check-in "
    "means a goal's bulk-tier subagent made many tool calls without a report; "
    "it keeps running. Unless the instruction says otherwise, have the goal "
    "ask that subagent to report what it has, then start the remaining work "
    "on the deep tier. A watched subagent (subagent_id in new_activity) also "
    "reported to its main agent, which may already be acting on it: read both "
    "before you step in, then use nebula.work.update_subagent_goal to change "
    "its goal."
)


# Butler's own promises. A Butler reply ends its turn, and Core runs nothing a
# reply only promises: live replies ended "Next: I'll run the review" and
# nothing ran it. After a thread reply that promises a step, Core queues one
# check that has Butler take the step or hold it in a monitor.
PROMISE_KEY_PREFIX = WAKE_KEY_PREFIX + "promise:"
MESSAGE_KEY_PREFIX = WAKE_KEY_PREFIX + "message:"  # chat_queue.MESSAGE_WAKE_KEY_PREFIX
# A context attachment holds at most 20,000 characters.
MESSAGE_PACKET_CHARACTERS = 19_500
MESSAGE_INSTRUCTIONS = (
    "Core sent this because another agent in the project messaged this "
    "conversation while it was idle, and may be waiting for the answer. It is "
    "not an operator message. Handle it under your mandate, then answer the "
    "sender with agent.send (send_agent_message) and its sender_session_id. If "
    "it needs no answer, say so here in one short line."
)
PROMISE_INSTRUCTIONS = (
    "Core sent this because your last reply in this thread promised the steps "
    "below, and Core runs nothing a reply only promises. It is not an operator "
    "message. For each step: if you can take it now, take it now. If it must "
    "wait for a goal event, hold it in this thread's monitor on that goal "
    "(nebula.monitors.update adds it to the instruction; nebula.monitors.create "
    "with until 'done' starts one). If you already took or held it, or it waits "
    "on the operator, leave it. Then reply in one short line: what you did, and "
    "which monitor holds each waiting step. Do not promise new steps."
)
PROMISE_STEP_LIMIT = 6
_FIRST_PERSON_FUTURE = re.compile(
    r"\b(?:I(?:'|\u2019)ll|I will|I(?:'|\u2019)m going to|I am going to)\s+(\w+)",
    re.IGNORECASE,
)
_NEXT_HEADING = re.compile(r"^\W*next(?: steps?)?\W*:", re.IGNORECASE)
# Reporting back is what the monitor itself does; it is not a held step.
_REPORT_VERBS = frozenset(
    {"tell", "update", "let", "keep", "report", "notify", "say", "flag", "ping", "share", "post"}
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")


def _is_promise_check(message: ChatMessage) -> bool:
    attachments = message.metadata.get("context_attachments")
    for item in attachments if isinstance(attachments, list) else []:
        if not isinstance(item, dict) or item.get("source_kind") != MONITOR_CONTEXT_KIND:
            continue
        try:
            packet = json.loads(str(item.get("text") or ""))
        except ValueError:  # diagnostic-expected: a clipped monitor packet is a monitor check
            continue
        if isinstance(packet, dict) and "promises" in packet:
            return True
    return False


def promised_steps(reply: str) -> list[str]:
    """The sentences of a Butler reply that promise a step Butler will take.

    A first-person future ("I'll", "I will", "I'm going to") or a "Next:" line
    is a promise, unless it only promises to report back.
    """

    steps: list[str] = []
    for raw in _SENTENCE.split(reply or ""):
        sentence = raw.replace("**", "").strip(" -*\t")
        if not sentence:
            continue
        verbs = [match.group(1).lower() for match in _FIRST_PERSON_FUTURE.finditer(sentence)]
        promise = any(verb not in _REPORT_VERBS for verb in verbs) or (
            not verbs and bool(_NEXT_HEADING.match(sentence))
        )
        if promise:
            steps.append(_clip(sentence, 300))
            if len(steps) == PROMISE_STEP_LIMIT:
                break
    return steps


class MonitorError(ValueError):
    """An operator or Butler request Core refuses, with a plain reason."""


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def is_home_thread(session: ChatSession) -> bool:
    return session.engagement_id == BUTLER_HOME_PROJECT


def thread_project(session: ChatSession) -> str:
    """The project a Butler thread is about."""

    if is_home_thread(session):
        focus = session.metadata.get("butler_focus_project")
        if isinstance(focus, str) and focus:
            return focus
        raise MonitorError(
            "this Butler thread has no project; pick a project in Butler first"
        )
    return session.engagement_id


def _reads(session: ChatSession):
    """Reads of other projects' rows: only Butler's own worker may make them."""

    return observer_reads() if is_home_thread(session) else nullcontext()


def monitor_view(monitor: ButlerMonitor) -> dict[str, Any]:
    return {
        "id": monitor.id,
        "revision": monitor.revision,
        "session_id": monitor.session_id,
        "target_kind": monitor.target_kind,
        "target_project_id": monitor.target_project_id,
        "target_goal_id": monitor.target_goal_id,
        "target_subagent_id": monitor.target_subagent_id,
        "target_label": monitor.target_label,
        "project_label": monitor.project_label,
        "instruction": monitor.instruction,
        "until": monitor.until,
        "status": monitor.status,
        "created_by": monitor.created_by,
        "created_at": _iso(monitor.created_at),
        "wake_count": monitor.wake_count,
        "waiting": monitor.pending_wake_key is not None,
        "last_checked_at": _iso(monitor.last_checked_at),
        "last_note": monitor.last_note,
        "last_error": monitor.last_error,
        "ended_at": _iso(monitor.ended_at),
        "history": monitor.history[-5:],
        "wake_on": list(monitor.wake_on),
        "reply_interval_minutes": monitor.reply_interval_minutes,
        "failed_wakes": monitor.failed_wakes,
    }


def clean_events(events: list[str] | None) -> list[str]:
    """Validated wake events, in canonical order; None means the defaults."""

    if events is None:
        return list(MONITOR_DEFAULT_EVENTS)
    unknown = sorted(set(events) - set(MONITOR_EVENTS))
    if unknown:
        raise MonitorError(
            "unknown monitor events: " + ", ".join(unknown)
            + "; choose from " + ", ".join(MONITOR_EVENTS)
        )
    chosen = [event for event in MONITOR_EVENTS if event in set(events)]
    if not chosen:
        raise MonitorError("choose at least one event to wake on")
    return chosen


# Events that mean a goal entered a state; leaving it (a resume, an answered
# approval) is not one.
ENTRY_EVENTS = frozenset({"stalled", "needs_you", "quiet_subagent"})


def _new_goal_mark(new: dict[str, Any]) -> dict[str, Any]:
    """The mark of a goal that has done nothing yet.

    A monitor that does not watch ``status`` compares a goal started after it
    with this, so the goal's start is no event but a block, an approval or
    evidence it already has is.
    """

    return {
        **new,
        "status": ChatGoalStatus.RUNNING.value,
        "blocked": "",
        "completion": [False, new["completion"][1]],
        "awaiting_review": False,
        "evidence": 0,
        "subgoals": 0,
        "subgoals_ended": 0,
        "stalled": False,
        "needs_you": False,
        "waiting_on": None,
        "quiet_subagent": [],
        "replies": None,
    }


def _another_wait(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Whether the goal waits on a different request than the one offered.

    Marks saved before ``waiting_on`` existed count as the same wait.
    """

    return bool(
        new.get("needs_you")
        and old.get("needs_you")
        and old.get("waiting_on")
        and old["waiting_on"] != new.get("waiting_on")
    )


def _goal_moved(monitor: ButlerMonitor, goal: ChatGoal, through: datetime) -> bool:
    """Whether a goal was saved since the monitor last looked at it.

    Marks saved before they carried a revision are compared by time.
    """

    seen = monitor.goal_marks.get(goal.id, {}).get("revision")
    if isinstance(seen, int):
        return goal.revision != seen
    return monitor.seen_through < goal.updated_at <= through


def _event_changed(event: str, old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Whether one event's fields moved since the mark ``old``.

    ``awaiting_review`` and ``subgoals_ended`` are missing from marks saved
    before they existed; what such a mark cannot tell apart is no event.
    """

    if event == "completion":
        # Only an agent's held completion is awaited, and it blocks the goal.
        awaited = old.get("awaiting_review", old.get("status") == "blocked")
        claimed = old.get("completion") or [False]
        return claimed[0] != new["completion"][0] or bool(
            new.get("awaiting_review") and not awaited
        )
    if event == "subgoals":
        ended = new.get("subgoals_ended", 0)
        return (
            old.get("subgoals") != new.get("subgoals")
            or old.get("subgoals_ended", ended) < ended
        )
    if event == "quiet_subagent":
        return old.get(event, new.get(event)) != new.get(event)
    if event == "needs_you" and _another_wait(old, new):
        return True
    return old.get(event) != new.get(event)


def goal_events(
    old: dict[str, Any] | None,
    new: dict[str, Any],
    wake_on: list[str],
    *,
    reply_interval_minutes: int,
    now: datetime,
) -> tuple[list[str], dict[str, Any]]:
    """The events between two marks, and the mark to record as offered.

    A reply held back by the interval keeps its old value in the recorded mark,
    so it is offered once the interval passes.
    """

    if old is None:
        return [], dict(new)
    # A bulk check-in is a kind of stall: monitors saved before it existed
    # wake for it when they watch stalls.
    watched = set(wake_on) | ({"quiet_subagent"} if "stalled" in wake_on else set())
    events = [
        event
        for event in MONITOR_EVENTS
        if event != "replies"
        and event in watched
        and _event_changed(event, old, new)
        and not (event in ENTRY_EVENTS and not new.get(event))
    ]
    if new.get("status") in ENDED_GOAL_STATUSES and old.get("status") != new.get("status"):
        events = events or ["status"]
    recorded = dict(new)
    if "replies" in wake_on and new.get("replies") != old.get("replies"):
        offered_at = old.get("replies_at")
        due = offered_at is None or (
            now - datetime.fromisoformat(offered_at)
        ).total_seconds() >= reply_interval_minutes * 60
        if events or due:
            events.append("replies")
            recorded["replies_at"] = now.isoformat()
        else:
            recorded["replies"] = old.get("replies")
            recorded["replies_at"] = offered_at
    else:
        recorded["replies_at"] = old.get("replies_at")
    return events, recorded


class ButlerMonitorService:
    def __init__(self, store: NebulaStore, queue: Any = None) -> None:
        self.store = store
        self.queue = queue

    # ----- reads -------------------------------------------------------------

    async def _thread(self, session_id: str) -> ChatSession:
        try:
            session = await self.store.get(ChatSession, session_id)
        except NotFoundError as exc:
            raise MonitorError("Butler thread not found") from exc
        if session.metadata.get("control_assistant") is not True:
            raise MonitorError("monitors belong to Butler threads")
        if session.parent_session_id:
            raise MonitorError("monitors belong to a root Butler thread")
        return session

    async def thread_monitors(
        self, session_id: str, *, include_ended: bool = False
    ) -> list[ButlerMonitor]:
        rows = await self.store.list_session_entities(
            ButlerMonitor, session_id, statuses=["active"], newest_first=True, limit=100
        )
        if include_ended:
            rows += await self.store.list_session_entities(
                ButlerMonitor,
                session_id,
                statuses=["done", "target_ended", "cancelled"],
                newest_first=True,
                limit=100,
            )
            rows.sort(key=lambda row: (row.created_at, row.id), reverse=True)
        return rows

    async def goal_watchers(self, goal_session_id: str) -> list[dict[str, Any]]:
        """Active monitors watching a goal chat's goal, with the thread that holds each.

        Reads the goal's own project: a monitor on the goal itself, or on any
        goal in that project. Monitors held in Butler's home project are not
        visible from the project's worker and are not listed here.
        """

        goals = await self.store.find_entities(
            ChatGoal, {"session_id": goal_session_id}, limit=1
        )
        if not goals:
            return []
        goal = goals[0]
        monitors = await self.store.find_entities(
            ButlerMonitor,
            {"status": "active"},
            engagement_id=goal.engagement_id,
            limit=200,
        )
        # A monitor on one subagent does not watch its main goal.
        monitors = [item for item in monitors if item.target_subagent_id is None]
        holders = {
            monitor.session_id for monitor in monitors if monitor.target_goal_id == goal.id
        }
        # A project monitor does not wake for a goal another thread monitors
        # by itself (see _claimed_elsewhere), so it is not listed for it.
        watching = [
            monitor
            for monitor in monitors
            if monitor.target_goal_id == goal.id
            or (
                monitor.target_kind == "project"
                and monitor.target_project_id == goal.engagement_id
                and not holders - {monitor.session_id}
            )
        ]
        items: list[dict[str, Any]] = []
        for monitor in sorted(watching, key=lambda row: row.created_at):
            try:
                thread = await self.store.get(ChatSession, monitor.session_id)
            except NotFoundError:
                continue
            if thread.metadata.get("archived_at"):
                continue
            items.append(
                {
                    **monitor_view(monitor),
                    "thread_title": thread.title or "Butler thread",
                }
            )
        return items

    async def _projects(self, session: ChatSession) -> dict[str, Engagement]:
        """The thread's project and, for a home thread, its sub-projects."""

        root_id = thread_project(session)
        with _reads(session):
            try:
                root = await self.store.get(Engagement, root_id)
            except NotFoundError as exc:
                raise MonitorError("this Butler thread's project no longer exists") from exc
            projects = {root.id: root}
            if not is_home_thread(session):
                return projects
            frontier = [root.id]
            while frontier and len(projects) < SUB_PROJECT_LIMIT:
                children = await self.store.find_entities(
                    Engagement, {"parent_engagement_id": frontier}
                )
                frontier = []
                for child in children:
                    if child.id in projects:
                        continue
                    if child.status == EngagementStatus.ARCHIVED:
                        continue
                    projects[child.id] = child
                    frontier.append(child.id)
        return projects

    async def _project_exists(self, session: ChatSession, project_id: str) -> bool:
        with _reads(session):
            try:
                await self.store.get(Engagement, project_id)
            except NotFoundError:  # diagnostic-expected: the answer is that it was deleted
                return False
        return True

    async def _goal_title(self, goal: ChatGoal) -> str:
        try:
            chat = await self.store.get(ChatSession, goal.session_id)
            if chat.title:
                return chat.title
        except NotFoundError:  # diagnostic-expected: the goal's chat was removed; its objective names it
            pass
        return _clip(goal.objective, 120)

    async def targets(self, session_id: str) -> dict[str, Any]:
        """Projects and goals this thread can monitor, for the picker."""

        session = await self._thread(session_id)
        projects = await self._projects(session)
        root_id = thread_project(session)
        items: list[dict[str, Any]] = []
        with _reads(session):
            for project in projects.values():
                goals = await self.store.find_entities(
                    ChatGoal,
                    {"status": OPEN_GOAL_STATUSES},
                    engagement_id=project.id,
                    limit=200,
                    newest_first=True,
                )
                rows = []
                for goal in goals:
                    rows.append(
                        {
                            "goal_id": goal.id,
                            "session_id": goal.session_id,
                            "title": await self._goal_title(goal),
                            "status": goal.status.value,
                        }
                    )
                rows.sort(key=lambda row: row["title"].lower())
                items.append(
                    {
                        "project_id": project.id,
                        "name": project.name,
                        "parent_project_id": project.parent_engagement_id,
                        "sub_project": project.id != root_id,
                        "goals": rows,
                    }
                )
        items.sort(key=lambda row: (row["sub_project"], row["name"].lower()))
        return {"project_id": root_id, "projects": items}

    # ----- operator and Butler changes ---------------------------------------

    async def create(
        self,
        session_id: str,
        *,
        instruction: str,
        goal: str | None = None,
        project: str | None = None,
        subagent: str | None = None,
        until: Literal["done", "target_ends"] = "done",
        created_by: Literal["operator", "butler"] = "operator",
        request_key: str | None = None,
        wake_on: list[str] | None = None,
        reply_interval_minutes: int | None = None,
    ) -> ButlerMonitor:
        session = await self._thread(session_id)
        events = clean_events(wake_on)
        interval = self._interval(reply_interval_minutes)
        if session.metadata.get("archived_at"):
            raise MonitorError("unarchive this Butler thread before adding a monitor")
        instruction = instruction.strip()
        if not instruction:
            raise MonitorError("say what Butler should watch for")
        monitor_id = (
            "butler-monitor-"
            + hashlib.sha256(f"{session_id}:{request_key}".encode()).hexdigest()[:24]
            if request_key
            else f"butler-monitor-{uuid4()}"
        )
        try:
            existing = await self.store.get(ButlerMonitor, monitor_id)
            return existing
        except NotFoundError:  # diagnostic-expected: a new request key creates the monitor
            pass
        if len(await self.thread_monitors(session_id)) >= ACTIVE_LIMIT_PER_THREAD:
            raise MonitorError(
                f"this thread already has {ACTIVE_LIMIT_PER_THREAD} active monitors; cancel one first"
            )
        projects = await self._projects(session)
        watched: ChatSubagent | None = None
        if subagent:
            with _reads(session):
                watched, goal = await self._watchable_subagent(subagent)
        if goal:
            with _reads(session):
                try:
                    target = await self.store.get(ChatGoal, goal)
                except NotFoundError as exc:
                    # Butler often knows a goal only by its chat's conversation
                    # id (the "About the chat" preamble carries that one).
                    found = await self.store.find_entities(
                        ChatGoal, {"session_id": goal}, limit=1
                    )
                    if not found:
                        raise MonitorError("that goal does not exist") from exc
                    target = found[0]
                goal = target.id
                if target.engagement_id not in projects:
                    raise MonitorError(
                        "choose a goal in this thread's project or its sub-projects"
                    )
                if target.status.value in ENDED_GOAL_STATUSES:
                    raise MonitorError(f"that goal is already {target.status.value}")
                label = (
                    f"Subagent {watched.name}"
                    if watched is not None
                    else await self._goal_title(target)
                )
            target_kind: Literal["goal", "project"] = "goal"
            target_project = target.engagement_id
        else:
            target_project = project or thread_project(session)
            if target_project not in projects:
                raise MonitorError(
                    "choose this thread's project or one of its sub-projects"
                )
            target_kind = "project"
            label = f"Any goal in {projects[target_project].name}"
        monitor = ButlerMonitor(
            id=monitor_id,
            engagement_id=session.engagement_id,
            session_id=session.id,
            target_kind=target_kind,
            target_project_id=target_project,
            target_goal_id=goal if target_kind == "goal" else None,
            target_subagent_id=watched.id if watched is not None else None,
            target_label=_clip(label, 500),
            project_label=_clip(projects[target_project].name, 500),
            instruction=instruction[:4_000],
            until=until,
            created_by=created_by,
            seen_through=utc_now(),
            wake_on=events,
            reply_interval_minutes=interval,
        )
        monitor = monitor.model_copy(
            update={"goal_marks": await self.baseline(session, monitor)}
        )
        async with self.store.transaction(immediate=True) as transaction:
            return await transaction.add(monitor)

    async def _watchable_subagent(self, subagent_id: str) -> tuple[ChatSubagent, str]:
        """A subagent with a goal, and the main goal it works for."""

        try:
            record = await self.store.get(ChatSubagent, subagent_id)
        except NotFoundError as exc:
            raise MonitorError("that subagent does not exist") from exc
        if record.goal is None:
            raise MonitorError(
                "that subagent has no goal; give it one with "
                "nebula.work.update_subagent_goal first"
            )
        session_id = record.parent_session_id
        seen: set[str] = set()
        while session_id not in seen:
            seen.add(session_id)
            goals = await self.store.find_entities(
                ChatGoal, {"session_id": session_id}, limit=1
            )
            if goals:
                return record, goals[0].id
            parent = await self.store.get(ChatSession, session_id)
            if not parent.parent_session_id:
                break
            session_id = parent.parent_session_id
        raise MonitorError("that subagent does not work for a goal")

    @staticmethod
    def _subagent_mark(record: ChatSubagent) -> dict[str, Any]:
        """What a subagent monitor compares: one outcome per finished round."""

        from .chat_subagents import subagent_goal_state

        state = subagent_goal_state(record)
        # A declared outcome counts once the round that declared it has ended,
        # when its report exists.
        ended = record.finished_at is not None
        return {"outcome": state if ended else None, "round": record.rounds}

    async def _subagent_activity(self, monitor: ButlerMonitor) -> dict[str, Any] | None:
        assert monitor.target_subagent_id is not None
        try:
            record = await self.store.get(ChatSubagent, monitor.target_subagent_id)
        except NotFoundError:
            return {
                "target_ended": True,
                "advance": True,
                "marks": {},
                "goals": [
                    {
                        "subagent_id": monitor.target_subagent_id,
                        "goal_id": monitor.target_goal_id,
                        "title": monitor.target_label,
                        "status": "deleted",
                        "events": ["subagent deleted"],
                    }
                ],
            }
        mark = self._subagent_mark(record)
        if monitor.goal_marks.get(record.id) == mark:
            return None
        activity: dict[str, Any] = {
            "target_ended": False,
            "advance": True,
            "marks": {record.id: mark},
            "goals": [],
        }
        outcome = mark["outcome"]
        if outcome is None or record.goal is None:
            return activity
        activity["target_ended"] = outcome == "met"
        activity["goals"] = [
            {
                "subagent_id": record.id,
                "goal_id": monitor.target_goal_id,
                "project_id": record.engagement_id,
                "chat_session_id": record.child_session_id,
                "main_chat_session_id": record.parent_session_id,
                "title": record.name,
                "status": outcome,
                "objective": _clip(record.goal.objective, 400),
                "summary": _clip(record.goal.summary, 800),
                "error": _clip(record.error or "", 400),
                "latest_reply": _clip(record.result, EXCERPT_CHARACTERS),
                "events": [EVENT_LABELS[f"subagent_{outcome}"]],
            }
        ]
        return activity

    @staticmethod
    def _interval(minutes: int | None) -> int:
        if minutes is None:
            return 10
        if not 10 <= minutes <= 1_440:
            raise MonitorError("the reply interval must be 10 to 1440 minutes")
        return minutes

    async def _owned(self, session_id: str, monitor_id: str) -> ButlerMonitor:
        try:
            monitor = await self.store.get(ButlerMonitor, monitor_id)
        except NotFoundError as exc:
            raise MonitorError("that monitor does not exist") from exc
        if monitor.session_id != session_id:
            raise MonitorError("that monitor belongs to another Butler thread")
        return monitor

    async def _write(
        self, monitor: ButlerMonitor, changes: dict[str, Any]
    ) -> ButlerMonitor:
        async with self.store.transaction(immediate=True) as transaction:
            return await transaction.update(
                ButlerMonitor, monitor.id, changes, expected_revision=monitor.revision
            )

    @staticmethod
    def _history(
        monitor: ButlerMonitor, verdict: str, note: str
    ) -> list[dict[str, Any]]:
        entry = {"at": utc_now().isoformat(), "verdict": verdict, "note": note}
        return [*monitor.history, entry][-HISTORY_LIMIT:]

    async def cancel(
        self, session_id: str, monitor_id: str, *, note: str = "Cancelled"
    ) -> ButlerMonitor:
        monitor = await self._owned(session_id, monitor_id)
        if monitor.status != "active":
            return monitor
        cancelled = await self._write(
            monitor,
            {
                "status": "cancelled",
                "ended_at": utc_now(),
                "pending_wake_key": None,
                "pending_through": None,
                "pending_marks": {},
                "last_note": _clip(note, 2_000),
                "history": self._history(monitor, "cancelled", note),
            },
        )
        if monitor.pending_wake_key:
            await self._withdraw_wake(session_id, monitor.pending_wake_key)
        return cancelled

    async def _withdraw_wake(self, session_id: str, key: str) -> None:
        """Drop a monitor check still waiting in the thread's queue.

        A stopped monitor must not wake Butler: the check already queued for it
        would otherwise run its instruction once more. The check stays when
        another active monitor of the thread still waits on it, and a check
        that has started is left to finish.
        """

        others = [
            monitor
            for monitor in await self.thread_monitors(session_id)
            if monitor.pending_wake_key == key
        ]
        if others:
            return
        for _ in range(3):
            try:
                queue = await self.store.get(ChatQueue, "chat-queue-" + session_id)
            except NotFoundError:  # diagnostic-expected: a thread with no queue has no check to withdraw
                return
            items = [dict(item) for item in queue.items]
            waiting = [
                item
                for item in items
                if item.get("key") == key and item.get("status") == "queued"
            ]
            if not waiting:
                return
            for item in waiting:
                item.update(status="cancelled", detail="The monitor was stopped.")
            try:
                async with self.store.transaction(immediate=True) as transaction:
                    await transaction.update(
                        ChatQueue,
                        queue.id,
                        {"items": items},
                        expected_revision=queue.revision,
                    )
                return
            except ConflictError:  # diagnostic-expected: the queue changed meanwhile; reread it
                continue

    async def update(
        self,
        session_id: str,
        monitor_id: str,
        *,
        expected_revision: int,
        instruction: str | None = None,
        until: Literal["done", "target_ends"] | None = None,
        wake_on: list[str] | None = None,
        reply_interval_minutes: int | None = None,
    ) -> ButlerMonitor:
        monitor = await self._owned(session_id, monitor_id)
        if monitor.revision != expected_revision:
            raise ConflictError("This monitor changed; reload it before editing")
        if monitor.status != "active":
            raise MonitorError("only an active monitor can be edited")
        changes: dict[str, Any] = {}
        if instruction is not None:
            if not instruction.strip():
                raise MonitorError("say what Butler should watch for")
            changes["instruction"] = instruction.strip()[:4_000]
        if until is not None:
            changes["until"] = until
        if wake_on is not None:
            changes["wake_on"] = clean_events(wake_on)
        if reply_interval_minutes is not None:
            changes["reply_interval_minutes"] = self._interval(reply_interval_minutes)
        if not changes:
            return monitor
        return await self._write(monitor, changes)

    async def resolve(
        self,
        session_id: str,
        monitor_id: str,
        *,
        verdict: Literal["continue", "done"],
        note: str,
    ) -> ButlerMonitor:
        monitor = await self._owned(session_id, monitor_id)
        if monitor.status != "active":
            return monitor
        note = _clip(note or "", 2_000)
        changes: dict[str, Any] = {
            "last_note": note,
            "history": self._history(monitor, verdict, note),
        }
        if monitor.pending_through is not None:
            changes["seen_through"] = monitor.pending_through
        if monitor.pending_marks:
            changes["goal_marks"] = monitor.pending_marks
        changes["failed_wakes"] = 0
        if verdict == "done":
            changes.update(status="done", ended_at=utc_now())
        elif monitor.pending_target_ended:
            changes.update(status="target_ended", ended_at=utc_now())
        changes.update(
            pending_wake_key=None,
            pending_through=None,
            pending_marks={},
            pending_target_ended=False,
        )
        return await self._write(monitor, changes)

    # ----- the pass that wakes threads ---------------------------------------

    async def tick(self) -> int:
        """Queue one wake into each Butler thread whose monitors saw activity."""

        threads: dict[str, list[ButlerMonitor]] = {}
        async for monitor in self.store.iter_readable_entities(ButlerMonitor):
            if monitor.status == "active":
                threads.setdefault(monitor.session_id, []).append(monitor)
        woken = 0
        for session_id, monitors in threads.items():
            try:
                woken += int(await self._tick_thread(session_id, monitors))
            except (ConflictError, NotFoundError) as exc:
                # diagnostic-expected: a monitor or the thread's queue changed
                # during the pass; the next pass rereads it.
                record_caught_exception(
                    "butler",
                    "butler.monitor.changed_during_pass",
                    "A Butler monitor changed while Core checked it; the next pass retries.",
                    exc,
                    stage="monitor",
                )
            except Exception as exc:  # diagnostic-expected: one thread's failure must not stop other threads' monitors
                record_caught_exception(
                    "butler",
                    "butler.monitor.pass_failed",
                    "Core could not check a Butler thread's monitors; the next pass retries.",
                    exc,
                    stage="monitor",
                )
        return woken

    async def _queue_item(self, session_id: str, key: str) -> dict[str, Any] | None:
        assert self.queue is not None
        queue = await self.queue.get(session_id)
        return next((item for item in queue.items if item.get("key") == key), None)

    async def follow_through(self, session_id: str, message_id: str) -> bool:
        """Queue one promise check after a Butler reply that promises a step.

        Called once the reply is saved. Returns whether a check was queued.
        """

        if self.queue is None:
            return False
        message: ChatMessage | None = None
        for _ in range(40):
            try:
                message = await self.store.get(ChatMessage, message_id)
                break
            except NotFoundError:  # diagnostic-expected: the reply commits with its turn, just after this starts
                await asyncio.sleep(0.25)
        if message is None or message.role != ChatRole.ASSISTANT:
            return False
        steps = promised_steps(message.content)
        if not steps:
            return False
        session = await self.store.get(ChatSession, session_id)
        metadata = session.metadata
        if (
            metadata.get("control_assistant") is not True
            or metadata.get("butler_recovery_case_id")
            or metadata.get("archived_at")
            or metadata.get("temporary_assistant")
        ):
            return False
        recent = await self.store.recent_chat_messages(session_id, limit=6)
        if any(item.sequence > message.sequence for item in recent):
            # The operator spoke since; their message comes first.
            return False
        prompt = next(
            (
                item
                for item in reversed(recent)
                if item.role == ChatRole.USER and item.sequence < message.sequence
            ),
            None,
        )
        if prompt is not None and _is_promise_check(prompt):
            # One check per promising reply: the reply to a check is never checked.
            return False
        key = PROMISE_KEY_PREFIX + message.id
        if await self._queue_item(session_id, key) is not None:
            return False
        followed = await self._follow_butler_runtime(session)
        if followed is None:
            return False
        packet = {
            "instructions": PROMISE_INSTRUCTIONS,
            "monitors": [],
            "promises": steps,
            "reply_id": message.id,
        }
        text = json.dumps(packet, ensure_ascii=False, indent=1)
        content = "Follow-through check: your last reply promised " + (
            "a step." if len(steps) == 1 else f"{len(steps)} steps."
        )
        await self._queue_core_turn(followed, key, content, text, message.id)
        return True

    async def wake_for_message(
        self, sender: ChatSession, message: ChatAgentMessage
    ) -> bool:
        """Queue one Butler turn on a peer message its conversation got.

        The turn carries the message itself: the unread inbox is delivered
        oldest first, so a long backlog would keep this one from Butler. The
        message also stays unread until an inbox delivery marks it; the queue
        drops the turn if that happens before it starts.
        """

        if self.queue is None:
            return False
        session = await self.store.get(ChatSession, message.recipient_session_id)
        metadata = session.metadata
        if (
            metadata.get("control_assistant") is not True
            or metadata.get("butler_recovery_case_id")
            or metadata.get("archived_at")
            or metadata.get("temporary_assistant")
        ):
            return False
        key = MESSAGE_KEY_PREFIX + message.id
        if await self._queue_item(session.id, key) is not None:
            return True
        packet: dict[str, Any] = {
            "instructions": MESSAGE_INSTRUCTIONS,
            "monitors": [],
            "agent_message": {
                "message_id": message.id,
                "sender_session_id": sender.id,
                "sender_title": sender.title,
                "content": message.content,
            },
        }
        text = json.dumps(packet, ensure_ascii=False, indent=1)
        if len(text) > MESSAGE_PACKET_CHARACTERS:
            # Escapes lengthen the text, so measure it serialized.
            packet["agent_message"]["content_clipped"] = (
                "Cut to fit; the full message is in this conversation."
            )
            keep = len(message.content)
            while len(text) > MESSAGE_PACKET_CHARACTERS:
                keep = keep * 3 // 4
                packet["agent_message"]["content"] = message.content[:keep]
                text = json.dumps(packet, ensure_ascii=False, indent=1)
        for attempt in range(5):
            followed = await self._follow_butler_runtime(session)
            if followed is None:
                return False
            try:
                await self._queue_core_turn(
                    followed,
                    key,
                    f"Message from {_clip(sender.title, 120)}",
                    text,
                    message.id,
                )
                return True
            except ConflictError:  # diagnostic-expected: the queue changed first; use its new revision
                if attempt == 4:
                    raise
                session = await self.store.get(ChatSession, session.id)
        return False

    async def _tick_thread(
        self, session_id: str, monitors: list[ButlerMonitor]
    ) -> bool:
        try:
            session = await self.store.get(ChatSession, session_id)
        except NotFoundError:
            for monitor in monitors:
                await self._write(
                    monitor,
                    {
                        "status": "cancelled",
                        "ended_at": utc_now(),
                        "last_note": "The Butler thread was deleted.",
                    },
                )
            return False
        if session.metadata.get("archived_at"):
            for monitor in monitors:
                await self.cancel(
                    session_id, monitor.id, note="The Butler thread was archived."
                )
            return False
        if self.queue is None:
            return False
        # Settle the wake this thread is waiting on, if it has one.
        pending = [monitor for monitor in monitors if monitor.pending_wake_key]
        if pending:
            item = await self._queue_item(session_id, pending[0].pending_wake_key or "")
            if item is not None and item.get("status") not in {"complete", "cancelled"}:
                return False
            failed = (
                item is not None
                and item.get("status") == "cancelled"
                and bool(item.get("dispatch_failed"))
            )
            for monitor in pending:
                current = await self.store.get(ButlerMonitor, monitor.id)
                if current.pending_wake_key != monitor.pending_wake_key:
                    continue
                await self._write(current, self._settle(current, item, failed))
            return False
        through = utc_now()
        changed: list[tuple[ButlerMonitor, dict[str, Any]]] = []
        for monitor in monitors:
            if monitor.target_kind == "project" and not await self._project_exists(
                session, monitor.target_project_id
            ):
                # Nothing can happen there any more, and reading it would stop
                # this thread's other monitors.
                note = "The watched project was deleted."
                await self._write(
                    monitor,
                    {
                        "status": "target_ended",
                        "ended_at": utc_now(),
                        "last_note": note,
                        "history": self._history(monitor, "target_ended", note),
                    },
                )
                continue
            activity = await self._activity(session, monitor, through)
            if activity is None:
                continue
            if activity["goals"]:
                changed.append((monitor, activity))
                continue
            # Nothing it wakes on: record what was seen without a wake.
            quiet: dict[str, Any] = {}
            if activity["marks"] != monitor.goal_marks:
                quiet["goal_marks"] = activity["marks"]
            if activity["advance"]:
                quiet["seen_through"] = through
            if quiet:
                await self._write(monitor, quiet)
        if not changed:
            return False
        followed = await self._follow_butler_runtime(session)
        if followed is None:
            # The thread moves to Butler's runtime once it is idle; the next
            # pass sees the same activity and wakes it there.
            return False
        session = followed
        # Concurrent passes over the same state build the same key, so the
        # queue's idempotency keeps them to one wake.
        key = WAKE_KEY_PREFIX + hashlib.sha256(
            json.dumps(
                sorted(
                    (
                        monitor.id,
                        monitor.wake_count,
                        monitor.failed_wakes,
                        json.dumps(
                            {
                                goal_id: {
                                    name: value
                                    for name, value in mark.items()
                                    if name != "revision"
                                }
                                for goal_id, mark in activity["marks"].items()
                            },
                            sort_keys=True,
                            default=str,
                        ),
                    )
                    for monitor, activity in changed
                )
            ).encode()
        ).hexdigest()[:32]
        try:
            await self._enqueue(session, key, changed)
        except Exception as exc:
            message = _clip(str(exc) or type(exc).__name__, 1_000)
            for monitor, _ in changed:
                if monitor.last_error != message:
                    await self._write(monitor, {"last_error": message})
            raise
        now = utc_now()
        waiting = False
        for monitor, activity in changed:
            current = await self.store.get(ButlerMonitor, monitor.id)
            if current.status != "active":
                # Stopped while this pass ran: it must not wait on the check.
                continue
            waiting = True
            if current.pending_wake_key == key:
                continue
            await self._write(
                current,
                {
                    "pending_wake_key": key,
                    "pending_through": through if activity["advance"] else current.seen_through,
                    "pending_marks": activity["marks"],
                    "pending_target_ended": bool(activity.get("target_ended")),
                    "wake_count": current.wake_count + 1,
                    "last_checked_at": now,
                    "last_error": "",
                },
            )
        if not waiting:
            await self._withdraw_wake(session_id, key)
            return False
        return True

    async def _follow_butler_runtime(self, session: ChatSession) -> ChatSession | None:
        """Move a Butler thread onto Butler's current runtime before a wake.

        Butler mode sends every operator message in a thread with the
        project's Butler settings, which moves the thread. A wake has no
        operator send, so without this it would run on whatever account the
        thread last used, even after the operator switched Butler's account.
        Returns the thread to wake, or None while the switch waits for the
        thread to be idle.
        """

        from .chat_assistant_config import (
            ChatAssistantConfigPatch,
            chat_assistant_config,
            update_chat_assistant_config,
        )
        from .chat import ChatConfigurationError
        from .goal_runtime_routing import _workspace_resolver
        from .project_reads import active_control_assistant_session

        if session.metadata.get("butler_thread") is not True:
            return session
        butler = await active_control_assistant_session(self.store, session.engagement_id)
        if butler is None:
            return session
        wanted = await chat_assistant_config(self.store, butler, butler_default=False)
        current = await chat_assistant_config(self.store, session, butler_default=False)
        runtime = ("backend", "profile_id", "model")
        if all(wanted[key] == current[key] for key in runtime):
            return session
        pending = session.metadata.get("pending_runtime_switch")
        if isinstance(pending, dict):
            binding = pending.get("binding") or {}
            harness = binding.get("backend") == ChatBackend.HARNESS.value
            if (
                binding.get("backend"),
                binding.get("harness_profile_id" if harness else "provider_profile_id"),
                binding.get("model"),
            ) == tuple(wanted[key] for key in runtime):
                return None
        harness = wanted["backend"] == ChatBackend.HARNESS.value
        fields = {
            *runtime,
            *(
                ("harness_reasoning_effort", "harness_service_tier", "harness_cyber_access_program")
                if harness
                else ("reasoning_effort",)
            ),
            "allow_subagents",
            "max_active_subagents",
            "subagent_provider_id",
            "subagent_harness_profile_id",
            "subagent_model",
            "subagent_reasoning_effort",
        }
        patch = ChatAssistantConfigPatch.model_validate(
            {key: wanted[key] for key in fields if key in wanted}
        )
        try:
            saved = await update_chat_assistant_config(
                self.store,
                session,
                patch,
                expected_revision=session.revision,
                workspace_resolver=_workspace_resolver(self.store),
                preserve_selection=True,
            )
        except ConflictError:
            raise
        except (ValueError, ChatConfigurationError) as exc:
            # diagnostic-expected: a Butler runtime this thread cannot take
            # (for example a model its account does not offer) leaves the
            # thread where it is, and the wake runs there as before.
            record_caught_exception(
                "butler",
                "butler.monitor.thread_runtime_follow_failed",
                "A Butler thread could not move to Butler's current runtime; "
                "the monitor wakes it on its own runtime.",
                exc,
                stage="monitor",
            )
            return session
        return None if saved.metadata.get("pending_runtime_switch") else saved

    def _settle(
        self, monitor: ButlerMonitor, item: dict[str, Any] | None, failed: bool
    ) -> dict[str, Any]:
        """Changes that close a wake Butler did not resolve."""

        cleared: dict[str, Any] = {
            "pending_wake_key": None,
            "pending_through": None,
            "pending_marks": {},
            "pending_target_ended": False,
            "last_checked_at": utc_now(),
        }
        if failed and monitor.failed_wakes + 1 < FAILED_WAKE_LIMIT:
            # Offer the same activity again on the next pass.
            detail = _clip(str((item or {}).get("detail") or "the check could not start"), 900)
            return {
                **cleared,
                "failed_wakes": monitor.failed_wakes + 1,
                "last_error": f"The check could not run; retrying: {detail}",
            }
        note = (
            f"The check could not run {FAILED_WAKE_LIMIT} times; moved past that activity."
            if failed
            else "Butler gave no verdict; still watching."
        )
        changes: dict[str, Any] = {
            **cleared,
            "seen_through": monitor.pending_through or monitor.seen_through,
            "goal_marks": monitor.pending_marks or monitor.goal_marks,
            "failed_wakes": 0,
            "last_note": note,
            "history": self._history(monitor, "failed" if failed else "no_verdict", note),
        }
        if monitor.pending_target_ended:
            changes.update(
                status="target_ended",
                ended_at=utc_now(),
                last_note="The watched goal ended.",
            )
        return changes

    async def _mark(self, goal: ChatGoal) -> dict[str, Any]:
        """The event fields of one goal, compared between passes."""

        waiting_on = await self._waiting_on(goal.session_id)
        replies = await self.store.list_session_entities(
            ChatMessage, goal.session_id, newest_first=True, limit=6
        )
        reply = next(
            (item for item in replies if item.role == ChatRole.ASSISTANT and item.content),
            None,
        )
        return {
            # What this mark was read from. The clock can be set back; a
            # revision only grows.
            "revision": goal.revision,
            "status": goal.status.value,
            "step": goal.active_plan_index,
            "blocked": goal.described_block_reason or "",
            # The setting is no event; an older Core in a rolling update compares it.
            "completion": [bool(goal.completion_summary), goal.completion_requires_review],
            "awaiting_review": goal.awaiting_completion_review,
            "evidence": len(goal.completion_evidence),
            "subgoals": len(goal.child_session_ids),
            "subgoals_ended": await self._ended_subgoals(goal),
            "stalled": goal.consecutive_stalls >= STALL_TURNS,
            "needs_you": waiting_on is not None,
            "waiting_on": waiting_on,
            "quiet_subagent": await self._bulk_check_ins(goal),
            "replies": reply.id if reply is not None else None,
        }

    async def _ended_subgoals(
        self, goal: ChatGoal, *, after: datetime | None = None
    ) -> int:
        """How many of the goal's sub-goals ended, or were last saved ``after``."""

        if not goal.child_session_ids:
            return 0
        statement = select(func.count()).where(
            EntityRow.kind == ChatGoal.entity_kind,
            EntityRow.chat_session_id.in_(goal.child_session_ids),
            EntityRow.payload["status"].as_string().in_(sorted(ENDED_GOAL_STATUSES)),
        )
        if after is not None:
            statement = statement.where(EntityRow.updated_at > after)
        async with self.store.database.session() as database:
            return int(await database.scalar(statement) or 0)

    async def _subgoal_ended_since(
        self, monitor: ButlerMonitor, goal: ChatGoal, mark: dict[str, Any]
    ) -> bool:
        """Whether a sub-goal ended since the goal was last looked at."""

        seen = mark.get("subgoals_ended")
        if isinstance(seen, int):
            return await self._ended_subgoals(goal) != seen
        return bool(await self._ended_subgoals(goal, after=monitor.seen_through))

    async def _revised_marks(
        self, monitor: ButlerMonitor, scope: list[str], *, exclude: set[str]
    ) -> list[str]:
        """Marked goals saved since their mark whatever their saved time says."""

        seen = {
            goal_id: mark["revision"]
            for goal_id, mark in monitor.goal_marks.items()
            if goal_id not in exclude and isinstance(mark.get("revision"), int)
        }
        if not seen:
            return []
        async with self.store.database.session() as database:
            rows = await database.execute(
                select(EntityRow.id, EntityRow.revision).where(
                    EntityRow.kind == ChatGoal.entity_kind,
                    EntityRow.engagement_id.in_(scope),
                    EntityRow.id.in_(sorted(seen)),
                )
            )
            return [goal_id for goal_id, revision in rows if revision != seen[goal_id]]

    async def _waiting_on(self, session_id: str) -> str | None:
        """What the goal chat's latest turn waits on the operator for, if it does.

        An approval, or the oldest open question of a harness turn, so each
        wait is one event however often the monitor looks at it.
        """

        turns = await self.store.list_session_entities(
            ChatTurn, session_id, newest_first=True, limit=1
        )
        if not turns or turns[0].status != ChatTurnStatus.WAITING_APPROVAL:
            return None
        if turns[0].approval_id:
            return turns[0].approval_id
        async with self.store.database.session() as database:
            question = await database.scalar(
                select(EntityRow.id)
                .where(
                    EntityRow.kind == HarnessInteraction.entity_kind,
                    EntityRow.chat_session_id == session_id,
                    EntityRow.payload["status"].as_string()
                    == HarnessInteractionStatus.PENDING.value,
                )
                .order_by(EntityRow.created_at, EntityRow.id)
                .limit(1)
            )
        return question or turns[0].id

    async def _wait_changes(
        self, monitor: ButlerMonitor, scope: list[str]
    ) -> list[str]:
        """Goals that began or stopped waiting for the operator since their mark.

        A harness turn that stops for an approval or a question, and its
        answer, write the turn but not the goal, so ``updated_at`` misses
        both. Only the scope's waiting turns and the goals last marked as
        waiting are read.
        """

        if "needs_you" not in monitor.wake_on:
            return []
        async with self.store.database.session() as database:
            waiting = list(
                await database.scalars(
                    select(EntityRow.chat_session_id)
                    .where(
                        EntityRow.kind == ChatTurn.entity_kind,
                        EntityRow.engagement_id.in_(scope),
                        EntityRow.chat_turn_status
                        == ChatTurnStatus.WAITING_APPROVAL.value,
                    )
                    .distinct()
                )
            )
            sessions: dict[str, str] = {}
            if waiting:
                goals = await database.execute(
                    select(EntityRow.id, EntityRow.chat_session_id).where(
                        EntityRow.kind == ChatGoal.entity_kind,
                        EntityRow.engagement_id.in_(scope),
                        EntityRow.chat_session_id.in_(waiting),
                    )
                )
                sessions = {goal_id: session_id for goal_id, session_id in goals}
        if monitor.target_kind == "goal":
            sessions = {
                goal_id: session_id
                for goal_id, session_id in sessions.items()
                if goal_id == monitor.target_goal_id
            }
        changed = [
            goal_id
            for goal_id, mark in monitor.goal_marks.items()
            if mark.get("needs_you") and goal_id not in sessions
        ]
        for goal_id, session_id in sessions.items():
            mark = monitor.goal_marks.get(goal_id, {})
            waiting_on = await self._waiting_on(session_id)
            if bool(mark.get("needs_you")) != (waiting_on is not None) or (
                mark.get("needs_you") and mark.get("waiting_on") != waiting_on
            ):
                changed.append(goal_id)
        return changed

    async def _bulk_check_ins(self, goal: ChatGoal) -> list[str]:
        """The goal's running subagents Core signalled in a bulk check-in."""

        from .chat_subagents import BULK_CHECK_IN_KEY

        rows = await self.store.find_entities(
            ChatSubagent,
            {"parent_session_id": goal.session_id, "status": "running"},
            engagement_id=goal.engagement_id,
            limit=100,
        )
        found: list[str] = []
        for row in rows:
            signal = row.parent_request.get(BULK_CHECK_IN_KEY)
            if isinstance(signal, dict):
                found.append(f"{row.id}:{signal.get('child_turn_id')}")
        return sorted(found)

    async def baseline(self, session: ChatSession, monitor: ButlerMonitor) -> dict[str, dict[str, Any]]:
        """Marks for the goals a new monitor watches, so it wakes on changes only."""

        with _reads(session):
            if monitor.target_subagent_id is not None:
                record = await self.store.get(ChatSubagent, monitor.target_subagent_id)
                # One that already ended badly is offered at the next pass.
                mark = self._subagent_mark(record)
                return {} if mark["outcome"] else {record.id: mark}
            if monitor.target_kind == "goal":
                assert monitor.target_goal_id is not None
                goal = await self.store.get(ChatGoal, monitor.target_goal_id)
                return {goal.id: await self._mark(goal)}
            marks: dict[str, dict[str, Any]] = {}
            for project_id in await self._scope(session, monitor):
                if len(marks) >= MARKS_LIMIT:
                    break
                goals = await self.store.find_entities(
                    ChatGoal,
                    {"status": OPEN_GOAL_STATUSES},
                    engagement_id=project_id,
                    limit=MARKS_LIMIT - len(marks),
                    newest_first=True,
                )
                for goal in goals:
                    marks[goal.id] = await self._mark(goal)
            return marks

    async def _scope(self, session: ChatSession, monitor: ButlerMonitor) -> list[str]:
        if monitor.target_project_id != thread_project(session):
            return [monitor.target_project_id]
        return list(await self._projects(session))

    async def _activity(
        self, session: ChatSession, monitor: ButlerMonitor, through: datetime
    ) -> dict[str, Any] | None:
        """The events in the monitor's target since it was last offered.

        Returns None when no goal changed. Otherwise ``marks`` (what to record
        as offered), ``advance`` (whether ``seen_through`` may move to
        ``through``: not while a reply is held back), and ``goals``: the goals
        with events, empty when nothing the monitor wakes on changed.
        """

        removed: set[str] = set()
        with _reads(session):
            if monitor.target_subagent_id is not None:
                return await self._subagent_activity(monitor)
            if monitor.target_kind == "goal":
                assert monitor.target_goal_id is not None
                try:
                    goal = await self.store.get(ChatGoal, monitor.target_goal_id)
                except NotFoundError:
                    return {
                        "target_ended": True,
                        "advance": True,
                        "marks": {},
                        "goals": [
                            {
                                "goal_id": monitor.target_goal_id,
                                "title": monitor.target_label,
                                "status": "deleted",
                                "events": [EVENT_LABELS["deleted"]],
                            }
                        ],
                    }
                mark = monitor.goal_marks.get(goal.id, {})
                if not _goal_moved(monitor, goal, through):
                    # A reply held back by the interval is due without a new update.
                    # So is a wait for the operator, which may write no goal,
                    # and a sub-goal's end, which writes only the sub-goal.
                    if (
                        not self._reply_held(monitor)
                        and not await self._wait_changes(monitor, [goal.engagement_id])
                        and not (
                            "subgoals" in monitor.wake_on
                            and await self._subgoal_ended_since(monitor, goal, mark)
                        )
                    ):
                        return None
                changed = [goal]
            else:
                scope = await self._scope(session, monitor)
                async with self.store.database.session() as database:
                    rows = list(
                        await database.scalars(
                            select(EntityRow.id)
                            .where(
                                EntityRow.kind == ChatGoal.entity_kind,
                                EntityRow.engagement_id.in_(scope),
                                EntityRow.updated_at > monitor.seen_through,
                                EntityRow.updated_at <= through,
                            )
                            .order_by(EntityRow.updated_at.desc())
                            .limit(MARKS_LIMIT)
                        )
                    )
                rows += await self._revised_marks(monitor, scope, exclude=set(rows))
                held = [
                    goal_id
                    for goal_id, mark in monitor.goal_marks.items()
                    if goal_id not in rows and mark.get("held")
                ]
                waits = [
                    goal_id
                    for goal_id in await self._wait_changes(monitor, scope)
                    if goal_id not in rows and goal_id not in held
                ]
                if not rows and not held and not waits:
                    return None
                changed = []
                for goal_id in [*rows, *held, *waits]:
                    try:
                        changed.append(await self.store.get(ChatGoal, goal_id))
                    except NotFoundError:  # diagnostic-expected: removed after the read
                        removed.add(goal_id)
                if "subgoals" in monitor.wake_on:
                    changed += await self._parents_of_ended(changed)
            now = utc_now()
            marks = {
                goal_id: mark
                for goal_id, mark in monitor.goal_marks.items()
                if goal_id not in removed
            }
            goals: list[dict[str, Any]] = []
            advance = True
            target_ended = False
            claimed = await self._claimed_elsewhere(monitor, changed)
            for goal in changed:
                new = await self._mark(goal)
                if goal.id in claimed:
                    # Another thread monitors this goal: only that thread wakes.
                    marks[goal.id] = {**new, "held": False}
                    continue
                old = marks.get(goal.id)
                started = old is None and goal.created_at > monitor.created_at
                if started and "status" in monitor.wake_on:
                    events, recorded = ["started"], dict(new)
                else:
                    if started:
                        old = _new_goal_mark(new)
                    events, recorded = goal_events(
                        old,
                        new,
                        monitor.wake_on,
                        reply_interval_minutes=monitor.reply_interval_minutes,
                        now=now,
                    )
                recorded["held"] = recorded.get("replies") != new.get("replies")
                advance = advance and not recorded["held"]
                marks[goal.id] = recorded
                if not events:
                    continue
                if goal.status.value in ENDED_GOAL_STATUSES and monitor.target_kind == "goal":
                    target_ended = True
                summary = await self._goal_summary(goal)
                summary["events"] = [EVENT_LABELS.get(event, event) for event in events]
                goals.append(summary)
            if len(marks) > MARKS_LIMIT:
                ended = [
                    goal_id
                    for goal_id, mark in marks.items()
                    if mark.get("status") in ENDED_GOAL_STATUSES
                ]
                for goal_id in ended[: len(marks) - MARKS_LIMIT]:
                    marks.pop(goal_id, None)
            return {
                "target_ended": target_ended,
                "advance": advance,
                "marks": marks,
                "goals": goals[:CHANGED_GOALS_SHOWN],
                "more": len(goals) > CHANGED_GOALS_SHOWN,
            }

    async def _parents_of_ended(self, changed: list[ChatGoal]) -> list[ChatGoal]:
        """Parents of the ended goals in ``changed`` that are not in it.

        A sub-goal's end writes the sub-goal and not its parent.
        """

        present = {goal.id for goal in changed}
        parents = {
            goal.parent_goal_id
            for goal in changed
            if goal.parent_goal_id and goal.status.value in ENDED_GOAL_STATUSES
        }
        found: list[ChatGoal] = []
        for goal_id in sorted(parents - present):
            try:
                found.append(await self.store.get(ChatGoal, goal_id))
            except NotFoundError:  # diagnostic-expected: the parent goal was removed
                continue
        return found

    async def _claimed_elsewhere(
        self, monitor: ButlerMonitor, goals: list[ChatGoal]
    ) -> set[str]:
        """Goals a project monitor skips: another thread monitors each by itself.

        A goal's wakes go only to the threads monitoring that goal, so a
        project monitor in a different thread stays quiet for it.
        """

        if monitor.target_kind != "project" or not goals:
            return set()
        watchers = await self.store.find_entities(
            ButlerMonitor,
            {
                "status": "active",
                "target_kind": "goal",
                "target_goal_id": [goal.id for goal in goals],
            },
        )
        return {
            watcher.target_goal_id
            for watcher in watchers
            if watcher.target_goal_id
            and watcher.target_subagent_id is None
            and watcher.session_id != monitor.session_id
        }

    @staticmethod
    def _reply_held(monitor: ButlerMonitor) -> bool:
        return any(mark.get("held") for mark in monitor.goal_marks.values())

    async def _goal_summary(self, goal: ChatGoal) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "goal_id": goal.id,
            "project_id": goal.engagement_id,
            "chat_session_id": goal.session_id,
            "title": await self._goal_title(goal),
            "status": goal.status.value,
            "objective": _clip(goal.objective, 400),
        }
        if goal.plan:
            step = goal.active_plan_index
            if isinstance(step, int) and 0 <= step < len(goal.plan):
                summary["plan_step"] = _clip(goal.plan[step], 300)
        if goal.completion_summary:
            summary["completion_summary"] = _clip(goal.completion_summary, 800)
        latest = await self.store.list_session_entities(
            ChatMessage, goal.session_id, newest_first=True, limit=6
        )
        reply = next(
            (item for item in latest if item.role == ChatRole.ASSISTANT and item.content),
            None,
        )
        if reply is not None:
            summary["latest_reply"] = _clip(reply.content, EXCERPT_CHARACTERS)
            summary["latest_reply_at"] = _iso(reply.created_at)
        return summary

    async def _enqueue(
        self,
        session: ChatSession,
        key: str,
        changed: list[tuple[ButlerMonitor, dict[str, Any]]],
    ) -> None:
        packet = {
            "instructions": WAKE_INSTRUCTIONS,
            "monitors": [
                {
                    "monitor_id": monitor.id,
                    "target": monitor.target_label,
                    "project": monitor.project_label,
                    "instruction": monitor.instruction,
                    "until": monitor.until,
                    "target_ended": bool(activity.get("target_ended")),
                    "new_activity": activity.get("goals", []),
                    **({"more_goals_changed": True} if activity.get("more") else {}),
                    "earlier_verdicts": monitor.history[-3:],
                }
                for monitor, activity in changed
            ],
        }
        text = json.dumps(packet, ensure_ascii=False, indent=1)
        if len(text) > 19_000:
            for entry in packet["monitors"]:
                for goal in entry["new_activity"]:
                    goal.pop("latest_reply", None)
                    goal.pop("objective", None)
            text = json.dumps(packet, ensure_ascii=False, indent=1)[:19_000]
        names = ", ".join(monitor.target_label for monitor, _ in changed[:3])
        count = len(changed)
        content = (
            f"Monitor check: new activity on {names}"
            + (f" and {count - 3} more" if count > 3 else "")
            + "."
        )
        await self._queue_core_turn(session, key, content, text, changed[0][0].id)

    async def _queue_core_turn(
        self, session: ChatSession, key: str, content: str, text: str, source_id: str
    ) -> None:
        """Queue a Core-authored Butler turn with the thread's own settings."""

        from .chat import ChatCompletionRequest, ChatContextAttachment, ChatRequestMessage
        from .chat_queue import QueueWrite
        from .chat_schedules import ChatScheduleService

        settings = await ChatScheduleService(self.store).turn_settings(session.id)
        harness = session.backend == ChatBackend.HARNESS
        profile_id = session.harness_profile_id if harness else session.provider_profile_id
        if not profile_id:
            raise MonitorError("this Butler thread has no runtime selected")
        profile = await self.store.get(
            HarnessProfile if harness else ProviderProfile, profile_id
        )
        local = (
            profile.privacy.local_only
            if isinstance(profile, HarnessProfile)
            else profile.is_local
        )
        # A harness turn with subagents needs the child runtime the operator
        # chose, which every send saves on the thread. (Provider sends fill it
        # in themselves.) Without one, the wake runs without subagents rather
        # than failing dispatch.
        child = session.metadata.get("provider_subagent") if harness else None
        if not isinstance(child, dict) or not (
            child.get("harness_profile_id") or child.get("provider_profile_id")
        ):
            child = None
        allow_subagents = settings.allow_subagents and (not harness or child is not None)
        request = ChatCompletionRequest(
            control_assistant=True,
            backend=session.backend,
            engagement_id=session.engagement_id,
            session_id=session.id,
            provider_id=None if harness else profile_id,
            harness_profile_id=profile_id if harness else None,
            model=session.model,
            messages=[ChatRequestMessage(role=ChatRole.USER, content=content)],
            context_attachments=[
                ChatContextAttachment(
                    source_kind=MONITOR_CONTEXT_KIND,
                    source_id=source_id,
                    source_label="Butler monitors",
                    text=text,
                    sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
                )
            ],
            # The thread's own knowledge choice: a wake that differs from the
            # operator's turns changes a harness thread's native tool list,
            # and every such change replaced its vendor session.
            include_knowledge=settings.include_knowledge,
            allow_cloud_knowledge=settings.allow_cloud_knowledge,
            tools_enabled=settings.tools_enabled,
            mcp_server_ids=settings.mcp_server_ids,
            hook_ids=settings.hook_ids,
            reasoning_effort=None if harness else settings.reasoning_effort,
            allow_subagents=allow_subagents,
            subagent_harness_profile_id=(child or {}).get("harness_profile_id") or None,
            subagent_provider_id=(child or {}).get("provider_profile_id") or None,
            subagent_model=(child or {}).get("model") or None,
            allow_agent_messaging=settings.allow_agent_messaging,
            max_active_subagents=settings.max_active_subagents,
            allow_cloud_tool_results=not local,
        )
        assert self.queue is not None
        queue = await self.queue.get(session.id)
        present = await self.queue.exists(session.id)
        await self.queue.write(
            session.id,
            QueueWrite(
                expected_revision=queue.revision if present else 0,
                action="enqueue",
                idempotency_key=key,
                request=request,
            ),
        )

    # ----- Butler actions ----------------------------------------------------

    def actions(self, operator_turn_id: str | None) -> list[AnalysisTool]:
        async def thread() -> str:
            if not operator_turn_id:
                raise MonitorError("monitors are available in a Butler thread")
            turn = await self.store.get(ChatTurn, operator_turn_id)
            return turn.session_id

        async def list_monitors(arguments: dict[str, Any]) -> dict[str, Any]:
            rows = await self.thread_monitors(
                await thread(), include_ended=bool(arguments.get("include_ended"))
            )
            return {"monitors": [monitor_view(row) for row in rows]}

        async def targets(arguments: dict[str, Any]) -> dict[str, Any]:
            del arguments
            return await self.targets(await thread())

        async def create(arguments: dict[str, Any]) -> dict[str, Any]:
            if not any(
                arguments.get(key) for key in ("goal_id", "project_id", "subagent_id")
            ):
                # A silent project-wide default woke every thread in the project
                # on every goal's events when the operator meant one goal.
                raise MonitorError(
                    "give goal_id for one goal, or project_id when the operator asked "
                    "to watch every goal in a project"
                )
            monitor = await self.create(
                await thread(),
                instruction=arguments["instruction"],
                goal=arguments.get("goal_id"),
                project=arguments.get("project_id"),
                subagent=arguments.get("subagent_id"),
                until=arguments.get("until", "done"),
                created_by="butler",
                request_key=arguments["request_id"],
                wake_on=arguments.get("wake_on"),
                reply_interval_minutes=arguments.get("reply_interval_minutes"),
            )
            return {"state": "core_records_saved", "monitor": monitor_view(monitor)}

        async def update(arguments: dict[str, Any]) -> dict[str, Any]:
            session_id = await thread()
            current = await self._owned(session_id, arguments["monitor_id"])
            monitor = await self.update(
                session_id,
                current.id,
                expected_revision=current.revision,
                instruction=arguments.get("instruction"),
                until=arguments.get("until"),
                wake_on=arguments.get("wake_on"),
                reply_interval_minutes=arguments.get("reply_interval_minutes"),
            )
            return {"state": "core_records_saved", "monitor": monitor_view(monitor)}

        async def cancel(arguments: dict[str, Any]) -> dict[str, Any]:
            monitor = await self.cancel(
                await thread(),
                arguments["monitor_id"],
                note=arguments.get("note") or "Cancelled by Butler",
            )
            return {"state": "core_records_saved", "monitor": monitor_view(monitor)}

        async def resolve(arguments: dict[str, Any]) -> dict[str, Any]:
            monitor = await self.resolve(
                await thread(),
                arguments["monitor_id"],
                verdict=arguments["verdict"],
                note=arguments.get("note", ""),
            )
            return {"state": "core_records_saved", "monitor": monitor_view(monitor)}

        identifier = {"type": "string", "minLength": 1, "maxLength": 200}
        events = {
            "type": "array",
            "items": {"type": "string", "enum": list(MONITOR_EVENTS)},
            "minItems": 1,
            "uniqueItems": True,
            "description": (
                "What wakes this thread. status: started, paused, blocked, completed or "
                "cancelled; step: next plan step; blocked: blocked or reason changed; "
                "completion: claims done or awaits completion review; evidence: new "
                "completion evidence (reports, files); subgoals: a sub-goal started or "
                "ended; stalled: no progress for 3 turns; needs_you: waiting for the "
                "operator's approval; replies: any new goal reply, at most every "
                "reply_interval_minutes. Default: everything except replies. Add replies "
                "only when the instruction depends on what the goal writes."
            ),
        }
        interval = {"type": "integer", "minimum": 10, "maximum": 1440}
        operations: tuple[tuple[str, str, dict[str, Any], list[str], bool, Any], ...] = (
            (
                "nebula.monitors.list",
                "List this Butler thread's monitors: standing instructions Core wakes this thread for when a watched goal or project changes.",
                {"include_ended": {"type": "boolean"}},
                [],
                True,
                list_monitors,
            ),
            (
                "nebula.monitors.targets",
                "List the projects and open goals this Butler thread can monitor: its project and, for Butler's own threads, its sub-projects.",
                {},
                [],
                True,
                targets,
            ),
            (
                "nebula.monitors.create",
                "Start a monitor when the operator asks you to watch or keep an eye on a goal or project over time (until a report exists, until something happens, or to keep them posted), or to hold a step you committed to that must wait for that goal's event (instruction: the condition and your step; until 'done'). Give goal_id for one goal (its goal id from nebula.monitors.targets, or the goal chat's conversation id), or project_id only when the operator asked to watch every goal in a project: a project monitor wakes this thread on any goal there that no other thread monitors. Give subagent_id to watch one subagent's goal: without that monitor its outcome goes only to its main agent; with it Core also wakes this thread when it declares its goal met or blocked, or stops before meeting it. One of the three is required. instruction is the operator's condition and action in their words. until 'done' ends it when you resolve it done; 'target_ends' keeps it until the goal ends or the operator cancels. Core then wakes this thread when a chosen event happens (wake_on).",
                {
                    "instruction": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "goal_id": identifier,
                    "project_id": identifier,
                    "subagent_id": identifier,
                    "until": {"type": "string", "enum": ["done", "target_ends"]},
                    "wake_on": events,
                    "reply_interval_minutes": interval,
                    "request_id": {
                        "type": "string",
                        "minLength": 8,
                        "maxLength": 120,
                        "pattern": r"^[A-Za-z0-9_.:-]+$",
                        "description": "One stable key for this monitor; reuse it unchanged when retrying.",
                    },
                },
                ["instruction", "request_id"],
                False,
                create,
            ),
            (
                "nebula.monitors.update",
                "Change one of this thread's monitors when the operator asks: its instruction, until, the events that wake it (wake_on), or reply_interval_minutes. Also add to its instruction a step you committed to that waits for its goal's event, keeping the operator's words.",
                {
                    "monitor_id": identifier,
                    "instruction": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "until": {"type": "string", "enum": ["done", "target_ends"]},
                    "wake_on": events,
                    "reply_interval_minutes": interval,
                },
                ["monitor_id"],
                False,
                update,
            ),
            (
                "nebula.monitors.cancel",
                "Stop one of this thread's monitors when the operator asks.",
                {"monitor_id": identifier, "note": {"type": "string", "maxLength": 2000}},
                ["monitor_id"],
                False,
                cancel,
            ),
            (
                "nebula.monitors.resolve",
                "Record your verdict on a monitor after a monitor check: 'done' when the operator's instruction is complete (the monitor stops), 'continue' to keep watching. note says what you found in one line.",
                {
                    "monitor_id": identifier,
                    "verdict": {"type": "string", "enum": ["continue", "done"]},
                    "note": {"type": "string", "maxLength": 2000},
                },
                ["monitor_id", "verdict"],
                False,
                resolve,
            ),
        )
        return [
            AnalysisTool(
                ToolSpec(
                    name=name,
                    description=description,
                    input_schema={
                        "type": "object",
                        "properties": properties,
                        "required": required,
                        "additionalProperties": False,
                    },
                    output_schema={"type": "object", "additionalProperties": True},
                    risk_class=RiskClass.LOCAL_READ if read else RiskClass.WORKSPACE_WRITE,
                    idempotency=IdempotencyBehavior.SAFE
                    if read or name == "nebula.monitors.create"
                    else IdempotencyBehavior.NON_IDEMPOTENT,
                ),
                handler,
            )
            for name, description, properties, required, read, handler in operations
        ]


class MonitorCreate(BaseModel):
    instruction: str = Field(min_length=1, max_length=4_000)
    # Named without an ``_id`` suffix: request routing treats such fields as
    # references, and a sub-project goal would route this to another worker.
    goal: str | None = Field(default=None, max_length=200)
    project: str | None = Field(default=None, max_length=200)
    subagent: str | None = Field(default=None, max_length=200)
    until: Literal["done", "target_ends"] = "done"
    request_key: str = Field(min_length=8, max_length=120, pattern=r"^[A-Za-z0-9_.:-]+$")
    wake_on: list[str] | None = Field(default=None, max_length=20)
    reply_interval_minutes: int | None = None


class MonitorWrite(BaseModel):
    expected_revision: int = Field(ge=1)
    action: Literal["cancel", "edit"]
    instruction: str | None = Field(default=None, max_length=4_000)
    until: Literal["done", "target_ends"] | None = None
    wake_on: list[str] | None = Field(default=None, max_length=20)
    reply_interval_minutes: int | None = None


def monitors_router(service: ButlerMonitorService) -> APIRouter:
    router = APIRouter()

    def refuse(exc: MonitorError) -> HTTPException:
        return HTTPException(422, str(exc))

    @router.get("/chat/sessions/{session_id}/butler-monitors")
    async def list_monitors(session_id: str, include_ended: bool = False):
        try:
            await service._thread(session_id)
        except MonitorError as exc:
            raise refuse(exc) from exc
        rows = await service.thread_monitors(session_id, include_ended=include_ended)
        return {"monitors": [monitor_view(row) for row in rows]}

    @router.get("/chat/sessions/{session_id}/monitored-by")
    async def monitored_by(session_id: str):
        # A goal chat's id: the Butler monitors watching its goal.
        return {"monitors": await service.goal_watchers(session_id)}

    @router.get("/chat/sessions/{session_id}/butler-monitors/targets")
    async def monitor_targets(session_id: str):
        try:
            return await service.targets(session_id)
        except MonitorError as exc:
            raise refuse(exc) from exc

    @router.post("/chat/sessions/{session_id}/butler-monitors", status_code=201)
    async def create_monitor(session_id: str, body: MonitorCreate):
        try:
            monitor = await service.create(
                session_id,
                instruction=body.instruction,
                goal=body.goal,
                project=body.project,
                subagent=body.subagent,
                until=body.until,
                request_key=body.request_key,
                wake_on=body.wake_on,
                reply_interval_minutes=body.reply_interval_minutes,
            )
        except MonitorError as exc:
            raise refuse(exc) from exc
        return monitor_view(monitor)

    @router.patch("/chat/sessions/{session_id}/butler-monitors/{monitor_id}")
    async def write_monitor(session_id: str, monitor_id: str, body: MonitorWrite):
        try:
            if body.action == "cancel":
                current = await service._owned(session_id, monitor_id)
                if current.revision != body.expected_revision:
                    raise HTTPException(409, "This monitor changed; reload it")
                monitor = await service.cancel(
                    session_id, monitor_id, note="Cancelled by the operator"
                )
            else:
                monitor = await service.update(
                    session_id,
                    monitor_id,
                    expected_revision=body.expected_revision,
                    instruction=body.instruction,
                    until=body.until,
                    wake_on=body.wake_on,
                    reply_interval_minutes=body.reply_interval_minutes,
                )
        except MonitorError as exc:
            raise refuse(exc) from exc
        except ConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        return monitor_view(monitor)

    return router
