"""Restart, shutdown, callback and goal recovery keep durable work and keep goals moving."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

import nebula.v3.chat as chat_module
from nebula.v3.automation_runtime import ProcessResultsRequest, RunCommandRequest
from nebula.v3.chat import ChatCompletionRequest, ChatHistoryConflict, ChatService
from nebula.v3.chat_schedules import ChatScheduleService, ScheduleCreate
from nebula.v3.domain import (
    AutomationApprovalPolicy,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatSubagent,
    ChatTurn,
    ChatTurnStatus,
    CommandExecution,
    CommandExecutionStatus,
    Engagement,
    HarnessTurn,
    HarnessTurnOrigin,
    HarnessTurnStatus,
    ProviderProfile,
    RiskClass,
    ToolCall,
    ToolCallOrigin,
    ToolCallStatus,
    utc_now,
)
from nebula.v3.providers import ModelRequest
from nebula.v3.providers import ToolCall as ModelToolCall
from nebula.v3.storage import NebulaStore
from tests.v3.test_automation_runtime import runtime
from tests.v3.test_chat import FakeProvider, _profile


def _model_request() -> dict:
    return ModelRequest(
        model="model-a", messages=[{"role": "user", "content": "Continue."}]
    ).model_dump(mode="json")


async def _conversation(tmp_path, name: str = "recovery"):
    store = NebulaStore(tmp_path / f"{name}.db")
    engagement = await store.create(Engagement(name="Recovery"))
    profile = await store.create(_profile(local=True))
    session = await store.create(
        ChatSession(
            engagement_id=engagement.id,
            title="Recovery",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    return store, engagement, profile, session


async def _running_goal(store, engagement, session, **fields) -> ChatGoal:
    return await store.create(
        ChatGoal(
            engagement_id=engagement.id,
            session_id=session.id,
            objective="Keep going",
            completion_criteria=["done"],
            status=ChatGoalStatus.RUNNING,
            **fields,
        )
    )


async def _tool_call(
    store, turn, call_id, name, status, step, *, result=None, **fields
):
    return await store.create(
        ToolCall(
            id=call_id,
            engagement_id=turn.engagement_id,
            run_id=turn.id,
            origin=ToolCallOrigin.CHAT,
            chat_session_id=turn.session_id,
            chat_turn_id=turn.id,
            tool_name=name,
            status=status,
            risk_class=RiskClass.LOCAL_READ,
            arguments={"artifact_id": f"artifact-{step}"},
            result=result,
            started_at=utc_now(),
            metadata={
                "provider_call_id": f"provider-{step}",
                "provider_step": step,
                "budget_class": "artifact_query",
            },
            **fields,
        )
    )


def _entry(call: ToolCall, status: str, **fields) -> dict:
    return {
        "step": call.metadata["provider_step"],
        "model_call_id": call.metadata["provider_call_id"],
        "tool_call_id": call.id,
        "name": call.tool_name,
        "arguments": call.arguments,
        "budget_class": "artifact_query",
        "status": status,
        **fields,
    }


async def _turn_with_projected_reads(tmp_path):
    """A routing turn: two projected reads, one projected failure, and open calls."""

    store, engagement, profile, session = await _conversation(tmp_path)
    turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.ROUTING,
            tools_enabled=True,
            next_step=3,
            queued_at=utc_now(),
            request_snapshot={"model_request": _model_request(), "context_usage": {}},
        )
    )
    service = ChatService(store)
    projected = []
    for step, (name, status, entry_status) in enumerate(
        (
            ("tool_output.read", ToolCallStatus.COMPLETE, "complete"),
            ("tool_output.read", ToolCallStatus.COMPLETE, "complete"),
            ("workspace.read", ToolCallStatus.FAILED, "failed"),
        )
    ):
        # Core reads store their plain output, not a v2 receipt, so read
        # repair cannot adopt them; the projected step is their only record.
        call = await _tool_call(
            store,
            turn,
            f"read-{step}",
            name,
            status,
            step,
            result={"content": f"line {step} of the real output " * 40},
        )
        (await service.turn_ledger.append(turn.id, _entry(call, "running")))
        (
            await service.turn_ledger.append(
                turn.id,
                _entry(
                    call,
                    entry_status,
                    provider_result=f"real output {step}",
                    result_summary=f"read {step}",
                ),
            )
        )
        projected.append(call)
    command = await _tool_call(
        store, turn, "command-open", "run_command", ToolCallStatus.RUNNING, 3
    )
    (await service.turn_ledger.append(turn.id, _entry(command, "running")))
    read = await _tool_call(
        store, turn, "read-open", "tool_output.read", ToolCallStatus.RUNNING, 4
    )
    (await service.turn_ledger.append(turn.id, _entry(read, "running")))
    return store, session, turn, projected, command, read


async def test_restart_keeps_projected_results_and_marks_only_the_open_effect_unknown(
    tmp_path,
):
    store, session, turn, projected, command, read = await _turn_with_projected_reads(
        tmp_path
    )
    service = ChatService(store)
    before = {
        item["tool_call_id"]: item for item in (await service._turn_history(turn))
    }

    (await service.startup())

    interrupted = await store.get(ChatTurn, turn.id)
    recovery = interrupted.request_snapshot["recovery"]
    assert interrupted.status == ChatTurnStatus.INTERRUPTED
    assert recovery["unknown_tool_call_ids"] == [command.id]
    assert recovery["rerunnable_tool_call_ids"] == [read.id]

    async def prepare_resume(turn_id):
        return turn_id

    async def start_provider_turn(prepared, **_):
        return prepared

    service.prepare_resume = prepare_resume  # type: ignore[method-assign]
    service.start_provider_turn = start_provider_turn  # type: ignore[method-assign]
    assert (await service.resume_turns_stopped_by_core()) == [turn.id]

    recovered = await store.get(ChatTurn, turn.id)
    history = {
        item["tool_call_id"]: item for item in (await service._turn_history(recovered))
    }
    for call in projected:
        # The results saved before the restart stay the model's record.
        assert history[call.id] == before[call.id]
    assert history[command.id]["recovered_from_restart_unknown"] is True
    assert history[read.id]["recovered_from_restart_rerunnable"] is True
    recovery = recovered.request_snapshot["recovery"]
    assert recovery["auto_continued_unknown_tool_call_ids"] == [command.id]
    assert recovery["auto_rerunnable_tool_call_ids"] == [read.id]
    assert all(call.id not in recovery["automatic_note"] for call in projected)
    assert recovered.next_step == 5
    # The unknown command is refused on replay; the interrupted read is not.
    assert chat_module._replays_restart_unknown(
        list(history.values()),
        ModelToolCall(id="again", name="run_command", arguments=command.arguments),
    )
    assert not chat_module._replays_restart_unknown(
        list(history.values()),
        ModelToolCall(id="again", name="tool_output.read", arguments=read.arguments),
    )


async def test_recovery_of_an_old_snapshot_never_overwrites_a_projected_result(
    tmp_path,
):
    store, session, turn, projected, command, read = await _turn_with_projected_reads(
        tmp_path
    )
    service = ChatService(store)
    before = {
        item["tool_call_id"]: item for item in (await service._turn_history(turn))
    }
    # Snapshots written by earlier releases listed every call of the turn.
    (
        await store.update(
            ChatTurn,
            turn.id,
            {
                "status": ChatTurnStatus.INTERRUPTED,
                "request_snapshot": {
                    **turn.request_snapshot,
                    "recovery": {
                        "required": True,
                        "cause": "core_restart",
                        "unknown_tool_call_ids": [
                            *(call.id for call in projected),
                            command.id,
                            read.id,
                        ],
                        "unknown_hook_execution_ids": [],
                    },
                },
            },
            expected_revision=turn.revision,
        )
    )

    recovered = await service._auto_reconcile_restart_uncertainty(turn.id)

    history = {
        item["tool_call_id"]: item for item in (await service._turn_history(recovered))
    }
    for call in projected:
        assert history[call.id] == before[call.id]
    assert history[command.id]["recovered_from_restart_unknown"] is True
    assert history[read.id]["recovered_from_restart_rerunnable"] is True
    recovery = recovered.request_snapshot["recovery"]
    assert recovery["auto_continued_unknown_tool_call_ids"] == [command.id]
    assert recovery["auto_rerunnable_tool_call_ids"] == [read.id]


async def test_recovered_goal_turn_continues_the_goal(tmp_path):
    store, engagement, profile, session = await _conversation(tmp_path, "goal")
    goal = await _running_goal(store, engagement, session)
    turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            goal_id=goal.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.INTERRUPTED,
            error="Core stopped before this response completed. Core will resume it automatically.",
            request_snapshot={
                "model_request": _model_request(),
                "context_usage": {},
                "recovery": {
                    "required": True,
                    "cause": "core_shutdown",
                    "unknown_tool_call_ids": [],
                },
            },
        )
    )
    service = ChatService(
        store, provider_factory=lambda _: FakeProvider(profile.id, local=True)
    )
    continued: list = []

    async def scenario():
        await service.startup()
        original_start = service.start_provider_turn

        async def start(prepared, **kwargs):
            if prepared.turn.id != turn.id:
                # The goal's next turn; recorded instead of run.
                continued.append(prepared)
                return prepared.turn.id
            return await original_start(prepared, **kwargs)

        service.start_provider_turn = start  # type: ignore[method-assign]
        assert (await service.resume_turns_stopped_by_core()) == [turn.id]
        for _ in range(200):
            await asyncio.sleep(0.02)
            if continued:
                break
        await service.shutdown()

    (await scenario())

    assert (await store.get(ChatTurn, turn.id)).status == ChatTurnStatus.COMPLETE
    assert len(continued) == 1
    assert continued[0].turn.goal_id == goal.id
    assert continued[0].turn.id != turn.id


async def test_restart_starts_a_continuation_stopped_before_its_start(
    tmp_path, monkeypatch
):
    """Core stopped after saving a goal's next turn, before admitting it."""

    store, engagement, profile, session = await _conversation(tmp_path, "continued")
    goal = await _running_goal(store, engagement, session)
    finished = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            goal_id=goal.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.COMPLETE,
            request_snapshot={"model_request": _model_request()},
        )
    )

    def core() -> ChatService:
        return ChatService(
            store, provider_factory=lambda _: FakeProvider(profile.id, local=True)
        )

    service = core()
    inside = asyncio.Event()

    async def stopped(*_args, **_kwargs):
        inside.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "start_provider_turn", stopped)
    continuing = asyncio.create_task(
        service._continue_running_goal_after_turn(
            SimpleNamespace(turn=finished, source_request=None)
        )
    )
    await asyncio.wait_for(inside.wait(), 10)
    continuing.cancel()
    await asyncio.gather(continuing, return_exceptions=True)
    await service.shutdown()
    [saved] = [
        turn
        for turn in await store.list_session_entities(ChatTurn, session.id)
        if turn.id != finished.id
    ]

    restarted = core()
    await restarted.startup()
    async with asyncio.timeout(10):
        while (await store.get(ChatTurn, saved.id)).status != ChatTurnStatus.COMPLETE:
            await asyncio.sleep(0.01)
    await restarted.shutdown()


async def test_idle_running_goal_continues_after_two_idle_passes(tmp_path):
    store, engagement, profile, session = await _conversation(tmp_path, "idle-goal")
    goal = await _running_goal(store, engagement, session)
    (
        await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=session.id,
                goal_id=goal.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.COMPLETE,
                request_snapshot={"model_request": _model_request()},
            )
        )
    )
    service = ChatService(
        store, provider_factory=lambda _: FakeProvider(profile.id, local=True)
    )
    started: list = []

    async def start_provider_turn(prepared, **_):
        started.append(prepared)
        return prepared.turn.id

    service.start_provider_turn = start_provider_turn  # type: ignore[method-assign]

    first = await service.reconcile_idle_running_goals()
    second = await service.reconcile_idle_running_goals()

    # One pass may race a continuation still being prepared; two agree.
    assert first == []
    assert second == [goal.id]
    assert len(started) == 1
    assert started[0].turn.goal_id == goal.id
    assert (await store.get(ChatGoal, goal.id)).status == ChatGoalStatus.RUNNING


async def test_idle_running_goal_after_a_failed_turn_pauses_with_the_reason(tmp_path):
    store, engagement, profile, session = await _conversation(tmp_path, "failed-goal")
    goal = await _running_goal(store, engagement, session)
    (
        await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=session.id,
                goal_id=goal.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.FAILED,
                request_snapshot={"model_request": _model_request()},
            )
        )
    )
    service = ChatService(store)

    for _ in range(2):
        (await service.reconcile_idle_running_goals())

    paused = await store.get(ChatGoal, goal.id)
    assert paused.status == ChatGoalStatus.PAUSED
    assert "ended failed" in (paused.blocked_reason or "")


async def test_idle_goal_is_paused_while_a_recovery_scan_is_stuck(
    tmp_path, monkeypatch
):
    """A slow recovery tick scan cannot strand a running goal.

    The idle-goal pass ran after the recovery tick's scans in one loop; when
    a scan outlasted the loop's period, goals stayed running with nothing
    running for them. It now runs on its own task.
    """

    from nebula.v3.idle_goal_reconcile import run_idle_goal_reconcile

    store, engagement, profile, session = await _conversation(tmp_path, "starved")
    goal = await _running_goal(store, engagement, session)
    (
        await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=session.id,
                goal_id=goal.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.FAILED,
                request_snapshot={"model_request": _model_request()},
            )
        )
    )
    service = ChatService(store)
    scan_entered = asyncio.Event()

    async def stuck_scan():
        scan_entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "_reconcile_settled_callback_tool_calls", stuck_scan)

    async def no_harness_goals():
        return []

    harness = SimpleNamespace(reconcile_idle_running_goals=no_harness_goals)
    started = asyncio.Event()
    started.set()
    tick = asyncio.create_task(service.recovery_tick())
    goals = asyncio.create_task(
        run_idle_goal_reconcile(service, harness, started=started, period=0.01)
    )
    try:
        await asyncio.wait_for(scan_entered.wait(), 5)
        async with asyncio.timeout(5):
            while (await store.get(ChatGoal, goal.id)).status != ChatGoalStatus.PAUSED:
                await asyncio.sleep(0.01)
        assert not tick.done()
    finally:
        for task in (tick, goals):
            task.cancel()
        await asyncio.gather(tick, goals, return_exceptions=True)

    paused = await store.get(ChatGoal, goal.id)
    assert "ended failed" in (paused.blocked_reason or "")


async def test_goal_claim_no_live_turn_holds_is_released_and_reconciled(tmp_path):
    """A leaked claim no longer keeps a goal running with nothing running."""

    from nebula.v3.idle_goal_reconcile import LeakedGoalClaims, reconcile_idle_goals

    store, engagement, profile, leaked_chat = await _conversation(tmp_path, "leak")
    live_chat = await store.create(
        ChatSession(
            engagement_id=engagement.id,
            title="Live",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    goals = {}
    for chat, status in (
        (leaked_chat, ChatTurnStatus.FAILED),
        (live_chat, ChatTurnStatus.WAITING_APPROVAL),
    ):
        goal = await _running_goal(store, engagement, chat)
        turn = await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=chat.id,
                goal_id=goal.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=status,
                execution_owner_id="gone",
                execution_claim_id=f"claim-{chat.id}",
                execution_claimed_at=utc_now(),
                request_snapshot={"model_request": _model_request()},
            )
        )
        goals[chat.id] = await store.update(
            ChatGoal,
            goal.id,
            {
                "execution_owner_id": "gone",
                "execution_claim_id": f"claim-{chat.id}",
                "execution_claimed_at": utc_now(),
            },
            expected_revision=goal.revision,
        )
        assert turn.execution_claim_id == goals[chat.id].execution_claim_id
    service = ChatService(store)

    async def no_harness_goals():
        return []

    harness = SimpleNamespace(reconcile_idle_running_goals=no_harness_goals)
    claims = LeakedGoalClaims(store)
    for _ in range(4):
        await reconcile_idle_goals(service, harness, claims)

    leaked = await store.get(ChatGoal, goals[leaked_chat.id].id)
    assert leaked.status == ChatGoalStatus.PAUSED
    assert leaked.execution_claim_id is None
    assert "ended failed" in (leaked.blocked_reason or "")
    # A claim a live turn holds is left alone.
    live = await store.get(ChatGoal, goals[live_chat.id].id)
    assert live.status == ChatGoalStatus.RUNNING
    assert live.execution_claim_id == f"claim-{live_chat.id}"


async def test_idle_goal_pass_outcomes_are_counted_and_failures_recorded(
    tmp_path, monkeypatch
):
    """Reconcile outcomes are visible where production looks.

    Production records only errors, so a pass that skipped or acted left no
    trace and a pass that failed with a conflict was a dropped warning.
    """

    import nebula.v3.idle_goal_reconcile as reconcile_module
    from nebula.v3.storage import ConflictError

    store, engagement, profile, session = await _conversation(tmp_path, "counted")
    goal = await _running_goal(store, engagement, session)
    (
        await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=session.id,
                goal_id=goal.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.FAILED,
                request_snapshot={"model_request": _model_request()},
            )
        )
    )
    service = ChatService(store)

    async def one_harness_goal_acted():
        return ["harness-goal"]

    harness = SimpleNamespace(reconcile_idle_running_goals=one_harness_goal_acted)
    for _ in range(2):
        await reconcile_module.reconcile_idle_goals(service, harness)

    counts = {
        item["operation"]: item["count"]
        for item in store.database.performance.snapshot()["operations"]
    }
    assert counts["goal_reconcile.pass"] == 2
    assert counts["goal_reconcile.provider.awaiting_second_pass"] == 1
    assert counts["goal_reconcile.provider.paused"] == 1
    assert counts["goal_reconcile.harness.acted"] == 2

    failures: list[tuple[str, bool]] = []

    def recording(feature, event_code, message, exception, **kwargs):
        failures.append((event_code, kwargs.get("operation_failed", False)))

    async def conflicting():
        raise ConflictError("subagent descendant chain is invalid")

    monkeypatch.setattr(reconcile_module, "record_caught_exception", recording)
    monkeypatch.setattr(service, "reconcile_idle_running_goals", conflicting)
    await reconcile_module.reconcile_idle_goals(service, harness)
    assert failures == [("chat.goal_recovery_tick_failed", True)]


async def test_running_goal_waiting_for_a_subagent_is_left_running(tmp_path):
    store, engagement, profile, session = await _conversation(tmp_path, "child-goal")
    goal = await _running_goal(store, engagement, session)
    parent = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            goal_id=goal.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.COMPLETE,
            request_snapshot={"model_request": _model_request()},
        )
    )
    (
        await store.create(
            ChatSubagent(
                engagement_id=engagement.id,
                parent_session_id=session.id,
                parent_turn_id=parent.id,
                child_session_id="child-session",
                name="worker",
                task="work",
            )
        )
    )
    service = ChatService(store)

    async def start_provider_turn(prepared, **_):
        pytest.fail("dispatched")

    service.start_provider_turn = start_provider_turn  # type: ignore[method-assign]

    for _ in range(3):
        assert (await service.reconcile_idle_running_goals()) == []

    assert (await store.get(ChatGoal, goal.id)).status == ChatGoalStatus.RUNNING


async def test_failed_parent_resume_pauses_its_goal(tmp_path):
    store, engagement, profile, session = await _conversation(tmp_path, "parent-resume")
    goal = await _running_goal(store, engagement, session)
    turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            goal_id=goal.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.WAITING_CALLBACK,
            request_snapshot={"model_request": _model_request()},
        )
    )
    service = ChatService(store)

    (
        await service.subagents._fail_unresumable(
            turn,
            ChatHistoryConflict(
                "automation runtime or scope changed while the response was paused"
            ),
        )
    )

    assert (await store.get(ChatTurn, turn.id)).status == ChatTurnStatus.FAILED
    paused = await store.get(ChatGoal, goal.id)
    assert paused.status == ChatGoalStatus.PAUSED
    assert "could not resume" in (paused.blocked_reason or "")


async def _callback_wait(tmp_path, manager, store, engagement):
    """A provider turn waiting for a running background command's callback."""

    manager.callback_origin = "http://10.0.0.8:8765"
    policy = await manager.project_policy(engagement.id)
    await manager.update_project_policy(
        engagement.id,
        approval_policy=AutomationApprovalPolicy.NEVER,
        network_enabled=True,
        runner_profile_id="runner",
        max_timeout_ms=30_000,
        expected_revision=policy.revision,
    )
    profile = await store.create(
        ProviderProfile(
            id="p",
            name="Local",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
            metadata={"default_model": "model-a"},
        )
    )
    chat = ChatService(
        store,
        artifact_store=manager.artifact_store,
        provider_factory=lambda _: FakeProvider(profile.id, local=True),
        workspace_resolver=lambda _: tmp_path / "w" / engagement.id,
    )
    session = await store.create(
        ChatSession(
            id="s",
            engagement_id=engagement.id,
            title="x",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    turn = await store.create(
        ChatTurn(
            id="t",
            engagement_id=engagement.id,
            session_id=session.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.WAITING_CALLBACK,
            request_snapshot={"model_request": {"model": "model-a", "messages": []}},
        )
    )
    call = await store.create(
        ToolCall(
            id="c",
            engagement_id=engagement.id,
            run_id=turn.id,
            origin=ToolCallOrigin.CHAT,
            chat_session_id=session.id,
            chat_turn_id=turn.id,
            tool_name="run_command",
            status=ToolCallStatus.RUNNING,
            risk_class=RiskClass.NETWORK_ACTION,
            arguments={"command": "wait-forever", "background": True},
            started_at=utc_now(),
        )
    )
    return chat, turn, call


async def _start_background(manager, engagement, turn, call):
    started = await manager.run_command(
        engagement_id=engagement.id,
        owner_kind="chat",
        owner_id=turn.session_id,
        request=RunCommandRequest(command="wait-forever", background=True),
        tool_call_id=call.id,
        chat_session_id=turn.session_id,
        chat_turn_id=turn.id,
    )
    return started


async def _park_on_callback(store, turn, call, started) -> None:
    (
        await store.update(
            ChatTurn,
            turn.id,
            {
                "tool_history": [
                    {
                        "step": 0,
                        "model_call_id": "m",
                        "tool_call_id": call.id,
                        "name": "run_command",
                        "status": "waiting_callback",
                        "process_id": started.process_id,
                        "results_url": started.results_url,
                        "arguments": {"command": "wait-forever", "background": True},
                    }
                ]
            },
            expected_revision=(await store.get(ChatTurn, turn.id)).revision,
        )
    )


async def test_core_shutdown_interrupts_background_commands_without_waking_owners(
    tmp_path,
):
    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        manager.callback_origin = "http://10.0.0.8:8765"
        policy = await manager.project_policy(engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=True,
                runner_profile_id="runner",
                max_timeout_ms=30_000,
                expected_revision=policy.revision,
            )
        )
        notified: list[str] = []
        manager.bind_process_terminal_observer(notified.append)
        started = await manager.run_command(
            engagement_id=engagement.id,
            owner_kind="chat",
            owner_id="s",
            request=RunCommandRequest(command="wait-forever", background=True),
            tool_call_id="tool-1",
            chat_session_id="s",
            chat_turn_id="t",
        )
        await manager.shutdown()
        execution = await store.get(
            CommandExecution, manager._execution_id(started.process_id)
        )
        # The state a crash leaves after the next startup; nobody is woken
        # while Core tears down.
        assert execution.status == CommandExecutionStatus.INTERRUPTED
        assert notified == []

    (await scenario())


@pytest.mark.parametrize("stop", ["graceful", "crash"])
async def test_interrupted_callback_producer_releases_the_wait_as_unknown(
    tmp_path, stop
):
    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        chat, turn, call = await _callback_wait(tmp_path, manager, store, engagement)
        started = await _start_background(manager, engagement, turn, call)
        (await _park_on_callback(store, turn, call, started))
        execution_id = manager._execution_id(started.process_id)
        if stop == "graceful":
            await manager.shutdown()
        else:
            # What AutomationRuntimeManager.startup() writes after a crash.
            execution = await store.get(CommandExecution, execution_id)
            (
                await store.update(
                    CommandExecution,
                    execution.id,
                    {
                        "status": "interrupted",
                        "completed_at": utc_now(),
                        "error": "Core restarted before the process completed",
                    },
                    expected_revision=execution.revision,
                )
            )

        async def prepared(turn_id):
            return turn_id

        async def started_turn(prepared, **_):
            return prepared

        chat.prepare_resume = prepared  # type: ignore[method-assign]
        chat.start_provider_turn = started_turn  # type: ignore[method-assign]

        passes = [(await chat.reconcile_waiting_callbacks()) for _ in range(3)]

        assert passes == [[turn.id], [], []]
        latest = await store.get(ChatTurn, turn.id)
        assert latest.status == ChatTurnStatus.ROUTING
        settled = await store.get(ToolCall, call.id)
        assert settled.status == ToolCallStatus.FAILED
        assert isinstance(settled.result, dict)
        assert settled.result["category"] == "missing_callback"
        assert settled.result["side_effects"] == "unknown"
        assert settled.result["retry_safe"] is False
        assert (await chat._turn_history(latest))[-1]["status"] == "failed"

        # A receipt that still arrives attaches to the settled call only.
        (
            await manager.accept_results(
                started.process_id,
                started.results_api_key,
                ProcessResultsRequest(status="complete", summary="late"),
            )
        )
        assert (await chat.continue_after_tool_callback(started.process_id)) is None
        late = await store.get(ToolCall, call.id)
        assert late.status == ToolCallStatus.FAILED
        assert late.metadata["late_callback_receipt"]["summary"] == "late"
        assert (await store.get(ChatTurn, turn.id)).revision == latest.revision
        await chat.shutdown()

    (await scenario())


@pytest.mark.parametrize("failing", ["prepare", "start"])
async def test_a_callback_wait_that_cannot_resume_is_retried_without_a_restart(
    tmp_path, failing
):
    """A provider that is off when the command ends must not strand the chat."""

    manager, store, _artifacts, engagement, sessions = await runtime(tmp_path)
    chat, turn, call = await _callback_wait(tmp_path, manager, store, engagement)
    started = await _start_background(manager, engagement, turn, call)
    (await _park_on_callback(store, turn, call, started))
    await manager.shutdown()
    broken = True
    resumed: list[str] = []
    profile = await store.get(ProviderProfile, "p")
    if failing == "prepare":
        await store.update(
            ProviderProfile,
            profile.id,
            {"enabled": False},
            expected_revision=profile.revision,
        )

    async def start(prepared, **_kwargs):
        if failing == "start" and broken:
            raise RuntimeError("the admission row could not be saved")
        resumed.append(prepared.turn.id)
        return prepared.turn.id

    chat.start_provider_turn = start  # type: ignore[method-assign]
    await chat.recovery_tick()
    assert resumed == []
    assert (await store.get(ChatTurn, turn.id)).status == (
        ChatTurnStatus.WAITING_CALLBACK
        if failing == "prepare"
        else ChatTurnStatus.INTERRUPTED
    )

    broken = False
    if failing == "prepare":
        profile = await store.get(ProviderProfile, profile.id)
        await store.update(
            ProviderProfile,
            profile.id,
            {"enabled": True},
            expected_revision=profile.revision,
        )
    await chat.recovery_tick()

    assert resumed == [turn.id]
    latest = await store.get(ChatTurn, turn.id)
    assert latest.status == ChatTurnStatus.ROUTING
    # One command ran, and its unknown outcome is what the model reads.
    assert sum(len(item.processes) for item in sessions) == 1
    [entry] = await chat._turn_history(latest)
    assert entry["status"] == "failed"
    settled = await store.get(ToolCall, call.id)
    assert settled.result is not None
    assert settled.result["side_effects"] == "unknown"
    await chat.shutdown()


class _BlockingProvider(FakeProvider):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entered = asyncio.Event()

    async def complete(self, request):
        if request.metadata.get("operation") == "conversation_naming":
            return await super().complete(request)
        self.entered.set()
        await asyncio.Event().wait()


async def test_core_shutdown_parks_a_complete_driven_turn_for_recovery(tmp_path):
    async def scenario():
        store, engagement, profile, session = await _conversation(tmp_path, "complete")
        provider = _BlockingProvider(profile.id, local=True)
        service = ChatService(store, provider_factory=lambda _: provider)
        prepared = await service.prepare_async(
            ChatCompletionRequest(
                provider_id=profile.id,
                engagement_id=engagement.id,
                session_id=session.id,
                model="model-a",
                messages=[{"role": "user", "content": "hi"}],
                include_knowledge=False,
                stream=True,
            )
        )
        task = asyncio.create_task(service.complete(prepared))
        await asyncio.wait_for(provider.entered.wait(), 5)
        # Core's stop order cancels the caller before provider chat shuts down.
        task.cancel()
        await service.shutdown()
        await asyncio.gather(task, return_exceptions=True)
        turn = await store.get(ChatTurn, prepared.turn.id)
        assert turn.status == ChatTurnStatus.INTERRUPTED
        assert turn.request_snapshot["recovery"]["cause"] == "core_shutdown"

    (await scenario())


async def test_operator_stop_terminates_the_background_command_holding_its_callback(
    tmp_path,
):
    async def scenario():
        manager, store, _artifacts, engagement, _sessions = await runtime(tmp_path)
        chat, turn, call = await _callback_wait(tmp_path, manager, store, engagement)
        chat.automation_tool_platform = SimpleNamespace(manager=manager)  # type: ignore[assignment]
        # Core binds the chat's coroutine wake as the terminal observer, and
        # finalization awaits it. Stopping waits for that finalization, so the
        # wake must see the cancelled turn and return rather than block it.
        manager.bind_process_terminal_observer(chat.continue_after_tool_callback)
        started = await _start_background(manager, engagement, turn, call)
        (await _park_on_callback(store, turn, call, started))

        stopped = await asyncio.wait_for(chat.stop_provider_turn(turn.id), timeout=60)

        assert stopped.status == ChatTurnStatus.CANCELLED
        assert not chat.has_active_provider_turn(turn.id)
        assert (await store.get(ToolCall, call.id)).status == ToolCallStatus.CANCELLED
        execution = await store.get(
            CommandExecution, manager._execution_id(started.process_id)
        )
        assert execution.status == CommandExecutionStatus.CANCELLED
        await manager.shutdown()
        await chat.shutdown()

    (await scenario())


async def test_approved_call_whose_turn_ended_is_settled_without_running(tmp_path):
    store, engagement, profile, session = await _conversation(tmp_path, "approved")
    chat_turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            backend="harness",
            harness_turn_id="harness-turn",
            model="model-a",
            status=ChatTurnStatus.COMPLETE,
        )
    )
    (
        await store.create(
            HarnessTurn(
                id="harness-turn",
                engagement_id=engagement.id,
                harness_session_id="harness-session",
                origin=HarnessTurnOrigin.CHAT,
                chat_session_id=session.id,
                chat_turn_id=chat_turn.id,
                status=HarnessTurnStatus.COMPLETE,
                prompt="work",
            )
        )
    )
    live_turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.WAITING_APPROVAL,
        )
    )

    async def approved(call_id: str, owner: ChatTurn, *, age: timedelta, **metadata):
        changed = utc_now() - age
        return await store.create(
            ToolCall(
                id=call_id,
                created_at=changed,
                updated_at=changed,
                engagement_id=engagement.id,
                run_id=owner.id,
                origin=ToolCallOrigin.CHAT,
                chat_session_id=session.id,
                chat_turn_id=owner.id,
                tool_name="session/request_permission",
                status=ToolCallStatus.APPROVED,
                risk_class=RiskClass.NETWORK_ACTION,
                metadata=metadata,
            )
        )

    hours = timedelta(hours=7)
    stale = await approved(
        "stale", chat_turn, age=hours, harness_turn_id="harness-turn"
    )
    fresh = await approved(
        "fresh", chat_turn, age=timedelta(seconds=5), harness_turn_id="harness-turn"
    )
    live = await approved("live", live_turn, age=hours)
    service = ChatService(store)

    assert (await service.reconcile_stale_approved_tool_calls()) == [stale.id]
    assert (await service.reconcile_stale_approved_tool_calls()) == []

    settled = await store.get(ToolCall, stale.id)
    assert settled.status == ToolCallStatus.CANCELLED
    evidence = settled.metadata["settled_without_start"]
    assert evidence["effect"] == "unknown"
    assert evidence["owners"] == {
        f"chat_turn:{chat_turn.id}": "complete",
        "harness_turn:harness-turn": "complete",
    }
    assert (await store.get(ToolCall, fresh.id)).status == ToolCallStatus.APPROVED
    assert (await store.get(ToolCall, live.id)).status == ToolCallStatus.APPROVED


async def test_recovery_tick_reads_only_turns_that_can_need_recovery(
    tmp_path, monkeypatch
):
    store, engagement, profile, session = await _conversation(tmp_path, "tick")
    service = ChatService(store)
    for index in range(12):
        settled = await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=session.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.COMPLETE,
                tools_enabled=True,
                queued_at=utc_now(),
            )
        )
        (
            await service.turn_ledger.append(
                settled.id,
                {
                    "step": 0,
                    "model_call_id": f"m-{index}",
                    "tool_call_id": f"done-{index}",
                    "name": "tool_output.read",
                    "status": "complete",
                    "provider_result": "x" * 4_000,
                },
            )
        )
    # A settled turn whose call Core never closed (a restart-unknown effect)
    # is read once, then not again until it changes.
    leftover = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.COMPLETE,
            tools_enabled=True,
            queued_at=utc_now(),
        )
    )
    (
        await _tool_call(
            store, leftover, "leftover", "run_command", ToolCallStatus.RUNNING, 0
        )
    )
    waiting = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.WAITING_CALLBACK,
            tools_enabled=True,
            queued_at=utc_now(),
        )
    )
    (
        await service.turn_ledger.append(
            waiting.id,
            {
                "step": 0,
                "model_call_id": "m-wait",
                "tool_call_id": "wait",
                "name": "run_command",
                "status": "waiting_callback",
                "process_id": "process-still-running",
            },
        )
    )
    histories: list[str] = []
    scans: list[dict] = []
    read_history = service.turn_ledger.history
    find_entities = store.find_entities
    iter_readable_entities = store.iter_readable_entities

    async def history(turn):
        histories.append(turn.id)
        return await read_history(turn)

    async def find(model, filters, **kwargs):
        if model is ChatTurn:
            scans.append(filters)
        return await find_entities(model, filters, **kwargs)

    def find_readable(model, filters=None, **kwargs):
        # Recovery scans skip unreadable rows; they filter in SQL the same way.
        if model is ChatTurn:
            scans.append(filters)
        return iter_readable_entities(model, filters, **kwargs)

    async def full_scan(model, *args, **kwargs):
        if model is ChatTurn:
            pytest.fail("the recovery tick paged every chat turn")
        return await NebulaStore.list_entities(store, model, *args, **kwargs)

    monkeypatch.setattr(service.turn_ledger, "history", history)
    monkeypatch.setattr(store, "find_entities", find)
    monkeypatch.setattr(store, "iter_readable_entities", find_readable)
    monkeypatch.setattr(store, "list_entities", full_scan)

    async def ticks():
        await service.recovery_tick()
        await service.recovery_tick()

    (await ticks())

    assert sorted(set(histories)) == sorted({waiting.id, leftover.id})
    assert histories.count(leftover.id) == 1
    assert scans and all(filters for filters in scans)


async def test_settled_callback_scan_skips_unchanged_turns_without_hydrating_them(
    tmp_path, monkeypatch
):
    """A settled turn's leftover running calls cost an indexed read per pass.

    Thousands of such turns were each fully read on every 15 s pass, so the
    pass outlasted its period and starved the idle-goal reconcile after it.
    """

    store, engagement, profile, session = await _conversation(tmp_path, "scan")
    service = ChatService(store)
    settled = []
    for index in range(3):
        turn = await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=session.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.COMPLETE,
                tools_enabled=True,
                queued_at=utc_now(),
            )
        )
        (
            await _tool_call(
                store, turn, f"left-{index}", "run_command", ToolCallStatus.RUNNING, 0
            )
        )
        settled.append(turn)
    hydrated: list[str] = []
    get = store.get

    async def counting_get(model, entity_id):
        if model is ChatTurn:
            hydrated.append(entity_id)
        return await get(model, entity_id)

    monkeypatch.setattr(store, "get", counting_get)

    await service._reconcile_settled_callback_tool_calls()
    assert sorted(hydrated) == sorted(turn.id for turn in settled)

    hydrated.clear()
    await service._reconcile_settled_callback_tool_calls()
    assert hydrated == []

    # A turn that changes is read again.
    changed = await store.update(
        ChatTurn,
        settled[0].id,
        {"error": "edited"},
        expected_revision=settled[0].revision,
    )
    await service._reconcile_settled_callback_tool_calls()
    assert hydrated == [changed.id]


async def test_due_schedule_is_dispatched_without_holding_the_recovery_tick(tmp_path):
    async def scenario():
        store, engagement, profile, session = await _conversation(tmp_path, "schedule")
        (await _running_goal(store, engagement, session))
        schedule = await ChatScheduleService(store).create(
            session.id, ScheduleCreate(interval_seconds=3_600)
        )
        (
            await store.update(
                type(schedule),
                schedule.id,
                {"next_run_at": utc_now() - timedelta(seconds=1)},
                expected_revision=schedule.revision,
            )
        )
        provider = _BlockingProvider(profile.id, local=True)
        service = ChatService(store, provider_factory=lambda _: provider)

        await asyncio.wait_for(service.fire_due_schedules(), 5)
        await asyncio.wait_for(provider.entered.wait(), 5)

        latest = await ChatScheduleService(store).get(session.id)
        assert latest.last_status == "started"
        assert latest.last_turn_id is not None
        assert service.has_active_provider_turn(latest.last_turn_id)
        # The tick is free for restart and callback recovery meanwhile.
        await asyncio.wait_for(service.recovery_tick(), 5)
        await service.stop_provider_turn(latest.last_turn_id)
        await asyncio.sleep(0)
        assert (
            await ChatScheduleService(store).get(session.id)
        ).last_status == "cancelled"
        await service.shutdown()

    (await scenario())


async def test_foreground_command_cancelled_while_core_stops_is_interrupted(
    tmp_path, monkeypatch
):
    """Owners cancel foreground commands before the runtime itself shuts down.

    A command cancelled once Core began stopping ends interrupted, the state
    a crash leaves; the same cancellation while Core runs stays an operator or
    caller decision.
    """

    async def scenario():
        manager, store, _, engagement, _ = await runtime(tmp_path)
        # Since 64e0379 Host commands are held without a memory-runner/v1
        # agent; only chat owners in an operator-allowed project may run them.
        monkeypatch.setenv("NEBULA_TEMP_UNMANAGED_COMMAND_PROJECT_IDS", engagement.id)
        (
            await manager.update_project_policy(
                engagement.id,
                execution_mode="host",
                host_access_acknowledged=True,
                approval_policy=AutomationApprovalPolicy.NEVER,
                network_enabled=False,
                runner_profile_id=None,
                max_timeout_ms=60_000,
            )
        )

        async def cancelled_status(owner_id: str) -> CommandExecutionStatus:
            command = asyncio.create_task(
                manager.run_command(
                    engagement_id=engagement.id,
                    owner_kind="chat",
                    owner_id=owner_id,
                    request=RunCommandRequest(command="sleep 5"),
                )
            )
            for _ in range(200):
                running = await store.find_entities(
                    CommandExecution, {"metadata.owner_id": owner_id}
                )
                if running:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)
            command.cancel()
            with pytest.raises(asyncio.CancelledError):
                await command
            (execution,) = await store.find_entities(
                CommandExecution, {"metadata.owner_id": owner_id}
            )
            for _ in range(200):
                execution = await store.get(CommandExecution, execution.id)
                if execution.status != CommandExecutionStatus.RUNNING:
                    break
                await asyncio.sleep(0.01)
            return execution.status

        assert await cancelled_status("before-stop") == CommandExecutionStatus.CANCELLED
        manager.begin_stopping()
        assert (
            await cancelled_status("during-stop") == CommandExecutionStatus.INTERRUPTED
        )
        await manager.shutdown()

    (await scenario())


async def test_idle_goal_reconciler_does_not_count_idle_time_as_active(tmp_path):
    store, engagement, profile, session = await _conversation(tmp_path, "idle-time")
    idle_since = utc_now() - timedelta(hours=2)
    goal = await _running_goal(
        store, engagement, session, elapsed_seconds=30, active_since=None
    )
    (
        await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=session.id,
                goal_id=goal.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.FAILED,
                created_at=idle_since,
                updated_at=idle_since,
                request_snapshot={"model_request": _model_request()},
            )
        )
    )
    service = ChatService(store)

    for _ in range(2):
        (await service.reconcile_idle_running_goals())

    paused = await store.get(ChatGoal, goal.id)
    assert paused.status == ChatGoalStatus.PAUSED
    # Two idle hours with nothing running were not charged as active time.
    assert paused.elapsed_seconds == pytest.approx(30, abs=1)


pytestmark = pytest.mark.anyio


def _intent_only_entry(step: int, call_id: str, name: str) -> dict:
    """A started step whose ToolCall the broker never created before a crash."""

    return {
        "step": step,
        "model_call_id": f"provider-{step}",
        "tool_call_id": call_id,
        "name": name,
        "arguments": {"command": f"step {step}"},
        "budget_class": "execution",
        "status": "running",
    }


async def test_restart_settles_a_started_step_that_has_no_tool_call(tmp_path):
    store, engagement, profile, session = await _conversation(tmp_path)
    turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.ROUTING,
            tools_enabled=True,
            next_step=2,
            queued_at=utc_now(),
            request_snapshot={"model_request": _model_request(), "context_usage": {}},
        )
    )
    service = ChatService(store)
    command = _intent_only_entry(0, "command-intent-only", "run_command")
    read = _intent_only_entry(1, "read-intent-only", "tool_output.read")
    for entry in (command, read):
        (await service.turn_ledger.append(turn.id, entry))

    (await service.startup())

    interrupted = await store.get(ChatTurn, turn.id)
    assert interrupted.status == ChatTurnStatus.INTERRUPTED

    async def prepare_resume(turn_id):
        return turn_id

    async def start_provider_turn(prepared, **_):
        return prepared

    service.prepare_resume = prepare_resume  # type: ignore[method-assign]
    service.start_provider_turn = start_provider_turn  # type: ignore[method-assign]
    assert (await service.resume_turns_stopped_by_core()) == [turn.id]

    recovered = await store.get(ChatTurn, turn.id)
    history = {
        item["tool_call_id"]: item for item in (await service._turn_history(recovered))
    }
    # Neither step is left running for the rest of the turn.
    assert {item["status"] for item in history.values()} == {"failed"}
    assert history[command["tool_call_id"]]["recovered_from_restart_unknown"] is True
    assert history[read["tool_call_id"]]["recovered_from_restart_rerunnable"] is True
    recovery = recovered.request_snapshot["recovery"]
    assert recovery["auto_continued_unknown_tool_call_ids"] == [command["tool_call_id"]]
    assert recovery["auto_rerunnable_tool_call_ids"] == [read["tool_call_id"]]
    assert chat_module._replays_restart_unknown(
        list(history.values()),
        ModelToolCall(id="again", name="run_command", arguments=command["arguments"]),
    )
    # A second pass finds nothing left to settle.
    again = await service._auto_reconcile_restart_uncertainty(turn.id)
    assert again.ledger_sequence == recovered.ledger_sequence


async def test_checkpoint_folds_a_step_left_running_as_outcome_unknown(tmp_path):
    store, engagement, profile, session = await _conversation(tmp_path)
    turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=session.id,
            provider_profile_id=profile.id,
            model="model-a",
            status=ChatTurnStatus.ROUTING,
            tools_enabled=True,
            next_step=2,
            request_snapshot={"model_request": _model_request(), "context_usage": {}},
        )
    )
    service = ChatService(store)
    (
        await service.turn_ledger.append(
            turn.id, _intent_only_entry(0, "left-running", "run_command")
        )
    )
    (
        await service.turn_ledger.append(
            turn.id,
            {
                **_intent_only_entry(1, "later", "run_command"),
                "status": "complete",
                "result_summary": "done",
            },
        )
    )

    # Folding a running step with no problem or summary used to raise
    # KeyError('problem') and fail the whole turn.
    checkpoint, replayed = await service.turn_ledger.compacted_history(
        turn, advance=True, recent_groups=0
    )

    assert checkpoint is not None and replayed == []
    fields = checkpoint.summary["step_fields"]
    receipt = checkpoint.summary["steps"][0]
    failure = receipt[fields.index("failure")]
    assert failure["category"] == "outcome_unknown"
    assert failure["retry_safe"] is False
    assert "problem" not in failure
