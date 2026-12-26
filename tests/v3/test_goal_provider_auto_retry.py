"""A goal turn that fails on a transient provider error continues once on its own.

Overnight goals paused whenever a provider stream was cut or an overload
outlasted the provider's own retries. Core now keeps the goal running once,
notes the automatic retry in the transcript, and lets the idle-goal
reconciler start the continuation; a second failure in a row pauses it.
"""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio

import httpx
import pytest

from nebula.v3.chat import ChatService
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalWrite
from nebula.v3.chat_turn_outcomes import AUTO_RETRY_NOTE
from nebula.v3.domain import (
    ChatGoalStatus,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    ProjectHold,
    ProviderProfile,
    ToolCall,
)
from nebula.v3.providers import (
    ModelRequest,
    ModelResponse,
    ProviderError,
    ProviderOverloadedError,
    ProviderQuotaError,
    ProviderStreamInterruptedError,
    _transport_failure,
)
from nebula.v3.recovery_markers import GOAL_PROVIDER_RETRY
from nebula.v3.storage import NebulaStore
from tests.v3.test_chat import FakeProvider

pytestmark = pytest.mark.anyio

_FAILED_PAUSE = (
    "Response failed before the goal finished. Review the error, then resume the goal."
)


class ScriptedProvider(FakeProvider):
    """Answers goal turns from a script: an exception fails that turn."""

    def __init__(self, script, *, before_failure=None) -> None:
        super().__init__("provider", local=False)
        self.config.model_allowlist.append("model")
        self.script = list(script)
        self.goal_requests = 0
        self.before_failure = before_failure

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if request.metadata.get("operation"):
            return await super().complete(request)
        self.goal_requests += 1
        step = self.script.pop(0) if self.script else None
        if isinstance(step, BaseException):
            if self.before_failure is not None:
                await self.before_failure()
            raise step
        return await super().complete(request)


async def _setup(tmp_path, provider, *, step_budget=6):
    store = NebulaStore(tmp_path / "retry.db")
    await store.create(Engagement(id="project", name="Project"))
    await store.create(
        ProviderProfile(id="provider", name="Provider", provider_type="openrouter")
    )
    await store.create(
        ChatSession(
            id="session",
            engagement_id="project",
            title="Goal chat",
            provider_profile_id="provider",
            model="model",
        )
    )
    goals = ChatGoalService(store)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Work through bounded steps",
            completion_criteria=["Every step is evidenced"],
            step_budget=step_budget,
        ),
    )
    await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    chat = ChatService(store, provider_factory=lambda _: provider)
    return store, goals, chat


async def _turns(store) -> list[ChatTurn]:
    turns = await store.list_entities(ChatTurn, engagement_id="project")
    return sorted(turns, key=lambda turn: turn.created_at)


async def _settled(store, chat, count: int) -> list[ChatTurn]:
    """Wait until ``count`` turns exist and none of them is still running."""

    for _ in range(400):
        turns = await _turns(store)
        if len(turns) >= count and not any(
            chat.has_active_provider_turn(turn.id)
            or turn.status in {ChatTurnStatus.QUEUED, ChatTurnStatus.ROUTING}
            for turn in turns
        ):
            return turns
        await asyncio.sleep(0.01)
    pytest.fail(f"expected {count} settled turns, found {len(await _turns(store))}")


async def _reconcile(chat) -> list[str]:
    # A goal must look idle on two consecutive passes before it is acted on.
    first = await chat.reconcile_idle_running_goals()
    assert first == []
    return await chat.reconcile_idle_running_goals()


async def _notes(chat) -> list[str]:
    return [
        message.content
        for message in await chat.session_messages("session")
        if message.metadata.get("kind") == "turn_outcome"
    ]


@pytest.mark.parametrize(
    "failure",
    [
        ProviderOverloadedError(
            "provider overloaded after 3 attempts", status_code=503
        ),
        ProviderStreamInterruptedError(
            "provider stream ended before the reply completed: no finish reason "
            "or [DONE] frame arrived"
        ),
        _transport_failure(httpx.ConnectError("synthetic refused connection")),
    ],
    ids=["overloaded", "stream-cut", "refused-connection"],
)
async def test_transient_failure_continues_once_and_success_rearms(tmp_path, failure):
    provider = ScriptedProvider([failure, None, failure])
    store, goals, chat = await _setup(tmp_path, provider)
    try:
        await chat.dispatch_running_goal("session", "Begin the goal.")
        [failed] = await _settled(store, chat, 1)

        assert failed.status == ChatTurnStatus.FAILED
        goal = await goals.get("session")
        # The goal keeps running with a one-shot mark for this failed turn.
        assert goal.status == ChatGoalStatus.RUNNING
        assert goal.metadata[GOAL_PROVIDER_RETRY]["failed_turn_id"] == failed.id
        [note] = await _notes(chat)
        assert note.startswith("Response failed:")
        assert AUTO_RETRY_NOTE in note

        # The reconciler starts one continuation; it completes, which clears
        # the mark, and the goal continues into a turn that fails again.
        assert await _reconcile(chat) == [goal.id]
        turns = await _settled(store, chat, 3)
        assert [turn.status for turn in turns] == [
            ChatTurnStatus.FAILED,
            ChatTurnStatus.COMPLETE,
            ChatTurnStatus.FAILED,
        ]
        goal = await goals.get("session")
        # A completed turn ended the streak, so this failure retries again.
        assert goal.status == ChatGoalStatus.RUNNING
        assert goal.metadata[GOAL_PROVIDER_RETRY]["failed_turn_id"] == turns[2].id
        assert len(await _notes(chat)) == 2
    finally:
        await chat.shutdown()


async def test_consecutive_transient_failures_keep_the_goal_running(tmp_path):
    overload = ProviderOverloadedError("upstream overloaded", status_code=429)
    provider = ScriptedProvider([overload, overload, None])
    store, goals, chat = await _setup(tmp_path, provider)
    try:
        await chat.dispatch_running_goal("session", "Begin the goal.")
        await _settled(store, chat, 1)
        goal = await goals.get("session")
        assert goal.status == ChatGoalStatus.RUNNING

        assert await _reconcile(chat) == [goal.id]
        turns = await _settled(store, chat, 2)
        assert [turn.status for turn in turns] == [ChatTurnStatus.FAILED] * 2
        # A second failure in a row is retried too: no pause.
        goal = await goals.get("session")
        assert goal.status == ChatGoalStatus.RUNNING
        assert goal.metadata[GOAL_PROVIDER_RETRY]["failed_turn_id"] == turns[1].id
        notes = await _notes(chat)
        assert AUTO_RETRY_NOTE in notes[0]
        assert AUTO_RETRY_NOTE in notes[1]

        assert await _reconcile(chat) == [goal.id]
        turns = await _settled(store, chat, 3)
        assert turns[2].status == ChatTurnStatus.COMPLETE
        assert (await goals.get("session")).status == ChatGoalStatus.RUNNING
    finally:
        await chat.shutdown()


@pytest.mark.parametrize(
    "failure",
    [
        ProviderError("provider rejected the request (400): unsupported parameter"),
        ProviderQuotaError("provider credits are exhausted"),
    ],
    ids=["invalid-request", "quota"],
)
async def test_non_transient_failure_pauses_as_before(tmp_path, failure):
    provider = ScriptedProvider([failure])
    store, goals, chat = await _setup(tmp_path, provider)
    try:
        await chat.dispatch_running_goal("session", "Begin the goal.")
        [failed] = await _settled(store, chat, 1)

        assert failed.status == ChatTurnStatus.FAILED
        goal = await goals.get("session")
        assert goal.status == ChatGoalStatus.PAUSED
        assert goal.blocked_reason == _FAILED_PAUSE
        assert GOAL_PROVIDER_RETRY not in goal.metadata
        [note] = await _notes(chat)
        assert AUTO_RETRY_NOTE not in note
    finally:
        await chat.shutdown()


async def test_goal_paused_during_the_failing_turn_is_not_retried(tmp_path):
    goals_ref: list[ChatGoalService] = []

    async def operator_pauses() -> None:
        goals = goals_ref[0]
        goal = await goals.get("session")
        await goals.write(
            "session",
            GoalWrite(expected_revision=goal.revision, action="pause", reason="Wait"),
        )

    provider = ScriptedProvider(
        [ProviderOverloadedError("upstream overloaded", status_code=503)],
        before_failure=operator_pauses,
    )
    store, goals, chat = await _setup(tmp_path, provider)
    goals_ref.append(goals)
    try:
        await chat.dispatch_running_goal("session", "Begin the goal.")
        await _settled(store, chat, 1)

        goal = await goals.get("session")
        assert goal.status == ChatGoalStatus.PAUSED
        assert goal.blocked_reason == "Wait"
        assert GOAL_PROVIDER_RETRY not in goal.metadata
        assert await chat.reconcile_idle_running_goals() == []
        assert await chat.reconcile_idle_running_goals() == []
        assert len(await _turns(store)) == 1
        assert provider.goal_requests == 1
    finally:
        await chat.shutdown()


async def test_project_hold_blocks_the_automatic_retry(tmp_path):
    stores: list[NebulaStore] = []

    async def hold_project() -> None:
        await stores[0].create(ProjectHold(engagement_id="project", reason="deploy"))

    provider = ScriptedProvider(
        [ProviderOverloadedError("upstream overloaded", status_code=503)],
        before_failure=hold_project,
    )
    store, goals, chat = await _setup(tmp_path, provider)
    stores.append(store)
    try:
        await chat.dispatch_running_goal("session", "Begin the goal.")
        await _settled(store, chat, 1)

        # Held when the turn failed: the goal pauses as before.
        goal = await goals.get("session")
        assert goal.status == ChatGoalStatus.PAUSED
        assert GOAL_PROVIDER_RETRY not in goal.metadata
        assert len(await _turns(store)) == 1
    finally:
        await chat.shutdown()


async def test_hold_placed_after_arming_defers_the_continuation(tmp_path):
    provider = ScriptedProvider(
        [ProviderOverloadedError("upstream overloaded", status_code=503)]
    )
    store, goals, chat = await _setup(tmp_path, provider)
    try:
        await chat.dispatch_running_goal("session", "Begin the goal.")
        await _settled(store, chat, 1)
        assert GOAL_PROVIDER_RETRY in (await goals.get("session")).metadata

        await store.create(ProjectHold(engagement_id="project", reason="deploy"))
        assert await chat.reconcile_idle_running_goals() == []
        assert await chat.reconcile_idle_running_goals() == []
        assert len(await _turns(store)) == 1
        assert provider.goal_requests == 1
        # Left for the hold, which pauses the goal and resumes it on release.
        assert (await goals.get("session")).status == ChatGoalStatus.RUNNING
    finally:
        await chat.shutdown()


async def test_a_transient_failure_of_a_turn_with_tools_is_retried_too(tmp_path):
    provider = ScriptedProvider(
        [ProviderOverloadedError("provider overloaded", status_code=503)]
    )
    provider.config.capabilities.tools = True
    provider.config.local = True
    store, goals, chat = await _setup(tmp_path, provider, step_budget=2)
    await store.update(
        ProviderProfile,
        "provider",
        {
            # A local endpoint's window is the configured one.
            "provider_type": "vllm",
            "is_local": True,
            "capabilities": {"tool_calling": True},
            "metadata": {"options": {"context_window": 65536}},
            "capability_verifications": {
                "model": {"model": "model", "status": "verified"}
            },
        },
    )
    try:
        assert await chat.dispatch_running_goal("session", "Begin the goal.")
        [failed] = await _settled(store, chat, 1)
        assert failed.status == ChatTurnStatus.FAILED
        goal = await goals.get("session")
        assert goal.status == ChatGoalStatus.RUNNING, goal.blocked_reason
        assert goal.metadata[GOAL_PROVIDER_RETRY]["failed_turn_id"] == failed.id
        assert await _reconcile(chat) == [goal.id]
        assert len(await _settled(store, chat, 2)) == 2
    finally:
        await chat.shutdown()


async def test_pause_during_provider_tool_response_reports_goal_status(tmp_path):
    from nebula.v3.providers import ToolCall as ModelToolCall

    class PausingProvider(ScriptedProvider):
        async def complete(self, request):
            if request.tools:
                current = await goals.get("session")
                await goals.write(
                    "session",
                    GoalWrite(expected_revision=current.revision, action="pause"),
                )
                return ModelResponse(
                    provider_id="provider",
                    model="model",
                    tool_calls=[
                        ModelToolCall(id="call-test", name="goal_status", arguments={})
                    ],
                    finish_reason="tool_calls",
                    usage={"input_tokens": 4, "output_tokens": 3, "total_tokens": 7},
                )
            return await super().complete(request)

    provider = PausingProvider([])
    provider.config.capabilities.tools = True
    provider.config.local = True
    store, goals, chat = await _setup(tmp_path, provider, step_budget=None)

    await store.update(
        ProviderProfile,
        "provider",
        {
            "capabilities": {"tool_calling": True},
            "metadata": {"options": {"context_window": 65536}},
            "capability_verifications": {
                "model": {"model": "model", "status": "verified"}
            },
        },
    )
    try:
        assert await chat.dispatch_running_goal("session", "Begin the goal."), (
            await goals.get("session")
        ).blocked_reason
        [stopped] = await _settled(store, chat, 1)
        goal = await goals.get("session")
        assert goal.status == ChatGoalStatus.PAUSED
        assert goal.token_budget is goal.step_budget is goal.time_budget_seconds is None
        assert "goal is paused" in stopped.error
        assert "token budget" not in stopped.error
        assert await store.count_entities(ToolCall, engagement_id="project") == 0
    finally:
        await chat.shutdown()


async def test_explicit_resume_survives_busy_dispatch_after_failed_turn(
    tmp_path, monkeypatch
):
    from fastapi import FastAPI

    from nebula.v3.chat_goals import goals_router
    from nebula.v3.database import DatabaseBusyError
    from tests.v3.async_test_support import AsyncTestClient

    provider = ScriptedProvider([ProviderError("Initial turn failed"), None])
    store, goals, chat = await _setup(tmp_path, provider, step_budget=2)
    try:
        await chat.dispatch_running_goal("session", "Begin the goal.")
        [failed] = await _settled(store, chat, 1)
        assert failed.status == ChatTurnStatus.FAILED
        paused = await goals.get("session")
        assert paused.status == ChatGoalStatus.PAUSED
        instruction = "Continue with the saved synthetic report."
        paused = await store.update(
            type(paused),
            paused.id,
            {"resume_instruction": instruction},
            expected_revision=paused.revision,
        )

        app = FastAPI()
        app.include_router(
            goals_router(store, goal_dispatcher=chat.dispatch_running_goal)
        )
        client = AsyncTestClient(app)
        prepare = chat.prepare_async

        async def prepare_busy_once(*args, **kwargs):
            monkeypatch.setattr(chat, "prepare_async", prepare)
            raise DatabaseBusyError("Synthetic database capacity miss")

        monkeypatch.setattr(chat, "prepare_async", prepare_busy_once)
        response = await client.post(
            "/chat/sessions/session/goal/actions",
            json={"action": "resume", "expected_revision": paused.revision},
        )
        assert response.status_code == 200
        assert response.json()["status"] == "running"
        assert await chat.pending_turn("session") is None
        assert await _reconcile(chat) == [paused.id]
        after_resume = await goals.get("session")
        assert not (after_resume.blocked_reason or "").startswith(
            "The goal's latest response ended failed"
        )
        _, resumed = await _settled(store, chat, 2)
        assert resumed.status == ChatTurnStatus.COMPLETE
        assert any(
            message.content == instruction
            for message in await chat.session_messages("session")
        )
    finally:
        await chat.shutdown()


async def test_saved_provider_goal_start_releases_request_and_honors_pause(
    tmp_path, monkeypatch
):
    from fastapi import FastAPI

    from nebula.v3.chat_goals import goals_router, saved_goal_dispatch
    from nebula.v3.domain import ChatGoal, GOAL_START_INSTRUCTION
    from tests.v3.async_test_support import AsyncTestClient

    provider = ScriptedProvider([None])
    store, goals, chat = await _setup(tmp_path, provider, step_budget=1)
    goal = await goals.get("session")
    draft = await store.update(
        ChatGoal,
        goal.id,
        {"status": ChatGoalStatus.DRAFT},
        expected_revision=goal.revision,
    )
    skip_wake = False

    def schedule(goal):
        if not skip_wake:
            chat.schedule_goal_dispatch(goal)

    app = FastAPI()
    app.include_router(
        goals_router(
            store,
            goal_dispatcher=chat.dispatch_running_goal,
            schedule_provider_goal=schedule,
        )
    )
    prepare = chat.prepare_async
    entered = asyncio.Event()
    release = asyncio.Event()

    async def hold_preparation(request):
        entered.set()
        await release.wait()
        return await prepare(request)

    monkeypatch.setattr(chat, "prepare_async", hold_preparation)
    try:
        async with AsyncTestClient(app) as client:
            route = "/chat/sessions/session/goal/actions"
            async with asyncio.timeout(2):
                response = await client.post(
                    route, json={"action": "start", "expected_revision": draft.revision}
                )
                assert response.status_code == 200
                await entered.wait()
            saved = await goals.get("session")
            assert saved.status == ChatGoalStatus.RUNNING
            assert saved_goal_dispatch(saved)[1] == GOAL_START_INSTRUCTION
            assert not await _turns(store)
            paused = await client.post(
                route, json={"action": "pause", "expected_revision": saved.revision}
            )
            assert paused.status_code == 200
            release.set()
            await asyncio.gather(*chat._goal_dispatch_tasks.values())
            assert not await _turns(store)
            assert (await goals.get("session")).status == ChatGoalStatus.PAUSED

            # A fresh resume targets its own saved intent, even after an
            # older start task was in flight. Simulate a lost in-memory wake.
            skip_wake = True
            response = await client.post(
                route,
                json={
                    "action": "resume",
                    "expected_revision": paused.json()["revision"],
                },
            )
            assert response.status_code == 200
            assert not await _turns(store)
            launch = chat.start_provider_turn

            async def stop_before_launch(_prepared):
                raise asyncio.CancelledError

            monkeypatch.setattr(chat, "start_provider_turn", stop_before_launch)
            assert await chat.reconcile_idle_running_goals() == []
            with pytest.raises(asyncio.CancelledError):
                await chat.reconcile_idle_running_goals()

            [queued] = await _turns(store)
            assert queued.status == ChatTurnStatus.QUEUED
            assert saved_goal_dispatch(await goals.get("session")) is None
            monkeypatch.setattr(chat, "start_provider_turn", launch)
            await chat._restore_queued_turns()
            [turn] = await _settled(store, chat, 1)
            assert turn.id == queued.id and turn.status == ChatTurnStatus.COMPLETE
    finally:
        release.set()
        await chat.shutdown()
