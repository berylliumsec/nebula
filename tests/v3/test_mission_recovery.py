"""Missions after an approval, a restart or a long wait.

Every way a Mission finishes releases its browser and saves its next
occurrence once; a run that never started starts, one that did recovers; and
the browser lease covers the run, not the wait before it.
"""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest

import nebula.v3.browser_automation as browser_module
import nebula.v3.missions as missions_module
from nebula.v3.browser_automation import (
    BrowserAutomationRequestError,
    BrowserAutomationService,
    BrowserAutonomyRequestModel,
)
from nebula.v3.domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    BrowserAutomationLeaseStatus,
    Engagement,
    RiskClass,
    RunBudget,
    RunStatus,
    ScopePolicy,
    Task,
    utc_now,
)
from nebula.v3.missions import (
    RECURRENCE_PENDING,
    MissionCapacityError,
    MissionConfigurationError,
    MissionService,
)
from nebula.v3.notebook_mcp import NotebookMcpTools
from nebula.v3.orchestration import MissionNotCheckpointed
from nebula.v3.storage import NebulaStore
from tests.v3.test_missions import (
    BlockingProvider,
    RecordingProvider,
    _browser_autonomy,
    _browser_mission_project,
    _profile,
    _run_leases,
)

pytestmark = pytest.mark.anyio

DAY = 86_400


class _Runtime:
    """Finishes, pauses or blocks a run, and records what Core asked of it."""

    def __init__(self, store, start, calls, on_run=None):
        self.store, self.on_start, self.calls = store, start, calls
        self.on_run = on_run

    async def _complete(self, run_id):
        if self.on_run is not None:
            await self.on_run(run_id)
        run = await self.store.get(AgentRun, run_id)
        await self.store.update(
            AgentRun,
            run_id,
            {"status": RunStatus.COMPLETE, "completed_at": utc_now()},
            expected_revision=run.revision,
        )
        return {}

    async def start(self, *, run_id, **_):
        self.calls.append("start")
        if self.on_start == "approval":
            return {"__interrupt__": [1]}
        if self.on_start == "block":
            await asyncio.Event().wait()
        return await self._complete(run_id)

    async def resume(self, run_id, _response):
        self.calls.append("resume")
        return await self._complete(run_id)

    async def recover(self, run_id):
        self.calls.append("recover")
        if self.on_start == "no-checkpoint":
            raise MissionNotCheckpointed("nothing saved")
        return await self._complete(run_id)


def _service(store, tmp_path, provider, start="complete", calls=None, on_run=None, **k):
    @asynccontextmanager
    async def factory(**_):
        yield _Runtime(store, start, calls if calls is not None else [], on_run)

    return MissionService(
        store,
        checkpoint_path=tmp_path / "checkpoints.db",
        provider_factory=lambda _: provider,
        runtime_factory=factory,
        **k,
    )


async def _project(tmp_path):
    store = NebulaStore(tmp_path / "missions.db")
    engagement = await store.create(Engagement(name="Recovery"))
    profile = await _profile(store)
    return store, engagement, profile, RecordingProvider(profile)


async def _start(service, engagement, profile, **changes):
    return await service.start_mission(
        engagement_id=engagement.id,
        objective="Review the scope",
        provider_id=profile.id,
        model="security-model",
        budget=RunBudget(
            max_duration_seconds=30,
            max_tokens=2_000,
            max_tool_calls=0,
            max_delegation_depth=0,
        ),
        **changes,
    )


async def _until(store, run_id, *statuses):
    for _ in range(500):
        run = await store.get(AgentRun, run_id)
        if run.status in statuses:
            return run
        await asyncio.sleep(0.01)
    raise AssertionError(run.status)


async def _settled(store, run_id):
    """Wait until a finished run released its browser and saved its successor."""

    for _ in range(500):
        run = await store.get(AgentRun, run_id)
        leases = await _run_leases(store, run_id, run.engagement_id)
        if RECURRENCE_PENDING not in run.metadata and all(
            lease.status != BrowserAutomationLeaseStatus.ACTIVE for lease in leases
        ):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the finished run was never settled")


async def _approve(store, service, run):
    # The start's own bookkeeping ends just after the status is saved.
    for _ in range(500):
        if run.id not in service._tasks:
            break
        await asyncio.sleep(0.01)
    approval = await store.create(
        Approval(
            engagement_id=run.engagement_id,
            run_id=run.id,
            status=ApprovalStatus.APPROVED,
            risk_class=RiskClass.LOCAL_READ,
            exact_request={},
            policy_rationale="bounded",
            requested_by="supervisor",
            decided_by="operator",
            decided_at=utc_now(),
        )
    )
    await service.resume_after_approval(approval)


async def _successors(store, run_id):
    return [
        run
        for run in await store.list_entities(AgentRun)
        if run.metadata.get("recurrence_of_run_id") == run_id
    ]


@pytest.mark.parametrize("path", ["approval", "restart"])
async def test_a_recurring_mission_keeps_repeating_after(tmp_path, path):
    store, engagement, profile, provider = await _project(tmp_path)
    service = _service(
        store, tmp_path, provider, "approval" if path == "approval" else "block"
    )
    run = await _start(service, engagement, profile, repeat_interval_seconds=DAY)
    if path == "approval":
        await _approve(
            store, service, await _until(store, run.id, RunStatus.WAITING_APPROVAL)
        )
    else:
        await _until(store, run.id, RunStatus.PLANNING)
        await service.shutdown()
        service = _service(store, tmp_path, provider)
        await service.startup()
    done = await _until(store, run.id, RunStatus.COMPLETE)
    await _settled(store, run.id)
    [successor] = await _successors(store, run.id)
    assert successor.status == RunStatus.QUEUED
    assert successor.id in service._scheduled_tasks
    assert RECURRENCE_PENDING not in (await store.get(AgentRun, run.id)).metadata

    # Two workers, or a repeated recovery, schedule the same occurrence.
    other = _service(store, tmp_path, provider)
    await asyncio.gather(
        service._schedule_recurrence(done), other._schedule_recurrence(done)
    )
    assert [item.id for item in await _successors(store, run.id)] == [successor.id]
    await other.shutdown()
    await service.shutdown()


@pytest.mark.parametrize("at_startup", [False, True])
async def test_a_failed_occurrence_says_that_its_series_ended(tmp_path, at_startup):
    store, engagement, profile, provider = await _project(tmp_path)

    async def fails(_run_id):
        raise RuntimeError("the model is gone")

    service = _service(store, tmp_path, provider, on_run=fails)
    if at_startup:
        # The Core that ran it stopped before it could say so.
        service._record_series_end = lambda _run_id: asyncio.sleep(0)
    run = await _start(service, engagement, profile, repeat_interval_seconds=DAY)
    await _until(store, run.id, RunStatus.FAILED)
    await _settled(store, run.id) if not at_startup else await asyncio.sleep(0.1)
    await service.shutdown()
    for _ in range(2):
        again = _service(store, tmp_path, provider)
        await again.startup()
        await again.shutdown()

    failed = await store.get(AgentRun, run.id)
    assert "the model is gone" in failed.metadata["recurrence_error"]
    assert RECURRENCE_PENDING not in failed.metadata
    events = [item.event_type for item in await store.replay_events(run.id)]
    assert events.count("run.recurrence_failed") == 1
    assert await _successors(store, run.id) == []


@pytest.mark.parametrize("late", [timedelta(minutes=50), timedelta(days=2, hours=1)])
async def test_a_daily_mission_keeps_its_time_of_day(tmp_path, late):
    store, engagement, profile, provider = await _project(tmp_path)
    service = _service(store, tmp_path, provider)
    due = utc_now() - late
    run = await _start(
        service,
        engagement,
        profile,
        scheduled_for=due,
        repeat_interval_seconds=DAY,
    )
    await _until(store, run.id, RunStatus.COMPLETE)
    await _settled(store, run.id)
    [successor] = await _successors(store, run.id)
    expected = due + timedelta(days=late.days + 1)
    assert successor.metadata["scheduled_for"] == expected.isoformat()
    await service.shutdown()


async def test_two_workers_scheduling_at_once_save_one_occurrence(tmp_path):
    store, engagement, profile, provider = await _project(tmp_path)
    prior = await store.create(
        AgentRun(
            engagement_id=engagement.id,
            objective="Review",
            status=RunStatus.COMPLETE,
            supervisor_provider_id=profile.id,
            supervisor_model="security-model",
            budget=RunBudget(max_tool_calls=0, max_delegation_depth=0),
            metadata={
                "origin": "api",
                "repeat_interval_seconds": DAY,
                RECURRENCE_PENDING: True,
            },
        )
    )
    workers = [_service(store, tmp_path, provider) for _ in range(2)]
    await asyncio.gather(*(item._schedule_recurrence(prior) for item in workers))

    [successor] = await _successors(store, prior.id)
    owners = [item for item in workers if successor.id in item._scheduled_tasks]
    assert len(owners) == 1
    assert "recurrence_error" not in (await store.get(AgentRun, prior.id)).metadata
    for item in workers:
        await item.shutdown()


@pytest.mark.parametrize("pending", [True, False])
async def test_startup_finishes_an_unsaved_occurrence_but_revives_no_old_series(
    tmp_path, pending
):
    """Core stopped between a completion and its next occurrence. A series an
    older Core dropped has no mark, and stays as the operator left it."""

    store, engagement, profile, provider = await _project(tmp_path)
    prior = await store.create(
        AgentRun(
            engagement_id=engagement.id,
            objective="Review",
            status=RunStatus.COMPLETE,
            supervisor_provider_id=profile.id,
            supervisor_model="security-model",
            budget=RunBudget(max_tool_calls=0, max_delegation_depth=0),
            metadata={
                "origin": "api",
                "repeat_interval_seconds": DAY,
                **({RECURRENCE_PENDING: True} if pending else {}),
            },
        )
    )
    service = _service(store, tmp_path, provider)
    await service.startup()
    successors = await _successors(store, prior.id)
    assert len(successors) == int(pending)
    if pending:
        # A cancelled occurrence ends the series, even if the mark survived.
        await service.stop_mission(successors[0].id)
        latest = await store.get(AgentRun, prior.id)
        await store.update(
            AgentRun,
            prior.id,
            {"metadata": {**latest.metadata, RECURRENCE_PENDING: True}},
            expected_revision=latest.revision,
        )
        again = _service(store, tmp_path, provider)
        await again.startup()
        assert len(await _successors(store, prior.id)) == 1
        await again.shutdown()
    await service.shutdown()


async def test_a_scheduled_run_restarted_during_recovery_still_recovers(tmp_path):
    store, engagement, profile, provider = await _project(tmp_path)
    first = _service(store, tmp_path, provider, "block")
    run = await _start(
        first,
        engagement,
        profile,
        scheduled_for=utc_now() + timedelta(milliseconds=50),
    )
    await _until(store, run.id, RunStatus.PLANNING)
    await first.shutdown()
    # The second Core stops while the recovery still waits for a slot.
    second = _service(store, tmp_path, provider)
    second._scheduled_recover = lambda *_: asyncio.sleep(0)
    await second.startup()
    await second.shutdown()
    assert (await store.get(AgentRun, run.id)).status == RunStatus.QUEUED

    calls: list[str] = []
    third = _service(store, tmp_path, provider, calls=calls)
    await third.startup()
    await _until(store, run.id, RunStatus.COMPLETE)
    await third.shutdown()
    assert calls == ["recover"]


async def test_a_queued_run_that_never_started_starts_after_a_restart(tmp_path):
    """The real runtime: a recovery without a checkpoint would fail the run."""

    store, engagement, profile, provider = await _project(tmp_path)
    blocking = BlockingProvider(profile)
    path = tmp_path / "real-checkpoints.db"
    first = MissionService(
        store,
        checkpoint_path=path,
        provider_factory=lambda _: blocking,
        max_active_missions=1,
    )
    running = await _start(first, engagement, profile)
    await asyncio.to_thread(blocking.started.wait, 10)
    first.max_active_missions = 2
    waiting = await _start(first, engagement, profile)
    first.max_active_missions = 1
    await asyncio.sleep(0.2)
    await first.shutdown()
    assert (await store.get(AgentRun, waiting.id)).started_at is None

    # One at a time: a restored run waits for capacity too.
    second = MissionService(
        store,
        checkpoint_path=path,
        provider_factory=lambda _: provider,
        max_active_missions=1,
    )
    await second.startup()
    for run in (waiting, running):
        done = await _until(store, run.id, RunStatus.COMPLETE, RunStatus.FAILED)
        assert done.status == RunStatus.COMPLETE, done.metadata.get("error")
    events = [item.event_type for item in await store.replay_events(waiting.id)]
    assert events.count("run.started") == 1
    assert "run.recovery_queued" not in events
    await second.shutdown()


@pytest.mark.parametrize("worked", [False, True])
async def test_a_run_without_a_checkpoint_starts_only_if_nothing_ran(tmp_path, worked):
    """Core stopped after claiming the run. A saved task means work may have
    run, so a missing checkpoint fails the run instead of repeating it."""

    store, engagement, profile, provider = await _project(tmp_path)
    run = await store.create(
        AgentRun(
            engagement_id=engagement.id,
            objective="Review",
            status=RunStatus.PLANNING,
            started_at=utc_now(),
            supervisor_provider_id=profile.id,
            supervisor_model="security-model",
            metadata={"origin": "api"},
        )
    )
    if worked:
        await store.create(
            Task(
                engagement_id=engagement.id,
                run_id=run.id,
                specialist_role="scope_planning",
                title="Stage",
                instructions="Inspect",
            )
        )
    calls: list[str] = []
    service = _service(store, tmp_path, provider, "no-checkpoint", calls)
    await service.startup()
    done = await _until(store, run.id, RunStatus.COMPLETE, RunStatus.FAILED)
    await service.shutdown()
    assert done.status == (RunStatus.FAILED if worked else RunStatus.COMPLETE)
    assert ("start" in calls) is not worked


@pytest.mark.parametrize("claim", ["start", "recovery"])
async def test_a_worker_that_lost_the_claim_leaves_the_run_running(tmp_path, claim):
    store, engagement, profile, provider = await _project(tmp_path)
    run = await store.create(
        AgentRun(
            engagement_id=engagement.id,
            objective="Review",
            status=RunStatus.RUNNING,
            started_at=utc_now(),
            supervisor_provider_id=profile.id,
            supervisor_model="security-model",
            metadata={"origin": "api"},
        )
    )
    calls: list[str] = []
    service = _service(store, tmp_path, provider, calls=calls)
    if claim == "start":
        await service._execute(run, provider)
    else:
        await service._recover_execute(run.id, provider)
    assert calls == []
    assert await store.get(AgentRun, run.id) == run
    await service.shutdown()


async def _browser_mission(tmp_path, **changes):
    store = NebulaStore(tmp_path / "browser.db")
    project, session, profile = await _browser_mission_project(store)
    provider = RecordingProvider(profile)
    automation = BrowserAutomationService(store)
    autonomy = BrowserAutonomyRequestModel(
        **{**_browser_autonomy(session), "duration_seconds": 3_600, **changes}
    )
    return store, project, profile, provider, automation, autonomy


def _pass_time(monkeypatch, delta) -> None:
    for module in (browser_module, missions_module):
        monkeypatch.setattr(module, "utc_now", lambda: utc_now() + delta)


async def test_a_scheduled_browser_lease_covers_the_run_not_the_wait(
    tmp_path, monkeypatch
):
    store, project, profile, provider, automation, autonomy = await _browser_mission(
        tmp_path
    )
    first = _service(store, tmp_path, provider, browser_automation_service=automation)
    run = await _start(
        first,
        project,
        profile,
        scheduled_for=utc_now() + timedelta(hours=2),
        browser_autonomy=autonomy,
    )
    # The approval grants nothing before the run starts, and does not lapse.
    with pytest.raises(BrowserAutomationRequestError, match="still waiting"):
        await automation.active_lease_for_run(run.id)
    await first.shutdown()
    _pass_time(monkeypatch, timedelta(hours=4))
    [waiting] = (await automation.status(project.id, run_id=run.id)).leases
    assert waiting.status == BrowserAutomationLeaseStatus.ACTIVE

    seen = []

    async def use_browser(run_id):
        lease = await automation.active_lease_for_run(run_id)
        seen.append(lease)
        # A second start of the same lease gives it no more time.
        assert await automation.begin_lease(run_id) == lease

    second = _service(
        store,
        tmp_path,
        provider,
        on_run=use_browser,
        browser_automation_service=automation,
    )
    await second.startup()
    done = await _until(store, run.id, RunStatus.COMPLETE, RunStatus.FAILED)
    await _settled(store, run.id)
    await second.shutdown()
    assert done.status == RunStatus.COMPLETE, done.metadata.get("error")
    [lease] = seen
    left = (lease.expires_at - browser_module.utc_now()).total_seconds()
    assert 3_500 < left <= 3_600
    assert lease.max_commands == autonomy.max_commands
    [ended] = await _run_leases(store, run.id, project.id)
    assert ended.status == BrowserAutomationLeaseStatus.REVOKED


@pytest.mark.parametrize("withdrawn", ["revoked", "scope"])
async def test_an_approval_withdrawn_during_the_wait_is_not_revived(
    tmp_path, monkeypatch, withdrawn
):
    store, project, profile, provider, automation, autonomy = await _browser_mission(
        tmp_path
    )
    calls: list[str] = []
    first = _service(store, tmp_path, provider, browser_automation_service=automation)
    run = await _start(
        first,
        project,
        profile,
        scheduled_for=utc_now() + timedelta(hours=2),
        browser_autonomy=autonomy,
    )
    await first.shutdown()
    if withdrawn == "revoked":
        await automation.revoke_run(run.id, "Emergency stop", "operator")
    else:
        [scope] = await store.find_entities(ScopePolicy, {}, engagement_id=project.id)
        await store.update(
            ScopePolicy,
            scope.id,
            {"allowed_domains": ["example.test", "other.test"]},
            expected_revision=scope.revision,
        )
    _pass_time(monkeypatch, timedelta(hours=3))
    second = _service(
        store,
        tmp_path,
        provider,
        calls=calls,
        browser_automation_service=automation,
    )
    await second.startup()
    failed = await _until(store, run.id, RunStatus.FAILED, RunStatus.COMPLETE)
    await second.shutdown()
    assert failed.status == RunStatus.FAILED
    assert "browser automation lease could not start" in failed.metadata["error"]
    assert calls == []


async def test_waiting_leases_conflict_only_with_runs_at_the_same_time(tmp_path):
    store, project, _profile_, _provider, automation, autonomy = await _browser_mission(
        tmp_path
    )

    async def lease(hours):
        run = await store.create(AgentRun(engagement_id=project.id, objective="o"))
        return await automation.create_lease(
            run.id,
            project.id,
            autonomy,
            "operator",
            starts_at=utc_now() + timedelta(hours=hours),
        )

    first = await lease(5)
    with pytest.raises(BrowserAutomationRequestError, match="already has an active"):
        await lease(5.5)
    now = await lease(0)
    await automation.begin_lease(now.run_id)
    # One run controls the session at a time, whatever was planned.
    with pytest.raises(BrowserAutomationRequestError, match="already has an active"):
        await automation.begin_lease(first.run_id)


async def test_a_lease_an_older_core_let_lapse_in_the_wait_begins(
    tmp_path, monkeypatch
):
    store, project, _profile_, _provider, automation, autonomy = await _browser_mission(
        tmp_path
    )
    run = await store.create(AgentRun(engagement_id=project.id, objective="o"))
    lease = await automation.create_lease(run.id, project.id, autonomy, "operator")
    await store.update(
        type(lease),
        lease.id,
        {"metadata": {"created_by": "operator", "autonomy_mode": "run_scoped"}},
        expected_revision=lease.revision,
    )
    _pass_time(monkeypatch, timedelta(hours=2))
    await automation.status(project.id, run_id=run.id)
    [lapsed] = await _run_leases(store, run.id, project.id)
    assert lapsed.status == BrowserAutomationLeaseStatus.EXPIRED

    began = await automation.begin_lease(run.id)
    assert began.expires_at == browser_module.datetime.fromisoformat(
        began.metadata["began_at"]
    ) + timedelta(seconds=3_600)
    assert (await automation.active_lease_for_run(run.id)).id == lease.id


@pytest.mark.parametrize("path", ["approval", "restart"])
async def test_a_browser_mission_releases_its_lease_after(tmp_path, path):
    store, project, profile, provider, automation, autonomy = await _browser_mission(
        tmp_path
    )
    extra = {"browser_automation_service": automation}
    service = _service(
        store,
        tmp_path,
        provider,
        "approval" if path == "approval" else "block",
        **extra,
    )
    run = await _start(
        service,
        project,
        profile,
        repeat_interval_seconds=DAY,
        browser_autonomy=autonomy,
    )
    if path == "approval":
        await _approve(
            store, service, await _until(store, run.id, RunStatus.WAITING_APPROVAL)
        )
    else:
        await _until(store, run.id, RunStatus.PLANNING)
        await service.shutdown()
        service = _service(store, tmp_path, provider, **extra)
        await service.startup()
    await _until(store, run.id, RunStatus.COMPLETE)
    await _settled(store, run.id)
    [lease] = await _run_leases(store, run.id, project.id)
    assert lease.status == BrowserAutomationLeaseStatus.REVOKED
    [successor] = await _successors(store, run.id)
    assert successor.status == RunStatus.QUEUED
    [waiting] = await _run_leases(store, successor.id, project.id)
    assert waiting.status == BrowserAutomationLeaseStatus.ACTIVE
    await service.shutdown()


async def test_a_series_continues_while_other_missions_fill_the_capacity(tmp_path):
    store, engagement, profile, provider = await _project(tmp_path)
    service = _service(store, tmp_path, provider, "approval", max_active_missions=1)
    daily = await _start(service, engagement, profile, repeat_interval_seconds=DAY)
    waiting = await _until(store, daily.id, RunStatus.WAITING_APPROVAL)
    busy = _service(store, tmp_path, provider, "block")
    service.runtime_factory = busy.runtime_factory
    blocker = await _start(service, engagement, profile)
    try:
        await _until(store, blocker.id, RunStatus.PLANNING)
        with pytest.raises(MissionCapacityError):
            await _start(service, engagement, profile)
        # The approved run finishes while the other mission holds the only slot.
        await _approve(store, service, waiting)
        await _until(store, daily.id, RunStatus.COMPLETE)
        await _settled(store, daily.id)
        [successor] = await _successors(store, daily.id)
        assert successor.status == RunStatus.QUEUED
        assert "recurrence_error" not in (await store.get(AgentRun, daily.id)).metadata
    finally:
        await service.shutdown()


async def test_a_native_mission_uses_only_its_own_projects_notebook(tmp_path):
    store, engagement, profile, provider = await _project(tmp_path)
    other = await store.create(Engagement(name="Other"))
    service = _service(store, tmp_path, provider)
    own = await NotebookMcpTools.ensure_profile(store, engagement.id)
    foreign = await NotebookMcpTools.ensure_profile(store, other.id)
    with pytest.raises(MissionConfigurationError, match="another project"):
        await _start(service, engagement, profile, mcp_server_ids=[foreign.id])
    # Selected: the next check is the budget, which this mission leaves at zero.
    with pytest.raises(MissionConfigurationError, match="executable mission tools"):
        await _start(service, engagement, profile, mcp_server_ids=[own.id])


class _SlowToStop(BlockingProvider):
    """A provider that needs longer to stop than the stop request waits."""

    release: asyncio.Event

    async def complete(self, request):
        try:
            return await super().complete(request)
        except asyncio.CancelledError:
            await self.release.wait()
            raise


async def test_a_recovered_mission_that_stops_slowly_ends_cancelled(tmp_path):
    store = NebulaStore(tmp_path / "missions.db")
    project = await store.create(Engagement(name="Synthetic"))
    profile = await _profile(store)
    provider = _SlowToStop(profile)
    provider.release = asyncio.Event()
    provider.release.set()

    def service():
        return MissionService(
            store,
            checkpoint_path=tmp_path / "checkpoints.db",
            provider_factory=lambda _profile: provider,
            cancellation_timeout_seconds=0.2,
        )

    async def started():
        async with asyncio.timeout(20):
            while not provider.started.is_set():
                await asyncio.sleep(0.02)

    first = service()
    run = await _start(first, project, profile)
    await started()
    await first.shutdown()

    provider.started.clear()
    recovered = service()
    await recovered.startup()
    await started()
    provider.release.clear()
    stopping = await recovered.stop_mission(run.id, reason="Enough")
    assert stopping.status == RunStatus.CANCELLING
    provider.release.set()
    async with asyncio.timeout(10):
        while (await store.get(AgentRun, run.id)).status == RunStatus.CANCELLING:
            await asyncio.sleep(0.05)
    assert (await store.get(AgentRun, run.id)).status == RunStatus.CANCELLED
    assert {task.status.value for task in await store.list_entities(Task)} == {
        "cancelled"
    }
    await recovered.shutdown()
