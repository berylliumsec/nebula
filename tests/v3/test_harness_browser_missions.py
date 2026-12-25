"""A harness Mission holds its browser lease for its run, and no longer."""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from datetime import timedelta

import pytest

from nebula.v3.browser_automation import (
    BrowserAutomationService,
    BrowserAutonomyRequestModel,
)
from nebula.v3.browser_tools import BrowserAutomationToolPlatform
from nebula.v3.domain import (
    AgentRun,
    BrowserAutomationLease,
    BrowserAutomationLeaseStatus,
    BrowserIdentity,
    BrowserSession,
    Engagement,
    HarnessTurn,
    HarnessTurnStatus,
    RunBudget,
    RunStatus,
    ScopePolicy,
    utc_now,
)
from tests.v3.test_harnesses import _runtime

pytestmark = pytest.mark.anyio


async def _browser_runtime(tmp_path):
    store, engagement, profile, _mcp, _adapter, runtime = await _runtime(tmp_path)
    scope = await store.create(
        ScopePolicy(engagement_id=engagement.id, allowed_domains=["app.example.test"])
    )
    await store.update(
        Engagement,
        engagement.id,
        {"scope_policy_id": scope.id},
        expected_revision=engagement.revision,
    )
    identity = await store.create(
        BrowserIdentity(engagement_id=engagement.id, name="Harness identity")
    )
    session = await store.create(
        BrowserSession(
            engagement_id=engagement.id, identity_id=identity.id, name="Browser"
        )
    )
    automation = BrowserAutomationService(store)
    runtime.bind_browser_automation_platform(
        BrowserAutomationToolPlatform(store, automation)
    )

    async def start(**changes):
        return await runtime.start_mission(
            engagement_id=engagement.id,
            objective="Inspect the bounded target",
            profile_id=profile.id,
            model="test-model",
            budget=RunBudget(max_duration_seconds=20),
            browser_autonomy=BrowserAutonomyRequestModel(
                session_id=session.id,
                targets=["https://app.example.test/"],
                max_commands=20,
            ),
            **changes,
        )

    async def lease(run_id):
        [found] = await store.find_entities(
            BrowserAutomationLease, {"run_id": run_id}, engagement_id=engagement.id
        )
        return found

    return store, runtime, automation, start, lease


async def test_a_recurring_harness_mission_keeps_its_browser(tmp_path):
    store, runtime, _automation, start, lease = await _browser_runtime(tmp_path)
    run = await start(repeat_interval_seconds=3_600)
    await asyncio.wait_for(runtime._mission_tasks[run.id], 30)

    done = await store.get(AgentRun, run.id)
    assert done.status == RunStatus.COMPLETE
    assert (await lease(run.id)).status == BrowserAutomationLeaseStatus.REVOKED
    [successor] = [
        item
        for item in await store.list_entities(AgentRun)
        if item.metadata.get("recurrence_of_run_id") == run.id
    ]
    assert successor.metadata["browser_autonomy"] == done.metadata["browser_autonomy"]
    waiting = await lease(successor.id)
    assert waiting.status == BrowserAutomationLeaseStatus.ACTIVE
    assert waiting.expires_at > utc_now() + timedelta(minutes=85)

    # Stopping an occurrence that still waits releases its lease too.
    await runtime.stop(successor.id, reason="No longer needed", actor_id="operator")
    assert (await lease(successor.id)).status == BrowserAutomationLeaseStatus.REVOKED
    await runtime.shutdown()


async def test_a_withdrawn_browser_approval_fails_the_harness_mission(tmp_path):
    store, runtime, automation, start, _lease = await _browser_runtime(tmp_path)
    run = await start(scheduled_for=utc_now() + timedelta(milliseconds=600))
    task = runtime._scheduled_mission_tasks[run.id]
    await automation.revoke_run(run.id, "Emergency stop", "operator")
    await asyncio.wait_for(task, 30)

    failed = await store.get(AgentRun, run.id)
    assert failed.status == RunStatus.FAILED
    assert "Emergency stop" in failed.metadata["error"]
    [turn] = [
        item for item in await store.list_entities(HarnessTurn) if item.run_id == run.id
    ]
    assert turn.status == HarnessTurnStatus.CANCELLED
    await runtime.shutdown()


async def test_a_harness_mission_a_restart_interrupts_releases_its_browser(tmp_path):
    store, runtime, _automation, start, lease = await _browser_runtime(tmp_path)
    run = await start(scheduled_for=utc_now() + timedelta(hours=1))
    [turn] = [
        item for item in await store.list_entities(HarnessTurn) if item.run_id == run.id
    ]
    await runtime._interrupt_owner(turn)
    assert (await store.get(AgentRun, run.id)).status == RunStatus.INTERRUPTED
    assert (await lease(run.id)).status == BrowserAutomationLeaseStatus.REVOKED
    await runtime.shutdown()
