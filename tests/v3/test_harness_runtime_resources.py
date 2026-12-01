"""Harness turns hold durable runtime resources that name their live owner."""

import asyncio
from contextlib import asynccontextmanager
import sys

import pytest
from sqlalchemy.exc import OperationalError

from nebula.v3.credentials import CredentialStore
from nebula.v3.database import RuntimeResourceRow
from nebula.v3.domain import HarnessKind, HarnessProfile, HarnessTurn
from nebula.v3.execution_scope import execution_context
from nebula.v3.harness_runtime_resources import (
    HARNESS_TURN,
    begin_resource,
    bind_harness_resources,
    resource_id,
)
from nebula.v3.harnesses import HarnessRuntimeService
from nebula.v3.process_identity import process_birth
from nebula.v3.recovery_markers import HARNESS_RUNTIME_STOP
from tests.v3.test_deployment_lifecycle import host as host
from tests.v3.test_harnesses import FakeAdapter, FakeConnection
from tests.v3.test_runtime_coordination import location as location
from tests.v3.test_runtime_orphan_recovery import orphan as orphan

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class _Rpc:
    def __init__(self, process):
        self.process = process


class VendorConnection(FakeConnection):
    """A fake vendor turn backed by a real child process, held until released."""

    def __init__(self, request, process, release):
        super().__init__(request)
        self.rpc = _Rpc(process)
        self.release = release

    async def run_turn(self, prompt, *, model, images=None):
        async for event in super().run_turn(prompt, model=model, images=images):
            if event.type == "completed":
                await self.release.wait()
            yield event


class VendorAdapter(FakeAdapter):
    def __init__(self):
        super().__init__()
        self.release = asyncio.Event()
        self.processes = []

    async def open(self, request):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(60)", start_new_session=True
        )
        self.processes.append(process)
        connection = VendorConnection(request, process, self.release)
        self.connections.append(connection)
        return connection


async def _row(coordinator, key):
    async with coordinator.database.session() as sql:
        return await sql.get(RuntimeResourceRow, key)


async def _until(predicate):
    for _ in range(500):
        if await predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition was not reached")


async def test_harness_turn_resource_is_live_while_it_runs_and_closed_on_every_exit(
    orphan, tmp_path
):
    value = orphan
    coordinator, store, lease = value.coordinator, value.store, value.lease
    profile = await store.create(
        HarnessProfile(
            name="Codex fixture",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="test-model",
            privacy={"local_only": True, "permits_sensitive_data": True},
        )
    )
    adapter = VendorAdapter()
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: adapter,
    )
    bind_harness_resources(runtime, coordinator.coordination)
    tasks = []
    try:
        # A turn that ends normally closes its row, which keeps the vendor
        # process it ran on.
        with execution_context(lease):
            chat, _chat_turn, first = await runtime.prepare_chat(
                engagement_id="one",
                profile_id=profile.id,
                model=None,
                prompt="first",
                chat_session_id=None,
                harness_session_id=None,
                mcp_server_ids=None,
            )
            tasks.append(await runtime.start_chat_turn(first.id))
        key = resource_id(lease, HARNESS_TURN, first.id)
        await _until(lambda: _row(coordinator, key))
        row = await _row(coordinator, key)
        assert (row.kind, row.state, row.runtime_id, row.fencing_token) == (
            HARNESS_TURN,
            "active",
            lease.runtime_id,
            lease.fencing_token,
        )
        assert row.checkpoint["harness_turn_id"] == first.id

        async def recorded():
            current = await _row(coordinator, key)
            return "vendor_pid" in current.checkpoint

        await _until(recorded)
        process = adapter.processes[0]
        assert (await _row(coordinator, key)).checkpoint["vendor_pid"] == process.pid
        assert (await _row(coordinator, key)).checkpoint[
            "vendor_process_birth"
        ] == process_birth(process.pid)
        adapter.release.set()
        await asyncio.wait_for(tasks[0], 10)
        closed = await _row(coordinator, key)
        assert closed.state == "closed"
        assert closed.checkpoint["vendor_pid"] == process.pid

        # A turn whose owner dies while it runs: expired-owner recovery
        # closes the row and keeps the vendor process on it.
        adapter.release.clear()
        with execution_context(lease):
            _chat, _turn, second = await runtime.prepare_chat(
                engagement_id="one",
                profile_id=profile.id,
                model=None,
                prompt="second",
                chat_session_id=chat.id,
                harness_session_id=None,
                mcp_server_ids=None,
            )
            tasks.append(await runtime.start_chat_turn(second.id))
        key = resource_id(lease, HARNESS_TURN, second.id)

        async def running():
            current = await _row(coordinator, key)
            return current is not None and "vendor_pid" in current.checkpoint

        await _until(running)
        await value.expire()
        result = await value.reconcile()
        assert key in result["closed_resource_ids"]
        left = await _row(coordinator, key)
        assert left.state == "closed"
        assert left.checkpoint["vendor_pid"] == adapter.processes[-1].pid
        # The turn itself is left for the next owner's startup to settle.
        assert HARNESS_RUNTIME_STOP in (
            await store.get(HarnessTurn, second.id)
        ).metadata
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for process in adapter.processes:
            if process.returncode is None:
                process.kill()
                await process.wait()
        await runtime.shutdown()


class _FlakyCoordination:
    """The worker's coordination store, losing its connection on demand."""

    def __init__(self, real):
        self.real = real
        self.failures = 0

    def fenced(self, lease):
        if self.failures:
            self.failures -= 1
            return self._lost()
        return self.real.fenced(lease)

    @asynccontextmanager
    async def _lost(self):
        raise OperationalError("COMMIT", {}, ConnectionResetError("reset"))
        yield  # pragma: no cover

    async def _clock_ms(self, session):
        return await self.real._clock_ms(session)


async def test_a_close_that_loses_its_connection_is_retried_until_closed(orphan):
    value = orphan
    coordination = _FlakyCoordination(value.coordinator.coordination)
    service = object.__new__(HarnessRuntimeService)
    bind_harness_resources(service, coordination, outage_remaining=lambda: 30.0)
    with execution_context(value.lease):
        resource = await begin_resource(
            service, HARNESS_TURN, "turn-flaky", "one", {"harness_turn_id": "x"}
        )
    key = resource_id(value.lease, HARNESS_TURN, "turn-flaky")
    assert (await _row(value.coordinator, key)).state == "active"
    coordination.failures = 2
    with execution_context(value.lease):
        await resource.close()
    assert coordination.failures == 0
    assert (await _row(value.coordinator, key)).state == "closed"
