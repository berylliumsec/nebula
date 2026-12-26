"""A source proves its safe boundary and the target verifies committed state."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import insert, select

from nebula.v3.database import (
    DeploymentReceiptRow,
    ProjectHandoffRow,
    RuntimeResourceRow,
    ProviderTurnQueueRow,
    EntityRow,
)
from nebula.v3.deployments import checkpoint_digest
from nebula.v3.deployment_protocol import ResourceSnapshot
from nebula.v3.domain import Engagement, Observation, ChatTurn, ToolCall, utc_now
from nebula.v3.runtime_coordination import CoordinationConflict
from nebula.v3.runtime_project_handoff import ProjectHandoffAgent, restored_checkpoint
from tests.v3.test_project_handoff_admission import project as project
from tests.v3.test_deployment_lifecycle import host as host
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def agent(project):
    chat = SimpleNamespace(
        park_queued_for_handoff=AsyncMock(),
        restore_locally_parked_turns=AsyncMock(),
        _naming_tasks=set(),
        _precompactions={},
    )
    state = SimpleNamespace(
        control_assistant_work=SimpleNamespace(
            chat=chat, queue=SimpleNamespace(_inflight=set())
        ),
        automation_runtime=SimpleNamespace(_sessions={}, _processes={}),
        notebooks=SimpleNamespace(workers={}, _drains={}),
        container_terminal_service=SimpleNamespace(
            _sessions={}, _finishing_sessions={}
        ),
        debug_service=SimpleNamespace(_sessions={}, _attach_tasks={}),
        harness_runtime_service=SimpleNamespace(
            _connections={},
            _active={},
            _mission_tasks={},
            _scheduled_mission_tasks={},
            _chat_turn_tasks={},
            _gateway_work={},
        ),
        mission_service=SimpleNamespace(_tasks={}, _scheduled_tasks={}),
        execution_service=SimpleNamespace(_tasks={}),
        report_render_service=SimpleNamespace(_tasks={}),
        engagement_export_service=SimpleNamespace(_tasks={}),
        execution_ai_service=SimpleNamespace(_tasks={}),
        storage_integrations=SimpleNamespace(_dispatching={}),
    )
    item = ProjectHandoffAgent(
        SimpleNamespace(coordinator=project.coordinator),
        project.lease,
        SimpleNamespace(state=state),
    )
    await project.coordinator.request_handoff("one", project.target)
    return item


async def row(project):
    async with project.coordinator.database.session() as session:
        return await session.get(ProjectHandoffRow, "one")


async def test_current_provider_finishes_without_reopening_root_admission(
    project, agent
):
    await project.coordinator.resource(
        project.lease,
        ResourceSnapshot(
            id="provider-segment",
            project_id="one",
            runtime_id=project.source,
            fencing_token=project.lease.fencing_token,
            kind="provider_turn",
            state="active",
            restoration="durable",
            detail="The current response is finishing",
        ),
    )
    assert await agent.tick() == "finishing"
    handoff = await row(project)
    assert (
        handoff.admission_held
        and "The current response is finishing" in handoff.blockers
    )


async def test_resident_handle_pins_and_releases_only_after_it_closes(project, agent):
    agent.app.state.container_terminal_service._sessions["inert-terminal"] = object()
    assert await agent.tick() == "finishing"
    handoff = await row(project)
    assert not handoff.admission_held and any(
        "container_terminal_service" in text for text in handoff.blockers
    )
    async with project.coordinator.database.session() as session:
        resources = list(await session.scalars(select(RuntimeResourceRow)))
    assert len(resources) == 1 and resources[0].restoration == "pinned"
    agent.app.state.container_terminal_service._sessions.clear()
    assert await agent.tick() == "transferable"
    assert (await row(project)).admission_held
    lease = await project.coordinator.transfer("one")
    assert await restored_checkpoint(project.coordinator, lease) == checkpoint_digest(
        (await row(project)).checkpoint
    )
    agent.chat.restore_locally_parked_turns.assert_awaited_once()


async def test_documents_waiting_to_be_indexed_do_not_hold_a_handoff(project, agent):
    calls = []
    indexes = agent.app.state.interrupted_indexes = SimpleNamespace(
        pending={"waiting": object()},
        writing=True,
        hand_over=lambda: calls.append("hand over"),
        keep=lambda: calls.append("keep"),
    )
    # The one being written finishes first, with new work held meanwhile.
    assert await agent.tick() == "finishing"
    handoff = await row(project)
    assert handoff.admission_held and "A document is being indexed" in handoff.blockers
    indexes.writing = False
    assert await agent.tick() == "transferable"
    assert calls == ["hand over"] * 2
    # A resident terminal keeps the project here, so its documents go on.
    agent.app.state.container_terminal_service._sessions["inert-terminal"] = object()
    await agent.tick()
    await agent.tick()
    assert calls[-1] == "keep"


async def test_follow_up_dispatch_in_flight_keeps_the_project_finishing(project, agent):
    # The dispatcher has claimed a queued follow-up in memory; SQL shows no
    # turn yet. Transferring now would leave the target a claim it can only
    # review as a crash, so the source keeps finishing with admission held.
    agent.queue._inflight.add("follow-up")
    assert await agent.tick() == "finishing"
    handoff = await row(project)
    assert handoff.admission_held
    assert "A queued follow-up is being dispatched" in handoff.blockers
    with pytest.raises(CoordinationConflict):
        await project.coordinator.transfer("one")
    agent.queue._inflight.clear()
    assert await agent.tick() == "transferable"
    lease = await project.coordinator.transfer("one")
    assert lease.fencing_token == project.lease.fencing_token + 1


async def test_changed_project_revision_rejects_both_transfer_and_stale_restore(
    project, agent
):
    assert await agent.tick() == "transferable"
    await project.durable.update(
        Engagement, "one", {"name": "Changed after checkpoint"}
    )
    with pytest.raises(CoordinationConflict, match="fresh boundary"):
        await project.coordinator.transfer("one")
    assert (await row(project)).phase == "transferable"
    assert await agent.tick() == "transferable"
    lease = await project.coordinator.transfer("one")
    assert await restored_checkpoint(project.coordinator, lease)
    await project.durable.update(
        Engagement, "one", {"name": "Injected unexpected writer"}
    )
    with pytest.raises(CoordinationConflict, match="changed before restoration"):
        await restored_checkpoint(project.coordinator, lease)
    assert (await row(project)).admission_held


async def test_held_capacity_blocks_checkpoint_and_late_reservation_blocks_transfer(
    project, agent
):
    reservation = await project.capacity.acquire(
        project.lease, "current-provider", {"provider": 1}
    )
    assert await agent.tick() == "finishing"
    assert any("completion evidence" in text for text in (await row(project)).blockers)
    await project.capacity.release(reservation)
    assert await agent.tick() == "transferable"
    tool = await project.capacity.acquire(project.lease, "late-tool", {"tool": 1})
    with pytest.raises(CoordinationConflict, match="changed after"):
        await project.coordinator.transfer("one")
    await project.capacity.release(tool)
    assert await agent.tick() == "transferable"
    await project.coordinator.transfer("one")


async def test_missing_participant_contract_pins_a_usable_old_project(project, agent):
    del agent.app.state.debug_service._sessions
    assert await agent.tick() == "finishing"
    handoff = await row(project)
    assert not handoff.admission_held
    assert any("debug_service._sessions" in text for text in handoff.blockers)
    agent.app.state.debug_service._sessions = {}
    assert await agent.tick() == "transferable"


async def test_checkpoint_streams_past_batch_boundary_without_pinning(
    project, agent, monkeypatch
):
    await project.durable.create(
        Observation(
            engagement_id="one",
            observation_type="note",
            title="Synthetic",
            body="No external effect",
        )
    )
    monkeypatch.setattr("nebula.v3.runtime_project_handoff.CHECKPOINT_BATCH_ROWS", 1)
    assert await agent.tick() == "transferable"
    assert (await row(project)).admission_held


async def test_active_record_after_many_completed_records_still_pins(project, agent):
    now = utc_now()
    async with project.coordinator.database.session() as session:
        await session.execute(
            insert(EntityRow),
            [
                {
                    "id": f"historic-{index:08d}",
                    "kind": "tool_calls",
                    "engagement_id": "one",
                    "revision": 1,
                    "payload": {"status": "complete"},
                    "created_at": now,
                    "updated_at": now,
                }
                for index in range(10_001)
            ],
        )
        await session.execute(
            insert(EntityRow),
            [
                {
                    "id": "zz-active",
                    "kind": "tool_calls",
                    "engagement_id": "one",
                    "revision": 1,
                    "payload": {"status": "running"},
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        )
    assert await agent.tick() == "finishing"
    handoff = await row(project)
    assert not handoff.admission_held and any(
        "zz-active" in text for text in handoff.blockers
    )


async def test_running_provider_admission_without_resource_cannot_transfer(
    project, agent
):
    await project.durable.create(
        ChatTurn(
            id="orphan-running",
            engagement_id="one",
            session_id="saved",
            provider_profile_id="provider",
            model="model",
            status="routing",
        )
    )
    async with project.coordinator.database.session() as session:
        session.add(
            ProviderTurnQueueRow(
                turn_id="orphan-running",
                lane="foreground",
                state="running",
                lease_owner="lost-admission",
            )
        )
    assert await agent.tick() == "finishing"
    current = await row(project)
    assert current.admission_held and any(
        "running provider admission" in item for item in current.blockers
    )
    async with project.coordinator.database.session() as session:
        current = await session.get(ProjectHandoffRow, "one")
        current.phase, current.blockers = "transferable", []
    with pytest.raises(CoordinationConflict, match="changed after"):
        await project.coordinator.transfer("one")


async def test_butler_dispatch_in_flight_keeps_the_project_finishing(project, agent):
    # A Butler action between its dispatching commit and its saved outcome
    # keeps its only receipt in this process; a target could record it only
    # as uncertain, so the source keeps finishing until it settles.
    agent.app.state.butler_authority = SimpleNamespace(_dispatching={"action"})
    assert agent.dispatch_blockers() == ["A Butler action is being dispatched"]
    assert await agent.tick() == "finishing"
    handoff = await row(project)
    assert "A Butler action is being dispatched" in handoff.blockers
    with pytest.raises(CoordinationConflict):
        await project.coordinator.transfer("one")
    agent.app.state.butler_authority._dispatching.clear()
    assert await agent.tick() == "transferable"


async def test_interrupted_command_does_not_pin_but_running_command_does(
    project, agent
):
    # Core already gave up on an interrupted command: no process in this
    # runtime runs it, and a late result reaches whichever runtime owns the
    # project. Only a running command still needs its current runtime.
    now = utc_now()

    async def command(identity, status):
        async with project.coordinator.database.session() as session:
            await session.execute(
                insert(EntityRow),
                [
                    {
                        "id": identity,
                        "kind": "command_executions",
                        "engagement_id": "one",
                        "revision": 1,
                        "payload": {"status": status},
                        "created_at": now,
                        "updated_at": now,
                    }
                ],
            )

    await command("interrupted-command", "interrupted")
    assert await agent.tick() == "transferable"
    await command("running-command", "running")
    assert await agent.tick() == "finishing"
    blockers = (await row(project)).blockers
    assert any("running-command" in text for text in blockers)
    assert not any("interrupted-command" in text for text in blockers)


async def test_idle_host_session_is_released_before_the_handoff_inventory(
    project, agent
):
    # An idle Host session pinned the project with an in-memory handle and a
    # `ready` row until the eviction grace expired. The source now asks the
    # automation runtime to close idle sessions before taking its inventory.
    now = utc_now()
    async with project.coordinator.database.session() as session:
        await session.execute(
            insert(EntityRow),
            [
                {
                    "id": "idle-host-session",
                    "kind": "automation_sessions",
                    "engagement_id": "one",
                    "revision": 1,
                    "payload": {"status": "ready"},
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        )
    runtime = agent.app.state.automation_runtime
    runtime._sessions["idle-host-session"] = object()
    runtime._processes["finished-command"] = object()
    calls = []

    async def release(project_id):
        calls.append(project_id)
        if not runtime.keep_open:
            runtime._sessions.clear()
            runtime._processes.clear()
            async with project.coordinator.database.session() as session:
                stored = await session.get(EntityRow, "idle-host-session")
                stored.payload = {"status": "closed"}
                stored.revision += 1
        return []

    runtime.release_idle_sessions_for_handoff = release
    # A session the runtime keeps open (busy, held or Docker) still pins.
    runtime.keep_open = True
    assert await agent.tick() == "finishing"
    blockers = (await row(project)).blockers
    assert any("idle-host-session remains ready" in text for text in blockers)
    assert any("automation_runtime" in text for text in blockers)
    runtime.keep_open = False
    assert await agent.tick() == "transferable"
    assert calls == ["one", "one"]
    lease = await project.coordinator.transfer("one")
    assert lease.fencing_token == project.lease.fencing_token + 1


async def test_later_incarnation_records_blockers_over_earlier_inventory(
    project, agent
):
    # The first owner records (and later closes) a resident handle and a
    # participant-contract blocker. The same keys on a later owner of the
    # project must report their blockers instead of colliding with the
    # earlier owner's inventory rows.
    terminals = agent.app.state.container_terminal_service._sessions
    terminals["inert-terminal"] = object()
    assert await agent.tick() == "finishing"
    terminals.clear()
    debug = agent.app.state.debug_service
    del debug._sessions
    assert await agent.tick() == "finishing"
    debug._sessions = {}
    assert await agent.tick() == "transferable"
    lease = await project.coordinator.transfer("one")
    digest = await restored_checkpoint(project.coordinator, lease)
    await project.coordinator.verified(lease, restored_checkpoint_digest=digest)

    await project.coordinator.request_handoff("one", project.source)
    later = ProjectHandoffAgent(
        SimpleNamespace(coordinator=project.coordinator), lease, agent.app
    )
    terminals["inert-terminal"] = object()
    assert await later.tick() == "finishing"
    handoff = await row(project)
    assert any("container_terminal_service" in text for text in handoff.blockers)
    del debug._sessions
    assert await later.tick() == "finishing"
    assert any(
        "debug_service._sessions" in text for text in (await row(project)).blockers
    )
    debug._sessions = {}
    terminals.clear()
    assert await later.tick() == "transferable"
    assert (await row(project)).blockers == []
    async with project.coordinator.database.session() as session:
        resources = list(await session.scalars(select(RuntimeResourceRow)))
    assert {resource.state for resource in resources} == {"closed"}
    assert {resource.fencing_token for resource in resources} == {
        project.lease.fencing_token,
        lease.fencing_token,
    }


async def test_call_left_running_by_a_dead_worker_does_not_pin_the_project(
    project, agent
):
    # Recovery settles the turn but leaves the ledger row running for good, so
    # each later deployment waited out its grace and evicted this worker.
    started = utc_now()

    async def call(identity, turn_id, started_at):
        await project.durable.create(
            ToolCall(
                id=identity,
                engagement_id="one",
                origin="chat",
                chat_session_id="saved",
                chat_turn_id=turn_id,
                tool_name="run_command",
                run_id=turn_id,
                risk_class="local_read",
                status="running",
                started_at=started_at,
            )
        )

    await call("dead-call", "recovered-turn", started)
    assert await agent.tick() == "finishing"
    async with project.coordinator.database.session() as session:
        session.add(
            DeploymentReceiptRow(
                id="orphan-recovery:synthetic",
                action="project.orphans_reconciled",
                result={
                    "project_id": "one",
                    "interrupted_turn_ids": ["recovered-turn"],
                },
                occurred_at_ms=int(started.timestamp() * 1000) + 1000,
            )
        )
    assert await agent.tick() == "transferable"
    # The recovered turn's own later call, and another turn's, still pin.
    await call("live-call", "recovered-turn", started + timedelta(minutes=1))
    await call("other-call", "other-turn", started)
    assert await agent.tick() == "finishing"
    blockers = " ".join((await row(project)).blockers)
    assert "live-call" in blockers and "other-call" in blockers
    assert "dead-call" not in blockers
