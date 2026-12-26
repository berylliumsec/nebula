from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import base64
import errno
import fcntl
import hashlib
import os
import pty
import select
import shutil
import subprocess
import termios
import time
import zipfile
from collections import deque
from datetime import datetime, timezone
from functools import wraps
from uuid import NAMESPACE_URL, uuid5

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient
from pydantic import ValidationError

from nebula.v3 import terminal_history
from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.butler_capabilities import ButlerCapabilities
from nebula.v3.butler_terminal import ButlerTerminal
from nebula.v3.credentials import CredentialCreateRequest, CredentialStore
from nebula.v3.container_terminal import (
    ContainerTerminalError,
    ContainerTerminalExit,
    ContainerTerminalOutput,
    ContainerTerminalPreflightRequest,
    ContainerTerminalService,
    ContainerTerminalStartRequest,
    TERMINAL_AUDIT_PREVIEW_NONCE,
    TERMINAL_PS0,
    TERMINAL_PROMPT_COMMAND,
    terminal_prompt_command,
    terminal_ps0,
)
from nebula.v3.domain import (
    AutomationProjectPolicy,
    Engagement,
    RunnerIsolation,
    RunnerProfile,
    RunnerRuntime,
    VpnProfile,
)
from nebula.v3.execution_scope import execution_context
from nebula.v3.exporter import export_engagement
from nebula.v3.runtime_coordination import ProjectLease
from nebula.v3.sandbox import (
    PreparedContainerImage,
    SandboxContainerUser,
    SandboxExecutionKind,
    SandboxNetwork,
    SandboxRootFilesystem,
    SandboxUnavailable,
    SandboxWorkspaceAccess,
)
from nebula.v3.storage import NebulaStore
from nebula.v3.terminal_history import (
    Osc633CommandParser,
    TerminalCommandHistory,
    TerminalRecordingPolicy,
)
from nebula.v3.runtime_platform import (
    HumanTerminalRuntimeResolution,
    RuntimePlatformError,
)
from nebula.v3.workspace import WorkspaceService


def async_test(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return run


class RecordingTerminalProcess:
    container_name = "nebula-terminal-recording"

    def __init__(self, chunks: list[bytes] | None = None) -> None:
        self.closed = 0
        self.writes: list[bytes] = []
        self.resizes: list[tuple[int, int]] = []
        self._chunks = list(chunks or [b"container-only\r\n", b""])

    async def read(self, maximum_bytes: int = 32_768) -> bytes:
        assert maximum_bytes <= 32_768
        await asyncio.sleep(0)
        return self._chunks.pop(0)

    async def write(self, data: bytes) -> None:
        self.writes.append(data)

    def resize(self, columns: int, rows: int) -> None:
        self.resizes.append((columns, rows))

    async def wait(self) -> int:
        await asyncio.sleep(0.02)
        return 7

    async def close(self) -> None:
        self.closed += 1


class RecordingTerminalRunner:
    def __init__(self, *, chunks: list[bytes] | None = None) -> None:
        self.requests: list[tuple[object, str, int, int]] = []
        self.processes: list[RecordingTerminalProcess] = []
        self.vpn_configs: list[str | None] = []
        self.chunks = chunks

    async def open_terminal(
        self,
        request,
        *,
        container_name: str,
        columns: int,
        rows: int,
        vpn_config: str | None = None,
    ) -> RecordingTerminalProcess:
        self.requests.append((request, container_name, columns, rows))
        self.vpn_configs.append(vpn_config)
        process = RecordingTerminalProcess(self.chunks)
        process.container_name = container_name
        self.processes.append(process)
        return process


class ControllableTerminalProcess:
    container_name = "nebula-terminal-controllable"

    def __init__(self) -> None:
        self.closed = 0
        self.writes: list[bytes] = []
        self.resizes: list[tuple[int, int]] = []
        self._chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._exited = asyncio.Event()
        self._exit_code = 0
        self._loop = asyncio.get_running_loop()

    async def read(self, maximum_bytes: int = 32_768) -> bytes:
        assert maximum_bytes <= 32_768
        value = await self._chunks.get()
        return b"" if value is None else value

    async def write(self, data: bytes) -> None:
        self.writes.append(data)

    def resize(self, columns: int, rows: int) -> None:
        if columns < 1 or rows < 1:
            raise ValueError("terminal dimensions must be positive")
        self.resizes.append((columns, rows))

    async def wait(self) -> int:
        await self._exited.wait()
        return self._exit_code

    async def read_public_ip_status(self) -> str:
        return "203.0.113.42\n1788518400\n"

    async def emit(self, data: bytes) -> None:
        await self._chunks.put(data)

    async def emit_from_thread(self, data: bytes) -> None:
        await asyncio.to_thread(
            lambda: asyncio.run_coroutine_threadsafe(
                self.emit(data), self._loop
            ).result(timeout=1)
        )

    async def exit(self, exit_code: int) -> None:
        self._exit_code = exit_code
        await self._chunks.put(None)
        self._exited.set()

    async def close(self) -> None:
        self.closed += 1
        if not self._exited.is_set():
            self._exit_code = -15
            await self._chunks.put(None)
            self._exited.set()


class ControllableTerminalRunner:
    def __init__(self) -> None:
        self.requests: list[tuple[object, str, int, int]] = []
        self.processes: list[ControllableTerminalProcess] = []
        self.vpn_configs: list[str | None] = []

    async def open_terminal(
        self,
        request,
        *,
        container_name: str,
        columns: int,
        rows: int,
        vpn_config: str | None = None,
    ) -> ControllableTerminalProcess:
        self.requests.append((request, container_name, columns, rows))
        self.vpn_configs.append(vpn_config)
        process = ControllableTerminalProcess()
        process.container_name = container_name
        self.processes.append(process)
        return process


class RecordingExecutionLocks:
    def __init__(self, store: NebulaStore) -> None:
        self.store = store
        self.locks: dict[str, asyncio.Lock] = {}

    def engagement_lock(self, engagement_id: str) -> asyncio.Lock:
        return self.locks.setdefault(engagement_id, asyncio.Lock())


class StubTerminalPlatform:
    execution_enabled = True

    def __init__(
        self, workspace, runner: RecordingTerminalRunner, *, fail_image: bool = False
    ) -> None:
        self.workspace = workspace
        self.workspace.mkdir(parents=True)
        self.runner = runner
        self.fail_image = fail_image
        self.cleanup_calls = 0
        self.profile = RunnerProfile(
            id="runner-1",
            name="Rootless Podman",
            runtime=RunnerRuntime.PODMAN,
            executable="/usr/bin/podman",
            platform="linux/amd64",
            isolation=RunnerIsolation.ROOTLESS,
            enabled=True,
            healthy=True,
        )
        self.image = PreparedContainerImage(
            source_reference="docker.io/kalilinux/kali-rolling:latest",
            base_resolved_reference=(
                "docker.io/kalilinux/kali-rolling@sha256:" + "b" * 64
            ),
            base_digest="sha256:" + "b" * 64,
            resolved_reference="sha256:" + "c" * 64,
            digest="sha256:" + "c" * 64,
            platform="linux/amd64",
            configured_user="",
            installed_packages=("kali-linux-headless", "iputils-ping"),
            refreshed=True,
            detail="pulled and verified the latest official Kali image",
            security_tools=("hashcat", "nmap", "printf"),
            security_tool_packages=("hashcat", "nmap"),
            security_tool_provenance=(
                ("hashcat", ("hashcat",)),
                ("nmap", ("nmap",)),
                ("printf", ("hashcat",)),
            ),
            security_tool_manifest_sha256="d" * 64,
        )

    async def cleanup_operator_terminals(self, owned=None) -> None:
        self.cleanup_calls += 1
        self.cleanup_owned = owned

    def workspace_for(self, engagement_id: str):
        del engagement_id
        return self.workspace

    async def resolve_human_terminal_profile(self, engagement_id: str) -> RunnerProfile:
        del engagement_id
        return self.profile

    async def resolve_human_terminal_runtime(
        self, engagement_id: str
    ) -> HumanTerminalRuntimeResolution:
        del engagement_id
        if self.fail_image:
            raise RuntimePlatformError("registry unavailable and no cached Kali image")
        return HumanTerminalRuntimeResolution(
            profile=self.profile,
            runner=self.runner,  # type: ignore[arg-type]
            workspace=self.workspace,
            image=self.image,
        )


async def fixture(
    tmp_path,
    *,
    fail_image: bool = False,
    chunks: list[bytes] | None = None,
    audit_nonce: str | None = None,
):
    store = NebulaStore(tmp_path / "nebula.db")
    engagement = await store.create(Engagement(name="Container Terminal Lab"))
    runner = RecordingTerminalRunner(chunks=chunks)
    platform = StubTerminalPlatform(
        tmp_path / "workspace", runner, fail_image=fail_image
    )
    service = ContainerTerminalService(
        store=store,
        tool_platform=platform,  # type: ignore[arg-type]
        operator_id=lambda: "operator-1",
        audit_nonce_factory=(lambda: audit_nonce) if audit_nonce else None,
    )
    return store, engagement, None, runner, platform, service


async def continuity_fixture(tmp_path, **service_options):
    store = NebulaStore(tmp_path / "continuity.db")
    engagement = await store.create(Engagement(name="Terminal Continuity Lab"))
    runner = ControllableTerminalRunner()
    platform = StubTerminalPlatform(
        tmp_path / "continuity-workspace",
        runner,  # type: ignore[arg-type]
    )
    service = ContainerTerminalService(
        store=store,
        tool_platform=platform,  # type: ignore[arg-type]
        operator_id=lambda: "operator-1",
        **service_options,
    )
    return store, engagement, runner, platform, service


async def start_controllable_terminal(
    service: ContainerTerminalService,
    engagement: Engagement,
    *,
    idempotency_key: str = "continuity-terminal",
):
    request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    preview = await service.preflight(request)
    assert preview.preview_token is not None
    assert preview.preview_fingerprint is not None
    started = await service.start(
        ContainerTerminalStartRequest(
            **request.model_dump(),
            preview_token=preview.preview_token,
            preview_fingerprint=preview.preview_fingerprint,
            client_idempotency_key=idempotency_key,
        )
    )
    attachment = await service.attach(
        started.session_id,
        started.websocket_ticket,
    )
    return started, attachment


@async_test
async def test_project_supports_multiple_independent_terminals_and_bulk_recovery(
    tmp_path,
):
    _store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)
    first, first_attachment = await start_controllable_terminal(
        service, engagement, idempotency_key="terminal-one"
    )
    second, second_attachment = await start_controllable_terminal(
        service, engagement, idempotency_key="terminal-two"
    )

    assert first.session_id != second.session_id
    assert first.created_at <= second.created_at
    assert len(runner.processes) == 2
    assert (await service.capacity()).active_sessions == 2
    with pytest.raises(ContainerTerminalError) as ambiguous:
        await service.recover(engagement.id)
    assert ambiguous.value.code == "multiple_terminals_active"

    await service.detach(first_attachment)
    await service.detach(second_attachment)
    reconnect_tickets = {
        first_attachment.reconnect_ticket,
        second_attachment.reconnect_ticket,
    }
    recovered = await service.recover_all(engagement.id)
    assert [item.session.session_id for item in recovered.sessions] == [
        first.session_id,
        second.session_id,
    ]
    assert all(item.runtime.image_digest for item in recovered.sessions)
    assert len({item.session.websocket_ticket for item in recovered.sessions}) == 2
    assert reconnect_tickets.isdisjoint(
        item.session.websocket_ticket for item in recovered.sessions
    )
    assert len(runner.processes) == 2

    await service.close(first.session_id)
    await service.close(first.session_id)
    assert runner.processes[0].closed == 1
    assert runner.processes[1].closed == 0
    assert (await service.capacity()).active_sessions == 1
    with pytest.raises(ContainerTerminalError, match="workspace cannot be changed"):
        async with service.guard_workspace_operation(engagement.id):
            pytest.fail("workspace reset guard ignored the remaining terminal")

    await service.close(second.session_id)
    async with service.guard_workspace_operation(engagement.id):
        pass
    assert (await service.capacity()).active_sessions == 0


@async_test
async def test_project_session_listing_and_conditional_close_keep_tickets_private(
    tmp_path,
):
    store, project, runner, _platform, service = await continuity_fixture(tmp_path)
    other = await store.create(Engagement(name="Other Project"))
    first, _first_attachment = await start_controllable_terminal(
        service, project, idempotency_key="project-one"
    )
    second, _second_attachment = await start_controllable_terminal(
        service, other, idempotency_key="project-two"
    )

    current = await service.list_sessions(project.id)
    assert current.engagement_id == project.id
    assert [item.session_id for item in current.sessions] == [first.session_id]
    assert current.sessions[0].state == "running"
    assert current.sessions[0].attached is True
    assert "websocket_ticket" not in current.model_dump_json()
    assert first.websocket_ticket not in current.model_dump_json()
    assert second.session_id not in current.model_dump_json()

    identity = current.sessions[0].created_at
    with pytest.raises(ContainerTerminalError) as wrong_project:
        await service.close_project_session(other.id, first.session_id, identity)
    assert wrong_project.value.code == "terminal_not_found"
    with pytest.raises(ContainerTerminalError) as stale:
        await service.close_project_session(
            project.id, first.session_id, datetime(2000, 1, 1, tzinfo=timezone.utc)
        )
    assert stale.value.code == "terminal_changed"
    assert [
        item.session_id for item in (await service.list_sessions(project.id)).sessions
    ] == [first.session_id]

    observed = await service.close_project_session(
        project.id, first.session_id, identity
    )
    assert observed.sessions == []
    assert runner.processes[0].closed == 1
    assert runner.processes[1].closed == 0
    assert [
        item.session_id for item in (await service.list_sessions(other.id)).sessions
    ] == [second.session_id]
    await service.close(second.session_id)


@async_test
async def test_project_terminal_cleanup_failure_stays_visible_until_retry(
    tmp_path, monkeypatch
):
    _store, project, runner, _platform, service = await continuity_fixture(tmp_path)
    started, _attachment = await start_controllable_terminal(service, project)
    process = runner.processes[0]
    original_close = process.close
    attempts = 0

    async def fail_first_cleanup():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("runtime did not verify container removal")
        await original_close()

    monkeypatch.setattr(process, "close", fail_first_cleanup)
    identity = (await service.list_sessions(project.id)).sessions[0].created_at
    with pytest.raises(ContainerTerminalError) as failed:
        await service.close_project_session(project.id, started.session_id, identity)
    assert failed.value.code == "terminal_cleanup_failed"
    assert failed.value.status_code == 503
    listed = await service.list_sessions(project.id)
    assert [item.state for item in listed.sessions] == ["stopping"]
    assert (await service.capacity()).active_sessions == 1

    stop = await ButlerTerminal(service, project.id).stop(
        {
            "session_id": started.session_id,
            "expected_created_at": listed.model_dump(mode="json")["sessions"][0][
                "created_at"
            ],
        }
    )
    assert stop["state"] == "pending_browser_apply"
    observed = await service.close_project_session(
        project.id, started.session_id, identity
    )
    assert observed.sessions == []
    assert process.closed == 1
    assert attempts == 2
    assert (await service.capacity()).active_sessions == 0


@async_test
async def test_butler_terminal_stop_is_exact_browser_handoff(tmp_path):
    store, project, _runner, _platform, service = await continuity_fixture(tmp_path)
    started, _attachment = await start_controllable_terminal(service, project)
    actions = {
        action.spec.name: action
        for action in ButlerTerminal(service, project.id).actions()
    }

    listed = await actions["nebula.terminal.list"]._handler({})
    assert listed["sessions"][0]["session_id"] == started.session_id
    assert started.websocket_ticket not in str(listed)
    assert "websocket_ticket" not in str(listed)
    with pytest.raises(ValueError, match="changed"):
        await actions["nebula.terminal.stop"]._handler(
            {"session_id": started.session_id, "expected_created_at": "stale"}
        )
    pending = await actions["nebula.terminal.stop"]._handler(
        {
            "session_id": started.session_id,
            "expected_created_at": listed["sessions"][0]["created_at"],
        }
    )
    assert pending == {
        "state": "pending_browser_apply",
        "client_action": {
            "kind": "terminal_stop",
            "project_id": project.id,
            "session_id": started.session_id,
            "expected_created_at": listed["sessions"][0]["created_at"],
        },
    }
    assert [
        item.session_id for item in (await service.list_sessions(project.id)).sessions
    ] == [started.session_id]
    gateway = await ButlerCapabilities.create(
        store,
        ArtifactStore(tmp_path / "butler-artifacts"),
        project.id,
        container_terminals=service,
    )
    matches = await gateway.search({"query": "stop terminal"})
    assert any(row["operation"] == "nebula.terminal.stop" for row in matches["matches"])
    assert (await gateway.describe({"operation": "nebula.terminal.stop"}))[
        "invoke_with"
    ] == "nebula.capabilities.change"
    gateway_list = await gateway.invoke(
        {"operation": "nebula.terminal.list", "arguments": {}}, change=False
    )
    assert gateway_list["sessions"] == listed["sessions"]
    assert gateway_list["butler_project_id"] == project.id
    assert "websocket_ticket" not in str(gateway_list)
    gateway_stop = await gateway.invoke(
        {
            "operation": "nebula.terminal.stop",
            "arguments": {
                "session_id": started.session_id,
                "expected_created_at": listed["sessions"][0]["created_at"],
            },
        },
        change=True,
    )
    assert gateway_stop["client_action"] == pending["client_action"]
    assert gateway_stop["state"] == "pending_browser_apply"
    assert gateway_stop["butler_operation"] == "nebula.terminal.stop"
    await service.close(started.session_id)


@async_test
async def test_closing_terminal_keeps_capacity_and_workspace_reserved(tmp_path):
    _store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)
    started, _attachment = await start_controllable_terminal(service, engagement)
    process = runner.processes[0]
    close_started = asyncio.Event()
    allow_close = asyncio.Event()
    original_close = process.close

    async def blocking_close() -> None:
        close_started.set()
        await allow_close.wait()
        await original_close()

    process.close = blocking_close  # type: ignore[method-assign]
    close_task = asyncio.create_task(service.close(started.session_id))
    await close_started.wait()

    assert (await service.capacity()).active_sessions == 1
    with pytest.raises(ContainerTerminalError, match="workspace cannot be changed"):
        async with service.guard_workspace_operation(engagement.id):
            pytest.fail(
                "workspace reset guard ignored a terminal that was still stopping"
            )
    duplicate_close = asyncio.create_task(service.close(started.session_id))
    await asyncio.sleep(0)
    assert not duplicate_close.done()

    allow_close.set()
    await asyncio.gather(close_task, duplicate_close)
    assert (await service.capacity()).active_sessions == 0
    async with service.guard_workspace_operation(engagement.id):
        pass


@async_test
async def test_terminal_global_capacity_allows_32_reservations_and_rejects_33rd(
    tmp_path,
):
    store, engagement, _runner, _platform, service = await continuity_fixture(
        tmp_path, max_active=32
    )
    other = await store.create(Engagement(name="Second Terminal Project"))
    created_ids: list[str] = []
    for index in range(32):
        target = engagement if index < 31 else other
        request = ContainerTerminalPreflightRequest(engagement_id=target.id)
        preview = await service.preflight(request)
        created = await service.start(
            ContainerTerminalStartRequest(
                **request.model_dump(),
                preview_token=preview.preview_token,
                preview_fingerprint=preview.preview_fingerprint,
                client_idempotency_key=f"capacity-{index}",
            )
        )
        created_ids.append(created.session_id)

    capacity = await service.capacity()
    assert capacity.active_sessions == 32
    assert capacity.available_sessions == 0
    assert capacity.max_active_sessions == 32
    overflow_request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    overflow_preview = await service.preflight(overflow_request)
    with pytest.raises(ContainerTerminalError) as capacity_error:
        await service.start(
            ContainerTerminalStartRequest(
                **overflow_request.model_dump(),
                preview_token=overflow_preview.preview_token,
                preview_fingerprint=overflow_preview.preview_fingerprint,
                client_idempotency_key="capacity-overflow",
            )
        )
    assert capacity_error.value.code == "terminal_capacity"
    assert capacity_error.value.status_code == 429
    assert (await service.capacity()).active_sessions == 32

    for session_id in created_ids:
        await service.close(session_id)
    assert (await service.capacity()).active_sessions == 0


@async_test
async def test_concurrent_same_project_starts_reserve_unique_sessions_atomically(
    tmp_path,
):
    _store, engagement, _runner, _platform, service = await continuity_fixture(
        tmp_path, max_active=8
    )
    requests: list[ContainerTerminalStartRequest] = []
    for index in range(8):
        base = ContainerTerminalPreflightRequest(engagement_id=engagement.id)
        preview = await service.preflight(base)
        requests.append(
            ContainerTerminalStartRequest(
                **base.model_dump(),
                preview_token=preview.preview_token,
                preview_fingerprint=preview.preview_fingerprint,
                client_idempotency_key=f"concurrent-{index}",
            )
        )

    started = await asyncio.gather(*(service.start(request) for request in requests))

    assert len({item.session_id for item in started}) == 8
    assert (await service.capacity()).active_sessions == 8
    for item in started:
        await service.close(item.session_id)


@async_test
async def test_public_ip_comes_from_the_live_project_terminal(tmp_path):
    _store, engagement, _runner, _platform, service = await continuity_fixture(tmp_path)
    request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    preview = await service.preflight(request)
    started = await service.start(
        ContainerTerminalStartRequest(
            **request.model_dump(),
            preview_token=preview.preview_token,
            preview_fingerprint=preview.preview_fingerprint,
            client_idempotency_key="public-ip-status",
        )
    )
    attachment = await service.attach(started.session_id, started.websocket_ticket)

    status = await service.engagement_public_ip(engagement.id)

    assert status.address == "203.0.113.42"
    assert status.observed_at.isoformat() == "2026-09-04T10:40:00+00:00"
    await service.detach(attachment)
    await service.close(started.session_id)


@async_test
async def test_public_ip_polls_share_one_container_read_for_a_short_window(
    tmp_path, monkeypatch
):
    from nebula.v3 import container_terminal
    from nebula.v3.sandbox import SandboxUnavailable

    _store, engagement, _runner, _platform, service = await continuity_fixture(tmp_path)
    request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    preview = await service.preflight(request)
    started = await service.start(
        ContainerTerminalStartRequest(
            **request.model_dump(),
            preview_token=preview.preview_token,
            preview_fingerprint=preview.preview_fingerprint,
            client_idempotency_key="public-ip-cache",
        )
    )
    attachment = await service.attach(started.session_id, started.websocket_ticket)
    process = service._sessions[started.session_id].process
    reads: list[str] = []
    outcome = {"value": "203.0.113.42\n1788518400\n"}

    async def read_public_ip_status() -> str:
        reads.append("exec")
        await asyncio.sleep(0)
        if outcome["value"] is None:
            raise SandboxUnavailable("public IP has not been observed yet")
        return outcome["value"]

    monkeypatch.setattr(process, "read_public_ip_status", read_public_ip_status)
    clock = {"now": 1_000.0}
    monkeypatch.setattr(container_terminal, "monotonic", lambda: clock["now"])

    # Every open tab polls; concurrent and repeated polls share one exec.
    first, second = await asyncio.gather(
        service.engagement_public_ip(engagement.id),
        service.engagement_public_ip(engagement.id),
    )
    assert first.address == second.address == "203.0.113.42"
    clock["now"] += container_terminal.PUBLIC_IP_CACHE_SECONDS - 1
    await service.engagement_public_ip(engagement.id)
    assert reads == ["exec"]

    # After the window the container is asked again and a change is seen.
    outcome["value"] = "198.51.100.7\n1788518460\n"
    clock["now"] += 2
    assert (await service.engagement_public_ip(engagement.id)).address == "198.51.100.7"
    assert reads == ["exec", "exec"]

    # A failed read is also shared, then retried after its shorter window.
    outcome["value"] = None
    clock["now"] += container_terminal.PUBLIC_IP_CACHE_SECONDS + 1
    for _ in range(2):
        with pytest.raises(ContainerTerminalError) as failure:
            await service.engagement_public_ip(engagement.id)
        assert failure.value.code == "public_ip_unavailable"
        assert failure.value.status_code == 503
    assert len(reads) == 3
    outcome["value"] = "203.0.113.42\n1788518520\n"
    clock["now"] += container_terminal.PUBLIC_IP_FAILURE_CACHE_SECONDS + 1
    assert (await service.engagement_public_ip(engagement.id)).address == "203.0.113.42"
    assert len(reads) == 4

    await service.detach(attachment)
    await service.close(started.session_id)


@async_test
async def test_startup_settles_only_unsettled_terminals_without_reading_history(
    tmp_path, monkeypatch
):
    """Startup recovery reads the sessions it settles, not the event history.

    It read every operation event of every project to find the few terminal
    sessions that never ended, so its cost grew with history: the live
    database holds ~391k events, almost all of them harness turn events.
    """

    from sqlalchemy import event as orm_event

    from nebula.v3.database import OperationEventRow
    from nebula.v3.domain import OperationEvent

    store, engagement, _policy, _runner, _platform, service = await fixture(tmp_path)
    other = await store.create(Engagement(name="Unreadable project"))

    async def record(operation_id, event_type, project=engagement.id, **options):
        return await store.append_operation_event(
            operation_id,
            "container_terminal",
            project,
            event_type,
            {"status": event_type.rsplit(".", 1)[-1]},
            **options,
        )

    # Event history recovery has no use for, in the same project.
    async with store.database.session() as session:
        session.add_all(
            OperationEventRow(
                **OperationEvent(
                    operation_id="harness-turn",
                    operation_kind="harness_turn",
                    engagement_id=engagement.id,
                    sequence=sequence,
                    event_type="harness.delta",
                    payload={"text": "x" * 256},
                ).model_dump(mode="python")
            )
            for sequence in range(1, 2_001)
        )
    (await record("interrupted", "container_terminal.pending", actor_id="operator-1"))
    (await record("interrupted", "container_terminal.running", actor_id="operator-2"))
    (await record("ended", "container_terminal.pending", actor_id="operator-1"))
    (
        await record(
            "ended",
            "container_terminal.terminal",
            actor_id="operator-1",
            idempotency_key="container-terminal:ended:terminal",
        )
    )
    # A spool that failed to persist while the session ran is recovered at the
    # next start, after the session's terminal event. The session stays ended.
    (
        await record(
            "ended-then-recovered", "container_terminal.pending", actor_id="operator-1"
        )
    )
    (
        await record(
            "ended-then-recovered",
            "container_terminal.terminal",
            actor_id="operator-1",
            idempotency_key="container-terminal:ended-then-recovered:terminal",
        )
    )
    (
        await record(
            "ended-then-recovered", "container_terminal.command", actor_id="operator-1"
        )
    )
    (
        await record(
            "elsewhere", "container_terminal.running", project=other.id, actor_id="op"
        )
    )
    async with store.database.engine.begin() as connection:
        (
            await connection.exec_driver_sql(
                "UPDATE entities SET payload = json_set(payload, '$.revision', 0) "
                "WHERE id = ?",
                (other.id,),
            )
        )

    def unbounded(*_args, **_kwargs):
        raise AssertionError("startup recovery paged through every project event")

    monkeypatch.setattr(store, "list_operation_events", unbounded)
    loaded: list[str] = []

    def count(target, _context):
        loaded.append(target.operation_id)

    orm_event.listen(OperationEventRow, "load", count)
    try:
        await service.startup()
    finally:
        orm_event.remove(OperationEventRow, "load", count)

    # Only the unsettled sessions' newest events are loaded.
    assert sorted(loaded) == ["elsewhere", "interrupted"]
    interrupted = await store.replay_operation_events("interrupted")
    assert [item.event_type for item in interrupted] == [
        "container_terminal.pending",
        "container_terminal.running",
        "container_terminal.terminal",
    ]
    assert interrupted[-1].payload["status"] == "interrupted"
    assert interrupted[-1].actor_id == "operator-2"
    assert [
        item.event_type for item in (await store.replay_operation_events("ended"))
    ] == [
        "container_terminal.pending",
        "container_terminal.terminal",
    ]
    assert [
        item.event_type
        for item in (await store.replay_operation_events("ended-then-recovered"))
    ] == [
        "container_terminal.pending",
        "container_terminal.terminal",
        "container_terminal.command",
    ]
    # An unreadable project is skipped, as before.
    assert [
        item.event_type for item in (await store.replay_operation_events("elsewhere"))
    ] == ["container_terminal.running"]

    # A second start finds nothing left to settle.
    await service.startup()
    assert len((await store.replay_operation_events("interrupted"))) == 3


@async_test
async def test_reviewed_terminal_uses_only_the_fixed_container_shell(tmp_path):
    store, engagement, _policy, runner, platform, service = await fixture(tmp_path)
    (
        await store.append_operation_event(
            "orphaned-terminal",
            "container_terminal",
            engagement.id,
            "container_terminal.running",
            {"status": "running"},
            actor_id="operator-1",
        )
    )
    await service.startup()
    assert platform.cleanup_calls == 1
    recovered = await store.replay_operation_events("orphaned-terminal")
    assert recovered[-1].event_type == "container_terminal.terminal"
    assert recovered[-1].payload["status"] == "interrupted"
    capabilities = await service.capabilities(engagement.id)
    assert capabilities.ready is True
    assert capabilities.source_image == "docker.io/kalilinux/kali-rolling:latest"
    assert capabilities.installed_packages == [
        "kali-linux-headless",
        "iputils-ping",
    ]
    assert capabilities.network.mode == "unrestricted"
    assert capabilities.network.runtime_network == "bridge"
    assert capabilities.security.container_user == "root"
    assert capabilities.security.linux_capabilities == []
    assert capabilities.security.host_network is False
    assert capabilities.security.runtime_socket is False

    request = ContainerTerminalPreflightRequest(
        engagement_id=engagement.id,
        published_ports=[
            {"port": 8080, "protocol": "tcp"},
            {"port": 5353, "protocol": "udp"},
        ],
    )
    preview = await service.preflight(request)
    assert preview.allowed is True
    assert preview.runtime is not None
    assert preview.runtime.source_image == capabilities.source_image
    assert preview.runtime.base_image == platform.image.base_resolved_reference
    assert preview.runtime.base_image_digest == platform.image.base_digest
    assert preview.runtime.image == platform.image.resolved_reference
    assert preview.runtime.image_digest == platform.image.digest
    assert preview.runtime.installed_packages == list(platform.image.installed_packages)
    assert preview.runtime.interpreter == "/bin/bash"
    assert preview.runtime.arguments == ["--noprofile", "--norc", "-i"]
    assert preview.network.mode == "unrestricted"
    assert [item.model_dump() for item in preview.network.published_ports] == [
        {"port": 5353, "protocol": "udp"},
        {"port": 8080, "protocol": "tcp"},
    ]
    assert preview.security.root_filesystem == "writable"
    assert preview.security.no_new_privileges is True
    assert preview.security.host_shell is False
    assert preview.fresh_container is True
    assert preview.preview_token is not None
    assert preview.preview_fingerprint is not None

    start = ContainerTerminalStartRequest(
        **request.model_dump(),
        preview_token=preview.preview_token,
        preview_fingerprint=preview.preview_fingerprint,
        client_idempotency_key="terminal-attempt-1",
    )
    created = await service.start(start)
    retry = await service.start(start)
    assert retry.session_id == created.session_id
    assert service.workspace_lock(engagement.id).locked() is False
    with pytest.raises(ContainerTerminalError, match="invalid"):
        await service.claim(created.session_id, "wrong-ticket")
    await service.claim(created.session_id, created.websocket_ticket)
    with pytest.raises(ContainerTerminalError, match="already been used"):
        await service.claim(created.session_id, created.websocket_ticket)

    process = await service.launch(created.session_id)
    assert process is runner.processes[0]
    sandbox_request, name, columns, rows = runner.requests[0]
    assert name.startswith("nebula-terminal-")
    assert (columns, rows) == (100, 30)
    assert sandbox_request.command == [
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-i",
    ]
    assert sandbox_request.workspace == platform.workspace
    assert sandbox_request.workspace_access == SandboxWorkspaceAccess.WRITE
    assert sandbox_request.image == platform.image.resolved_reference
    assert sandbox_request.network == SandboxNetwork.UNRESTRICTED
    assert [item.model_dump() for item in sandbox_request.published_ports] == [
        {"port": 5353, "protocol": "udp"},
        {"port": 8080, "protocol": "tcp"},
    ]
    assert sandbox_request.execution_kind == SandboxExecutionKind.HUMAN_TERMINAL
    assert sandbox_request.container_user == SandboxContainerUser.ROOT
    assert sandbox_request.root_filesystem == SandboxRootFilesystem.WRITABLE
    audit_nonce = service._sessions[created.session_id].audit_nonce
    assert sandbox_request.environment == {
        "HISTFILE": "/dev/null",
        "LANG": "C.UTF-8",
        "PS0": terminal_ps0(audit_nonce),
        "PROMPT_COMMAND": terminal_prompt_command(audit_nonce),
        "TERM": "xterm-256color",
    }
    assert sandbox_request.limits.cpu_count == 1
    assert sandbox_request.limits.memory_mb == 512
    assert sandbox_request.limits.pids == 128

    await service.finish(created.session_id, outcome="completed", exit_code=0)
    assert service.workspace_lock(engagement.id).locked() is False
    assert runner.processes[0].closed == 1
    events = await store.replay_operation_events(created.session_id)
    assert [event.event_type for event in events] == [
        "container_terminal.pending",
        "container_terminal.claimed",
        "container_terminal.running",
        "container_terminal.terminal",
    ]
    assert all(event.operation_kind == "container_terminal" for event in events)
    pending = events[0].payload
    assert pending["runtime"]["image"] == platform.image.resolved_reference
    assert pending["runtime"]["base_image"] == platform.image.base_resolved_reference
    assert pending["runtime"]["installed_packages"] == [
        "kali-linux-headless",
        "iputils-ping",
    ]
    assert pending["network"] == {
        "mode": "unrestricted",
        "published_ports": [
            {"port": 5353, "protocol": "udp"},
            {"port": 8080, "protocol": "tcp"},
        ],
        "runtime_network": "bridge",
        "vpn_profile_id": None,
        "vpn_profile_name": None,
        "vpn_profile_revision": None,
    }
    assert pending["security"]["container_user"] == "root"
    await service.shutdown()


@async_test
async def test_unrestricted_kali_terminal_needs_no_runtime_or_scope_policy(tmp_path):
    store = NebulaStore(tmp_path / "default-terminal.db")
    engagement = await store.create(Engagement(name="Default Terminal Lab"))
    runner = RecordingTerminalRunner()
    platform = StubTerminalPlatform(tmp_path / "workspace", runner)
    service = ContainerTerminalService(
        store=store,
        tool_platform=platform,  # type: ignore[arg-type]
        operator_id=lambda: "operator-1",
    )
    request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)

    preview = await service.preflight(request)

    assert preview.allowed is True
    assert preview.policy_rule == "human_terminal_unrestricted"
    assert preview.network.mode == "unrestricted"
    start = ContainerTerminalStartRequest(
        **request.model_dump(),
        preview_token=preview.preview_token,
        preview_fingerprint=preview.preview_fingerprint,
        client_idempotency_key="default-terminal",
    )
    created = await service.start(start)
    await service.claim(created.session_id, created.websocket_ticket)
    await service.launch(created.session_id)
    assert runner.requests[0][0].network == SandboxNetwork.UNRESTRICTED
    await service.finish(created.session_id, outcome="closed")


@async_test
async def test_selected_vpn_is_frozen_into_new_human_terminal_and_recovery(tmp_path):
    store = NebulaStore(tmp_path / "vpn-terminal.db")
    engagement = await store.create(Engagement(name="VPN Terminal Lab"))
    runner = RecordingTerminalRunner()
    platform = StubTerminalPlatform(tmp_path / "workspace", runner)
    credentials = CredentialStore()
    admitted_config = "client\ndev tun0\nremote 203.0.113.8 1194\n"
    secret = credentials.create(
        CredentialCreateRequest(secret=admitted_config, persistence="session")
    )
    profile = await store.create(
        VpnProfile(
            name="Company VPN",
            filename="company.ovpn",
            remote_host="vpn.example.test",
            remote_port=1194,
            protocol="udp",
            fingerprint="a" * 64,
            secret_ref=secret.reference,
        )
    )
    (
        await store.create(
            AutomationProjectPolicy(
                id=str(
                    uuid5(NAMESPACE_URL, f"nebula:automation-policy:{engagement.id}")
                ),
                engagement_id=engagement.id,
                network_enabled=True,
                vpn_profile_id=profile.id,
            )
        )
    )
    service = ContainerTerminalService(
        store=store,
        tool_platform=platform,  # type: ignore[arg-type]
        credential_store=credentials,
        operator_id=lambda: "operator-1",
    )
    request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)

    preview = await service.preflight(request)

    assert preview.allowed is True
    assert preview.policy_rule == "human_terminal_vpn"
    assert preview.network.mode == "vpn"
    assert preview.network.runtime_network == "private_namespace"
    assert preview.network.vpn_profile_id == profile.id
    assert preview.network.vpn_profile_revision == profile.revision
    assert preview.network.vpn_profile_name == "Company VPN"
    created = await service.start(
        ContainerTerminalStartRequest(
            **request.model_dump(),
            preview_token=preview.preview_token,
            preview_fingerprint=preview.preview_fingerprint,
            client_idempotency_key="vpn-terminal",
        )
    )
    await service.claim(created.session_id, created.websocket_ticket)
    await service.launch(created.session_id)
    assert runner.requests[0][0].network == SandboxNetwork.VPN
    assert runner.vpn_configs == [admitted_config]
    assert service.uses_vpn_profile(profile.id) is True
    recovered = await service.recover(engagement.id)
    assert recovered.network == preview.network
    await service.finish(created.session_id, outcome="closed")
    assert service.uses_vpn_profile(profile.id) is False


@async_test
async def test_terminal_preview_is_bound_to_the_resolved_project_workspace(tmp_path):
    _store, engagement, _runner, platform, service = await continuity_fixture(tmp_path)
    request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    preview = await service.preflight(request)
    replacement = tmp_path / "replacement-workspace"
    replacement.mkdir()
    platform.workspace = replacement

    with pytest.raises(ContainerTerminalError) as changed:
        await service.start(
            ContainerTerminalStartRequest(
                **request.model_dump(),
                preview_token=preview.preview_token,
                preview_fingerprint=preview.preview_fingerprint,
                client_idempotency_key="workspace-changed",
            )
        )

    assert changed.value.code == "preview_stale"
    assert "changed after review" in changed.value.detail


def test_terminal_request_rejects_client_selected_network_boundary():
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        ContainerTerminalPreflightRequest(
            engagement_id="engagement-1",
            network={"mode": "none", "ports": []},  # type: ignore[call-arg]
        )


@async_test
async def test_terminal_reports_image_unavailable_without_verified_cache(tmp_path):
    _store, engagement, _unused, _runner, _platform, service = await fixture(
        tmp_path, fail_image=True
    )
    preview = await service.preflight(
        ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    )
    assert preview.allowed is False
    assert preview.error_code == "image_unavailable"
    assert "no cached Kali image" in preview.detail


@async_test
async def test_terminal_process_survives_detach_and_replays_only_missed_output(
    tmp_path,
):
    _store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)
    started, first = await start_controllable_terminal(service, engagement)
    process = runner.processes[0]

    with pytest.raises(ContainerTerminalError, match="active WebSocket"):
        await service.attach(
            started.session_id,
            first.reconnect_ticket,
        )

    await process.emit(b"before disconnect\r\n")
    initial = await asyncio.wait_for(service.next_event(first), timeout=1)
    assert initial == ContainerTerminalOutput(1, b"before disconnect\r\n")
    reconnect_ticket = first.reconnect_ticket
    await service.detach(first)
    assert process.closed == 0
    assert service.workspace_lock(engagement.id).locked() is False

    await process.emit(b"while detached\r\n")
    second = await service.attach(
        started.session_id,
        reconnect_ticket,
        after_sequence=initial.sequence,
    )
    replayed = await asyncio.wait_for(service.next_event(second), timeout=1)
    assert replayed == ContainerTerminalOutput(2, b"while detached\r\n")
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(service.next_event(second), timeout=0.01)

    await process.emit(b"live again\r\n")
    live = await asyncio.wait_for(service.next_event(second), timeout=1)
    assert live == ContainerTerminalOutput(3, b"live again\r\n")
    assert len(runner.processes) == 1

    await service.close_attachment(second)
    assert process.closed == 1
    assert service.workspace_lock(engagement.id).locked() is False


@async_test
async def test_active_terminal_does_not_hold_the_reviewed_execution_lock(tmp_path):
    store = NebulaStore(tmp_path / "shared-workspace.db")
    engagement = await store.create(
        Engagement(name="Concurrent Reviewed Execution Lab")
    )
    runner = ControllableTerminalRunner()
    platform = StubTerminalPlatform(
        tmp_path / "shared-workspace",
        runner,  # type: ignore[arg-type]
    )
    execution_locks = RecordingExecutionLocks(store)
    service = ContainerTerminalService(
        store=store,
        tool_platform=platform,  # type: ignore[arg-type]
        execution_service=execution_locks,  # type: ignore[arg-type]
        operator_id=lambda: "operator-1",
    )
    _started, attachment = await start_controllable_terminal(service, engagement)

    async def reviewed_execution() -> str:
        async with execution_locks.engagement_lock(engagement.id):
            return "executed"

    assert await asyncio.wait_for(reviewed_execution(), timeout=0.1) == "executed"
    assert runner.processes[0].closed == 0
    with pytest.raises(ContainerTerminalError, match="workspace cannot be changed"):
        async with service.guard_workspace_operation(engagement.id):
            pytest.fail("destructive workspace guard admitted an active terminal")

    await service.close_attachment(attachment)


@async_test
async def test_terminal_recovery_rotates_one_use_tickets_without_starting_a_process(
    tmp_path,
):
    _store, engagement, runner, platform, service = await continuity_fixture(tmp_path)
    assert (await service.recover(engagement.id)).active is False

    started, attachment = await start_controllable_terminal(service, engagement)
    original_reconnect_ticket = attachment.reconnect_ticket
    first_recovery = await service.recover(engagement.id)
    second_recovery = await service.recover(engagement.id)
    assert first_recovery.active is True
    assert first_recovery.session is not None
    assert first_recovery.runtime is not None
    assert first_recovery.runtime.image_digest == platform.image.digest
    assert first_recovery.session.session_id == started.session_id
    assert first_recovery.session.last_sequence == 0
    assert second_recovery.session is not None
    assert first_recovery.session.websocket_ticket != (
        second_recovery.session.websocket_ticket
    )
    assert len(runner.processes) == 1
    with pytest.raises(ContainerTerminalError, match="active WebSocket"):
        await service.attach(
            started.session_id,
            second_recovery.session.websocket_ticket,
        )
    assert len(runner.processes) == 1

    await service.detach(attachment)
    with pytest.raises(ContainerTerminalError) as replaced:
        await service.attach(
            started.session_id, first_recovery.session.websocket_ticket
        )
    assert replaced.value.code == "terminal_opened_elsewhere"
    with pytest.raises(ContainerTerminalError, match="invalid"):
        await service.attach(started.session_id, "never-issued")

    recovered = await service.attach(
        started.session_id,
        second_recovery.session.websocket_ticket,
    )
    for spent_ticket in (
        original_reconnect_ticket,
        second_recovery.session.websocket_ticket,
    ):
        with pytest.raises(ContainerTerminalError):
            await service.attach(started.session_id, spent_ticket)
    assert len(runner.processes) == 1
    await service.close_attachment(recovered)
    assert (await service.recover(engagement.id)).active is False


@async_test
async def test_second_view_does_not_end_the_first_views_reconnect(tmp_path):
    _store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)
    started, first = await start_controllable_terminal(service, engagement)
    recovery = (await service.recover_all(engagement.id)).sessions[0]
    second_ticket = recovery.session.websocket_ticket

    # The first view's network drops for a moment while a second one waits.
    for _ in range(2):
        with pytest.raises(ContainerTerminalError) as waiting:
            await service.attach(started.session_id, second_ticket)
        assert waiting.value.code == "terminal_attached"
        await service.detach(first)
        first = await service.attach(started.session_id, first.reconnect_ticket)

    # The first view closes; the waiting one takes over with its own ticket.
    first_ticket = first.reconnect_ticket
    await service.detach(first)
    second = await service.attach(started.session_id, second_ticket)
    with pytest.raises(ContainerTerminalError) as displaced:
        await service.attach(started.session_id, first_ticket)
    assert displaced.value.code == "terminal_opened_elsewhere"

    # A spent ticket stays spent, and the shell never stopped.
    await service.detach(second)
    with pytest.raises(ContainerTerminalError):
        await service.attach(started.session_id, second_ticket)
    assert len(runner.processes) == 1
    assert runner.processes[0].closed == 0
    third = await service.attach(started.session_id, second.reconnect_ticket)
    await service.close_attachment(third)


@async_test
async def test_terminal_replay_of_many_small_chunks_does_not_rescan_the_buffer(
    tmp_path,
):
    _store, engagement, _runner, _platform, service = await continuity_fixture(tmp_path)
    started, first = await start_controllable_terminal(service, engagement)
    session = service._sessions[started.session_id]
    scanned = 0

    class CountingReplay(deque):
        def __iter__(self):
            nonlocal scanned
            for item in super().__iter__():
                scanned += 1
                yield item

    session.replay = CountingReplay()
    async with service._lock:
        for index in range(2_000):
            service._publish_output_locked(session, b"%d\n" % index)
    received = [await service.next_event(first) for _ in range(2_000)]
    assert [item.sequence for item in received] == list(range(1, 2_001))
    assert received[-1].data == b"1999\n"
    assert scanned <= 4_000
    await service.close_attachment(first)


@async_test
async def test_terminal_replay_is_memory_bounded_and_marks_truncation(tmp_path):
    _store, engagement, runner, _platform, service = await continuity_fixture(
        tmp_path,
        replay_max_bytes=8,
    )
    started, first = await start_controllable_terminal(service, engagement)
    process = runner.processes[0]

    await process.emit(b"12345678")
    assert await asyncio.wait_for(service.next_event(first), timeout=1) == (
        ContainerTerminalOutput(1, b"12345678")
    )
    await process.emit(b"abcdefgh")
    assert await asyncio.wait_for(service.next_event(first), timeout=1) == (
        ContainerTerminalOutput(2, b"abcdefgh")
    )
    reconnect_ticket = first.reconnect_ticket
    await service.detach(first)

    second = await service.attach(
        started.session_id,
        reconnect_ticket,
        after_sequence=0,
    )
    assert second.replay_truncated is True
    assert second.oldest_sequence == 2
    assert second.latest_sequence == 2
    assert await asyncio.wait_for(service.next_event(second), timeout=1) == (
        ContainerTerminalOutput(2, b"abcdefgh")
    )
    await service.close_attachment(second)


@async_test
async def test_terminal_disconnect_grace_expires_and_releases_workspace(tmp_path):
    store, engagement, runner, _platform, service = await continuity_fixture(
        tmp_path,
        reconnect_grace_seconds=0.03,
    )
    started, attachment = await start_controllable_terminal(service, engagement)
    await service.detach(attachment)
    await asyncio.sleep(0.08)

    assert runner.processes[0].closed == 1
    assert service.workspace_lock(engagement.id).locked() is False
    assert await service.engagement_active(engagement.id) is False
    events = await store.replay_operation_events(started.session_id)
    assert events[-1].payload["status"] == "reconnect_timeout"


@async_test
async def test_terminal_idle_timeout_is_based_on_input_and_output_activity(tmp_path):
    _store, engagement, runner, _platform, service = await continuity_fixture(
        tmp_path,
        idle_timeout_seconds=0.03,
        watchdog_interval_seconds=0.005,
    )
    _started, attachment = await start_controllable_terminal(service, engagement)
    event = await asyncio.wait_for(service.next_event(attachment), timeout=1)

    assert event == ContainerTerminalExit(
        outcome="idle_timeout",
        error_code="idle_timeout",
        detail=(
            "terminal closed after its configured inactivity limit "
            "without input or output"
        ),
    )
    await asyncio.sleep(0)
    assert runner.processes[0].closed == 1
    assert service.workspace_lock(engagement.id).locked() is False


@async_test
async def test_terminal_has_no_inactivity_timeout_by_default(tmp_path):
    _store, engagement, runner, _platform, service = await continuity_fixture(
        tmp_path,
        watchdog_interval_seconds=0.005,
    )
    _started, attachment = await start_controllable_terminal(service, engagement)

    await asyncio.sleep(0.05)

    assert service.idle_timeout_seconds == 0
    assert runner.processes[0].closed == 0
    assert await service.engagement_active(engagement.id) is True
    await service.close_attachment(attachment)


@async_test
async def test_terminal_reconnects_one_hundred_times_without_new_processes_or_tasks(
    tmp_path,
):
    _store, engagement, runner, _platform, service = await continuity_fixture(
        tmp_path,
        reconnect_grace_seconds=1,
    )
    started, attachment = await start_controllable_terminal(service, engagement)
    for _index in range(100):
        reconnect_ticket = attachment.reconnect_ticket
        await service.detach(attachment)
        attachment = await service.attach(
            started.session_id,
            reconnect_ticket,
            after_sequence=0,
        )

    assert len(runner.processes) == 1
    assert runner.processes[0].closed == 0
    await service.close_attachment(attachment)
    await asyncio.sleep(0)
    assert runner.processes[0].closed == 1
    assert service.workspace_lock(engagement.id).locked() is False
    leaked = [
        task.get_name()
        for task in asyncio.all_tasks()
        if started.session_id in task.get_name() and not task.done()
    ]
    assert leaked == []


@async_test
async def test_terminal_process_exit_is_delivered_and_cleans_up(tmp_path):
    _store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)
    _started, attachment = await start_controllable_terminal(service, engagement)
    process = runner.processes[0]
    await process.emit(b"last output")
    await process.emit(b"still buffered")
    await process.exit(23)
    assert await asyncio.wait_for(service.next_event(attachment), timeout=1) == (
        ContainerTerminalOutput(1, b"last output")
    )
    assert await asyncio.wait_for(service.next_event(attachment), timeout=1) == (
        ContainerTerminalOutput(2, b"still buffered")
    )
    terminal = await asyncio.wait_for(service.next_event(attachment), timeout=1)
    assert terminal == ContainerTerminalExit(
        outcome="failed",
        exit_code=23,
        error_code="terminal_exit_nonzero",
        detail="terminal container exited with status 23",
    )
    await asyncio.sleep(0)
    assert process.closed == 1
    assert service.workspace_lock(engagement.id).locked() is False


async def test_container_terminal_api_streams_container_output_with_one_use_ticket(
    tmp_path,
):
    store, engagement, _policy, runner, platform, service = await fixture(tmp_path)
    workspace = WorkspaceService(
        store=store,
        artifact_store=ArtifactStore(tmp_path / "artifacts"),
        tool_platform=platform,  # type: ignore[arg-type]
        operator_id=lambda: "operator-1",
    )
    app = create_app(
        store,
        auth_token="test-token",
        container_terminal_service=service,
        workspace_service=workspace,
    )
    headers = {"Authorization": "Bearer test-token"}
    async with TestClient(app) as client:
        health = await client.get("/api/v1/health", headers=headers)
        assert health.json()["human_pty"] == "unavailable"
        assert health.json()["container_terminal"] == "configured"
        preview = await client.post(
            "/api/v1/container-terminal/preflight",
            headers=headers,
            json={
                "engagement_id": engagement.id,
                "columns": 90,
                "rows": 24,
            },
        )
        assert preview.status_code == 200
        reviewed = preview.json()
        assert reviewed["runtime"]["image"] == platform.image.resolved_reference
        assert reviewed["network"] == {
            "mode": "unrestricted",
            "runtime_network": "bridge",
            "published_ports": [],
            "vpn_profile_id": None,
            "vpn_profile_name": None,
            "vpn_profile_revision": None,
        }
        assert reviewed["security"]["container_user"] == "root"
        started = await client.post(
            "/api/v1/container-terminal/sessions",
            headers=headers,
            json={
                "engagement_id": engagement.id,
                "columns": 90,
                "rows": 24,
                "preview_token": reviewed["preview_token"],
                "preview_fingerprint": reviewed["preview_fingerprint"],
                "client_idempotency_key": "api-terminal",
            },
        )
        assert started.status_code == 201
        session = started.json()
        uploaded = await client.put(
            f"/api/v1/engagements/{engagement.id}/workspace/file",
            headers={**headers, "Content-Type": "application/octet-stream"},
            params={"path": "uploaded-while-terminal-runs.txt"},
            content=b"available immediately\n",
        )
        assert uploaded.status_code == 201
        assert (
            uploaded.json()["sha256"]
            == hashlib.sha256(b"available immediately\n").hexdigest()
        )
        blocked_reset = await client.post(
            f"/api/v1/engagements/{engagement.id}/workspace/reset",
            headers=headers,
            json={"engagement_name": engagement.name},
        )
        assert blocked_reset.status_code == 409
        assert blocked_reset.json()["code"] == "workspace_busy"
        encoded_token = base64.urlsafe_b64encode(b"test-token").decode().rstrip("=")
        protocols = [
            "nebula.container-terminal.v1",
            f"nebula.auth.{encoded_token}",
            f"nebula.ticket.{session['websocket_ticket']}",
        ]
        async with client.websocket_connect(
            session["websocket_path"], subprotocols=protocols
        ) as socket:
            assert (await socket.receive_json())["type"] == "ready"
            output = await socket.receive_json()
            assert output["type"] == "output"
            assert base64.b64decode(output["data"]) == b"container-only\r\n"
            terminal = await socket.receive_json()
            assert terminal == {
                "type": "exit",
                "exit_code": 7,
                "outcome": "failed",
                "error_code": "terminal_exit_nonzero",
                "detail": "terminal container exited with status 7",
            }
    assert runner.processes[0].closed == 1


async def test_multi_terminal_recovery_capacity_and_targeted_close_api(tmp_path):
    store, engagement, _policy, _runner, _platform, service = await fixture(tmp_path)
    app = create_app(
        store,
        auth_token="test-token",
        container_terminal_service=service,
    )
    headers = {"Authorization": "Bearer test-token"}

    async with TestClient(app) as client:
        session_ids: list[str] = []
        for index in range(32):
            preview = (
                await client.post(
                    "/api/v1/container-terminal/preflight",
                    headers=headers,
                    json={"engagement_id": engagement.id},
                )
            ).json()
            started = await client.post(
                "/api/v1/container-terminal/sessions",
                headers=headers,
                json={
                    "engagement_id": engagement.id,
                    "preview_token": preview["preview_token"],
                    "preview_fingerprint": preview["preview_fingerprint"],
                    "client_idempotency_key": f"api-multi-{index}",
                },
            )
            assert started.status_code == 201
            assert started.headers["Cache-Control"] == "private, no-store"
            assert started.json()["created_at"]
            session_ids.append(started.json()["session_id"])

        capacity = await client.get(
            "/api/v1/container-terminal/capacity", headers=headers
        )
        assert capacity.status_code == 200
        assert capacity.headers["Cache-Control"] == "private, no-store"
        assert capacity.json() == {
            "active_sessions": 32,
            "available_sessions": 0,
            "max_active_sessions": 32,
        }

        overflow_preview = (
            await client.post(
                "/api/v1/container-terminal/preflight",
                headers=headers,
                json={"engagement_id": engagement.id},
            )
        ).json()
        overflow = await client.post(
            "/api/v1/container-terminal/sessions",
            headers=headers,
            json={
                "engagement_id": engagement.id,
                "preview_token": overflow_preview["preview_token"],
                "preview_fingerprint": overflow_preview["preview_fingerprint"],
                "client_idempotency_key": "api-capacity-overflow",
            },
        )
        assert overflow.status_code == 429
        assert overflow.json()["code"] == "terminal_capacity"
        assert overflow.headers["Cache-Control"] == "private, no-store"

        singular = await client.post(
            f"/api/v1/engagements/{engagement.id}/container-terminal/recover",
            headers=headers,
        )
        assert singular.status_code == 409
        assert singular.json()["code"] == "multiple_terminals_active"
        assert singular.headers["Cache-Control"] == "private, no-store"

        recovered = await client.post(
            f"/api/v1/engagements/{engagement.id}/container-terminals/recover",
            headers=headers,
        )
        assert recovered.status_code == 200
        assert recovered.headers["Cache-Control"] == "private, no-store"
        assert [
            item["session"]["session_id"] for item in recovered.json()["sessions"]
        ] == session_ids

        unauthenticated = await client.get("/api/v1/container-terminal/capacity")
        assert unauthenticated.status_code == 401
        stopped = await client.delete(
            f"/api/v1/container-terminals/{session_ids[0]}", headers=headers
        )
        assert stopped.status_code == 204
        assert stopped.headers["Cache-Control"] == "private, no-store"
        assert (
            await client.delete(
                f"/api/v1/container-terminals/{session_ids[0]}", headers=headers
            )
        ).status_code == 204
        assert (
            await client.get("/api/v1/container-terminal/capacity", headers=headers)
        ).json()["active_sessions"] == 31


async def test_project_terminal_listing_and_conditional_stop_api(tmp_path):
    store, project, _policy, _runner, _platform, service = await fixture(tmp_path)
    other = await store.create(Engagement(name="Other Project"))
    app = create_app(store, auth_token="test-token", container_terminal_service=service)
    headers = {"Authorization": "Bearer test-token"}

    async with TestClient(app) as client:
        preview = (
            await client.post(
                "/api/v1/container-terminal/preflight",
                headers=headers,
                json={"engagement_id": project.id},
            )
        ).json()
        started = (
            await client.post(
                "/api/v1/container-terminal/sessions",
                headers=headers,
                json={
                    "engagement_id": project.id,
                    "preview_token": preview["preview_token"],
                    "preview_fingerprint": preview["preview_fingerprint"],
                    "client_idempotency_key": "butler-list-test",
                },
            )
        ).json()
        path = f"/api/v1/engagements/{project.id}/container-terminals"
        listed = await client.get(path, headers=headers)
        assert listed.status_code == 200
        assert listed.headers["Cache-Control"] == "private, no-store"
        assert [item["session_id"] for item in listed.json()["sessions"]] == [
            started["session_id"]
        ]
        assert "websocket_ticket" not in listed.text
        assert started["websocket_ticket"] not in listed.text
        assert (await client.get(path)).status_code == 401
        assert (
            await client.get(
                f"/api/v1/engagements/{other.id}/container-terminals", headers=headers
            )
        ).json()["sessions"] == []

        stop_path = f"{path}/{started['session_id']}/close"
        expected = {"expected_created_at": listed.json()["sessions"][0]["created_at"]}
        wrong_project = await client.post(
            f"/api/v1/engagements/{other.id}/container-terminals/{started['session_id']}/close",
            headers=headers,
            json=expected,
        )
        assert wrong_project.status_code == 404
        assert wrong_project.json()["code"] == "terminal_not_found"
        stale = await client.post(
            stop_path,
            headers=headers,
            json={"expected_created_at": "2000-01-01T00:00:00Z"},
        )
        assert stale.status_code == 409
        assert stale.json()["code"] == "terminal_changed"
        assert (
            await client.post(
                stop_path,
                headers=headers,
                json={"expected_created_at": "2000-01-01T00:00:00"},
            )
        ).status_code == 422

        stopped = await client.post(stop_path, headers=headers, json=expected)
        assert stopped.status_code == 200
        assert stopped.headers["Cache-Control"] == "private, no-store"
        assert stopped.json() == {"engagement_id": project.id, "sessions": []}
        assert (await client.get(path, headers=headers)).json()["sessions"] == []


async def test_a_terminal_that_cannot_start_tells_its_view_why(tmp_path):
    """A refused handshake would leave the browser retrying without a reason."""

    store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)

    async def refuse(*_args, **_kwargs):
        raise SandboxUnavailable("Interactive terminals are held on this Core.")

    runner.open_terminal = refuse
    app = create_app(store, auth_token="test-token", container_terminal_service=service)
    headers = {"Authorization": "Bearer test-token"}
    encoded_token = base64.urlsafe_b64encode(b"test-token").decode().rstrip("=")
    async with TestClient(app) as client:
        preview = (
            await client.post(
                "/api/v1/container-terminal/preflight",
                headers=headers,
                json={"engagement_id": engagement.id},
            )
        ).json()
        session = (
            await client.post(
                "/api/v1/container-terminal/sessions",
                headers=headers,
                json={
                    "engagement_id": engagement.id,
                    "preview_token": preview["preview_token"],
                    "preview_fingerprint": preview["preview_fingerprint"],
                    "client_idempotency_key": "cannot-start",
                },
            )
        ).json()
        async with client.websocket_connect(
            session["websocket_path"],
            subprotocols=[
                "nebula.container-terminal.v1",
                f"nebula.auth.{encoded_token}",
                f"nebula.ticket.{session['websocket_ticket']}",
            ],
        ) as socket:
            error = await socket.receive_json()
            assert error["type"] == "error"
            assert error["code"] == "runner_unavailable"
            assert "held on this Core" in error["detail"]
            assert await socket.receive_json() == {
                "type": "exit",
                "exit_code": None,
                "outcome": "failed",
            }


async def test_container_terminal_websocket_reconnects_to_the_same_process(tmp_path):
    store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)
    app = create_app(
        store,
        auth_token="test-token",
        container_terminal_service=service,
    )
    headers = {"Authorization": "Bearer test-token"}
    encoded_token = base64.urlsafe_b64encode(b"test-token").decode().rstrip("=")

    async with TestClient(app) as client:
        preview = (
            await client.post(
                "/api/v1/container-terminal/preflight",
                headers=headers,
                json={"engagement_id": engagement.id},
            )
        ).json()
        session = (
            await client.post(
                "/api/v1/container-terminal/sessions",
                headers=headers,
                json={
                    "engagement_id": engagement.id,
                    "preview_token": preview["preview_token"],
                    "preview_fingerprint": preview["preview_fingerprint"],
                    "client_idempotency_key": "api-reconnect",
                },
            )
        ).json()
        initial_protocols = [
            "nebula.container-terminal.v1",
            f"nebula.auth.{encoded_token}",
            f"nebula.ticket.{session['websocket_ticket']}",
        ]
        async with client.websocket_connect(
            session["websocket_path"], subprotocols=initial_protocols
        ) as socket:
            ready = await socket.receive_json()
            assert ready["type"] == "ready"
            original_reconnect_ticket = ready["reconnect_ticket"]
            await runner.processes[0].emit_from_thread(b"visible before navigation\r\n")
            displayed = await socket.receive_json()
            assert displayed["sequence"] == 1
            assert base64.b64decode(displayed["data"]) == (
                b"visible before navigation\r\n"
            )
            (await socket.close())
            detach_deadline = time.monotonic() + 2
            while (
                service._sessions[session["session_id"]].attachment is not None
                and time.monotonic() < detach_deadline
            ):
                await asyncio.sleep(0.01)
            assert service._sessions[session["session_id"]].attachment is None

        assert len(runner.processes) == 1
        assert runner.processes[0].closed == 0
        unauthenticated = await client.post(
            f"/api/v1/engagements/{engagement.id}/container-terminal/recover"
        )
        assert unauthenticated.status_code == 401
        recovery_response = await client.post(
            f"/api/v1/engagements/{engagement.id}/container-terminal/recover",
            headers=headers,
        )
        assert recovery_response.status_code == 200
        assert recovery_response.headers["cache-control"] == "private, no-store"
        recovery = recovery_response.json()
        assert recovery["active"] is True
        assert recovery["session"]["session_id"] == session["session_id"]
        assert recovery["session"]["last_sequence"] == 0
        assert recovery["session"]["websocket_ticket"] != (original_reconnect_ticket)
        assert recovery["runtime"]["image_digest"] == ("sha256:" + "c" * 64)
        await runner.processes[0].emit_from_thread(b"missed while view changed\r\n")
        reconnect_protocols = [
            "nebula.container-terminal.v1",
            f"nebula.auth.{encoded_token}",
            f"nebula.ticket.{recovery['session']['websocket_ticket']}",
        ]
        async with client.websocket_connect(
            session["websocket_path"] + "&after_sequence=0",
            subprotocols=reconnect_protocols,
        ) as socket:
            reconnect_ready = await socket.receive_json()
            assert reconnect_ready["type"] == "ready"
            replayed = await socket.receive_json()
            assert replayed["type"] == "output"
            assert replayed["sequence"] == 1
            assert base64.b64decode(replayed["data"]) == (
                b"visible before navigation\r\n"
            )
            missed = await socket.receive_json()
            assert missed["type"] == "output"
            assert missed["sequence"] == 2
            assert base64.b64decode(missed["data"]) == (
                b"missed while view changed\r\n"
            )
            # The view this one replaced is told so on an accepted socket: a
            # browser cannot read the reason of a refused handshake.
            async with client.websocket_connect(
                session["websocket_path"] + "&after_sequence=1",
                subprotocols=[
                    *reconnect_protocols[:2],
                    f"nebula.ticket.{original_reconnect_ticket}",
                ],
            ) as replaced:
                told = await replaced.receive_json()
                assert told["type"] == "exit"
                assert told["outcome"] == "opened_elsewhere"
                assert "still running" in told["detail"]
            assert runner.processes[0].closed == 0
            (await socket.send_json({"type": "close"}))
            assert (await socket.receive_json()) == {
                "type": "exit",
                "exit_code": None,
                "outcome": "closed",
            }

        inactive = await client.post(
            f"/api/v1/engagements/{engagement.id}/container-terminal/recover",
            headers=headers,
        )
        assert inactive.json() == {
            "active": False,
            "session": None,
            "runtime": None,
            "network": None,
        }

    assert len(runner.processes) == 1
    assert runner.processes[0].closed == 1


def _command_markers(
    command: str,
    nonce: str,
    *,
    sequence: str = "2",
    cwd: str = "/workspace",
    exit_code: int = 0,
) -> tuple[bytes, bytes]:
    start = (
        f"\x1b]633;NebulaCommandStart;{nonce};{sequence};".encode()
        + base64.b64encode(cwd.encode())
        + b";"
        + base64.b64encode(command.encode())
        + b"\x07"
    )
    executed = (
        f"\x1b]633;NebulaCommandExec;{nonce};{sequence};".encode()
        + base64.b64encode(command.encode())
        + b"\x07"
    )
    end = f"\x1b]633;NebulaCommandEnd;{nonce};{sequence};{exit_code}\x07".encode()
    return start + executed, end


@async_test
async def test_command_parser_and_history_span_websocket_reconnects(tmp_path):
    database = tmp_path / "continuity.db"
    history_store = NebulaStore(database)
    engagement = await history_store.create(Engagement(name="History Continuity Lab"))
    runner = ControllableTerminalRunner()
    platform = StubTerminalPlatform(
        tmp_path / "continuity-workspace",
        runner,  # type: ignore[arg-type]
    )
    artifacts = ArtifactStore(tmp_path / "continuity-artifacts")
    history = TerminalCommandHistory(
        history_store.database, store=history_store, artifact_store=artifacts
    )
    service = ContainerTerminalService(
        store=history_store,
        tool_platform=platform,  # type: ignore[arg-type]
        command_history=history,
        operator_id=lambda: "operator-1",
    )
    started, first = await start_controllable_terminal(service, engagement)
    process = runner.processes[0]
    nonce = service._sessions[started.session_id].audit_nonce
    start_marker, end_marker = _command_markers("printf reconnect", nonce, exit_code=4)
    # Redaction hides obvious secrets; a labeled password= value is not one.
    output_secret = b"Authorization: Bearer continuity-output-is-audited"

    await process.emit(start_marker + output_secret + end_marker[:19])
    assert await asyncio.wait_for(service.next_event(first), timeout=1) == (
        ContainerTerminalOutput(1, output_secret)
    )
    reconnect_ticket = first.reconnect_ticket
    await service.detach(first)
    second = await service.attach(
        started.session_id,
        reconnect_ticket,
        after_sequence=1,
    )
    await process.emit(end_marker[19:] + b"prompt$ ")
    assert await asyncio.wait_for(service.next_event(second), timeout=1) == (
        ContainerTerminalOutput(2, b"prompt$ ")
    )

    for _attempt in range(20):
        records = (await history.list(engagement.id)).records
        if records:
            break
        await asyncio.sleep(0.01)
    assert [(item.command, item.cwd, item.exit_code) for item in records] == [
        ("printf reconnect", "/workspace", 4)
    ]
    assert (await history.output_bytes(engagement.id, records[0].id, raw=True))[
        0
    ] == output_secret
    assert records[0].output_preview == "Authorization: Bearer [REDACTED]"
    assert all(
        b"continuity-output-is-audited" not in path.read_bytes()
        for path in database.parent.glob(database.name + "*")
        if path.is_file()
    )
    await service.close_attachment(second)


@async_test
async def test_terminal_audit_persistence_failure_emits_gap_and_retains_spool(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "audit-gap.db")
    engagement = await store.create(Engagement(name="Audit gap lab"))
    runner = ControllableTerminalRunner()
    platform = StubTerminalPlatform(
        tmp_path / "audit-gap-workspace",
        runner,  # type: ignore[arg-type]
    )
    artifacts = ArtifactStore(tmp_path / "audit-gap-artifacts")
    history = TerminalCommandHistory(
        store.database, store=store, artifact_store=artifacts
    )
    service = ContainerTerminalService(
        store=store,
        tool_platform=platform,  # type: ignore[arg-type]
        command_history=history,
        operator_id=lambda: "operator-1",
    )
    started, attachment = await start_controllable_terminal(service, engagement)
    process = runner.processes[0]
    nonce = service._sessions[started.session_id].audit_nonce
    start_marker, end_marker = _command_markers("printf gap", nonce)

    def fail_persistence(**_kwargs):
        raise OSError("simulated durable storage failure")

    monkeypatch.setattr(history, "record_capture", fail_persistence)
    await process.emit(start_marker + b"result awaiting persistence" + end_marker)
    assert await asyncio.wait_for(service.next_event(attachment), timeout=1) == (
        ContainerTerminalOutput(1, b"result awaiting persistence")
    )
    for _attempt in range(50):
        events = await store.replay_operation_events(started.session_id)
        if any(event.event_type == "container_terminal.audit_gap" for event in events):
            break
        await asyncio.sleep(0.01)

    gaps = [
        event for event in events if event.event_type == "container_terminal.audit_gap"
    ]
    assert len(gaps) == 1
    assert (
        gaps[0].payload["command_sha256"] == hashlib.sha256(b"printf gap").hexdigest()
    )
    assert (await history.status(engagement.id)).audit_gap_count == 1
    assert history.spool_root is not None
    assert sorted(path.suffix for path in history.spool_root.iterdir()) == [
        ".json",
        ".raw",
    ]
    await service.close_attachment(attachment)


@pytest.mark.parametrize("fails_at", ["command_start", "output"])
async def test_a_full_disk_ends_the_terminal_and_records_the_audit_gap(
    tmp_path, monkeypatch, fails_at
):
    store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)
    history = TerminalCommandHistory(
        store.database,
        store=store,
        artifact_store=ArtifactStore(tmp_path / "disk-full-artifacts"),
    )
    service.bind_command_history(history)
    started, _attachment = await start_controllable_terminal(service, engagement)
    session = service._sessions[started.session_id]
    process = runner.processes[0]
    start_marker, _end = _command_markers("nmap -sV host", session.audit_nonce)

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    if fails_at == "output":
        await process.emit(start_marker + b"scanning")
        while session.parser.active_command is None:
            await asyncio.sleep(0.01)
        monkeypatch.setattr(terminal_history, "SPOOL_SYNC_INTERVAL_BYTES", 1)
    monkeypatch.setattr(terminal_history, "_write_spool_metadata", full)
    await process.emit(start_marker if fails_at == "command_start" else b"more")
    await asyncio.wait_for(session.finished.wait(), timeout=5)

    # Before, the container kept running while Stop and shutdown waited forever.
    await asyncio.wait_for(service.close(started.session_id), timeout=5)
    await asyncio.wait_for(service.shutdown(), timeout=5)
    assert process.closed == 1
    assert (await service.list_sessions(engagement.id)).sessions == []
    gaps = [
        event.payload
        for event in await store.replay_operation_events(started.session_id)
        if event.event_type == "container_terminal.audit_gap"
    ]
    assert [(gap["status"], gap["error"]) for gap in gaps] == [
        ("capture_failed", "OSError")
    ]
    assert gaps[0]["shell_sequence"] == ("2" if fails_at == "output" else None)
    assert (await history.status(engagement.id)).audit_gap_count == 1
    if fails_at == "output":
        # The spool stays, so the next start recovers what reached the disk.
        monkeypatch.undo()
        assert await history.recover_spools() == 1
        recovered = (await history.list(engagement.id)).records
        assert [record.command for record in recovered] == ["nmap -sV host"]


async def test_terminal_stream_strips_split_markers_and_persists_audited_result(
    tmp_path,
):
    nonce = "terminalstreamnonce123"
    command = "  printf 'history only'"
    start_marker, end_marker = _command_markers(command, nonce, exit_code=9)
    marker = start_marker + b"terminal-output-is-persisted" + end_marker
    malformed = b"\x1b]633;NebulaCommand;invalid;@@@;@@@\x07"
    output_secret = b"terminal-output-is-persisted"
    chunks = [
        marker[:8],
        marker[8:31],
        marker[31:] + malformed[:12],
        malformed[12:] + b"\r\nprompt$ ",
        b"",
    ]
    store, engagement, _policy, _runner, platform, service = await fixture(
        tmp_path,
        chunks=chunks,
        audit_nonce=nonce,
    )
    artifacts = ArtifactStore(tmp_path / "artifacts")
    workspace = WorkspaceService(
        store=store,
        artifact_store=artifacts,
        tool_platform=platform,  # type: ignore[arg-type]
        operator_id=lambda: "operator-1",
    )
    app = create_app(
        store,
        artifact_store=artifacts,
        auth_token="test-token",
        container_terminal_service=service,
        workspace_service=workspace,
    )
    headers = {"Authorization": "Bearer test-token"}

    async with TestClient(app) as client:
        preview = (
            await client.post(
                "/api/v1/container-terminal/preflight",
                headers=headers,
                json={"engagement_id": engagement.id},
            )
        ).json()
        started = (
            await client.post(
                "/api/v1/container-terminal/sessions",
                headers=headers,
                json={
                    "engagement_id": engagement.id,
                    "preview_token": preview["preview_token"],
                    "preview_fingerprint": preview["preview_fingerprint"],
                    "client_idempotency_key": "history-stream",
                },
            )
        ).json()
        encoded_token = base64.urlsafe_b64encode(b"test-token").decode().rstrip("=")
        protocols = [
            "nebula.container-terminal.v1",
            f"nebula.auth.{encoded_token}",
            f"nebula.ticket.{started['websocket_ticket']}",
        ]
        displayed = bytearray()
        async with client.websocket_connect(
            started["websocket_path"], subprotocols=protocols
        ) as socket:
            assert (await socket.receive_json())["type"] == "ready"
            while True:
                message = await socket.receive_json()
                if message["type"] == "output":
                    displayed.extend(base64.b64decode(message["data"]))
                    continue
                assert message == {
                    "type": "exit",
                    "exit_code": 7,
                    "outcome": "failed",
                    "error_code": "terminal_exit_nonzero",
                    "detail": "terminal container exited with status 7",
                }
                break

        assert bytes(displayed) == output_secret + malformed + b"\r\nprompt$ "
        history = await client.get(
            f"/api/v1/engagements/{engagement.id}/terminal/commands",
            headers=headers,
        )
        assert history.status_code == 200
        assert history.json()["total"] == 1
        record = history.json()["records"][0]
        assert record["engagement_id"] == engagement.id
        assert record["session_id"] == started["session_id"]
        assert record["operator_id"] == "operator-1"
        assert record["command"] == command
        assert record["cwd"] == "/workspace"
        assert record["exit_code"] == 9
        assert record["status"] == "completed"
        assert record["raw_output_available"] is True

    destination = tmp_path / "stream-project.nebula.zip"
    (
        await export_engagement(
            engagement_id=engagement.id,
            destination=destination,
            store=store,
            artifact_store=artifacts,
        )
    )
    with zipfile.ZipFile(destination) as archive:
        archived_payloads = [archive.read(name) for name in archive.namelist()]
    assert output_secret in archived_payloads
    assert any(command.encode() in payload for payload in archived_payloads)


needs_bash = pytest.mark.skipif(
    any(shutil.which(program) is None for program in ("bash", "base64", "tr")),
    reason="bash, base64, and tr are required for shell integration coverage",
)


def _audited_shell_environment(**changes: str) -> dict[str, str]:
    return {
        **os.environ,
        "HISTFILE": "/dev/null",
        "PS0": TERMINAL_PS0,
        "PROMPT_COMMAND": TERMINAL_PROMPT_COMMAND,
        "PS1": "",
        "TERM": "dumb",
        **changes,
    }


def _run_terminal_shell(script: bytes, *, cwd=None, **environment: str) -> bytes:
    """Type ``script`` into an audited bash that owns a terminal, as in Kali."""

    controller, terminal = pty.openpty()
    try:
        process = subprocess.Popen(
            ["bash", "--noprofile", "--norc", "-i"],
            stdin=terminal,
            stdout=terminal,
            stderr=terminal,
            cwd=cwd,
            env=_audited_shell_environment(**environment),
            start_new_session=True,
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
        )
    finally:
        os.close(terminal)
    output = bytearray()
    deadline = time.monotonic() + 30
    try:
        os.write(controller, script + b"exit\n")
        while time.monotonic() < deadline:
            if not select.select([controller], [], [], 0.1)[0]:
                continue
            try:
                data = os.read(controller, 65_536)
            except OSError as error:
                assert error.errno == errno.EIO
                break
            if not data:
                break
            output.extend(data)
        else:
            raise AssertionError(f"the shell did not exit: {bytes(output)!r}")
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(controller)
    return bytes(output)


def _audited_captures(output: bytes, *tools: str):
    parser = Osc633CommandParser(
        nonce=TERMINAL_AUDIT_PREVIEW_NONCE,
        policy_provider=lambda: TerminalRecordingPolicy(
            revision=7,
            effective_tools=frozenset(tools),
            runtime_image_digest="sha256:" + "a" * 64,
            manifest_sha256="b" * 64,
        ),
    )
    parsed = parser.feed(output)
    return parsed.captures, parsed.passthrough + parser.flush().passthrough


@needs_bash
def test_fixed_bash_prompt_hook_emits_completed_command_markers_only():
    captures, visible = _audited_captures(
        _run_terminal_shell(b"  printf 'shell-hook\\n'\nfalse\n")
    )

    assert [(record.command, record.exit_code) for record in captures] == [
        ("  printf 'shell-hook\\n'", 0),
        ("false", 1),
    ]
    assert b"NebulaCommand" not in visible


@needs_bash
def test_fixed_bash_prompt_starts_on_new_line_after_output_without_newline():
    _captures, visible = _audited_captures(
        _run_terminal_shell(b"printf 'response-without-newline'\n", PS1="bash-test# ")
    )

    # The terminal turns the shell's own line feed into CR LF.
    assert b"response-without-newline\r\r\nbash-test# " in visible


@needs_bash
def test_bash_debug_frames_cover_aliases_functions_and_executed_branches_only():
    captures, _visible = _audited_captures(
        _run_terminal_shell(
            b"alias scan=printf\n"
            b"false && scan skipped\n"
            b"scan 'alias-hit\\n'\n"
            b"scanfn() { printf 'function-hit\\n'; }\n"
            b"scanfn\n"
        ),
        "printf",
    )

    decisions = {
        capture.command: (capture.capture_decision, capture.matched_tools)
        for capture in captures
    }
    assert decisions["false && scan skipped"] == ("not_selected", ())
    assert decisions["scan 'alias-hit\\n'"] == ("selected_tool", ("printf",))
    assert decisions["scanfn"] == ("selected_tool", ("printf",))
    assert decisions["scanfn() { printf 'function-hit\\n'; }"] == (
        "not_selected",
        (),
    )


@needs_bash
def test_audit_markers_never_enter_the_operators_files_or_variables(tmp_path):
    files = {
        "substitution": ("x=$(uname); printf '%s' \"$x\" > substitution", b"Linux"),
        "loop": (
            "for i in 1 2; do uname; echo $i; done > loop",
            b"Linux\n1\nLinux\n2\n",
        ),
        "function": ("show() { uname; }; show > function", b"Linux\n"),
        "errors": ("show 2> errors >&2", b"Linux\n"),
        "background": (
            "true; { uname; echo done; } > background & wait",
            b"Linux\ndone\n",
        ),
    }
    (tmp_path / "bin").mkdir()
    program = tmp_path / "bin" / "uname"
    program.write_text("#!/bin/sh\necho Linux\n")
    program.chmod(0o755)
    captures, visible = _audited_captures(
        _run_terminal_shell(
            "".join(command + "\n" for command, _ in files.values()).encode(),
            cwd=tmp_path,
            PATH=f"{tmp_path / 'bin'}:{os.environ['PATH']}",
        ),
        "uname",
    )

    assert {name: (tmp_path / name).read_bytes() for name in files} == {
        name: expected for name, (_, expected) in files.items()
    }
    assert b"NebulaCommand" not in visible
    # The tool is recognised although none of its output reached the terminal.
    assert [capture.command for capture in captures] == [
        command for command, _ in files.values()
    ]
    assert {capture.matched_tools for capture in captures} == {("uname",)}


@needs_bash
def test_audit_markers_reach_the_terminal_while_the_shell_writes_to_a_file(tmp_path):
    captures, _visible = _audited_captures(
        _run_terminal_shell(
            b"exec > log\nprintf 'kept\\n'\nfalse\necho status=$?\n", cwd=tmp_path
        ),
        "printf",
    )

    assert (tmp_path / "log").read_bytes() == b"kept\nstatus=1\n"
    assert [
        (capture.command, capture.status, capture.exit_code) for capture in captures
    ] == [
        ("exec > log", "completed", 0),
        ("printf 'kept\\n'", "completed", 0),
        ("false", "completed", 1),
        ("echo status=$?", "completed", 0),
    ]


@needs_bash
def test_a_nested_shell_is_audited_and_leaves_the_outer_shell_clean(tmp_path):
    captures, visible = _audited_captures(
        _run_terminal_shell(
            b"bash --noprofile --norc -i\nx=$(uname)\n"
            b"printf '%s' \"$x\" > nested\nexit 3\nprintf outer > outer\n",
            cwd=tmp_path,
        ),
        "uname",
    )

    assert b"\x1b" not in (tmp_path / "nested").read_bytes()
    assert (tmp_path / "outer").read_bytes() == b"outer"
    assert next(c for c in captures if c.command == "x=$(uname)").matched_tools == (
        "uname",
    )
    assert captures[-1].command == "printf outer > outer"
    assert b"NebulaCommandExec" not in visible


@needs_bash
def test_the_audit_trap_keeps_exit_statuses_and_survives_errexit(tmp_path):
    captures, _visible = _audited_captures(
        _run_terminal_shell(
            b"exec > log\nfalse\necho a=$?\n(exit 4); echo b=$?\n"
            b"check() { false; echo c=$?; return 5; }\ncheck; echo d=$?\n"
            b"false || echo e=$?\nx=$(false; echo $?); echo f=$x\n"
            b"set -e\nfalse || true\necho alive\n",
            cwd=tmp_path,
        )
    )

    assert (tmp_path / "log").read_text().split() == [
        *("a=1", "b=4", "c=1", "d=5", "e=1", "f=1", "alive")
    ]
    assert next(c for c in captures if c.command == "false").exit_code == 1


@needs_bash
def test_a_shell_without_a_terminal_prints_no_marker_and_no_error():
    completed = subprocess.run(
        ["bash", "--noprofile", "--norc", "-i"],
        input=b'set -e\nx=$(echo value)\necho "[$x]"\nset +e\nfalse\necho status=$?\nexit 7\n',
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_audited_shell_environment(),
        start_new_session=True,
        check=False,
        timeout=20,
    )

    assert completed.stdout == b"[value]\nstatus=1\n"
    assert completed.returncode == 7
    assert b"NebulaCommandE" not in completed.stderr
    assert b"/dev/tty" not in completed.stderr


@async_test
async def test_large_workspace_terminal_readiness_does_not_scan(tmp_path, monkeypatch):
    _, engagement, _, _, platform, service = await fixture(tmp_path)
    with (platform.workspace / "large.bin").open("wb") as stream:
        stream.truncate(6 * 1024**3)
    for index in range(50_001):
        (platform.workspace / f"entry-{index}").touch()

    def no_walk(*args, **kwargs):
        raise AssertionError("terminal readiness must not walk the project")

    monkeypatch.setattr("os.walk", no_walk)
    capabilities = await service.capabilities(engagement.id)
    assert capabilities.ready and capabilities.workspace_max_entries is None
    preview = await service.preflight(
        ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    )
    assert preview.allowed


@async_test
async def test_cancelled_attach_releases_a_launching_session(tmp_path):
    store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)
    request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    preview = await service.preflight(request)
    started = await service.start(
        ContainerTerminalStartRequest(
            **request.model_dump(),
            preview_token=preview.preview_token,
            preview_fingerprint=preview.preview_fingerprint,
            client_idempotency_key="cancelled-launch",
        )
    )
    launching = asyncio.Event()
    original_open = runner.open_terminal

    async def slow_open(request, **kwargs):
        launching.set()
        await asyncio.sleep(3600)  # the WebSocket task is cancelled here
        return await original_open(request, **kwargs)

    runner.open_terminal = slow_open  # type: ignore[method-assign]
    attach_task = asyncio.create_task(
        service.attach(started.session_id, started.websocket_ticket)
    )
    await asyncio.wait_for(launching.wait(), timeout=1)
    attach_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attach_task

    # The slot is released instead of sitting in ``launching`` forever.
    assert started.session_id not in service._sessions
    assert await service.engagement_active(engagement.id) is False
    assert (await service.capacity()).active_sessions == 0
    assert runner.processes == []
    async with service.guard_workspace_operation(engagement.id):
        pass
    assert (await service.recover(engagement.id)).active is False
    events = await store.replay_operation_events(started.session_id)
    assert events[-1].event_type == "container_terminal.terminal"
    assert events[-1].payload["status"] == "failed"
    assert events[-1].payload["error_code"] == "launch_cancelled"

    # A fresh terminal for the same project starts immediately afterwards.
    runner.open_terminal = original_open  # type: ignore[method-assign]
    replacement, attachment = await start_controllable_terminal(
        service, engagement, idempotency_key="after-cancel"
    )
    assert replacement.session_id != started.session_id
    await service.close_attachment(attachment)


@async_test
async def test_idempotency_key_can_be_reused_after_the_session_finishes(tmp_path):
    _store, engagement, _runner, _platform, service = await continuity_fixture(tmp_path)
    request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    preview = await service.preflight(request)
    start_request = ContainerTerminalStartRequest(
        **request.model_dump(),
        preview_token=preview.preview_token,
        preview_fingerprint=preview.preview_fingerprint,
        client_idempotency_key="terminal-tab-1",
    )
    first = await service.start(start_request)
    # While the session is alive the same key still returns the same session.
    assert (await service.start(start_request)).session_id == first.session_id
    await service.close(first.session_id)

    # The tab's Retry re-posts the same key after the session died; that must
    # start a fresh session instead of answering 409 forever.
    retried = await service.start(start_request)
    assert retried.session_id != first.session_id
    assert (await service.capacity()).active_sessions == 1
    assert len(service._idempotency) == 1
    await service.close(retried.session_id)
    assert service._idempotency == {}


pytestmark = pytest.mark.anyio


@async_test
async def test_a_project_worker_sweeps_only_its_own_terminals(tmp_path):
    store, engagement, runner, platform, service = await continuity_fixture(tmp_path)
    other = await store.create(Engagement(name="Another project"))
    platform.cleanup_owned = "unset"
    await service.startup()
    assert platform.cleanup_owned is None  # One Core owns every terminal.

    started, attachment = await start_controllable_terminal(service, engagement)
    name = runner.requests[0][1]
    unmarked = f"nebula-terminal-{started.session_id.replace('-', '')}"
    recovered: list[str | None] = []

    class History:
        async def recover_spools(self, project_id=None):
            recovered.append(project_id)
            return 0

    async def owned_by(project_id):
        successor = ContainerTerminalService(
            store=store,
            tool_platform=platform,  # type: ignore[arg-type]
            command_history=History(),  # type: ignore[arg-type]
        )
        successor._recover_interrupted_events = _nothing  # type: ignore[method-assign]
        with execution_context(ProjectLease(project_id, "runtime-1", 1)):
            await successor.startup()
        return platform.cleanup_owned

    async def _nothing():
        return None

    mine = await owned_by(engagement.id)
    for owned in (name, f"{name}-egress", unmarked, f"{unmarked}-egress"):
        assert mine(owned)
    theirs = await owned_by(other.id)
    for foreign in (name, f"{name}-egress", unmarked, f"{unmarked}-egress"):
        assert not theirs(foreign)
    assert recovered == [engagement.id, other.id]
    await service.detach(attachment)
    await service.shutdown()


@pytest.mark.parametrize("entry", ["attach", "claim"])
@pytest.mark.parametrize("still_failing", [False, True])
@async_test
async def test_terminal_is_released_when_its_claim_is_not_saved(
    tmp_path, entry, still_failing
):
    store, engagement, _runner, _platform, service = await continuity_fixture(tmp_path)
    request = ContainerTerminalPreflightRequest(engagement_id=engagement.id)
    preview = await service.preflight(request)
    started = await service.start(
        ContainerTerminalStartRequest(
            **request.model_dump(),
            preview_token=preview.preview_token,
            preview_fingerprint=preview.preview_fingerprint,
            client_idempotency_key="unsaved-claim",
        )
    )
    save = service._event

    async def refuse(session, event_type, payload, *, key):
        if still_failing or key == "claimed":
            raise OSError("database unavailable")
        await save(session, event_type, payload, key=key)

    service._event = refuse  # type: ignore[method-assign]
    with pytest.raises(OSError, match="database unavailable"):
        await getattr(service, entry)(started.session_id, started.websocket_ticket)
    service._event = save  # type: ignore[method-assign]

    assert await service.engagement_active(engagement.id) is False
    if not still_failing:
        events = await store.replay_operation_events(started.session_id)
        assert events[-1].payload["error_code"] == "claim_unrecorded"
    _, attachment = await start_controllable_terminal(
        service, engagement, idempotency_key="unsaved-claim"
    )
    await service.detach(attachment)
    await service.shutdown()


@async_test
async def test_a_cancelled_close_still_records_how_the_terminal_ended(
    tmp_path, monkeypatch
):
    # The WebSocket cancels its input pump, which is inside the close, as soon
    # as the exit frame is sent and before the end record is saved.
    store, engagement, runner, _platform, service = await continuity_fixture(tmp_path)
    started, attachment = await start_controllable_terminal(service, engagement)
    saving, release = asyncio.Event(), asyncio.Event()
    record = service._event

    async def slow_record(session, event_type, payload, *, key):
        if key == "terminal":
            saving.set()
            await release.wait()
        await record(session, event_type, payload, key=key)

    monkeypatch.setattr(service, "_event", slow_record)
    closing = asyncio.create_task(service.close_attachment(attachment))
    await asyncio.wait_for(saving.wait(), timeout=5)
    closing.cancel()
    # The caller leaves at once, though the record is not saved yet.
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(closing, timeout=1)
    release.set()
    await service.shutdown()

    unsettled = await store.open_container_terminal_events()
    assert started.session_id not in {event.operation_id for event in unsettled}
