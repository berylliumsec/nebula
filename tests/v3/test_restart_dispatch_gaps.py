"""A Core that stops between two saves of one step still finishes that step."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio

import pytest

from nebula.v3.approval_delivery import decision_delivery_intent
from nebula.v3.chat import ChatService
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalWrite
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    AgentRun,
    Approval,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatTokenUsage,
    ChatTurn,
    Engagement,
    HarnessTurn,
    McpApprovalMode,
    RiskClass,
    RunBackend,
    RunBudget,
    RunStatus,
    TaskStatus,
    utc_now,
)
from nebula.v3.harnesses import (
    HarnessEvent,
    HarnessPermissionRequest,
    HarnessRuntimeService,
    HarnessTransportClosedError,
    HarnessTurnFailedError,
)
from nebula.v3.idle_goal_reconcile import LeakedGoalClaims
from nebula.v3.mission_delegation import DelegatedMissionService
from nebula.v3.providers import (
    ModelStreamEvent,
    ProviderOverloadedError,
    StreamEventType,
)
from nebula.v3.runtime_coordination import ProjectLease
from nebula.v3.runtime_orphan_recovery import (
    _mark_runtime_stopped_harness_turns,
    _release_harness_claims,
)
from nebula.v3.storage import NebulaStore
from tests.v3.test_chat import FakeProvider, _profile
from tests.v3.test_harness_chat_goals import _new_goal
from tests.v3.test_harness_provider_subagents import (
    ChildProvider,
    ScriptedAdapter,
    _mission_end,
    _restart_core,
    _setup as _harness_setup,
)
from tests.v3.test_harnesses import FakeAdapter, FakeConnection, _runtime

pytestmark = pytest.mark.anyio


async def _until(check, timeout: float = 20):
    async with asyncio.timeout(timeout):
        while not (value := await check()):
            await asyncio.sleep(0.02)
        return value


class AskingConnection(FakeConnection):
    """Reports usage, then waits for a decision that never reaches it."""

    async def run_turn(self, prompt, *, model, images=None):
        self.prompts.append(prompt)
        self.external_session_id = self.external_session_id or "vendor-1"
        yield HarnessEvent(
            type="started",
            external_session_id=self.external_session_id,
            external_turn_id=f"t{len(self.prompts)}",
        )
        yield HarnessEvent(
            type="usage",
            usage=ChatTokenUsage(input_tokens=40, output_tokens=5, total_tokens=45),
        )
        if self.failure is not None:
            raise self.failure
        if self.ask:
            await self.request.permission_handler(
                HarnessPermissionRequest(
                    vendor_request_id="r1",
                    category="mcp",
                    vendor_name="mcp__workspace__delete_file",
                    server_name="workspace",
                    tool_name="delete_file",
                    arguments={"path": "a"},
                )
            )
        await asyncio.Event().wait()


class AskingAdapter(FakeAdapter):
    def __init__(self, ask: bool = False, failure: Exception | None = None) -> None:
        super().__init__()
        self.ask = ask
        self.failure = failure

    async def open(self, request):
        connection = AskingConnection(request)
        connection.ask = self.ask
        connection.failure = self.failure
        self.connections.append(connection)
        return connection


def _harness_core(store, tmp_path, adapter):
    return HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: adapter,
    )


async def _evict(store, project):
    """What Core settles in the database for a worker that is gone."""
    async with store.transaction() as transaction:
        await _release_harness_claims(transaction.session, transaction, project)
        await _mark_runtime_stopped_harness_turns(
            transaction.session,
            transaction,
            ProjectLease(project, "old", 1),
            deployment_handoff=True,
            stopped_at_ms=1,
        )


@pytest.fixture
async def stops_at():
    """End a Core where it would call one method; let it go once the test is done."""
    ended = asyncio.Event()

    def stop(service, name):
        reached = asyncio.Event()

        async def stopped(*_args, **_kwargs):
            reached.set()
            await ended.wait()

        setattr(service, name, stopped)
        return reached

    stop.ended = ended
    yield stop
    ended.set()


async def test_goal_continues_and_is_charged_when_its_decision_was_not_delivered(
    tmp_path,
):
    store, *_ = await _runtime(tmp_path)
    old = _harness_core(store, tmp_path, AskingAdapter(ask=True))

    async def ask(*_args, **_kwargs):
        return McpApprovalMode.ASK, None, None, RiskClass.CREDENTIAL_USE, "ask"

    old._permission_policy = ask
    goals = ChatGoalService(store, old)
    created = await _new_goal(goals, step_budget=50)
    await goals.write(
        created.session.id,
        GoalWrite(expected_revision=created.goal.revision, action="start"),
    )
    assert await old.dispatch_running_goal(created.session.id, "Begin")
    (approval,) = await _until(lambda: store.list_entities(Approval))

    async def charged():
        (turn,) = await store.list_entities(HarnessTurn)
        events = await store.replay_operation_events(
            turn.id, event_types=("harness.usage",)
        )
        return turn if events and turn.status.value == "waiting_approval" else None

    turn = await _until(charged)
    approval = await store.get(Approval, approval.id)
    # The decision is saved with its delivery intent, and Core stops there.
    await store.update(
        Approval,
        approval.id,
        {
            "status": "approved",
            "decided_by": "operator",
            "decided_at": utc_now(),
            "continuation": await decision_delivery_intent(store, approval, turn),
        },
        expected_revision=approval.revision,
    )
    project = turn.engagement_id
    await _evict(store, project)

    adapter = AskingAdapter(ask=False)
    new = _harness_core(store, tmp_path, adapter)
    chat = ChatService(store, workspace_resolver=lambda _: tmp_path)
    await chat.startup()
    await new.startup()
    claims = LeakedGoalClaims(store)
    for _ in range(3):
        await claims.release()
        await new.reconcile_idle_running_goals()

    (goal,) = await store.list_entities(ChatGoal)
    assert goal.status == ChatGoalStatus.RUNNING, goal.blocked_reason
    assert goal.usage.total_tokens == 45
    delivery = (await store.get(Approval, approval.id)).continuation
    assert delivery.status == "failed"
    prompts = await _until(
        lambda: asyncio.sleep(
            0, [p for item in adapter.connections for p in item.prompts]
        )
    )
    # The goal goes on once with a new instruction; nothing is replayed.
    assert len(prompts) == 1
    assert len(await store.list_entities(HarnessTurn)) == 2
    for part in (new, chat, old):
        await part.shutdown()


@pytest.mark.parametrize("evicted", [False, True])
@pytest.mark.parametrize("transient", [True, False])
async def test_harness_goal_failure_is_settled_by_the_next_core(
    tmp_path, evicted, transient, stops_at
):
    store, *_ = await _runtime(tmp_path)
    failure = (
        HarnessTransportClosedError("the vendor connection closed")
        if transient
        else HarnessTurnFailedError("the vendor refused this request")
    )
    old = _harness_core(store, tmp_path, AskingAdapter(failure=failure))
    goals = ChatGoalService(store, old)
    created = await _new_goal(goals, step_budget=50)
    await goals.write(
        created.session.id,
        GoalWrite(expected_revision=created.goal.revision, action="start"),
    )
    reached = stops_at(old, "_account_terminal_chat_usage")
    assert await old.dispatch_running_goal(created.session.id, "Begin")
    await asyncio.wait_for(reached.wait(), 20)
    if evicted:
        await _evict(store, created.session.engagement_id)

    adapter = AskingAdapter()
    new = _harness_core(store, tmp_path, adapter)
    chat = ChatService(store, workspace_resolver=lambda _: tmp_path)
    await chat.startup()
    await new.startup()
    claims = LeakedGoalClaims(store)
    for _ in range(3):
        await claims.release()
        await new.reconcile_idle_running_goals()

    (goal,) = await store.list_entities(ChatGoal)
    assert goal.usage.total_tokens == 45
    turns = await store.list_entities(HarnessTurn)
    if transient:
        assert goal.status == ChatGoalStatus.RUNNING, goal.blocked_reason
        assert len(turns) == 2
    else:
        assert goal.status == ChatGoalStatus.PAUSED
        assert "refused" in goal.blocked_reason
        assert len(turns) == 1
    stops_at.ended.set()
    for part in (new, chat, old):
        await part.shutdown()


@pytest.mark.parametrize("stop", ["_release_execution", "_arm_goal_provider_retry"])
async def test_provider_goal_retry_survives_a_stop_right_after_the_failure(
    tmp_path, stop, stops_at
):
    store = NebulaStore(tmp_path / "goal.db")
    await store.create(Engagement(id="p", name="Project"))
    profile = await store.create(_profile(local=True))
    await store.create(
        ChatSession(
            id="s",
            engagement_id="p",
            title="Goal",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )

    class Provider(FakeProvider):
        calls = 0
        failure: Exception | None = None

        async def stream(self, request):
            self.calls += 1
            yield ModelStreamEvent(type=StreamEventType.STARTED)
            if self.failure is not None:
                raise self.failure
            await asyncio.Event().wait()

        async def complete(self, request):
            raise self.failure

    goals = ChatGoalService(store)
    goal = await goals.create(
        "s", GoalCreate(objective="Map the routes", completion_criteria=["done"])
    )
    await goals.write("s", GoalWrite(action="start", expected_revision=goal.revision))
    failing = Provider(profile.id, local=True)
    failing.failure = ProviderOverloadedError("overloaded", status_code=503)
    old = ChatService(store, provider_factory=lambda _: failing, worker_id="old")
    reached = stops_at(old, stop)
    await old.dispatch_running_goal("s", "Begin")
    await asyncio.wait_for(reached.wait(), 60)

    provider = Provider(profile.id, local=True)
    new = ChatService(store, provider_factory=lambda _: provider, worker_id="new")
    await new.startup()
    await new.resume_turns_stopped_by_core()
    for _ in range(3):
        await new.recovery_tick()
        await new.reconcile_idle_running_goals()

    (goal,) = await store.list_entities(ChatGoal)
    assert goal.status == ChatGoalStatus.RUNNING, goal.blocked_reason
    await _until(lambda: asyncio.sleep(0, provider.calls))
    assert provider.calls == 1
    assert len(await store.list_entities(ChatTurn)) == 2
    stops_at.ended.set()
    await new.shutdown()
    await old.shutdown()


async def test_mission_asks_its_first_harness_turn_again_when_it_was_never_sent(
    tmp_path,
):
    store, project, harness, chat, _adapter, runtime = await _harness_setup(tmp_path)

    async def stopped_here(_turn_id):
        return None

    runtime.start_chat_turn = stopped_here
    missions = DelegatedMissionService(store, chat, runtime)
    run = await missions.start(
        engagement_id=project.id,
        name="Harness route review",
        objective="Review routes",
        backend=RunBackend.HARNESS,
        provider_id=None,
        harness_profile_id=harness.id,
        harness_session_id=None,
        model=harness.default_model,
        subagent_provider_id="provider",
        subagent_model="model-a",
        mcp_server_ids=[],
        stages=[{"title": "Count", "objective": "Count every route"}],
        budget=RunBudget(max_concurrency=2),
        tools_enabled=False,
        allow_cloud_tool_results=False,
    )
    await missions.shutdown()

    child = ChildProvider()
    child.answers = ["Route count complete."]
    prompts: list[str] = []

    async def script(connection, prompt: str) -> str:
        prompts.append(prompt)
        if "All delegated work has settled" in prompt:
            return "Final Mission result."
        started = await connection.call(
            "subagent.start",
            task="Count routes",
            name="Counter",
            capabilities={"tool_names": []},
        )
        assert not started.get("isError"), started
        return "Started a subagent."

    adapter = ScriptedAdapter()
    adapter.script = script
    chat2, runtime2, missions2 = await _restart_core(tmp_path, store, adapter, child)

    final, tasks = await _mission_end(store, run.id)

    assert final.status == RunStatus.COMPLETE, final.metadata
    assert final.metadata["final_summary"] == "Final Mission result."
    assert tasks == {
        "supervisor": TaskStatus.COMPLETE,
        "subagent": TaskStatus.COMPLETE,
    }
    assert len(prompts) == 2
    assert "Review routes" in prompts[0] and "Count every route" in prompts[0]
    assert len(await store.list_entities(ChatTurn)) == 3 + 1
    assert len(await store.list_entities(AgentRun)) == 1
    for part in (missions2, chat2, runtime2, chat, runtime):
        await part.shutdown()
