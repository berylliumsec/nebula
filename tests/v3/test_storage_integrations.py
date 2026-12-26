"""Public sender isolation, durable incidents, and operator action contracts."""

from __future__ import annotations
import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

from tests.v3.async_test_support import AsyncTestClient as TestClient
from jsonschema import Draft202012Validator, FormatChecker

from nebula.v3.api import create_app
from nebula.v3.domain import (
    ChatQueue,
    ChatSession,
    Engagement,
    HarnessKind,
    HarnessProfile,
    HarnessSession,
    ProviderProfile,
    StorageAction,
    StorageDispatch,
    StorageEventReceipt,
    StorageIncident,
    StorageVolume,
    utc_now,
)
from nebula.v3.storage import NebulaStore

AUTH = {"Authorization": "Bearer operator-token"}


def test_published_event_schema_matches_versioned_sender_contract():
    schema = json.loads(
        (
            Path(__file__).parents[2] / "docs/schemas/storage-event-v1.schema.json"
        ).read_text()
    )
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    report = event()
    validator.validate(report)
    validator.validate(
        {**report, "state": "unavailable", "free_bytes": None, "total_bytes": None}
    )
    assert list(
        validator.iter_errors({**report, "state": "warning", "free_bytes": None})
    )
    assert list(validator.iter_errors({**report, "schema_version": 2}))


async def test_openapi_exposes_versioned_event_and_inventory_bodies(tmp_path):
    client, _ = await setup(tmp_path)
    paths = (await client.get("/openapi.json")).json()["paths"]
    for path in ("events", "test"):
        body = paths[f"/api/v1/storage/{path}"]["post"]["requestBody"]
        schema = body["content"]["application/json"]["schema"]
        assert schema["properties"]["schema_version"]["const"] == 1
        assert {"event_id", "observed_at", "device", "volume", "state"} <= set(
            schema["required"]
        )
    inventory = paths["/api/v1/storage/inventory"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert inventory["properties"]["schema_version"]["const"] == 1
    assert "devices" in inventory["required"]


async def setup(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    (await store.create(Engagement(id="storage-project", name="Storage project")))
    (
        await store.create(
            ProviderProfile(
                id="storage-provider",
                name="Local model",
                provider_type="openai_compatible",
                model_allowlist=["test-model"],
            )
        )
    )
    app = create_app(store, auth_token="operator-token")
    return TestClient(app, base_url="https://testserver"), store


def event(event_id="observation-1", *, state="warning", observed_at=None, free=20):
    return {
        "schema_version": 1,
        "event_id": event_id,
        "observed_at": (observed_at or utc_now()).isoformat(),
        "kind": "snapshot",
        "device": {"id": "nas-1", "label": "NAS One"},
        "volume": {"id": "data", "label": "Data", "path": "/data"},
        "state": state,
        "free_bytes": free,
        "total_bytes": 100,
    }


async def enroll(client):
    result = await client.post(
        "/api/v1/storage/sources",
        headers=AUTH,
        json={
            "name": "NAS",
            "engagement_id": "storage-project",
            "backend": "provider",
            "profile_id": "storage-provider",
            "model": "test-model",
            "reporting_interval_seconds": 60,
        },
    )
    assert result.status_code == 201, result.text
    return result.json()


async def test_enrollment_test_endpoint_and_sender_authorization(tmp_path):
    client, store = await setup(tmp_path)
    created = await enroll(client)
    token = created["token"]
    source_id = created["source"]["id"]
    assert token not in str(
        (await store.get_by_kind("storage_sources", source_id)).model_dump()
    )
    report = event()
    headers = {"Authorization": "Bearer " + token}
    assert (
        await client.post("/api/v1/storage/test", headers=headers, json=report)
    ).json()["valid"]
    assert (await store.count(StorageVolume)) == 0
    assert (
        await client.post("/api/v1/storage/events", headers=headers, json=report)
    ).status_code == 403
    assert (
        await client.post(
            "/api/v1/storage/events",
            headers={"Authorization": "Bearer wrong"},
            json=report,
        )
    ).status_code == 401
    assert (await client.post("/api/v1/storage/events", json=report)).status_code == 401
    enabled = await client.patch(
        f"/api/v1/storage/sources/{source_id}",
        headers=AUTH,
        json={"expected_revision": created["source"]["revision"], "enabled": True},
    )
    assert enabled.status_code == 200, enabled.text
    assert (
        await client.post(
            "/api/v1/storage/events",
            headers=headers,
            json={**report, "free_bytes": 200},
        )
    ).status_code == 422
    assert (
        await client.post(
            "/api/v1/storage/events", headers=headers, content=b" " * (64 * 1024 + 1)
        )
    ).status_code == 413
    assert (
        await client.post("/api/v1/storage/events", headers=headers, json=report)
    ).status_code == 202
    assert (await store.count(StorageVolume)) == 1
    rotated = await client.post(
        f"/api/v1/storage/sources/{source_id}/rotate", headers=AUTH
    )
    assert rotated.status_code == 200
    assert (
        await client.post(
            "/api/v1/storage/events", headers=headers, json=event("observation-2")
        )
    ).status_code == 401
    fresh = {"Authorization": "Bearer " + rotated.json()["token"]}
    assert (
        await client.post(
            "/api/v1/storage/events", headers=fresh, json=event("observation-2")
        )
    ).status_code == 202
    assert (
        await client.post(f"/api/v1/storage/sources/{source_id}/revoke", headers=AUTH)
    ).status_code == 200
    assert (
        await client.post(
            "/api/v1/storage/events", headers=fresh, json=event("observation-3")
        )
    ).status_code == 401


async def test_source_token_changes_reject_stale_browser_revisions(tmp_path):
    client, _ = await setup(tmp_path)
    created = await enroll(client)
    source_id = created["source"]["id"]
    initial_revision = created["source"]["revision"]
    endpoint = f"/api/v1/storage/sources/{source_id}"
    rotated = await client.post(
        f"{endpoint}/rotate",
        headers=AUTH,
        json={"expected_revision": initial_revision},
    )
    assert rotated.status_code == 200, rotated.text
    current_revision = rotated.json()["source"]["revision"]
    assert current_revision > initial_revision
    assert (
        await client.post(
            f"{endpoint}/rotate",
            headers=AUTH,
            json={"expected_revision": initial_revision},
        )
    ).status_code == 409
    assert (
        await client.post(
            f"{endpoint}/revoke",
            headers=AUTH,
            json={"expected_revision": initial_revision},
        )
    ).status_code == 409
    fresh = {"Authorization": "Bearer " + rotated.json()["token"]}
    assert (
        await client.post("/api/v1/storage/test", headers=fresh, json=event())
    ).status_code == 200
    revoked = await client.post(
        f"{endpoint}/revoke",
        headers=AUTH,
        json={"expected_revision": current_revision},
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["enabled"] is False
    assert (
        await client.post("/api/v1/storage/test", headers=fresh, json=event())
    ).status_code == 401


async def test_callback_auth_is_required_and_source_can_be_disabled_after_runtime_fails(
    tmp_path,
):
    client, store = await setup(tmp_path)
    invalid = await client.post(
        "/api/v1/storage/sources",
        headers=AUTH,
        json={
            "name": "NAS",
            "engagement_id": "storage-project",
            "backend": "provider",
            "profile_id": "storage-provider",
            "model": "test-model",
            "callback_url": "https://storage.example.test",
        },
    )
    assert invalid.status_code == 422
    created = (await enroll(client))["source"]
    enabled = await client.patch(
        f"/api/v1/storage/sources/{created['id']}",
        headers=AUTH,
        json={"expected_revision": created["revision"], "enabled": True},
    )
    assert enabled.status_code == 200
    profile = await store.get(ProviderProfile, "storage-provider")
    (
        await store.update(
            ProviderProfile,
            profile.id,
            {"enabled": False},
            expected_revision=profile.revision,
        )
    )
    disabled = await client.patch(
        f"/api/v1/storage/sources/{created['id']}",
        headers=AUTH,
        json={"expected_revision": enabled.json()["revision"], "enabled": False},
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False


async def test_duplicate_late_worsening_resolution_and_restart(tmp_path):
    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = created["source"]
    (
        await client.patch(
            f"/api/v1/storage/sources/{source['id']}",
            headers=AUTH,
            json={"expected_revision": source["revision"], "enabled": True},
        )
    )
    sender = {"Authorization": "Bearer " + created["token"]}
    first_time = utc_now()
    first = event(observed_at=first_time)
    accepted = await client.post("/api/v1/storage/events", headers=sender, json=first)
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["current"] is True
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=first)
    ).json()["duplicate"] is True
    assert (
        await client.post(
            "/api/v1/storage/events", headers=sender, json={**first, "free_bytes": 1}
        )
    ).status_code == 409
    late = event(
        "late", state="healthy", observed_at=first_time - timedelta(minutes=1), free=90
    )
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=late)
    ).json()["current"] is False
    assert (await store.count(StorageIncident)) == 1
    assert (await store.count(StorageEventReceipt)) == 2
    incident = (await store.list_entities(StorageIncident))[0]
    assert (await store.list_entities(StorageVolume))[0].state == "warning"
    assert (await store.count(ChatSession)) == 1
    assert (await store.count(StorageDispatch)) == 1
    worse = event(
        "worse", state="critical", observed_at=first_time + timedelta(seconds=1), free=5
    )
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=worse)
    ).status_code == 202
    assert (await store.count(StorageIncident)) == 1
    assert (await store.count(ChatSession)) == 1
    assert (await store.count(StorageDispatch)) == 2
    healthy = event(
        "healthy",
        state="healthy",
        observed_at=first_time + timedelta(seconds=2),
        free=80,
    )
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=healthy)
    ).status_code == 202
    assert (await store.get(StorageIncident, incident.id)).state == "resolved"
    # A fresh Core sees durable state, including the old linked conversation.
    reloaded = create_app(database=tmp_path / "core.db", auth_token="operator-token")
    async with TestClient(reloaded, base_url="https://testserver") as restarted:
        dashboard = (await restarted.get("/api/v1/storage", headers=AUTH)).json()
        assert len(dashboard["incidents"]) == 1
        assert dashboard["incidents"][0]["chat_session_id"] == incident.chat_session_id
    assert (await store.count(ChatSession)) == 1


async def test_callback_offer_preview_approval_and_uncertain_lookup(tmp_path):
    client, store = await setup(tmp_path)
    service = client.app.state.storage_integrations
    created = await enroll(client)
    source = created["source"]
    source_entity = await store.get_by_kind("storage_sources", source["id"])
    source_entity = await store.update(
        type(source_entity),
        source["id"],
        {"enabled": True, "callback_url": "http://127.0.0.1:8766"},
        expected_revision=source_entity.revision,
    )
    sender = {"Authorization": "Bearer " + created["token"]}
    calls = []
    preview_mode = {"value": "drift"}

    async def callback(_source, path, body):
        calls.append((path, body))
        if path == "/v1/diagnose":
            return {
                "diagnostics": "read-only check",
                "offers": [{"id": "copy", "title": "Copy artifact"}],
            }
        if path.endswith("/preview"):
            from nebula.v3.storage_integrations import _digest

            effects = [
                {"operation": "copy", "source": "/fixture", "disposition": "retained"}
            ]
            return {
                "effects": effects,
                "digest": "0" * 64
                if preview_mode["value"] == "drift"
                else _digest(effects),
                "expires_at": (
                    utc_now()
                    + timedelta(minutes=11 if preview_mode["value"] == "long" else 5)
                ).isoformat(),
            }
        if path.endswith("/execute"):
            raise httpx.TimeoutException("lost response")
        return {"status": "complete", "receipt": {"copied": True}}

    import httpx

    service._callback = callback
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=event())
    ).status_code == 202
    action = (await store.list_entities(StorageAction))[0]
    assert (
        await client.post(f"/api/v1/storage/actions/{action.id}/preview", headers=AUTH)
    ).status_code == 502
    preview_mode["value"] = "long"
    assert (
        await client.post(f"/api/v1/storage/actions/{action.id}/preview", headers=AUTH)
    ).status_code == 502
    preview_mode["value"] = "valid"
    preview = await client.post(
        f"/api/v1/storage/actions/{action.id}/preview", headers=AUTH
    )
    assert preview.status_code == 200, preview.text
    digest = preview.json()["digest"]
    assert (
        await client.post(
            f"/api/v1/storage/actions/{action.id}/approve",
            headers=AUTH,
            json={"digest": "0" * 64},
        )
    ).status_code == 409
    approval = await client.post(
        f"/api/v1/storage/actions/{action.id}/approve",
        headers=AUTH,
        json={"digest": digest},
    )
    assert approval.status_code == 200, approval.text
    assert approval.json()["status"] == "complete"
    assert approval.json()["receipt"] == {"copied": True}
    assert sum(path.endswith("/execute") for path, _ in calls) == 1
    assert sum(path.endswith("/status") for path, _ in calls) == 1
    current_source = await store.get_by_kind("storage_sources", source["id"])
    (
        await store.update(
            type(current_source),
            source["id"],
            {"enabled": False},
            expected_revision=current_source.revision,
        )
    )
    assert (
        await client.post(f"/api/v1/storage/actions/{action.id}/preview", headers=AUTH)
    ).status_code == 409


async def test_source_preview_refusal_is_actionable_conflict(tmp_path, monkeypatch):
    class Callback(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.headers["Authorization"] == "Bearer callback-token"
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/v1/diagnose":
                code = 200
                body = {
                    "diagnostics": "read-only check",
                    "offers": [
                        {
                            "id": "archive-copy:controller:fixture",
                            "title": "Archive copy · /fixture",
                        }
                    ],
                }
            else:
                assert self.path.endswith("/preview")
                code = 409
                body = {"error": "unsupported tree entry: /fixture/backup-link"}
            encoded = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Callback)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("NEBULA_TEST_STORAGE_CALLBACK_TOKEN", "callback-token")
        client, store = await setup(tmp_path)
        created = await enroll(client)
        source = await store.get_by_kind("storage_sources", created["source"]["id"])
        (
            await store.update(
                type(source),
                source.id,
                {
                    "enabled": True,
                    "callback_url": f"http://127.0.0.1:{server.server_port}",
                    "callback_credential_ref": "env:NEBULA_TEST_STORAGE_CALLBACK_TOKEN",
                },
                expected_revision=source.revision,
            )
        )
        sender = {"Authorization": "Bearer " + created["token"]}
        assert (
            await client.post("/api/v1/storage/events", headers=sender, json=event())
        ).status_code == 202
        action = (await store.list_entities(StorageAction))[0]
        preview = await client.post(
            f"/api/v1/storage/actions/{action.id}/preview", headers=AUTH
        )
        assert preview.status_code == 409, preview.text
        assert preview.json()["detail"] == (
            "Storage source refused preview: unsupported tree entry: /fixture/backup-link"
        )
        saved = await store.get(StorageAction, action.id)
        assert saved.status == "offered" and saved.digest is None
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


async def test_uncertain_action_remains_visible_when_status_callback_is_down(tmp_path):
    import httpx
    from nebula.v3.storage_integrations import _digest

    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = await store.get_by_kind("storage_sources", created["source"]["id"])
    (
        await store.update(
            type(source),
            source.id,
            {"enabled": True, "callback_url": "http://127.0.0.1:8766"},
            expected_revision=source.revision,
        )
    )
    calls = []
    effects = [{"operation": "copy", "source": "/fixture", "disposition": "retained"}]

    async def unavailable(_source, path, _body):
        calls.append(path)
        if path == "/v1/diagnose":
            return {
                "diagnostics": "read-only check",
                "offers": [{"id": "copy", "title": "Copy artifact"}],
            }
        if path.endswith("/preview"):
            return {
                "effects": effects,
                "digest": _digest(effects),
                "expires_at": (utc_now() + timedelta(minutes=5)).isoformat(),
            }
        raise httpx.TimeoutException("source reply lost")

    client.app.state.storage_integrations._callback = unavailable
    sender = {"Authorization": "Bearer " + created["token"]}
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=event())
    ).status_code == 202
    action = (await store.list_entities(StorageAction))[0]
    digest = (
        await client.post(f"/api/v1/storage/actions/{action.id}/preview", headers=AUTH)
    ).json()["digest"]
    approval = await client.post(
        f"/api/v1/storage/actions/{action.id}/approve",
        headers=AUTH,
        json={"digest": digest},
    )
    assert approval.status_code == 200, approval.text
    assert approval.json()["status"] == "uncertain"
    assert "status lookup failed" in approval.json()["error"]
    assert sum(path.endswith("/execute") for path in calls) == 1
    assert sum(path.endswith("/status") for path in calls) == 1
    # Another preview would forget the run whose result is still unknown.
    again = await client.post(
        f"/api/v1/storage/actions/{action.id}/preview", headers=AUTH
    )
    assert again.status_code == 409, again.text
    assert (await store.get(StorageAction, action.id)).status == "uncertain"

    async def recovered(_source, path, _body):
        assert path.endswith("/status")
        return {"status": "complete", "receipt": {"copied": True}}

    client.app.state.storage_integrations._callback = recovered
    reconciled = await client.post(
        f"/api/v1/storage/actions/{action.id}/reconcile", headers=AUTH
    )
    assert reconciled.status_code == 200, reconciled.text
    assert reconciled.json()["status"] == "complete"
    assert reconciled.json()["receipt"] == {"copied": True}
    assert sum(path.endswith("/execute") for path in calls) == 1


async def test_a_report_dated_in_the_future_does_not_silence_its_volume(tmp_path):
    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = created["source"]
    enabled = await client.patch(
        f"/api/v1/storage/sources/{source['id']}",
        headers=AUTH,
        json={"expected_revision": source["revision"], "enabled": True},
    )
    assert enabled.status_code == 200, enabled.text
    sender = {"Authorization": "Bearer " + created["token"]}

    async def report(event_id, **fields):
        answer = await client.post(
            "/api/v1/storage/events", headers=sender, json=event(event_id, **fields)
        )
        assert answer.status_code == 202, answer.text
        return answer.json()["current"]

    ahead = utc_now() + timedelta(days=3)
    assert await report("ahead", state="healthy", observed_at=ahead, free=90)
    before = utc_now() - timedelta(minutes=5)
    assert not await report("late", state="warning", observed_at=before)
    assert await report("full", state="critical", free=2)
    assert (await store.list_entities(StorageVolume))[0].state == "critical"
    assert await store.count(StorageIncident) == 1


async def test_inventory_staleness_and_callback_failure_keep_alert_visible(tmp_path):
    import httpx

    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = created["source"]
    source_entity = await store.get_by_kind("storage_sources", source["id"])
    (
        await store.update(
            type(source_entity),
            source["id"],
            {"enabled": True, "callback_url": "http://127.0.0.1:8766"},
            expected_revision=source_entity.revision,
        )
    )
    sender = {"Authorization": "Bearer " + created["token"]}
    inventory = await client.post(
        "/api/v1/storage/inventory",
        headers=sender,
        json={"schema_version": 1, "devices": [{"id": "nas-1", "label": "NAS One"}]},
    )
    assert inventory.status_code == 202, inventory.text
    assert (await store.count(StorageVolume)) == 0

    async def unavailable(_source, _path, _body):
        raise httpx.ConnectError("callback offline")

    client.app.state.storage_integrations._callback = unavailable
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=event())
    ).status_code == 202
    dashboard = (await client.get("/api/v1/storage", headers=AUTH)).json()
    assert dashboard["incidents"][0]["callback_error"] == "callback offline"
    assert dashboard["incidents"][0]["dispatch_status"] == "queued"
    assert dashboard["actions"] == []
    assert len(dashboard["devices"]) == 1
    assert dashboard["volumes"][0]["state"] == "warning"
    chat_id = dashboard["incidents"][0]["chat_session_id"]
    queue = await store.get(ChatQueue, "chat-queue-" + chat_id)
    prompt = queue.items[0]["request"]["messages"][0]["content"]
    assert "Read-only diagnostics are unavailable" in prompt
    assert "callback offline" not in prompt
    volume = (await store.list_entities(StorageVolume))[0]
    (
        await store.update(
            StorageVolume,
            volume.id,
            {"received_at": utc_now() - timedelta(seconds=61)},
            expected_revision=volume.revision,
        )
    )
    stale = (await client.get("/api/v1/storage", headers=AUTH)).json()["volumes"][0]
    assert stale["stale"] is True
    assert stale["state"] == "warning"


async def test_configured_runtime_failure_stays_retryable(tmp_path):
    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = created["source"]
    (
        await client.patch(
            f"/api/v1/storage/sources/{source['id']}",
            headers=AUTH,
            json={"expected_revision": source["revision"], "enabled": True},
        )
    )
    profile = await store.get(ProviderProfile, "storage-provider")
    (
        await store.update(
            ProviderProfile,
            profile.id,
            {"enabled": False},
            expected_revision=profile.revision,
        )
    )
    sender = {"Authorization": "Bearer " + created["token"]}
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=event())
    ).status_code == 202
    dashboard = (await client.get("/api/v1/storage", headers=AUTH)).json()
    assert dashboard["incidents"][0]["dispatch_status"] == "failed"
    assert dashboard["dispatches"][0]["status"] == "failed"
    assert (await store.count(ChatSession)) == 0
    disabled = await store.get(ProviderProfile, "storage-provider")
    (
        await store.update(
            ProviderProfile,
            disabled.id,
            {"enabled": True},
            expected_revision=disabled.revision,
        )
    )
    dispatch_id = dashboard["dispatches"][0]["id"]
    retried = await client.post(
        f"/api/v1/storage/dispatches/{dispatch_id}/retry", headers=AUTH
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "queued"
    assert (await store.count(ChatSession)) == 1
    chat = (await store.list_entities(ChatSession))[0]
    queue = await store.get(ChatQueue, "chat-queue-" + chat.id)
    items = [dict(item) for item in queue.items]
    items[0].update(status="needs_review", detail="configured runtime failed")
    (
        await store.update(
            ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
        )
    )
    surfaced = (await client.get("/api/v1/storage", headers=AUTH)).json()["dispatches"][
        0
    ]
    assert surfaced["queue_status"] == "needs_review"
    assert surfaced["queue_detail"] == "configured runtime failed"


async def test_harness_source_dispatch_opens_its_session_and_queues_the_alert(
    tmp_path,
):
    client, store = await setup(tmp_path)
    (
        await store.create(
            HarnessProfile(
                id="storage-harness",
                name="Codex fixture",
                kind=HarnessKind.CODEX_APP_SERVER,
                executable="/bin/true",
                default_model="test-model",
                privacy={"local_only": True, "permits_sensitive_data": True},
            )
        )
    )
    created = await client.post(
        "/api/v1/storage/sources",
        headers=AUTH,
        json={
            "name": "NAS",
            "engagement_id": "storage-project",
            "backend": "harness",
            "profile_id": "storage-harness",
            "model": "test-model",
            "reporting_interval_seconds": 60,
        },
    )
    assert created.status_code == 201, created.text
    source = created.json()["source"]
    (
        await client.patch(
            f"/api/v1/storage/sources/{source['id']}",
            headers=AUTH,
            json={"expected_revision": source["revision"], "enabled": True},
        )
    )
    sender = {"Authorization": "Bearer " + created.json()["token"]}
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=event())
    ).status_code == 202
    dashboard = (await client.get("/api/v1/storage", headers=AUTH)).json()
    assert dashboard["dispatches"][0]["status"] == "queued", dashboard["dispatches"]
    assert dashboard["dispatches"][0]["queue_status"] == "queued"
    # The first alert opens the harness session its chat and follow-up run in.
    chat = await store.get(ChatSession, dashboard["incidents"][0]["chat_session_id"])
    assert chat.backend == "harness"
    assert (
        await store.get(HarnessSession, chat.harness_session_id)
    ).harness_profile_id == "storage-harness"
    queue = await store.get(ChatQueue, "chat-queue-" + chat.id)
    assert queue.items[0]["request"]["harness_session_id"] == chat.harness_session_id


async def _seed_history(store, model, count, *, prefix="older", days=1, **fields):
    """Insert ``count`` rows ``days`` old, as a long-lived Core keeps them."""
    from sqlalchemy import insert

    from nebula.v3.database import EntityRow

    started = utc_now() - timedelta(days=days)
    rows = []
    for index in range(count):
        entity = model(
            id=f"{prefix}-{model.entity_kind}-{index:05d}",
            created_at=started + timedelta(seconds=index),
            updated_at=started + timedelta(seconds=index),
            **{
                key: value.format(index=index) if isinstance(value, str) else value
                for key, value in fields.items()
            },
        )
        rows.append(
            dict(
                id=entity.id,
                kind=entity.entity_kind,
                engagement_id=None,
                revision=entity.revision,
                payload=entity.model_dump(mode="json"),
                created_at=entity.created_at,
                updated_at=entity.updated_at,
            )
        )
    async with store.database.session() as session:
        for offset in range(0, len(rows), 500):
            await session.execute(insert(EntityRow), rows[offset : offset + 500])


async def test_a_new_report_is_dispatched_after_two_thousand_older_dispatches(
    tmp_path,
):
    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = created["source"]
    (
        await client.patch(
            f"/api/v1/storage/sources/{source['id']}",
            headers=AUTH,
            json={"expected_revision": source["revision"], "enabled": True},
        )
    )
    # Every report that opens or worsens an incident leaves a dispatch row,
    # and settled rows are kept. Two thousand of them are ordinary history.
    await _seed_history(
        store,
        StorageDispatch,
        2000,
        incident_id="older-incident-{index}",
        source_id=source["id"],
        event_id="older-{index}",
        prompt="An older storage alert",
        status="queued",
    )
    sender = {"Authorization": "Bearer " + created["token"]}
    accepted = await client.post("/api/v1/storage/events", headers=sender, json=event())
    assert accepted.status_code == 202, accepted.text
    service = client.app.state.storage_integrations
    await service.dispatch_pending()
    [incident] = await store.list_entities(StorageIncident)
    [dispatch] = await store.find_entities(
        StorageDispatch, {"incident_id": incident.id}
    )
    # Dispatch number 2,001 still reaches the incident chat.
    assert dispatch.status == "queued", dispatch
    queue = await store.get(ChatQueue, "chat-queue-" + incident.chat_session_id)
    assert [item["key"] for item in queue.items] == [dispatch.id]


async def test_the_storage_page_lists_new_and_open_records_past_old_history(
    tmp_path,
):
    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = created["source"]
    (
        await client.patch(
            f"/api/v1/storage/sources/{source['id']}",
            headers=AUTH,
            json={"expected_revision": source["revision"], "enabled": True},
        )
    )
    old = utc_now() - timedelta(days=1)
    # An offer still waiting for the operator, older than any settled record.
    await _seed_history(
        store,
        StorageAction,
        1,
        prefix="waiting",
        days=2,
        source_id=source["id"],
        incident_id="older-incident",
        offer_id="offer-{index}",
        title="Expand the volume",
    )
    for model, fields in (
        (
            StorageIncident,
            dict(
                volume_key="older-volume-{index}",
                state="resolved",
                opened_at=old,
                last_observed_at=old,
                resolved_at=old,
                chat_session_id="older-chat-{index}",
            ),
        ),
        (
            StorageAction,
            dict(
                incident_id="older-incident-{index}",
                offer_id="offer-{index}",
                title="Expand the volume",
                status="complete",
            ),
        ),
        (
            StorageDispatch,
            dict(
                incident_id="older-incident-{index}",
                event_id="older-{index}",
                prompt="An older storage alert",
                status="queued",
            ),
        ),
    ):
        await _seed_history(store, model, 2000, source_id=source["id"], **fields)
    sender = {"Authorization": "Bearer " + created["token"]}
    accepted = await client.post("/api/v1/storage/events", headers=sender, json=event())
    assert accepted.status_code == 202, accepted.text
    await client.app.state.storage_integrations.dispatch_pending()
    dashboard = (await client.get("/api/v1/storage", headers=AUTH)).json()
    incidents, actions = dashboard["incidents"], dashboard["actions"]
    # Each list stays bounded, keeps the open records and the newest history,
    # and is still ordered oldest first.
    assert len(incidents) == len(actions) == len(dashboard["dispatches"]) == 2000
    assert incidents[-1]["state"] == "warning", incidents[-1]
    assert "older-storage_incidents-00000" not in {item["id"] for item in incidents}
    assert actions[0]["id"] == "waiting-storage_actions-00000"
    assert actions[0]["status"] == "offered"
    dispatch = dashboard["dispatches"][-1]
    assert dispatch["incident_id"] == incidents[-1]["id"]
    assert (dispatch["status"], dispatch["queue_status"]) == ("queued", "queued")


pytestmark = pytest.mark.anyio


async def test_supervisor_replay_runs_a_saved_report_as_its_storage_source(tmp_path):
    from nebula.v3.authentication import runtime_principal
    from nebula.v3.storage_sender import storage_source_actor

    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = created["source"]
    (
        await client.patch(
            f"/api/v1/storage/sources/{source['id']}",
            headers=AUTH,
            json={"expected_revision": source["revision"], "enabled": True},
        )
    )
    entity = await store.get_by_kind("storage_sources", source["id"])
    actor = storage_source_actor(entity)
    # An execution worker replays the saved report with the operator bearer
    # and the durable storage-source principal; the sender token is never saved.
    service = client.app.state.storage_integrations
    service._dispatch_wake.clear()
    with runtime_principal(actor):
        accepted = await client.post(
            "/api/v1/storage/events", headers=AUTH, json=event()
        )
        assert accepted.status_code == 202, accepted.text
        assert accepted.json()["accepted"] is True
        # That principal cannot reach an operator route.
        assert (await client.get("/api/v1/storage", headers=AUTH)).status_code == 403
    # The replayed report only records; the dispatch loop, woken, runs the
    # source callbacks and the chat dispatch outside the project's work lane.
    dashboard = (await client.get("/api/v1/storage", headers=AUTH)).json()
    assert dashboard["dispatches"][0]["status"] == "pending", dashboard["dispatches"]
    assert service._dispatch_wake.is_set()
    await service.dispatch_pending()
    dashboard = (await client.get("/api/v1/storage", headers=AUTH)).json()
    assert dashboard["dispatches"][0]["status"] == "queued", dashboard["dispatches"]
    chat_id = dashboard["incidents"][0]["chat_session_id"]
    assert (await store.get(ChatQueue, "chat-queue-" + chat_id)).items
    rotated = await client.post(
        f"/api/v1/storage/sources/{source['id']}/rotate",
        headers=AUTH,
        json={
            "expected_revision": (
                await store.get_by_kind("storage_sources", source["id"])
            ).revision
        },
    )
    assert rotated.status_code == 200, rotated.text
    with runtime_principal(actor):
        stale = await client.post(
            "/api/v1/storage/events", headers=AUTH, json=event("observation-2")
        )
    assert stale.status_code == 401


async def test_project_worker_leaves_another_projects_dispatch_pending(tmp_path):
    from nebula.v3.execution_scope import execution_context
    from nebula.v3.runtime_coordination import ProjectLease

    client, store = await setup(tmp_path)
    service = client.app.state.storage_integrations
    elsewhere = await store.create(
        StorageDispatch(
            incident_id="incident-elsewhere",
            source_id="source-owned-by-another-project",
            event_id="observation-1",
            prompt="Another project's storage alert",
        )
    )
    # A project worker cannot see another project's source: it is not this
    # worker's dispatch to fail.
    with execution_context(ProjectLease("storage-project", "worker", 1)):
        await service.dispatch_pending()
    assert (await store.get(StorageDispatch, elsewhere.id)).status == "pending"


async def test_a_trickling_source_callback_has_one_overall_deadline(
    tmp_path, monkeypatch
):
    import time

    import httpx

    from nebula.v3 import storage_integrations

    class Trickle(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            # Each byte arrives well inside the per-read timeout.
            for byte in b'{"diagnostics": "slow"}':
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(0.2)

        def log_message(self, *_):
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Trickle)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("NEBULA_TEST_STORAGE_CALLBACK_TOKEN", "callback-token")
        monkeypatch.setattr(storage_integrations, "CALLBACK_DEADLINE_SECONDS", 0.6)
        client, store = await setup(tmp_path)
        created = await enroll(client)
        source = await store.get_by_kind("storage_sources", created["source"]["id"])
        source = await store.update(
            type(source),
            source.id,
            {
                "callback_url": f"http://127.0.0.1:{server.server_port}",
                "callback_credential_ref": "env:NEBULA_TEST_STORAGE_CALLBACK_TOKEN",
            },
            expected_revision=source.revision,
        )
        service = client.app.state.storage_integrations
        started = time.monotonic()
        with pytest.raises(httpx.ReadTimeout, match="overall deadline"):
            await service._callback(source, "/v1/diagnose", {"incident_id": "i"})
        assert time.monotonic() - started < 3
    finally:
        server.shutdown()
        server.server_close()


async def test_a_volume_draining_at_one_severity_wakes_butler_each_time_it_halves(
    tmp_path,
):
    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = created["source"]
    (
        await client.patch(
            f"/api/v1/storage/sources/{source['id']}",
            headers=AUTH,
            json={"expected_revision": source["revision"], "enabled": True},
        )
    )
    sender = {"Authorization": "Bearer " + created["token"]}
    start = utc_now()

    async def report(index, state, free):
        reading = event(
            f"drain-{index}",
            state=state,
            observed_at=start + timedelta(minutes=index),
            free=free,
        )
        response = await client.post(
            "/api/v1/storage/events", headers=sender, json=reading
        )
        assert response.status_code == 202, response.text
        [incident] = await store.list_entities(StorageIncident)
        return await store.count(StorageDispatch), incident.wake_free_bytes

    assert await report(0, "warning", 40) == (1, 40)  # opened
    assert await report(1, "critical", 30) == (2, 30)  # worse severity
    assert await report(2, "critical", 20) == (2, 30)  # lost a third: quiet
    assert await report(3, "critical", 15) == (3, 15)  # lost half: wake again
    assert await report(4, "critical", 40) == (3, 40)  # cleaned: mark rises
    assert await report(5, "critical", 21) == (3, 40)
    assert await report(6, "critical", 20) == (4, 20)  # refilled: wake again
    assert await report(7, "critical", 0) == (5, 0)
    assert await report(8, "critical", 0) == (5, 0)  # empty stays one wake

    # An incident opened before the mark existed takes its first reading as
    # the mark instead of waking Butler.
    [incident] = await store.list_entities(StorageIncident)
    (await store.update(StorageIncident, incident.id, {"wake_free_bytes": None}))
    assert await report(9, "critical", 10) == (5, 10)
    assert await report(10, "critical", 5) == (6, 5)


async def test_storage_incidents_reach_butler_as_immediate_signals(tmp_path):
    from nebula.v3.butler_oversight import (
        STORAGE_INCIDENT_EVENT,
        project_stream_id,
    )
    from nebula.v3.butler_precedent import _QUERIES
    from nebula.v3.butler_recovery import IMMEDIATE_EVENTS
    from nebula.v3.domain import ButlerIncident

    assert STORAGE_INCIDENT_EVENT in IMMEDIATE_EVENTS
    assert STORAGE_INCIDENT_EVENT in _QUERIES
    client, store = await setup(tmp_path)
    created = await enroll(client)
    source = created["source"]
    (
        await client.patch(
            f"/api/v1/storage/sources/{source['id']}",
            headers=AUTH,
            json={"expected_revision": source["revision"], "enabled": True},
        )
    )
    sender = {"Authorization": "Bearer " + created["token"]}

    async def butler_events():
        return [
            (item.event_type, item.payload)
            for item in await store.replay_operation_events(
                project_stream_id("storage-project"), after_sequence=0, limit=100
            )
        ]

    from nebula.v3.butler_authority import policy_id
    from nebula.v3.butler_oversight import project_state_id
    from nebula.v3.butler_recovery import ButlerRecoveryService
    from nebula.v3.domain import (
        ButlerAuthorityPolicy,
        ButlerProjectState,
        ButlerRecoveryCase,
    )

    (
        await store.create(
            ButlerAuthorityPolicy(
                id=policy_id("storage-project"),
                engagement_id="storage-project",
                authority="act",
            )
        )
    )
    start = utc_now()
    opened = event("open-1", observed_at=start, free=20)
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=opened)
    ).status_code == 202
    state = await store.get(ButlerProjectState, project_state_id("storage-project"))
    (
        await store.update(
            ButlerProjectState,
            state.id,
            {
                "lease_owner": "worker",
                "lease_expires_at": utc_now() + timedelta(minutes=2),
            },
            expected_revision=state.revision,
        )
    )
    (await ButlerRecoveryService(store).capture_events("storage-project", "worker"))
    [case] = await store.find_entities(
        ButlerRecoveryCase, {}, engagement_id="storage-project"
    )
    assert case.signal == STORAGE_INCIDENT_EVENT and case.trigger == "immediate"
    assert case.summary == "Storage source NAS reports a volume warning."
    [incident] = await store.list_entities(ButlerIncident)
    assert incident.engagement_id == "storage-project"
    assert incident.status == "open" and incident.source == "storage_source"
    assert incident.summary == "Storage source NAS reports a volume warning."
    events = await butler_events()
    assert [kind for kind, _ in events] == ["incident.opened", STORAGE_INCIDENT_EVENT]
    signal = events[1][1]
    assert signal["metrics"]["volume"] == "Data"
    assert signal["metrics"]["path"] == "/data"
    assert signal["metrics"]["free_ratio"] == 0.2
    assert signal["metrics"]["worsened"] is False
    assert signal["verification_state"] == "vendor_reported"
    assert signal["evidence_refs"] == [
        {"kind": "incident", "id": incident.id, "project_id": "storage-project"}
    ]

    # The same state again is not a new signal; a worse state is.
    same = event("open-2", observed_at=start + timedelta(seconds=1), free=19)
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=same)
    ).status_code == 202
    assert len(await butler_events()) == 2
    worse = event(
        "worse", state="critical", observed_at=start + timedelta(seconds=2), free=3
    )
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=worse)
    ).status_code == 202
    events = await butler_events()
    assert [kind for kind, _ in events[2:]] == [
        "incident.updated",
        STORAGE_INCIDENT_EVENT,
    ]
    assert events[3][1]["metrics"]["worsened"] is True
    assert events[3][1]["metrics"]["state"] == "critical"
    assert (await store.count(ButlerIncident)) == 1

    healthy = event(
        "healthy", state="healthy", observed_at=start + timedelta(seconds=3), free=80
    )
    assert (
        await client.post("/api/v1/storage/events", headers=sender, json=healthy)
    ).status_code == 202
    assert (await store.get(ButlerIncident, incident.id)).status == "resolved"
    assert (await butler_events())[-1][0] == "incident.resolved"


@pytest.mark.parametrize("backend", ["provider", "harness"])
async def test_open_incident_keeps_its_chats_runtime_after_the_source_changes(
    tmp_path, backend
):
    client, store = await setup(tmp_path)
    model = ProviderProfile if backend == "provider" else HarnessProfile
    for name in ("first", "second"):
        fields = (
            {"provider_type": "openai_compatible", "model_allowlist": [name]}
            if backend == "provider"
            else {
                "kind": HarnessKind.CODEX_APP_SERVER,
                "executable": "/bin/true",
                "default_model": name,
                "privacy": {"local_only": True, "permits_sensitive_data": True},
            }
        )
        await store.create(model(id=name, name=name, **fields))
    created = await client.post(
        "/api/v1/storage/sources",
        headers=AUTH,
        json={
            "name": "NAS",
            "engagement_id": "storage-project",
            "backend": backend,
            "profile_id": "first",
            "model": "first",
        },
    )
    assert created.status_code == 201, created.text
    source_id = created.json()["source"]["id"]
    sender = {"Authorization": "Bearer " + created.json()["token"]}

    async def patch_source(**changes):
        source = await store.get_by_kind("storage_sources", source_id)
        changed = await client.patch(
            f"/api/v1/storage/sources/{source_id}",
            headers=AUTH,
            json={"expected_revision": source.revision, **changes},
        )
        assert changed.status_code == 200, changed.text

    async def report(event_id, seconds, **fields):
        sent = await client.post(
            "/api/v1/storage/events",
            headers=sender,
            json=event(
                event_id, observed_at=start + timedelta(seconds=seconds), **fields
            ),
        )
        assert sent.status_code == 202, sent.text
        dispatches = (await client.get("/api/v1/storage", headers=AUTH)).json()[
            "dispatches"
        ]
        return next((item for item in dispatches if item["event_id"] == event_id), None)

    async def set_first_profile(enabled):
        profile = await store.get(model, "first")
        await store.update(
            model, "first", {"enabled": enabled}, expected_revision=profile.revision
        )

    start = utc_now()
    await patch_source(enabled=True)
    assert (await report("opened", 0))["status"] == "queued"
    await patch_source(profile_id="second", model="second")
    worse = await report("worse", 1, state="critical", free=9)
    assert (worse["status"], worse["error"]) == ("queued", None)

    # The same holds for an alert that failed and is retried.
    await set_first_profile(False)
    failed = await report("worst", 2, state="unavailable", free=4)
    assert failed["status"] == "failed"
    await set_first_profile(True)
    retried = await client.post(
        f"/api/v1/storage/dispatches/{failed['id']}/retry", headers=AUTH
    )
    assert retried.json()["status"] == "queued", retried.text
    [chat] = await store.list_entities(ChatSession)
    queue = await store.get(ChatQueue, "chat-queue-" + chat.id)
    key = "provider_id" if backend == "provider" else "harness_profile_id"
    assert [
        (item["request"][key], item["request"]["model"]) for item in queue.items
    ] == [("first", "first")] * 3

    # The next incident opens on the source's new runtime.
    await report("healthy", 3, state="healthy", free=90)
    assert (await report("reopened", 4))["status"] == "queued"
    chats = await store.list_entities(ChatSession)
    assert [item.model for item in chats] == ["first", "second"]


async def test_moved_source_resolves_butlers_incident_in_the_old_project(tmp_path):
    from nebula.v3.domain import ButlerIncident

    client, store = await setup(tmp_path)
    await store.create(Engagement(id="new-project", name="New project"))
    created = await enroll(client)
    source_id = created["source"]["id"]
    sender = {"Authorization": "Bearer " + created["token"]}
    start = utc_now()

    async def patch_source(**changes):
        source = await store.get_by_kind("storage_sources", source_id)
        changed = await client.patch(
            f"/api/v1/storage/sources/{source_id}",
            headers=AUTH,
            json={"expected_revision": source.revision, **changes},
        )
        assert changed.status_code == 200, changed.text

    async def report(event_id, seconds, **fields):
        sent = await client.post(
            "/api/v1/storage/events",
            headers=sender,
            json=event(
                event_id, observed_at=start + timedelta(seconds=seconds), **fields
            ),
        )
        assert sent.status_code == 202, sent.text

    async def incidents():
        return {
            item.engagement_id: item.status
            for item in await store.list_entities(ButlerIncident)
        }

    await patch_source(enabled=True)
    await report("opened", 0)
    await patch_source(engagement_id="new-project")
    await report("worse", 1, state="critical", free=5)
    assert await incidents() == {"storage-project": "open", "new-project": "open"}
    await report("healthy", 2, state="healthy", free=90)
    assert await incidents() == {
        "storage-project": "resolved",
        "new-project": "resolved",
    }
