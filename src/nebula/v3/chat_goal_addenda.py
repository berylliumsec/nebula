"""Supervisor guidance for a running goal, and its delivery into the turn.

An operator supervising a long goal edits its objective, criteria or plan, or
adds a supervisor note. A goal's turn bakes the goal into its instructions
once, at preparation, so without this an edit waited for the next turn.

Core keeps a ``guidance_revision`` on the goal that only guidance edits bump
and a bounded log of what each edit changed. A running provider turn records
the guidance revision it was prepared with; before each routing call Core
compares it with the goal and delivers what changed as the result of a
``goal.read`` step it adds (``GoalAddenda.routing_delivery``). A running
harness turn is steered with the same text instead; a harness that cannot be
steered (Grok) reads the edited goal at its next turn. A note from Butler also
ends the running turn's current step, on every runtime, so that a long command
or model request does not delay it (``HarnessConnection.steer_now``,
``ChatService.interrupt_goal_step``).

Delivery is built from *sources*. Each source looks at the goal, the turn and
what the turn has already been told (``seen``), and returns an addendum with
the marker it wants recorded once the addendum is delivered. A source must be
monotonic: a later marker never makes it due again for what it already said. The marker is
saved on the delivered step itself, so a crash before the step is saved
delivers again and a saved step is never delivered twice. A later source,
such as a check-in reminder, plugs in by adding one more callable to
``GoalAddenda.sources`` with its own marker key.

``CheckinReminder`` is such a source. A running goal whose agent has posted
no Work check-in for a while (by default 30 minutes, or 40 tool calls in the
turn) is reminded once, in the turn, to post one. It never refuses a tool and
never escalates to Butler: the Butler escalation for overdue progress was
removed because it opened a recovery chat for every quiet goal.
"""

from __future__ import annotations

import difflib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Collection, Mapping, Sequence
from uuid import uuid4

from .domain import (
    GOAL_GUIDANCE_CHANGE_LIMIT,
    GOAL_PRUNED_NOTE_ARCHIVE_LIMIT,
    GOAL_SUPERVISOR_NOTE_CHARACTERS,
    GOAL_SUPERVISOR_NOTE_LIMIT,
    OPERATOR_BLOCK_REASON_KEY,
    ButlerGoalWatch,
    ChatGoal,
    ChatGoalStatus,
    ChatTurn,
    ChatTurnStatus,
    GoalGuidanceChange,
    GoalSupervisorNote,
    WorkItem,
    WorkUpdate,
    utc_now,
)
from .storage import NebulaStore, NotFoundError, revise_latest
from .tool_results import model_result_bytes

GOAL_READ_TOOL_NAME = "goal.read"

# What a turn records, in its request snapshot and on each delivered step,
# about the addenda it has heard.
SEEN_KEY = "goal_addenda_seen"
GUIDANCE_MARKER = "guidance_revision"

# The model-delivery bound for one Core-added result is 8 KiB; leave room
# for the result's framing.
ADDENDUM_CHARACTERS = 6_000
# Each change is kept on the goal, so its summary stays small; a note's
# text is read from the note itself when it is delivered.
CHANGE_SUMMARY_CHARACTERS = 3_000
READ_PAGE_CHARACTERS = 6_000
# Notes repeated with every turn's goal progress, newest first.
PROGRESS_NOTES_CHARACTERS = 12_000

ADDENDUM_HEADING = "Supervisor addendum since your last tool call"
# Ends an addendum that cut the turn's current step short.
STEP_INTERRUPTED = (
    "Core interrupted your current step to deliver this. A Nebula command or "
    "tool call that was running was told to stop and may have partly run: check "
    "what it did before you run it again. Your subagents are still working. "
    "Apply this guidance, then continue the goal."
)


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _list_change(label: str, before: Sequence[str], after: Sequence[str]) -> str:
    if list(before) == list(after):
        return ""
    added = [item for item in after if item not in before]
    removed = [item for item in before if item not in after]
    lines: list[str] = []
    lines.extend(f"+ {item}" for item in added)
    lines.extend(f"- {item}" for item in removed)
    if not lines:
        return f"{label} reordered:\n" + "\n".join(
            f"{index}. {item}" for index, item in enumerate(after, 1)
        )
    return f"{label} changed:\n" + "\n".join(lines)


def _objective_change(before: str, after: str) -> str:
    if before == after:
        return ""
    if after.startswith(before):
        added = after[len(before) :].strip()
        if len(added) > CHANGE_SUMMARY_CHARACTERS * 2 // 3:
            return (
                f"Objective extended by {len(added)} characters. Call "
                f"{GOAL_READ_TOOL_NAME} for the full current objective."
            )
        return "Objective extended:\n" + added
    diff = [
        line
        for line in difflib.unified_diff(
            before.splitlines(), after.splitlines(), lineterm="", n=0
        )
        if line[:1] in {"+", "-"} and not line.startswith(("+++", "---"))
    ]
    text = "Objective changed:\n" + "\n".join(diff)
    if len(text) > CHANGE_SUMMARY_CHARACTERS * 2 // 3:
        return (
            f"Objective rewritten ({len(after)} characters). Call "
            f"{GOAL_READ_TOOL_NAME} for the full current objective."
        )
    return text


def describe_guidance_change(
    goal: ChatGoal,
    *,
    objective: str,
    completion_criteria: Sequence[str],
    plan: Sequence[str],
) -> str:
    """What an edit changes in the goal's guidance, or "" for nothing."""

    parts = [
        _objective_change(goal.objective, objective),
        _list_change(
            "Completion criteria", goal.completion_criteria, completion_criteria
        ),
        _list_change("Plan", goal.plan, plan),
    ]
    return _clip("\n\n".join(part for part in parts if part), CHANGE_SUMMARY_CHARACTERS)


def guidance_change_fields(
    goal: ChatGoal, summary: str, *, author: str, note_id: str | None = None
) -> dict[str, Any]:
    """The goal fields that record one guidance change."""

    revision = goal.guidance_revision + 1
    change = GoalGuidanceChange(
        guidance_revision=revision,
        summary=_clip(summary, CHANGE_SUMMARY_CHARACTERS),
        note_id=note_id,
        author=author,
        created_at=utc_now(),
    )
    return {
        "guidance_revision": revision,
        "guidance_changes": [
            *goal.guidance_changes,
            change,
        ][-GOAL_GUIDANCE_CHANGE_LIMIT:],
    }


# Release conditions on supervisor notes (``butler_note_release``) live in
# the goal's metadata, keyed by note id. A note whose condition Core found
# satisfied is marked retired there and is no longer delivered to the agent;
# it stays on the goal for the operator's record.
NOTE_RELEASES_KEY = "supervisor_note_releases"


def retired_note_ids(goal: ChatGoal) -> set[str]:
    """Ids of the goal's supervisor notes that Core retired."""

    releases = goal.metadata.get(NOTE_RELEASES_KEY)
    if not isinstance(releases, dict):
        return set()
    return {
        str(note_id)
        for note_id, entry in releases.items()
        if isinstance(entry, dict) and entry.get("retired_at")
    }


# Retired and delivered notes remain available here for the operator's record.
PRUNED_NOTES_KEY = "pruned_supervisor_notes"
# On an archived note: "delivered" (a one-off note the agent heard, which may
# still matter) or "released" (its release condition held; it no longer applies).
ARCHIVED_REASON = "archived_reason"

# The notes whose whole text a provider turn was prepared with, in its request
# snapshot until the turn is saved on the goal.
NOTES_HEARD_KEY = "goal_notes_heard"


def unedited_notes(goal: ChatGoal, heard: Mapping[str, str]) -> set[str]:
    """The heard notes that still say what was heard; an edit is unheard."""

    return {
        note.id for note in goal.supervisor_notes if heard.get(note.id) == note.text
    }


def mark_notes_delivered(
    goal: ChatGoal, note_ids: Collection[str], turn_id: str
) -> dict[str, Any]:
    """The goal change that records which turn heard these one-off notes."""

    if not any(
        note.id in note_ids and not note.standing and note.delivered_turn_id != turn_id
        for note in goal.supervisor_notes
    ):
        return {}
    return {
        "supervisor_notes": [
            note.model_copy(update={"delivered_turn_id": turn_id})
            if note.id in note_ids and not note.standing
            else note
            for note in goal.supervisor_notes
        ]
    }


async def heard_note_ids(store: NebulaStore, goal: ChatGoal) -> set[str]:
    """One-off notes whose turn completed, so the agent has acted on them.

    A turn that failed, was stopped or is still running does not count: its
    notes stay and the next turn hears them again.
    """

    complete: dict[str, bool] = {}
    heard: set[str] = set()
    for note in goal.supervisor_notes:
        turn_id = note.delivered_turn_id
        if note.standing or turn_id is None:
            continue
        if turn_id not in complete:
            try:
                turn = await store.get(ChatTurn, turn_id)
                complete[turn_id] = turn.status == ChatTurnStatus.COMPLETE
            except NotFoundError:  # diagnostic-expected: turn deleted; deliver again
                complete[turn_id] = False
        if complete[turn_id]:
            heard.add(note.id)
    return heard


def delivered_notes(goal: ChatGoal) -> list[GoalSupervisorNote]:
    """Archived one-off notes the agent already heard, oldest first."""

    saved = goal.metadata.get(PRUNED_NOTES_KEY)
    return [
        GoalSupervisorNote.model_validate(entry)
        for entry in (saved if isinstance(saved, list) else [])
        if isinstance(entry, dict) and entry.get(ARCHIVED_REASON) == "delivered"
    ]


def archive_retired_notes(
    goal: ChatGoal,
    *,
    delivered: Collection[str] = (),
    now: datetime | None = None,
) -> tuple[list[GoalSupervisorNote], dict[str, Any] | None]:
    """Move all retired notes, and the given delivered ones, into the bounded
    archive."""
    retired = retired_note_ids(goal)
    if not retired and not delivered:
        return goal.supervisor_notes, None

    stamp = (now or utc_now()).isoformat()
    kept: list[GoalSupervisorNote] = []
    archived: list[dict[str, Any]] = []
    for note in goal.supervisor_notes:
        if note.id in retired or note.id in delivered:
            archived.append(
                {
                    **note.model_dump(mode="json"),
                    "pruned_at": stamp,
                    ARCHIVED_REASON: "released" if note.id in retired else "delivered",
                }
            )
        else:
            kept.append(note)
    if not archived:
        return goal.supervisor_notes, None

    saved = goal.metadata.get(PRUNED_NOTES_KEY)
    archive = [*(saved if isinstance(saved, list) else []), *archived]
    return kept, {
        **goal.metadata,
        PRUNED_NOTES_KEY: archive[-GOAL_PRUNED_NOTE_ARCHIVE_LIMIT:],
    }


def deliver_block_reason(goal: ChatGoal, now: datetime) -> dict[str, Any]:
    """The goal changes that hand the operator's reworded block to the agent.

    A resume ends the block, so its wording becomes a one-off supervisor note
    the next turn hears once. A goal whose every note slot is taken keeps it
    with the earlier notes ``goal.read`` returns, rather than refusing the
    resume or dropping a standing note.
    """

    entry = goal.operator_block_reason
    if entry is None:
        return {}
    kept, metadata = archive_retired_notes(goal, now=now)
    metadata = {
        key: value
        for key, value in (metadata or goal.metadata).items()
        if key != OPERATOR_BLOCK_REASON_KEY
    }
    note = GoalSupervisorNote(
        id=str(uuid4()),
        text=_clip(
            f"About the block this goal was just resumed from: {entry['text']}",
            GOAL_SUPERVISOR_NOTE_CHARACTERS,
        ),
        author=str(entry.get("author") or "operator"),
        created_at=now,
        standing=False,
    )
    fits = len(kept) < GOAL_SUPERVISOR_NOTE_LIMIT
    if fits:
        kept = [*kept, note]
    else:
        saved = metadata.get(PRUNED_NOTES_KEY)
        metadata[PRUNED_NOTES_KEY] = [
            *(saved if isinstance(saved, list) else []),
            {
                **note.model_dump(mode="json"),
                "pruned_at": now.isoformat(),
                ARCHIVED_REASON: "delivered",
            },
        ][-GOAL_PRUNED_NOTE_ARCHIVE_LIMIT:]
    return {
        "supervisor_notes": kept,
        "metadata": metadata,
        **guidance_change_fields(
            goal,
            describe_note(note.text),
            author=note.author,
            note_id=note.id if fits else None,
        ),
    }


def active_supervisor_notes(goal: ChatGoal) -> list[GoalSupervisorNote]:
    """The goal's supervisor notes that are still delivered, oldest first."""

    retired = retired_note_ids(goal)
    if not retired:
        return list(goal.supervisor_notes)
    return [note for note in goal.supervisor_notes if note.id not in retired]


def progress_notes(goal: ChatGoal) -> list[GoalSupervisorNote]:
    """The notes a turn's progress block carries in full, newest first."""

    notes: list[GoalSupervisorNote] = []
    used = 0
    for note in reversed(active_supervisor_notes(goal)):
        if used + len(note.text) > PROGRESS_NOTES_CHARACTERS and notes:
            break
        used += len(note.text)
        notes.append(note)
    return notes


def notes_progress(goal: ChatGoal) -> list[dict[str, Any]] | None:
    """The goal's supervisor notes for a turn's progress block, newest first
    and bounded; None when there are none. Archived one-off notes are only
    counted, so the agent can read them again after its context is compacted."""

    active = active_supervisor_notes(goal)
    earlier = len(delivered_notes(goal))
    if not active and not earlier:
        return None
    notes: list[dict[str, Any]] = [
        {
            "added_at": note.created_at.isoformat(),
            "author": note.author,
            **({"edited_by": note.edited_by} if note.edited_by else {}),
            "text": note.text,
        }
        for note in progress_notes(goal)
    ]
    omitted = len(active) - len(notes)
    if omitted:
        notes.append(
            {
                "omitted_older_notes": omitted,
                "read_with": GOAL_READ_TOOL_NAME,
            }
        )
    if earlier:
        notes.append(
            {
                "notes_delivered_in_earlier_turns": earlier,
                "read_with": GOAL_READ_TOOL_NAME,
            }
        )
    return notes


def note_byline(note: GoalSupervisorNote) -> str:
    edited = f" · edited by {note.edited_by}" if note.edited_by else ""
    return f"{note.created_at.isoformat()} · {note.author}{edited}"


def goal_guidance_text(goal: ChatGoal) -> str:
    """The goal's whole current guidance as one document ``goal.read`` pages."""

    sections = [
        f"Objective:\n{goal.objective}",
        "Completion criteria:\n"
        + "\n".join(f"- {item}" for item in goal.completion_criteria),
    ]
    if goal.plan:
        sections.append(
            "Plan:\n"
            + "\n".join(f"{index}. {item}" for index, item in enumerate(goal.plan, 1))
        )
    active = active_supervisor_notes(goal)
    if active:
        sections.append(
            "Supervisor notes (oldest first):\n"
            + "\n\n".join(f"[{note_byline(note)}]\n{note.text}" for note in active)
        )
    earlier = delivered_notes(goal)
    if earlier:
        sections.append(
            "Supervisor notes already delivered in earlier turns (newest first; "
            "newer guidance wins):\n"
            + "\n\n".join(
                f"[{note_byline(note)}]\n{note.text}" for note in reversed(earlier)
            )
        )
    return "\n\n".join(sections)


def read_goal_page(goal: ChatGoal, offset: int = 0) -> dict[str, Any]:
    """One bounded page of the goal's current guidance."""

    text = goal_guidance_text(goal)
    offset = max(0, min(offset, len(text)))
    size = READ_PAGE_CHARACTERS
    while True:
        chunk = text[offset : offset + size]
        output: dict[str, Any] = {
            "goal_id": goal.id,
            "status": goal.status.value,
            GUIDANCE_MARKER: goal.guidance_revision,
            "offset": offset,
            "text": chunk,
        }
        if offset + len(chunk) < len(text):
            output["next_offset"] = offset + len(chunk)
        if model_result_bytes(output) <= 7_600 or size <= 500:
            return output
        size = size * 3 // 4


@dataclass(frozen=True)
class GoalAddendum:
    """One thing a running goal turn must hear, and what to record once it has."""

    source: str
    text: str
    marker: Mapping[str, Any]


AddendumSource = Callable[
    [ChatGoal, ChatTurn, Mapping[str, Any]], Awaitable[GoalAddendum | None]
]


async def guidance_addendum(
    goal: ChatGoal, turn: ChatTurn, seen: Mapping[str, Any]
) -> GoalAddendum | None:
    """Objective, criteria, plan and note changes the turn has not heard."""

    del turn
    heard = seen.get(GUIDANCE_MARKER)
    # A turn prepared before this record existed heard nothing to compare.
    if not isinstance(heard, int) or heard >= goal.guidance_revision:
        return None
    changes = [
        change for change in goal.guidance_changes if change.guidance_revision > heard
    ]
    missing = (
        not changes or changes[0].guidance_revision > heard + 1
    )  # older changes fell out of the bounded log
    notes = {note.id: note.text for note in active_supervisor_notes(goal)}
    retired = retired_note_ids(goal)
    lines = [
        f"{NOTE_EDITED if change.summary.startswith(NOTE_EDITED) else NOTE_ADDED}\n"
        f"{notes[change.note_id]}"
        if change.note_id in notes
        else change.summary
        for change in changes
        # A note retired since it was added is not delivered as new guidance;
        # its retirement is its own later change.
        if change.note_id is None or change.note_id not in retired
    ]
    if not lines and not missing:
        return GoalAddendum(
            "guidance",
            "A supervisor note added since your last step was already released.",
            {GUIDANCE_MARKER: goal.guidance_revision},
        )
    if missing:
        lines.insert(
            0,
            "The goal changed more than Core can summarize here. Call "
            f"{GOAL_READ_TOOL_NAME} for the full current goal.",
        )
    return GoalAddendum(
        "guidance",
        "\n\n".join(lines),
        {GUIDANCE_MARKER: goal.guidance_revision},
    )


CHECKIN_SOURCE = "checkin"
CHECKIN_REMINDED_AT = "checkin_reminded_at"
CHECKIN_REMINDED_TOOL_CALLS = "checkin_reminded_tool_calls"
# The goal's last reminder, kept on the goal so that its next turn does not
# remind again within the same window.
CHECKIN_REMINDER_METADATA = "checkin_reminder"
CHECKIN_MINUTES_ENV = "NEBULA_GOAL_CHECKIN_REMINDER_MINUTES"
CHECKIN_TOOL_CALLS_ENV = "NEBULA_GOAL_CHECKIN_REMINDER_TOOL_CALLS"
DEFAULT_CHECKIN_MINUTES = 30
DEFAULT_CHECKIN_TOOL_CALLS = 40
MAX_CHECKIN_MINUTES = 24 * 60
MAX_CHECKIN_TOOL_CALLS = 10_000
NATIVE_CHECK_IN_TOOL = "work_check_in"
NATIVE_CREATE_TOOL = "work_create"
KNOWN_CHECK_IN_GOALS = 1_024


def _bounded_env(name: str, default: int, maximum: int) -> int:
    """An operator-set threshold, or the default when unset or invalid.

    0 turns that rule off; anything else is clamped to 1..maximum.
    """

    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:  # diagnostic-expected: an invalid setting keeps the default
        return default
    return 0 if value <= 0 else min(value, maximum)


def checkin_reminder_thresholds() -> tuple[int, int]:
    """(minutes, tool calls) without a check-in before a goal is reminded."""

    return (
        _bounded_env(CHECKIN_MINUTES_ENV, DEFAULT_CHECKIN_MINUTES, MAX_CHECKIN_MINUTES),
        _bounded_env(
            CHECKIN_TOOL_CALLS_ENV, DEFAULT_CHECKIN_TOOL_CALLS, MAX_CHECKIN_TOOL_CALLS
        ),
    )


def _as_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:  # diagnostic-expected: an unreadable marker is ignored
            return None
    return None


def _latest(*values: datetime | None) -> datetime | None:
    present = [value for value in values if value is not None]
    return max(present) if present else None


def calls_after_native_check_in(history: Sequence[Mapping[str, Any]]) -> int | None:
    """Execution tool calls a provider turn made after its last saved
    check-in, or None when it has not checked in."""

    calls: int | None = None
    for entry in history:
        if (
            entry.get("name") == NATIVE_CHECK_IN_TOOL
            and entry.get("status") == "complete"
        ):
            calls = 0
        elif calls is not None and entry.get("budget_class") == "execution":
            calls += 1
    return calls


@dataclass
class CheckinReminder:
    """Reminds a running goal's agent to post a Work check-in.

    Due when the goal has had no check-in for ``minutes`` (since its latest
    check-in, reminder or start), or when its turn made ``tool_calls`` tool
    calls since its latest check-in or reminder. A check-in is an agent update
    posted from the goal's conversation, an update to a Work item assigned to
    that conversation, or a progress report to Butler. Only a turn that has
    the Work check-in tool is reminded.

    Monotonic: the marker records when, and at which tool count, it reminded,
    and a later marker only moves both baselines on. The goal keeps its last
    reminder too, so the goal's next turn does not repeat it in the window.
    """

    store: NebulaStore
    # The provider turn's step history, for check-ins made in the turn. A
    # harness passes ``calls_after_check_in`` instead.
    history: Callable[[ChatTurn], Awaitable[list[dict[str, Any]]]] | None = None
    calls_after_check_in: Callable[[ChatTurn], Awaitable[int | None]] | None = None
    check_in_tool: str = NATIVE_CHECK_IN_TOOL
    create_tool: str = NATIVE_CREATE_TOOL
    # Whether the turn has the Work tools; by default, from the provider
    # turn's recorded tool names.
    offered: Callable[[ChatTurn], Awaitable[bool]] | None = None
    minutes: int = field(default_factory=lambda: checkin_reminder_thresholds()[0])
    tool_calls: int = field(default_factory=lambda: checkin_reminder_thresholds()[1])
    clock: Callable[[], datetime] = utc_now
    # The latest check-in read for each goal. Check-ins only ever get later,
    # so a remembered one is a safe lower bound that spares the reads.
    _known_check_ins: dict[str, datetime] = field(
        default_factory=dict, init=False, repr=False
    )

    async def _offered(self, turn: ChatTurn) -> bool:
        if self.offered is not None:
            return await self.offered(turn)
        names = turn.request_snapshot.get("available_tool_names")
        return isinstance(names, list) and self.check_in_tool in names

    @staticmethod
    def _reminded(
        goal: ChatGoal, turn: ChatTurn, seen: Mapping[str, Any]
    ) -> tuple[datetime | None, int]:
        """When the goal was last reminded, and the turn's tool count then."""

        kept = goal.metadata.get(CHECKIN_REMINDER_METADATA)
        kept = kept if isinstance(kept, Mapping) else {}
        at = _latest(_as_time(seen.get(CHECKIN_REMINDED_AT)), _as_time(kept.get("at")))
        calls = seen.get(CHECKIN_REMINDED_TOOL_CALLS)
        calls = calls if isinstance(calls, int) else 0
        kept_calls = kept.get("tool_calls")
        if kept.get("turn_id") == turn.id and isinstance(kept_calls, int):
            calls = max(calls, kept_calls)
        return at, calls

    async def last_check_in(self, goal: ChatGoal) -> datetime | None:
        """The latest check-in Core knows of for the goal's conversation."""

        updates = await self.store.find_entities(
            WorkUpdate,
            {"source_session_id": goal.session_id},
            newest_first=True,
            limit=1,
        )
        items = await self.store.find_entities(
            WorkItem,
            {"assignee_session_id": goal.session_id},
            engagement_id=goal.engagement_id,
        )
        from .butler_oversight import watch_id

        try:
            watch: ButlerGoalWatch | None = await self.store.get(
                ButlerGoalWatch, watch_id(goal.id)
            )
        except NotFoundError:  # diagnostic-expected: Butler does not watch every goal
            watch = None
        return _latest(
            updates[0].created_at if updates else None,
            *(item.last_update_at for item in items),
            watch.last_progress_at if watch is not None else None,
        )

    async def __call__(
        self, goal: ChatGoal, turn: ChatTurn, seen: Mapping[str, Any]
    ) -> GoalAddendum | None:
        if goal.status != ChatGoalStatus.RUNNING or not (
            self.minutes or self.tool_calls
        ):
            return None
        now = self.clock()
        reminded_at, reminded_calls = self._reminded(goal, turn, seen)
        started = goal.started_at or goal.created_at
        calls = max(0, turn.execution_tool_calls - reminded_calls)

        def due(quiet_since: datetime | None, calls_since: int) -> bool:
            return bool(
                self.minutes
                and quiet_since is not None
                and (now - quiet_since).total_seconds() >= self.minutes * 60
            ) or bool(self.tool_calls and calls_since >= self.tool_calls)

        # A check-in only moves the baselines on, so nothing due before the
        # check-ins are read, with the latest one already known, means
        # nothing is due: most calls stop here without a read.
        known = self._known_check_ins.get(goal.id)
        if not due(_latest(started, reminded_at, known), calls):
            return None
        if not await self._offered(turn):
            return None
        checked_in = _latest(known, await self.last_check_in(goal))
        if checked_in is not None:
            self._known_check_ins.pop(goal.id, None)
            self._known_check_ins[goal.id] = checked_in
            while len(self._known_check_ins) > KNOWN_CHECK_IN_GOALS:
                self._known_check_ins.pop(next(iter(self._known_check_ins)))
        in_turn: int | None = None
        if self.calls_after_check_in is not None:
            in_turn = await self.calls_after_check_in(turn)
        elif self.history is not None:
            in_turn = calls_after_native_check_in(await self.history(turn))
        if in_turn is not None:
            calls = min(calls, in_turn)
        if not due(_latest(started, reminded_at, checked_in), calls):
            return None
        quiet_since = _latest(started, checked_in) or now
        minutes = max(0, int((now - quiet_since).total_seconds() // 60))
        if checked_in is None:
            quiet = f"No Work check-in since this goal started {minutes} min ago"
        else:
            quiet = f"No Work check-in for {minutes} min"
        counted = (
            f"{in_turn} tool calls since your last one in this turn"
            if in_turn is not None
            else f"{turn.execution_tool_calls} tool calls in this turn"
        )
        text = (
            f"{quiet} ({counted}). Post {self.check_in_tool} on the Work item "
            "you are working on, with your progress and next step, before "
            f"continuing. If no item fits, create one with {self.create_tool}."
        )
        return GoalAddendum(
            CHECKIN_SOURCE,
            text,
            {
                CHECKIN_REMINDED_AT: now.isoformat(),
                CHECKIN_REMINDED_TOOL_CALLS: turn.execution_tool_calls,
            },
        )

    async def remember(
        self, goal_id: str, turn: ChatTurn, marker: Mapping[str, Any]
    ) -> None:
        """Keep a delivered reminder on the goal, for its later turns."""

        at = marker.get(CHECKIN_REMINDED_AT)
        record = {
            "at": at,
            "turn_id": turn.id,
            "tool_calls": marker.get(CHECKIN_REMINDED_TOOL_CALLS),
        }
        new_at = _as_time(at)

        def plan(latest: ChatGoal) -> dict[str, Any] | None:
            kept = latest.metadata.get(CHECKIN_REMINDER_METADATA)
            kept_at = _as_time(kept.get("at")) if isinstance(kept, Mapping) else None
            if kept_at is not None and new_at is not None and kept_at >= new_at:
                return None
            return {"metadata": {**latest.metadata, CHECKIN_REMINDER_METADATA: record}}

        try:
            (await revise_latest(self.store, ChatGoal, goal_id, plan))
        except NotFoundError:  # diagnostic-expected: goal deleted after its reminder
            return


def seen_from(
    snapshot: Mapping[str, Any], history: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """What the turn was prepared with, updated by each delivered step."""

    seen = dict(snapshot.get(SEEN_KEY) or {})
    for entry in history:
        marker = entry.get(SEEN_KEY)
        if isinstance(marker, Mapping):
            seen.update(marker)
    return seen


def prepared_marker(goal: ChatGoal) -> dict[str, Any]:
    """What a goal turn records at preparation: the guidance it was built on."""

    return {GUIDANCE_MARKER: goal.guidance_revision}


def addendum_text(addenda: Sequence[GoalAddendum]) -> str:
    """The bounded text delivered for one or more addenda."""

    body = "\n\n".join(item.text for item in addenda if item.text.strip())
    clipped = _clip(body, ADDENDUM_CHARACTERS)
    if clipped != body.strip():
        clipped += (
            f"\n\n(Shortened. Call {GOAL_READ_TOOL_NAME} for the full current goal.)"
        )
    return f"{ADDENDUM_HEADING}:\n{clipped}"


def addendum_output(goal: ChatGoal, addenda: Sequence[GoalAddendum]) -> dict[str, Any]:
    sources = {item.source for item in addenda}
    notes: list[str] = []
    if sources - {CHECKIN_SOURCE}:
        notes.append(
            "Core delivered this because the goal's supervisor changed it while "
            "you worked. It supersedes the goal context you started with; "
            "continue under the updated goal."
        )
    if CHECKIN_SOURCE in sources:
        notes.append(
            "Core reminds a goal that has not posted a Work check-in for a "
            "while. Your tools are unchanged."
        )
    return {
        "delivered_by": "nebula",
        "note": " ".join(notes),
        "goal_id": goal.id,
        GUIDANCE_MARKER: goal.guidance_revision,
        "addendum": addendum_text(addenda),
    }


@dataclass
class GoalAddenda:
    """Mid-turn addenda for a running provider goal turn."""

    store: NebulaStore
    history: Callable[[ChatTurn], Awaitable[list[dict[str, Any]]]]
    sources: list[AddendumSource] | None = None

    def __post_init__(self) -> None:
        if self.sources is None:
            self.sources = [
                guidance_addendum,
                CheckinReminder(self.store, history=self.history),
            ]

    async def pending(
        self, turn: ChatTurn
    ) -> tuple[ChatGoal, list[GoalAddendum]] | None:
        if not turn.goal_id:
            return None
        try:
            goal = await self.store.get(ChatGoal, turn.goal_id)
        except NotFoundError:  # diagnostic-expected: goal deleted mid-turn
            return None
        if goal.status != ChatGoalStatus.RUNNING:
            return None

        async def collect(seen: Mapping[str, Any]) -> list[GoalAddendum]:
            return [
                item
                for source in self.sources or ()
                if (item := await source(goal, turn, seen)) is not None
            ]

        # Delivered steps only ever advance what the turn has heard, so
        # nothing due against what it was prepared with means nothing is due
        # at all, and the turn's step history is read only when something is.
        if not await collect(seen_from(turn.request_snapshot, ())):
            return None
        addenda = await collect(
            seen_from(turn.request_snapshot, await self.history(turn))
        )
        return (goal, addenda) if addenda else None

    async def routing_delivery(
        self, turn: ChatTurn, tool_names: Collection[str]
    ) -> tuple[str, dict[str, Any], str, dict[str, Any]] | None:
        """The step Core adds before the turn's next routing call:
        (tool name, result, summary, marker to save on the step)."""

        if GOAL_READ_TOOL_NAME not in tool_names:
            return None
        pending = await self.pending(turn)
        if pending is None:
            return None
        goal, addenda = pending
        marker: dict[str, Any] = {}
        for item in addenda:
            marker.update(item.marker)
        names = {item.source for item in addenda}
        if CHECKIN_SOURCE in names:
            # Kept on the goal before the step is saved: a crash in between
            # loses this one reminder, and the window starts again.
            for source in self.sources or ():
                if isinstance(source, CheckinReminder):
                    (await source.remember(goal.id, turn, marker))
        summary = (
            "Check-in reminder delivered"
            if names == {CHECKIN_SOURCE}
            else f"Supervisor addendum delivered ({', '.join(sorted(names))})"
        )
        return (
            GOAL_READ_TOOL_NAME,
            addendum_output(goal, addenda),
            summary,
            marker,
        )

    async def mark_heard(self, turn: ChatTurn, contents: Sequence[str]) -> None:
        """Record the one-off notes a routing call the model answered carried.

        A saved delivery step is not proof: a full context can fold it into a
        checkpoint before the model reads it. ``contents`` are the message and
        tool-result texts that were sent; a note whose whole text is not in
        them stays unmarked and is delivered again with the next turn.
        """

        if not turn.goal_id:
            return
        try:
            goal = await self.store.get(ChatGoal, turn.goal_id)
        except NotFoundError:  # diagnostic-expected: goal deleted mid-turn
            return

        def sent(note: str) -> bool:
            # The heading keeps a short note from matching unrelated text.
            # Results are sent as JSON, so the text may be escaped in them.
            forms = {
                form
                for heading in (NOTE_ADDED, NOTE_EDITED)
                for text in (f"{heading}\n{note}",)
                for form in (
                    text,
                    json.dumps(text)[1:-1],
                    json.dumps(text, ensure_ascii=False)[1:-1],
                )
            }
            return any(form in content for form in forms for content in contents)

        heard = {
            note.id: note.text
            for note in active_supervisor_notes(goal)
            if not note.standing and sent(note.text)
        }
        if mark_notes_delivered(goal, heard, turn.id):
            await revise_latest(
                self.store,
                ChatGoal,
                goal.id,
                lambda latest: mark_notes_delivered(
                    latest, unedited_notes(latest, heard), turn.id
                ),
            )


NOTE_ADDED = "Supervisor note added:"
NOTE_EDITED = "Supervisor note edited; this replaces its earlier text:"


def describe_note_release(text: str, reason: str) -> str:
    """The guidance change that tells a running turn a note no longer applies."""

    return (
        f"Supervisor note released ({_clip(reason, 300)}); it no longer applies:\n"
        + _clip(text, 1_000)
    )


def describe_note(text: str, *, removed: bool = False, edited: bool = False) -> str:
    if removed:
        return "Supervisor note withdrawn:\n" + _clip(text, 1_000)
    heading = NOTE_EDITED if edited else NOTE_ADDED
    return f"{heading}\n" + _clip(text, CHANGE_SUMMARY_CHARACTERS - 100)
