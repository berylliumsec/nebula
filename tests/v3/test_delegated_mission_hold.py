"""A delegated Mission stays watched while Core will resume its supervisor."""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from datetime import timedelta

import pytest

from nebula.v3.chat import ChatService
from nebula.v3.domain import (
    AgentRun,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    ProjectHold,
    RunBudget,
    RunStatus,
    Task,
    TaskStatus,
    utc_now,
)
from nebula.v3.mission_delegation import (
    RESUME_START_GRACE,
    DelegatedMissionService,
    core_still_resumes,
)
from nebula.v3.recovery_markers import OPERATOR_RECOVERY_STOP
from nebula.v3.storage import NebulaStore
from tests.v3.test_chat import _profile

pytestmark = pytest.mark.anyio


async def _held_after_a_crash(tmp_path, **budget):
    """The restarted Core: a held project whose supervisor turn was running."""

    store = NebulaStore(tmp_path / "delegated.db")
    engagement = await store.create(Engagement(name="Held"))
    profile = await store.create(_profile(local=True))
    owner = {
        "engagement_id": engagement.id,
        "provider_profile_id": profile.id,
        "model": "m",
    }
    session = await store.create(ChatSession(title="Supervisor", **owner))
    turn = await store.create(
        ChatTurn(session_id=session.id, status=ChatTurnStatus.ROUTING, **owner)
    )
    run = await store.create(
        AgentRun(
            engagement_id=engagement.id,
            objective="Supervise",
            status=RunStatus.RUNNING,
            supervisor_provider_id=profile.id,
            supervisor_model="m",
            started_at=utc_now(),
            budget=RunBudget(**budget),
            metadata={
                "supervisor_mode": "conversation",
                "supervisor_chat_session_id": session.id,
                "supervisor_chat_turn_id": turn.id,
                "stages": [],
            },
        )
    )
    await store.create(
        Task(
            id=f"supervisor-{run.id}",
            engagement_id=engagement.id,
            run_id=run.id,
            specialist_role="supervisor",
            title="Mission supervisor",
            instructions="Supervise",
            status=TaskStatus.RUNNING,
            started_at=run.started_at,
        )
    )
    await store.create(ProjectHold(engagement_id=engagement.id, reason="Deployment"))
    chat = ChatService(store, provider_factory=lambda _: None)
    await chat.startup()
    await chat.resume_turns_stopped_by_core()
    assert (await store.get(ChatTurn, turn.id)).status == ChatTurnStatus.INTERRUPTED
    return store, chat, DelegatedMissionService(store, chat, None), run, turn


async def test_a_held_supervisor_keeps_its_mission_running(tmp_path):
    store, chat, missions, run, turn = await _held_after_a_crash(tmp_path)
    await missions.startup()
    await asyncio.sleep(0.6)

    assert run.id in missions._watchers
    assert (await store.get(AgentRun, run.id)).status == RunStatus.RUNNING
    task = await store.get(Task, f"supervisor-{run.id}")
    assert task.status == TaskStatus.RUNNING

    # Stop also ends the turn, so nothing resumes it after the release.
    stopped = await missions.stop(run.id, reason="Stopped by operator")
    assert stopped.status == RunStatus.CANCELLED
    assert (await store.get(ChatTurn, turn.id)).status == ChatTurnStatus.CANCELLED
    await missions.shutdown()
    await chat.shutdown()


async def test_a_held_mission_keeps_its_budget(tmp_path):
    store, chat, missions, run, turn = await _held_after_a_crash(
        tmp_path, max_duration_seconds=1
    )
    await missions.startup()
    for _ in range(100):
        ended = await store.get(AgentRun, run.id)
        if ended.status != RunStatus.RUNNING:
            break
        await asyncio.sleep(0.05)
    assert ended.status == RunStatus.FAILED
    assert ended.metadata["final_summary"] == "Mission duration limit reached"
    assert (await store.get(ChatTurn, turn.id)).status == ChatTurnStatus.CANCELLED
    await missions.shutdown()
    await chat.shutdown()


async def test_only_a_turn_core_resumes_keeps_the_mission_open(tmp_path):
    store, chat, _missions, _run, saved = await _held_after_a_crash(tmp_path)
    turn = await store.get(ChatTurn, saved.id)
    recovery = turn.request_snapshot["recovery"]

    def changed(snapshot=None, **recovered):
        return turn.model_copy(
            update={
                "request_snapshot": {
                    **turn.request_snapshot,
                    **(snapshot or {}),
                    "recovery": {**recovery, **recovered},
                }
            }
        )

    now = utc_now()
    assert core_still_resumes(turn)
    # Its resume is under way: the turn leaves this state in a moment.
    assert core_still_resumes(changed(auto_resume_attempted_at=now.isoformat()))
    lost = now - RESUME_START_GRACE - timedelta(seconds=1)
    assert not core_still_resumes(changed(auto_resume_attempted_at=lost.isoformat()))
    assert not core_still_resumes(changed(cause="runtime_loss"))
    assert not core_still_resumes(changed({OPERATOR_RECOVERY_STOP: now.isoformat()}))
    await chat.shutdown()
