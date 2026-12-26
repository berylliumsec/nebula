"""A harness turn or an answer that was saved and then never acted on.

``prepare_chat`` saves the turn and ``start_chat_turn`` runs it. Whatever ends
in between, the turn may not stay queued: it would hold its conversation, its
goal and a project handoff until Core restarts.
"""

import asyncio

import pytest

from nebula.v3 import browser_companion_tools, harnesses
from nebula.v3.chat import ChatCompletionRequest
from nebula.v3.chat_queue import ChatQueueService, QueueWrite
from nebula.v3.domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    ChatGoal,
    ChatGoalStatus,
    ChatTurn,
    ChatTurnStatus,
    HarnessInteraction,
    HarnessInteractionKind,
    HarnessSession,
    HarnessTurn,
    HarnessTurnStatus,
    RiskClass,
    RunBudget,
    RunStatus,
    utc_now,
)
from nebula.v3.harnesses import (
    HarnessEvent,
    HarnessInteractionRequest,
    HarnessRuntimeService,
)
from nebula.v3.storage import RevisionConflict
from nebula.v3.credentials import CredentialStore
from tests.v3.test_approval_continuation import fixture as approval_fixture
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_harness_provider_subagents import (
    _mission_end,
    _mission_waiting_for_its_subagent,
    _restart_core,
)
from tests.v3.test_harnesses import _runtime

pytestmark = pytest.mark.anyio


async def _prepare(runtime, project, profile, *, chat_id=None):
    return await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="Hello",
        chat_session_id=chat_id,
        harness_session_id=None,
        mcp_server_ids=[],
        include_knowledge=False,
    )


async def _until(check, timeout=10):
    async with asyncio.timeout(timeout):
        while not await check():
            await asyncio.sleep(0.01)


async def _closed(store, runtime, turn_id):
    """The turn has ended with its chat turn, and its conversation is free."""

    async def ended():
        turn = await store.get(HarnessTurn, turn_id)
        return (
            turn.status == HarnessTurnStatus.INTERRUPTED
            and (await store.get(ChatTurn, turn.chat_turn_id)).status
            == ChatTurnStatus.INTERRUPTED
        )

    await _until(ended)
    turn = await store.get(HarnessTurn, turn_id)
    await runtime._assert_chat_turn_available(turn.chat_session_id)
    assert await runtime.handoff_blockers(turn.engagement_id) == {}


async def _only_turn(store):
    (turn,) = await store.list_entities(HarnessTurn)
    return turn


@pytest.mark.parametrize("cancelled", [True, False])
async def test_a_caller_that_ends_before_the_start_closes_its_turn(tmp_path, cancelled):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    saved = asyncio.Event()

    async def caller():
        await _prepare(runtime, project, profile)
        saved.set()
        if not cancelled:
            raise RuntimeError("the attached browser is gone")
        await asyncio.Event().wait()

    task = asyncio.create_task(caller())
    await asyncio.wait_for(saved.wait(), 10)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await _closed(store, runtime, (await _only_turn(store)).id)
    await runtime.shutdown()


async def test_the_close_is_repeated_until_the_database_answers(tmp_path, monkeypatch):
    monkeypatch.setattr("nebula.v3.harnesses.UNSTARTED_CLOSE_RETRY_SECONDS", 0.01)
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    interrupt = runtime._interrupt_owner
    attempts = []

    async def fails_once(turn):
        attempts.append(turn.id)
        if len(attempts) == 1:
            raise OSError("database is away")
        await interrupt(turn)

    monkeypatch.setattr(runtime, "_interrupt_owner", fails_once)
    await asyncio.create_task(_prepare(runtime, project, profile))
    await _closed(store, runtime, (await _only_turn(store)).id)
    await runtime.shutdown()


async def test_a_failure_after_the_turn_was_saved_closes_it(tmp_path, monkeypatch):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)

    revise = harnesses.revise_latest

    async def fails(database, *args, **kwargs):
        if await store.list_entities(HarnessTurn):
            raise OSError("database is away")
        return await revise(database, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(harnesses, "revise_latest", fails)
        with pytest.raises(OSError):
            await _prepare(runtime, project, profile)
        turn = await _only_turn(store)
    await _closed(store, runtime, turn.id)
    await runtime.shutdown()


async def test_a_run_that_fails_before_it_connects_closes_its_turn(tmp_path):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    _, _, turn = await _prepare(runtime, project, profile)

    class BrokenGate:
        async def wait(self, *_args, **_kwargs):
            raise OSError("host load is unreadable")

    runtime.host_load = BrokenGate()
    task = await runtime.start_chat_turn(turn.id)
    await asyncio.gather(task, return_exceptions=True)
    await _closed(store, runtime, turn.id)
    runtime.host_load = None
    await runtime.shutdown()


async def test_a_concurrent_session_write_does_not_stop_the_start(
    tmp_path, monkeypatch
):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    _, _, turn = await _prepare(runtime, project, profile)
    update = store.update
    raced = []

    async def attached(*_args):
        return "browser"

    async def loses_once(model, entity_id, changes, **kwargs):
        if model is HarnessSession and not raced:
            raced.append(entity_id)
            await update(model, entity_id, {"last_activity_at": utc_now()})
        return await update(model, entity_id, changes, **kwargs)

    monkeypatch.setattr(browser_companion_tools, "attached_session", attached)
    monkeypatch.setattr(store, "update", loses_once)
    await (await runtime.start_chat_turn(turn.id))
    assert raced
    assert (await store.get(HarnessTurn, turn.id)).status == HarnessTurnStatus.COMPLETE
    await runtime.shutdown()


async def _follow_up(tmp_path):
    store, project, profile, _, adapter, runtime = await _runtime(tmp_path)
    chat, _, first = await _prepare(runtime, project, profile)
    await (await runtime.start_chat_turn(first.id))
    service = ChatQueueService(store, None, runtime)
    queue = await service.write(
        chat.id,
        QueueWrite(
            action="enqueue",
            expected_revision=0,
            idempotency_key="next",
            request=ChatCompletionRequest(
                backend="harness",
                harness_profile_id=profile.id,
                engagement_id=project.id,
                session_id=chat.id,
                model=chat.model,
                messages=[{"role": "user", "content": "Next"}],
                include_knowledge=False,
            ),
        ),
    )
    return store, chat, adapter, runtime, service, queue


async def test_a_follow_up_that_cannot_start_frees_its_conversation(
    tmp_path, monkeypatch
):
    store, chat, _, runtime, service, queue = await _follow_up(tmp_path)

    async def unavailable(*_args):
        raise ValueError("the browser is gone")

    monkeypatch.setattr(browser_companion_tools, "attached_session", unavailable)
    await service.step(queue)
    (item,) = (await service.get(chat.id)).items
    assert item["status"] == "needs_review"
    await _closed(store, runtime, item["harness_turn_id"])
    await runtime.shutdown()


async def test_a_first_read_that_fails_closes_the_turn(tmp_path, monkeypatch):
    """The follow-up worker catches the failure and lives on."""

    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    chat, _, turn = await _prepare(runtime, project, profile)
    get = store.get
    failed = []

    async def away_once(model, identity, *args, **kwargs):
        if model is HarnessTurn and not failed:
            failed.append(identity)
            raise OSError("the database is away")
        return await get(model, identity, *args, **kwargs)

    monkeypatch.setattr(store, "get", away_once)
    with pytest.raises(OSError):
        await runtime.start_chat_turn(turn.id)
    await _closed(store, runtime, turn.id)
    assert not await runtime.handoff_blockers(project.id)
    await runtime.shutdown()


async def test_a_goal_turn_that_cannot_be_marked_is_closed(tmp_path, monkeypatch):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    chat, _, first = await _prepare(runtime, project, profile)
    await (await runtime.start_chat_turn(first.id))
    await store.create(
        ChatGoal(
            engagement_id=project.id,
            session_id=chat.id,
            objective="Check the service",
            completion_criteria=["Checked"],
            status=ChatGoalStatus.RUNNING,
            started_at=utc_now(),
            active_since=utc_now(),
        )
    )

    async def unavailable(*_args):
        raise OSError("the database is away")

    monkeypatch.setattr(runtime, "_mark_failover_turn", unavailable)
    await runtime.dispatch_running_goal(
        chat.id, "Continue", failover_of=first.chat_turn_id
    )
    (turn,) = [
        item for item in await store.list_entities(HarnessTurn) if item.id != first.id
    ]
    await _closed(store, runtime, turn.id)
    assert not await runtime.handoff_blockers(project.id)
    await runtime.shutdown()


@pytest.mark.parametrize("kind", ["interaction", "approval"])
async def test_an_answer_that_meets_the_withdrawal_keeps_the_turn(
    tmp_path, monkeypatch, kind
):
    """The operator's answer is saved while the vendor withdraws its request."""

    store, project, _, _, _, runtime = await _runtime(tmp_path)
    approval = await store.create(
        Approval(
            engagement_id=project.id,
            run_id="run",
            exact_request={},
            risk_class=RiskClass.LOCAL_READ,
            policy_rationale="Asked by the harness",
            requested_by="harness",
        )
    )
    update = store.update

    async def answered_first(model, identity, *args, **kwargs):
        if model is Approval:
            await update(
                Approval,
                identity,
                {"status": ApprovalStatus.APPROVED, "decided_by": "operator"},
            )
        return await update(model, identity, *args, **kwargs)

    async def conflict(*_args, **_kwargs):
        raise RevisionConflict("revision conflict on harness_interactions")

    monkeypatch.setattr(store, "update", answered_first)
    monkeypatch.setattr(runtime, "resolve_interaction", conflict)
    await runtime._retire_withdrawn_request(
        HarnessEvent(
            type=kind,
            approval_id=approval.id if kind == "approval" else None,
            payload={"withdrawn": True, "interaction_id": "question"},
        )
    )
    if kind == "approval":
        saved = await store.get(Approval, approval.id)
        assert saved.status == ApprovalStatus.APPROVED
    await runtime.shutdown()


async def test_restart_sends_a_follow_up_the_harness_never_saw(tmp_path, monkeypatch):
    store, chat, adapter, runtime, service, queue = await _follow_up(tmp_path)
    saved = asyncio.Event()

    async def stops_here(_turn_id):
        saved.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime, "start_chat_turn", stops_here)
    step = asyncio.create_task(service.step(queue))
    await asyncio.wait_for(saved.wait(), 10)
    # Core ends here: nothing of it settles the turn.
    runtime._closed = True
    step.cancel()
    await asyncio.gather(step, return_exceptions=True)
    (item,) = (await service.get(chat.id)).items
    assert item["status"] == "sending"

    again = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: adapter,
    )
    await again.startup()
    service = ChatQueueService(store, None, again)
    await service.startup()

    async def answered():
        (item,) = (await service.get(chat.id)).items
        assert item["status"] != "needs_review", item
        return item["status"] == "complete"

    await _until(answered)
    sent = [prompt for link in adapter.connections for prompt in link.prompts]
    assert sum("Next" in prompt for prompt in sent) == 1
    await service.shutdown()
    await again.shutdown()


async def test_restart_asks_again_for_a_final_answer_never_sent(tmp_path):
    (
        store,
        chat,
        adapter,
        runtime,
        service,
        child,
        run,
    ) = await _mission_waiting_for_its_subagent(tmp_path)
    saved = asyncio.Event()

    async def stops_here(_turn_id):
        saved.set()
        await asyncio.Event().wait()

    runtime.start_chat_turn = stops_here
    child.gate.set()
    await asyncio.wait_for(saved.wait(), 10)
    linked = (await store.get(AgentRun, run.id)).metadata
    assert linked["supervisor_chat_turn_id"] != run.metadata["supervisor_chat_turn_id"]
    runtime._closed = True
    for part in (service, chat, runtime):
        await part.shutdown()

    chat, runtime, service = await _restart_core(tmp_path, store, adapter, child)
    final, _ = await _mission_end(store, run.id)
    assert final.status == RunStatus.COMPLETE, final.metadata
    assert final.metadata["final_summary"] == "Final Mission result."
    for part in (service, chat, runtime):
        await part.shutdown()


async def test_a_saved_mission_runs_when_its_start_cannot_be_noted(
    tmp_path, monkeypatch
):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    append = store.append_event

    async def fails(run_id, event_type, *args, **kwargs):
        if event_type == "run.queued":
            raise OSError("database is away")
        return await append(run_id, event_type, *args, **kwargs)

    monkeypatch.setattr(store, "append_event", fails)
    try:
        await runtime.start_mission(
            engagement_id=project.id,
            objective="Look around",
            profile_id=profile.id,
            model="test-model",
            budget=RunBudget(max_duration_seconds=30),
        )
    except OSError:
        pass

    async def ended():
        (run,) = await store.list_entities(AgentRun)
        return run.status == RunStatus.COMPLETE

    await _until(ended)
    await runtime.shutdown()


async def _asks(runtime, project, profile):
    _, _, turn = await _prepare(runtime, project, profile)
    return await runtime._request_interaction(
        turn.id,
        HarnessInteractionRequest(
            vendor_request_id="question",
            kind=HarnessInteractionKind.MCP_ELICITATION,
            prompt="Which port?",
            response_schema={"type": "object"},
        ),
    )


async def test_an_answer_that_could_not_be_saved_can_be_given_again(
    tmp_path, monkeypatch
):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    question, waiting = await _asks(runtime, project, profile)

    async def fails(*_args, **_kwargs):
        raise OSError("database is away")

    with monkeypatch.context() as patch:
        patch.setattr(store, "update", fails)
        with pytest.raises(OSError):
            await runtime.resolve_interaction(
                question, action="answer", response={"port": 1}
            )
    await runtime.resolve_interaction(question, action="answer", response={"port": 1})
    assert (await asyncio.wait_for(waiting, 10))["response"] == {"port": 1}
    await runtime.shutdown()


async def test_a_saved_answer_reaches_the_harness_when_its_caller_is_cancelled(
    tmp_path, monkeypatch
):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    question, waiting = await _asks(runtime, project, profile)
    update = store.update
    saved, go_on = asyncio.Event(), asyncio.Event()

    async def slow(model, *args, **kwargs):
        result = await update(model, *args, **kwargs)
        if model is HarnessInteraction:
            saved.set()
            await go_on.wait()
        return result

    monkeypatch.setattr(store, "update", slow)
    caller = asyncio.create_task(
        runtime.resolve_interaction(question, action="answer", response={"port": 1})
    )
    await asyncio.wait_for(saved.wait(), 10)
    caller.cancel()
    await asyncio.gather(caller, return_exceptions=True)
    go_on.set()
    assert (await asyncio.wait_for(waiting, 10))["response"] == {"port": 1}
    await runtime.shutdown()


@pytest.mark.parametrize("cancelled", [True, False])
async def test_a_decision_that_is_not_delivered_releases_the_harness(
    tmp_path, monkeypatch, cancelled
):
    _, store, runtime, approval, turn, _ = await approval_fixture(tmp_path)
    waiting = asyncio.create_task(runtime._wait_for_broker_approval(turn, approval))

    async def registered():
        return approval.id in runtime._approval_futures

    await _until(registered)
    reached = asyncio.Event()

    async def interrupted(*_args, **_kwargs):
        reached.set()
        if not cancelled:
            raise OSError("database is away")
        await asyncio.Event().wait()

    monkeypatch.setattr(harnesses, "approval_harness_turn", interrupted)
    delivery = asyncio.create_task(runtime.resolve_approval(approval))
    await asyncio.wait_for(reached.wait(), 10)
    if cancelled:
        delivery.cancel()
    await asyncio.gather(delivery, return_exceptions=True)
    await asyncio.wait({waiting}, timeout=10)
    assert waiting.cancelled()
    assert not runtime._approval_futures
