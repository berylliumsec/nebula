"""A restart, hold or cancel leaves each goal as its last decision wanted it.

The operator's pause outlives a Core stop, a hold's pause ends with the hold,
a cancel stops parked work too, and nothing waits on a Core that is gone.
"""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from types import SimpleNamespace

import pytest

from nebula.v3.chat import ChatCompletionRequest, ChatService, core_resumes_turn
from nebula.v3.chat_goals import ChatGoalService, GoalWrite, saved_goal_dispatch
from nebula.v3.chat_queue import (
    RECOVERY_WAIT_DETAIL,
    ChatQueueService,
    QueueWrite,
)
from nebula.v3.credentials import CredentialStore
from nebula.v3.database import ProviderTurnQueueRow
from nebula.v3.domain import (
    Approval,
    ApprovalStatus,
    ChatGoal,
    ChatGoalStatus,
    ChatQueue,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    CommandExecution,
    CommandExecutionStatus,
    Engagement,
    HarnessTurn,
    HarnessTurnStatus,
    ProviderProfile,
    utc_now,
)
from nebula.v3.harnesses import HarnessRuntimeService
from nebula.v3.project_hold_gate import HOLD_MARKER
from nebula.v3.project_holds import (
    ChatHoldPlace,
    ChatHoldRelease,
    HoldPlace,
    HoldRelease,
    ProjectHoldService,
)
from nebula.v3.recovery_markers import (
    CALLBACK_STALL_CAUSE,
    OPERATOR_RECOVERY_PAUSE,
    PROJECT_RUNTIME_STOPPED,
)
from nebula.v3.storage import ConflictError, NebulaStore
from tests.v3.test_approval_turn_resume import DECIDE, _client, _decide, _parked
from tests.v3.test_automation_runtime import runtime as command_runtime
from tests.v3.test_chat import (
    FakeProvider,
    ModelStreamEvent,
    StreamEventType,
    _profile,
)
from tests.v3.test_chat_goals import _started_family, setup_goal
from tests.v3.test_harness_chat_goals import _new_goal
from tests.v3.test_harnesses import _runtime
from tests.v3.test_restart_recovery_lifecycle import (
    _callback_wait,
    _conversation,
    _model_request,
    _park_on_callback,
    _running_goal,
    _start_background,
)

pytestmark = pytest.mark.anyio


class Blocking(FakeProvider):
    """A model that never answers."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = 0

    async def stream(self, request):
        self.calls += 1
        yield ModelStreamEvent(type=StreamEventType.STARTED)
        await asyncio.Event().wait()

    async def complete(self, request):
        self.calls += 1
        await asyncio.Event().wait()


async def _write(goals, session_id, action):
    goal = await goals.get(session_id)
    return await goals.write(
        session_id, GoalWrite(expected_revision=goal.revision, action=action)
    )


async def _until(condition):
    async with asyncio.timeout(15):
        while not await condition():
            await asyncio.sleep(0.02)


async def _working(tmp_path, *, own_turn=True, status=ChatTurnStatus.ROUTING):
    """A running goal and a response of its chat, both held by a dead worker."""

    store, engagement, profile, session = await _conversation(tmp_path)
    claim = {
        "execution_owner_id": "dead",
        "execution_claim_id": "claim",
        "execution_claimed_at": utc_now(),
    }
    goal = await _running_goal(
        store, engagement, session, **(claim if own_turn else {})
    )
    turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            goal_id=goal.id if own_turn else None,
            provider_profile_id=profile.id,
            model="model-a",
            status=status,
            request_snapshot={"model_request": _model_request(), "context_usage": {}},
            **claim,
        )
    )
    provider = Blocking(profile.id, local=True)
    chat = ChatService(store, provider_factory=lambda _: provider)
    return store, chat, provider, goal, turn


def _holds(store, chat) -> ProjectHoldService:
    async def no_harness(*_args):
        raise AssertionError

    return ProjectHoldService(
        store,
        stop_provider_turn=chat.stop_provider_turn,
        stop_harness_turn=no_harness,
        dispatch_goal=chat.dispatch_running_goal,
    )


# --- the operator's pause ----------------------------------------------------


async def test_planned_stop_leaves_a_paused_family_paused(tmp_path):
    store = NebulaStore(tmp_path / "family.db")
    await store.create(Engagement(id="project", name="Project"))
    profile = await store.create(_profile(local=True))
    await store.create(
        ChatSession(
            id="session",
            engagement_id="project",
            title="Goal chat",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    goals = ChatGoalService(store)
    family = await _started_family(goals, 3)
    provider = Blocking(profile.id, local=True)
    chat = ChatService(store, provider_factory=lambda _: provider)
    for goal in family[1:]:
        assert await chat.dispatch_running_goal(goal.session_id, "go") is not None

    async def claimed():
        return provider.calls >= 2 and all(
            [
                (await goals.get(goal.session_id)).execution_claim_id
                for goal in family[1:]
            ]
        )

    await _until(claimed)
    await _write(goals, "session", "pause")
    await chat.shutdown()

    later = Blocking(profile.id, local=True)
    restarted = ChatService(store, provider_factory=lambda _: later)
    await restarted.startup()
    for _ in range(2):
        await restarted.recovery_tick()
        await restarted.reconcile_idle_running_goals()
    assert later.calls == 0
    for goal in family:
        paused = await goals.get(goal.session_id)
        assert paused.status == ChatGoalStatus.PAUSED
        assert paused.execution_claim_id is None
    # The operator can go on from there.
    resumed = await _write(goals, family[1].session_id, "resume")
    assert resumed.status == ChatGoalStatus.RUNNING
    await restarted.shutdown()


@pytest.mark.parametrize("stalled", [False, True])
async def test_interruption_never_undoes_the_operators_pause(tmp_path, stalled):
    store, chat, provider, goal, turn = await _working(tmp_path)
    await store.update(
        ChatGoal, goal.id, {"status": ChatGoalStatus.PAUSED, "paused_at": utc_now()}
    )
    if stalled:
        await chat._interrupt_orphaned_turn(
            turn,
            [],
            [],
            cause="A stalled wait",
            recovery_cause=CALLBACK_STALL_CAUSE,
            detail="Core resumes the response.",
        )
    await chat.startup()
    interrupted = await store.get(ChatTurn, turn.id)
    assert interrupted.status == ChatTurnStatus.INTERRUPTED
    assert not core_resumes_turn(interrupted, await store.get(ChatGoal, goal.id))
    await chat.recovery_tick()
    paused = await store.get(ChatGoal, goal.id)
    assert paused.status == ChatGoalStatus.PAUSED
    assert paused.execution_claim_id is None
    assert provider.calls == 0
    await chat.shutdown()


async def test_parent_pause_reaches_running_grandchildren(tmp_path):
    store, goals = await setup_goal(tmp_path)
    family = await _started_family(goals, 4)
    # A generation the operator had paused before does not shield the next.
    await store.update(ChatGoal, family[1].id, {"status": ChatGoalStatus.PAUSED})
    await _write(goals, "session", "pause")
    assert {(await goals.get(goal.session_id)).status for goal in family} == {
        ChatGoalStatus.PAUSED
    }


async def _family_working(tmp_path, generations=3):
    """A running family whose top goal's response a dead worker held."""

    store, goals = await setup_goal(tmp_path)
    family = await _started_family(goals, generations)
    profile = (await store.list_entities(ProviderProfile))[0]
    provider = Blocking(profile.id, local=True)
    chat = ChatService(store, provider_factory=lambda _: provider)
    claim = {
        "execution_owner_id": "dead",
        "execution_claim_id": "claim",
        "execution_claimed_at": utc_now(),
    }
    turn = await store.create(
        ChatTurn(
            engagement_id="project",
            session_id="session",
            goal_id=family[0].id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.ROUTING,
            request_snapshot={"model_request": _model_request(), "context_usage": {}},
            **claim,
        )
    )
    await store.update(ChatGoal, family[0].id, claim)
    return store, goals, family, chat, provider, turn


async def _statuses(goals, family):
    return [(await goals.get(goal.session_id)).status.value for goal in family]


async def test_failed_automatic_resume_leaves_the_goals_below_running(tmp_path):
    _store, goals, family, chat, _provider, _turn = await _family_working(tmp_path)
    await chat.startup()
    assert await _statuses(goals, family) == ["paused", "running", "running"]
    start, attempts = chat.start_provider_turn, []

    async def first_fails(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("busy")
        return await start(*args, **kwargs)

    chat.start_provider_turn = first_fails
    await chat.recovery_tick()
    assert await _statuses(goals, family) == ["paused", "running", "running"]
    await chat.recovery_tick()
    assert await _statuses(goals, family) == ["running", "running", "running"]
    await chat.shutdown()


async def test_operators_stop_pauses_the_goals_below_too(tmp_path):
    _store, goals, family, chat, provider, turn = await _family_working(tmp_path)
    await chat.startup()
    await chat.recovery_tick()

    async def working():
        return provider.calls

    await _until(working)
    assert await _statuses(goals, family) == ["running", "running", "running"]
    await chat.stop_provider_turn(turn.id)
    assert await _statuses(goals, family) == ["paused", "paused", "paused"]
    await chat.shutdown()


@pytest.mark.parametrize("ended", ["cancelled", "failed"])
async def test_only_a_stopped_harness_response_pauses_the_goals_below(tmp_path, ended):
    store, engagement, profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
    goals = ChatGoalService(store, runtime)
    created, below = await _new_goal(goals), await _new_goal(goals)
    session_id = created.session.id
    for item in (created, below):
        await _write(goals, item.session.id, "start")
    await store.update(ChatGoal, below.goal.id, {"parent_goal_id": created.goal.id})
    _chat, turn, harness_turn = await runtime.prepare_chat(
        engagement_id=engagement.id,
        profile_id=profile.id,
        model="test-model",
        prompt="Work",
        chat_session_id=session_id,
        goal_id=created.goal.id,
        harness_session_id=None,
        mcp_server_ids=None,
        include_knowledge=False,
    )
    await store.update(ChatTurn, turn.id, {"status": ended})
    await runtime._settle_goal_turn(harness_turn.id)
    assert (await goals.get(session_id)).status == ChatGoalStatus.PAUSED
    assert (await goals.get(below.session.id)).status == (
        ChatGoalStatus.PAUSED if ended == "cancelled" else ChatGoalStatus.RUNNING
    )
    await runtime.shutdown()


@pytest.mark.parametrize("when", ["interrupted", "resuming"])
async def test_operators_pause_wins_over_a_pending_automatic_resume(tmp_path, when):
    store, goals, family, chat, provider, turn = await _family_working(tmp_path)
    await chat.startup()
    if when == "interrupted":
        await _write(goals, "session", "pause")
    else:
        prepare = chat.prepare_resume

        async def pause_meanwhile(turn_id):
            prepared = await prepare(turn_id)
            await _write(goals, "session", "pause")
            return prepared

        chat.prepare_resume = pause_meanwhile
        await chat.recovery_tick()
        chat.prepare_resume = prepare
        error = (await store.get(ChatTurn, turn.id)).error
        assert "resume the goal to continue" in error and "will retry" not in error
    for _ in range(3):
        await chat.recovery_tick()
        await chat.reconcile_idle_running_goals()
    assert provider.calls == 0
    assert await _statuses(goals, family) == ["paused", "paused", "paused"]
    # Nothing is left to pause then, and the operator can still go on.
    with pytest.raises(ConflictError, match="only a running goal"):
        await _write(goals, "session", "pause")
    await chat.stop_provider_turn(turn.id)
    resumed = await _write(goals, "session", "resume")
    assert resumed.status == ChatGoalStatus.RUNNING
    assert OPERATOR_RECOVERY_PAUSE not in resumed.metadata
    await chat.shutdown()


async def test_goal_paused_before_its_recovery_resumes_with_a_new_response(tmp_path):
    store, chat, provider, goal, _turn = await _working(tmp_path)
    goals = ChatGoalService(store)
    await chat.startup()
    await _write(goals, goal.session_id, "pause")
    await chat.recovery_tick()
    assert provider.calls == 0
    await _write(goals, goal.session_id, "resume")

    async def called():
        await chat.recovery_tick()
        await chat.reconcile_idle_running_goals()
        return provider.calls > 0

    await _until(called)
    assert (await goals.get(goal.session_id)).status == ChatGoalStatus.RUNNING
    await chat.shutdown()


async def test_pausing_a_parent_keeps_its_interrupted_child_paused(tmp_path):
    store, goals, family, chat, provider, turn = await _family_working(tmp_path)
    # The interrupted response belongs to the middle goal instead.
    fields = ("execution_owner_id", "execution_claim_id", "execution_claimed_at")
    claimed = await store.get(ChatGoal, family[0].id)
    await store.update(ChatGoal, family[0].id, dict.fromkeys(fields))
    await store.update(
        ChatGoal, family[1].id, {field: getattr(claimed, field) for field in fields}
    )
    await store.update(
        ChatTurn,
        turn.id,
        {"goal_id": family[1].id, "session_id": family[1].session_id},
    )
    await chat.startup()
    assert await _statuses(goals, family) == ["running", "paused", "running"]
    await _write(goals, "session", "pause")
    for _ in range(2):
        await chat.recovery_tick()
    assert provider.calls == 0
    assert await _statuses(goals, family) == ["paused", "paused", "paused"]
    await chat.shutdown()


# --- project holds -----------------------------------------------------------


@pytest.mark.parametrize(
    "cause", ["Core stopped", "Core restarted", PROJECT_RUNTIME_STOPPED]
)
async def test_release_continues_a_goal_whose_worker_stopped_while_held(
    tmp_path, cause
):
    store, chat, provider, goal, turn = await _working(tmp_path)
    holds = _holds(store, chat)
    hold = await holds.place(
        goal.engagement_id, HoldPlace(reason="deploy", grace_seconds=600)
    )
    await chat._interrupt_orphaned_turn(turn, [], [], cause=cause)
    await chat.startup()
    await chat.recovery_tick()
    assert provider.calls == 0

    released = await holds.release(
        goal.engagement_id, hold.id, HoldRelease(reason="done")
    )
    assert [item.outcome for item in released.restored_goals] == ["resumed"]
    waiting = await store.get(ChatGoal, goal.id)
    assert HOLD_MARKER not in waiting.metadata
    assert "hold" not in (waiting.blocked_reason or "")
    await holds.settle_dispatches()
    await chat.recovery_tick()

    async def called():
        return provider.calls > 0

    await _until(called)
    assert (await store.get(ChatGoal, goal.id)).status == ChatGoalStatus.RUNNING
    turns = await store.list_session_entities(ChatTurn, goal.session_id)
    assert [item.id for item in turns] == [turn.id]
    await chat.shutdown()


async def test_chat_hold_placed_after_the_restart_reports_the_resume(tmp_path):
    store, chat, _provider, goal, _turn = await _working(tmp_path)
    await chat.startup()
    holds = _holds(store, chat)
    batch, _placed = await holds.place_chats(
        goal.engagement_id, ChatHoldPlace(reason="wait", session_ids=[goal.session_id])
    )
    released = await holds.release_chats(
        goal.engagement_id,
        ChatHoldRelease(reason="go", batch_id=batch, resume_paused=True),
    )
    assert [item.outcome for item in released[0].restored_goals] == ["resumed"]
    await holds.settle_dispatches()
    await chat.recovery_tick()
    assert (await store.get(ChatGoal, goal.id)).status == ChatGoalStatus.RUNNING
    assert len(await store.list_session_entities(ChatTurn, goal.session_id)) == 1
    await chat.shutdown()


async def test_release_leaves_a_goal_the_operator_paused_during_recovery(tmp_path):
    store, chat, provider, goal, turn = await _working(tmp_path)
    holds = _holds(store, chat)
    hold = await holds.place(
        goal.engagement_id, HoldPlace(reason="deploy", grace_seconds=600)
    )
    held = await store.get(ChatGoal, goal.id)
    await store.update(
        ChatGoal,
        goal.id,
        {"metadata": {**held.metadata, OPERATOR_RECOVERY_PAUSE: "2026-12-26"}},
    )
    await chat.startup()
    released = await holds.release(
        goal.engagement_id, hold.id, HoldRelease(reason="done")
    )
    assert released.restored_goals[0].outcome.startswith("left paused: ")
    await holds.settle_dispatches()
    await chat.recovery_tick()
    paused = await store.get(ChatGoal, goal.id)
    assert paused.status == ChatGoalStatus.PAUSED
    assert HOLD_MARKER not in paused.metadata
    assert provider.calls == 0
    await chat.shutdown()


async def test_hold_marks_a_grandchild_below_a_paused_goal(tmp_path):
    store, goals = await setup_goal(tmp_path)
    family = await _started_family(goals, 3)
    await store.update(ChatGoal, family[1].id, {"status": ChatGoalStatus.PAUSED})
    holds = _holds(store, ChatService(store))
    hold = await holds.place("project", HoldPlace(reason="deploy", grace_seconds=600))
    assert {item.goal_id for item in hold.paused_goals} == {family[0].id, family[2].id}
    for goal in (family[0], family[2]):
        held = await goals.get(goal.session_id)
        assert held.metadata[HOLD_MARKER] == hold.id


async def test_only_the_next_follow_up_says_that_it_waits(tmp_path):
    store, chat, _provider, goal, turn = await _working(tmp_path)
    await chat._interrupt_orphaned_turn(turn, [], [], cause="Core restarted")
    items = [
        {"id": name, "key": name, "status": "queued", "request": {}}
        for name in ("one", "two")
    ]
    queue = await store.create(
        ChatQueue(
            id=f"chat-queue-{goal.session_id}",
            engagement_id=goal.engagement_id,
            session_id=goal.session_id,
            items=items,
        )
    )
    follow_ups = ChatQueueService(store, chat, None)
    await follow_ups.step(queue)
    waiting = await store.get(ChatQueue, queue.id)
    details = [item.get("detail") for item in waiting.items]
    assert details == [RECOVERY_WAIT_DETAIL, None]
    # "Send now" puts another one first.
    reordered = await store.update(ChatQueue, queue.id, {"items": waiting.items[::-1]})
    await follow_ups.step(reordered)
    moved = await store.get(ChatQueue, queue.id)
    assert [item["id"] for item in moved.items] == ["two", "one"]
    assert [item.get("detail") for item in moved.items] == details
    cleared = await follow_ups._explain_wait(moved, False)
    assert not any("detail" in item for item in cleared.items)
    await chat.shutdown()


@pytest.mark.parametrize("sending", [False, True])
async def test_follow_up_waits_for_a_response_core_still_resumes(tmp_path, sending):
    store, chat, _provider, goal, turn = await _working(tmp_path)
    interrupted = await chat._interrupt_orphaned_turn(
        turn, [], [], cause="Core restarted"
    )
    item = {"id": "one", "key": "one", "status": "queued", "request": {}}
    if sending:
        item.update(status="sending", turn_id=turn.id)
    queue = await store.create(
        ChatQueue(
            id=f"chat-queue-{goal.session_id}",
            engagement_id=goal.engagement_id,
            session_id=goal.session_id,
            items=[item],
        )
    )
    follow_ups = ChatQueueService(store, chat, None)
    for _ in range(2):
        queue = await store.get(ChatQueue, queue.id)
        await follow_ups.step(queue, recovering=True)
    waiting = await store.get(ChatQueue, queue.id)
    # Written once, and the item says why nothing happens.
    assert waiting.revision == queue.revision
    assert waiting.items[0]["status"] == item["status"]
    assert waiting.items[0].get("detail") == (None if sending else RECOVERY_WAIT_DETAIL)

    # A response only the operator continues still asks for their review.
    recovery = {**interrupted.request_snapshot["recovery"], "cause": "runtime_loss"}
    await store.update(
        ChatTurn,
        turn.id,
        {"request_snapshot": {**interrupted.request_snapshot, "recovery": recovery}},
    )
    await follow_ups.step(waiting, recovering=True)
    reviewed = await store.get(ChatQueue, queue.id)
    assert reviewed.items[0]["status"] == "needs_review"
    await chat.shutdown()


@pytest.mark.parametrize(
    "case", ["deleted", "disabled", "raises", "time_spent", "send_now"]
)
async def test_follow_up_never_waits_for_a_resume_that_cannot_happen(tmp_path, case):
    store, chat, _provider, goal, turn = await _working(tmp_path)
    follow_ups = ChatQueueService(store, chat, None)
    await follow_ups.write(
        goal.session_id,
        QueueWrite(
            action="enqueue",
            expected_revision=0,
            idempotency_key="a",
            request=ChatCompletionRequest(
                provider_id=turn.provider_profile_id,
                engagement_id=goal.engagement_id,
                session_id=goal.session_id,
                model="model-a",
                messages=[{"role": "user", "content": "Next"}],
                include_knowledge=False,
                tools_enabled=False,
            ),
        ),
    )
    await chat.startup()
    queue_id = f"chat-queue-{goal.session_id}"
    prepare = chat.prepare_resume
    if case == "deleted":
        await store.delete(ProviderProfile, turn.provider_profile_id)
    elif case == "disabled":
        await store.update(
            ProviderProfile, turn.provider_profile_id, {"enabled": False}
        )
    elif case == "time_spent":
        saved = await store.get(ChatTurn, turn.id)
        recovery = saved.request_snapshot["recovery"]
        await store.update(
            ChatTurn,
            turn.id,
            {
                "request_snapshot": {
                    **saved.request_snapshot,
                    "recovery": {**recovery, "automatic_retry_pending": True},
                }
            },
        )
        await store.update(
            ChatGoal,
            goal.id,
            {
                "status": ChatGoalStatus.RUNNING,
                "time_budget_seconds": 60,
                "elapsed_seconds": 61,
            },
        )
    else:

        async def broken(_turn_id):
            raise RuntimeError("boom")

        chat.prepare_resume = broken

    async def step():
        await chat.recovery_tick()
        await follow_ups.step(await store.get(ChatQueue, queue_id))
        return await store.get(ChatQueue, queue_id)

    if case == "send_now":
        # What the chat's Send now does: first in line, then stop the response.
        queue = await store.get(ChatQueue, queue_id)
        await follow_ups.write(
            goal.session_id,
            QueueWrite(
                action="interrupt",
                expected_revision=queue.revision,
                item_id=queue.items[0]["id"],
            ),
        )
        await chat.stop_provider_turn(turn.id)
        chat.prepare_resume = prepare
        queue = await step()
        assert queue.items[0]["status"] == "sending"
        assert "detail" not in queue.items[0]
        assert len(await store.list_session_entities(ChatTurn, goal.session_id)) == 2
    else:
        queue = await step()
        assert queue.items[0]["status"] == "needs_review"
        assert "Previous response stopped" in queue.items[0]["detail"]
    await chat.shutdown()


# --- restart -----------------------------------------------------------------


@pytest.mark.parametrize(
    "status", [ChatTurnStatus.WAITING_APPROVAL, ChatTurnStatus.WAITING_CALLBACK]
)
async def test_startup_frees_a_waiting_turn_its_dead_owner_still_claimed(
    tmp_path, status
):
    store, chat, _provider, goal, turn = await _working(tmp_path, status=status)
    await chat._release_parked_claims()
    await chat._pause_goal_orphaned_by_restart(await store.get(ChatGoal, goal.id))
    waiting = await store.get(ChatTurn, turn.id)
    assert (waiting.status, waiting.execution_claim_id) == (status, None)
    running = await store.get(ChatGoal, goal.id)
    assert running.status == ChatGoalStatus.RUNNING
    assert running.execution_claim_id is None
    # Startup does this before it decides which goals lost their worker.
    order = []

    async def released():
        order.append("released")

    async def paused(_goal):
        order.append("goal")

    chat._release_parked_claims = released  # type: ignore[method-assign]
    chat._pause_goal_orphaned_by_restart = paused  # type: ignore[method-assign]
    await chat.startup()
    assert order == ["released", "goal"]
    await chat.shutdown()


async def test_startup_keeps_an_admission_the_subagent_pass_started(tmp_path):
    store, chat, _provider, _goal, turn = await _working(
        tmp_path, status=ChatTurnStatus.WAITING_CALLBACK
    )
    await chat.provider_scheduler.enqueue(turn)

    async def start_parent(**_):
        async with store.database.session() as session:
            row = await session.get(ProviderTurnQueueRow, turn.id)
            row.state, row.lease_owner = "running", "this-core"

    async def restore(queued):
        assert list(queued) == [turn.id]

    chat.subagents.reconcile_after_restart = start_parent  # type: ignore[method-assign]
    chat._restore_queued_turns = restore  # type: ignore[method-assign]
    await chat.startup()
    async with store.database.session() as session:
        row = await session.get(ProviderTurnQueueRow, turn.id)
        assert (row.state, row.lease_owner) == ("running", "this-core")
    await chat.shutdown()


@pytest.mark.parametrize("held", [False, True])
async def test_goal_outlives_the_interruption_of_another_response(tmp_path, held):
    """An operator's own message was running in the chat of a running goal."""

    store, chat, provider, goal, turn = await _working(tmp_path, own_turn=False)
    holds = _holds(store, chat)
    if held:
        hold = await holds.place(
            goal.engagement_id, HoldPlace(reason="deploy", grace_seconds=600)
        )
    await chat.startup()
    if held:
        released = await holds.release(
            goal.engagement_id, hold.id, HoldRelease(reason="done")
        )
        assert [item.outcome for item in released.restored_goals] == ["resumed"]
        await holds.settle_dispatches()
        # Its turn starts once the interrupted response has ended.
        assert saved_goal_dispatch(await store.get(ChatGoal, goal.id)) is not None
    await chat.recovery_tick()

    async def called():
        return provider.calls > 0

    await _until(called)
    await chat.reconcile_idle_running_goals()
    assert (await store.get(ChatGoal, goal.id)).status == ChatGoalStatus.RUNNING
    turns = await store.list_session_entities(ChatTurn, goal.session_id)
    assert [item.id for item in turns] == [turn.id]
    await chat.shutdown()


# --- cancelling --------------------------------------------------------------


@pytest.mark.parametrize("cancelled", ["session", "top"])
async def test_cancelled_goal_never_runs_its_approved_tool(
    tmp_path, monkeypatch, cancelled
):
    store, broker = await _parked(tmp_path, monkeypatch)
    session = await store.get(ChatSession, "session")
    engagement = await store.get(Engagement, "project")
    await store.create(
        ChatSession(
            id="top",
            engagement_id="project",
            title="Top",
            provider_profile_id=session.provider_profile_id,
            model=session.model,
        )
    )
    top = await _running_goal(store, engagement, await store.get(ChatSession, "top"))
    goal = await _running_goal(store, engagement, session, parent_goal_id=top.id)
    await store.update(ChatTurn, "turn", {"goal_id": goal.id})
    async with _client(store) as client:
        revision = (await ChatGoalService(store).get(cancelled)).revision
        response = await client.post(
            f"/api/v1/chat/sessions/{cancelled}/goal/actions",
            json={"expected_revision": revision, "action": "cancel"},
        )
        assert response.status_code == 200, response.text
        turn = await store.get(ChatTurn, "turn")
        assert turn.status == ChatTurnStatus.CANCELLED
        approval = await store.get(Approval, "approval-1")
        assert approval.status == ApprovalStatus.CANCELLED
        decided = await client.post(DECIDE, json={"decision": "approve"})
        assert decided.status_code == 409
        await asyncio.sleep(0.2)
    assert broker.approved_runs == 0


@pytest.mark.parametrize("child", [False, True])
@pytest.mark.parametrize("decided", ["after", "before", "between"])
async def test_approval_never_runs_once_its_goal_is_cancelled(
    tmp_path, monkeypatch, decided, child
):
    store, broker = await _parked(tmp_path, monkeypatch)
    session = await store.get(ChatSession, "session")
    engagement = await store.get(Engagement, "project")
    await store.create(
        ChatSession(
            id="top",
            engagement_id="project",
            title="Top",
            provider_profile_id=session.provider_profile_id,
            model=session.model,
        )
    )
    top = await _running_goal(store, engagement, await store.get(ChatSession, "top"))
    goal = await _running_goal(store, engagement, session, parent_goal_id=top.id)
    await store.update(ChatTurn, "turn", {"goal_id": goal.id})
    goals = ChatGoalService(store)

    async def core_ends(_goals):
        raise KeyboardInterrupt

    async def cancel():
        # Core dies after saving the cancel, before it stops the response.
        goals._stop_cancelled_responses = core_ends
        with pytest.raises(KeyboardInterrupt):
            await _write(goals, "top" if child else "session", "cancel")

    if decided == "between":
        # The cancel lands while the approved response is being prepared.
        prepare = ChatService.prepare_resume

        async def cancelled_meanwhile(self, turn_id):
            prepared = await prepare(self, turn_id)
            if (await store.get(ChatGoal, goal.id)).status == ChatGoalStatus.RUNNING:
                await cancel()
            return prepared

        monkeypatch.setattr(ChatService, "prepare_resume", cancelled_meanwhile)
    else:
        await cancel()
    if decided == "before":
        await _decide(store, ApprovalStatus.APPROVED)
    else:
        async with _client(store) as client:
            await client.post(DECIDE, json={"decision": "approve"})
            await asyncio.sleep(0.2)
    restarted = ChatService(store, worker_id="next")
    await restarted.startup()
    await restarted.recovery_tick()

    # A start the cancel overtook is refused, which ends the response as failed;
    # Core ending before that leaves it to the next one, which stops it.
    ended = {ChatTurnStatus.CANCELLED}
    if decided == "between":
        ended.add(ChatTurnStatus.FAILED)

    async def stopped():
        return (await store.get(ChatTurn, "turn")).status in ended

    await _until(stopped)
    assert broker.approved_runs == 0
    await restarted.shutdown()


@pytest.mark.parametrize("through", ["callback", "pass"])
async def test_command_result_never_continues_a_cancelled_goal(tmp_path, through):
    manager, store, _artifacts, engagement, _sessions = await command_runtime(tmp_path)
    chat, turn, call = await _callback_wait(tmp_path, manager, store, engagement)
    chat.automation_tool_platform = SimpleNamespace(manager=manager)  # type: ignore[assignment]
    goal = await _running_goal(
        store, engagement, await store.get(ChatSession, turn.session_id)
    )
    await store.update(ChatTurn, turn.id, {"goal_id": goal.id})
    started = await _start_background(manager, engagement, turn, call)
    await _park_on_callback(store, turn, call, started)
    await store.update(ChatGoal, goal.id, {"status": ChatGoalStatus.CANCELLED})
    execution = await store.get(
        CommandExecution, manager._execution_id(started.process_id)
    )
    await store.update(
        CommandExecution,
        execution.id,
        {"metadata": {**execution.metadata, "results_received": True}},
    )

    if through == "callback":
        assert await chat.continue_after_tool_callback(started.process_id) is None
    else:
        assert await chat.reconcile_waiting_callbacks() == []

    assert (await store.get(ChatTurn, turn.id)).status == ChatTurnStatus.CANCELLED
    await manager.shutdown()
    await chat.shutdown()


async def test_cancelled_goal_stops_the_command_it_waits_for(tmp_path):
    manager, store, _artifacts, engagement, _sessions = await command_runtime(tmp_path)
    chat, turn, call = await _callback_wait(tmp_path, manager, store, engagement)
    chat.automation_tool_platform = SimpleNamespace(manager=manager)  # type: ignore[assignment]
    manager.bind_process_terminal_observer(chat.continue_after_tool_callback)
    goal = await _running_goal(
        store, engagement, await store.get(ChatSession, turn.session_id)
    )
    await store.update(ChatTurn, turn.id, {"goal_id": goal.id})
    started = await _start_background(manager, engagement, turn, call)
    await _park_on_callback(store, turn, call, started)

    await asyncio.wait_for(
        _write(ChatGoalService(store), turn.session_id, "cancel"), timeout=60
    )

    assert (await store.get(ChatTurn, turn.id)).status == ChatTurnStatus.CANCELLED
    execution = await store.get(
        CommandExecution, manager._execution_id(started.process_id)
    )
    assert execution.status == CommandExecutionStatus.CANCELLED
    await manager.shutdown()
    await chat.shutdown()


# --- harness goals -----------------------------------------------------------


@pytest.mark.parametrize("before", ["running", "paused", "held"])
async def test_killed_core_frees_a_harness_goal(tmp_path, before):
    store, engagement, profile, _mcp, adapter, runtime = await _runtime(tmp_path)
    goals = ChatGoalService(store, runtime)
    created = await _new_goal(goals)
    session_id = created.session.id
    await _write(goals, session_id, "start")
    _chat, _turn, harness_turn = await runtime.prepare_chat(
        engagement_id=engagement.id,
        profile_id=profile.id,
        model="test-model",
        prompt="Accepted before the stop",
        chat_session_id=session_id,
        goal_id=created.goal.id,
        harness_session_id=None,
        mcp_server_ids=None,
        include_knowledge=False,
    )
    await store.update(
        HarnessTurn,
        harness_turn.id,
        {"status": HarnessTurnStatus.RUNNING, "started_at": utc_now()},
    )
    assert (await goals.get(session_id)).execution_claim_id is not None
    if before == "paused":
        await _write(goals, session_id, "pause")
    elif before == "held":
        await _holds(store, ChatService(store)).place(
            engagement.id, HoldPlace(reason="deploy", grace_seconds=600)
        )

    restarted = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: adapter,
    )
    # As Core starts them: the chat service first.
    chat = ChatService(store)
    await chat.startup()
    await restarted.startup()
    goal = await goals.get(session_id)
    assert goal.status == (
        ChatGoalStatus.RUNNING if before == "running" else ChatGoalStatus.PAUSED
    )
    # An ended turn's claim would keep every later resume from starting.
    assert goal.execution_claim_id is None
    await restarted.shutdown()
    await chat.shutdown()
    await runtime.shutdown()
