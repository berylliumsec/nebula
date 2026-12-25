"""A paired device's open viewers end with its session."""

import asyncio
from datetime import timedelta
import hashlib

import httpx
import pytest
from starlette.websockets import WebSocket, WebSocketDisconnect

from nebula.v3.api import create_app
from nebula.v3.domain import (
    AgentRun,
    Engagement,
    PairedDeviceSession,
    utc_now,
)
from nebula.v3.runtime_http import RuntimeHttpProxy
from nebula.v3.storage import NebulaStore
from nebula.v3.supervisor import RuntimeSupervisor
from tests.v3.async_test_support import (
    AsyncTestClient,
    close_database_handles as close_database_handles,
)
from tests.v3.test_api_worker import _AUTH, _TOKEN, boundary as boundary
from tests.v3.test_runtime_coordination import location as location
from tests.v3.test_runtime_processes import _TOKEN as _HOST_TOKEN, managed as managed

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _device(name):
    now = utc_now()
    return PairedDeviceSession(
        id=name,
        name=name,
        token_sha256=hashlib.sha256(name.encode()).hexdigest(),
        csrf_sha256=hashlib.sha256(b"csrf").hexdigest(),
        last_used_at=now,
        idle_expires_at=now + timedelta(days=1),
        absolute_expires_at=now + timedelta(days=2),
    )


def _cookie(name, origin):
    return {"Cookie": f"nebula_device={name}", "Origin": origin}


async def _ended(websocket):
    async with asyncio.timeout(5):
        with pytest.raises(WebSocketDisconnect) as closed:
            await websocket.receive_json()
    return closed.value.code


@pytest.mark.parametrize("revoked_elsewhere", [False, True])
async def test_revoked_device_loses_its_open_event_socket(
    tmp_path, monkeypatch, revoked_elsewhere
):
    if revoked_elsewhere:
        monkeypatch.setattr(
            "nebula.v3.device_session_guard.CHECK_SECONDS", 0.05, raising=False
        )
    store = NebulaStore(tmp_path / "events.db")
    client = AsyncTestClient(
        create_app(store, auth_token=_TOKEN),
        base_url="https://127.0.0.1",
        client=("127.0.0.1", 50000),
    )
    project = await store.create(Engagement(name="Synthetic"))
    run = await store.create(AgentRun(engagement_id=project.id, objective="o"))
    phone = await store.create(_device("phone"))
    await store.create(_device("tablet"))
    url = f"/api/v1/runs/{run.id}/events/ws"

    def connect(**headers):
        return client.websocket_connect(
            url, subprotocols=["nebula.events.v1"], headers=headers
        )

    origin = "http://127.0.0.1"
    async with (
        connect(**_cookie("phone", origin)) as revoked,
        connect(**_cookie("tablet", origin)) as other,
        # The operator's own connection may carry the same cookie.
        connect(**_cookie("phone", origin), Authorization=_AUTH["Authorization"]) as op,
    ):
        for viewer in (revoked, other, op):
            assert (await viewer.receive_json())["kind"] == "replay_complete"
        if revoked_elsewhere:
            await store.update(PairedDeviceSession, phone.id, {"revoked_at": utc_now()})
        else:
            response = await client.delete("/api/v1/auth/devices/phone", headers=_AUTH)
            assert response.status_code == 204
        assert await _ended(revoked) == 4401
        await store.append_event(run.id, "task.progress", {"number": 1})
        async with asyncio.timeout(5):
            for viewer in (other, op):
                assert (await viewer.receive_json())["event"]["sequence"] == 1
    await store.database.dispose()


async def test_api_worker_ends_a_revoked_devices_terminal_and_stream(
    boundary,  # noqa: F811
    monkeypatch,
):
    delivered, terminals = [], []

    async def viewer(_self, scope, receive, send):
        if scope["type"] == "http":
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b"data: 1\n\n",
                    "more_body": True,
                }
            )
            while (await receive())["type"] != "http.disconnect":
                pass
            return
        terminal = WebSocket(scope, receive, send)
        await terminal.accept()
        try:
            while True:
                delivered.append(await terminal.receive_text())
                await terminal.send_json({"echo": delivered[-1]})
        except WebSocketDisconnect as closed:
            terminals.append(closed.code)

    monkeypatch.setattr(RuntimeHttpProxy, "__call__", viewer)
    app, client = boundary.api()
    await boundary.host.create(_device("phone"))
    sockets = AsyncTestClient(app, base_url="https://synthetic.test")
    headers = _cookie("phone", "https://synthetic.test")
    async with sockets.websocket_connect("/api/v1/terminal", headers=headers) as shell:
        await shell.send_text("before")
        assert await shell.receive_json() == {"echo": "before"}
        stream = asyncio.create_task(client.get("/api/v1/stream", headers=headers))
        await asyncio.sleep(0.1)
        assert not stream.done()

        revoked = await client.delete("/api/v1/auth/devices/phone", headers=_AUTH)
        assert revoked.status_code == 204, revoked.text
        await shell.send_text("after")
        assert await _ended(shell) == 4401
        async with asyncio.timeout(5):
            assert (await stream).text == "data: 1\n\n"
    # The terminal saw its viewer leave, not a command to stop.
    assert (delivered, terminals) == (["before"], [4401])


async def test_supervisor_ends_the_viewers_it_relays(
    managed,  # noqa: F811
    monkeypatch,
):
    # The listener answers the revocation, so the worker behind the relay
    # learns of it only from its next check.
    monkeypatch.setattr("nebula.v3.device_session_guard.CHECK_SECONDS", 60)
    opened = asyncio.Event()

    async def viewer(_self, scope, receive, send):
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {"type": "http.response.body", "body": b"data: 1\n\n", "more_body": True}
        )
        opened.set()
        while (await receive())["type"] != "http.disconnect":
            pass

    monkeypatch.setattr(RuntimeHttpProxy, "__call__", viewer)
    root = RuntimeSupervisor(managed.host, operator_token=_HOST_TOKEN)
    await root.start()
    try:
        await root.store.create(_device("phone"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=root.app), base_url="https://fixture"
        ) as client:
            stream = asyncio.create_task(
                client.get(
                    "/api/v1/stream", headers=_cookie("phone", "https://fixture")
                )
            )
            async with asyncio.timeout(5):
                await opened.wait()
            revoked = await client.delete(
                "/api/v1/auth/devices/phone",
                headers={"Authorization": f"Bearer {_HOST_TOKEN}"},
            )
            assert revoked.status_code == 204, revoked.text
            async with asyncio.timeout(5):
                assert (await stream).text == "data: 1\n\n"
    finally:
        await root.close()
