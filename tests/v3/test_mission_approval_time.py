"""A Mission's time limit leaves out the wait for the operator's approval."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from nebula.v3 import mission_time
from nebula.v3.api import create_app
from nebula.v3.chat import ChatService
from nebula.v3.domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    ChatBackend,
    ChatSession,
    ChatSubagent,
    ChatTurn,
    ChatTurnStatus,
    CommandExecution,
    CommandExecutionStatus,
    Engagement,
    HarnessTurn,
    HarnessTurnStatus,
    ProjectHold,
    RiskClass,
    RunBudget,
    RunStatus,
    Task,
    TaskStatus,
    ToolCallOrigin,
    utc_now,
)
from nebula.v3.harnesses import HarnessEvent, HarnessPermissionRequest
from nebula.v3.mission_delegation import DelegatedMissionService
from nebula.v3.mission_time import (
    STAGE_WAIT_KEY,
    DelegatedMissionClock,
    OpenHarnessWork,
    counted_wait_seconds,
    stage_seconds,
)
from nebula.v3.orchestration import (
    ApprovalRequired,
    MissionRuntime,
    SpecialistResult,
)
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import (
    AsyncTestClient as TestClient,
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_chat import _profile
from tests.v3.test_harness_mission_recovery import _restart
from tests.v3.test_harnesses import FakeAdapter, FakeConnection, _runtime
from tests.v3.test_mission_approval_pause import _AskingSpecialist, _Mission
from tests.v3.test_missions import _auth

pytestmark = pytest.mark.anyio

ENDED = (RunStatus.COMPLETE, RunStatus.FAILED, RunStatus.INTERRUPTED)


async def _until(store, run_id, *statuses, seconds=12):
    for _ in range(seconds * 50):
        run = await store.get(AgentRun, run_id)
        if run.status in statuses:
            return run
        await asyncio.sleep(0.02)
    raise AssertionError(run.status)


async def _hold(store, engagement_id, seconds):
    """A project hold that was active for ``seconds`` and is released again."""

    hold = await store.create(ProjectHold(engagement_id=engagement_id, reason="Deploy"))
    await asyncio.sleep(seconds)
    await store.update(
        ProjectHold,
        hold.id,
        {"status": "released", "released_at": utc_now()},
        expected_revision=hold.revision,
    )


# Native Missions


class _Specialist(_AskingSpecialist):
    """Asks ``asks`` times, then works for ``works`` seconds."""

    def __init__(self, store, *, asks=1, works=0.0):
        super().__init__(store)
        self.asks, self.works = asks, works

    async def run(self, context):
        if context.approval_response is not None:
            self.ran.append(context.approval_response["status"])
        if len(self.ran) < self.asks:
            raise ApprovalRequired(
                await self.store.create(
                    Approval(
                        engagement_id=context.engagement_id,
                        run_id=context.run_id,
                        task_id=context.task.id,
                        origin=ToolCallOrigin.MISSION,
                        risk_class=RiskClass.WORKSPACE_WRITE,
                        exact_request={"tool_name": "run_command", "arguments": {}},
                        policy_rationale="ask",
                        requested_by="specialist",
                    )
                )
            )
        await asyncio.sleep(self.works)
        return SpecialistResult(summary="done", rationale="synthetic")


async def _native(tmp_path, **specialist):
    mission = await _Mission(tmp_path).open()
    mission.specialist = _Specialist(mission.store, **specialist)
    return mission


async def _begin(mission, service, seconds):
    run = await service.start_mission(
        engagement_id=mission.engagement.id,
        name="m",
        objective="o",
        provider_id=mission.profile.id,
        model="security-model",
        budget=RunBudget(
            max_duration_seconds=seconds,
            max_tokens=2_000,
            max_tool_calls=0,
            max_delegation_depth=0,
        ),
    )
    return run.id


async def _approve(store, client):
    (pending,) = await store.find_entities(Approval, {"status": "pending"})
    response = await client.post(
        f"/api/v1/approvals/{pending.id}/decision",
        headers=_auth(),
        json={"decision": "approve"},
    )
    assert response.status_code == 200, response.text


def _api(mission, service):
    return TestClient(
        create_app(mission.store, auth_token="test-token", mission_service=service)
    )


async def test_native_waits_add_up_and_never_use_the_limit(tmp_path):
    mission = await _native(tmp_path, asks=2)
    service = mission.service()
    async with _api(mission, service) as client:
        run_id = await _begin(mission, service, 2)
        for _ in range(2):
            await _until(mission.store, run_id, RunStatus.WAITING_APPROVAL)
            await asyncio.sleep(2.2)
            await _approve(mission.store, client)
        run = await _until(mission.store, run_id, *ENDED)
    assert run.status == RunStatus.COMPLETE, run.metadata
    assert mission.specialist.ran == ["approved", "approved"]


async def test_native_wait_survives_a_restart_and_leaves_the_rest(tmp_path):
    mission = await _native(tmp_path, works=30)
    first = mission.service()
    run_id = await _begin(mission, first, 3)
    await _until(mission.store, run_id, RunStatus.WAITING_APPROVAL)
    await first.shutdown()
    await asyncio.sleep(3.2)

    second = mission.service()
    async with _api(mission, second) as client:
        await _until(mission.store, run_id, RunStatus.WAITING_APPROVAL)
        decided = utc_now()
        await _approve(mission.store, client)
        run = await _until(mission.store, run_id, *ENDED)
    # The approved work ran, and was stopped when the remaining time ended.
    assert mission.specialist.ran == ["approved"]
    assert run.status == RunStatus.FAILED
    assert "duration budget" in run.metadata["final_summary"]
    assert 1.5 < (run.completed_at - decided).total_seconds() < 5


async def test_native_time_in_a_hold_counts_during_the_wait(tmp_path):
    mission = await _native(tmp_path)
    service = mission.service()
    async with _api(mission, service) as client:
        run_id = await _begin(mission, service, 2)
        await _until(mission.store, run_id, RunStatus.WAITING_APPROVAL)
        await _hold(mission.store, mission.engagement.id, 2.2)
        await _approve(mission.store, client)
        run = await _until(mission.store, run_id, *ENDED)
    assert run.status == RunStatus.FAILED
    assert mission.specialist.ran == []


async def test_native_clock_set_back_gives_no_time(tmp_path):
    mission = await _native(tmp_path)
    run = await mission.store.create(
        AgentRun(
            engagement_id=mission.engagement.id,
            objective="o",
            status=RunStatus.RUNNING,
            started_at=utc_now(),
        )
    )
    # Paused by a clock one hour ahead of the one the decision was saved by.
    state = {
        "run_id": run.id,
        "budget": RunBudget(max_duration_seconds=100).model_dump(mode="json"),
        "started_at": utc_now().isoformat(),
        "active_seconds": 60.0,
        "active_since": (utc_now() + timedelta(hours=1)).isoformat(),
    }
    runtime = object.__new__(MissionRuntime)
    runtime.store = mission.store
    clock = await runtime._clock_after_approval(
        state, {}, {"decided_at": utc_now().isoformat()}
    )
    assert 60 <= runtime._seconds_used({**state, **clock}) < 61


async def test_a_command_left_running_counts_during_the_wait(tmp_path):
    mission = await _native(tmp_path)
    now = utc_now()
    run = await mission.store.create(
        AgentRun(
            engagement_id=mission.engagement.id,
            objective="o",
            started_at=now - timedelta(seconds=200),
        )
    )

    async def command(owner, began, ended):
        await mission.store.create(
            CommandExecution(
                engagement_id=mission.engagement.id,
                session_id="s",
                process_id=f"{owner}-{began}",
                command="synthetic",
                command_sha256="0" * 64,
                runtime_digest="sha256:" + "0" * 64,
                policy_revision=1,
                background=True,
                status=CommandExecutionStatus.COMPLETED
                if ended
                else CommandExecutionStatus.RUNNING,
                started_at=now - timedelta(seconds=began),
                completed_at=now - timedelta(seconds=ended) if ended else None,
                metadata={"owner_id": owner},
            )
        )

    await command(run.id, 150, 90)
    await command(run.id, 20, None)
    await command("another-mission", 100, None)
    counted = await counted_wait_seconds(
        mission.store, run, now - timedelta(seconds=100), now, command_owners=[run.id]
    )
    assert counted == pytest.approx(30)


# Harness Missions


class _Asking(FakeAdapter):
    """The first stage asks for one approval, beside ``beside`` open calls."""

    def __init__(self, *, beside=0, works=0.0):
        super().__init__()
        self.beside, self.works = beside, works

    async def open(self, request):
        adapter = self

        class Connection(FakeConnection):
            async def run_turn(self, prompt, *, model, images=None):
                self.prompts.append(prompt)
                self.external_session_id = "vendor-session"
                yield HarnessEvent(type="started", external_session_id="vendor-session")
                if len(self.prompts) == 1:
                    for index in range(adapter.beside + 1):
                        yield HarnessEvent(
                            type="tool_started",
                            item_id=f"call-{index}",
                            item_kind="command",
                            item_status="running",
                            server_id="codex" if index else "workspace",
                            tool_name="commandExecution" if index else "delete_file",
                        )
                    ticket = await request.permission_handler(
                        HarnessPermissionRequest(
                            vendor_request_id="ask",
                            category="mcp",
                            vendor_name="mcp__workspace__delete_file",
                            server_name="workspace",
                            tool_name="delete_file",
                            arguments={"path": "synthetic.txt"},
                            annotations={"vendor_item_id": "call-0"},
                        )
                    )
                    assert ticket.approval_id
                    await ticket.decision
                await asyncio.sleep(adapter.works)
                yield HarnessEvent(type="completed", message="done")

        connection = Connection(request)
        self.connections.append(connection)
        return connection


async def _harness(tmp_path, *, seconds, stages=(), **adapter):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    runtime.adapter_factory = lambda _: _Asking(**adapter)
    run = await runtime.start_mission(
        engagement_id=project.id,
        objective="Synthetic",
        profile_id=profile.id,
        model=None,
        budget=RunBudget(max_duration_seconds=seconds),
        stages=list(stages),
        mcp_server_ids=["mcp-a"],
    )
    await _until(store, run.id, RunStatus.WAITING_APPROVAL)
    return store, project, runtime, run


async def _decide(store, runtime):
    (pending,) = await store.find_entities(Approval, {"status": "pending"})
    await runtime.resolve_approval(
        await store.update(
            Approval,
            pending.id,
            {
                "status": ApprovalStatus.APPROVED,
                "decided_by": "operator",
                "decided_at": utc_now(),
            },
            expected_revision=pending.revision,
        )
    )


async def test_harness_wait_stops_the_limit_and_leaves_the_rest(tmp_path):
    store, _, runtime, run = await _harness(tmp_path, seconds=2, works=30)
    await asyncio.sleep(2.3)
    assert (await store.get(AgentRun, run.id)).status == RunStatus.WAITING_APPROVAL
    decided = utc_now()
    await _decide(store, runtime)
    ended = await _until(store, run.id, *ENDED)
    assert ended.status == RunStatus.FAILED
    assert 1 < (ended.completed_at - decided).total_seconds() < 4
    await runtime.shutdown()


async def test_harness_limit_still_stops_work_beside_the_wait(tmp_path):
    store, _, runtime, run = await _harness(tmp_path, seconds=2, beside=1)
    ended = await _until(store, run.id, *ENDED, seconds=6)
    assert ended.status == RunStatus.FAILED
    assert "duration limit" in ended.metadata["error"]
    await runtime.shutdown()


async def test_harness_time_in_a_hold_counts_during_the_wait(tmp_path):
    store, project, runtime, run = await _harness(tmp_path, seconds=2, works=1)
    await _hold(store, project.id, 2.2)
    await _decide(store, runtime)
    assert (await _until(store, run.id, *ENDED)).status == RunStatus.FAILED
    await runtime.shutdown()


async def test_harness_mission_a_restart_continues_keeps_its_time(tmp_path):
    stages = [{"title": "A", "objective": "a"}, {"title": "B", "objective": "b"}]
    store, _, runtime, run = await _harness(tmp_path, seconds=2, stages=stages)
    real, started = runtime.stream_turn, []

    async def dies(turn_id):
        # The first stage is already streaming; Core stops before the second.
        started.append(turn_id)
        await asyncio.Event().wait()
        async for event in real(turn_id):
            yield event

    runtime.stream_turn = dies
    await asyncio.sleep(2.2)
    await _decide(store, runtime)
    for _ in range(200):
        if started:
            break
        await asyncio.sleep(0.02)
    first = await store.find_entities(
        HarnessTurn, {"run_id": run.id, "status": HarnessTurnStatus.COMPLETE.value}
    )
    assert first[0].metadata[STAGE_WAIT_KEY] > 2
    assert stage_seconds(first[0]) < 1.5
    runtime._mission_tasks[run.id].cancel()
    restarted = await _restart(store, tmp_path, FakeAdapter())
    assert (await _until(store, run.id, *ENDED)).status == RunStatus.COMPLETE
    await runtime.shutdown()
    await restarted.shutdown()


async def test_harness_restart_during_the_wait_is_not_a_spent_limit(tmp_path):
    store, _, runtime, run = await _harness(tmp_path, seconds=2)
    await asyncio.sleep(2.2)
    # The old Core is gone without a word; its stage may have acted.
    restarted = await _restart(store, tmp_path, FakeAdapter())
    ended = await store.get(AgentRun, run.id)
    assert ended.status == RunStatus.INTERRUPTED
    assert "duration" not in str(ended.metadata)
    await runtime.shutdown()
    await restarted.shutdown()


def test_open_harness_work_counts_the_innermost_items():
    work = OpenHarnessWork()

    def note(kind, item, status, parent=None, item_kind="command"):
        work.note(
            HarnessEvent(
                type=kind,
                item_id=item,
                parent_item_id=parent,
                item_kind=item_kind,
                item_status=status,
            )
        )

    note("tool_started", "agent", "running", item_kind="subagent")
    note("item_upsert", "task", "running", "agent", "subagent")
    note("tool_started", "asked", "running", "agent")
    # The subagent waits for the call it made, so nothing runs.
    assert work.only_waits(1)
    assert not work.only_waits(0)
    note("tool_started", "other", "running", "agent")
    assert not work.only_waits(1)
    note("tool_completed", "other", "completed", "agent")
    assert work.only_waits(1)
    # A subagent moved to the background outlives the call that started it.
    note("tool_completed", "asked", "completed", "agent")
    note("tool_completed", "agent", "completed", item_kind="subagent")
    note("tool_started", "asked-2", "running")
    assert not work.only_waits(1)
    note("item_upsert", "task", "completed", "agent", "subagent")
    assert work.only_waits(1)


# Delegated Missions


class _Delegated:
    async def open(self, tmp_path, seconds):
        self.store = NebulaStore(tmp_path / "delegated.db")
        self.project = await self.store.create(Engagement(name="Delegated"))
        self.profile = await self.store.create(_profile(local=True))
        self.owner = {
            "engagement_id": self.project.id,
            "provider_profile_id": self.profile.id,
            "model": "m",
        }
        self.session = await self.store.create(ChatSession(title="Sup", **self.owner))
        self.turn = await self.turn_in(self.session)
        self.run = await self.store.create(
            AgentRun(
                engagement_id=self.project.id,
                objective="Supervise",
                status=RunStatus.RUNNING,
                supervisor_provider_id=self.profile.id,
                supervisor_model="m",
                started_at=utc_now(),
                budget=RunBudget(max_duration_seconds=seconds),
                metadata={
                    "supervisor_mode": "conversation",
                    "supervisor_chat_session_id": self.session.id,
                    "supervisor_chat_turn_id": self.turn.id,
                    "stages": [],
                },
            )
        )
        await self.store.create(
            Task(
                id=f"supervisor-{self.run.id}",
                engagement_id=self.project.id,
                run_id=self.run.id,
                specialist_role="supervisor",
                title="Mission supervisor",
                status=TaskStatus.RUNNING,
            )
        )
        self.chat = ChatService(self.store, provider_factory=lambda _: None)
        return self

    async def turn_in(self, session):
        return await self.store.create(
            ChatTurn(session_id=session.id, status=ChatTurnStatus.ROUTING, **self.owner)
        )

    async def watch(self):
        missions = DelegatedMissionService(self.store, self.chat, None)
        await missions.startup()
        return missions

    async def set(self, **changes):
        turn = await self.store.get(ChatTurn, self.turn.id)
        await self.store.update(
            ChatTurn, turn.id, changes, expected_revision=turn.revision
        )

    async def ask(self):
        approval = await self.store.create(
            Approval(
                engagement_id=self.project.id,
                run_id=self.turn.id,
                origin=ToolCallOrigin.CHAT,
                chat_session_id=self.session.id,
                chat_turn_id=self.turn.id,
                risk_class=RiskClass.WORKSPACE_WRITE,
                exact_request={"tool_name": "run_command"},
                policy_rationale="ask",
                requested_by="chat",
            )
        )
        await self.set(status=ChatTurnStatus.WAITING_APPROVAL, approval_id=approval.id)
        return approval

    async def decide(self, approval):
        await self.store.update(
            Approval,
            approval.id,
            {"status": ApprovalStatus.APPROVED, "decided_at": utc_now()},
            expected_revision=approval.revision,
        )

    async def status(self):
        return (await self.store.get(AgentRun, self.run.id)).status

    async def seconds_left(self):
        """How long the Mission still ran after now."""

        asked = utc_now()
        ended = await _until(self.store, self.run.id, RunStatus.FAILED)
        assert ended.metadata["final_summary"] == "Mission duration limit reached"
        return (ended.completed_at - asked).total_seconds()


async def test_delegated_wait_survives_restarts_and_is_counted_once(tmp_path):
    mission = await _Delegated().open(tmp_path, 3)
    missions = await mission.watch()
    approval = await mission.ask()
    await asyncio.sleep(1)
    await missions.shutdown()
    await asyncio.sleep(1.5)
    missions = await mission.watch()
    await asyncio.sleep(1)
    assert await mission.status() == RunStatus.WAITING_APPROVAL
    # Core stops again before it sees the decision; that downtime counts.
    await missions.shutdown()
    await mission.decide(approval)
    await mission.set(status=ChatTurnStatus.ROUTING, approval_id=None)
    await asyncio.sleep(1)
    missions = await mission.watch()
    assert 0.8 < await mission.seconds_left() < 2.6
    await missions.shutdown()
    await mission.chat.shutdown()


async def test_delegated_wait_core_never_saw_begin_is_not_lost(tmp_path):
    mission = await _Delegated().open(tmp_path, 2)
    await mission.ask()
    await asyncio.sleep(2.2)
    missions = await mission.watch()
    await asyncio.sleep(0.6)
    assert await mission.status() == RunStatus.WAITING_APPROVAL
    await missions.shutdown()
    await mission.chat.shutdown()


async def test_delegated_clock_set_back_gives_no_time(tmp_path, monkeypatch):
    mission = await _Delegated().open(tmp_path, 100)
    began, offset = mission.run.started_at, 60
    monkeypatch.setattr(
        mission_time, "utc_now", lambda: began + timedelta(seconds=offset)
    )
    clock = DelegatedMissionClock(mission.store)
    approval = await mission.ask()

    async def look(waits_on, watcher=clock):
        run = await mission.store.get(AgentRun, mission.run.id)
        _, used = await watcher.look(
            run, waits_on, settled_at=began, command_owners=["none"]
        )
        return used

    assert await look([]) == pytest.approx(60, abs=0.5)
    assert await look([approval]) == pytest.approx(60, abs=0.5)
    offset = 20  # set back by 40 seconds or more while it waited
    assert await look([approval]) == pytest.approx(60, abs=0.5)
    assert await look([]) == pytest.approx(60, abs=0.5)
    # A restarted Core reads the same time from the saved wait.
    restarted = DelegatedMissionClock(mission.store)
    assert await look([], restarted) == pytest.approx(60, abs=0.5)
    offset = 5  # and again while it worked
    assert await look([], restarted) >= 59.5
    await mission.chat.shutdown()


@pytest.mark.parametrize("why", ["hold", "subagent"])
async def test_delegated_limit_applies_when_more_than_a_wait(tmp_path, why):
    mission = await _Delegated().open(tmp_path, 2)
    store = mission.store
    if why == "hold":
        await store.create(ProjectHold(engagement_id=mission.project.id, reason="Hold"))
    else:
        child = await store.create(
            ChatSession(
                title="Child", parent_session_id=mission.session.id, **mission.owner
            )
        )
        await store.create(
            ChatSubagent(
                engagement_id=mission.project.id,
                parent_session_id=mission.session.id,
                parent_turn_id=mission.turn.id,
                child_session_id=child.id,
                child_turn_id=(await mission.turn_in(child)).id,
                name="Worker",
                task="Work",
            )
        )
    await mission.ask()
    missions = await mission.watch()
    assert await mission.seconds_left() < 3
    await missions.shutdown()
    await mission.chat.shutdown()


async def test_delegated_harness_supervisor_only_waits_without_open_work(tmp_path):
    mission = await _Delegated().open(tmp_path, 100)
    turn = await mission.store.create(
        ChatTurn(
            engagement_id=mission.project.id,
            session_id=mission.session.id,
            backend=ChatBackend.HARNESS,
            harness_turn_id="harness-turn",
            model="m",
            status=ChatTurnStatus.WAITING_APPROVAL,
        )
    )
    mission.turn = turn
    approval = await mission.ask()
    turn = await mission.store.get(ChatTurn, turn.id)
    live = {"harness-turn": OpenHarnessWork()}
    harness = SimpleNamespace(open_work=live.get)
    missions = DelegatedMissionService(mission.store, mission.chat, harness)

    assert [item.id for item in await missions._only_waits_on([turn])] == [approval.id]
    for item in ("asked", "beside"):
        live["harness-turn"].note(
            HarnessEvent(type="tool_started", item_id=item, item_kind="command")
        )
    assert await missions._only_waits_on([turn]) == []
    live.clear()  # A restart ended the harness turn.
    assert await missions._only_waits_on([turn]) == []
    await mission.chat.shutdown()
