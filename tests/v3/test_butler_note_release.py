from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import json
from datetime import timedelta

import pytest

from nebula.v3.butler_note_release import (
    ButlerNoteRelease,
    NoteReleaseError,
    is_gating_text,
    post_goal_note,
    post_note_and_restart,
    require_release_for_gating,
    retire_released_notes,
    sweep_note_releases,
    validate_release_condition,
)
from nebula.v3.butler_supervisor_policy import SupervisorDisabled
from nebula.v3.chat_goal_addenda import (
    GUIDANCE_MARKER,
    NOTE_RELEASES_KEY,
    PRUNED_NOTES_KEY,
    goal_guidance_text,
    guidance_addendum,
    notes_progress,
)
from nebula.v3.chat_goals import ChatGoalService, GoalNoteCreate
from nebula.v3.domain import (
    ChatGoal,
    ChatGoalStatus,
    ChatTurn,
    ChatTurnStatus,
    WorkItem,
    WorkUpdate,
    utc_now,
)
from nebula.v3.storage import NebulaStore

from tests.v3.test_butler_stuck_turns import FakeWork, _policy, _setup, _turn

GATE = "STOP WORK. Operator gate: make no tool calls until the operator rules."


def test_gating_language_is_detected():
    for text in (
        GATE,
        "Please do not proceed until reviewed.",
        "Wait for the operator before the next step.",
        "Make no tool calls.",
        "HALT everything",
    ):
        assert is_gating_text(text), text
    for text in (
        "Prefer the smaller binary first.",
        "Stop the scan when it finishes and summarize.",
        "Record evidence paths in the handoff.",
    ):
        assert not is_gating_text(text), text


def test_butler_gating_note_needs_a_release_condition():
    with pytest.raises(NoteReleaseError, match="release_condition"):
        require_release_for_gating(GATE, "butler", None)
    require_release_for_gating(GATE, "operator", None)
    require_release_for_gating(GATE, "butler", {"kind": "until_note_superseded"})
    require_release_for_gating("Prefer the smaller binary.", "butler", None)


async def test_conditions_are_validated_on_write(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    project, _profile, _session, goal = await _setup(store)
    other, _p, _s, other_goal = await _setup(store)
    now = utc_now()
    with pytest.raises(NoteReleaseError, match="kind"):
        await validate_release_condition(store, goal, {"kind": "until_never"})
    with pytest.raises(NoteReleaseError, match="past"):
        await validate_release_condition(
            store,
            goal,
            {"kind": "until_time", "at": (now - timedelta(minutes=1)).isoformat()},
        )
    assert (
        await validate_release_condition(
            store, goal, {"kind": "until_time", "at": "2999-01-01T00:00:00Z"}
        )
    )["at"].startswith("2999-01-01T00:00:00")
    root = tmp_path / "gates"
    root.mkdir()
    with pytest.raises(NoteReleaseError, match="allowed root"):
        await validate_release_condition(
            store,
            goal,
            {"kind": "until_path_exists", "path": str(tmp_path / "elsewhere")},
            roots=[str(root)],
        )
    with pytest.raises(NoteReleaseError, match="no release roots"):
        await validate_release_condition(
            store,
            goal,
            {"kind": "until_path_exists", "path": str(root / "x")},
            roots=[],
        )
    item = await store.create(WorkItem(engagement_id=other.id, title="Elsewhere"))
    with pytest.raises(NoteReleaseError, match="project"):
        await validate_release_condition(
            store, goal, {"kind": "until_work_item", "item_id": item.id, "closed": True}
        )
    mine = await store.create(WorkItem(engagement_id=project.id, title="Ruling"))
    with pytest.raises(NoteReleaseError, match="at least one"):
        await validate_release_condition(
            store, goal, {"kind": "until_work_item", "item_id": mine.id}
        )
    with pytest.raises(NoteReleaseError, match="same project"):
        await validate_release_condition(
            store,
            goal,
            {
                "kind": "until_goal_status",
                "goal_id": other_goal.id,
                "statuses": ["completed"],
            },
        )
    with pytest.raises(NoteReleaseError, match="does not take"):
        await validate_release_condition(
            store, goal, {"kind": "until_note_superseded", "path": "/x"}
        )


async def test_post_refuses_unconditioned_butler_gate(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    _project, _profile, session, goal = await _setup(store)
    goals = ChatGoalService(store)
    with pytest.raises(NoteReleaseError):
        await post_goal_note(store, goals, session.id, GATE, author="butler")
    assert (await store.get(ChatGoal, goal.id)).supervisor_notes == []
    # Operator notes are not checked.
    posted = await post_goal_note(store, goals, session.id, GATE, author="operator")
    assert posted["release_condition"] is None


async def test_time_release_retires_note_and_stops_delivery(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    _project, _profile, session, goal = await _setup(store)
    goals = ChatGoalService(store)
    await goals.add_note(session.id, GoalNoteCreate(text="Keep the scope narrow."))
    at = utc_now() + timedelta(minutes=30)
    posted = await post_goal_note(
        store,
        goals,
        session.id,
        GATE,
        author="butler",
        release_condition={"kind": "until_time", "at": at.isoformat()},
    )
    goal = await store.get(ChatGoal, goal.id)
    assert any(n["text"] == GATE for n in notes_progress(goal) or [])
    # Not yet.
    same = await retire_released_notes(store, goal)
    assert same.revision == goal.revision
    heard = goal.guidance_revision
    retired = await retire_released_notes(store, goal, now=at + timedelta(seconds=1))
    entry = retired.metadata[NOTE_RELEASES_KEY][posted["note_id"]]
    assert entry["retired_at"] and "reached" in entry["retired_reason"]
    # The archive and active list are saved together, below the note limit.
    saved = await store.get(ChatGoal, goal.id)
    assert saved.revision == retired.revision
    assert posted["note_id"] not in {note.id for note in saved.supervisor_notes}
    [archived] = saved.metadata[PRUNED_NOTES_KEY]
    assert archived["id"] == posted["note_id"]
    assert archived["text"] == GATE
    assert archived["pruned_at"] == entry["retired_at"]
    assert (await retire_released_notes(store, saved)).revision == saved.revision
    assert [n["text"] for n in notes_progress(retired) or []] == [
        "Keep the scope narrow."
    ]
    assert GATE not in goal_guidance_text(retired)
    # A running turn hears the release, not the gate.
    assert retired.guidance_revision == heard + 1
    turn = ChatTurn.model_construct(goal_id=goal.id)
    addendum = await guidance_addendum(retired, turn, {GUIDANCE_MARKER: heard - 1})
    assert addendum is not None
    assert "released" in addendum.text
    assert "STOP WORK" not in addendum.text.split("released", 1)[0]
    assert addendum.text.count(GATE) == 1  # only quoted in the release notice


async def test_release_sweep_archives_legacy_retirements_without_new_delivery(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    project, _profile, session, goal = await _setup(store)
    result = await ChatGoalService(store).add_note(
        session.id, GoalNoteCreate(text="Earlier guidance.")
    )
    retired_at = utc_now().isoformat()
    legacy = await store.update(
        ChatGoal,
        goal.id,
        {
            "metadata": {
                **result.goal.metadata,
                NOTE_RELEASES_KEY: {result.note_id: {"retired_at": retired_at}},
            }
        },
        expected_revision=result.goal.revision,
    )

    assert await sweep_note_releases(store, [project.id]) == []
    saved = await store.get(ChatGoal, goal.id)
    assert saved.supervisor_notes == []
    assert saved.guidance_revision == legacy.guidance_revision
    assert saved.metadata[NOTE_RELEASES_KEY][result.note_id]["retired_at"] == retired_at
    assert [note["id"] for note in saved.metadata[PRUNED_NOTES_KEY]] == [result.note_id]


async def test_work_goal_superseded_and_path_conditions(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    project, _profile, session, goal = await _setup(store)
    goals = ChatGoalService(store)
    item = await store.create(
        WorkItem(engagement_id=project.id, title="Operator decision")
    )
    root = tmp_path / "gates"
    root.mkdir()
    marker = root / "approved.flag"
    roots = [str(root)]
    ruling = await post_goal_note(
        store,
        goals,
        session.id,
        "Wait for the operator ruling on scope.",
        author="butler",
        release_condition={
            "kind": "until_work_item",
            "item_id": item.id,
            "ruling": True,
        },
    )
    staged = await post_goal_note(
        store,
        goals,
        session.id,
        "Do not proceed past triage.",
        author="butler",
        release_condition={
            "kind": "until_work_item",
            "item_id": item.id,
            "stage": "validate",
        },
    )
    paused = await post_goal_note(
        store,
        goals,
        session.id,
        "Keep at most two workers.",
        author="butler",
        release_condition={"kind": "until_goal_status", "statuses": ["paused"]},
    )
    from nebula.v3.butler_note_release import attach_release_condition

    # A path condition attached with explicit roots, as validated on write.
    path_note = await post_goal_note(
        store, goals, session.id, "Hold the publish step.", author="operator"
    )
    goal = await store.get(ChatGoal, goal.id)
    await attach_release_condition(
        store,
        goal.id,
        path_note["note_id"],
        await validate_release_condition(
            store, goal, {"kind": "until_path_exists", "path": str(marker)}, roots=roots
        ),
        author="operator",
    )
    goal = await store.get(ChatGoal, goal.id)
    assert (
        await retire_released_notes(store, goal, roots=roots)
    ).revision == goal.revision

    await store.create(
        WorkUpdate(
            engagement_id=project.id,
            item_id=item.id,
            summary="Ruled: proceed with the narrow scope.",
            status="in_progress",
            actor_kind="operator",
            actor_id="operator",
        )
    )
    marker.write_text("ok")
    goal = await retire_released_notes(store, goal, roots=roots)
    releases = goal.metadata[NOTE_RELEASES_KEY]
    assert releases[ruling["note_id"]]["retired_reason"].startswith("operator ruled")
    assert releases[path_note["note_id"]]["retired_at"]
    assert not releases[staged["note_id"]]["retired_at"]
    assert not releases[paused["note_id"]]["retired_at"]

    current = await store.get(WorkItem, item.id)
    await store.update(
        WorkItem, item.id, {"stage": "validate"}, expected_revision=current.revision
    )
    goal = await retire_released_notes(store, goal, roots=roots)
    assert goal.metadata[NOTE_RELEASES_KEY][staged["note_id"]]["retired_at"]

    superseded = await post_goal_note(
        store,
        goals,
        session.id,
        "Halt the fuzzing lane.",
        author="butler",
        release_condition={"kind": "until_note_superseded"},
    )
    goal = await retire_released_notes(store, await store.get(ChatGoal, goal.id))
    assert not goal.metadata[NOTE_RELEASES_KEY][superseded["note_id"]]["retired_at"]
    await goals.add_note(
        session.id, GoalNoteCreate(text="Resume the fuzzing lane.", author="butler")
    )
    retired = await sweep_note_releases(store, [project.id])
    assert {row["note_id"] for row in retired} == {superseded["note_id"]}
    goal = await store.get(ChatGoal, goal.id)
    assert goal.status == ChatGoalStatus.RUNNING
    texts = [n["text"] for n in notes_progress(goal) or []]
    assert texts == ["Resume the fuzzing lane.", "Keep at most two workers."]


async def test_post_note_and_restart_reuses_recovery(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    project, profile, session, goal = await _setup(store)
    turn = await _turn(store, project, profile, session, goal, ChatTurnStatus.ROUTING)
    work = FakeWork(store)
    result = await post_note_and_restart(
        store,
        work,
        session.id,
        "Switch to the second binary now.",
        author="butler",
    )
    assert result["restart"]["outcome"] == "recovered", result
    assert result["restart"]["resumed"] is True
    assert work.chat.stopped == [turn.id]
    assert (await store.get(ChatGoal, goal.id)).status == ChatGoalStatus.RUNNING

    idle = await post_note_and_restart(
        store, work, session.id, "One more hint.", author="butler"
    )
    assert idle["restart"] == {"outcome": "no_turn_in_flight"}


async def test_butler_tool_posts_with_condition_and_audits(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    project, _profile, session, goal = await _setup(store)
    work = FakeWork(store)
    disabled = ButlerNoteRelease(
        store, work, project.id, policy_loader=lambda: _policy(tmp_path, enabled=False)
    )
    (action,) = disabled.actions()
    assert action.spec.name == "nebula.supervisor.post_goal_note"
    with pytest.raises(SupervisorDisabled):
        await action._handler({"session_id": session.id, "text": "x"})
    tool = ButlerNoteRelease(
        store, work, project.id, policy_loader=lambda: _policy(tmp_path)
    )
    from nebula.v3.tools import GuidedToolError

    # Refused before anything is saved, with Core's own reason for the model.
    with pytest.raises(GuidedToolError) as refused:
        await tool.post({"session_id": session.id, "text": GATE})
    assert "release_condition" in refused.value.problem
    assert refused.value.field == "release_condition"
    assert getattr(refused.value, "_nebula_before_execution", False) is True
    assert not (await store.get(ChatGoal, goal.id)).metadata.get(NOTE_RELEASES_KEY)
    result = await tool.post(
        {
            "session_id": session.id,
            "text": GATE,
            "release_condition": {"kind": "until_goal_status", "statuses": ["paused"]},
        }
    )
    saved = await store.get(ChatGoal, goal.id)
    assert saved.metadata[NOTE_RELEASES_KEY][result["note_id"]]["author"] == "butler"
    audit = [
        json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()
    ]
    assert [entry["allowed"] for entry in audit] == [False, True]
    other, _p, other_session, _g = await _setup(store)
    with pytest.raises(PermissionError):
        await tool.post({"session_id": other_session.id, "text": "hint"})


async def test_work_add_goal_note_refuses_a_gating_note_with_the_reason(tmp_path):
    # The work tool posts through Core's API, whose 422 would reach Butler as
    # "could not complete"; the same pre-write check now refuses with its reason.
    from types import SimpleNamespace

    from nebula.v3.control_assistant_work import ControlAssistantWork
    from nebula.v3.tools import GuidedToolError

    work = ControlAssistantWork.__new__(ControlAssistantWork)
    sent: list = []

    async def _chat(project_id, session_id):
        return SimpleNamespace(id="s1")

    async def _get(session_id):
        return SimpleNamespace(id="g1")

    async def _request(*args, **kwargs):
        sent.append(args)
        return {"note_id": "n1", "delivery": "next_turn"}

    work._chat = _chat  # type: ignore[method-assign]
    work.goals = SimpleNamespace(get=_get)  # type: ignore[attr-defined]
    work._request = _request  # type: ignore[method-assign]
    with pytest.raises(GuidedToolError) as refused:
        await work.add_goal_note("p1", {"session_id": "s1", "text": GATE})
    assert "release_condition" in refused.value.problem
    assert getattr(refused.value, "_nebula_before_execution", False) is True
    assert sent == []


async def test_a_review_verdict_with_gating_words_reaches_the_goal(tmp_path):
    from nebula.v3.butler_independent_review import ButlerIndependentReview
    from nebula.v3.control_assistant_work import (
        ADD_GOAL_NOTE_SCHEMA,
        ControlAssistantWork,
    )
    from nebula.v3.tools import GuidedToolError

    store = NebulaStore(tmp_path / "goals.db")
    _project, _profile, session, goal = await _setup(store)
    goals = ChatGoalService(store)
    work = ControlAssistantWork.__new__(ControlAssistantWork)
    work.goals = goals

    async def _chat(project_id, session_id):
        return session

    async def _request(method, path, body):
        result = await goals.add_note(session.id, GoalNoteCreate.model_validate(body))
        return result.model_dump(mode="json")

    async def goal_detail(*_args):
        return {}

    work._chat, work._request, work.goal_detail = _chat, _request, goal_detail
    review = ButlerIndependentReview(store, work, "p1")
    record = {
        "id": "review-1",
        "verdict": "NOT_READY",
        "summary": "The control is missing.",
        "must_do": ["Test the old build. Do not run it on the new one."],
        "residuals": [],
        "reviewer_model": "reviewer",
    }
    assert is_gating_text(record["must_do"][0])
    recorded = await review._record(goal, record)
    applied = await review._apply(session.id, recorded, record, "feed")
    assert applied["note_added"] is True
    saved = await goals.get(session.id)
    assert record["must_do"][0] in goal_guidance_text(saved)

    # Naming the purpose does not dodge the gate, through Butler's tool or
    # with a request to the goal API: only the recorded verdict passes.
    assert "purpose" not in ADD_GOAL_NOTE_SCHEMA["properties"]
    dodge = {"text": GATE, "purpose": "independent_review"}
    with pytest.raises(GuidedToolError):
        await work.add_goal_note("p1", {"session_id": session.id, **dodge})
    with pytest.raises(NoteReleaseError):
        await goals.add_note(session.id, GoalNoteCreate(author="butler", **dodge))
    assert (await goals.get(session.id)).supervisor_notes == saved.supervisor_notes
