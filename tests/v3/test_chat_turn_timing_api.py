"""A finished answer's time breakdown, and the recent-turns summary."""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.domain import ChatRole
from nebula.v3.providers import ToolCall
from tests.v3.test_chat_api import _auth
from tests.v3.test_chat_tool_loop import RecordingBroker, _prepared, _response


async def test_answer_timing_route_and_recent_turn_summary(tmp_path):
    first = _response(
        calls=[ToolCall(id="call-1", name="safe_read", arguments={"value": "a"})]
    )
    answer = _response(text="The safe tool returned a.")
    store, service, prepared, _ = await _prepared(
        tmp_path, [first, answer], RecordingBroker()
    )
    [_ async for _ in service.stream(prepared)]
    question, reply = await service.session_messages("session")
    assert reply.role == ChatRole.ASSISTANT
    client = TestClient(create_app(store, auth_token="test-token"))
    route = f"/api/v1/chat/sessions/session/messages/{reply.id}/timing"

    assert (await client.get(route)).status_code == 401
    response = await client.get(route, headers=_auth())
    assert response.status_code == 200
    timing = response.json()
    assert timing["schema_version"] == "nebula.turn-timing/v1"
    assert timing["turn_id"] == "turn"
    assert timing["backend"] == "provider"
    assert timing["complete"] is True
    assert timing["model_calls"] == 2
    assert sum(timing["parts"].values()) == timing["total_ms"]

    # A question has no turn of its own, and a message must be in the session.
    missing = await client.get(
        f"/api/v1/chat/sessions/session/messages/{question.id}/timing",
        headers=_auth(),
    )
    assert missing.status_code == 404
    elsewhere = await client.get(
        f"/api/v1/chat/sessions/other/messages/{reply.id}/timing", headers=_auth()
    )
    assert elsewhere.status_code == 404

    summary = await client.get(
        "/api/v1/diagnostics/performance/turns?limit=10", headers=_auth()
    )
    assert summary.status_code == 200
    assert summary.headers["cache-control"] == "private, no-store"
    body = summary.json()
    assert body["turns"] == 1
    assert body["provider_turns"] == 1
    assert body["rows"]["total"]["max_ms"] == timing["total_ms"]
    assert set(body["rows"]) == {
        "total",
        "first_token",
        "queued",
        "model",
        "tools",
        "approval",
        "nebula",
    }
