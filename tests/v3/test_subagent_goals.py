"""Subagents work on goals of their own when their main agent works on one."""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio

import pytest

from nebula.v3.butler_monitors import ButlerMonitorService, MonitorError
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalWrite
from nebula.v3.chat_queue import ChatQueueService
from nebula.v3.chat_subagents import (
    SUBAGENT_GOAL_CONTINUATIONS,
    SUBAGENT_GOALS_OFFERED_KEY,
)
from nebula.v3.domain import (
    ButlerMonitor,
    ChatGoal,
    ChatSession,
    ChatSubagent,
    ChatSubagentMessage,
    ChatSubagentStatus,
    ChatTurn,
    utc_now,
)
from nebula.v3.storage import ConflictError, revise_latest
from tests.v3.test_chat_subagents import (
    RoutedProvider,
    _call,
    _drain,
    _finish,
    _met,
    _request,
    _response,
    _setup,
    _until,
)

GOAL = {"objective": "List auth faults", "completion_criteria": ["Faults listed"]}


async def _goal_turn(tmp_path, parent, child):
    """Run one goal turn of a main agent and return what a test needs."""

    provider = RoutedProvider([_response(text="Ready."), *parent], child)
    store, project, profile, chat = await _setup(tmp_path, provider)
    first = await chat.prepare_async(_request(project, content="Hello."))
    await _drain(chat, await chat.start_provider_turn(first))
    session_id = first.session.id
    goals = ChatGoalService(store)
    draft = await goals.create(
        session_id,
        GoalCreate(
            objective="Review auth", completion_criteria=["Reported"], step_budget=1
        ),
    )
    goal = await goals.write(
        session_id, GoalWrite(expected_revision=draft.revision, action="start")
    )
    prepared = await chat.prepare_async(
        _request(
            project,
            content="Delegate.",
            session_id=session_id,
            goal_id=goal.id,
            allow_subagents=True,
        )
    )
    return provider, store, chat, session_id, goal, prepared


async def _only(store) -> ChatSubagent:
    (record,) = await store.list_entities(ChatSubagent)
    return record


async def _settled(store) -> bool:
    records = await store.list_entities(ChatSubagent)
    return bool(records) and all(item.finished_at for item in records)


async def test_a_start_without_a_goal_is_refused_then_works_until_declared(tmp_path):
    provider, store, chat, session_id, goal, prepared = await _goal_turn(
        tmp_path,
        [
            _call("p1", "start_subagent", task="Review auth.", name="Auth"),
            _call("p2", "start_subagent", task="Review auth.", name="Auth", goal=GOAL),
            _finish("p3"),
            _response(text="Started."),
            _finish("p4"),
            _response(text="Read it."),
        ],
        [
            _response(text="Looked at half."),
            _met("c1"),
            _response(text="Cookies lack SameSite."),
        ],
    )
    await _drain(chat, await chat.start_provider_turn(prepared))
    refusal = str([item.output for item in provider.parent_requests[2].tool_results])
    assert "goal of its own" in refusal and "completion_criteria" in refusal

    await _until(lambda: _settled(store))
    record = await _only(store)
    assert record.goal is not None
    assert (record.goal.status, record.rounds) == ("met", 2)
    assert "Cookies lack SameSite." in record.result
    # The main agent's goal is the only one a board can list.
    assert [item.id for item in await store.list_entities(ChatGoal)] == [goal.id]
    view = await chat.subagents.view(record)
    assert view["goal"]["status"] == "met"
    await chat.shutdown()


async def test_an_undeclared_goal_stops_after_its_rounds_and_reads_not_met(tmp_path):
    rounds = SUBAGENT_GOAL_CONTINUATIONS + 1
    _, store, chat, _, _, prepared = await _goal_turn(
        tmp_path,
        [
            _call("p1", "start_subagent", task="Review auth.", goal=GOAL),
            _finish("p2"),
            _response(text="Started."),
            _finish("p3"),
            _response(text="Read it."),
        ],
        [_response(text=f"Part {index}.") for index in range(rounds)],
    )
    await _drain(chat, await chat.start_provider_turn(prepared))
    await _until(lambda: _settled(store), timeout=20)
    record = await _only(store)
    assert record.rounds == rounds
    assert (await chat.subagents.view(record))["goal"]["status"] == "not_met"
    await chat.shutdown()


async def test_a_turn_an_older_core_prepared_may_still_start_without_a_goal(tmp_path):
    _, store, chat, _, _, prepared = await _goal_turn(
        tmp_path,
        [
            _call("p1", "start_subagent", task="Review auth."),
            _finish("p2"),
            _response(text="Started."),
            _finish("p3"),
            _response(text="Read it."),
        ],
        [_response(text="Done.")],
    )
    turn_id = prepared.turn.id
    await revise_latest(
        store,
        ChatTurn,
        turn_id,
        lambda turn: {
            "request_snapshot": {
                key: value
                for key, value in turn.request_snapshot.items()
                if key != SUBAGENT_GOALS_OFFERED_KEY
            }
        },
    )
    prepared.turn = await store.get(ChatTurn, turn_id)
    await _drain(chat, await chat.start_provider_turn(prepared))
    await _until(lambda: _settled(store))
    record = await _only(store)
    # It has no goal and ends after one round, as it did before goals.
    assert (record.goal, record.rounds) == (None, 1)
    assert record.status == ChatSubagentStatus.COMPLETED
    await chat.shutdown()


async def test_butler_starts_edits_and_watches_a_subagent_goal(tmp_path):
    provider, store, chat, session_id, goal, prepared = await _goal_turn(
        tmp_path,
        [_finish("p1"), _response(text="Working.")]
        + [_finish("p2"), _response(text="Read it.")] * 4,
        [
            _call(
                "c1",
                "report_goal_outcome",
                outcome="blocked",
                summary="No source access.",
            ),
            _response(text="Blocked."),
            _met("c2"),
            _response(text="Listed."),
        ],
    )
    await _drain(chat, await chat.start_provider_turn(prepared))
    await store.create(
        ChatSession(
            id="butler",
            engagement_id="project",
            provider_profile_id="provider",
            model="model-a",
            title="Butler",
            metadata={"control_assistant": True},
        )
    )
    queue = ChatQueueService(store, chat, None)
    monitors = ButlerMonitorService(store, queue)
    # Keep the main goal running past its one-step budget.
    await revise_latest(store, ChatGoal, goal.id, lambda _: {"step_budget": 50})

    provider.child_gate = asyncio.Event()
    start = dict(task="Review auth.", goal=GOAL, name="Auth", request_id="req-00001")
    start["capabilities"] = {"tool_names": []}
    record = await chat.subagents.start_for_supervisor(session_id, **start)
    again = await chat.subagents.start_for_supervisor(session_id, **start)
    # Narrowed to no other tools, it still can declare its outcome.
    assert record.parent_request["capabilities"]["tool_names"] == []
    assert again.id == record.id and record.parent_session_id == session_id
    told = [
        item.content
        for item in await store.list_entities(ChatSubagentMessage)
        if "Butler started this subagent" in item.content
    ]
    assert len(told) == 1

    # Unwatched, only the main agent hears; watched, Butler does too.
    assert await monitors.tick() == 0
    monitor = await monitors.create(
        "butler",
        instruction="Unblock it.",
        subagent=record.id,
        request_key="watch-sub",
    )
    assert monitor.target_subagent_id == record.id and monitor.target_goal_id == goal.id
    provider.child_gate.set()
    await _until(lambda: _settled(store))
    record = await _only(store)
    assert record.goal is not None and record.goal.status == "blocked"
    # Butler's thread is woken once, with what the subagent declared.
    assert await monitors.tick() == 1
    (wake,) = (await queue.get("butler")).items
    assert "No source access." in str(wake) and "blocked" in str(wake)
    activity = await monitors._activity(
        await store.get(ChatSession, "butler"),
        await store.get(ButlerMonitor, monitor.id),
        utc_now(),
    )
    assert activity is not None
    assert activity["goals"][0]["status"] == "blocked"
    assert activity["goals"][0]["summary"] == "No source access."
    assert activity["target_ended"] is False

    edited = await chat.subagents.edit_goal(
        session_id,
        record.id,
        objective="List auth faults from the docs",
        expected_goal_revision=1,
    )
    assert edited.goal is not None
    assert edited.goal.completion_criteria == ["Faults listed"]
    await _until(lambda: _settled(store))
    record = await _only(store)
    assert record.goal is not None
    assert (record.goal.status, record.rounds) == ("met", 2)
    assert record.goal.objective == "List auth faults from the docs"
    with pytest.raises(ConflictError):
        await chat.subagents.edit_goal(
            session_id, record.id, objective="Again", expected_goal_revision=1
        )
    with pytest.raises(MonitorError):
        await monitors.create(
            "butler", instruction="x", subagent="missing", request_key="watch-none"
        )
    await chat.shutdown()
