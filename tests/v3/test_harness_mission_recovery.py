"""Harness Missions after a restart, a limit or a stop, and imported sessions."""

import asyncio

import pytest

from nebula.v3.domain import (
    AgentRun,
    Engagement,
    HarnessKind,
    HarnessProfile,
    HarnessSession,
    HarnessTurn,
    HarnessTurnStatus,
    RunBudget,
    RunStatus,
)
from nebula.v3.harnesses import (
    HarnessEvent,
    HarnessInstructionContextLost,
    HarnessRuntimeService,
)
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_harnesses import (
    CredentialStore,
    FakeAdapter,
    FakeConnection,
    _runtime,
)

pytestmark = pytest.mark.anyio
STAGES = [
    {"title": "A", "objective": "first"},
    {"title": "B", "objective": "second"},
]


class Blocking(FakeAdapter):
    async def open(self, request):
        class Connection(FakeConnection):
            async def run_turn(self, prompt, *, model, images=None):
                self.prompts.append(prompt)
                yield HarnessEvent(type="started")
                await asyncio.Event().wait()

        connection = Connection(request)
        self.connections.append(connection)
        return connection


async def _turns(store, run):
    found = await store.find_entities(HarnessTurn, {"run_id": run.id})
    return sorted(found, key=lambda turn: turn.metadata["mission_stage_index"])


async def _wait(condition):
    for _ in range(500):
        if await condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached")


async def _start(runtime, project, profile, **values):
    return await runtime.start_mission(
        engagement_id=project.id,
        objective="Synthetic objective",
        profile_id=profile.id,
        model=None,
        budget=values.pop("budget", RunBudget()),
        **values,
    )


async def _restart(store, tmp_path, adapter):
    """A new Core on the same store; the old process is simply gone."""
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: adapter,
    )
    await runtime.startup()
    return runtime


async def _finished(store, run):
    async def ended():
        # The run is saved just before its last stage.
        return (await _turns(store, run))[-1].status == HarnessTurnStatus.COMPLETE

    await _wait(ended)
    assert (await store.get(AgentRun, run.id)).status == RunStatus.COMPLETE


@pytest.mark.parametrize("completed_stages", [0, 1])
async def test_restart_continues_a_mission_at_its_first_unsent_stage(
    tmp_path, completed_stages
):
    store, project, profile, _, adapter, runtime = await _runtime(tmp_path)
    real, started = runtime.stream_turn, []

    async def dies(turn_id):
        started.append(turn_id)
        if len(started) > completed_stages:
            await asyncio.Event().wait()
        async for event in real(turn_id):
            yield event

    runtime.stream_turn = dies
    run = await _start(runtime, project, profile, stages=STAGES)

    async def died():
        return len(started) > completed_stages

    await _wait(died)
    runtime._mission_tasks[run.id].cancel()
    fresh = FakeAdapter()
    restarted = await _restart(store, tmp_path, fresh)
    await _finished(store, run)

    turns = await _turns(store, run)
    assert [turn.status for turn in turns] == [HarnessTurnStatus.COMPLETE] * 2
    # Each stage reached the vendor once across both Cores.
    before = [p for item in adapter.connections for p in item.prompts]
    after = [p for item in fresh.connections for p in item.prompts]
    assert (len(before), len(after)) == (completed_stages, 2 - completed_stages)
    await runtime.shutdown()
    await restarted.shutdown()


async def test_restart_never_continues_past_a_stage_that_may_have_acted(tmp_path):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    runtime.adapter_factory = lambda _: Blocking()
    run = await _start(runtime, project, profile, stages=STAGES)

    async def running():
        return (await _turns(store, run))[0].status == HarnessTurnStatus.RUNNING

    await _wait(running)
    fresh = FakeAdapter()
    restarted = await _restart(store, tmp_path, fresh)
    assert (await store.get(AgentRun, run.id)).status == RunStatus.INTERRUPTED
    assert [turn.status for turn in await _turns(store, run)] == [
        HarnessTurnStatus.INTERRUPTED,
        HarnessTurnStatus.CANCELLED,
    ]
    assert fresh.connections == []
    await runtime.shutdown()
    await restarted.shutdown()


@pytest.mark.parametrize(
    ("how", "status", "event"),
    [
        ("shutdown", RunStatus.INTERRUPTED, None),
        ("failed", RunStatus.INTERRUPTED, None),
        ("duration", RunStatus.FAILED, "run.failed"),
        ("cancel_turn", RunStatus.CANCELLED, "run.cancelled"),
    ],
)
async def test_an_ended_mission_leaves_no_stage_queued(tmp_path, how, status, event):
    store, project, profile, _, _, runtime = await _runtime(
        tmp_path, fail=how == "failed"
    )
    if how != "failed":
        runtime.adapter_factory = lambda _: Blocking()
    budget = RunBudget(max_duration_seconds=1 if how == "duration" else None)
    run = await _start(runtime, project, profile, stages=STAGES, budget=budget)
    task = runtime._mission_tasks[run.id]
    if how in {"shutdown", "cancel_turn"}:

        async def running():
            return (await _turns(store, run))[0].status == HarnessTurnStatus.RUNNING

        await _wait(running)
    if how == "shutdown":
        await runtime.shutdown()
    elif how == "cancel_turn":
        await runtime.cancel_turn((await _turns(store, run))[0].id, reason="stop")
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 20)

    assert (await store.get(AgentRun, run.id)).status == status
    ends = {"run.failed", "run.cancelled", "run.completed"}
    recorded = [item.event_type for item in await store.replay_events(run.id)]
    assert [name for name in recorded if name in ends] == ([event] if event else [])
    assert (await _turns(store, run))[1].status == HarnessTurnStatus.CANCELLED
    assert not (await runtime.session_activity(run.harness_session_id)).busy
    latest = await store.get(Engagement, project.id)
    archived = await store.update(
        Engagement,
        latest.id,
        {"status": "archived"},
        expected_revision=latest.revision,
    )
    await store.delete_archived_engagement(
        archived.id, expected_revision=archived.revision
    )
    if how != "shutdown":
        await runtime.shutdown()


@pytest.mark.parametrize("how", ["failed", "shutdown", "duration"])
async def test_an_occurrence_that_broke_off_says_that_its_series_ended(tmp_path, how):
    store, project, profile, _, adapter, runtime = await _runtime(
        tmp_path, fail=how == "failed"
    )
    if how != "failed":
        runtime.adapter_factory = lambda _: Blocking()
    budget = RunBudget(max_duration_seconds=1 if how == "duration" else None)
    run = await _start(
        runtime, project, profile, budget=budget, repeat_interval_seconds=3_600
    )
    task = runtime._mission_tasks[run.id]
    if how == "shutdown":

        async def running():
            return (await _turns(store, run))[0].status == HarnessTurnStatus.RUNNING

        await _wait(running)
        await runtime.shutdown()
        await (await _restart(store, tmp_path, adapter)).shutdown()
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 20)
    ended = await store.get(AgentRun, run.id)
    word = "failed" if how == "duration" else "was interrupted"
    assert ended.metadata["recurrence_error"].startswith(f"this run {word}")
    assert "recurrence_pending" not in ended.metadata
    events = [item.event_type for item in await store.replay_events(run.id)]
    assert events.count("run.recurrence_failed") == 1
    await runtime.shutdown()


async def _import(runtime, project, profile):
    return await runtime.import_external_session(
        engagement_id=project.id,
        profile_id=profile.id,
        external_session_id="vendor-old",
        display_name="Old work",
        model=None,
    )


async def _send(runtime, project, profile, session_id, chat_id=None):
    chat, _, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="Continue what we did",
        chat_session_id=chat_id,
        harness_session_id=None if chat_id else session_id,
        mcp_server_ids=[],
    )
    return chat, [event async for event in runtime.stream_turn(turn.id)]


async def test_first_message_resumes_an_imported_session_with_instructions(tmp_path):
    store, project, profile, _, adapter, runtime = await _runtime(tmp_path)
    imported = await _import(runtime, project, profile)
    chat, _ = await _send(runtime, project, profile, imported.id)
    await _send(runtime, project, profile, imported.id, chat.id)

    opened = {c.request.session.external_session_id for c in adapter.connections}
    prompts = [prompt for c in adapter.connections for prompt in c.prompts]
    assert "vendor-old" in opened
    # Codex may keep its thread's old instructions: the first prompt has ours.
    assert prompts[0].index("Nebula") < prompts[0].index("BEGIN OPERATOR REQUEST")
    assert prompts[1].startswith("BEGIN OPERATOR REQUEST")
    saved = await store.get(HarnessSession, imported.id)
    assert saved.metadata["instruction_channel"]
    await runtime.shutdown()


async def test_history_an_import_cannot_keep_is_reported(tmp_path):
    store, project, profile, _, adapter, runtime = await _runtime(tmp_path)
    real = adapter.open

    async def refuses_resume(request):
        if request.session.external_session_id:
            raise HarnessInstructionContextLost("no instruction channel")
        return await real(request)

    adapter.open = refuses_resume
    imported = await _import(runtime, project, profile)
    chat, events = await _send(runtime, project, profile, imported.id)
    _, later = await _send(runtime, project, profile, imported.id, chat.id)

    def reported(items):
        return [e for e in items if e.payload.get("reason") == "imported_history_left"]

    assert len(reported(events)) == 1
    assert reported(later) == []
    await runtime.shutdown()


async def test_closed_import_can_be_imported_again(tmp_path):
    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    first = await _import(runtime, project, profile)
    await runtime.close_session(first.id)
    again = await _import(runtime, project, profile)
    assert again.id != first.id
    assert (await _import(runtime, project, profile)).id == again.id
    assert (await store.get(HarnessProfile, profile.id)).kind == (
        HarnessKind.CODEX_APP_SERVER
    )
    _, events = await _send(runtime, project, profile, again.id)
    assert events[-1].type != "error"
    await runtime.shutdown()


@pytest.mark.parametrize("session_open", [True, False])
async def test_retrying_a_turn_repeats_the_whole_mission_request(
    tmp_path, monkeypatch, session_open
):
    from nebula.v3.domain import HarnessSessionStatus, RunBackend

    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    autonomy = {
        "session_id": "browser-1",
        "targets": ["https://example.test"],
    }
    session = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id=profile.id,
            model="m",
            status=HarnessSessionStatus.IDLE
            if session_open
            else HarnessSessionStatus.CLOSED,
        )
    )
    prior = await store.create(
        AgentRun(
            engagement_id=project.id,
            objective="overall",
            status=RunStatus.FAILED,
            backend=RunBackend.HARNESS,
            supervisor_model="m",
            harness_profile_id=profile.id,
            harness_session_id=session.id,
            budget=RunBudget(max_tool_calls=4),
            metadata={
                "name": "Nightly audit",
                "stages": STAGES,
                "browser_autonomy": autonomy,
            },
            runtime_snapshot={
                "mcp_server_ids": ["server-1"],
                "runtime_options": {"reasoning_effort": "high", "service_tier": "fast"},
            },
        )
    )
    turn = await store.create(
        HarnessTurn(
            engagement_id=project.id,
            harness_session_id=session.id,
            run_id=prior.id,
            status=HarnessTurnStatus.FAILED,
            prompt="overall",
            origin="mission",
        )
    )
    seen = {}

    async def start_mission(**request):
        seen.update(request)
        raise RuntimeError("captured")

    monkeypatch.setattr(runtime, "start_mission", start_mission)
    with pytest.raises(RuntimeError, match="captured"):
        await runtime.retry_turn(turn.id, actor_id="operator")

    assert (seen["name"], seen["stages"]) == ("Nightly audit", STAGES)
    assert seen["browser_autonomy"].session_id == "browser-1"
    assert seen["budget"] == prior.budget
    assert seen["retry_of_run_id"] == prior.id
    frozen = (
        seen["harness_session_id"] if session_open else None,
        seen["mcp_server_ids"],
        seen["reasoning_effort"],
        seen["service_tier"],
    )
    # An open session is continued with the options it was frozen with.
    assert frozen == (
        (session.id, None, None, None)
        if session_open
        else (None, ["server-1"], "high", "fast")
    )
    await runtime.shutdown()


async def test_a_harness_series_survives_an_occurrence_that_could_not_be_scheduled(
    tmp_path,
):
    store, project, profile, _, adapter, runtime = await _runtime(tmp_path)

    async def enable(value):
        latest = await store.get(HarnessProfile, profile.id)
        await store.update(
            HarnessProfile,
            profile.id,
            {"enabled": value},
            expected_revision=latest.revision,
        )

    async def successors():
        return [
            item
            for item in await store.list_entities(AgentRun)
            if item.metadata.get("recurrence_of_run_id") == run.id
        ]

    run = await _start(runtime, project, profile, repeat_interval_seconds=3_600)
    # The operator disables the profile while this occurrence runs.
    await enable(False)
    await asyncio.wait_for(runtime._mission_tasks[run.id], 30)
    completed = await store.get(AgentRun, run.id)
    assert completed.status == RunStatus.COMPLETE
    assert "disabled" in completed.metadata["recurrence_error"]
    event = (await store.replay_events(run.id))[-1]
    assert event.event_type == "run.recurrence_failed"
    assert "next occurrence was not scheduled" in event.payload["summary"]
    assert await successors() == []
    await runtime.shutdown()

    await enable(True)
    for _ in range(2):
        # The second start finds the saved occurrence and adds no other.
        restarted = await _restart(store, tmp_path, adapter)

        async def scheduled():
            return len(await successors()) == 1

        await _wait(scheduled)

        async def settled():
            marks = (await store.get(AgentRun, run.id)).metadata
            return not {"recurrence_error", "recurrence_pending"} & marks.keys()

        await _wait(settled)
        await restarted._schedule_harness_recurrence(completed)
        await restarted.shutdown()
    [successor] = await successors()
    assert successor.status == RunStatus.QUEUED
