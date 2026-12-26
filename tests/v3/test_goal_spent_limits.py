"""An operator's message, a stop and a retry around a goal's limits."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio

import pytest

from nebula.v3.chat import ChatCompletionRequest, ChatService
from nebula.v3.chat_goals import ChatGoalService, GoalUpdate, GoalWrite
from nebula.v3.chat_queue import ChatQueueService, QueueWrite
from nebula.v3.domain import (
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatSubagent,
    ChatSubagentStatus,
    ChatTokenUsage,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    HarnessProfile,
    HarnessTurn,
    HarnessTurnStatus,
    utc_now,
)
from nebula.v3.harness_idle_goals import reconcile_idle_harness_goals
from nebula.v3.harnesses import HarnessEvent, HarnessStateError
from nebula.v3.storage import ConflictError, NebulaStore
from tests.v3.test_chat import FakeProvider
from tests.v3.test_chat_schedules import _running_goal, _scheduled_session
from tests.v3.test_harness_chat_goals import _new_goal, _wait_for_goal
from tests.v3.test_harnesses import FakeConnection, _runtime

pytestmark = pytest.mark.anyio


async def _harness_goal(tmp_path, connection=FakeConnection, **limits):
    store, _project, profile, _mcp, adapter, runtime = await _runtime(tmp_path)
    await store.update(
        HarnessProfile,
        profile.id,
        {
            "capabilities": profile.capabilities.model_copy(
                update={"detailed_usage": True}
            )
        },
        expected_revision=profile.revision,
    )

    async def open_connection(request):
        opened = connection(request)
        adapter.connections.append(opened)
        return opened

    adapter.open = open_connection
    goals = ChatGoalService(store, runtime)
    created = await _new_goal(goals, **limits)
    await goals.write(
        created.session.id,
        GoalWrite(expected_revision=created.goal.revision, action="start"),
    )
    return store, runtime, goals, created.session, adapter


async def _settled(store, runtime, session_id):
    for _ in range(500):
        turns = await store.list_session_entities(ChatTurn, session_id)
        if turns and not runtime._chat_turn_tasks:
            return turns
        await asyncio.sleep(0.01)
    pytest.fail("the harness turn did not settle")


async def _working_subagent(store, runtime, session, turn):
    vendor = await runtime.create_session(
        engagement_id="eng-a",
        profile_id="harness-a",
        model="test-model",
        mcp_server_ids=[],
    )
    child = await store.create(
        ChatSession(
            engagement_id="eng-a",
            title="Child",
            backend=ChatBackend.HARNESS,
            harness_profile_id="harness-a",
            harness_session_id=vendor.id,
            model="test-model",
            parent_session_id=session.id,
        )
    )
    return await store.create(
        ChatSubagent(
            engagement_id="eng-a",
            parent_session_id=session.id,
            parent_turn_id=turn.id,
            parent_backend=ChatBackend.HARNESS,
            child_session_id=child.id,
            name="Worker",
            task="Inspect",
            status=ChatSubagentStatus.RUNNING,
        )
    )


@pytest.mark.parametrize("route", ["queue", "direct"])
async def test_harness_message_at_a_spent_limit_runs_without_the_goal(tmp_path, route):
    store, runtime, goals, session, _adapter = await _harness_goal(
        tmp_path, step_budget=1
    )
    goal = await goals.get(session.id)
    turn = await store.create(
        ChatTurn(
            engagement_id="eng-a",
            session_id=session.id,
            goal_id=goal.id,
            backend=ChatBackend.HARNESS,
            model="test-model",
            status=ChatTurnStatus.COMPLETE,
        )
    )
    goal = await store.update(
        ChatGoal, goal.id, {"current_step": 1}, expected_revision=goal.revision
    )
    child = await _working_subagent(store, runtime, session, turn)
    if route == "queue":
        queue = ChatQueueService(store, None, runtime)
        saved = await queue.write(
            session.id,
            QueueWrite(
                action="enqueue",
                expected_revision=0,
                idempotency_key="question",
                request=ChatCompletionRequest(
                    backend="harness",
                    harness_profile_id="harness-a",
                    engagement_id="eng-a",
                    session_id=session.id,
                    model="test-model",
                    messages=[{"role": "user", "content": "How is it going?"}],
                    include_knowledge=False,
                ),
            ),
        )
        await queue.step(saved)
        assert (await queue.get(session.id)).items[0]["status"] == "sending"
    else:
        _, _, sent = await runtime.prepare_chat(
            engagement_id="eng-a",
            profile_id="harness-a",
            model="test-model",
            prompt="How is it going?",
            chat_session_id=session.id,
            goal_id=goal.id,
            operator_message=True,
            harness_session_id=None,
            mcp_server_ids=None,
        )
        await runtime.start_chat_turn(sent.id)

    turns = await _settled(store, runtime, session.id)
    message = next(item for item in turns if item.id != turn.id)
    assert message.status == ChatTurnStatus.COMPLETE and message.goal_id is None
    current = await goals.get(session.id)
    assert current.status == ChatGoalStatus.RUNNING
    assert (current.current_step, current.usage) == (1, goal.usage)

    if route == "queue":
        await queue.step(await queue.get(session.id))
        assert (await queue.get(session.id)).items[0]["status"] == "complete"

    # Nothing of the goal runs once its subagent is done: it pauses.
    await runtime.reconcile_idle_running_goals()
    await runtime.reconcile_idle_running_goals()
    assert (await goals.get(session.id)).status == ChatGoalStatus.RUNNING
    await store.update(
        ChatSubagent,
        child.id,
        {"status": ChatSubagentStatus.STOPPED, "finished_at": utc_now()},
        expected_revision=child.revision,
    )
    await runtime.reconcile_idle_running_goals()
    await runtime.reconcile_idle_running_goals()
    current = await goals.get(session.id)
    assert current.status == ChatGoalStatus.PAUSED
    assert current.blocked_reason == "Goal step budget is exhausted."
    await runtime.shutdown()


async def test_failed_message_at_a_spent_limit_keeps_the_limit_as_the_reason(tmp_path):
    class Failing(FakeConnection):
        async def run_turn(self, prompt, *, model, images=None):
            raise RuntimeError("vendor failed")
            yield

    store, runtime, goals, session, _adapter = await _harness_goal(
        tmp_path, Failing, step_budget=1
    )
    goal = await goals.get(session.id)
    await store.update(
        ChatGoal, goal.id, {"current_step": 1}, expected_revision=goal.revision
    )
    _, _, sent = await runtime.prepare_chat(
        engagement_id="eng-a",
        profile_id="harness-a",
        model="test-model",
        prompt="Question",
        chat_session_id=session.id,
        harness_session_id=None,
        mcp_server_ids=None,
    )
    await runtime.start_chat_turn(sent.id)
    await _settled(store, runtime, session.id)
    await runtime.reconcile_idle_running_goals()
    await runtime.reconcile_idle_running_goals()
    current = await goals.get(session.id)
    assert current.blocked_reason == "Goal step budget is exhausted."
    await runtime.shutdown()


@pytest.mark.parametrize("limit", ["steps", "tokens", "too-few-tokens"])
async def test_provider_message_at_a_spent_limit_runs_without_the_goal(tmp_path, limit):
    store = NebulaStore(tmp_path / "goal.db")
    await store.create(Engagement(id="project", name="Project"))
    await _scheduled_session(store)
    goal = await _running_goal(store)
    goal = await store.update(
        ChatGoal,
        goal.id,
        {
            "steps": {"step_budget": 1, "current_step": 1},
            "tokens": {"token_budget": 9, "usage": ChatTokenUsage(total_tokens=9)},
            "too-few-tokens": {
                "token_budget": 10,
                "usage": ChatTokenUsage(total_tokens=9),
            },
        }[limit],
        expected_revision=goal.revision,
    )
    provider = FakeProvider("provider", local=True)
    chat = ChatService(store, provider_factory=lambda _: provider)
    stopped = []

    async def stop(*args):
        stopped.append(args)

    chat.subagents.stop_goal_subagents_soon = stop
    request = ChatCompletionRequest(
        provider_id="provider",
        engagement_id="project",
        session_id="session",
        goal_id=goal.id,
        model="model-a",
        messages=[{"role": "user", "content": "How is it going?"}],
        include_knowledge=False,
        stream=True,
    )
    queue = ChatQueueService(store, chat, None)
    await queue.step(
        await queue.write(
            "session",
            QueueWrite(
                action="enqueue",
                expected_revision=0,
                idempotency_key="question",
                request=request,
            ),
        )
    )
    tasks = [
        runtime.task
        for runtime in chat._active_provider_turns.values()
        if runtime.task is not None
    ]
    await asyncio.gather(*tasks)

    (turn,) = await store.list_session_entities(ChatTurn, "session")
    assert turn.status == ChatTurnStatus.COMPLETE and turn.goal_id is None
    current = await store.get(ChatGoal, goal.id)
    assert current.status == ChatGoalStatus.RUNNING and current.usage == goal.usage
    assert not stopped

    for _ in range(2):
        await chat.reconcile_idle_running_goals()
    current = await store.get(ChatGoal, goal.id)
    assert current.status == ChatGoalStatus.PAUSED
    assert "budget" in current.blocked_reason


class _Hanging(FakeConnection):
    """Accepts the prompt and is stopped before its first model call ends."""

    async def run_turn(self, prompt, *, model, images=None):
        self.prompts.append(prompt)
        yield HarnessEvent(type="started", external_session_id="vendor")
        await asyncio.sleep(60)


async def test_stop_before_the_first_model_call_keeps_the_token_limit(tmp_path):
    store, runtime, goals, session, adapter = await _harness_goal(
        tmp_path, _Hanging, step_budget=None, token_budget=100_000
    )
    assert await runtime.dispatch_running_goal(session.id, "Begin")
    for _ in range(500):
        if adapter.connections and adapter.connections[0].prompts:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    (turn,) = await store.list_entities(HarnessTurn, engagement_id="eng-a")
    await runtime.cancel_turn(turn.id, reason="Stopped by the operator")
    await _wait_for_goal(goals, session.id, ChatGoalStatus.PAUSED)
    await _settled(store, runtime, session.id)

    goal = await goals.get(session.id)
    assert 0 < goal.usage.total_tokens < 100_000
    assert goal.metadata["usage_estimated"] is True
    assert "usage_unknown" not in goal.metadata
    # The turn itself keeps only what the vendor reported.
    assert (await store.get(ChatTurn, turn.chat_turn_id)).usage.total_tokens == 0
    resumed = await goals.write(
        session.id, GoalWrite(expected_revision=goal.revision, action="resume")
    )
    assert resumed.status == ChatGoalStatus.RUNNING
    await runtime.shutdown()


@pytest.mark.parametrize("answered", [False, True])
@pytest.mark.parametrize("change", ["resume", "limit"])
async def test_a_goal_an_older_stop_left_without_a_usable_limit(
    tmp_path, answered, change
):
    store, runtime, goals, session, _adapter = await _harness_goal(
        tmp_path, step_budget=None, token_budget=100
    )
    goal = await goals.get(session.id)
    await store.create(
        ChatTurn(
            engagement_id="eng-a",
            session_id=session.id,
            goal_id=goal.id,
            backend=ChatBackend.HARNESS,
            model="test-model",
            # Only a completed answer without usage says the harness reports none.
            status=ChatTurnStatus.COMPLETE if answered else ChatTurnStatus.CANCELLED,
        )
    )
    goal = await store.update(
        ChatGoal,
        goal.id,
        {
            "status": ChatGoalStatus.PAUSED,
            "active_since": None,
            "metadata": {**goal.metadata, "usage_unknown": True},
        },
        expected_revision=goal.revision,
    )

    async def apply():
        if change == "resume":
            return await goals.write(
                session.id, GoalWrite(expected_revision=goal.revision, action="resume")
            )
        return await goals.update(
            session.id,
            GoalUpdate(
                expected_revision=goal.revision,
                objective=goal.objective,
                completion_criteria=goal.completion_criteria,
                token_budget=500,
            ),
        )

    if answered:
        with pytest.raises(ConflictError, match="usage was unavailable"):
            await apply()
    else:
        changed = await apply()
        assert "usage_unknown" not in changed.metadata
        assert changed.metadata["usage_estimated"] is True
    await runtime.shutdown()


class _FailsOnce(FakeConnection):
    failures = 1

    async def run_turn(self, prompt, *, model, images=None):
        if type(self).failures:
            type(self).failures -= 1
            raise RuntimeError("vendor failed")
        async for event in super().run_turn(prompt, model=model, images=images):
            yield event


async def _failed_goal_turn(tmp_path, **limits):
    _FailsOnce.failures = 1
    store, runtime, goals, session, adapter = await _harness_goal(
        tmp_path, _FailsOnce, **limits
    )
    assert await runtime.dispatch_running_goal(session.id, "Begin")
    await _wait_for_goal(goals, session.id, ChatGoalStatus.PAUSED)
    await _settled(store, runtime, session.id)
    (turn,) = await store.list_entities(HarnessTurn, engagement_id="eng-a")
    assert turn.status in {HarnessTurnStatus.FAILED, HarnessTurnStatus.INTERRUPTED}
    return store, runtime, goals, session, turn


async def test_retrying_a_failed_goal_turn_resumes_its_goal(tmp_path):
    store, runtime, goals, session, turn = await _failed_goal_turn(
        tmp_path, step_budget=2
    )
    replacement = await runtime.retry_turn(turn.id)
    await _wait_for_goal(goals, session.id, ChatGoalStatus.PAUSED)
    turns = await _settled(store, runtime, session.id)
    goal = await goals.get(session.id)
    assert replacement.metadata["retry_of_turn_id"] == turn.id
    assert [item.goal_id for item in turns] == [goal.id, goal.id]
    assert goal.current_step == 2
    assert goal.blocked_reason == "Goal step budget is exhausted."
    await runtime.shutdown()


async def test_a_goal_retry_that_cannot_run_leaves_the_goal_paused(
    tmp_path, monkeypatch
):
    store, runtime, goals, session, turn = await _failed_goal_turn(
        tmp_path, step_budget=2
    )
    before = await goals.get(session.id)

    async def refuse(**_kwargs):
        raise HarnessStateError("no capacity")

    monkeypatch.setattr(runtime, "prepare_chat", refuse)
    with pytest.raises(HarnessStateError, match="no capacity"):
        await runtime.retry_turn(turn.id)
    after = await goals.get(session.id)
    assert after.status == ChatGoalStatus.PAUSED
    assert after.blocked_reason == before.blocked_reason
    await runtime.shutdown()


@pytest.mark.parametrize("case", ["spent", "blocked", "cancelled"])
async def test_retrying_a_goal_turn_respects_what_happened_to_the_goal(tmp_path, case):
    store, runtime, goals, session, turn = await _failed_goal_turn(
        tmp_path, step_budget=1 if case == "spent" else 2
    )
    goal = await goals.get(session.id)
    if case != "spent":
        await store.update(
            ChatGoal,
            goal.id,
            {
                "status": case,
                "completed_at": utc_now() if case == "cancelled" else None,
            },
            expected_revision=goal.revision,
        )
    if case == "cancelled":
        await runtime.retry_turn(turn.id)
        turns = await _settled(store, runtime, session.id)
        assert {item.goal_id for item in turns} == {goal.id, None}
    else:
        with pytest.raises(
            (ConflictError, HarnessStateError),
            match="step budget is exhausted" if case == "spent" else "resume the goal",
        ):
            await runtime.retry_turn(turn.id)
        assert len(await store.list_session_entities(ChatTurn, session.id)) == 1
    await runtime.shutdown()


@pytest.mark.parametrize("removed", ["hook", "skill"])
async def test_retry_leaves_out_a_removed_hook_or_skill(tmp_path, removed):
    _FailsOnce.failures = 1
    store, runtime, _goals, session, _adapter = await _harness_goal(
        tmp_path, _FailsOnce
    )
    await _goals.write_latest(session.id, "pause")
    _, chat_turn, turn = await runtime.prepare_chat(
        engagement_id="eng-a",
        profile_id="harness-a",
        model="test-model",
        prompt="Check it",
        chat_session_id=session.id,
        harness_session_id=None,
        mcp_server_ids=None,
    )
    await runtime.start_chat_turn(turn.id)
    await _settled(store, runtime, session.id)
    chat_turn = await store.get(ChatTurn, chat_turn.id)
    await store.update(
        ChatTurn,
        chat_turn.id,
        {
            "request_snapshot": {
                **chat_turn.request_snapshot,
                f"{removed}_snapshots": [
                    {"id": "gone", "name": "Lint", "path": "/gone/SKILL.md"}
                ],
            }
        },
        expected_revision=chat_turn.revision,
    )

    replacement = await runtime.retry_turn(turn.id)
    await _settled(store, runtime, session.id)

    assert (
        await store.get(HarnessTurn, replacement.id)
    ).status == HarnessTurnStatus.COMPLETE
    events = await store.replay_operation_events(replacement.id, limit=100)
    assert any("'Lint'" in str(event.payload.get("summary")) for event in events)
    await runtime.shutdown()


async def test_retry_does_not_lift_a_pause_the_operator_made(tmp_path):
    store, runtime, goals, session, turn = await _failed_goal_turn(
        tmp_path, step_budget=3
    )
    goal = await goals.write(
        session.id,
        GoalWrite(
            expected_revision=(await goals.get(session.id)).revision, action="resume"
        ),
    )
    await goals.write(
        session.id,
        GoalWrite(
            expected_revision=goal.revision, action="pause", reason="Do not continue"
        ),
    )

    with pytest.raises(HarnessStateError, match="resume the goal"):
        await runtime.retry_turn(turn.id)

    after = await goals.get(session.id)
    assert (after.status, after.blocked_reason) == (
        ChatGoalStatus.PAUSED,
        "Do not continue",
    )
    await runtime.shutdown()


async def test_the_idle_goal_pass_leaves_a_goal_whose_retry_is_starting(
    tmp_path, monkeypatch
):
    store, runtime, goals, session, turn = await _failed_goal_turn(
        tmp_path, step_budget=2
    )
    prepare = runtime.prepare_chat

    async def slow(**arguments):
        for _ in range(3):
            assert await reconcile_idle_harness_goals(runtime) == []
        return await prepare(**arguments)

    monkeypatch.setattr(runtime, "prepare_chat", slow)
    replacement = await runtime.retry_turn(turn.id)
    turns = await _settled(store, runtime, session.id)

    assert len(turns) == 2
    assert replacement.metadata["retry_of_turn_id"] == turn.id
    await runtime.shutdown()
