"""Authoritative harness windows produce bounded project quota incidents."""

import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import gc
import time
import warnings
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3 import butler_harness_resources
from nebula.v3.butler_harness_resources import (
    quota_state_id,
    record_harness_quota,
    record_harness_rate_limit,
)
from nebula.v3.butler_oversight import acknowledge_incident, project_stream_id
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalWrite
from nebula.v3.control_assistant_work import dispatch_work_tool
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    ButlerHarnessQuota,
    ButlerIncident,
    ChatBackend,
    ChatSession,
    Engagement,
    HarnessKind,
    HarnessProfile,
    HarnessSession,
    HarnessTurn,
    HarnessTurnOrigin,
)
from nebula.v3.harness_quota import HarnessQuotaSnapshot
from nebula.v3.harnesses import (
    CodexAppServerAdapter,
    GrokAcpAdapter,
    HarnessEvent,
    HarnessRuntimeService,
)
from nebula.v3.storage import NebulaStore


OBSERVED = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)


async def _profile(store: NebulaStore, profile_id: str, kind: HarnessKind) -> None:
    (
        await store.create(
            HarnessProfile(
                id=profile_id,
                name=profile_id,
                kind=kind,
                executable="/bin/true",
            )
        )
    )


async def _watched_project(
    store: NebulaStore, project_id: str, profile_id: str
) -> None:
    (await store.create(Engagement(id=project_id, name=project_id)))
    (
        await store.create(
            HarnessSession(
                id=f"harness-{project_id}",
                engagement_id=project_id,
                harness_profile_id=profile_id,
                model="model",
            )
        )
    )
    (
        await store.create(
            ChatSession(
                id=f"chat-{project_id}",
                engagement_id=project_id,
                title="Harness goal",
                backend=ChatBackend.HARNESS,
                harness_profile_id=profile_id,
                harness_session_id=f"harness-{project_id}",
                model="model",
            )
        )
    )
    goals = ChatGoalService(store)
    draft = await goals.create(
        f"chat-{project_id}",
        GoalCreate(objective="Research", completion_criteria=["Evidence"]),
    )
    (
        await goals.write(
            f"chat-{project_id}",
            GoalWrite(expected_revision=draft.revision, action="start"),
        )
    )


def _snapshot(
    remaining: float,
    *,
    observed_at: datetime = OBSERVED,
    resets_at: datetime | None = None,
    kind: HarnessKind = HarnessKind.CODEX_APP_SERVER,
) -> HarnessQuotaSnapshot:
    return HarnessQuotaSnapshot(
        harness_kind=kind,
        source=(
            "codex.account/rateLimits/read"
            if kind == HarnessKind.CODEX_APP_SERVER
            else "claude.RateLimitEvent"
        ),
        window_id="weekly:primary",
        window_label="Included usage · Short window",
        used_percent=100 - remaining,
        remaining_percent=remaining,
        observed_at=observed_at,
        resets_at=resets_at,
        window_duration_minutes=300,
        basis=(
            "vendor_used_percent"
            if kind == HarnessKind.CODEX_APP_SERVER
            else "vendor_utilization_fraction"
        ),
    )


async def _events(store: NebulaStore, project_id: str) -> list[str]:
    return [
        item.event_type
        for item in (await store.replay_operation_events(project_stream_id(project_id)))
    ]


async def test_quota_boundary_dedup_acknowledgment_and_new_window_are_project_scoped(
    tmp_path,
):
    store = NebulaStore(tmp_path / "quota.db")
    (await _profile(store, "codex", HarnessKind.CODEX_APP_SERVER))
    (await _profile(store, "claude", HarnessKind.CLAUDE_AGENT_SDK))
    (await _watched_project(store, "one", "codex"))
    (await _watched_project(store, "two", "codex"))
    (await _watched_project(store, "unrelated", "claude"))
    reset = OBSERVED + timedelta(hours=5)
    first = _snapshot(20, resets_at=reset)
    assert (await record_harness_quota(store, profile_id="codex", snapshot=first)) == 2
    assert (await record_harness_quota(store, profile_id="codex", snapshot=first)) == 0
    for project_id in ("one", "two"):
        state = await store.get(
            ButlerHarnessQuota, quota_state_id(project_id, "codex", first.window_id)
        )
        assert state.remaining_percent == 20
        assert state.threshold_state == "at_or_below"
        incidents = await store.find_entities(
            ButlerIncident,
            {"source": "harness_quota"},
            engagement_id=project_id,
            limit=10,
        )
        assert len(incidents) == 1
        assert incidents[0].status == "open"
        assert incidents[0].verification_state == "vendor_reported"
        assert (await _events(store, project_id)) == [
            "goal.started",
            "resource.harness_quota_observed",
            "incident.opened",
        ]
    assert (await _events(store, "unrelated")) == ["goal.started"]

    first_incident = (
        await store.find_entities(
            ButlerIncident, {"source": "harness_quota"}, engagement_id="one", limit=10
        )
    )[0]
    (
        await acknowledge_incident(
            store,
            engagement_id="one",
            record_id=first_incident.id,
            expected_revision=first_incident.revision,
        )
    )
    (
        await record_harness_quota(
            store,
            profile_id="codex",
            snapshot=_snapshot(
                19, observed_at=OBSERVED + timedelta(minutes=1), resets_at=reset
            ),
        )
    )
    assert (await store.get(ButlerIncident, first_incident.id)).status == "acknowledged"
    (
        await record_harness_quota(
            store,
            profile_id="codex",
            snapshot=_snapshot(
                21, observed_at=OBSERVED + timedelta(minutes=2), resets_at=reset
            ),
        )
    )
    assert (await store.get(ButlerIncident, first_incident.id)).status == "resolved"
    (
        await record_harness_quota(
            store,
            profile_id="codex",
            snapshot=_snapshot(
                20,
                observed_at=OBSERVED + timedelta(hours=5, minutes=1),
                resets_at=reset + timedelta(hours=5),
            ),
        )
    )
    incidents = await store.find_entities(
        ButlerIncident, {"source": "harness_quota"}, engagement_id="one", limit=10
    )
    assert len(incidents) == 2
    assert sorted(item.status for item in incidents) == ["open", "resolved"]
    assert (await _events(store, "one")).count("incident.opened") == 2
    assert (
        await record_harness_quota(
            store,
            profile_id="codex",
            snapshot=_snapshot(
                21, observed_at=OBSERVED + timedelta(minutes=2), resets_at=reset
            ),
        )
    ) == 0
    latest = await store.get(
        ButlerHarnessQuota, quota_state_id("one", "codex", first.window_id)
    )
    assert latest.threshold_state == "at_or_below"
    assert latest.resets_at == reset + timedelta(hours=5)


async def test_quota_replay_only_enters_writer_for_newly_watched_project(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "quota.db")
    await _profile(store, "codex", HarnessKind.CODEX_APP_SERVER)
    await _watched_project(store, "first", "codex")
    snapshot = _snapshot(15)
    assert await record_harness_quota(store, profile_id="codex", snapshot=snapshot) == 1
    await _watched_project(store, "added", "codex")

    enter_transaction = store.transaction
    writer_entries = []

    @asynccontextmanager
    async def tracked_transaction(*, immediate=False):
        writer_entries.append(immediate)
        async with enter_transaction(immediate=immediate) as transaction:
            yield transaction

    monkeypatch.setattr(store, "transaction", tracked_transaction)
    assert await record_harness_quota(store, profile_id="codex", snapshot=snapshot) == 1
    older = _snapshot(25, observed_at=OBSERVED - timedelta(minutes=1))
    assert await record_harness_quota(store, profile_id="codex", snapshot=older) == 0
    assert writer_entries == [True]
    for project_id in ("first", "added"):
        state = await store.get(
            ButlerHarnessQuota, quota_state_id(project_id, "codex", snapshot.window_id)
        )
        assert state.remaining_percent == 15
        assert (await _events(store, project_id)).count(
            "resource.harness_quota_observed"
        ) == 1


async def test_saved_claude_numeric_notice_and_codex_usage_trigger_observers(tmp_path):
    store = NebulaStore(tmp_path / "quota.db")
    (await store.create(Engagement(id="project", name="Project")))
    (await _profile(store, "claude", HarnessKind.CLAUDE_AGENT_SDK))
    (await _profile(store, "codex", HarnessKind.CODEX_APP_SERVER))
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda project_id: tmp_path,
    )
    observed = []
    reads = []

    async def on_snapshot(profile_id, snapshot):
        assert await store.replay_operation_events("claude-turn")
        observed.append((profile_id, snapshot.remaining_percent))

    runtime.bind_quota_observers(on_snapshot, reads.append)
    for profile_id in ("claude", "codex"):
        (
            await store.create(
                HarnessSession(
                    id=f"{profile_id}-session",
                    engagement_id="project",
                    harness_profile_id=profile_id,
                    model="model",
                )
            )
        )
        (
            await store.create(
                HarnessTurn(
                    id=f"{profile_id}-turn",
                    engagement_id="project",
                    harness_session_id=f"{profile_id}-session",
                    origin=HarnessTurnOrigin.ANALYSIS,
                    prompt="Check quota",
                )
            )
        )
    (
        await runtime._persist_activity(
            (await store.get(HarnessTurn, "claude-turn")),
            (await store.get(HarnessSession, "claude-session")),
            HarnessEvent(
                type="notice",
                quota_snapshots=[_snapshot(19, kind=HarnessKind.CLAUDE_AGENT_SDK)],
            ),
        )
    )
    (
        await runtime._persist_activity(
            (await store.get(HarnessTurn, "codex-turn")),
            (await store.get(HarnessSession, "codex-session")),
            HarnessEvent(type="usage"),
        )
    )
    assert observed == [("claude", 19)]
    assert reads == ["codex"]


async def test_saved_rate_limit_rejection_opens_separate_incident_and_usage_resolves_it(
    tmp_path,
):
    store = NebulaStore(tmp_path / "rate-limit.db")
    (await _profile(store, "claude", HarnessKind.CLAUDE_AGENT_SDK))
    (await _watched_project(store, "project", "claude"))
    turn = await store.create(
        HarnessTurn(
            id="turn",
            engagement_id="project",
            harness_session_id="harness-project",
            origin=HarnessTurnOrigin.ANALYSIS,
            prompt="Check work",
        )
    )
    session = await store.get(HarnessSession, "harness-project")
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda project_id: tmp_path,
    )
    recorded = []

    async def on_rate_limit(profile_id, turn_id, event_id, observed_at, recovered):
        assert (await store.replay_operation_events(turn_id))[-1].id == event_id
        recorded.append((event_id, recovered))
        (
            await record_harness_rate_limit(
                store,
                profile_id=profile_id,
                turn_id=turn_id,
                activity_event_id=event_id,
                observed_at=observed_at,
                recovered=recovered,
            )
        )

    runtime.bind_quota_observers(lambda *_: None, lambda *_: None, on_rate_limit)
    (
        await runtime._persist_activity(
            turn,
            session,
            HarnessEvent(
                type="notice",
                vendor=HarnessKind.CLAUDE_AGENT_SDK,
                reason_code="rate_limited",
                summary="rejected",
            ),
        )
    )
    incidents = await store.find_entities(
        ButlerIncident,
        {"source": "harness_rate_limit"},
        engagement_id="project",
        limit=10,
    )
    assert len(incidents) == 1
    assert incidents[0].status == "open"
    assert incidents[0].verification_state == "vendor_reported"
    assert (
        await store.count_entities(ButlerHarnessQuota, engagement_id="project")
    ) == 0
    assert [
        event.event_type
        for event in (await store.replay_operation_events(project_stream_id("project")))
    ][-1] == "incident.opened"
    assert (
        await record_harness_rate_limit(
            store,
            profile_id="claude",
            turn_id=turn.id,
            activity_event_id=recorded[0][0],
            observed_at=incidents[0].observed_at,
        )
    ) is False

    (
        await acknowledge_incident(
            store,
            engagement_id="project",
            record_id=incidents[0].id,
            expected_revision=incidents[0].revision,
        )
    )
    (
        await runtime._persist_activity(
            turn,
            session,
            HarnessEvent(
                type="notice",
                vendor=HarnessKind.CLAUDE_AGENT_SDK,
                reason_code="rate_limited",
                summary="rejected again",
            ),
        )
    )
    assert (await store.get(ButlerIncident, incidents[0].id)).status == "acknowledged"
    (
        await runtime._persist_activity(
            turn,
            session,
            HarnessEvent(type="usage", vendor=HarnessKind.CLAUDE_AGENT_SDK),
        )
    )
    assert recorded[-1][1] is True
    assert (await store.get(ButlerIncident, incidents[0].id)).status == "resolved"
    (
        await runtime._persist_activity(
            turn,
            session,
            HarnessEvent(
                type="notice",
                vendor=HarnessKind.CLAUDE_AGENT_SDK,
                reason_code="rate_limited",
                summary="rejected after recovery",
            ),
        )
    )
    assert (await store.get(ButlerIncident, incidents[0].id)).status == "open"


async def test_rate_limit_noops_skip_watch_lookup_and_writer(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "rate-limit-noops.db")
    await _profile(store, "claude", HarnessKind.CLAUDE_AGENT_SDK)
    await _watched_project(store, "project", "claude")
    await store.create(
        HarnessTurn(
            id="turn",
            engagement_id="project",
            harness_session_id="harness-project",
            origin=HarnessTurnOrigin.ANALYSIS,
            prompt="Check work",
        )
    )

    watches = AsyncMock(wraps=butler_harness_resources._candidate_watches)
    monkeypatch.setattr(butler_harness_resources, "_candidate_watches", watches)
    enter_transaction = store.transaction
    writer_entries = []

    @asynccontextmanager
    async def tracked_transaction(*, immediate=False):
        writer_entries.append(immediate)
        async with enter_transaction(immediate=immediate) as transaction:
            yield transaction

    monkeypatch.setattr(store, "transaction", tracked_transaction)

    async def report(event_id, seconds, *, recovered=False):
        return await record_harness_rate_limit(
            store,
            profile_id="claude",
            turn_id="turn",
            activity_event_id=event_id,
            observed_at=OBSERVED + timedelta(seconds=seconds),
            recovered=recovered,
        )

    assert not await report("usage-before-rejection", 0, recovered=True)
    assert await report("opened", 2)
    assert not await report("opened", 2)
    assert not await report("stale-usage", 1, recovered=True)
    assert await report("resolved", 3, recovered=True)
    assert not await report("duplicate-usage", 4, recovered=True)
    assert not await report("stale-rejection", 3)
    assert await report("reopened", 4)
    assert writer_entries == [True, True, True]
    assert watches.await_count == 3
    assert [
        event
        for event in await _events(store, "project")
        if event.startswith("incident.")
    ] == ["incident.opened", "incident.resolved", "incident.reopened"]


async def test_manual_codex_quota_refresh_persists_project_resource(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "quota.db")
    (await _profile(store, "codex", HarnessKind.CODEX_APP_SERVER))
    (await _watched_project(store, "project", "codex"))

    async def account_read(self, profile, credentials):
        return {
            "ordinaryUsageAllowed": False,
            "rateLimits": {
                "primary": {"usedPercent": 100},
                "credits": {"balance": "6.50", "hasCredits": True},
            },
        }

    monkeypatch.setattr(CodexAppServerAdapter, "read_account_usage", account_read)
    app = create_app(store=store, auth_token="test-token")
    async with TestClient(app) as client:
        path = "/api/v1/harnesses/codex/quota/refresh"
        assert (await client.post(path)).status_code == 401
        response = await client.post(
            path, headers={"Authorization": "Bearer test-token"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["snapshots"][0]["remaining_percent"] == 0
        assert response.json()["balances"][0]["remaining"] == 6.5
        overview = await client.get(
            "/api/v1/engagements/project/butler/overview",
            headers={"Authorization": "Bearer test-token"},
        )
        assert overview.status_code == 200, overview.text
        body = overview.json()
        assert body["summary"]["harness_quota_resources"] == 1
        assert body["summary"]["open_incidents"] == 1
        assert body["resources"][0]["kind"] == "harness_quota"
        assert body["resources"][0]["remaining_percent"] == 0
        queried = await dispatch_work_tool(
            app.state.control_assistant_work,
            "project",
            "nebula.work.harness_quota",
            {"profile_id": "codex", "refresh": True},
        )
        assert queried["ordinary_usage_allowed"] is False
        assert queried["balances"][0]["remaining"] == 6.5


async def test_saving_a_harness_profile_reads_its_quota_for_butler(
    tmp_path, monkeypatch
):
    """The profile write route awaits its quota read instead of dropping it."""

    store = NebulaStore(tmp_path / "quota.db")
    (await _profile(store, "codex", HarnessKind.CODEX_APP_SERVER))
    (await _watched_project(store, "project", "codex"))
    reads = []

    async def account_read(self, profile, credentials):
        reads.append(profile.id)
        return {
            "ordinaryUsageAllowed": True,
            "rateLimits": {"primary": {"usedPercent": 40}},
        }

    monkeypatch.setattr(CodexAppServerAdapter, "read_account_usage", account_read)
    app = create_app(store=store, auth_token="test-token")
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with TestClient(app) as client:
            current = await store.get(HarnessProfile, "codex")
            response = await client.patch(
                "/api/v1/harnesses/codex",
                headers={"Authorization": "Bearer test-token"},
                json={
                    "changes": {"name": "Codex account"},
                    "expected_revision": current.revision,
                },
            )
            assert response.status_code == 200, response.text
            deadline = time.monotonic() + 5
            while (await store.count_entities(ButlerHarnessQuota)) == 0:
                # Before the fix the async quota scheduler was called without
                # await: its coroutine was dropped and no read ever ran.
                assert time.monotonic() < deadline, "the save never read the quota"
                await asyncio.sleep(0.02)
        gc.collect()
    assert "codex" in reads
    assert not [w for w in caught if "was never awaited" in str(w.message)]


async def test_grok_quota_refresh_is_visible_to_butler_and_queryable_by_agent(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "quota.db")
    (await _profile(store, "grok", HarnessKind.GROK_ACP))
    (await _watched_project(store, "project", "grok"))

    async def account_read(self, profile, credentials):
        return {
            "config": {
                "creditUsagePercent": 100,
                "prepaidBalance": {"val": "3.75"},
                "isUnifiedBillingUser": True,
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "end": "2026-10-26T12:00:00Z",
                },
            }
        }

    monkeypatch.setattr(GrokAcpAdapter, "read_account_usage", account_read)
    app = create_app(store=store, auth_token="test-token")
    async with TestClient(app) as client:
        response = await client.post(
            "/api/v1/harnesses/grok/quota/refresh",
            headers={"Authorization": "Bearer test-token"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["snapshots"][0]["remaining_percent"] == 0
        assert response.json()["balances"][0]["remaining"] == 3.75
        overview = (
            await client.get(
                "/api/v1/engagements/project/butler/overview",
                headers={"Authorization": "Bearer test-token"},
            )
        ).json()
        assert overview["resources"][0]["source"] == "grok._x.ai/billing"
        assert overview["resources"][0]["remaining_percent"] == 0
        assert overview["summary"]["open_incidents"] == 1
        queried = await dispatch_work_tool(
            app.state.control_assistant_work,
            "project",
            "nebula.work.harness_quota",
            {"profile_id": "grok", "refresh": True},
        )
        assert queried["snapshots"][0]["remaining_percent"] == 0
        assert queried["snapshots"][0]["source"] == "grok._x.ai/billing"
        assert queried["balances"][0]["remaining"] == 3.75


pytestmark = pytest.mark.anyio
