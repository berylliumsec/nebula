"""What a Core stop leaves behind for harness work, and what the restart settles."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import event

from nebula.v3 import async_utils, chat_queue, harnesses, missions, storage
from nebula.v3.butler_monitors import ButlerMonitorService
from nebula.v3.chat import ChatService
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalWrite
from nebula.v3.chat_queue import OFFERED_AGAIN_NOTE, ChatQueueService
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    AgentRun,
    ChatAgentMessage,
    ChatMessage,
    ChatRole,
    ChatSession,
    ChatSubagent,
    ChatSubagentStatus,
    ChatTokenUsage,
    ChatTurn,
    CommandExecution,
    HarnessSession,
    HarnessSessionStatus,
    HarnessTurn,
    HarnessTurnStatus,
    RunBudget,
    RunStatus,
    ToolCall,
    ToolCallStatus,
    utc_now,
)
from nebula.v3.execution_scope import execution_context
from nebula.v3.harness_ended_calls import OUTCOME_UNKNOWN
from nebula.v3.harnesses import (
    HarnessEvent,
    HarnessRuntimeService,
    HarnessStateError,
)
from nebula.v3.mcp import McpGatewaySession
from nebula.v3.runtime_coordination import ProjectLease
from tests.v3 import test_harness_provider_subagents as S
from tests.v3.test_butler_monitors import bump, settle_queue, setup_monitors
from tests.v3.test_harnesses import _runtime

pytestmark = pytest.mark.anyio


class CountingConnection(S.ScriptedConnection):
    """Reports its usage before it answers, as the vendors do."""

    async def run_turn(self, prompt, *, model, images=None):
        self.prompts.append(prompt)
        self.external_session_id = self.external_session_id or "vendor"
        yield HarnessEvent(
            type="started", external_session_id="vendor", external_turn_id="t"
        )
        yield HarnessEvent(
            type="usage",
            usage=ChatTokenUsage(input_tokens=100, output_tokens=10, total_tokens=110),
        )
        answer = await self.script(self, prompt)
        yield HarnessEvent(type="message_delta", delta=answer)
        yield HarnessEvent(type="completed", message=answer)


class CountingAdapter(S.ScriptedAdapter):
    async def open(self, request):
        connection = CountingConnection(request, self.runtime)
        connection.script = self.script
        self.connections.append(connection)
        return connection


def _new_core(store, tmp_path, script):
    adapter = CountingAdapter()
    adapter.script = script
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: adapter,
    )
    adapter.runtime = runtime
    chat = ChatService(store, workspace_resolver=lambda _: tmp_path)
    runtime.bind_provider_subagents(chat.subagents)
    chat.subagents.bind_harness_runtime(runtime)
    return chat, runtime, adapter


async def _start(chat, runtime):
    """Core's own startup order."""

    await chat.startup()
    await runtime.startup()
    await chat.resume_turns_stopped_by_core()
    await chat.subagents.reconcile_after_restart()


async def _open_calls_closed(runtime):
    task = getattr(runtime, "_open_calls_task", None)
    if task is not None:
        await asyncio.wait_for(task, 30)


async def _stop(chat, runtime):
    chat.shutting_down = True
    await runtime.shutdown()
    await chat.shutdown()


async def _turn(store, project, harness, *, status="running", **fields):
    session = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id=harness.id,
            model="m",
            status="running",
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            backend="harness",
            harness_profile_id=harness.id,
            harness_session_id=session.id,
            model="m",
            title="t",
        )
    )
    owner = await store.create(
        ChatTurn(
            engagement_id=project.id,
            session_id=chat.id,
            model="m",
            backend="harness",
            status="routing" if status == "running" else "interrupted",
        )
    )
    turn = await store.create(
        HarnessTurn(
            engagement_id=project.id,
            harness_session_id=session.id,
            origin="chat",
            chat_session_id=chat.id,
            chat_turn_id=owner.id,
            prompt="p",
            status=status,
            started_at=utc_now(),
            **fields,
        )
    )
    owner = await store.update(
        ChatTurn,
        owner.id,
        {"harness_turn_id": turn.id},
        expected_revision=owner.revision,
    )
    return session, chat, owner, turn


async def _call(store, owner, turn, status="running", *, linked=True, **fields):
    return await store.create(
        ToolCall(
            engagement_id=turn.engagement_id,
            origin="chat",
            chat_session_id=turn.chat_session_id,
            chat_turn_id=owner.id,
            run_id=owner.id,
            tool_name="workspace.read",
            risk_class="local_read",
            status=status,
            started_at=utc_now() if status == "running" else None,
            metadata={"harness_turn_id": turn.id} if linked else {},
            **fields,
        )
    )


@pytest.mark.parametrize("turn_status", ["running", "interrupted"])
async def test_startup_closes_the_calls_an_ended_turn_left_open(tmp_path, turn_status):
    """A cut-off turn, and one an earlier Core settled without its calls."""

    store, project, harness, chat, _adapter, runtime = await S._setup(tmp_path)
    _s, _c, owner, turn = await _turn(store, project, harness, status=turn_status)
    running = await _call(store, owner, turn)
    unlinked = await _call(store, owner, turn, linked=False)
    approved = await _call(store, owner, turn, "approved")
    waiting = await _call(store, owner, turn, "waiting_approval")

    await _start(chat, runtime)
    await _open_calls_closed(runtime)

    assert (await store.get(HarnessTurn, turn.id)).status == "interrupted"
    for call in (running, unlinked, approved):
        call = await store.get(ToolCall, call.id)
        assert (call.status, call.error) == (ToolCallStatus.CANCELLED, OUTCOME_UNKNOWN)
        assert call.completed_at is not None
    waiting = await store.get(ToolCall, waiting.id)
    assert waiting.status == ToolCallStatus.CANCELLED
    assert "decided or started" in (waiting.error or "")
    await _stop(chat, runtime)


async def test_startup_leaves_calls_that_may_still_run(tmp_path):
    """This owner's own turn, a live turn, and a command that still runs."""

    store, project, harness, chat, _adapter, runtime = await S._setup(tmp_path)
    lease = ProjectLease(project.id, "this-worker", 7)
    _s, _c, owner, turn = await _turn(
        store,
        project,
        harness,
        status="interrupted",
        created_runtime_id="this-worker",
        created_fencing_token=7,
    )
    own = await _call(store, owner, turn)
    _s, _c, owner, turn = await _turn(
        store,
        project,
        harness,
        status="interrupted",
        created_runtime_id="earlier-worker",
        created_fencing_token=6,
    )
    command = await _call(store, owner, turn)
    earlier = await _call(store, owner, turn)
    await store.create(
        CommandExecution(
            engagement_id=project.id,
            session_id="automation",
            process_id="process",
            command="sleep 60",
            command_sha256="0" * 64,
            runtime_digest="sha256:" + "0" * 64,
            policy_revision=1,
            metadata={"tool_call_id": command.id},
        )
    )
    with execution_context(lease):
        await runtime.startup()
        await _open_calls_closed(runtime)

    assert (await store.get(ToolCall, own.id)).status == "running"
    assert (await store.get(ToolCall, command.id)).status == "running"
    assert (await store.get(ToolCall, earlier.id)).status == "cancelled"
    await _stop(chat, runtime)


async def test_many_open_calls_neither_delay_the_start_nor_read_per_call(tmp_path):
    store, project, harness, chat, _adapter, runtime = await S._setup(tmp_path)
    _s, _c, owner, turn = await _turn(store, project, harness, status="interrupted")
    calls = [await _call(store, owner, turn) for _ in range(45)]
    reads = []

    def count(_conn, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().upper().startswith("SELECT") and (
            CommandExecution.entity_kind in str(parameters)
        ):
            reads.append(statement)

    async def still_open():
        saved = [await store.get(ToolCall, call.id) for call in calls]
        return sum(call.status == ToolCallStatus.RUNNING for call in saved)

    engine = store.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    runtime.startup_complete = asyncio.Event()
    await runtime.startup()
    # The worker is up first; a deployment check still sees the open calls.
    assert await still_open() == len(calls)
    before = len(reads)
    runtime.startup_complete.set()
    await _open_calls_closed(runtime)
    event.remove(engine, "before_cursor_execute", count)

    assert await still_open() == 0
    assert len(reads) - before == 1
    await _stop(chat, runtime)


async def test_a_call_that_still_finishes_while_core_stops_keeps_its_outcome(
    tmp_path,
):
    store, project, harness, chat, adapter, runtime = await S._setup(tmp_path)
    at, called = asyncio.Event(), asyncio.Event()

    async def script(_connection, _prompt):
        at.set()
        await asyncio.Event().wait()

    adapter.script = script
    _chat, owner, turn = await S._prepare(runtime, project, harness, "Work.")
    await runtime.start_chat_turn(turn.id)
    await asyncio.wait_for(at.wait(), 20)
    call = await _call(store, owner, turn)

    async def finish(_name, _arguments):
        called.set()
        while gateway._authenticated_writer is not None:
            await asyncio.sleep(0.01)
        # The gateway is closing; the call ends a moment later.
        await asyncio.sleep(0.3)
        saved = await store.get(ToolCall, call.id)
        await store.update(
            ToolCall,
            call.id,
            {"status": ToolCallStatus.COMPLETE, "completed_at": utc_now()},
            expected_revision=saved.revision,
        )
        return {}

    gateway = McpGatewaySession(list_tools=lambda _: {}, call_tool=finish)
    await gateway.start()
    runtime._gateways["vendor"] = gateway
    _reader, writer = await asyncio.open_unix_connection(str(gateway.socket_path))
    for message in (
        {"method": "authenticate", "token": gateway.token},
        {"id": 1, "method": "tools/call", "params": {"name": "x", "arguments": {}}},
    ):
        writer.write(json.dumps(message).encode() + b"\n")
    await asyncio.wait_for(called.wait(), 20)

    await _stop(chat, runtime)
    writer.close()

    saved = await store.get(ToolCall, call.id)
    assert (saved.status, saved.error) == (ToolCallStatus.COMPLETE, None)


async def test_a_planned_stop_closes_the_calls_of_its_turns(tmp_path):
    store, project, harness, chat, adapter, runtime = await S._setup(tmp_path)
    at = asyncio.Event()

    async def script(_connection, _prompt):
        at.set()
        await asyncio.Event().wait()

    adapter.script = script
    _chat, owner, turn = await S._prepare(runtime, project, harness, "Work.")
    await runtime.start_chat_turn(turn.id)
    await asyncio.wait_for(at.wait(), 20)
    call = await _call(store, owner, turn)

    await _stop(chat, runtime)

    call = await store.get(ToolCall, call.id)
    assert (call.status, call.error) == (ToolCallStatus.CANCELLED, OUTCOME_UNKNOWN)


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("what", ["promise", "message"])
async def test_a_butler_check_core_stopped_is_offered_once_more(
    tmp_path, monkeypatch, what, held
):
    store, project, harness, chat, adapter, runtime = await S._setup(tmp_path)

    async def first(_connection, _prompt):
        return "I will attach the summary to the report next."

    adapter.script = first
    thread, _, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model=None,
        prompt="Keep an eye on it.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        allow_agent_messaging=True,
        control_assistant=True,
    )
    await (await runtime.start_chat_turn(turn.id))
    queue = ChatQueueService(store, chat, runtime)
    monitors = ButlerMonitorService(store, queue)
    if what == "promise":
        reply = [
            item
            for item in await store.list_session_entities(ChatMessage, thread.id)
            if item.role == ChatRole.ASSISTANT
        ][-1]
        assert await monitors.follow_through(thread.id, reply.id)
    else:
        sender = await store.create(
            ChatSession(
                engagement_id=project.id,
                provider_profile_id="provider",
                model="model-a",
                title="Goal",
            )
        )
        message = await store.create(
            ChatAgentMessage(
                engagement_id=project.id,
                sender_session_id=sender.id,
                recipient_session_id=thread.id,
                content="The export key expired; please renew it.",
                transcript_message_id="transcript",
            )
        )
        assert await monitors.wake_for_message(sender, message)

    async def interrupted_try(chat, runtime, queue, adapter):
        at = asyncio.Event()

        async def hang(_connection, _prompt):
            at.set()
            await asyncio.Event().wait()

        adapter.script = hang
        for connection in adapter.connections:
            connection.script = hang
        await queue.step(await queue.get(thread.id))
        await asyncio.wait_for(at.wait(), 20)
        await _stop(chat, runtime)

    async def next_core():
        chat, runtime, adapter = _new_core(store, tmp_path, first)
        queue = ChatQueueService(store, chat, runtime)
        await _start(chat, runtime)
        if held:
            # Startup finds the project held; its release comes later.
            with monkeypatch.context() as patch:
                patch.setattr(chat_queue, "is_held", _held)
                await queue.step(await queue.get(thread.id), recovering=True)
            assert (await queue.get(thread.id)).items[0]["status"] == "sending"
        await queue.step(await queue.get(thread.id), recovering=not held)
        return chat, runtime, queue, adapter

    await interrupted_try(chat, runtime, queue, adapter)
    chat, runtime, queue, adapter = await next_core()
    (item,) = (await queue.get(thread.id)).items
    assert item["status"] == "queued"
    await interrupted_try(chat, runtime, queue, adapter)
    (prompt,) = [p for c in adapter.connections for p in c.prompts]
    assert OFFERED_AGAIN_NOTE.strip() in prompt

    # Cut off a second time, it is not offered a third time.
    chat, runtime, queue, adapter = await next_core()
    (item,) = (await queue.get(thread.id)).items
    assert item["status"] == "cancelled"
    assert not (await queue.get(thread.id)).paused
    await _stop(chat, runtime)


async def _held(*_args):
    return True


@pytest.mark.parametrize("held", [False, True])
async def test_an_unsent_message_wake_still_sees_that_butler_read_it(tmp_path, held):
    """Core stopped at the claim; a turn then read the message another way."""

    store, project, harness, chat, adapter, runtime = await S._setup(tmp_path)

    async def answer(_connection, _prompt):
        return "Noted."

    adapter.script = answer
    thread, _, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model=None,
        prompt="Keep an eye on it.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        allow_agent_messaging=True,
        control_assistant=True,
    )
    await (await runtime.start_chat_turn(turn.id))
    sender = await store.create(
        ChatSession(
            engagement_id=project.id,
            provider_profile_id="provider",
            model="model-a",
            title="Goal",
        )
    )
    message = await store.create(
        ChatAgentMessage(
            engagement_id=project.id,
            sender_session_id=sender.id,
            recipient_session_id=thread.id,
            content="The export key expired; please renew it.",
            transcript_message_id="transcript",
        )
    )
    queue = ChatQueueService(store, chat, runtime)
    assert await ButlerMonitorService(store, queue).wake_for_message(sender, message)
    saved = await queue.get(thread.id)
    await store.update(
        type(saved),
        saved.id,
        {"items": [{**saved.items[0], "status": "claiming"}]},
        expected_revision=saved.revision,
    )

    queue = ChatQueueService(store, chat, runtime)
    await queue.step(await queue.get(thread.id), recovering=not held)
    (item,) = (await queue.get(thread.id)).items
    assert item["status"] == "queued"
    assert OFFERED_AGAIN_NOTE not in item["request"]["messages"][-1]["content"]

    message = await store.get(ChatAgentMessage, message.id)
    await store.update(
        ChatAgentMessage,
        message.id,
        {"status": "delivered", "delivered_at": utc_now()},
        expected_revision=message.revision,
    )
    await queue.step(await queue.get(thread.id))
    (item,) = (await queue.get(thread.id)).items
    assert item["status"] == "cancelled"
    assert item["detail"] == "Butler already received this message."
    await _stop(chat, runtime)


@pytest.mark.parametrize(
    "metadata,error,stopped",
    [
        ({"interrupted_reason": "core_shutdown"}, "x", True),
        ({"interrupted_reason": "core_restart"}, "x", True),
        ({"interrupted_reason": "project_runtime_stop"}, "x", True),
        ({"interrupted_reason": "producer_cancelled"}, "x", False),
        # Saved by earlier versions, without a reason.
        ({}, "Nebula Core shut down during the turn", True),
        ({}, "Nebula Core restarted while the harness outcome was uncertain", True),
        ({}, "The vendor closed the stream", False),
        ({}, None, False),
    ],
)
async def test_what_counts_as_a_core_stop(metadata, error, stopped):
    from nebula.v3.recovery_markers import ended_by_core_stop

    turn = HarnessTurn(
        engagement_id="p",
        harness_session_id="s",
        origin="chat",
        chat_session_id="c",
        chat_turn_id="t",
        prompt="p",
        error=error,
        metadata=metadata,
    )
    assert ended_by_core_stop(turn) is stopped


async def _goal_with_child(tmp_path, script):
    store, project, harness, chat, adapter, runtime = await S._setup(tmp_path)
    counting = CountingAdapter()
    counting.runtime = runtime
    counting.script = script
    runtime.adapter_factory = lambda _: counting
    parent, _, turn = await S._prepare(
        runtime,
        project,
        harness,
        "x",
        setting={"harness_profile_id": harness.id, "model": "gpt-test"},
    )
    await runtime.cancel_turn(turn.id, reason="x")
    goals = ChatGoalService(store, runtime)
    goal = await goals.create(
        parent.id,
        GoalCreate(objective="Probe", completion_criteria=["x"], step_budget=50),
    )
    await goals.write(
        parent.id, GoalWrite(expected_revision=goal.revision, action="start")
    )
    assert await runtime.dispatch_running_goal(parent.id, "Begin")
    return store, project, parent, chat, counting, runtime


async def test_no_vendor_turn_starts_while_core_stops(tmp_path):
    child_at, parent_done, stopping, late = asyncio.Event(), asyncio.Event(), [], []

    async def script(connection, prompt):
        if stopping:
            late.append(prompt)
            return "Acted while Core stopped."
        if "Probe the parser" in prompt:
            child_at.set()
            await asyncio.Event().wait()
        S._payload(
            await connection.call("subagent.start", task="Probe the parser", name="kid")
        )
        parent_done.set()
        return "Started."

    store, _project, parent, chat, _adapter, runtime = await _goal_with_child(
        tmp_path, script
    )
    await asyncio.wait_for(child_at.wait(), 20)
    await asyncio.wait_for(parent_done.wait(), 20)
    async with asyncio.timeout(20):
        while (await chat.pending_turn(parent.id)) is not None:
            await asyncio.sleep(0.02)
    before = {turn.id for turn in await store.list_entities(HarnessTurn)}

    stopping.append(True)
    await _stop(chat, runtime)
    await asyncio.sleep(0.3)

    assert late == []
    turns = await store.list_entities(HarnessTurn)
    assert {turn.id for turn in turns} == before
    assert all(turn.status != HarnessTurnStatus.QUEUED for turn in turns)
    # The report is saved, and the parent's next prompt carries it.
    (record,) = await store.list_entities(ChatSubagent)
    assert record.status == ChatSubagentStatus.INTERRUPTED
    update = await chat.subagents.pending_update(parent.id)
    messages = await store.list_session_entities(ChatMessage, parent.id)
    assert update or any("kid" in message.content for message in messages)


@pytest.mark.parametrize("evicted", [False, True])
async def test_a_killed_childs_usage_is_charged_once_with_its_true_cause(
    tmp_path, evicted
):
    child_at, parent_done = asyncio.Event(), asyncio.Event()

    async def script(connection, prompt):
        if "Probe the parser" in prompt:
            child_at.set()
            await asyncio.Event().wait()
        S._payload(
            await connection.call("subagent.start", task="Probe the parser", name="kid")
        )
        parent_done.set()
        return "Started."

    store, project, parent, chat, _adapter, runtime = await _goal_with_child(
        tmp_path, script
    )
    await asyncio.wait_for(child_at.wait(), 20)
    await asyncio.wait_for(parent_done.wait(), 20)
    async with asyncio.timeout(20):
        while (await chat.pending_turn(parent.id)) is not None:
            await asyncio.sleep(0.02)
    spent = (await ChatGoalService(store).get(parent.id)).usage.total_tokens
    copy = await _copied(store, tmp_path)
    await _stop(chat, runtime)
    if evicted:
        from nebula.v3.runtime_orphan_recovery import (
            _mark_runtime_stopped_harness_turns,
            _release_harness_claims,
        )

        async with copy.transaction() as transaction:
            await _release_harness_claims(transaction.session, transaction, project.id)
            await _mark_runtime_stopped_harness_turns(
                transaction.session,
                transaction,
                ProjectLease(project.id, "old", 1),
                deployment_handoff=True,
                stopped_at_ms=1,
            )

    async def hang(_connection, _prompt):
        await asyncio.Event().wait()

    chat, runtime, _adapter = _new_core(copy, tmp_path, hang)
    runtime.startup_complete = asyncio.Event()  # nothing new runs in this test
    await _start(chat, runtime)
    await chat.subagents.reconcile_after_restart()

    (record,) = await copy.list_entities(ChatSubagent)
    assert record.status == ChatSubagentStatus.INTERRUPTED
    assert record.usage.total_tokens == 110
    assert record.pending_goal_charge_turn_id is None
    goal = await ChatGoalService(copy).get(parent.id)
    assert goal.usage.total_tokens == spent + 110
    subject = (
        "The project runtime stopped for a deployment handoff"
        if evicted
        else "Nebula Core restarted"
    )
    assert (record.error or "").startswith(subject)
    await _stop(chat, runtime)


async def _copied(store, tmp_path):
    """The database as a killed process leaves it."""

    import sqlite3

    if store.database.engine.dialect.name != "sqlite":
        pytest.skip("a kill is simulated by copying the SQLite file")
    path = tmp_path / "killed.sqlite"
    source = sqlite3.connect(store.database.engine.url.database)
    target = sqlite3.connect(path)
    source.backup(target)
    source.close()
    target.close()
    return storage.NebulaStore(path)


@pytest.mark.parametrize("planned", [False, True])
async def test_a_turn_whose_answer_is_saved_completes(tmp_path, planned):
    """Core stopped between saving the answer and closing the harness turn."""

    store, project, harness, chat, adapter, runtime = await S._setup(tmp_path)
    saved = asyncio.Event()
    complete_owner = runtime._complete_owner

    async def then_stop(*args, **kwargs):
        await complete_owner(*args, **kwargs)
        saved.set()
        await asyncio.Event().wait()

    async def answer(_connection, _prompt):
        return "The answer."

    runtime._complete_owner = then_stop
    adapter.script = answer
    _chat, owner, turn = await S._prepare(runtime, project, harness, "Work.")
    await runtime.start_chat_turn(turn.id)
    await asyncio.wait_for(saved.wait(), 20)
    if planned:
        await _stop(chat, runtime)
    else:
        store = await _copied(store, tmp_path)
        await _stop(chat, runtime)
        chat, runtime, _adapter = _new_core(store, tmp_path, answer)
        await _start(chat, runtime)
        await _stop(chat, runtime)

    assert (await store.get(ChatTurn, owner.id)).status == "complete"
    turn = await store.get(HarnessTurn, turn.id)
    assert (turn.status, turn.error) == (HarnessTurnStatus.COMPLETE, None)
    assert turn.response == "The answer."
    session = await store.get(HarnessSession, turn.harness_session_id)
    assert session.status == HarnessSessionStatus.IDLE
    # A row an earlier Core already marked interrupted is not retried either.
    await store.update(
        HarnessTurn,
        turn.id,
        {"status": HarnessTurnStatus.INTERRUPTED},
        expected_revision=turn.revision,
    )
    with pytest.raises(HarnessStateError, match="answer is saved"):
        await runtime.retry_turn(turn.id)


async def test_a_scheduled_harness_mission_follows_the_wall_clock(
    tmp_path, monkeypatch
):
    ahead = [timedelta(0)]
    monkeypatch.setattr(async_utils, "WALL_CLOCK_SLICE_SECONDS", 0.05)
    monkeypatch.setattr(harnesses, "utc_now", lambda: utc_now() + ahead[0])
    store, project, harness, _mcp, adapter, runtime = await _runtime(tmp_path)
    run = await runtime.start_mission(
        engagement_id=project.id,
        profile_id=harness.id,
        objective="Nightly report",
        model="test-model",
        budget=RunBudget(),
        scheduled_for=utc_now() + timedelta(hours=8),
    )
    await asyncio.sleep(0.2)
    assert (await store.get(AgentRun, run.id)).status == RunStatus.QUEUED
    # The host slept for nine hours.
    ahead[0] = timedelta(hours=9)
    async with asyncio.timeout(10):
        while (await store.get(AgentRun, run.id)).status != RunStatus.COMPLETE:
            await asyncio.sleep(0.05)
    assert sum(len(item.prompts) for item in adapter.connections) == 1
    await runtime.shutdown()


async def test_sleep_until_reads_the_wall_clock_again(monkeypatch):
    monkeypatch.setattr(async_utils, "WALL_CLOCK_SLICE_SECONDS", 0.01)
    assert missions.sleep_until is async_utils.sleep_until
    start = utc_now()
    readings = iter([start, start - timedelta(hours=1), start + timedelta(hours=8)])
    async with asyncio.timeout(5):
        await async_utils.sleep_until(
            start + timedelta(hours=8), lambda: next(readings)
        )
    assert next(readings, None) is None


@pytest.mark.parametrize("target", ["goal", "project"])
async def test_a_monitor_sees_a_change_made_while_the_clock_was_back(tmp_path, target):
    store, monitors, _queue, _goal = await setup_monitors(tmp_path)
    monitor = await monitors.create(
        "butler",
        instruction="Watch",
        request_key="k",
        **{target: "goal" if target == "goal" else "p"},
    )
    await bump(store, "goal", active_plan_index=1)
    assert await monitors.tick() == 1
    await settle_queue(store)
    await monitors.tick()
    # Last looked at by a clock one hour ahead, which was then corrected.
    monitor = await store.get(type(monitor), monitor.id)
    await store.update(
        type(monitor),
        monitor.id,
        {"seen_through": utc_now() + timedelta(hours=1)},
        expected_revision=monitor.revision,
    )
    assert await monitors.tick() == 0
    await bump(store, "goal", active_plan_index=2)
    assert await monitors.tick() == 1
    await settle_queue(store)
    await monitors.tick()
    assert await monitors.tick() == 0


async def test_a_record_saved_before_the_clock_went_back_can_be_updated(
    tmp_path, monkeypatch
):
    store, project, harness, chat, _adapter, runtime = await S._setup(tmp_path)
    _s, _c, owner, _turn_ = await _turn(store, project, harness)
    monkeypatch.setattr(storage, "utc_now", lambda: utc_now() - timedelta(hours=1))
    saved = await store.update(
        ChatTurn,
        owner.id,
        {"status": "interrupted"},
        expected_revision=owner.revision,
    )
    assert saved.updated_at == saved.created_at
    await _stop(chat, runtime)
