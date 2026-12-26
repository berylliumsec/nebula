"""A resumed provider goal turn keeps its tools, its recovery and its outcomes."""

import asyncio

import pytest

import nebula.v3.chat as chat_module
from nebula.v3.chat import ChatCompletionRequest, ChatService
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalWrite
from nebula.v3.chat_subagents import recoverable_after_core_restart
from nebula.v3.domain import (
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    NativeHookExecution,
    ProviderProfile,
    ScopePolicy,
    utc_now,
)
from nebula.v3.execution_scope import execution_context
from nebula.v3.project_hold_gate import HOLD_MARKER
from nebula.v3.recovery_markers import OPERATOR_RECOVERY_PAUSE, PROJECT_RUNTIME_STOPPED
from nebula.v3.storage import StoreTransaction
from tests.v3.async_test_support import (
    close_database_handles as close_database_handles,
)
from tests.v3.test_chat import _admitted_stream
from tests.v3.test_chat_goals import setup_goal
from tests.v3.test_execution_scope import (
    anyio_backend as anyio_backend,
    execution as execution,
)
from tests.v3.test_goal_completion_review import CompletingProvider
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

GOAL_TURN_TOOLS = {
    "goal.complete",
    "goal.read",
    "goal.request_operator_action",
    "report_progress",
    "report_attention",
}


async def _goal_turn(tmp_path, monkeypatch, **request):
    store, goals = await setup_goal(tmp_path)
    draft = await goals.create(
        "session", GoalCreate(objective="Synthetic goal", completion_criteria=["Done"])
    )
    goal = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    profile = await store.get(ProviderProfile, "provider")
    capabilities = profile.capabilities.model_dump(mode="python") | {
        "tool_calling": True
    }
    await store.update(
        ProviderProfile,
        profile.id,
        {
            "capabilities": capabilities,
            "provider_type": "vllm",
            "is_local": True,
            "metadata": {"options": {"context_window": 65536}},
            "capability_verifications": {
                "model": {"model": "model", "status": "verified"}
            },
        },
    )
    provider = CompletingProvider("provider", local=True)
    provider.config.default_model = "model"
    provider.config.model_allowlist = ["model"]
    provider.config.capabilities.tools = True
    provider.config.capabilities.strict_tools = True
    monkeypatch.setattr(chat_module, "provider_from_profile", lambda _: provider)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    chat = ChatService(store, workspace_resolver=lambda _: workspace)
    prepared = await chat.prepare_async(
        ChatCompletionRequest(
            provider_id="provider",
            engagement_id="project",
            session_id="session",
            goal_id=goal.id,
            messages=[{"role": "user", "content": "Continue"}],
            include_knowledge=False,
            stream=True,
            **request,
        )
    )
    return store, goals, chat, prepared


async def _interrupt(store, chat, turn_id, *, hooks=(), cause="Core restarted"):
    return await chat._interrupt_orphaned_turn(
        await store.get(ChatTurn, turn_id), [], hooks, cause=cause
    )


async def _until_finished(store, turn_id):
    async with asyncio.timeout(10):
        while (turn := await store.get(ChatTurn, turn_id)).status in {
            ChatTurnStatus.ROUTING,
            ChatTurnStatus.FINALIZING,
        }:
            await asyncio.sleep(0.02)
    return turn


@pytest.mark.parametrize("allowed", [None, ["notes.write"]])
async def test_resumed_goal_turn_keeps_every_tool_and_can_complete_its_goal(
    tmp_path, monkeypatch, allowed
):
    store, goals, chat, prepared = await _goal_turn(
        tmp_path,
        monkeypatch,
        allow_subagents=True,
        allow_agent_messaging=True,
        allowed_tool_names=allowed,
    )
    original = set(prepared.tool_components.specs)
    assert GOAL_TURN_TOOLS <= original
    await _interrupt(store, chat, prepared.turn.id)

    resumed = await chat.prepare_resume(prepared.turn.id)
    assert set(resumed.tool_components.specs) == original

    await ChatGoalService(store).write_latest(
        "session", "resume", allow_pending_recovery=True
    )
    async for _ in _admitted_stream(chat, resumed):
        pass
    assert (await goals.get("session")).status == ChatGoalStatus.COMPLETED
    await chat.shutdown()


@pytest.mark.parametrize("stopped_at", ["mark", "prepare"])
async def test_turn_recovers_when_core_stops_while_resuming_it(
    tmp_path, monkeypatch, stopped_at
):
    store, goals, chat, prepared = await _goal_turn(tmp_path, monkeypatch)
    turn_id = prepared.turn.id
    hook = await store.create(
        NativeHookExecution(
            engagement_id="project",
            chat_session_id="session",
            chat_turn_id=turn_id,
            hook_id="hook",
            hook_snapshot={},
            event_name="chat.turn.started",
            started_at=utc_now(),
            side_effects="external",
        )
    )
    await _interrupt(store, chat, turn_id, hooks=[hook])
    inside = asyncio.Event()

    async def stopped(*_args, **_kwargs):
        inside.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        if stopped_at == "prepare":
            patch.setattr(chat, "prepare_resume", stopped)
        else:
            # Its effects are settled; the attempt is not recorded yet.
            real = store.update

            async def update(model, identifier, changes, **kwargs):
                recovery = changes.get("request_snapshot", {}).get("recovery", {})
                if model is ChatTurn and recovery.get("auto_resume_attempted_at"):
                    await stopped()
                return await real(model, identifier, changes, **kwargs)

            patch.setattr(store, "update", update)
        attempt = asyncio.create_task(chat.recovery_tick())
        await asyncio.wait_for(inside.wait(), 10)
        # A second pass leaves the attempt under way alone.
        assert await chat.resume_turns_stopped_by_core() == []
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
        await chat.shutdown()

    restarted = ChatService(store, workspace_resolver=chat.workspace_resolver)
    await restarted.startup()
    resumed = []
    real_resume = restarted.prepare_resume

    async def prepare_resume(identifier):
        resumed.append(await real_resume(identifier))
        return resumed[-1]

    monkeypatch.setattr(restarted, "prepare_resume", prepare_resume)
    await restarted.recovery_tick()
    turn = await _until_finished(store, turn_id)
    assert turn.status == ChatTurnStatus.COMPLETE, turn.error
    assert (await goals.get("session")).status == ChatGoalStatus.COMPLETED
    assert await store.count(ChatTurn) == 1
    # The uncertain effect is still reported to the model, not repeated.
    assert hook.id in resumed[0].model_request.instructions
    assert await store.count(NativeHookExecution) == 1
    await restarted.shutdown()


@pytest.mark.parametrize("owner", [None, "operator", "hold", "time budget"])
async def test_goal_says_why_a_changed_turn_did_not_resume(
    tmp_path, monkeypatch, owner
):
    store, goals, chat, prepared = await _goal_turn(tmp_path, monkeypatch)
    turn_id = prepared.turn.id
    await _interrupt(store, chat, turn_id)
    goal = await goals.get("session")
    promise = goal.blocked_reason
    assert "resume it automatically" in promise
    if owner == "time budget":
        await store.update(
            ChatGoal,
            goal.id,
            {"time_budget_seconds": 60, "elapsed_seconds": 60},
            expected_revision=goal.revision,
        )
        await chat.recovery_tick()
        expected = "time budget is spent"
    else:
        project = await store.get(Engagement, "project")
        scope = await store.create(
            ScopePolicy(engagement_id=project.id, allowed_domains=["new.example"])
        )
        await store.update(
            Engagement,
            project.id,
            {"scope_policy_id": scope.id},
            expected_revision=project.revision,
        )
        if owner is not None:
            key = OPERATOR_RECOVERY_PAUSE if owner == "operator" else HOLD_MARKER
            await store.update(
                ChatGoal,
                goal.id,
                {"metadata": {**goal.metadata, key: "kept"}},
                expected_revision=goal.revision,
            )
            await chat._settle_changed_turn(turn_id)
            expected = promise
        else:
            await chat.recovery_tick()
            expected = "scope or tool settings changed"
    assert (await store.get(ChatTurn, turn_id)).status == ChatTurnStatus.CANCELLED
    goal = await goals.get("session")
    assert goal.status == ChatGoalStatus.PAUSED
    assert expected in goal.blocked_reason
    assert ("resume it automatically" in goal.blocked_reason) is (expected == promise)
    await chat.shutdown()


@pytest.mark.parametrize("operator_paused", [False, True])
async def test_runtime_loss_between_activation_and_goal_resume_is_recovered(
    tmp_path, monkeypatch, operator_paused
):
    store, goals, chat, prepared = await _goal_turn(tmp_path, monkeypatch)
    turn_id = prepared.turn.id
    hook = await store.create(
        NativeHookExecution(
            engagement_id="project",
            chat_session_id="session",
            chat_turn_id=turn_id,
            hook_id="hook",
            hook_snapshot={},
            event_name="chat.turn.started",
            started_at=utc_now(),
            side_effects="external",
        )
    )
    await _interrupt(store, chat, turn_id, hooks=[hook])
    inside = asyncio.Event()

    async def stopped(*_args, **_kwargs):
        inside.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(ChatGoalService, "write_latest", stopped)
        attempt = asyncio.create_task(chat.recovery_tick())
        await asyncio.wait_for(inside.wait(), 10)
        attempt.cancel()
        await asyncio.gather(attempt, return_exceptions=True)
    assert (await store.get(ChatTurn, turn_id)).status == ChatTurnStatus.ROUTING
    if operator_paused:
        # A pause newer than the activation is a decision, not our leftover.
        goal = await goals.get("session")
        await store.update(
            ChatGoal,
            goal.id,
            {"paused_at": utc_now()},
            expected_revision=goal.revision,
        )
    turn = await _interrupt(store, chat, turn_id, cause=PROJECT_RUNTIME_STOPPED)
    recovery = turn.request_snapshot["recovery"]
    # The first recovery's note was replaced; its unknown effect is not lost.
    assert recovery["unknown_hook_execution_ids"] == [hook.id]
    await chat.recovery_tick()
    goal = await goals.get("session")
    if operator_paused:
        assert goal.status == ChatGoalStatus.PAUSED
        assert not recoverable_after_core_restart(await store.get(ChatTurn, turn_id))
    else:
        turn = await _until_finished(store, turn_id)
        assert turn.status == ChatTurnStatus.COMPLETE, turn.error
        assert (await goals.get("session")).status == ChatGoalStatus.COMPLETED
    await chat.shutdown()


async def test_hook_reconciliation_is_one_write_in_a_worker(execution, monkeypatch):
    control, runtime, _, lease = execution
    await control.create(
        ChatSession(
            id="session",
            engagement_id="mine",
            title="Chat",
            model="model",
            provider_profile_id="provider",
        )
    )
    turn = await control.create(
        ChatTurn(
            engagement_id="mine",
            session_id="session",
            provider_profile_id="provider",
            model="model",
            status=ChatTurnStatus.INTERRUPTED,
            request_snapshot={
                "recovery": {"required": True, "unknown_hook_execution_ids": ["hook"]}
            },
        )
    )
    await control.create(
        NativeHookExecution(
            id="hook",
            engagement_id="mine",
            chat_session_id="session",
            chat_turn_id=turn.id,
            hook_id="hook",
            hook_snapshot={},
            event_name="chat.turn.started",
            started_at=utc_now(),
            completed_at=utc_now(),
            side_effects="external",
            status="interrupted",
        )
    )
    chat = ChatService(runtime)
    real = StoreTransaction.update

    async def update(self, model, *args, **kwargs):
        if model is ChatTurn:
            raise RuntimeError("Core stopped here")
        return await real(self, model, *args, **kwargs)

    async def reconcile():
        with execution_context(lease):
            return await chat.reconcile_interrupted_hook(
                turn.id,
                "hook",
                outcome="complete",
                detail="Checked",
                expected_revision=turn.revision,
            )

    with monkeypatch.context() as patch:
        patch.setattr(StoreTransaction, "update", update)
        with pytest.raises(RuntimeError, match="Core stopped here"):
            await reconcile()
    hook = await control.get(NativeHookExecution, "hook")
    assert hook.status == "interrupted"
    # A Core from before this rule left the hook settled and the turn waiting.
    await control.update(
        NativeHookExecution,
        "hook",
        {"status": "reconciled"},
        expected_revision=hook.revision,
    )
    settled = await reconcile()
    assert settled.request_snapshot["recovery"]["unknown_hook_execution_ids"] == []
    hook = await control.get(NativeHookExecution, "hook")
    assert hook.reconciliation["outcome"] == "complete"
