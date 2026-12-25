"""A decision saved while a Mission is still pausing on it resumes the Mission.

The decision route resumes only a run it finds waiting. A run that recovers, or
has interrupted but not yet saved its pause, is not waiting, so the decision
was recorded and nothing ever resumed the run.
"""

from __future__ import annotations

import asyncio

import pytest

from nebula.v3.api import create_app
from nebula.v3.domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    Engagement,
    RiskClass,
    RunBudget,
    RunStatus,
    ToolCallOrigin,
)
from nebula.v3.missions import MissionComponents, MissionService
from nebula.v3.orchestration import (
    ApprovalRequired,
    SpecialistResult,
    SpecialistRole,
    StaticSupervisor,
)
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import (
    AsyncTestClient as TestClient,
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_missions import RecordingProvider, _auth, _profile

pytestmark = pytest.mark.anyio


class _AskingSpecialist:
    role = SpecialistRole.SCOPE_PLANNING
    allowed_tools = frozenset()

    def __init__(self, store) -> None:
        self.store = store
        self.ran: list[str] = []

    async def run(self, context):
        if context.approval_response is None:
            raise ApprovalRequired(
                await self.store.create(
                    Approval(
                        engagement_id=context.engagement_id,
                        run_id=context.run_id,
                        task_id=context.task.id,
                        origin=ToolCallOrigin.MISSION,
                        risk_class=RiskClass.WORKSPACE_WRITE,
                        exact_request={
                            "tool_name": "run_command",
                            "arguments": {"command": "synthetic"},
                        },
                        policy_rationale="ask",
                        requested_by="specialist",
                    )
                )
            )
        self.ran.append(context.approval_response["status"])
        return SpecialistResult(summary="done", rationale="synthetic")


class _Mission:
    def __init__(self, tmp_path) -> None:
        self.path = tmp_path

    async def open(self) -> _Mission:
        self.store = NebulaStore(self.path / "missions.db")
        self.engagement = await self.store.create(Engagement(name="Pause"))
        self.profile = await _profile(self.store)
        self.specialist = _AskingSpecialist(self.store)
        return self

    def service(self) -> MissionService:
        service = MissionService(
            self.store,
            checkpoint_path=self.path / "checkpoints.db",
            provider_factory=lambda _: RecordingProvider(self.profile),
        )

        async def components(_run, _provider):
            return MissionComponents(
                supervisor=StaticSupervisor(),
                specialists={SpecialistRole.SCOPE_PLANNING: self.specialist},
                context={},
            )

        service._components = components
        return service

    async def start(self, service) -> str:
        run = await service.start_mission(
            engagement_id=self.engagement.id,
            name="m",
            objective="o",
            provider_id=self.profile.id,
            model="security-model",
            budget=RunBudget(
                max_tokens=2_000, max_tool_calls=0, max_delegation_depth=0
            ),
        )
        return run.id

    async def until(self, run_id, *statuses):
        for _ in range(250):
            run = await self.store.get(AgentRun, run_id)
            if run.status in statuses:
                return run
            await asyncio.sleep(0.02)
        raise AssertionError(run.status)

    async def approval(self) -> Approval:
        (approval,) = await self.store.list_entities(Approval)
        return approval

    async def decide(self, client, decision="approve"):
        response = await client.post(
            f"/api/v1/approvals/{(await self.approval()).id}/decision",
            headers=_auth(),
            json={"decision": decision},
        )
        assert response.status_code == 200, response.text

    async def resumes(self, run_id) -> int:
        events = await self.store.replay_events(run_id, limit=1_000)
        return sum(event.event_type == "run.approval_resume_queued" for event in events)


def _hold(target, name):
    """Stop the next call of ``target.name`` before it runs."""

    original = getattr(target, name)
    reached, release = asyncio.Event(), asyncio.Event()

    async def held(*args, **kwargs):
        reached.set()
        await release.wait()
        return await original(*args, **kwargs)

    setattr(target, name, held)
    return reached, release


@pytest.mark.parametrize("decision", ["approve", "reject", "stop"])
async def test_a_decision_made_while_the_mission_recovers_is_applied(
    tmp_path, decision
):
    mission = await _Mission(tmp_path).open()
    first = mission.service()
    run_id = await mission.start(first)
    await mission.until(run_id, RunStatus.WAITING_APPROVAL)
    await first.shutdown()

    service = mission.service()
    reached, release = _hold(service, "_wait_for_start")
    app = create_app(mission.store, auth_token="test-token", mission_service=service)
    async with TestClient(app) as client:
        await asyncio.wait_for(reached.wait(), 5)
        assert (await mission.store.get(AgentRun, run_id)).status == RunStatus.QUEUED
        await mission.decide(client, decision)
        release.set()
        ended = await mission.until(run_id, RunStatus.COMPLETE, RunStatus.CANCELLED)
        # Posting the same decision again changes nothing.
        await mission.decide(client, decision)
        await asyncio.sleep(0.1)
    if decision == "stop":
        assert ended.status == RunStatus.CANCELLED
        assert mission.specialist.ran == []
        assert await mission.resumes(run_id) == 0
    else:
        assert ended.status == RunStatus.COMPLETE
        expected = {"approve": "approved", "reject": "rejected"}[decision]
        assert mission.specialist.ran == [expected]
        assert await mission.resumes(run_id) == 1


@pytest.mark.parametrize("moment", ["before_pause", "after_pause"])
async def test_a_decision_racing_the_first_pause_resumes_once(tmp_path, moment):
    mission = await _Mission(tmp_path).open()
    service = mission.service()
    app = create_app(mission.store, auth_token="test-token", mission_service=service)
    async with TestClient(app) as client:
        if moment == "before_pause":
            # The graph interrupted; the run is not saved as waiting yet.
            original = mission.store.update_with_event
            reached, release = asyncio.Event(), asyncio.Event()

            async def held(*args, **kwargs):
                if kwargs.get("event_type") == "run.waiting_approval":
                    reached.set()
                    await release.wait()
                return await original(*args, **kwargs)

            mission.store.update_with_event = held
        else:
            # The run is saved as waiting; its worker has not let go of it.
            reached, release = _hold(service, "_discard_finished_checkpoints")
        run_id = await mission.start(service)
        await asyncio.wait_for(reached.wait(), 5)
        await mission.decide(client)
        release.set()
        await mission.until(run_id, RunStatus.COMPLETE)
    assert mission.specialist.ran == ["approved"]
    assert await mission.resumes(run_id) == 1


async def test_a_resume_core_never_delivered_is_made_again(tmp_path):
    """Core stopped after recording the resume and before the graph took it."""

    mission = await _Mission(tmp_path).open()
    first = mission.service()
    run_id = await mission.start(first)
    await mission.until(run_id, RunStatus.WAITING_APPROVAL)

    async def lost(*_args):
        return None

    first._resume_execute = lost
    approval = await mission.approval()
    approval = await mission.store.update(
        Approval,
        approval.id,
        {"status": ApprovalStatus.APPROVED, "decided_by": "operator"},
        expected_revision=approval.revision,
    )
    await first.resume_after_approval(approval, actor_id="operator")
    await first.shutdown()

    service = mission.service()
    await service.startup()
    await mission.until(run_id, RunStatus.COMPLETE)
    assert mission.specialist.ran == ["approved"]
    await service.shutdown()


@pytest.mark.parametrize("ending", ["stopped", "failed"])
async def test_an_ended_mission_leaves_no_pending_approval(tmp_path, ending):
    mission = await _Mission(tmp_path).open()
    service = mission.service()
    run_id = await mission.start(service)
    await mission.until(run_id, RunStatus.WAITING_APPROVAL)
    other = await mission.store.create(
        (await mission.approval()).model_copy(
            update={"id": "other", "run_id": "another-run"}
        )
    )
    if ending == "stopped":
        await service.stop_mission(run_id, reason="Not needed", actor_id="operator")
    else:
        await service._finalize_failed(run_id, "Not needed")

    cards = {card.id: card for card in await mission.store.list_entities(Approval)}
    assert cards.pop(other.id).status == ApprovalStatus.PENDING
    (card,) = cards.values()
    assert card.status == ApprovalStatus.CANCELLED
    assert (card.decided_by, card.decision_note) == ("mission-runtime", "Not needed")
    await service.shutdown()
