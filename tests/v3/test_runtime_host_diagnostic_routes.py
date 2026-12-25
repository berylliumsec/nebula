"""The diagnostic, utility and MCP import routes the host serves for every project."""

import asyncio
from io import BytesIO
import json
import zipfile

import pytest
from sqlalchemy import func, select

from nebula.v3.database import RuntimeCommandRow, RuntimeDeliveryRow
from nebula.v3.diagnostic_sensitive import SensitiveDiagnosticStore
from nebula.v3.diagnostics import DiagnosticManager
from nebula.v3.domain import (
    Engagement,
    HarnessKind,
    HarnessProfile,
    HarnessSession,
    HarnessTurn,
    McpServerProfile,
)
from tests.v3.test_diagnostic_sensitive import FakeVault
from tests.v3.test_runtime_coordination import location as location
from tests.v3.test_runtime_host_settings import settings as settings
from tests.v3.test_runtime_processes import managed as managed

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def diagnostics(settings, tmp_path):
    """The host's manager and one project worker's, in their real folders."""

    vault = FakeVault()
    root = tmp_path / "diagnostic-data"

    def manager(folder, **options):
        return DiagnosticManager(
            folder,
            watch_settings=False,
            sensitive_detail_store=SensitiveDiagnosticStore(
                folder / "diagnostic-details",
                enabled=True,
                keyring_backend=vault,
                trust_injected_backend=True,
            ),
            **options,
        )

    host = manager(root)
    folder = root / "runtime" / "workers" / "exec-1"
    worker = manager(folder, log_dir=folder / "logs")
    settings.host.observations.diagnostics = host
    yield host, worker
    worker.close()
    host.close()


async def saved_commands(settings) -> int:
    async with settings.store.database.session() as session:
        return await session.scalar(select(func.count()).select_from(RuntimeCommandRow))


async def test_host_serves_a_worker_incident_its_detail_and_the_export(
    settings, diagnostics
):
    _host, worker = diagnostics
    error_id = worker.record(
        "error",
        "chat",
        "chat.turn_failed",
        "A chat turn failed.",
        sensitive_detail="protected worker detail",
    )
    assert worker.flush()
    base = f"/api/v1/diagnostics/incidents/{error_id}"

    opened = await settings.client.get(base)
    assert opened.status_code == 200, opened.text
    assert opened.json()["primary"]["worker"] == "exec-1"
    resolved = await settings.client.post(
        "/api/v1/diagnostics/incidents/resolve", json={"records": []}
    )
    assert [item["error_id"] for item in resolved.json()] == [error_id]

    detail = base + "/sensitive-detail"
    unconfirmed = await settings.client.post(detail, json={"action": "reveal"})
    assert unconfirmed.status_code == 409
    before = await saved_commands(settings)
    revealed = await settings.client.post(
        detail, json={"confirmed": True, "action": "reveal"}
    )
    assert revealed.json()["detail"] == "protected worker detail"
    assert "no-store" in revealed.headers["cache-control"]
    # The revealed detail is never kept as a saved command reply.
    assert await saved_commands(settings) == before

    exported = await settings.client.post("/api/v1/diagnostics/export")
    assert exported.status_code == 200, exported.text
    with zipfile.ZipFile(BytesIO(exported.content)) as bundle:
        assert "logs/workers/exec-1/errors.log" in bundle.namelist()
        assert not any(
            b"protected worker detail" in bundle.read(name)
            for name in bundle.namelist()
        )
    exports = settings.host.observations.diagnostics.data_dir / "diagnostics-exports"
    assert list(exports.iterdir()) == []

    settings.client.headers["Authorization"] = "Bearer wrong"
    for method, path in (
        ("GET", base),
        ("POST", detail),
        ("POST", "/api/v1/diagnostics/export"),
        ("POST", "/api/v1/mcp-servers/import"),
        ("POST", "/api/v1/browser-utilities/decode"),
    ):
        refused = await settings.client.request(method, path, json={"confirmed": True})
        assert refused.status_code == 401, path


async def test_host_retry_asks_the_turns_project_and_reports_its_answer(
    settings, diagnostics
):
    host, worker = diagnostics
    store = settings.store
    project = await store.create(Engagement(name="Retry"))
    profile = await store.create(
        HarnessProfile(
            name="Inert",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/synthetic/codex",
        )
    )
    session = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id=profile.id,
            model="inert",
        )
    )
    turn = await store.create(
        HarnessTurn(
            engagement_id=project.id,
            harness_session_id=session.id,
            origin="analysis",
            prompt="retry me",
            status="failed",
        )
    )
    error_id = worker.record(
        "error",
        "harnesses",
        "harnesses.turn_failed",
        "A harness turn failed.",
        retryable=True,
        metadata={"entity_type": "harness_turn", "entity_id": turn.id},
    )
    assert worker.flush()
    incident = host.incident(str(error_id))
    action = next(item for item in incident["actions"] if item["kind"] == "retry")
    path = f"diagnostics/incidents/{error_id}/actions/{action['id']}"

    refused = await settings.mutate(path, body={"confirmed": False}, key="unconfirmed")
    assert refused.status_code == 409 and "confirmation" in refused.text

    request = asyncio.create_task(
        settings.mutate(path, body={"confirmed": True}, key="retry")
    )
    # The project's queue holds the retry; answer it as its worker would.
    coordination = settings.root.coordinator.coordination
    async with asyncio.timeout(10):
        while True:
            async with store.database.session() as reading:
                command = await reading.scalar(
                    select(RuntimeCommandRow).where(
                        RuntimeCommandRow.project_id == project.id
                    )
                )
            if command is not None:
                break
            await asyncio.sleep(0.05)
    delivery = settings.host.effect.delivery
    intent = await delivery.peek_intent(command.payload, command.actor_id)
    assert intent.path == f"/api/v1/harness-turns/{turn.id}/retry"
    async with coordination._write() as writing:
        row = await writing.get(RuntimeCommandRow, command.id, with_for_update=True)
        for sequence, kind, content in (
            (1, "head", json.dumps({"status": 200, "headers": []}).encode()),
            (2, "body", json.dumps({"id": "turn-2", "run_id": None}).encode()),
        ):
            writing.add(
                RuntimeDeliveryRow(
                    id=f"{command.id}-{sequence}",
                    project_id=project.id,
                    command_id=command.id,
                    sequence=sequence,
                    kind=kind,
                    content_reference=delivery.vault.put(
                        content, purpose=delivery._frame_purpose(command.id, sequence)
                    ),
                )
            )
        row.state = "succeeded"
    answer = await asyncio.wait_for(request, 20)
    assert answer.status_code == 200, answer.text
    result = answer.json()["result"]
    assert result["status"] == "started"
    assert result["replacement_turn_id"] == "turn-2"


async def test_host_serves_utilities_and_mcp_import_without_a_project(settings):
    decoded = await settings.client.post(
        "/api/v1/browser-utilities/decode",
        # Larger than the Settings body bound, as the kernel allowed.
        json={"operation": "base64_encode", "value": "a" * 300_000},
    )
    assert decoded.status_code == 200, decoded.text
    assert decoded.json()["bytes"] == 400_000
    invalid = await settings.client.post(
        "/api/v1/browser-utilities/decode",
        json={"operation": "hex_decode", "value": "zz"},
    )
    assert invalid.status_code == 422
    compared = await settings.client.post(
        "/api/v1/browser-utilities/compare", json={"left": "a", "right": "b"}
    )
    assert compared.json()["equal"] is False

    imported = await settings.mutate(
        "mcp-servers/import",
        body={
            "config": {"mcpServers": {"docs": {"url": "https://mcp.example.test/mcp"}}},
            "dry_run": False,
        },
        key="import",
    )
    assert imported.status_code == 200, imported.text
    assert [
        item.name for item in await settings.store.list_entities(McpServerProfile)
    ] == ["docs"]
