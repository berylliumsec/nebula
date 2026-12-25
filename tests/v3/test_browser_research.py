import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import base64
import hashlib
from datetime import timedelta

from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import (
    AutomationProjectPolicy,
    BrowserCrawlJob,
    BrowserInterceptItem,
    BrowserRepeaterTab,
    BrowserRepeaterResult,
    BrowserSiteNode,
    BrowserTokenAnalysis,
    BrowserTrafficExchange,
    Engagement,
    Evidence,
    Finding,
    ScopePolicy,
    utc_now,
)
from nebula.v3.storage import NebulaStore
from tests.v3.row_horizon_fixture import PAGE, seed_older_copies


def _auth() -> dict[str, str]:
    return {"Authorization": "Bearer test-token"}


async def _setup(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    created = await client.post(
        "/api/v1/engagements", headers=_auth(), json={"name": "Burp parity lab"}
    )
    assert created.status_code == 201, created.text
    project = await store.get(Engagement, created.json()["id"])
    # New projects default to never, which bypasses scope checks; these tests
    # exercise the scoped, approval-required behaviour.
    [policy] = await store.list_entities(
        AutomationProjectPolicy, engagement_id=project.id
    )
    await store.update(
        AutomationProjectPolicy,
        policy.id,
        {"approval_policy": "on_boundary"},
        expected_revision=policy.revision,
    )
    scope = await store.get(ScopePolicy, project.scope_policy_id)
    (
        await store.update(
            ScopePolicy,
            scope.id,
            {
                "allowed_domains": ["app.example.test"],
                "allowed_ports": [443],
            },
            expected_revision=scope.revision,
        )
    )
    workspace = (
        await client.get(
            f"/api/v1/engagements/{project.id}/browser-workspace", headers=_auth()
        )
    ).json()
    identity = workspace["identities"][0]
    session = workspace["sessions"][0]
    synced = await client.put(
        f"/api/v1/browser-sessions/{session['id']}/tabs",
        headers=_auth(),
        json={
            "expected_revision": session["revision"],
            "tabs": [
                {
                    "id": "tab-1",
                    "url": "https://app.example.test/",
                    "title": "App",
                    "position": 0,
                    "last_scope_state": "in_scope",
                    "last_scope_revision": 2,
                }
            ],
            "active_tab_id": "tab-1",
            "device_owner": "desktop-1",
        },
    )
    assert synced.status_code == 200, synced.text
    return store, client, project, identity, synced.json()


async def test_proxy_capture_populates_durable_target_map_without_secrets(tmp_path):
    store, client, project, _, session = await _setup(tmp_path)
    capture = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/traffic",
        headers=_auth(),
        json={
            "tab_id": "tab-1",
            "method": "GET",
            "url": "https://app.example.test/api/users?page=1",
            "protocol": "h2",
            "status_code": 200,
            "request_headers": {"Authorization": "Bearer secret"},
            "response_headers": {"Content-Type": "application/json"},
            "request_header_lines": [
                ["X-Trace", "first"],
                ["X-Trace", "second"],
                ["Cookie", "session=secret"],
            ],
            "http2_pseudo_headers": [
                [":method", "GET"],
                [":path", "/api/users?page=1"],
            ],
            "timing": {"connect_ms": 4, "wait_ms": 8},
            "rule_effect_ids": ["rule-1"],
        },
    )
    assert capture.status_code == 201, capture.text
    assert capture.json()["request_header_lines"][:2] == [
        ["X-Trace", "first"],
        ["X-Trace", "second"],
    ]
    assert capture.json()["request_header_lines"][2][1].startswith("<redacted:sha256:")
    assert capture.json()["http2_pseudo_headers"][1] == [
        ":path",
        "/api/users?page=1",
    ]

    research = await client.get(
        f"/api/v1/engagements/{project.id}/browser-research", headers=_auth()
    )
    assert research.status_code == 200, research.text
    node = research.json()["site_nodes"][0]
    assert node["kind"] == "api"
    assert node["parameter_names"] == ["page"]
    assert node["last_exchange_id"] == capture.json()["id"]
    assert "secret" not in research.text
    assert (await store.count(BrowserSiteNode)) == 1


async def test_interception_requires_opt_in_and_is_single_decision(tmp_path):
    store, client, _, _, session = await _setup(tmp_path)
    disabled = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/intercepts",
        headers=_auth(),
        json={
            "tab_id": "tab-1",
            "transaction_id": "tx-1",
            "phase": "request",
            "method": "POST",
            "url": "https://app.example.test/profile",
            "headers": [["Authorization", "Bearer secret"]],
        },
    )
    assert disabled.status_code == 422

    enabled = await client.put(
        f"/api/v1/browser-sessions/{session['id']}/capture-settings",
        headers=_auth(),
        json={
            "expected_revision": session["revision"],
            "capture_mode": "headers",
            "proxy_enabled": True,
            "trust_acknowledged": True,
            "interception_enabled": True,
            "upstream_proxy_enabled": False,
        },
    )
    assert enabled.status_code == 200, enabled.text
    paused = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/intercepts",
        headers=_auth(),
        json={
            "tab_id": "tab-1",
            "transaction_id": "tx-1",
            "phase": "request",
            "method": "POST",
            "url": "https://app.example.test/profile",
            "headers": [["Authorization", "Bearer secret"], ["X-Test", "one"]],
        },
    )
    assert paused.status_code == 201, paused.text
    assert paused.json()["headers"][0][1].startswith("<redacted:sha256:")
    assert "Bearer secret" not in paused.text

    forwarded = await client.post(
        f"/api/v1/browser-intercepts/{paused.json()['id']}/decision",
        headers=_auth(),
        json={
            "expected_revision": paused.json()["revision"],
            "decision": "forward",
            "operator_id": "operator-1",
            "headers": [["X-Test", "two"]],
        },
    )
    assert forwarded.status_code == 200, forwarded.text
    assert forwarded.json()["state"] == "forwarded"
    repeated = await client.post(
        f"/api/v1/browser-intercepts/{paused.json()['id']}/decision",
        headers=_auth(),
        json={
            "expected_revision": forwarded.json()["revision"],
            "decision": "drop",
            "operator_id": "operator-1",
        },
    )
    assert repeated.status_code == 422
    assert (await store.count(BrowserInterceptItem)) == 1


async def test_bounded_crawl_lifecycle_enforces_scope_and_request_budget(tmp_path):
    store, client, project, identity, session = await _setup(tmp_path)
    created = await client.post(
        f"/api/v1/engagements/{project.id}/browser-crawls",
        headers=_auth(),
        json={
            "session_id": session["id"],
            "identity_id": identity["id"],
            "start_url": "https://app.example.test/docs",
            "max_depth": 2,
            "max_requests": 3,
            "max_concurrency": 1,
            "max_duration_seconds": 30,
            "max_body_bytes": 4096,
        },
    )
    assert created.status_code == 201, created.text
    crawl = created.json()
    assert crawl["state"] == "draft"
    assert (await store.count(BrowserCrawlJob)) == 1

    for action, expected in (("queue", "queued"), ("start", "running")):
        response = await client.post(
            f"/api/v1/browser-crawls/{crawl['id']}/state",
            headers=_auth(),
            json={
                "expected_revision": crawl["revision"],
                "action": action,
                "actor_id": "operator",
            },
        )
        assert response.status_code == 200, response.text
        crawl = response.json()
        assert crawl["state"] == expected

    exhausted = await client.post(
        f"/api/v1/browser-crawls/{crawl['id']}/state",
        headers=_auth(),
        json={
            "expected_revision": crawl["revision"],
            "action": "complete",
            "actor_id": "native-browser",
            "requests_completed": 4,
            "checkpoint": 4,
        },
    )
    assert exhausted.status_code == 422

    outside = await client.post(
        f"/api/v1/engagements/{project.id}/browser-crawls",
        headers=_auth(),
        json={
            "session_id": session["id"],
            "identity_id": identity["id"],
            "start_url": "https://outside.example.invalid/",
        },
    )
    assert outside.status_code == 422


async def test_repeater_lifecycle_is_durable_and_budgeted(tmp_path):
    store, client, project, identity, session = await _setup(tmp_path)
    repeater = await client.post(
        f"/api/v1/engagements/{project.id}/browser-repeater-tabs",
        headers=_auth(),
        json={
            "session_id": session["id"],
            "identity_id": identity["id"],
            "name": "Authorization check",
            "method": "GET",
            "url": "https://app.example.test/api/profile",
            "headers": [["Accept", "application/json"]],
        },
    )
    assert repeater.status_code == 201, repeater.text
    assert (await store.count(BrowserRepeaterTab)) == 1
    current_repeater = repeater.json()
    for action in ("queue", "start"):
        moved = await client.post(
            f"/api/v1/browser-repeater-tabs/{current_repeater['id']}/state",
            headers=_auth(),
            json={
                "expected_revision": current_repeater["revision"],
                "action": action,
                "actor_id": "operator-1",
            },
        )
        assert moved.status_code == 200, moved.text
        current_repeater = moved.json()
    result = await client.post(
        f"/api/v1/browser-repeater-tabs/{current_repeater['id']}/results",
        headers=_auth(),
        json={
            "expected_revision": current_repeater["revision"],
            "status_code": 200,
            "response_headers": [
                ["Set-Cookie", "session=secret"],
                ["Content-Type", "application/json"],
            ],
            "response_bytes": 42,
            "duration_ms": 8,
            "actor_id": "native-browser",
        },
    )
    assert result.status_code == 200, result.text
    assert result.json()["response_headers"][0][1].startswith("<redacted:sha256:")
    assert (await store.count(BrowserRepeaterResult)) == 1
    workspace = (
        await client.get(
            f"/api/v1/engagements/{project.id}/browser-research", headers=_auth()
        )
    ).json()
    saved_repeater = workspace["repeater_tabs"][0]
    assert saved_repeater["state"] == "ready"
    assert saved_repeater["request_count"] == 1
    assert saved_repeater["history_exchange_ids"] == [result.json()["id"]]


async def test_decoder_comparer_sequencer_har_and_finding_promotion(tmp_path):
    store, client, project, _, session = await _setup(tmp_path)
    encoded = await client.post(
        "/api/v1/browser-utilities/decode",
        headers=_auth(),
        json={"operation": "base64_encode", "value": "nebula"},
    )
    assert encoded.status_code == 200
    assert encoded.json()["result"] == base64.b64encode(b"nebula").decode()
    compared = await client.post(
        "/api/v1/browser-utilities/compare",
        headers=_auth(),
        json={"mode": "json", "left": '{"b":2,"a":1}', "right": '{"a":1,"b":3}'},
    )
    assert compared.status_code == 200
    assert compared.json()["equal"] is False
    assert compared.json()["diff"]

    sequencer = await client.post(
        f"/api/v1/engagements/{project.id}/browser-token-analyses",
        headers=_auth(),
        json={
            "session_id": session["id"],
            "name": "Session tokens",
            "samples": ["abc1", "abc2", "abc2"],
        },
    )
    assert sequencer.status_code == 201, sequencer.text
    assert sequencer.json()["collision_count"] == 1
    assert (await store.count(BrowserTokenAnalysis)) == 1

    imported = await client.post(
        f"/api/v1/engagements/{project.id}/browser-har/import",
        headers=_auth(),
        json={
            "session_id": session["id"],
            "har": {
                "log": {
                    "entries": [
                        {
                            "request": {
                                "method": "GET",
                                "url": "https://app.example.test/har",
                                "headers": [{"name": "Cookie", "value": "secret"}],
                            },
                            "response": {
                                "status": 200,
                                "headers": [
                                    {"name": "Content-Type", "value": "text/html"}
                                ],
                            },
                        }
                    ]
                }
            },
        },
    )
    assert imported.status_code == 200, imported.text
    assert imported.json() == {
        "session_id": session["id"],
        "entries": 1,
        "imported": 1,
        "skipped": 0,
        "bodies_imported": 0,
        "redaction": "headers and bodies containing reusable secrets are not imported",
    }
    exported = await client.get(
        f"/api/v1/engagements/{project.id}/browser-har/export",
        headers=_auth(),
        params={"session_id": session["id"]},
    )
    assert exported.status_code == 200
    assert '"value":"secret"' not in exported.text

    evidence = await store.create(
        Evidence(
            engagement_id=project.id,
            evidence_type="browser-response",
            title="Authorization variance",
            sha256="a" * 64,
        )
    )
    node = (
        await store.list_entities(BrowserSiteNode, engagement_id=project.id, limit=100)
    )[0]
    finding = await client.post(
        f"/api/v1/engagements/{project.id}/browser-findings",
        headers=_auth(),
        json={
            "title": "Possible authorization variance",
            "severity": "medium",
            "evidence_ids": [evidence.id],
            "site_node_ids": [node.id],
        },
    )
    assert finding.status_code == 201, finding.text
    assert finding.json()["status"] == "candidate"
    assert finding.json()["metadata"]["browser_site_node_ids"] == [node.id]
    assert (await store.count(Finding)) == 1


async def _enable_interception(client, session):
    enabled = await client.put(
        f"/api/v1/browser-sessions/{session['id']}/capture-settings",
        headers=_auth(),
        json={
            "expected_revision": session["revision"],
            "capture_mode": "headers",
            "proxy_enabled": True,
            "trust_acknowledged": True,
            "interception_enabled": True,
            "upstream_proxy_enabled": False,
        },
    )
    assert enabled.status_code == 200, enabled.text
    return enabled.json()


async def test_intercepts_after_a_page_of_history_stay_single_visible_and_expire(
    tmp_path,
):
    store, client, project, _, session = await _setup(tmp_path)
    session = await _enable_interception(client, session)
    (
        await seed_older_copies(
            store,
            BrowserInterceptItem(
                engagement_id=project.id,
                session_id=session["id"],
                tab_id="tab-1",
                identity_id=session["identity_id"],
                transaction_id="decided",
                phase="request",
                method="GET",
                url="https://app.example.test/",
                state="forwarded",
                expires_at=utc_now(),
            ),
            vary=lambda index: {"transaction_id": f"decided-{index}"},
        )
    )
    body = {
        "tab_id": "tab-1",
        "transaction_id": "tx-new",
        "phase": "request",
        "method": "POST",
        "url": "https://app.example.test/profile",
    }

    paused = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/intercepts",
        headers=_auth(),
        json=body,
    )
    assert paused.status_code == 201, paused.text
    # The native proxy retries a breakpoint it did not hear back about; the
    # retry must land on the same receipt, not pause the request twice.
    retried = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/intercepts",
        headers=_auth(),
        json=body,
    )
    assert retried.json()["id"] == paused.json()["id"]
    assert (await store.count(BrowserInterceptItem)) == PAGE + 1

    research = (
        await client.get(
            f"/api/v1/engagements/{project.id}/browser-research", headers=_auth()
        )
    ).json()
    listed = {item["id"]: item["state"] for item in research["intercepts"]}
    assert listed[paused.json()["id"]] == "paused"

    (
        await store.update(
            BrowserInterceptItem,
            paused.json()["id"],
            {"expires_at": utc_now() - timedelta(seconds=1)},
        )
    )
    research = (
        await client.get(
            f"/api/v1/engagements/{project.id}/browser-research", headers=_auth()
        )
    ).json()
    listed = {item["id"]: item["state"] for item in research["intercepts"]}
    assert listed[paused.json()["id"]] == "interrupted"


async def test_site_map_and_har_export_reach_records_after_a_page_of_history(tmp_path):
    store, client, project, _, session = await _setup(tmp_path)
    (
        await seed_older_copies(
            store,
            BrowserSiteNode(
                engagement_id=project.id,
                session_id=session["id"],
                identity_id=session["identity_id"],
                url="https://app.example.test/old",
                scope_policy_id=project.scope_policy_id,
                scope_policy_revision=1,
            ),
            vary=lambda index: {"url": f"https://app.example.test/old/{index}"},
        )
    )
    (
        await seed_older_copies(
            store,
            BrowserTrafficExchange(
                engagement_id=project.id,
                session_id="other-session",
                tab_id="tab-1",
                identity_id=session["identity_id"],
                method="GET",
                url="https://app.example.test/old",
                scope_state="in_scope",
                scope_policy_id=project.scope_policy_id,
                scope_policy_revision=1,
            ),
        )
    )

    for _ in range(2):
        node = await client.post(
            f"/api/v1/engagements/{project.id}/browser-site-nodes",
            headers=_auth(),
            json={"session_id": session["id"], "url": "https://app.example.test/new"},
        )
        assert node.status_code == 201, node.text
    assert (await store.count(BrowserSiteNode)) == PAGE + 1

    captured = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/traffic",
        headers=_auth(),
        json={
            "tab_id": "tab-1",
            "method": "GET",
            "url": "https://app.example.test/new",
            "status_code": 200,
        },
    )
    assert captured.status_code == 201, captured.text
    exported = (
        await client.get(
            f"/api/v1/engagements/{project.id}/browser-har/export",
            headers=_auth(),
            params={"session_id": session["id"]},
        )
    ).json()
    assert [entry["request"]["url"] for entry in exported["log"]["entries"]] == [
        "https://app.example.test/new"
    ]
    workspace = (
        await client.get(
            f"/api/v1/engagements/{project.id}/browser-workspace", headers=_auth()
        )
    ).json()
    assert len(workspace["traffic"]) == PAGE
    assert workspace["traffic"][-1]["id"] == captured.json()["id"]


async def test_repeater_results_after_a_page_of_history_stay_owned(
    tmp_path,
):
    store, client, project, identity, session = await _setup(tmp_path)
    (
        await seed_older_copies(
            store,
            BrowserRepeaterResult(
                engagement_id=project.id, tab_id="earlier-tab", sequence=0
            ),
            vary=lambda index: {"sequence": index},
        )
    )
    repeater = await client.post(
        f"/api/v1/engagements/{project.id}/browser-repeater-tabs",
        headers=_auth(),
        json={
            "session_id": session["id"],
            "identity_id": identity["id"],
            "name": "Authorization check",
            "method": "GET",
            "url": "https://app.example.test/api/profile",
        },
    )
    assert repeater.status_code == 201, repeater.text
    tab = repeater.json()
    for action in ("queue", "start"):
        moved = await client.post(
            f"/api/v1/browser-repeater-tabs/{tab['id']}/state",
            headers=_auth(),
            json={
                "expected_revision": tab["revision"],
                "action": action,
                "actor_id": "operator-1",
            },
        )
        assert moved.status_code == 200, moved.text
        tab = moved.json()
    recorded = await client.post(
        f"/api/v1/browser-repeater-tabs/{tab['id']}/results",
        headers=_auth(),
        json={
            "expected_revision": tab["revision"],
            "status_code": 200,
            "actor_id": "native-browser",
        },
    )
    assert recorded.status_code == 200, recorded.text
    tab = await store.get(BrowserRepeaterTab, tab["id"])
    deleted = await client.delete(
        f"/api/v1/browser-repeater-tabs/{tab.id}",
        headers=_auth(),
        params={"expected_revision": tab.revision},
    )
    assert deleted.status_code == 204, deleted.text
    assert (await store.find_entities(BrowserRepeaterResult, {"tab_id": tab.id})) == []
    assert (await store.count(BrowserRepeaterResult)) == PAGE


pytestmark = pytest.mark.anyio


async def test_retired_workflows_are_absent_from_core_and_discovery(tmp_path):
    from nebula.v3.agent_security_tools import SecurityToolsRuntime

    store, client, project, identity, session = await _setup(tmp_path)
    for resource in ("browser-attacks", "browser-assessments"):
        response = await client.post(
            f"/api/v1/engagements/{project.id}/{resource}", headers=_auth(), json={}
        )
        assert response.status_code in {404, 405}
    response = await client.post(
        "/api/v1/browser-issue-candidates", headers=_auth(), json={}
    )
    assert response.status_code in {404, 405}
    schemas = (await client.get("/openapi.json")).json()
    assert not any(
        "browser-attacks" in path
        or "browser-assessments" in path
        or "browser-issue-candidates" in path
        for path in schemas["paths"]
    )
    names = {tool.name for tool in SecurityToolsRuntime.capabilities().tools}
    assert "intruder" not in names
    assert {"repeater", "crawl"} <= names
    workspace = (
        await client.get(
            f"/api/v1/engagements/{project.id}/browser-research", headers=_auth()
        )
    ).json()
    assert "attacks" not in workspace and "attack_results" not in workspace


@pytest.mark.parametrize("damage", ["truncated", "corrupt", "oversized"])
async def test_gzip_decoder_reports_unusable_input(tmp_path, damage):
    import gzip

    from nebula.v3.browser_research import BrowserResearchService, DecoderRequest
    from nebula.v3.browser_security import BrowserSecurityService, BrowserWorkflowError

    store = NebulaStore(tmp_path / "decoder.db")
    service = BrowserResearchService(store, BrowserSecurityService(store))
    raw = gzip.compress(b"hello world" * 50)

    def decode(value):
        return service.decode(
            DecoderRequest(
                operation="gzip_decompress", value=base64.b64encode(value).decode()
            )
        )["result"]

    assert decode(raw) == "hello world" * 50
    damaged = {
        "truncated": raw[:-12],
        "corrupt": raw[:12] + b"\xff" * 6 + raw[18:],
        "oversized": gzip.compress(b"\0" * 1_048_577),
    }[damage]
    with pytest.raises(BrowserWorkflowError):
        decode(damaged)


async def test_har_export_reads_the_content_type_in_any_case(tmp_path):
    from nebula.v3.browser_research import BrowserResearchService
    from nebula.v3.browser_security import BrowserSecurityService
    from nebula.v3.domain import BrowserTrafficExchange

    store, _client, project, identity, session = await _setup(tmp_path)
    for name in ("Content-Type", "content-type", "X-Other"):
        await store.create(
            BrowserTrafficExchange(
                engagement_id=project.id,
                session_id=session["id"],
                tab_id="tab",
                identity_id=identity["id"],
                scope_state="in_scope",
                scope_policy_id="scope",
                scope_policy_revision=1,
                method="GET",
                url="https://app.example.test/",
                status_code=200,
                response_headers={name: "text/html"},
            )
        )

    har = await BrowserResearchService(store, BrowserSecurityService(store)).export_har(
        project.id, session["id"]
    )

    assert [
        entry["response"]["content"]["mimeType"] for entry in har["log"]["entries"]
    ] == ["text/html", "text/html", "application/octet-stream"]


async def _capture(client, session, **changes):
    return await client.post(
        f"/api/v1/browser-sessions/{session['id']}/traffic",
        headers=_auth(),
        json={
            "tab_id": "tab-1",
            "method": "GET",
            "url": "https://app.example.test/poll",
            "status_code": 200,
            "response_headers": {"Content-Type": "application/json"},
            **changes,
        },
    )


async def test_parallel_requests_to_one_url_are_all_recorded_on_one_node(tmp_path):
    store, client, project, _, session = await _setup(tmp_path)
    # Both the first sight of the URL and later sights of a known one race.
    for _ in range(2):
        captures = await asyncio.gather(*(_capture(client, session) for _ in range(6)))
        assert {capture.status_code for capture in captures} == {201}
    assert await store.count(BrowserTrafficExchange, engagement_id=project.id) == 12
    [node] = await store.list_entities(BrowserSiteNode, engagement_id=project.id)
    assert node.status_code == 200
    assert node.last_exchange_id is not None


async def test_long_content_type_is_recorded(tmp_path):
    store, client, project, _, session = await _setup(tmp_path)
    content_type = "text/html; x=" + "y" * 600
    capture = await _capture(
        client, session, response_headers={"Content-Type": content_type}
    )
    assert capture.status_code == 201, capture.text
    [node] = await store.list_entities(BrowserSiteNode, engagement_id=project.id)
    assert node.content_type == content_type[:500]
    [exchange] = await store.list_entities(
        BrowserTrafficExchange, engagement_id=project.id
    )
    assert exchange.response_headers["Content-Type"] == content_type


async def test_failed_reload_keeps_what_the_site_map_knew(tmp_path):
    store, client, project, _, session = await _setup(tmp_path)
    assert (await _capture(client, session)).status_code == 201
    failed = await _capture(
        client,
        session,
        status_code=None,
        response_headers={},
        error="connection reset",
    )
    assert failed.status_code == 201, failed.text
    [node] = await store.list_entities(BrowserSiteNode, engagement_id=project.id)
    assert (node.status_code, node.content_type) == (200, "application/json")
    assert node.last_exchange_id == failed.json()["id"]


async def test_request_and_decoder_text_keeps_its_edge_whitespace(tmp_path):
    store, client, project, identity, session = await _setup(tmp_path)
    body = "\r\n--b\r\n\r\nvalue\r\n--b--\r\n"
    created = await client.post(
        f"/api/v1/engagements/{project.id}/browser-repeater-tabs",
        headers=_auth(),
        json={
            "session_id": session["id"],
            "identity_id": identity["id"],
            "method": "POST",
            "url": "https://app.example.test/upload",
            "headers": [["X-Probe", " padded "]],
            "body_template": body,
        },
    )
    assert created.status_code == 201, created.text
    saved = await store.get(BrowserRepeaterTab, created.json()["id"])
    assert saved.body_template == body
    assert saved.headers == [("X-Probe", " padded ")]

    async def decode(operation, value):
        answer = await client.post(
            "/api/v1/browser-utilities/decode",
            headers=_auth(),
            json={"operation": operation, "value": value},
        )
        assert answer.status_code == 200, answer.text
        return answer.json()["result"]

    assert await decode("sha256", "a\n") == hashlib.sha256(b"a\n").hexdigest()
    # Whitespace around pasted base64 is not data.
    assert await decode("base64_decode", " bmVidWxh\n") == "nebula"
    compared = await client.post(
        "/api/v1/browser-utilities/compare",
        headers=_auth(),
        json={"mode": "text", "left": "same", "right": "same\n"},
    )
    assert compared.json()["equal"] is False
