from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from tests.v3.async_test_support import AsyncTestClient as TestClient
from fastapi import HTTPException
from pydantic import ValidationError

import nebula.v3.chat as chat_module
import nebula.v3.chat_goals as chat_goals_module
from nebula.v3.chat import (
    ChatCompletionRequest,
    ChatConfigurationError,
    ChatHistoryConflict,
    ChatRuntimeSwitchRequest,
    ChatService,
    _goal_time_instruction,
)
from nebula.v3.chat_goals import (
    ChatGoalService,
    GoalCreate,
    GoalUpdate,
    GoalWrite,
    goals_router,
)
from nebula.v3.chat_goal_tools import (
    GOAL_COMPLETE_TOOL_NAME,
    GoalCompletionProposal,
    agent_completion_changes,
)
from nebula.v3.context import estimate_model_request
from nebula.v3.domain import (
    CHAT_GOAL_CHILD_LIMIT,
    DEFAULT_GOAL_RESUME_INSTRUCTION,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatTokenUsage,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    ProviderProfile,
    utc_now,
)
from nebula.v3.recovery_markers import OPERATOR_RECOVERY_PAUSE
from nebula.v3.storage import ConflictError, NebulaStore
from nebula.v3.skill_catalog import SkillSnapshot
from nebula.v3.providers import ModelMessage, ModelRequest, ModelResponse, ToolChoice
from tests.v3.test_chat import FakeProvider, _admitted_stream


async def setup_goal(tmp_path):
    store = NebulaStore(tmp_path / "goals.db")
    (await store.create(Engagement(id="project", name="Project")))
    provider = await store.create(
        ProviderProfile(id="provider", name="Provider", provider_type="openrouter")
    )
    (
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Goal chat",
                provider_profile_id=provider.id,
                model="model",
            )
        )
    )
    return store, ChatGoalService(store)


async def test_goal_time_limit_requires_at_least_thirty_minutes(tmp_path):
    _, goals = await setup_goal(tmp_path)
    with pytest.raises(ValidationError, match="time_budget_seconds"):
        GoalCreate(
            objective="Short goal",
            completion_criteria=["Done"],
            time_budget_seconds=1799,
        )
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Timed goal",
            completion_criteria=["Done"],
            time_budget_seconds=1800,
        ),
    )
    assert (await goals.read("session")).time_budget_seconds == 1800
    with pytest.raises(ValidationError, match="time_budget_seconds"):
        GoalUpdate(
            expected_revision=draft.revision,
            objective=draft.objective,
            completion_criteria=draft.completion_criteria,
            time_budget_seconds=1799,
        )


async def test_goal_time_reminders_use_active_time_and_escalate_at_five_minutes(
    tmp_path,
):
    _, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Timed goal",
            completion_criteria=["Done"],
            time_budget_seconds=1800,
        ),
    )
    now = utc_now()
    assert _goal_time_instruction(draft, now) == ""
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    ten_minute_goal = running.model_copy(
        update={"active_since": now - timedelta(minutes=20)}
    )
    assert "Wind down over the next few turns" in _goal_time_instruction(
        ten_minute_goal, now
    )
    five_minute_goal = running.model_copy(
        update={"active_since": now - timedelta(minutes=25)}
    )
    reminder = _goal_time_instruction(five_minute_goal, now)
    assert "5 minutes or less" in reminder
    assert "clean up" in reminder
    overdue = _goal_time_instruction(
        running.model_copy(update={"active_since": now - timedelta(minutes=30)}),
        now,
    )
    assert "active-time limit has passed" in overdue
    assert "Do not start new work" in overdue


async def test_five_minute_reminder_reaches_the_provider_request(tmp_path):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Timed goal",
            completion_criteria=["Clean handoff"],
            time_budget_seconds=1800,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    (
        await store.update(
            ChatGoal,
            running.id,
            {"elapsed_seconds": 25 * 60, "active_since": utc_now()},
            expected_revision=running.revision,
        )
    )
    chat = ChatService(
        store, provider_factory=lambda _: FakeProvider("provider", local=False)
    )
    prepared = await chat.prepare(_goal_request(running.id, "Continue"))
    assert "5 minutes or less" in prepared.model_request.instructions
    assert "clean up" in prepared.model_request.instructions


async def test_long_goal_turn_receives_updated_reminders_at_each_model_step(tmp_path):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Long running research",
            completion_criteria=["Give a clean handoff"],
            time_budget_seconds=1800,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    provider = FakeProvider("provider", local=False)
    chat = ChatService(store, provider_factory=lambda _: provider)
    prepared = await chat.prepare(_goal_request(running.id, "Keep working"))
    request = prepared.model_request
    assert "Goal time reminder:" not in request.instructions

    async def scenario() -> None:
        await chat._complete_with_context_recovery(prepared, request)
        assert "Goal time reminder:" not in provider.requests[-1].instructions

        goal = await goals.get("session")
        (
            await store.update(
                ChatGoal,
                goal.id,
                {"elapsed_seconds": 20 * 60, "active_since": utc_now()},
                expected_revision=goal.revision,
            )
        )
        await chat._complete_with_context_recovery(prepared, request)
        ten_minute_request = provider.requests[-1]
        assert "Wind down over the next few turns" in ten_minute_request.instructions

        goal = await goals.get("session")
        (
            await store.update(
                ChatGoal,
                goal.id,
                {"elapsed_seconds": 25 * 60, "active_since": utc_now()},
                expected_revision=goal.revision,
            )
        )
        await chat._complete_with_context_recovery(prepared, ten_minute_request)
        five_minute_request = provider.requests[-1]
        assert "5 minutes or less" in five_minute_request.instructions
        assert "10 minutes or less" not in five_minute_request.instructions
        assert five_minute_request.instructions.count("Goal time reminder:") == 1

        goal = await goals.get("session")
        (
            await store.update(
                ChatGoal,
                goal.id,
                {"elapsed_seconds": 30 * 60, "active_since": utc_now()},
                expected_revision=goal.revision,
            )
        )
        await chat._complete_with_context_recovery(prepared, five_minute_request)
        overdue_request = provider.requests[-1]
        assert "active-time limit has passed" in overdue_request.instructions
        assert "5 minutes or less" not in overdue_request.instructions
        assert overdue_request.instructions.count("Goal time reminder:") == 1

        async for _ in chat._stream_with_context_recovery(prepared, request):
            pass
        assert "active-time limit has passed" in provider.requests[-1].instructions
        assert len((await store.list_entities(ChatTurn, engagement_id="project"))) == 1

    (await scenario())


async def test_parked_subagent_wait_becomes_due_at_goal_reminder(tmp_path, monkeypatch):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Wait for research",
            completion_criteria=["Handoff before time runs out"],
            time_budget_seconds=1800,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    chat = ChatService(
        store, provider_factory=lambda _: FakeProvider("provider", local=False)
    )
    prepared = await chat.prepare(_goal_request(running.id, "Wait for the child"))
    turn = await chat._save_tool_step(
        prepared.turn,
        {
            "tool_call_id": "wait-1",
            "name": "wait_subagents",
            "status": "waiting_callback",
            "subagent_wait": {"ids": ["child-1"], "mode": "any"},
        },
        status=ChatTurnStatus.WAITING_CALLBACK,
    )
    assert (await chat._goal_time_wait_candidates()) == []
    wait_started = turn.updated_at
    monkeypatch.setattr(
        chat_module, "utc_now", lambda: wait_started + timedelta(minutes=20)
    )
    assert [item.id for item in (await chat._goal_time_wait_candidates())] == [turn.id]
    assert not (
        await chat._goal_time_wait_due(
            turn.model_copy(
                update={"updated_at": wait_started + timedelta(minutes=21)}
            ),
            wait_started + timedelta(minutes=22),
        )
    )
    assert await chat._goal_time_wait_due(
        turn.model_copy(update={"updated_at": wait_started + timedelta(minutes=21)}),
        wait_started + timedelta(minutes=25),
    )
    assert await chat._goal_time_wait_due(
        turn.model_copy(update={"updated_at": wait_started + timedelta(minutes=31)}),
        wait_started + timedelta(minutes=32),
    )


async def test_goal_content_can_be_edited_before_and_after_start(tmp_path):
    _, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(objective="Initial draft", completion_criteria=["Old criterion"]),
    )
    edited_draft = await goals.update(
        "session",
        GoalUpdate(
            expected_revision=draft.revision,
            objective="Ready to start",
            completion_criteria=["Draft edit persisted"],
            plan=["Start"],
            step_budget=3,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=edited_draft.revision, action="start")
    )
    edited_running = await goals.update(
        "session",
        GoalUpdate(
            expected_revision=running.revision,
            objective="Updated while running",
            completion_criteria=["Running edit persisted"],
            plan=["Continue", "Verify"],
            step_budget=4,
        ),
    )

    assert edited_running.status == ChatGoalStatus.RUNNING
    assert edited_running.objective == "Updated while running"
    assert edited_running.completion_criteria == ["Running edit persisted"]
    assert edited_running.plan == ["Continue", "Verify"]
    assert edited_running.step_budget == 4


async def test_goal_resume_instruction_defaults_edits_and_dispatches_in_same_session(
    tmp_path,
):
    store, goals = await setup_goal(tmp_path)
    original = await goals.create(
        "session", GoalCreate(objective="Inspect", completion_criteria=["Done"])
    )
    assert original.resume_instruction == DEFAULT_GOAL_RESUME_INSTRUCTION
    assert (
        ChatGoal.model_validate(
            original.model_dump(exclude={"resume_instruction"})
        ).resume_instruction
        == DEFAULT_GOAL_RESUME_INSTRUCTION
    )

    custom = "Review the saved findings, then verify the last open question."
    edited = await goals.update(
        "session",
        GoalUpdate(
            expected_revision=original.revision,
            objective=original.objective,
            completion_criteria=original.completion_criteria,
            resume_instruction=custom,
        ),
    )
    retained = await goals.update(
        "session",
        GoalUpdate(
            expected_revision=edited.revision,
            objective="Inspect and report",
            completion_criteria=edited.completion_criteria,
        ),
    )
    assert retained.resume_instruction == custom
    running = await goals.write(
        "session", GoalWrite(expected_revision=retained.revision, action="start")
    )
    paused = await goals.write(
        "session", GoalWrite(expected_revision=running.revision, action="pause")
    )
    dispatched: list[tuple[str, str]] = []

    async def dispatch(session_id: str, instruction: str) -> str:
        dispatched.append((session_id, instruction))
        return "turn"

    app = FastAPI()
    app.include_router(goals_router(store, goal_dispatcher=dispatch))
    async with TestClient(app) as client:
        response = await client.post(
            "/chat/sessions/session/goal/actions",
            json={"expected_revision": paused.revision, "action": "resume"},
        )
    assert response.status_code == 200
    assert response.json()["resume_instruction"] == custom
    assert dispatched == [("session", custom)]

    with pytest.raises(ValidationError, match="resume instruction cannot be blank"):
        GoalCreate(
            objective="Inspect",
            completion_criteria=["Done"],
            resume_instruction="  ",
        )


async def test_goal_edit_rejects_stale_revision_and_terminal_history(tmp_path):
    _, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session", GoalCreate(objective="Original", completion_criteria=["Done"])
    )
    edited = await goals.update(
        "session",
        GoalUpdate(
            expected_revision=draft.revision,
            objective="Current",
            completion_criteria=["Done"],
        ),
    )
    with pytest.raises(ConflictError, match="review the latest goal"):
        (
            await goals.update(
                "session",
                GoalUpdate(
                    expected_revision=draft.revision,
                    objective="Stale overwrite",
                    completion_criteria=["Done"],
                ),
            )
        )
    cancelled = await goals.write(
        "session", GoalWrite(expected_revision=edited.revision, action="cancel")
    )
    with pytest.raises(ConflictError, match="cannot be edited"):
        (
            await goals.update(
                "session",
                GoalUpdate(
                    expected_revision=cancelled.revision,
                    objective="Rewrite history",
                    completion_criteria=["Done"],
                ),
            )
        )


async def test_goal_resume_requires_interrupted_turn_recovery(tmp_path):
    store, goals = await setup_goal(tmp_path)
    goal = await goals.create(
        "session",
        GoalCreate(objective="Continue", completion_criteria=["Done"]),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=goal.revision, action="start")
    )
    paused = await goals.write(
        "session", GoalWrite(expected_revision=running.revision, action="pause")
    )
    turn = await store.create(
        ChatTurn(
            engagement_id="project",
            session_id="session",
            goal_id=goal.id,
            provider_profile_id="provider",
            model="model",
            status=ChatTurnStatus.INTERRUPTED,
            request_snapshot={"recovery": {"required": True, "cause": "core_shutdown"}},
        )
    )
    with pytest.raises(ConflictError, match="interrupted response needs recovery"):
        (
            await goals.write(
                "session", GoalWrite(expected_revision=paused.revision, action="resume")
            )
        )
    assert (await goals.get("session")).status == ChatGoalStatus.PAUSED
    (
        await store.update(
            ChatTurn,
            turn.id,
            {"request_snapshot": {"recovery": {"required": False}}},
            expected_revision=turn.revision,
        )
    )
    assert (
        await goals.write(
            "session", GoalWrite(expected_revision=paused.revision, action="resume")
        )
    ).status == ChatGoalStatus.RUNNING


async def test_parent_cancel_stops_child_and_reserves_budget(tmp_path):
    store, service = await setup_goal(tmp_path)
    parent = await service.create(
        "session",
        GoalCreate(
            objective="Parent work",
            completion_criteria=["Children stay bounded"],
            child_budget=1,
        ),
    )
    started = await service.write(
        "session", GoalWrite(expected_revision=parent.revision, action="start")
    )
    child = await service.start_child(
        "session",
        GoalCreate(objective="Child work", completion_criteria=["Isolated"]),
    )
    assert child.parent_goal_id == started.id
    assert child.status == ChatGoalStatus.DRAFT
    parent_after = await service.get("session")
    assert parent_after.children_started == 1
    assert child.session_id in parent_after.child_session_ids
    with pytest.raises(ConflictError, match="child budget is exhausted"):
        (
            await service.start_child(
                "session",
                GoalCreate(objective="Another child", completion_criteria=["No"]),
            )
        )
    cancelled = await service.write(
        "session",
        GoalWrite(expected_revision=parent_after.revision, action="cancel"),
    )
    assert cancelled.status == ChatGoalStatus.CANCELLED
    assert (await service.get(child.session_id)).status == ChatGoalStatus.CANCELLED


async def _started_family(service, generations: int) -> list[ChatGoal]:
    """A running goal, its running child, that one's child and so on."""

    goal = await service.create(
        "session",
        GoalCreate(objective="Goal 0", completion_criteria=["x"], child_budget=1),
    )
    family = [
        await service.write(
            "session", GoalWrite(expected_revision=goal.revision, action="start")
        )
    ]
    for level in range(1, generations):
        parent = family[-1]
        # A child starts without children of its own; an edit may allow them.
        await service.store.update(ChatGoal, parent.id, {"child_budget": 1})
        child = await service.start_child(
            parent.session_id,
            GoalCreate(objective=f"Goal {level}", completion_criteria=["x"]),
        )
        family.append(
            await service.write(
                child.session_id,
                GoalWrite(expected_revision=child.revision, action="start"),
            )
        )
    return family


@pytest.mark.parametrize("cancelled", [0, 1, 2])
async def test_cancel_stops_the_running_response_of_every_generation(
    tmp_path, cancelled
):
    store, service = await setup_goal(tmp_path)
    family = await _started_family(service, 3)
    last = family[-1]
    asked, answer = asyncio.Event(), asyncio.Event()

    class Slow(FakeProvider):
        async def complete(self, request):
            asked.set()
            await answer.wait()
            return await super().complete(request)

    provider = Slow("provider", local=False)
    chat = ChatService(store, provider_factory=lambda _: provider)
    prepared = await chat.prepare(
        ChatCompletionRequest(
            engagement_id="project",
            session_id=last.session_id,
            goal_id=last.id,
            provider_id="provider",
            model="model-a",
            messages=[{"role": "user", "content": "go"}],
            include_knowledge=False,
            stream=True,
        )
    )

    async def drain():
        async for _ in _admitted_stream(chat, prepared):
            pass

    task = asyncio.create_task(drain())
    await asyncio.wait_for(asked.wait(), 10)
    session_id = family[cancelled].session_id
    current = await service.get(session_id)
    await service.write(
        session_id, GoalWrite(expected_revision=current.revision, action="cancel")
    )
    stopped = await service.get(last.session_id)
    assert stopped.status == ChatGoalStatus.CANCELLED
    assert (
        stopped.execution_owner_id,
        stopped.execution_claim_id,
        stopped.execution_claimed_at,
    ) == (None, None, None)
    answer.set()
    with pytest.raises(ChatHistoryConflict, match="goal ownership changed"):
        await task
    turn = await store.get(ChatTurn, prepared.turn.id)
    assert turn.status != ChatTurnStatus.COMPLETE
    await chat.shutdown()


async def test_parent_pause_keeps_the_childs_execution_claim(tmp_path):
    store, service = await setup_goal(tmp_path)
    parent, child = await _started_family(service, 2)
    await store.update(
        ChatGoal,
        child.id,
        {
            "execution_owner_id": "w",
            "execution_claim_id": "t",
            "execution_claimed_at": utc_now(),
        },
    )
    parent = await service.get("session")
    await service.write(
        "session", GoalWrite(expected_revision=parent.revision, action="pause")
    )
    paused = await service.get(child.session_id)
    assert paused.status == ChatGoalStatus.PAUSED
    assert paused.execution_claim_id == "t"


@pytest.mark.parametrize("orphaned_before", [False, True])
async def test_child_goal_of_a_deleted_parent_becomes_a_main_goal(
    tmp_path, orphaned_before
):
    from nebula.v3.butler_board import butler_board_router
    from nebula.v3.butler_review import build_review_packet
    from nebula.v3.idle_goal_reconcile import run_idle_goal_reconcile

    store, service = await setup_goal(tmp_path)
    parent, child, grandchild = await _started_family(service, 3)
    before = await store.get(ChatSession, child.session_id)
    await store.delete_chat_session("session")
    if orphaned_before:
        # What a delete by an earlier version left.
        await store.update(ChatGoal, child.id, {"parent_goal_id": parent.id})
        await store.update(
            ChatSession,
            child.session_id,
            {"parent_session_id": "session", "metadata": before.metadata},
        )
        started = asyncio.Event()
        started.set()
        core = SimpleNamespace(
            store=store,
            shutting_down=False,
            reconcile_idle_running_goals=AsyncMock(return_value=[]),
        )
        loop = asyncio.create_task(
            run_idle_goal_reconcile(core, core, started=started, period=0.01)
        )
        async with asyncio.timeout(10):
            while (await store.get(ChatGoal, child.id)).parent_goal_id:
                await asyncio.sleep(0.01)
            while not core.reconcile_idle_running_goals.await_count:
                await asyncio.sleep(0.01)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        assert await store.free_orphaned_child_goals() == []

    freed = await store.get(ChatGoal, child.id)
    assert freed.parent_goal_id is None
    assert freed.status == ChatGoalStatus.RUNNING
    chat = await store.get(ChatSession, child.session_id)
    assert chat.parent_session_id is None
    assert not {"delegated_from_goal_id", "delegated_from_session_id"} & set(
        chat.metadata
    )
    # What it did as a child can still be reviewed.
    events = [
        event
        for event in await store.list_operation_events("project")
        if event.payload.get("goal_id") == child.id
    ]
    assert events
    packet = await build_review_packet(store, "project", events[0])
    assert packet.actor_role == "subagent"
    # Its own child still has its parent.
    assert (await store.get(ChatGoal, grandchild.id)).parent_goal_id == child.id
    app = FastAPI()
    app.include_router(butler_board_router(store))
    async with TestClient(app) as client:
        board = (await client.get("/butler/board")).json()
    assert [item["session_id"] for item in board["items"]] == [child.session_id]


async def test_goal_requires_explicit_start_and_revision_safe_lifecycle(tmp_path):
    store, service = await setup_goal(tmp_path)
    goal = await service.create(
        "session",
        GoalCreate(
            objective="Inspect the workspace safely",
            completion_criteria=["Focused checks pass"],
            plan=["Inspect", "Validate"],
            token_budget=10_000,
            time_budget_seconds=3600,
            step_budget=8,
            child_budget=0,
        ),
    )
    assert goal.status == ChatGoalStatus.DRAFT
    assert goal.started_at is None
    with pytest.raises(ConflictError):
        (
            await service.create(
                "session",
                GoalCreate(objective="Duplicate", completion_criteria=["Done"]),
            )
        )

    running = await service.write(
        "session", GoalWrite(expected_revision=goal.revision, action="start")
    )
    assert running.status == ChatGoalStatus.RUNNING
    assert running.started_at is not None
    with pytest.raises(ConflictError):
        (
            await service.write(
                "session", GoalWrite(expected_revision=goal.revision, action="pause")
            )
        )
    paused = await service.write(
        "session", GoalWrite(expected_revision=running.revision, action="pause")
    )
    resumed = await service.write(
        "session", GoalWrite(expected_revision=paused.revision, action="resume")
    )
    completed = await service.write(
        "session",
        GoalWrite(
            expected_revision=resumed.revision,
            action="complete",
            completion_summary="The focused checks passed.",
            completion_evidence=[{"kind": "test", "result": "passed"}],
        ),
    )
    assert completed.status == ChatGoalStatus.COMPLETED
    assert completed.completion_evidence[0]["result"] == "passed"
    assert (await store.count(ChatGoal)) == 1


async def test_running_goal_read_reports_live_elapsed_without_changing_revision(
    tmp_path, monkeypatch
):
    _, service = await setup_goal(tmp_path)
    created = await service.create(
        "session", GoalCreate(objective="Inspect", completion_criteria=["Done"])
    )
    started_at = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(chat_goals_module, "utc_now", lambda: started_at)
    running = await service.write(
        "session", GoalWrite(expected_revision=created.revision, action="start")
    )
    monkeypatch.setattr(
        chat_goals_module, "utc_now", lambda: started_at + timedelta(seconds=125)
    )

    snapshot = await service.read("session")

    assert snapshot.elapsed_seconds == pytest.approx(125)
    assert snapshot.revision == running.revision
    assert (await service.get("session")).elapsed_seconds == 0


async def test_goal_block_and_cancel_are_explicit_and_session_delete_cascades(tmp_path):
    store, service = await setup_goal(tmp_path)
    goal = await service.create(
        "session",
        GoalCreate(objective="Investigate", completion_criteria=["Evidence retained"]),
    )
    running = await service.write(
        "session", GoalWrite(expected_revision=goal.revision, action="start")
    )
    blocked = await service.write(
        "session",
        GoalWrite(
            expected_revision=running.revision,
            action="block",
            reason="Three unchanged failures",
        ),
    )
    assert blocked.status == ChatGoalStatus.BLOCKED
    assert blocked.consecutive_stalls == 3
    resumed = await service.write(
        "session", GoalWrite(expected_revision=blocked.revision, action="resume")
    )
    cancelled = await service.write(
        "session", GoalWrite(expected_revision=resumed.revision, action="cancel")
    )
    assert cancelled.status == ChatGoalStatus.CANCELLED
    (await store.delete_chat_session("session"))
    assert (await store.count(ChatGoal)) == 0


async def test_running_goal_is_injected_linked_and_charged_by_provider_turn(tmp_path):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Inspect the workspace safely",
            completion_criteria=["Evidence is retained"],
            plan=["Inspect", "Summarize"],
            token_budget=10_000,
            step_budget=2,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    provider = FakeProvider("provider", local=False)
    chat = ChatService(store, provider_factory=lambda _: provider)
    request = ChatCompletionRequest(
        engagement_id="project",
        session_id="session",
        goal_id=running.id,
        provider_id="provider",
        model="model-a",
        messages=[{"role": "user", "content": "Perform the next bounded step"}],
        include_knowledge=False,
        stream=True,
    )

    prepared = await chat.prepare(request)
    assert "Core-owned goal context" in prepared.model_request.instructions
    assert "Inspect the workspace safely" in prepared.model_request.instructions
    response = await chat.complete(prepared)

    goal = await goals.get("session")
    turns = await store.list_entities(ChatTurn, engagement_id="project")
    assert response.turn_id == turns[0].id
    assert turns[0].goal_id == goal.id
    assert goal.current_step == 1
    assert goal.linked_turn_ids == [turns[0].id]
    assert goal.usage.total_tokens == 7

    paused = await goals.write(
        "session", GoalWrite(expected_revision=goal.revision, action="pause")
    )
    with pytest.raises(ChatConfigurationError, match="must be running"):
        (await chat.prepare(request.model_copy(update={"goal_id": paused.id})))


async def test_goal_turn_after_ten_thousand_links_persists_and_completes(tmp_path):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Finish the next goal turn",
            completion_criteria=["The turn is saved"],
            step_budget=10_001,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    prior_ids = [f"prior-turn-{index}" for index in range(10_000)]
    (
        await store.update(
            ChatGoal,
            running.id,
            {"current_step": len(prior_ids), "linked_turn_ids": prior_ids},
            expected_revision=running.revision,
        )
    )
    chat = ChatService(
        store, provider_factory=lambda _: FakeProvider("provider", local=False)
    )

    prepared = await chat.prepare(_goal_request(running.id, "Finish the next turn"))
    response = await chat.complete(prepared)

    goal = await goals.get("session")
    turn = await store.get(ChatTurn, response.turn_id)
    assert turn.status == ChatTurnStatus.COMPLETE
    assert goal.current_step == 10_001
    assert len(goal.linked_turn_ids) == 10_001
    assert goal.linked_turn_ids[-1] == turn.id


async def test_successful_provider_turn_automatically_continues_running_goal(
    tmp_path, monkeypatch
):
    recorded = chat_module.record_caught_exception
    failures: list[str] = []

    def capture(feature, event_code, *args, **kwargs):
        failures.append(event_code)
        return recorded(feature, event_code, *args, **kwargs)

    monkeypatch.setattr(chat_module, "record_caught_exception", capture)

    async def scenario() -> None:
        store, goals = await setup_goal(tmp_path)
        draft = await goals.create(
            "session",
            GoalCreate(
                objective="Finish two bounded steps",
                completion_criteria=["Both steps are evidenced"],
                step_budget=2,
            ),
        )
        running = await goals.write(
            "session", GoalWrite(expected_revision=draft.revision, action="start")
        )
        session = await store.get(ChatSession, "session")
        (
            await store.update(
                ChatSession,
                session.id,
                {"metadata": {**session.metadata, "reasoning_effort": "high"}},
                expected_revision=session.revision,
            )
        )
        provider = FakeProvider("provider", local=False)
        provider.config.model_allowlist.append("model")
        chat = ChatService(store, provider_factory=lambda _: provider)
        await chat.dispatch_running_goal(
            "session",
            "Begin work on the active conversation goal without another operator message.",
        )

        for _ in range(200):
            turns = await store.list_entities(ChatTurn, engagement_id="project")
            goal = await goals.get("session")
            if (
                len(turns) == 2
                and all(turn.status.value == "complete" for turn in turns)
                and goal.status == ChatGoalStatus.PAUSED
            ):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("the automatic goal continuation did not settle")

        messages = await chat.session_messages("session")
        assert [turn.goal_id for turn in turns] == [running.id, running.id]
        assert goal.current_step == 2
        assert goal.blocked_reason == "Goal step budget is exhausted."
        # Using up the step budget ends the run; it is not a failed continuation.
        assert "chat.goal.auto_continue_failed" not in failures
        goal_requests = [
            request
            for request in provider.requests
            if not request.metadata.get("operation")
        ]
        assert [request.reasoning_effort for request in goal_requests] == [
            "high",
            "high",
        ]
        assert any(
            message.role.value == "user"
            and "without another operator message" in message.content
            for message in messages
        )
        assert any(
            message.role.value == "user"
            and "Is the goal complete?" in message.content
            and "continue making concrete progress" in message.content
            for message in messages
        )
        await chat.shutdown()

    (await scenario())


async def test_provider_goal_completion_saves_final_answer_and_stops_continuation(
    tmp_path, monkeypatch
):
    class CompletingProvider(FakeProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            if request.metadata.get("operation"):
                return await super().complete(request)
            self.requests.append(request)
            if request.tool_choice != ToolChoice.NONE:
                assert GOAL_COMPLETE_TOOL_NAME in {tool.name for tool in request.tools}
                return ModelResponse(
                    provider_id=self.config.id,
                    model="model",
                    tool_calls=[
                        {
                            "id": "complete-1",
                            "name": GOAL_COMPLETE_TOOL_NAME,
                            "arguments": {
                                "completion_summary": "Recon handoff is complete.",
                                "completion_evidence": [
                                    "The requested artifact is saved."
                                ],
                            },
                        }
                    ],
                    finish_reason="tool_calls",
                )
            return ModelResponse(
                provider_id=self.config.id,
                model="model",
                text="Recon handoff is complete; the artifact is saved.",
                finish_reason="stop",
            )

    async def scenario() -> None:
        store, goals = await setup_goal(tmp_path)
        draft = await goals.create(
            "session",
            GoalCreate(
                objective="Complete the recon handoff",
                completion_criteria=["Save the requested artifact"],
            ),
        )
        running = await goals.write(
            "session", GoalWrite(expected_revision=draft.revision, action="start")
        )
        profile = await store.get(ProviderProfile, "provider")
        capabilities = profile.capabilities.model_dump(mode="python")
        capabilities["tool_calling"] = True
        (
            await store.update(
                ProviderProfile,
                profile.id,
                {
                    # The project's Work, report and goal tools no longer fit the
                    # 8,192-token window Core assumes for an unverified model.
                    "provider_type": "vllm",
                    "metadata": {"options": {"context_window": 32_768}},
                    "capabilities": capabilities,
                    "capability_verifications": {
                        "model": {"model": "model", "status": "verified"}
                    },
                },
            )
        )
        provider = CompletingProvider("provider", local=True)
        provider.config.default_model = "model"
        provider.config.model_allowlist = ["model"]
        provider.config.capabilities.tools = True
        provider.config.capabilities.strict_tools = True
        monkeypatch.setattr(chat_module, "provider_from_profile", lambda _: provider)
        workspace = tmp_path / "workspace"
        skill_path = workspace / ".agents" / "skills" / "recon" / "SKILL.md"
        skill_path.parent.mkdir(parents=True)
        skill_path.write_text("Finish the synthetic recon handoff.", encoding="utf-8")
        chat = ChatService(store, workspace_resolver=lambda _: workspace)
        prepared = await chat.prepare_async(
            ChatCompletionRequest(
                provider_id="provider",
                engagement_id="project",
                session_id="session",
                goal_id=running.id,
                skill={"name": "recon", "path": str(skill_path.resolve())},
                messages=[{"role": "user", "content": "Finish the recon handoff"}],
                include_knowledge=False,
                stream=True,
            )
        )
        assert GOAL_COMPLETE_TOOL_NAME in prepared.tool_components.specs
        # Completing the goal must remain possible after this turn has used
        # its ordinary execution-tool budget.
        (
            await store.update(
                ChatTurn,
                prepared.turn.id,
                {"max_tool_calls": 1, "execution_tool_calls": 1},
            )
        )
        events = []
        async for event in _admitted_stream(chat, prepared):
            if (
                event[0] == "tool_completed"
                and event[1]["capability"] == GOAL_COMPLETE_TOOL_NAME
            ):
                assert (await goals.get("session")).status == ChatGoalStatus.RUNNING
            events.append(event)
        assert [name for name, _ in events].count("done") == 1
        assert (await goals.get("session")).status == ChatGoalStatus.COMPLETED
        goal = await goals.get("session")
        assert goal.completion_summary == "Recon handoff is complete."
        assert goal.completion_evidence == [
            {
                "kind": "agent_reported",
                "detail": "The requested artifact is saved.",
                "turn_id": prepared.turn.id,
            }
        ]
        settled_turn = await store.get(ChatTurn, prepared.turn.id)
        assert settled_turn.status == ChatTurnStatus.COMPLETE
        assert settled_turn.execution_tool_calls == 1
        assert any(
            message.content == "Recon handoff is complete; the artifact is saved."
            for message in (await chat.session_messages("session"))
        )
        assert len((await store.list_entities(ChatTurn, engagement_id="project"))) == 1
        await asyncio.sleep(0.05)
        assert len((await store.list_entities(ChatTurn, engagement_id="project"))) == 1
        model_requests = [
            request
            for request in provider.requests
            if not request.metadata.get("operation")
        ]
        assert model_requests[-1].tool_choice == ToolChoice.NONE
        await chat.shutdown()

    (await scenario())


async def test_model_and_effort_picked_mid_turn_drive_the_goal_continuation(tmp_path):
    """A running goal is always mid-response, so a switch has to land next turn."""

    async def scenario() -> None:
        store, goals = await setup_goal(tmp_path)
        draft = await goals.create(
            "session",
            GoalCreate(
                objective="Finish two bounded steps",
                completion_criteria=["Both steps are evidenced"],
                step_budget=2,
            ),
        )
        (
            await goals.write(
                "session", GoalWrite(expected_revision=draft.revision, action="start")
            )
        )

        class OperatorSwitchesMidTurn(FakeProvider):
            switched = False

            async def complete(self, request):
                if not request.metadata.get("operation") and not self.switched:
                    self.switched = True
                    assert (await chat.pending_turn("session")) is not None
                    session = await store.get(ChatSession, "session")
                    (
                        await chat.apply_runtime_switch(
                            "session",
                            ChatRuntimeSwitchRequest(
                                provider_id="provider",
                                model="model-b",
                                expected_session_revision=session.revision,
                            ),
                        )
                    )
                    session = await store.get(ChatSession, "session")
                    (
                        await store.update(
                            ChatSession,
                            session.id,
                            {
                                "metadata": {
                                    **session.metadata,
                                    "reasoning_effort": "low",
                                }
                            },
                            expected_revision=session.revision,
                        )
                    )
                return await super().complete(request)

        provider = OperatorSwitchesMidTurn("provider", local=False)
        provider.config.model_allowlist.extend(["model", "model-b"])
        chat = ChatService(store, provider_factory=lambda _: provider)
        await chat.dispatch_running_goal(
            "session",
            "Begin work on the active conversation goal without another operator message.",
        )

        for _ in range(200):
            turns = await store.list_entities(ChatTurn, engagement_id="project")
            if len(turns) == 2 and all(
                turn.status.value == "complete" for turn in turns
            ):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("the automatic goal continuation did not settle")

        turns.sort(key=lambda turn: turn.created_at)
        # The running turn kept what it started with; the next one switched.
        assert [turn.model for turn in turns] == ["model", "model-b"]
        goal_requests = [
            request
            for request in provider.requests
            if not request.metadata.get("operation")
        ]
        assert [request.model for request in goal_requests] == ["model", "model-b"]
        assert [request.reasoning_effort for request in goal_requests] == [
            None,
            "low",
        ]
        # Settling either turn never wrote the operator's choice back.
        session = await store.get(ChatSession, "session")
        assert session.model == "model-b"
        assert session.metadata["reasoning_effort"] == "low"
        await chat.shutdown()

    (await scenario())


async def test_goal_budget_caps_output_and_nonstream_turn_remains_durable(tmp_path):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Fit the next provider request",
            completion_criteria=["Request stays within budget"],
            token_budget=10_000,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    provider = FakeProvider("provider", local=False)
    chat = ChatService(store, provider_factory=lambda _: provider)
    raw = ModelRequest(
        model="model-a",
        messages=[ModelMessage(role="user", content="Continue")],
        max_output_tokens=2_048,
    )
    estimated_input = estimate_model_request(raw)
    constrained_goal = await store.update(
        ChatGoal,
        running.id,
        {"token_budget": estimated_input + 17},
        expected_revision=running.revision,
    )

    fitted = await chat._fit_goal_request_budget(constrained_goal.id, raw)

    assert fitted.max_output_tokens == 17
    resumed = await store.update(
        ChatGoal,
        constrained_goal.id,
        {"token_budget": 10_000},
        expected_revision=constrained_goal.revision,
    )
    prepared = await chat.prepare(
        ChatCompletionRequest(
            engagement_id="project",
            session_id="session",
            goal_id=resumed.id,
            provider_id="provider",
            model="model-a",
            messages=[{"role": "user", "content": "Complete without streaming"}],
            include_knowledge=False,
            stream=False,
        )
    )
    assert prepared.turn is not None
    response = await chat.complete(prepared)
    assert response.turn_id == prepared.turn.id
    assert (await store.get(ChatTurn, prepared.turn.id)).status.value == "complete"
    assert (await store.get(ChatGoal, resumed.id)).usage.total_tokens == 7


async def test_goal_budget_pause_survives_a_concurrent_subagent_charge(tmp_path):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Fit the next provider request",
            completion_criteria=["Request stays within budget"],
            token_budget=10_000,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    chat = ChatService(
        store, provider_factory=lambda _: FakeProvider("provider", local=False)
    )
    request = ModelRequest(
        model="model-a",
        messages=[ModelMessage(role="user", content="word " * 10_000)],
    )

    results = await asyncio.gather(
        *(
            chat._charge_goal(
                running.id, ChatTokenUsage(input_tokens=1, total_tokens=1)
            )
            for _ in range(4)
        ),
        chat._fit_goal_request_budget(running.id, request),
        *(
            chat._charge_goal(
                running.id, ChatTokenUsage(input_tokens=1, total_tokens=1)
            )
            for _ in range(4)
        ),
        return_exceptions=True,
    )

    assert isinstance(results[4], chat_module.GoalBudgetConfigurationError)
    goal = await store.get(ChatGoal, running.id)
    assert goal.status == ChatGoalStatus.PAUSED
    assert goal.blocked_reason == (
        "Goal token budget cannot fit the next provider request."
    )
    assert goal.usage.total_tokens == 8


async def test_active_time_budget_pauses_before_dispatch_and_excludes_paused_time(
    tmp_path,
):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Finish within active time",
            completion_criteria=["No dispatch after expiry"],
            time_budget_seconds=1800,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    running = await store.update(
        ChatGoal,
        running.id,
        {"active_since": utc_now() - timedelta(seconds=1802)},
        expected_revision=running.revision,
    )
    provider = FakeProvider("provider", local=False)
    chat = ChatService(store, provider_factory=lambda _: provider)

    with pytest.raises(ChatConfigurationError, match="active-time budget"):
        (
            await chat.prepare(
                ChatCompletionRequest(
                    engagement_id="project",
                    session_id="session",
                    goal_id=running.id,
                    provider_id="provider",
                    model="model-a",
                    messages=[{"role": "user", "content": "Continue"}],
                    include_knowledge=False,
                    stream=True,
                )
            )
        )

    exhausted = await goals.get("session")
    assert exhausted.status == ChatGoalStatus.PAUSED
    assert exhausted.elapsed_seconds >= 1802
    assert exhausted.active_since is None
    assert provider.requests == []


async def test_child_budget_is_reserved_once_and_fails_closed(tmp_path):
    _, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Delegate once",
            completion_criteria=["One child at most"],
            child_budget=1,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )

    reserved = await goals.reserve_child(running.id, expected_revision=running.revision)

    assert reserved.children_started == 1
    with pytest.raises(ConflictError, match="child budget is exhausted"):
        (await goals.reserve_child(reserved.id, expected_revision=reserved.revision))


async def test_goal_skills_are_explicitly_replaced_only_at_safe_revision(tmp_path):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(objective="Use reviewed guidance", completion_criteria=["Done"]),
    )
    snapshot = SkillSnapshot(
        name="review",
        path=str(tmp_path / ".agents/skills/review/SKILL.md"),
        source="project",
        root=str(tmp_path / ".agents/skills"),
        sha256="a" * 64,
        instructions="Review carefully.",
    )

    attached = await goals.replace_skills(
        "session", expected_revision=draft.revision, snapshots=[snapshot]
    )
    assert (await goals.skill_snapshots(attached)) == [snapshot]
    # The goal row keeps the summary; the instructions live beside it.
    assert [
        {key: value for key, value in item.items() if key != "part_id"}
        for item in attached.skill_snapshots
    ] == [
        {
            key: value
            for key, value in snapshot.model_dump(mode="json").items()
            if key != "instructions"
        }
    ]
    with pytest.raises(ConflictError, match="reload before retrying"):
        (
            await goals.replace_skills(
                "session", expected_revision=draft.revision, snapshots=[]
            )
        )

    claimed = await store.update(
        ChatGoal,
        attached.id,
        {
            "execution_owner_id": "worker",
            "execution_claim_id": "claim",
            "execution_claimed_at": utc_now(),
        },
        expected_revision=attached.revision,
    )
    with pytest.raises(ConflictError, match="wait for active goal work"):
        (
            await goals.replace_skills(
                "session", expected_revision=claimed.revision, snapshots=[]
            )
        )

    released = await store.update(
        ChatGoal,
        claimed.id,
        {
            "execution_owner_id": None,
            "execution_claim_id": None,
            "execution_claimed_at": None,
        },
        expected_revision=claimed.revision,
    )
    cleared = await goals.replace_skills(
        "session", expected_revision=released.revision, snapshots=[]
    )
    assert cleared.skill_snapshots == []


async def test_paused_wall_time_does_not_consume_active_goal_budget(
    tmp_path, monkeypatch
):
    _, goals = await setup_goal(tmp_path)
    base = datetime(2026, 9, 18, tzinfo=timezone.utc)
    # One clock read per action: start, pause, resume, pause. A pause stamps
    # the parent and any started children with the same instant.
    clock = iter(
        [
            base,
            base + timedelta(seconds=5),
            base + timedelta(seconds=100),
            base + timedelta(seconds=103),
        ]
    )
    monkeypatch.setattr(chat_goals_module, "utc_now", lambda: next(clock))
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Count active time only",
            completion_criteria=["Paused time is excluded"],
            time_budget_seconds=1800,
        ),
    )

    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    paused = await goals.write(
        "session", GoalWrite(expected_revision=running.revision, action="pause")
    )
    resumed = await goals.write(
        "session", GoalWrite(expected_revision=paused.revision, action="resume")
    )
    paused_again = await goals.write(
        "session", GoalWrite(expected_revision=resumed.revision, action="pause")
    )

    assert paused.elapsed_seconds == pytest.approx(5)
    assert paused_again.elapsed_seconds == pytest.approx(8)


async def test_block_reports_wrong_status_and_missing_reason_distinctly(tmp_path):
    store, service = await setup_goal(tmp_path)
    goal = await service.create(
        "session",
        GoalCreate(objective="Investigate", completion_criteria=["Evidence retained"]),
    )
    running = await service.write(
        "session", GoalWrite(expected_revision=goal.revision, action="start")
    )

    # A running goal blocked without a reason is a validation failure (422).
    with pytest.raises(HTTPException) as missing_reason:
        (
            await service.write(
                "session",
                GoalWrite(expected_revision=running.revision, action="block"),
            )
        )
    assert missing_reason.value.status_code == 422
    assert "reason" in missing_reason.value.detail

    paused = await service.write(
        "session", GoalWrite(expected_revision=running.revision, action="pause")
    )

    # A paused goal blocked WITH a reason is a state conflict (409), and the
    # message must name the status, not the reason the caller already supplied.
    with pytest.raises(ConflictError) as wrong_status:
        (
            await service.write(
                "session",
                GoalWrite(
                    expected_revision=paused.revision,
                    action="block",
                    reason="Three unchanged failures",
                ),
            )
        )
    assert "running" in str(wrong_status.value)
    assert "reason" not in str(wrong_status.value)
    assert (await store.get(ChatGoal, goal.id)).status == ChatGoalStatus.PAUSED


def _goal_request(goal_id: str, content: str) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        engagement_id="project",
        session_id="session",
        goal_id=goal_id,
        provider_id="provider",
        model="model-a",
        messages=[{"role": "user", "content": content}],
        include_knowledge=False,
        stream=True,
    )


async def test_goal_turns_continue_past_a_plan_shorter_than_the_step_budget(tmp_path):
    """``current_step`` counts turns under the step budget; the plan is guidance.

    A two-line plan with a step budget of four used to crash the third send
    inside ``_persist_turn_inputs`` (``current goal step exceeds the plan``),
    leaving the goal RUNNING and every later send failing the same way.
    """

    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Inspect the workspace safely",
            completion_criteria=["Evidence is retained"],
            plan=["Inspect", "Summarize"],
            step_budget=4,
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    provider = FakeProvider("provider", local=False)
    chat = ChatService(store, provider_factory=lambda _: provider)

    instructions_seen: set[str] = set()
    for index in range(4):
        prepared = await chat.prepare(_goal_request(running.id, f"Step {index}"))
        assert "Core-owned goal context" in prepared.model_request.instructions
        # Progress changes every turn, so it rides on the turn's message and
        # the instructions stay byte-identical: one cached prefix per goal.
        assert "current_step" not in prepared.model_request.instructions
        progress = str(prepared.model_request.messages[-1].content)
        assert chat_module._GOAL_PROGRESS_HEADING in progress
        assert f'"current_step": {index}' in progress
        assert f'"remaining_steps": {4 - index}' in progress
        instructions_seen.add(prepared.model_request.instructions)
        (await chat.complete(prepared))
        goal = await goals.get("session")
        assert goal.status == ChatGoalStatus.RUNNING
        assert goal.current_step == index + 1

    assert len(instructions_seen) == 1
    assert len((await store.list_entities(ChatTurn, engagement_id="project"))) == 4
    assert (await goals.get("session")).linked_turn_ids == [
        turn.id
        for turn in (await store.list_entities(ChatTurn, engagement_id="project"))
    ]

    # The step budget, not the plan length, is what ends the goal cleanly.
    with pytest.raises(ChatConfigurationError, match="step budget is exhausted"):
        (await chat.prepare(_goal_request(running.id, "One more")))
    exhausted = await goals.get("session")
    assert exhausted.status == ChatGoalStatus.PAUSED
    assert exhausted.blocked_reason == "Goal step budget is exhausted."
    assert exhausted.current_step == 4
    assert len((await store.list_entities(ChatTurn, engagement_id="project"))) == 4

    # A goal with a plan and no step budget is bounded by tokens/time only.
    assert (
        ChatGoal(
            engagement_id="project",
            session_id="session",
            objective="Unbounded",
            completion_criteria=["Done"],
            plan=["Only step"],
            current_step=3,
        ).current_step
        == 3
    )


async def test_charging_a_terminal_goal_records_usage_without_resurrecting_it(tmp_path):
    store, goals = await setup_goal(tmp_path)
    provider = FakeProvider("provider", local=False)
    chat = ChatService(store, provider_factory=lambda _: provider)
    over_budget = ChatTokenUsage(input_tokens=6, output_tokens=6, total_tokens=12)

    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Inspect", completion_criteria=["Evidence"], token_budget=10
        ),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    cancelled = await goals.write(
        "session", GoalWrite(expected_revision=running.revision, action="cancel")
    )

    charged = await chat._charge_goal(cancelled.id, over_budget)

    assert charged.status == ChatGoalStatus.CANCELLED
    assert charged.usage.total_tokens == 12
    assert charged.completed_at == cancelled.completed_at
    assert charged.blocked_reason is None
    assert charged.paused_at is None
    with pytest.raises(ConflictError, match="paused or blocked"):
        (
            await goals.write(
                "session",
                GoalWrite(expected_revision=charged.revision, action="resume"),
            )
        )

    completed = await store.update(
        ChatGoal,
        charged.id,
        {
            "status": ChatGoalStatus.COMPLETED,
            "completion_summary": "Done.",
            "completion_evidence": [{"kind": "note"}],
        },
        expected_revision=charged.revision,
    )
    charged_again = await chat._charge_goal(completed.id, over_budget)
    assert charged_again.status == ChatGoalStatus.COMPLETED
    assert charged_again.usage.total_tokens == 24
    assert charged_again.completion_summary == "Done."

    # A running goal that crosses its budget still pauses with the reason.
    active = await store.update(
        ChatGoal,
        charged_again.id,
        {"status": ChatGoalStatus.RUNNING, "active_since": utc_now()},
        expected_revision=charged_again.revision,
    )
    paused = await chat._charge_goal(active.id, over_budget)
    assert paused.status == ChatGoalStatus.PAUSED
    assert paused.blocked_reason == "Token budget exhausted during provider response."
    assert paused.usage.total_tokens == 36


async def test_goal_usage_keeps_provider_cache_and_billed_cost(tmp_path):
    store, goals = await setup_goal(tmp_path)
    chat = ChatService(store, provider_factory=lambda _: FakeProvider("provider"))
    draft = await goals.create(
        "session", GoalCreate(objective="Inspect", completion_criteria=["Evidence"])
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )

    (
        await chat._charge_goal(
            running.id,
            ChatTokenUsage(
                input_tokens=100,
                output_tokens=10,
                total_tokens=110,
                cached_input_tokens=80,
                cache_creation_input_tokens=5,
                cost_usd=0.02,
            ),
        )
    )
    charged = await chat._charge_goal(
        running.id,
        ChatTokenUsage(
            input_tokens=20,
            output_tokens=2,
            total_tokens=22,
            cached_input_tokens=15,
            cost_usd=0.01,
        ),
    )

    assert charged.usage == ChatTokenUsage(
        input_tokens=120,
        output_tokens=12,
        total_tokens=132,
        cached_input_tokens=95,
        cache_creation_input_tokens=5,
        cost_usd=0.03,
    )
    assert (await goals.read("session")).usage == charged.usage
    unknown = await chat._charge_goal(
        running.id, ChatTokenUsage(input_tokens=1, total_tokens=1)
    )
    assert unknown.usage.cached_input_tokens == 95
    assert unknown.usage.cost_usd is None


async def test_parent_pause_skips_draft_children_and_commits_with_the_parent(tmp_path):
    store, service = await setup_goal(tmp_path)
    parent = await service.create(
        "session",
        GoalCreate(
            objective="Parent work",
            completion_criteria=["Children stay bounded"],
            child_budget=2,
        ),
    )
    (
        await service.write(
            "session", GoalWrite(expected_revision=parent.revision, action="start")
        )
    )
    draft_child = await service.start_child(
        "session", GoalCreate(objective="Draft child", completion_criteria=["x"])
    )
    started_child = await service.start_child(
        "session", GoalCreate(objective="Started child", completion_criteria=["y"])
    )
    started_child = await service.write(
        started_child.session_id,
        GoalWrite(expected_revision=started_child.revision, action="start"),
    )

    paused = await service.write(
        "session",
        GoalWrite(
            expected_revision=(await service.get("session")).revision, action="pause"
        ),
    )

    assert paused.status == ChatGoalStatus.PAUSED
    # The draft child never passed Start, so the parent's pause leaves it alone.
    untouched = await service.get(draft_child.session_id)
    assert untouched.status == ChatGoalStatus.DRAFT
    assert untouched.revision == draft_child.revision
    assert untouched.blocked_reason is None
    with pytest.raises(ConflictError, match="paused or blocked"):
        (
            await service.write(
                draft_child.session_id,
                GoalWrite(expected_revision=untouched.revision, action="resume"),
            )
        )
    stopped = await service.get(started_child.session_id)
    assert stopped.status == ChatGoalStatus.PAUSED
    assert stopped.blocked_reason == "Parent goal paused; child work is paused."
    assert stopped.started_at is not None

    # Resume everything, then make the parent's own update lose a revision race
    # while the pause is in flight: neither the parent nor the child may change.
    resumed = await service.write(
        "session", GoalWrite(expected_revision=paused.revision, action="resume")
    )
    running_child = await service.write(
        stopped.session_id,
        GoalWrite(expected_revision=stopped.revision, action="resume"),
    )
    real_list_children = service.list_children

    async def list_children_while_another_device_writes(
        session_id: str,
    ) -> list[ChatGoal]:
        children = await real_list_children(session_id)
        (
            await store.update(
                ChatGoal,
                resumed.id,
                {"metadata": {"touched_elsewhere": True}},
                expected_revision=resumed.revision,
            )
        )
        return children

    service.list_children = list_children_while_another_device_writes  # type: ignore[method-assign]
    with pytest.raises(ConflictError):
        (
            await service.write(
                "session", GoalWrite(expected_revision=resumed.revision, action="pause")
            )
        )

    assert (await service.get("session")).status == ChatGoalStatus.RUNNING
    child_after = await service.get(running_child.session_id)
    assert child_after.status == ChatGoalStatus.RUNNING
    assert child_after.revision == running_child.revision


async def test_child_budget_is_bounded_by_the_child_list_cap(tmp_path):
    store, service = await setup_goal(tmp_path)
    assert CHAT_GOAL_CHILD_LIMIT == 32
    with pytest.raises(ValidationError, match="less than or equal to 32"):
        GoalCreate(
            objective="Too many",
            completion_criteria=["x"],
            child_budget=CHAT_GOAL_CHILD_LIMIT + 1,
        )
    assert (
        GoalCreate(
            objective="Enough",
            completion_criteria=["x"],
            child_budget=CHAT_GOAL_CHILD_LIMIT,
        ).child_budget
        == CHAT_GOAL_CHILD_LIMIT
    )

    # A goal persisted with a larger budget (or one whose list is already full)
    # is refused before any child session or goal is created.
    full = await store.create(
        ChatGoal(
            engagement_id="project",
            session_id="session",
            objective="Parent",
            completion_criteria=["x"],
            status=ChatGoalStatus.RUNNING,
            started_at=utc_now(),
            active_since=utc_now(),
            child_budget=40,
            children_started=CHAT_GOAL_CHILD_LIMIT,
            child_session_ids=[
                f"child-{index}" for index in range(CHAT_GOAL_CHILD_LIMIT)
            ],
        )
    )
    goals_before = await store.count(ChatGoal)
    sessions_before = await store.count(ChatSession)

    with pytest.raises(ConflictError, match="goal child budget is exhausted"):
        (
            await service.start_child(
                "session", GoalCreate(objective="Child 33", completion_criteria=["x"])
            )
        )

    assert (await store.count(ChatGoal)) == goals_before
    assert (await store.count(ChatSession)) == sessions_before
    parent = await service.get("session")
    assert parent.revision == full.revision
    assert parent.children_started == CHAT_GOAL_CHILD_LIMIT


pytestmark = pytest.mark.anyio


async def _paused_with_spent_budget(store, goals, kind: str) -> ChatGoal:
    budget, spent = {
        "step": (
            {"step_budget": 2},
            {"current_step": 2, "blocked_reason": "Goal step budget is exhausted."},
        ),
        "token": (
            {"token_budget": 100},
            {
                "usage": ChatTokenUsage(input_tokens=100, total_tokens=100),
                "blocked_reason": "Goal token budget is exhausted.",
            },
        ),
        "time": (
            {"time_budget_seconds": 1800},
            {
                "elapsed_seconds": 1800.0,
                "blocked_reason": "Goal active-time budget is exhausted.",
            },
        ),
    }[kind]
    draft = await goals.create(
        "session",
        GoalCreate(objective="Inspect", completion_criteria=["Done"], **budget),
    )
    running = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    paused = await goals.write(
        "session", GoalWrite(expected_revision=running.revision, action="pause")
    )
    return await store.update(
        ChatGoal, paused.id, spent, expected_revision=paused.revision
    )


@pytest.mark.parametrize("kind", ["step", "token", "time"])
async def test_resume_refuses_every_spent_budget_before_the_goal_changes(
    tmp_path, kind, monkeypatch
):
    store, goals = await setup_goal(tmp_path)
    goal = await _paused_with_spent_budget(store, goals, kind)
    provider = FakeProvider("provider", local=False)
    chat = ChatService(store, provider_factory=lambda _: provider)
    diagnostics: list[str] = []
    original = chat_module.record_caught_exception

    def spy(area, code, *args, **kwargs):
        diagnostics.append(code)
        return original(area, code, *args, **kwargs)

    monkeypatch.setattr(chat_module, "record_caught_exception", spy)
    app = FastAPI()

    @app.exception_handler(ConflictError)
    async def conflict(_request, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    app.include_router(goals_router(store, goal_dispatcher=chat.dispatch_running_goal))
    async with TestClient(app) as client:
        response = await client.post(
            "/chat/sessions/session/goal/actions",
            json={"expected_revision": goal.revision, "action": "resume"},
        )

    # Step, token and time budgets answer alike: 409, the goal is untouched,
    # nothing is dispatched and no failure diagnostic is recorded.
    assert response.status_code == 409
    assert response.json()["detail"] == f"goal {kind} budget is exhausted"
    after = await goals.get("session")
    assert after.status == ChatGoalStatus.PAUSED
    assert after.revision == goal.revision
    assert after.blocked_reason == goal.blocked_reason
    assert diagnostics == []
    assert await store.list_entities(ChatTurn, engagement_id="project") == []

    # Restart recovery may finish a turn already counted against the last
    # step or tokens; a spent time budget settles that turn instead.
    if kind == "time":
        with pytest.raises(ConflictError, match="goal time budget is exhausted"):
            await goals.write(
                "session",
                GoalWrite(expected_revision=goal.revision, action="resume"),
                allow_pending_recovery=True,
            )
    else:
        recovered = await goals.write(
            "session",
            GoalWrite(expected_revision=goal.revision, action="resume"),
            allow_pending_recovery=True,
        )
        assert recovered.status == ChatGoalStatus.RUNNING


async def test_dispatch_of_a_goal_whose_budget_is_spent_is_not_a_failure(
    tmp_path, monkeypatch
):
    store, goals = await setup_goal(tmp_path)
    paused = await _paused_with_spent_budget(store, goals, "step")
    # A budget spent between the resume write and dispatch (a racing turn).
    running = await store.update(
        ChatGoal,
        paused.id,
        {
            "status": ChatGoalStatus.RUNNING,
            "paused_at": None,
            "active_since": utc_now(),
        },
        expected_revision=paused.revision,
    )
    provider = FakeProvider("provider", local=False)
    chat = ChatService(store, provider_factory=lambda _: provider)
    diagnostics: list[str] = []
    original = chat_module.record_caught_exception

    def spy(area, code, *args, **kwargs):
        diagnostics.append(code)
        return original(area, code, *args, **kwargs)

    monkeypatch.setattr(chat_module, "record_caught_exception", spy)
    assert await chat.dispatch_running_goal("session", "Continue") is None
    after = await goals.get("session")
    assert after.status == ChatGoalStatus.PAUSED
    assert after.revision == running.revision + 1
    assert after.blocked_reason == "Goal step budget is exhausted."
    assert diagnostics == []


@pytest.mark.parametrize("kind", ["step", "token"])
async def test_restart_recovery_finishes_the_turn_on_a_goals_last_budget(
    tmp_path, kind
):
    from tests.v3.test_chat import WaitingRecoveryProvider, _profile

    store = NebulaStore(tmp_path / "final-step.db")
    engagement = await store.create(Engagement(name="Final step"))
    profile = await store.create(_profile(local=True))
    session = await store.create(
        ChatSession(
            engagement_id=engagement.id,
            title="Final step",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    spent = {
        "step": {"step_budget": 1, "current_step": 1},
        "token": {
            "token_budget": 100,
            "usage": ChatTokenUsage(input_tokens=100, total_tokens=100),
        },
    }[kind]
    goal = await store.create(
        ChatGoal(
            engagement_id=engagement.id,
            session_id=session.id,
            objective="Continue safely",
            completion_criteria=["Evidence reviewed"],
            status=ChatGoalStatus.RUNNING,
            **spent,
        )
    )
    turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            goal_id=goal.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.INTERRUPTED,
            error="Core stopped.",
            request_snapshot={
                "model_request": ModelRequest(
                    model="model-a",
                    messages=[{"role": "user", "content": "Continue."}],
                ).model_dump(mode="json"),
                "context_usage": {},
                "recovery": {"required": True, "cause": "core_shutdown"},
            },
        )
    )
    provider = WaitingRecoveryProvider(profile.id, local=True)
    service = ChatService(store, provider_factory=lambda _: provider)
    await service.startup()
    try:
        # The turn that was running on the last step or tokens is resumed,
        # not refused into a recovery loop.
        assert await service.resume_turns_stopped_by_core() == [turn.id]
        assert (await store.get(ChatGoal, goal.id)).status == ChatGoalStatus.RUNNING
    finally:
        await service.shutdown()


@pytest.mark.parametrize("resume", [False, True], ids=["pause", "pause-resume"])
async def test_pausing_a_goal_keeps_its_running_turns_claim(tmp_path, resume):
    """Pause stops the goal continuing; it does not fail the turn in flight.

    Clearing the goal's claim made the running turn's next ownership check
    discard its output, fail the turn and leave a quick resume paused.
    """

    from types import SimpleNamespace

    store, goals = await setup_goal(tmp_path)
    chat = ChatService(store, worker_id="worker")
    draft = await goals.create(
        "session", GoalCreate(objective="Finish", completion_criteria=["Done"])
    )
    running = await goals.write(
        "session", GoalWrite(action="start", expected_revision=draft.revision)
    )
    claimed_at = utc_now()
    turn = await store.create(
        ChatTurn(
            engagement_id="project",
            session_id="session",
            goal_id=running.id,
            provider_profile_id="provider",
            model="model",
            status=ChatTurnStatus.ROUTING,
            execution_owner_id="worker",
            execution_claim_id="claim",
            execution_claimed_at=claimed_at,
        )
    )
    running = await store.update(
        ChatGoal,
        running.id,
        {
            "execution_owner_id": "worker",
            "execution_claim_id": "claim",
            "execution_claimed_at": claimed_at,
        },
        expected_revision=running.revision,
    )

    paused = await goals.write(
        "session", GoalWrite(action="pause", expected_revision=running.revision)
    )
    assert paused.status == ChatGoalStatus.PAUSED
    assert (paused.execution_owner_id, paused.execution_claim_id) == (
        "worker",
        "claim",
    )
    if resume:
        resumed = await goals.write(
            "session", GoalWrite(action="resume", expected_revision=paused.revision)
        )
        assert resumed.status == ChatGoalStatus.RUNNING

    prepared = SimpleNamespace(turn=turn, execution_claim_id="claim")
    owned = await chat._assert_execution_owner(prepared)
    assert owned.status == ChatTurnStatus.ROUTING

    # The turn's own release still frees the goal for its next step.
    await chat._release_execution(prepared)
    released = await goals.get("session")
    assert released.execution_claim_id is None
    assert released.status == (
        ChatGoalStatus.RUNNING if resume else ChatGoalStatus.PAUSED
    )


async def test_pausing_a_goal_releases_a_claim_no_live_turn_holds(tmp_path):
    """A turn that ended and pauses its own goal leaves no claim behind."""

    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session", GoalCreate(objective="Finish", completion_criteria=["Done"])
    )
    running = await goals.write(
        "session", GoalWrite(action="start", expected_revision=draft.revision)
    )
    claimed_at = utc_now()
    (
        await store.create(
            ChatTurn(
                engagement_id="project",
                session_id="session",
                goal_id=running.id,
                provider_profile_id="provider",
                model="model",
                status=ChatTurnStatus.FAILED,
                execution_owner_id="worker",
                execution_claim_id="claim",
                execution_claimed_at=claimed_at,
            )
        )
    )
    running = await store.update(
        ChatGoal,
        running.id,
        {
            "execution_owner_id": "worker",
            "execution_claim_id": "claim",
            "execution_claimed_at": claimed_at,
        },
        expected_revision=running.revision,
    )

    paused = await goals.write(
        "session", GoalWrite(action="pause", expected_revision=running.revision)
    )
    assert paused.status == ChatGoalStatus.PAUSED
    assert (paused.execution_owner_id, paused.execution_claim_id) == (None, None)


async def test_goal_dispatch_failure_pauses_with_its_cause_and_a_logged_error(
    tmp_path, monkeypatch
):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session",
        GoalCreate(objective="Audit the parser", completion_criteria=["Done"]),
    )
    await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    chat = ChatService(
        store, provider_factory=lambda _: FakeProvider("provider", local=False)
    )
    refusal = (
        "retained tool definitions and mandatory instructions exceed the selected "
        "model context capacity; choose a model with a larger context or disable tools"
    )

    async def refuse(_request):
        raise ChatConfigurationError(refusal)

    monkeypatch.setattr(chat, "prepare_async", refuse)
    recorded: list[tuple[str, dict]] = []
    original = chat_module.record_caught_exception

    def spy(area, code, *args, **kwargs):
        recorded.append((code, kwargs))
        return original(area, code, *args, **kwargs)

    monkeypatch.setattr(chat_module, "record_caught_exception", spy)

    assert await chat.dispatch_running_goal("session", "Begin") is None

    goal = await goals.get("session")
    assert goal.status == ChatGoalStatus.PAUSED
    assert goal.blocked_reason is not None
    assert goal.blocked_reason.startswith("Goal work could not start: ")
    assert refusal in goal.blocked_reason
    assert goal.blocked_reason.endswith("resume the goal to retry.")
    assert [code for code, _ in recorded] == ["chat.goal.dispatch_failed"]
    # The goal stopped, so the refusal is an operation failure the default
    # diagnostics level keeps, not a dropped warning.
    assert recorded[0][1]["operation_failed"] is True
    assert recorded[0][1]["stage"] == "goal-dispatch"


def test_goal_start_failure_reason_names_the_cause_without_host_detail():
    from nebula.v3.chat import _goal_start_failure_reason

    class ForeignError(RuntimeError):
        pass

    foreign = _goal_start_failure_reason(
        "Goal work could not start",
        ForeignError("/home/operator/secret path leaked"),
        "err_" + "b" * 32,
    )
    assert foreign == (
        "Goal work could not start: an unexpected ForeignError. "
        f"Error ID err_{'b' * 32}. Resolve it, then resume the goal to retry."
    )
    own = _goal_start_failure_reason(
        "Goal work could not start",
        ChatConfigurationError("cannot read /home/operator/AGENTS.md\n" + "x" * 900),
        None,
    )
    assert "/home/operator" not in own
    assert "\n" not in own
    assert len(own) < 520
    assert own.startswith("Goal work could not start: cannot read <path>")


async def _stopped_children(service, store) -> dict[str, ChatGoal]:
    """A running parent whose children stopped for reasons of their own."""

    parent = await service.create(
        "session",
        GoalCreate(objective="Parent", completion_criteria=["x"], child_budget=3),
    )
    await service.write(
        "session", GoalWrite(expected_revision=parent.revision, action="start")
    )
    children: dict[str, ChatGoal] = {}
    for kind in ("blocked", "review", "paused"):
        child = await service.start_child(
            "session",
            GoalCreate(
                objective=kind,
                completion_criteria=["y"],
                completion_requires_review=kind == "review",
            ),
        )
        child = await service.write(
            child.session_id,
            GoalWrite(expected_revision=child.revision, action="start"),
        )
        if kind == "review":
            child = await store.update(
                ChatGoal,
                child.id,
                agent_completion_changes(
                    child,
                    GoalCompletionProposal(
                        completion_summary="All done",
                        completion_evidence=["report.md"],
                    ),
                    turn_id="turn-1",
                    now=utc_now(),
                ),
                expected_revision=child.revision,
            )
        else:
            child = await service.write(
                child.session_id,
                GoalWrite(
                    expected_revision=child.revision,
                    action="block" if kind == "blocked" else "pause",
                    reason=f"{kind}: which host?",
                ),
            )
        children[kind] = child
    return children


async def test_parent_pause_keeps_the_state_of_children_that_already_stopped(tmp_path):
    store, service = await setup_goal(tmp_path)
    children = await _stopped_children(service, store)

    await service.write_latest("session", "pause")

    for child in children.values():
        assert await service.get(child.session_id) == child
    review = children["review"]
    approved = await service.write(
        review.session_id,
        GoalWrite(expected_revision=review.revision, action="complete"),
    )
    assert approved.status == ChatGoalStatus.COMPLETED


async def test_recovery_pause_marks_stopped_children_and_cancel_still_ends_them(
    tmp_path,
):
    store, service = await setup_goal(tmp_path)
    children = await _stopped_children(service, store)
    parent = await service.get("session")

    # Restart recovery must not resume them behind the operator's pause.
    await service.write(
        "session",
        GoalWrite(expected_revision=parent.revision, action="pause"),
        retain_execution_claim=True,
    )
    for child in children.values():
        marked = await service.get(child.session_id)
        assert (marked.status, marked.blocked_reason) == (
            child.status,
            child.blocked_reason,
        )
        assert OPERATOR_RECOVERY_PAUSE in marked.metadata

    await service.write_latest("session", "cancel")
    for child in children.values():
        assert (await service.get(child.session_id)).status == ChatGoalStatus.CANCELLED
