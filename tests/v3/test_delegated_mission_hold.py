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


@pytest.mark.parametrize(
    "limit, counter",
    [
        ("max_tool_calls", "execution_tool_calls"),
        ("max_artifact_queries", "artifact_queries"),
    ],
)
async def test_a_mission_fails_only_past_its_call_limit(tmp_path, limit, counter):
    store, chat, missions, run, turn = await _held_after_a_crash(tmp_path, **{limit: 3})

    async def use(calls):
        latest = await store.get(ChatTurn, turn.id)
        await store.update(
            ChatTurn,
            turn.id,
            {"status": ChatTurnStatus.ROUTING, counter: calls},
            expected_revision=latest.revision,
        )
        await asyncio.sleep(0.6)
        return await store.get(AgentRun, run.id)

    await missions.startup()
    # The last allowed call has finished and the supervisor is about to answer.
    assert (await use(3)).status == RunStatus.RUNNING
    ended = await use(4)
    assert ended.status == RunStatus.FAILED
    assert "limit reached" in ended.metadata["final_summary"]
    await missions.shutdown()
    await chat.shutdown()


async def test_a_supervisor_that_used_every_call_answers(tmp_path):
    from nebula.v3.domain import RunBackend
    from tests.v3.test_chat_subagents import (
        RoutedProvider,
        _call,
        _response,
        _setup,
    )

    provider = RoutedProvider(
        parent=[
            _call(
                "start",
                "start_subagent",
                task="Inspect routes.",
                name="Routes",
                context=None,
                capabilities={"tool_names": []},
            ),
            _call("wait", "wait_subagents", subagent_ids=None, mode=None),
            _response(text="First supervisor answer."),
            _response(text="Final Mission result."),
        ],
        child=[_response(text="Routes inspected.")],
    )
    store, project, profile, chat = await _setup(tmp_path, provider)
    missions = DelegatedMissionService(store, chat, None)
    run = await missions.start(
        engagement_id=project.id,
        name="Route review",
        objective="Review the routes",
        backend=RunBackend.NATIVE,
        provider_id=profile.id,
        harness_profile_id=None,
        harness_session_id=None,
        model="model-a",
        subagent_provider_id=None,
        subagent_model=None,
        mcp_server_ids=[],
        stages=[],
        # Subagent tools count as artifact queries.
        budget=RunBudget(max_concurrency=2, max_tool_calls=5, max_artifact_queries=2),
        tools_enabled=False,
        allow_cloud_tool_results=False,
    )
    for _ in range(200):
        ended = await store.get(AgentRun, run.id)
        if ended.status in {RunStatus.COMPLETE, RunStatus.FAILED}:
            break
        await asyncio.sleep(0.05)
    assert ended.metadata.get("final_summary") == "Final Mission result."
    assert ended.status == RunStatus.COMPLETE
    turns = await store.list_session_entities(
        ChatTurn, run.metadata["supervisor_chat_session_id"]
    )
    # The answer that gathers the reports gets what is left, not a new limit.
    limits = [(turn.max_tool_calls, turn.max_artifact_queries) for turn in turns]
    assert limits == [(5, 2), (5, 0)]
    await missions.shutdown()
    await chat.shutdown()
