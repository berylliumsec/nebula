from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import base64
import json
import time
from datetime import timedelta
from itertools import product

import pytest

from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.browser_security import (
    MAX_BROWSER_BODY_ARTIFACT_BYTES,
    BrowserSecurityService,
    BrowserWorkflowError,
    redact_browser_body,
    redact_browser_headers,
)
from nebula.v3.domain import (
    BrowserAction,
    BrowserHandoff,
    BrowserIdentity,
    BrowserSession,
    BrowserTrafficExchange,
    BrowserWebSocketFrame,
    AutomationProjectPolicy,
    Engagement,
    ScopePolicy,
    utc_now,
)
from nebula.v3.storage import NebulaStore
from tests.v3.row_horizon_fixture import seed_older_copies


def _auth():
    return {"Authorization": "Bearer test-token"}


async def _require_approval(store: NebulaStore, project: Engagement) -> None:
    """Opt the project into on_boundary; new projects default to never, which
    bypasses scope checks and auto-approves browser actions."""
    [policy] = await store.list_entities(
        AutomationProjectPolicy, engagement_id=project.id
    )
    await store.update(
        AutomationProjectPolicy,
        policy.id,
        {"approval_policy": "on_boundary"},
        expected_revision=policy.revision,
    )


async def _project(
    client: TestClient, store: NebulaStore
) -> tuple[Engagement, ScopePolicy]:
    response = await client.post(
        "/api/v1/engagements", headers=_auth(), json={"name": "Browser lab"}
    )
    assert response.status_code == 201
    project = await store.get(Engagement, response.json()["id"])
    await _require_approval(store, project)
    scope = await store.get(ScopePolicy, project.scope_policy_id)
    scope = await store.update(
        ScopePolicy,
        scope.id,
        {
            "allowed_domains": ["app.example.test"],
            "allowed_cidrs": ["203.0.113.0/24"],
            "allowed_ports": [443],
        },
        expected_revision=scope.revision,
    )
    return project, scope


async def _workspace(client: TestClient, project: Engagement) -> dict:
    response = await client.get(
        f"/api/v1/engagements/{project.id}/browser-workspace", headers=_auth()
    )
    assert response.status_code == 200
    return response.json()


async def _synced_session(client: TestClient, project: Engagement) -> tuple[dict, dict]:
    workspace = await _workspace(client, project)
    identity = workspace["identities"][0]
    session = workspace["sessions"][0]
    response = await client.put(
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
    assert response.status_code == 200, response.text
    return identity, response.json()


async def test_workspace_bootstrap_is_durable_and_idempotent(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    project, _ = await _project(client, store)

    first = await _workspace(client, project)
    second = await _workspace(client, project)

    assert [item["id"] for item in first["identities"]] == [
        item["id"] for item in second["identities"]
    ]
    assert [item["id"] for item in first["sessions"]] == [
        item["id"] for item in second["sessions"]
    ]
    assert (await store.count(BrowserIdentity)) == 1
    assert (await store.count(BrowserSession)) == 1


async def test_workspace_bootstrap_stays_idempotent_after_a_page_of_assistant_browsers(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(create_app(store, auth_token="test-token"))
    project, _ = await _project(client, store)
    first = await _workspace(client, project)
    # The Assistant's own browser profiles are hidden from this workspace; a
    # page of them must not make the Project look as if it had none.
    assistant = {"browser_companion_version": 1}
    identity = BrowserIdentity(
        engagement_id=project.id, name="Assistant browser", metadata=assistant
    )
    (await seed_older_copies(store, identity))
    (
        await seed_older_copies(
            store,
            BrowserSession(
                engagement_id=project.id,
                identity_id=identity.id,
                name="Assistant browser",
                metadata=assistant,
            ),
        )
    )

    second = await _workspace(client, project)

    assert [item["id"] for item in second["identities"]] == [
        item["id"] for item in first["identities"]
    ]
    assert [item["id"] for item in second["sessions"]] == [
        item["id"] for item in first["sessions"]
    ]
    assert (await store.count(BrowserIdentity)) == 1_001
    assert (await store.count(BrowserSession)) == 1_001


async def test_traffic_is_scope_bound_and_redacts_reusable_secrets(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    project, _ = await _project(client, store)
    _, session = await _synced_session(client, project)

    response = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/traffic",
        headers=_auth(),
        json={
            "tab_id": "tab-1",
            "method": "GET",
            "url": "https://app.example.test/account",
            "protocol": "h2",
            "status_code": 200,
            "request_headers": {
                "Authorization": "Bearer reusable",
                "Accept": "application/json",
                "X-CSRF-Token": "small",
            },
            "response_headers": {
                "Set-Cookie": "sid=secret",
                "Content-Type": "application/json",
            },
        },
    )
    assert response.status_code == 201, response.text
    exchange = response.json()
    assert exchange["request_headers"]["Authorization"].startswith("<redacted:sha256:")
    assert exchange["request_headers"]["X-CSRF-Token"].startswith("<redacted:sha256:")
    assert exchange["response_headers"]["Set-Cookie"].startswith("<redacted:sha256:")
    assert exchange["request_headers"]["Accept"] == "application/json"
    assert "reusable" not in response.text and "sid=secret" not in response.text

    outside = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/traffic",
        headers=_auth(),
        json={"tab_id": "tab-1", "method": "GET", "url": "https://outside.example/"},
    )
    assert outside.status_code == 422
    assert "outside" in outside.json()["detail"]
    assert (await store.count(BrowserTrafficExchange)) == 1


async def test_action_requires_approval_and_rechecks_scope_revision(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    project, scope = await _project(client, store)
    _, session = await _synced_session(client, project)

    proposal = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/actions",
        headers=_auth(),
        json={
            "tab_id": "tab-1",
            "kind": "click",
            "locator": {"role": "button", "name": "Open account"},
            "arguments": {},
            "proposal": "Open the account details panel.",
            "proposed_by": "assistant:turn-1",
            "page_url": "https://app.example.test/account",
        },
    )
    assert proposal.status_code == 201, proposal.text
    action = proposal.json()
    denied_start = await client.post(
        f"/api/v1/browser-actions/{action['id']}/start",
        headers=_auth(),
        json={"expected_revision": action["revision"], "device_id": "desktop-1"},
    )
    assert denied_start.status_code == 422

    approved = await client.post(
        f"/api/v1/browser-actions/{action['id']}/decision",
        headers=_auth(),
        json={
            "expected_revision": action["revision"],
            "operator_id": "operator-1",
            "decision": "approve",
        },
    )
    assert approved.status_code == 200, approved.text
    approved_action = approved.json()
    assert approved_action["status"] == "approved"
    assert approved_action["approved_by"] == "operator-1"

    (
        await store.update(
            ScopePolicy,
            scope.id,
            {"allowed_domains": []},
            expected_revision=scope.revision,
        )
    )
    stale = await client.post(
        f"/api/v1/browser-actions/{action['id']}/start",
        headers=_auth(),
        json={
            "expected_revision": approved_action["revision"],
            "device_id": "desktop-1",
        },
    )
    assert stale.status_code == 422
    assert "scope changed" in stale.json()["detail"]
    assert (await store.get(BrowserAction, action["id"])).status.value == "approved"


async def test_an_action_that_never_reported_is_settled_as_unknown(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    project, _ = await _project(client, store)
    _, session = await _synced_session(client, project)

    async def post(path: str, **body):
        response = await client.post(f"/api/v1/{path}", headers=_auth(), json=body)
        assert response.status_code in {200, 201}, response.text
        return response.json()

    async def shown():
        response = await client.get(
            f"/api/v1/engagements/{project.id}/browser-workspace", headers=_auth()
        )
        return response.json()["actions"][0]

    action = await post(
        f"browser-sessions/{session['id']}/actions",
        tab_id="tab-1",
        kind="click",
        page_url="https://app.example.test/account",
        locator={"css": "button"},
        proposal="Click it",
        proposed_by="agent",
    )
    action = await post(
        f"browser-actions/{action['id']}/decision",
        decision="approve",
        operator_id="operator-1",
        expected_revision=action["revision"],
    )
    executing = await post(
        f"browser-actions/{action['id']}/start",
        device_id="desktop-1",
        expected_revision=action["revision"],
    )
    assert (await shown())["status"] == "executing"

    later = utc_now() + timedelta(minutes=11)
    monkeypatch.setattr("nebula.v3.browser_security.utc_now", lambda: later)
    lost = await shown()
    assert lost["status"] == "failed"
    assert lost["error"] == "Result unknown; the action may have taken effect."
    assert (await shown())["revision"] == lost["revision"]

    # The desktop gives up as well, then its page answers after all.
    unknown = {"result_unknown": True}
    result = f"browser-actions/{action['id']}/result"
    held = {"device_id": "desktop-1", "expected_revision": executing["revision"]}
    assert (await post(result, state="failed", result=unknown, **held)) == lost
    late = await post(result, state="complete", result={"ok": True}, **held)
    assert (late["status"], late["error"]) == ("complete", None)
    again = await client.post(
        f"/api/v1/{result}", headers=_auth(), json={"state": "failed", **held}
    )
    assert again.status_code == 422
    assert (await shown())["result"] == {"ok": True}


async def test_project_never_policy_auto_approves_native_browser_actions(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    project, _ = await _project(client, store)
    [policy] = await store.list_entities(
        AutomationProjectPolicy, engagement_id=project.id
    )
    (
        await store.update(
            AutomationProjectPolicy,
            policy.id,
            {"approval_policy": "never"},
            expected_revision=policy.revision,
        )
    )
    _, session = await _synced_session(client, project)
    proposal = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/actions",
        headers=_auth(),
        json={
            "tab_id": "tab-1",
            "kind": "click",
            "locator": {"role": "button", "name": "Open account"},
            "arguments": {},
            "proposal": "Open the account details panel.",
            "proposed_by": "assistant:turn-1",
            "page_url": "https://app.example.test/account",
        },
    )
    assert proposal.status_code == 201, proposal.text
    assert proposal.json()["status"] == "approved"
    assert proposal.json()["approved_by"] == "project-policy"


async def test_mobile_handoff_is_expiring_claimed_and_single_owner(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    project, _ = await _project(client, store)
    _, session = await _synced_session(client, project)

    queued = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/handoffs",
        headers=_auth(),
        json={
            "requested_by_device_id": "phone-1",
            "command": "navigate",
            "url": "https://app.example.test/profile",
        },
    )
    assert queued.status_code == 201, queued.text
    handoff = queued.json()
    assert handoff["status"] == "queued"

    claimed = await client.post(
        f"/api/v1/browser-handoffs/{handoff['id']}/claim",
        headers=_auth(),
        json={
            "expected_revision": handoff["revision"],
            "desktop_device_id": "desktop-1",
        },
    )
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["status"] == "claimed"
    second_claim = await client.post(
        f"/api/v1/browser-handoffs/{handoff['id']}/claim",
        headers=_auth(),
        json={
            "expected_revision": claimed.json()["revision"],
            "desktop_device_id": "desktop-2",
        },
    )
    assert second_claim.status_code == 422
    assert (await store.count(BrowserHandoff)) == 1


async def test_replay_is_inert_until_approval_and_rejects_secret_headers(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    project, _ = await _project(client, store)
    _, session = await _synced_session(client, project)
    base = {
        "tab_id": "tab-1",
        "kind": "replay",
        "locator": {},
        "arguments": {
            "method": "POST",
            "url": "https://203.0.113.10/api/profile",
            "headers": {"Content-Type": "application/json"},
            "body": '{"name":"analyst"}',
        },
        "proposal": "Replay the captured profile request with a non-secret edit.",
        "proposed_by": "operator-1",
        "page_url": "https://app.example.test/",
    }
    proposed = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/actions", headers=_auth(), json=base
    )
    assert proposed.status_code == 201, proposed.text
    assert proposed.json()["status"] == "proposed"

    secret = {
        **base,
        "arguments": {
            **base["arguments"],
            "headers": {"Authorization": "Bearer secret"},
        },
    }
    denied = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/actions",
        headers=_auth(),
        json=secret,
    )
    assert denied.status_code == 422
    assert "reusable secrets" in denied.json()["detail"]
    assert "Bearer secret" not in str(
        (await store.list_entities(BrowserAction, engagement_id=project.id, limit=100))
    )


async def test_websocket_payload_preview_requires_body_capture_mode(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    project, _ = await _project(client, store)
    _, session = await _synced_session(client, project)
    exchange = (
        await client.post(
            f"/api/v1/browser-sessions/{session['id']}/traffic",
            headers=_auth(),
            json={
                "tab_id": "tab-1",
                "method": "GET",
                "url": "https://app.example.test/socket",
                "protocol": "websocket",
                "status_code": 101,
            },
        )
    ).json()
    frame = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/websocket-frames",
        headers=_auth(),
        json={
            "exchange_id": exchange["id"],
            "direction": "server",
            "opcode": "text",
            "payload_preview": "sensitive message",
            "payload_sha256": "a" * 64,
            "payload_bytes": 17,
        },
    )
    assert frame.status_code == 201, frame.text
    assert frame.json()["payload_preview"] == ""
    assert frame.json()["truncated"] is True
    assert (await store.count(BrowserWebSocketFrame)) == 1


async def test_capture_requires_explicit_trust_and_supports_upstream_and_redacted_bodies(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    project, _ = await _project(client, store)
    _, session = await _synced_session(client, project)
    base = {
        "expected_revision": session["revision"],
        "capture_mode": "headers",
        "proxy_enabled": True,
        "interception_enabled": True,
        "upstream_proxy_enabled": False,
        "upstream_proxy_url": None,
    }
    untrusted = await client.put(
        f"/api/v1/browser-sessions/{session['id']}/capture-settings",
        headers=_auth(),
        json=base,
    )
    assert untrusted.status_code == 422
    assert "trust acknowledgement" in untrusted.json()["detail"]

    trusted = await client.put(
        f"/api/v1/browser-sessions/{session['id']}/capture-settings",
        headers=_auth(),
        json={**base, "trust_acknowledged": True},
    )
    assert trusted.status_code == 200, trusted.text
    assert trusted.json()["proxy_trust_acknowledged"] is True

    upstream = await client.put(
        f"/api/v1/browser-sessions/{session['id']}/capture-settings",
        headers=_auth(),
        json={
            **base,
            "expected_revision": trusted.json()["revision"],
            "trust_acknowledged": True,
            "upstream_proxy_enabled": True,
            "upstream_proxy_url": "http://proxy.example.test:8080",
        },
    )
    assert upstream.status_code == 200, upstream.text
    assert upstream.json()["upstream_proxy_enabled"] is True
    assert upstream.json()["upstream_proxy_url"] == "http://proxy.example.test:8080"

    bodies = await client.put(
        f"/api/v1/browser-sessions/{session['id']}/capture-settings",
        headers=_auth(),
        json={
            **base,
            "expected_revision": upstream.json()["revision"],
            "trust_acknowledged": True,
            "capture_mode": "bodies",
            "upstream_proxy_enabled": True,
            "upstream_proxy_url": "http://proxy.example.test:8080",
        },
    )
    assert bodies.status_code == 200, bodies.text
    body = base64.b64encode(
        b'{"username":"alice","password":"do-not-store","note":"safe"}'
    ).decode()
    artifact = await client.post(
        f"/api/v1/browser-sessions/{session['id']}/body-artifacts",
        headers=_auth(),
        json={
            "direction": "request",
            "content_base64": body,
            "media_type": "application/json",
        },
    )
    assert artifact.status_code == 201, artifact.text
    stored = await store.get(
        __import__("nebula.v3.domain", fromlist=["Artifact"]).Artifact,
        artifact.json()["id"],
    )
    assert stored.redacted is True
    assert b"do-not-store" not in ArtifactStore(tmp_path / "artifacts").read(stored)


@pytest.mark.parametrize(
    ("capture_mode", "proxy_enabled", "interception_enabled", "upstream_enabled"),
    list(
        product(
            ("metadata", "headers", "bodies"),
            (False, True),
            (False, True),
            (False, True),
        )
    ),
)
async def test_browser_capture_settings_matrix(
    tmp_path, capture_mode, proxy_enabled, interception_enabled, upstream_enabled
):
    """Every stored capture combination has one coherent visible/transport state."""
    store = NebulaStore(tmp_path / "nebula.db")
    client = TestClient(create_app(store, auth_token="test-token"))
    project, _ = await _project(client, store)
    _, session = await _synced_session(client, project)
    before = (await store.get(BrowserSession, session["id"])).model_dump()
    response = await client.put(
        f"/api/v1/browser-sessions/{session['id']}/capture-settings",
        headers=_auth(),
        json={
            "expected_revision": session["revision"],
            "capture_mode": capture_mode,
            "proxy_enabled": proxy_enabled,
            "trust_acknowledged": proxy_enabled,
            "interception_enabled": interception_enabled,
            "upstream_proxy_enabled": upstream_enabled,
            "upstream_proxy_url": "http://proxy.example.test:8080"
            if upstream_enabled
            else None,
        },
    )
    if interception_enabled and not proxy_enabled:
        assert response.status_code == 422, response.text
        assert "interception requires" in response.json()["detail"]
        assert (await store.get(BrowserSession, session["id"])).model_dump() == before
    else:
        assert response.status_code == 200, response.text
        saved = response.json()
        persisted = next(
            item
            for item in (await _workspace(client, project))["sessions"]
            if item["id"] == session["id"]
        )
        for snapshot in (saved, persisted):
            assert snapshot["capture_mode"] == capture_mode
            assert snapshot["proxy_enabled"] is proxy_enabled
            assert snapshot["interception_enabled"] is interception_enabled
            assert snapshot["upstream_proxy_enabled"] is upstream_enabled
            assert snapshot["proxy_trust_acknowledged"] is proxy_enabled


pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"user":"é","token":"abc', '{"user":"é"}'),
        (
            '{"a":{"password":"x","b":[1,{"c":"}, \\"',
            '{"a":{"password":"<redacted>","b":[1,{}]}}',
        ),
        ('[{"a":1},{"secret":12', '[{"a":1},{}]'),
        ('{"a":1}', '{"a":1}'),
    ],
)
def test_the_start_of_a_json_body_is_stored_redacted(body, expected):
    assert (
        redact_browser_body(body.encode(), "application/json", truncated=True).decode()
        == expected
    )
    if body != expected:
        with pytest.raises(BrowserWorkflowError, match="valid UTF-8 JSON"):
            redact_browser_body(body.encode(), "application/json")


def test_the_start_of_a_text_body_may_end_anywhere_and_stays_within_the_limit():
    cut_character = "price €".encode()[:-1]
    assert redact_browser_body(cut_character, "text/plain", truncated=True) == b"price "
    cut_value = b'a=1 password="two words'
    assert (
        redact_browser_body(cut_value, "text/plain", truncated=True)
        == b"a=1 password=<redacted>"
    )
    full = b"token=a " + b"x" * (MAX_BROWSER_BODY_ARTIFACT_BYTES - 8)
    stored = redact_browser_body(full, "text/plain", truncated=True)
    assert len(stored) == MAX_BROWSER_BODY_ARTIFACT_BYTES
    assert stored.startswith(b"token=<redacted> x")


@pytest.mark.parametrize("quote", ['"', "'"])
def test_a_quoted_secret_cut_after_several_lines_is_redacted_whole(quote):
    body = f"a=1 token={quote}first\nsecond secret\nthird".encode()
    stored = redact_browser_body(body, "text/plain", truncated=True)
    assert stored == b"a=1 token=<redacted>"
    started = time.perf_counter()
    for unit in (quote, f"token={quote}", f"token={quote}\n{quote}", "token="):
        full = (unit * MAX_BROWSER_BODY_ARTIFACT_BYTES).encode()
        redact_browser_body(
            full[:MAX_BROWSER_BODY_ARTIFACT_BYTES], "text/plain", truncated=True
        )
    assert time.perf_counter() - started < 20


def test_websocket_protocols_are_redacted_because_they_can_carry_tokens():
    name = "Sec-WebSocket-Protocol"
    stored = redact_browser_headers({name: "bearer, s3cret"})
    assert stored[name].startswith("<redacted:sha256:")


@pytest.mark.parametrize("deleted", [False, True])
async def test_opening_a_project_twice_at_once_creates_one_browser_identity(
    tmp_path, deleted
):
    store = NebulaStore(tmp_path / "core.db")
    project = await store.create(Engagement(name="Opened twice"))
    # Other parts of the worker open it through their own instance.
    services = [BrowserSecurityService(store) for _ in range(5)]
    service = services[0]
    if deleted:
        first = await service.workspace(project.id)
        await store.delete(BrowserSession, first.sessions[0].id)
        await store.delete(BrowserIdentity, first.identities[0].id)
    opened = await asyncio.gather(*(item.workspace(project.id) for item in services))
    again = await service.workspace(project.id)
    assert len(again.identities) == len(again.sessions) == 1
    assert again.sessions[0].identity_id == again.identities[0].id
    if not deleted:
        assert {item.identities[0].id for item in opened} == {again.identities[0].id}


def test_a_captured_json_body_keeps_every_entry_and_redacts_the_last():
    items = [{"n": index, "token": "secret"} for index in range(1_200)]
    body = {"items": items, **{f"k{index}": index for index in range(700)}}
    stored = json.loads(
        redact_browser_body(json.dumps(body).encode(), "application/json")
    )
    assert len(stored) == 701 and stored["k699"] == 699
    assert stored["items"] == [
        {"n": index, "token": "<redacted>"} for index in range(1_200)
    ]
