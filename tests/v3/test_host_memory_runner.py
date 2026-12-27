"""Host commands run only inside a protected memory-runner/v1 group.

The unit tests drive Core's admission, settlement and recovery against an
in-process fake runner. The kernel tests at the end run only when
``NEBULA_TEST_HOST_MEMORY_RUNNER_SOCKET`` names a disposable root runner
(``host_memory_runner.py``) whose client user is the test user.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
from functools import partial
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest

from nebula.v3 import automation_runtime, memory_recovery
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.automation_runtime import (
    AutomationRuntimeManager,
    AutomationRuntimeUnavailable,
    ContainerRuntimeSession,
    HostRuntimeSession,
    ManagedHostRuntimeSession,
    RunCommandRequest,
)
from nebula.v3.domain import (
    AutomationProjectPolicy,
    CommandExecution,
    Engagement,
    ScopePolicy,
)
from nebula.v3.host_memory_client import (
    HOST_RUNNER_PROFILE_ID,
    HostMemoryRunner,
    HostRunnerError,
    host_group_id,
)
from nebula.v3.host_memory_runner import (
    CGROUP_MOUNT,
    LOGIN_COMMAND,
    STAGE_SCRIPT,
    Runner,
    RunnerError,
    group_name,
    login_isolation_ruleset,
)
from nebula.v3.memory_budget import HostCommandSettingsUpdate, MemoryBudgetService
from nebula.v3.memory_policy import (
    GIB,
    MIB,
    MemoryAdministratorLimits,
    MemoryBudgetError,
    MemoryBudgetUpdate,
    MemoryEnforcementUnavailable,
    MemoryLimits,
    MemoryRunnerCapabilities,
    MemoryRunningUpdate,
)
from nebula.v3.memory_recovery import MemoryReconciler
from nebula.v3.memory_runtime import MemoryComputeController, PersistentMemoryJob
from nebula.v3.storage import NebulaStore
from nebula.v3.tool_failures import tool_failure
from nebula.v3.tools import ToolSpec

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize(
    "request_line",
    [
        b'{"op":"spawn","job_id":"gone","argv":["/bin/true"],"cwd":"/"}\n',
        b'{"op":"spawn","job_id":"gone","argv":[],"cwd":"/"}\n',
        b"[]\n",
    ],
)
def test_a_refused_spawn_closes_the_passed_descriptors(
    tmp_path, monkeypatch, request_line
):
    runner = Runner(
        root=tmp_path / "group",
        client_uid=os.getuid(),
        client_gid=os.getgid(),
        socket_path=tmp_path / "runner.sock",
        state=tmp_path / "state",
    )
    monkeypatch.setattr(runner, "authorize", lambda _connection: None)
    client, served = socket.socketpair()
    read_fd, write_fd = os.pipe()
    with client, os.fdopen(read_fd, "rb") as output:
        socket.send_fds(client, [request_line], [write_fd] * 3)
        os.close(write_fd)
        runner.handle(served)
        assert b'"ok":false' in client.recv(4096)
        # The pipe ends only when the runner holds no copy of its write end.
        os.set_blocking(read_fd, False)
        assert output.read() == b""


class FakeHostRunner:
    """Implements the client surface Core uses, backed by an in-memory group."""

    profile = None
    memory_profile_id = HOST_RUNNER_PROFILE_ID

    def __init__(self):
        self.groups: dict[str, dict] = {}
        self.removed: list[str] = []
        self.fail_create = False
        self.fail_remove = False
        self.total_limit = False
        self.totals: list[int] = []
        self.authority = "host-runner:" + "a" * 64

    def memory_fingerprint(self) -> str:
        return "b" * 64

    async def memory_identity(self) -> str:
        return self.authority

    async def available(self):
        return True, "fake runner"

    async def capabilities(self) -> MemoryRunnerCapabilities:
        return MemoryRunnerCapabilities(
            environment="local",
            profile_id=HOST_RUNNER_PROFILE_ID,
            kernel_enforced=True,
            protected_process_tree=True,
            explicit_swap=True,
            pressure_threshold=True,
            live_update=True,
            total_limit=self.total_limit,
            capacity_bytes=16 * GIB,
            detail="fake",
        )

    def _report(self, job_id: str) -> dict:
        group = self.groups[job_id]
        return {"job_id": job_id, "group_id": host_group_id(job_id), **group}

    async def create(
        self, job_id: str, limits: MemoryLimits, *, total_bytes: int | None = None
    ) -> dict:
        if self.fail_create:
            # The group may exist even though the response was lost.
            self.groups[job_id] = {}
            raise HostRunnerError("failed", "lost create response")
        self.groups[job_id] = {
            "max_bytes": limits.max_bytes,
            "swap_bytes": limits.swap_bytes,
            "high_bytes": limits.high_bytes,
            "current_bytes": 0,
            "peak_bytes": 0,
            "oom_kill_count": 0,
            "populated": False,
        }
        if total_bytes is None:
            return self._report(job_id)
        self.totals.append(total_bytes)
        return {**self._report(job_id), "total_max_bytes": total_bytes}

    async def limit_total(self, total_bytes: int) -> dict:
        self.totals.append(total_bytes)
        return {"total_max_bytes": total_bytes}

    async def observe(self, job_id: str):
        if job_id not in self.groups:
            return None
        return self._report(job_id)

    async def update(self, job_id: str, limits: MemoryLimits) -> dict:
        self.groups[job_id].update(
            max_bytes=limits.max_bytes,
            swap_bytes=limits.swap_bytes,
            high_bytes=limits.high_bytes,
        )
        return self._report(job_id)

    async def remove(self, job_id: str) -> dict:
        if self.fail_remove:
            raise HostRunnerError("unverified", "group still populated")
        self.removed.append(job_id)
        if job_id not in self.groups:
            return {
                "absent": True,
                "group_id": host_group_id(job_id),
                "group_empty": True,
            }
        report = self._report(job_id)
        del self.groups[job_id]
        report.update(group_empty=True, populated=False, current_bytes=0)
        return report


@pytest.fixture
async def budgets(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "NEBULA_HOST_MEMORY_RUNNER_SOCKET", str(tmp_path / "absent-runner.sock")
    )
    store = NebulaStore(tmp_path / "core.db")
    await store.create(Engagement(id="project", name="Synthetic host project"))
    admin = MemoryAdministratorLimits(
        capacity_bytes=16 * GIB,
        maximum_job_bytes=8 * GIB,
        maximum_aggregate_bytes=14 * GIB,
        minimum_reserve_bytes=2 * GIB,
    )
    service = MemoryBudgetService(store.database, administrator=lambda: admin)
    initial = await service.status()
    await service.save(
        MemoryBudgetUpdate(
            expected_revision=initial.revision,
            policy=initial.policy.model_copy(
                update={"default_job": MemoryLimits(max_bytes=256 * MIB)}
            ),
        ),
        actor_id="fixture",
    )
    controller = MemoryComputeController(service, tmp_path)
    try:
        yield store, controller
    finally:
        await store.database.dispose()


async def _open(controller, runner, job_id="session-a"):
    return await controller.open_host_job(
        runner,
        job_id=job_id,
        project_id="project",
        resource_kind="host_command_session",
        resource_id=job_id,
    )


async def test_host_job_verifies_limits_before_use_and_releases_after_empty_group(
    budgets,
):
    _store, controller = budgets
    runner = FakeHostRunner()
    handle = await _open(controller, runner)
    job = await controller.service.get_job("session-a")
    assert job.state == "running" and job.application_state == "verified"
    assert job.reserved_bytes == 256 * MIB
    assert job.launch_groups.group_id == host_group_id("session-a")
    assert job.launch_owner.runner_identity == runner.authority
    assert job.evidence.applied == MemoryLimits(max_bytes=256 * MIB)
    assert job.snapshot.profile_id == HOST_RUNNER_PROFILE_ID
    await handle.close()
    job = await controller.service.get_job("session-a")
    assert job.state == "finished" and job.outcome == "completed"
    assert job.reserved_bytes == 0 and job.evidence.group_empty
    assert runner.removed == ["session-a"]


async def test_kernel_oom_evidence_ends_the_worker_with_a_memory_outcome(budgets):
    _store, controller = budgets
    runner = FakeHostRunner()
    handle = await _open(controller, runner)
    runner.groups["session-a"].update(oom_kill_count=1, peak_bytes=256 * MIB)
    for _ in range(50):
        await asyncio.sleep(0.1)
        if (await controller.service.get_job("session-a")).state == "finished":
            break
    job = await controller.service.get_job("session-a")
    assert handle.ended
    assert job.outcome == "memory_limit_exceeded"
    assert job.evidence.oom_victim_confirmed and job.evidence.group_empty
    assert job.reserved_bytes == 0


async def test_lost_create_response_releases_only_after_verified_removal(budgets):
    _store, controller = budgets
    runner = FakeHostRunner()
    runner.fail_create = True
    with pytest.raises(MemoryEnforcementUnavailable, match="lost create"):
        await _open(controller, runner)
    job = await controller.service.get_job("session-a")
    assert runner.removed == ["session-a"] and "session-a" not in runner.groups
    assert job.reserved_bytes == 0 and job.state == "finished"


async def test_unverified_cleanup_keeps_capacity_charged(budgets):
    _store, controller = budgets
    runner = FakeHostRunner()
    handle = await _open(controller, runner)
    runner.fail_remove = True
    with pytest.raises(MemoryEnforcementUnavailable, match="still populated"):
        await handle.close()
    job = await controller.service.get_job("session-a")
    assert job.state == "uncertain" and job.reserved_bytes == 256 * MIB


async def test_dead_owner_group_is_removed_before_capacity_is_released(
    budgets, monkeypatch
):
    _store, controller = budgets
    runner = FakeHostRunner()
    handle = await _open(controller, runner)
    handle.monitor.cancel()
    monkeypatch.setattr(memory_recovery, "launch_owner_ended", lambda *_: True)

    async def resolve(job):
        assert job.snapshot.profile_id == HOST_RUNNER_PROFILE_ID
        return runner

    reconciler = MemoryReconciler(controller.service, resolve)
    assert await reconciler.once() == ["session-a"]
    job = await controller.service.get_job("session-a")
    assert job.state == "finished" and job.outcome == "worker_lost"
    assert job.evidence.group_empty and job.reserved_bytes == 0
    assert runner.removed == ["session-a"]


async def test_dead_owner_cleanup_waits_for_the_original_runner_authority(
    budgets, monkeypatch
):
    _store, controller = budgets
    runner = FakeHostRunner()
    handle = await _open(controller, runner)
    handle.monitor.cancel()
    monkeypatch.setattr(memory_recovery, "launch_owner_ended", lambda *_: True)
    runner.authority = "host-runner:" + "c" * 64

    async def resolve(_job):
        return runner

    assert await MemoryReconciler(controller.service, resolve).once() == []
    job = await controller.service.get_job("session-a")
    assert job.reserved_bytes == 256 * MIB and runner.removed == []


async def test_running_limit_change_is_read_back_from_the_host_group(budgets):
    _store, controller = budgets
    runner = FakeHostRunner()
    handle = await _open(controller, runner)
    handle.monitor.cancel()
    job = await controller.service.get_job("session-a")
    raised = MemoryLimits(max_bytes=512 * MIB, high_bytes=384 * MIB)
    updated = await controller.apply_running(
        "session-a",
        # Adding a pressure threshold can throttle the job, so it needs consent.
        MemoryRunningUpdate(
            expected_revision=job.revision,
            limits=raised,
            acknowledge_possible_termination=True,
        ),
        "fixture",
    )
    assert updated.evidence.applied == raised
    assert runner.groups["session-a"]["max_bytes"] == 512 * MIB


async def test_host_session_without_runner_is_held_and_names_the_service(
    budgets, tmp_path
):
    store, controller = budgets
    await store.create(
        AutomationProjectPolicy(
            id=str(uuid5(NAMESPACE_URL, "nebula:automation-policy:project")),
            engagement_id="project",
            execution_mode="host",
            host_access_acknowledged=True,
        )
    )
    manager = AutomationRuntimeManager(
        store=store,
        artifact_store=ArtifactStore(tmp_path / "artifacts"),
        data_root=tmp_path,
        workspace_resolver=lambda _: tmp_path,
        runtime_image="registry.invalid/nebula-automation@sha256:" + "a" * 64,
    )
    manager.memory_compute = controller
    with pytest.raises(MemoryEnforcementUnavailable, match="nebula-memory-runner"):
        await manager._get_or_create_session(
            engagement_id="project", owner_kind="chat", owner_id="chat"
        )
    jobs = await controller.service.list_jobs()
    assert [job.state for job in jobs] == ["blocked"]


async def test_missing_runner_reports_unsupported_local_capability(tmp_path):
    capability = await HostMemoryRunner(tmp_path / "absent.sock").capabilities()
    assert capability.environment == "local"
    assert not capability.kernel_enforced and not capability.protected_process_tree
    assert "nebula-memory-runner" in capability.detail


def test_runner_group_names_match_core_launch_group_identity():
    assert group_name("session-a") == host_group_id("session-a")
    assert len(host_group_id("session-a")) == 64


def test_login_isolation_rejects_job_connections_to_local_sshd():
    jobs = (
        CGROUP_MOUNT
        / "system.slice/system-nebula\\x2dmemory\\x2drunner.slice"
        / "nebula-memory-runner@sim.service/jobs"
    )
    ruleset = login_isolation_ruleset("nebula_memory_runner_1000", jobs, [22, 2222])
    assert ruleset.startswith(
        "table inet nebula_memory_runner_1000 {}\n"
        "delete table inet nebula_memory_runner_1000\n"
    )
    assert (
        'oifname "lo" tcp dport { 22, 2222 } socket cgroupv2 level 4 '
        '"system.slice/system-nebula\\x2dmemory\\x2drunner.slice/'
        'nebula-memory-runner@sim.service/jobs" reject with tcp reset'
    ) in ruleset
    with pytest.raises(RunnerError):
        login_isolation_ruleset("t", CGROUP_MOUNT / 'bad"name/jobs', [22])


@pytest.mark.parametrize(
    "request_fields",
    [
        {"max_bytes": 1, "swap_bytes": 0},
        {"max_bytes": 64 * MIB, "swap_bytes": -1},
        {"max_bytes": 64 * MIB, "swap_bytes": 0, "high_bytes": 128 * MIB},
        {"max_bytes": "64", "swap_bytes": 0},
    ],
)
def test_runner_rejects_unbounded_or_inconsistent_limits(request_fields):
    with pytest.raises(RunnerError):
        Runner._limits(request_fields)


# -- kernel tests against a disposable root runner -------------------------

REAL_SOCKET = os.environ.get("NEBULA_TEST_HOST_MEMORY_RUNNER_SOCKET")
real = pytest.mark.skipif(
    not REAL_SOCKET, reason="set NEBULA_TEST_HOST_MEMORY_RUNNER_SOCKET to a runner"
)


async def _admitted_run(session, process_id: str, command: str) -> tuple[int, str]:
    await session.admit(process_id, execution_id=process_id, labels={})
    result = await _run(session, command, process_id)
    session.settle_after_exit(process_id)
    return result


async def _until_finished(controller, job_id: str, seconds: float = 10) -> None:
    for _ in range(int(seconds * 10)):
        if (await controller.service.get_job(job_id)).state == "finished":
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{job_id} still holds its reservation")


async def _run(session, command: str, process_id: str = "p") -> tuple[int, str]:
    process = await session.run(process_id, command, ".")
    # wait() releases pipes a detached descendant still holds, as Core does.
    code = await process.wait()
    output = await process.stdout.read()
    error = await process.stderr.read()
    return code, (output + error).decode()


async def _real_host_session(budgets, tmp_path, monkeypatch):
    monkeypatch.setenv("NEBULA_HOST_MEMORY_RUNNER_SOCKET", REAL_SOCKET)
    store, controller = budgets
    await store.create(
        AutomationProjectPolicy(
            id=str(uuid5(NAMESPACE_URL, "nebula:automation-policy:project")),
            engagement_id="project",
            execution_mode="host",
            host_access_acknowledged=True,
        )
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    manager = AutomationRuntimeManager(
        store=store,
        artifact_store=ArtifactStore(tmp_path / "artifacts"),
        data_root=tmp_path,
        workspace_resolver=lambda _: workspace,
        runtime_image="registry.invalid/nebula-automation@sha256:" + "a" * 64,
    )
    manager.memory_compute = controller
    managed = await manager._get_or_create_session(
        engagement_id="project", owner_kind="chat", owner_id="chat"
    )
    session = managed.backend
    assert isinstance(session, ManagedHostRuntimeSession)
    return manager, managed, session, workspace


@real
async def test_real_host_session_contains_commands_and_releases_after_removal(
    budgets, tmp_path, monkeypatch
):
    _store, controller = budgets
    manager, managed, session, workspace = await _real_host_session(
        budgets, tmp_path, monkeypatch
    )

    code, output = await _admitted_run(
        session, "a", "echo hi > made.txt; cat /proc/self/cgroup"
    )
    assert code == 0 and output.strip().endswith(host_group_id("command-a"))
    assert (workspace / "made.txt").read_text() == "hi\n"
    await _until_finished(controller, "command-a")

    code, output = await _admitted_run(
        session,
        "b",
        "echo $$ > /sys/fs/cgroup/cgroup.procs || echo moved-denied; "
        "sudo -n true 2>/dev/null || echo sudo-denied; "
        "grep -E '^(NoNewPrivs|CapEff)' /proc/self/status",
    )
    assert "moved-denied" in output and "sudo-denied" in output
    assert "NoNewPrivs:\t1" in output and "CapEff:\t0000000000000000" in output

    # A detached process keeps its command's reservation after the command exits.
    code, output = await _admitted_run(
        session, "c", "(setsid sleep 300 &); echo detached"
    )
    assert code == 0 and "detached" in output
    await asyncio.sleep(1)
    job = await controller.service.get_job("command-c")
    assert job.state == "running" and job.reserved_bytes == 256 * MIB
    assert job.labels["detached"] is True

    await manager.close_session(managed.entity.id)
    job = await controller.service.get_job("command-c")
    assert job.state == "finished" and job.outcome == "completed"
    assert job.reserved_bytes == 0 and job.evidence.group_empty


SSH_PROBE = (
    'python3 -c "import socket; s = socket.socket(); '
    "print('ssh-reached' if s.connect_ex(('127.0.0.1', 22)) == 0 else 'ssh-refused')\""
)


@real
async def test_real_command_cannot_start_work_through_local_sshd_or_outside_tmux(
    budgets, tmp_path, monkeypatch
):
    import shutil
    import subprocess

    manager, managed, session, _workspace = await _real_host_session(
        budgets, tmp_path, monkeypatch
    )
    outside = subprocess.run(
        ["sh", "-c", SSH_PROBE], capture_output=True, text=True
    ).stdout
    tmux = shutil.which("tmux")
    server = f"nebula-test-{os.getpid()}"
    if tmux:
        subprocess.run(
            [tmux, "-L", server, "new-session", "-d", "sleep 60"], check=True
        )
    try:
        _code, output = await _admitted_run(
            session,
            "a",
            f"{SSH_PROBE}; tmux -L {server} list-sessions >/dev/null 2>&1 "
            "&& echo tmux-reached || echo tmux-hidden",
        )
    finally:
        if tmux:
            subprocess.run([tmux, "-L", server, "kill-server"], check=False)
        await manager.close_session(managed.entity.id)
    if "ssh-reached" in outside:
        assert "ssh-refused" in output
    if tmux:
        assert "tmux-hidden" in output


@real
async def test_real_oversized_command_has_kernel_oom_evidence(budgets, tmp_path):
    _store, controller = budgets
    runner = HostMemoryRunner(Path(REAL_SOCKET))
    handle = await _open(controller, runner, job_id="session-oom")
    process = await runner.spawn(
        "session-oom",
        ["/usr/bin/python3", "-c", "b = bytearray(600 * 2**20)"],
        str(tmp_path),
        {"PATH": "/usr/bin:/bin"},
    )
    assert await process.wait() == 137
    await process.close()
    for _ in range(50):
        await asyncio.sleep(0.1)
        if (await controller.service.get_job("session-oom")).state == "finished":
            break
    job = await controller.service.get_job("session-oom")
    assert handle.ended and job.outcome == "memory_limit_exceeded"
    assert job.evidence.oom_victim_confirmed and job.reserved_bytes == 0
    assert await runner.observe("session-oom") is None


def test_linux_deb_ships_the_runner_and_its_per_user_unit():
    import json

    root = Path(__file__).resolve().parents[2]
    deb = json.loads((root / "ui/src-tauri/tauri.conf.json").read_text())["bundle"][
        "linux"
    ]["deb"]
    files = deb["files"]
    script = "/usr/lib/nebula/memory-runner/host_memory_runner.py"
    unit_path = "/usr/lib/systemd/system/nebula-memory-runner@.service"
    assert files[script] == "../../src/nebula/v3/host_memory_runner.py"
    unit = (root / "ui/src-tauri" / files[unit_path]).resolve().read_text()
    assert f"/usr/bin/python3 -I {script} --client-user %i" in unit
    assert "--socket /run/nebula-memory-runner/%i.sock" in unit
    assert "Delegate=memory pids" in unit and "KillMode=control-group" in unit
    assert "ProtectHome" not in unit and "ProtectSystem" not in unit
    assert {"python3 (>= 3.9)", "util-linux"} <= set(deb["depends"])


@real
async def test_real_burst_of_parallel_commands_all_admit(budgets, tmp_path):
    """Parallel spawns once raced the privilege check and overflowed the backlog."""
    _store, controller = budgets
    runner = HostMemoryRunner(Path(REAL_SOCKET))
    handle = await _open(controller, runner, job_id="session-burst")
    try:

        async def one():
            process = await runner.spawn(
                "session-burst", ["/bin/true"], str(tmp_path), {"PATH": "/usr/bin:/bin"}
            )
            code = await process.wait()
            await process.close()
            return code

        assert await asyncio.gather(*(one() for _ in range(200))) == [0] * 200
    finally:
        await handle.close()
    job = await controller.service.get_job("session-burst")
    assert job.state == "finished" and job.reserved_bytes == 0


# -- Core-wide Host command queue (docs/design/host-command-queue.md) --------


@pytest.fixture
async def host_queue(budgets, monkeypatch):
    store, controller = budgets
    await store.create(
        AutomationProjectPolicy(
            id=str(uuid5(NAMESPACE_URL, "nebula:automation-policy:project")),
            engagement_id="project",
            execution_mode="host",
            host_access_acknowledged=True,
        )
    )
    runner = FakeHostRunner()
    monkeypatch.setattr(HostMemoryRunner, "from_environment", lambda: runner)
    return store, controller, runner


async def _limit(controller, running_at_once: int):
    current = await controller.service.host_command_settings()
    return await controller.service.save_host_command_settings(
        HostCommandSettingsUpdate(
            expected_revision=current.revision, running_at_once=running_at_once
        ),
        actor_id="fixture",
    )


def _host_manager(store, controller, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    manager = AutomationRuntimeManager(
        store=store,
        artifact_store=ArtifactStore(tmp_path / "artifacts"),
        data_root=tmp_path,
        workspace_resolver=lambda _: workspace,
        runtime_image="registry.invalid/nebula-automation@sha256:" + "a" * 64,
    )
    manager.memory_compute = controller
    return manager


async def _host_session(manager, owner):
    return (
        await manager._get_or_create_session(
            engagement_id="project", owner_kind="chat", owner_id=owner
        )
    ).backend


async def _queued(controller, job_id):
    for _ in range(50):
        await asyncio.sleep(0.05)
        try:
            if (await controller.service.get_job(job_id)).state == "queued":
                return
        except Exception:
            continue
    raise AssertionError(f"{job_id} never queued")


async def test_host_session_reserves_nothing_until_a_command_is_admitted(
    host_queue, tmp_path
):
    store, controller, _runner = host_queue
    manager = _host_manager(store, controller, tmp_path)
    await _host_session(manager, "chat-a")
    assert await controller.service.list_jobs() == []
    await manager.shutdown()


async def test_running_at_once_limit_queues_and_admits_as_slots_free(
    host_queue, tmp_path
):
    store, controller, runner = host_queue
    await _limit(controller, 1)
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat-a")
    first = await session.admit("a", execution_id="a", labels={"command": "make"})
    positions = []

    async def report(position):
        positions.append((position.position, position.running, position.limit))

    waiting = asyncio.create_task(
        session.admit("b", execution_id="b", labels={}, on_queued=report)
    )
    await _queued(controller, "command-b")
    view = await controller.service.host_command_view()
    assert [item.job_id for item in view.running] == ["command-a"]
    assert [(item.job_id, item.position) for item in view.queued] == [("command-b", 1)]
    assert view.running[0].command == "make"
    session.settle_after_exit("a")
    second = await asyncio.wait_for(waiting, timeout=5)
    assert first.ended and not second.ended
    assert positions[0] == (1, 1, 1)
    assert (await controller.service.get_job("command-a")).reserved_bytes == 0
    await manager.shutdown()
    assert runner.groups == {}


async def test_fair_order_admits_the_project_with_fewer_running_first(budgets):
    store, controller = budgets
    await store.create(Engagement(id="other", name="Other synthetic project"))
    await _limit(controller, 2)
    runner = FakeHostRunner()
    busy = await controller.open_host_job(
        runner,
        job_id="command-busy",
        project_id="project",
        resource_kind="host_command",
        resource_id="busy",
    )
    capability = await runner.capabilities()
    for job_id, project in (("command-older", "project"), ("command-newer", "other")):
        await controller.service.create_job(
            job_id,
            project_id=project,
            resource_kind="host_command",
            resource_id=job_id,
            capabilities=capability,
        )
        await asyncio.sleep(0.01)
    view = await controller.service.host_command_view()
    assert [item.job_id for item in view.queued] == ["command-newer", "command-older"]
    # The older command from the busy project may not jump the line.
    older = await controller.service.reserve("command-older", capability)
    assert older.state == "queued" and "1 Host command(s) ahead" in older.detail
    newer = await controller.service.reserve("command-newer", capability)
    assert newer.state == "reserved"
    await busy.close()


async def _command(controller, runner, name, project="project"):
    return await controller.open_host_job(
        runner,
        job_id="command-" + name,
        project_id=project,
        resource_kind="host_command",
        resource_id=name,
        labels={},
    )


async def _budget(controller, aggregate_bytes):
    current = await controller.service.status()
    await controller.service.save(
        MemoryBudgetUpdate(
            expected_revision=current.revision,
            policy=current.policy.model_copy(
                update={"aggregate_bytes": aggregate_bytes}
            ),
        ),
        actor_id="fixture",
    )


@pytest.mark.parametrize("total_limit", [True, False])
async def test_commands_hold_a_small_start_only_under_a_total_limit(
    budgets, monkeypatch, total_limit
):
    _store, controller = budgets
    monkeypatch.setenv("NEBULA_HOST_COMMAND_START_MIB", "64")
    await _budget(controller, 512 * MIB)  # two full 256 MiB limits
    runner = FakeHostRunner()
    runner.total_limit = total_limit
    opened = [await _command(controller, runner, str(index)) for index in range(2)]
    third = asyncio.create_task(_command(controller, runner, "2"))
    if not total_limit:
        await _queued(controller, "command-2")
        assert runner.totals == []
        await opened.pop().close()
    opened.append(await asyncio.wait_for(third, timeout=5))
    if total_limit:
        assert runner.totals == [512 * MIB] * 3
        assert (await controller.service.status()).reserved_bytes == 3 * 64 * MIB
        assert runner.groups["command-2"]["max_bytes"] == 256 * MIB
        # A command that grew counts at its use, so the next one waits.
        for name in ("0", "1"):
            runner.groups["command-" + name]["current_bytes"] = 224 * MIB
        for _ in range(40):
            await asyncio.sleep(0.05)
            if (await controller.service.status()).reserved_bytes == 512 * MIB:
                break
        fourth = asyncio.create_task(_command(controller, runner, "3"))
        await _queued(controller, "command-3")
        await opened.pop(0).close()
        opened.append(await asyncio.wait_for(fourth, timeout=5))
    for job in opened:
        await job.close()


async def test_a_command_without_a_recent_sample_counts_in_full(budgets, monkeypatch):
    from datetime import timedelta

    from nebula.v3.database import MemoryJobRow
    from nebula.v3.domain import utc_now

    store, controller = budgets
    monkeypatch.setenv("NEBULA_HOST_COMMAND_START_MIB", "64")
    runner = FakeHostRunner()
    runner.total_limit = True
    job = await _command(controller, runner, "a")
    job.monitor.cancel()
    assert (await controller.service.status()).reserved_bytes == 64 * MIB
    async with store.database.session() as session:
        row = await session.get(MemoryJobRow, "command-a")
        old = (utc_now() - timedelta(minutes=1)).isoformat()
        row.evidence = {**row.evidence, "observed_at": old}
    assert (await controller.service.status()).reserved_bytes == 256 * MIB
    # Lowering a limit is not refused for memory the command never reserved.
    current = await controller.service.get_job("command-a")
    pending = await controller.service.request_running_update(
        "command-a",
        MemoryRunningUpdate(
            expected_revision=current.revision,
            limits=MemoryLimits(max_bytes=128 * MIB),
            acknowledge_possible_termination=True,
        ),
        await runner.capabilities(),
        actor_id="fixture",
    )
    assert pending.reserved_bytes == 64 * MIB
    await job.close()


async def test_waiting_commands_start_together_and_one_failure_stays_its_own(budgets):
    from nebula.v3.database import MemoryJobRow

    store, controller = budgets
    await _limit(controller, 1)
    runner = FakeHostRunner()
    first = await _command(controller, runner, "first")
    waiting = {
        name: asyncio.create_task(_command(controller, runner, name))
        for name in ("lost", "a", "b", "c")
    }
    for name in waiting:
        await _queued(controller, "command-" + name)
    async with store.database.session() as session:
        await session.delete(await session.get(MemoryJobRow, "command-lost"))
    with pytest.raises(MemoryBudgetError):
        await asyncio.wait_for(waiting.pop("lost"), timeout=5)
    await _limit(controller, 4)
    started = [await asyncio.wait_for(task, timeout=5) for task in waiting.values()]
    assert (await controller.service.host_command_view()).running_count == 4
    for job in (first, *started):
        await job.close()


async def test_a_command_stopped_while_it_is_admitted_holds_nothing(
    budgets, monkeypatch
):
    _store, controller = budgets
    await _limit(controller, 1)
    runner = FakeHostRunner()
    first = await _command(controller, runner, "first")
    task = asyncio.create_task(_command(controller, runner, "second"))
    await _queued(controller, "command-second")
    service, read = controller.service, controller.service.get_job
    admitted = asyncio.Event()

    async def read_then_admit(job_id):
        job = await read(job_id)
        if job_id == "command-second" and not admitted.is_set():
            admitted.set()
            await first.close()
            owner = (await read("command-first")).launch_owner
            assert owner is not None
            capability = await runner.capabilities()
            done, _ = await service.admit_host_commands(
                {
                    "command-second": (
                        owner.model_copy(update={"runner_identity": None}),
                        capability,
                    )
                }
            )
            assert list(done) == ["command-second"]
        return job

    monkeypatch.setattr(service, "get_job", read_then_admit)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert admitted.is_set()
    settled = await read("command-second")
    assert settled.state == "finished" and settled.reserved_bytes == 0


async def test_another_workers_waiting_command_keeps_its_slot_free(budgets):
    store, controller = budgets
    await store.create(Engagement(id="other", name="Other synthetic project"))
    await _limit(controller, 2)
    runner = FakeHostRunner()
    capability = await runner.capabilities()
    await controller.service.create_job(
        "command-elsewhere",
        project_id="other",
        resource_kind="host_command",
        resource_id="elsewhere",
        capabilities=capability,
    )
    mine = await asyncio.wait_for(_command(controller, runner, "mine"), timeout=5)
    waiting = asyncio.create_task(_command(controller, runner, "more"))
    await _queued(controller, "command-more")
    await asyncio.sleep(0.7)
    assert not waiting.done()
    elsewhere = await controller.service.reserve("command-elsewhere", capability)
    assert elsewhere.state == "reserved"
    await mine.close()
    await (await asyncio.wait_for(waiting, timeout=5)).close()


async def test_the_total_limit_leaves_out_what_containers_hold(budgets, monkeypatch):
    from nebula.v3 import host_memory_client

    _store, controller = budgets
    await _budget(controller, 1024 * MIB)
    runner = FakeHostRunner()
    runner.total_limit = True
    job = await _command(controller, runner, "a")
    assert runner.totals == [1024 * MIB]
    capability = await runner.capabilities()
    await controller.service.create_job(
        "container",
        project_id="project",
        resource_kind="notebook",
        resource_id="notebook",
        capabilities=capability.model_copy(
            update={"profile_id": "container", "total_limit": False}
        ),
    )
    container = await controller.service.reserve(
        "container", capability.model_copy(update={"profile_id": "container"})
    )
    assert container.state == "reserved"
    monkeypatch.setattr(
        host_memory_client.HostMemoryRunner, "from_environment", lambda: runner
    )
    await controller.fit_host_commands()
    assert runner.totals[-1] == 1024 * MIB - container.reserved_bytes
    await job.close()


async def test_a_stopped_or_failing_queue_tells_every_waiting_command(
    budgets, monkeypatch
):
    from nebula.v3 import memory_runtime

    _store, controller = budgets
    monkeypatch.setattr(memory_runtime, "QUEUE_POLL_SECONDS", 0.01)
    await _limit(controller, 1)
    runner = FakeHostRunner()
    first = await _command(controller, runner, "first")
    waiting = asyncio.create_task(_command(controller, runner, "a"))
    await _queued(controller, "command-a")
    await asyncio.sleep(0.05)
    controller._queue_dispatcher.cancel()
    with pytest.raises(MemoryEnforcementUnavailable, match="run it again"):
        await asyncio.wait_for(waiting, timeout=5)

    async def unreadable(_waiting):
        raise OSError("synthetic database loss")

    waiting = asyncio.create_task(_command(controller, runner, "b"))
    await _queued(controller, "command-b")
    monkeypatch.setattr(controller.service, "host_command_places", unreadable)
    with pytest.raises(OSError, match="synthetic"):
        await asyncio.wait_for(waiting, timeout=5)
    settled = await controller.service.get_job("command-b")
    assert settled.state == "finished"
    await first.close()


async def test_a_runner_that_lost_its_total_limit_starts_nothing(budgets, monkeypatch):
    _store, controller = budgets
    monkeypatch.setenv("NEBULA_HOST_COMMAND_START_MIB", "64")
    runner = FakeHostRunner()
    runner.total_limit = True
    create = runner.create

    async def older(job_id, limits, *, total_bytes=None):
        return await create(job_id, limits)

    monkeypatch.setattr(runner, "create", older)
    with pytest.raises(MemoryEnforcementUnavailable, match="no longer limits"):
        await _command(controller, runner, "a")
    settled = await controller.service.get_job("command-a")
    assert settled.state == "finished" and runner.groups == {}


async def test_a_kill_by_the_total_limit_says_so(budgets):
    _store, controller = budgets
    runner = FakeHostRunner()
    job = await _command(controller, runner, "a")
    runner.groups["command-a"].update(oom_kill_count=1, oom_count=0)
    await job.close()
    settled = await controller.service.get_job("command-a")
    assert settled.outcome == "memory_limit_exceeded"
    assert "within its own limit" in settled.evidence.detail


def test_the_runner_total_never_drops_below_what_it_cannot_reclaim(tmp_path):
    runner = Runner(
        root=tmp_path,
        client_uid=os.getuid(),
        client_gid=os.getgid(),
        socket_path=tmp_path / "runner.sock",
        state=tmp_path / "state",
    )
    runner.jobs.mkdir()
    (runner.jobs / "memory.max").write_text("max\n")
    (runner.jobs / "memory.current").write_text(f"{900 * MIB}\n")
    (runner.jobs / "memory.stat").write_text(
        f"anon {500 * MIB}\nactive_file {300 * MIB}\ninactive_file {100 * MIB}\n"
    )
    assert runner._limit_total(800 * MIB) == 800 * MIB
    assert runner._limit_total(256 * MIB) == 564 * MIB
    # Use that has since reached the limit never raises it past the budget.
    (runner.jobs / "memory.current").write_text(f"{964 * MIB}\n")
    assert runner._limit_total(256 * MIB) == 564 * MIB
    assert runner.limit_total({"total_bytes": 600 * MIB}) == {
        "total_max_bytes": 600 * MIB
    }
    with pytest.raises(RunnerError, match="total_bytes"):
        runner.create(
            {"job_id": "a", "max_bytes": 64 * MIB, "swap_bytes": 0, "total_bytes": 1}
        )


async def test_stale_queued_rows_are_skipped_and_reaped(budgets):
    from datetime import timedelta

    from nebula.v3.database import MemoryJobRow
    from nebula.v3.domain import utc_now

    store, controller = budgets
    capability = await FakeHostRunner().capabilities()
    for job_id in ("command-dead", "command-live"):
        await controller.service.create_job(
            job_id,
            project_id="project",
            resource_kind="host_command",
            resource_id=job_id,
            capabilities=capability,
        )
    async with store.database.session() as session:
        row = await session.get(MemoryJobRow, "command-dead")
        row.updated_at = utc_now() - timedelta(minutes=5)
    view = await controller.service.host_command_view()
    assert [item.job_id for item in view.queued] == ["command-live"]
    assert await controller.service.cancel_stale_queued() == ["command-dead"]
    dead = await controller.service.get_job("command-dead")
    assert dead.state == "finished" and dead.outcome == "cancelled"


async def test_operator_cancel_of_a_queued_command_stops_its_wait(host_queue, tmp_path):
    from nebula.v3.memory_runtime import HostCommandCancelled

    store, controller, _runner = host_queue
    await _limit(controller, 1)
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat-a")
    await session.admit("a", execution_id="a", labels={})
    waiting = asyncio.create_task(session.admit("b", execution_id="b", labels={}))
    await _queued(controller, "command-b")
    cancelled = await controller.service.request_host_command_cancel(
        "command-b", actor_id="operator"
    )
    assert cancelled.state == "finished" and cancelled.outcome == "cancelled"
    with pytest.raises(HostCommandCancelled, match="never started"):
        await asyncio.wait_for(waiting, timeout=5)
    await manager.shutdown()


async def test_cancel_api_stops_a_running_command_by_removing_its_group(
    host_queue, tmp_path
):
    from nebula.v3.memory_api import MemoryApi

    store, controller, runner = host_queue
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat-a")
    await session.admit("a", execution_id="a", labels={})
    api = object.__new__(MemoryApi)
    api.service, api.host_runner = controller.service, runner
    item = await api.cancel_host_command("command-a", "operator")
    assert item.cancel_requested and runner.removed == ["command-a"]
    assert await session.cancel_requested("a")
    await manager.shutdown()


async def test_detached_processes_keep_the_reservation_until_the_group_empties(
    host_queue, tmp_path, monkeypatch
):
    store, controller, runner = host_queue
    await _limit(controller, 1)
    monkeypatch.setattr(ManagedHostRuntimeSession, "DETACHED_CHECK_SECONDS", 0.05)
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat-a")
    await session.admit("a", execution_id="a", labels={})
    runner.groups["command-a"]["populated"] = True  # `nohup server &` outlived it
    session.settle_after_exit("a")
    await asyncio.sleep(0.2)
    job = await controller.service.get_job("command-a")
    assert job.state == "running" and job.labels["detached"] is True
    # It keeps its memory but gives up its slot.
    view = await controller.service.host_command_view()
    assert view.running_count == 0 and view.running[0].held_bytes > 0
    await asyncio.wait_for(session.admit("b", execution_id="b", labels={}), timeout=5)
    runner.groups["command-a"]["populated"] = False
    for _ in range(40):
        await asyncio.sleep(0.05)
        if (await controller.service.get_job("command-a")).state == "finished":
            break
    job = await controller.service.get_job("command-a")
    assert job.state == "finished" and job.reserved_bytes == 0
    await manager.shutdown()


async def test_unreadable_group_keeps_the_reservation(
    host_queue, tmp_path, monkeypatch
):
    store, controller, runner = host_queue
    monkeypatch.setattr(ManagedHostRuntimeSession, "DETACHED_CHECK_SECONDS", 0.05)
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat-a")
    await session.admit("a", execution_id="a", labels={})

    async def unreadable(_job_id):
        raise HostRunnerError("failed", "runner restarting")

    runner.observe = unreadable
    session.settle_after_exit("a")
    await asyncio.sleep(0.2)
    job = await controller.service.get_job("command-a")
    assert job.state == "running" and not (job.labels or {}).get("detached")
    await manager.shutdown()


async def test_host_command_settings_are_bounded_and_revision_checked(budgets):
    from pydantic import ValidationError

    from nebula.v3.memory_policy import MemoryBudgetConflict

    _store, controller = budgets
    assert (await controller.service.host_command_settings()).running_at_once == 8
    saved = await _limit(controller, 3)
    assert saved.running_at_once == 3 and saved.revision == 2
    with pytest.raises(MemoryBudgetConflict):
        await controller.service.save_host_command_settings(
            HostCommandSettingsUpdate(expected_revision=1, running_at_once=4),
            actor_id="fixture",
        )
    with pytest.raises(ValidationError):
        HostCommandSettingsUpdate(expected_revision=2, running_at_once=65)


async def test_stop_succeeds_when_the_worker_removed_the_group_first(
    host_queue, tmp_path
):
    from nebula.v3.memory_api import MemoryApi

    store, controller, runner = host_queue
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat-a")
    await session.admit("a", execution_id="a", labels={})
    real_remove = runner.remove

    async def racing_remove(job_id):
        await real_remove(job_id)  # the worker's cleanup won the race
        raise HostRunnerError("failed", "FileNotFoundError: cgroup.events")

    runner.remove = racing_remove
    api = object.__new__(MemoryApi)
    api.service, api.host_runner = controller.service, runner
    item = await api.cancel_host_command("command-a", "operator")
    assert item.cancel_requested
    await manager.shutdown()


async def test_operator_stop_settles_as_cancelled_not_worker_lost(host_queue, tmp_path):
    store, controller, runner = host_queue
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat-a")
    await session.admit("a", execution_id="a", labels={})
    await controller.service.request_host_command_cancel("command-a", actor_id="op")
    await runner.remove("command-a")
    for _ in range(50):
        await asyncio.sleep(0.1)
        job = await controller.service.get_job("command-a")
        if job.state == "finished":
            break
    assert job.state == "finished" and job.outcome == "cancelled"
    assert job.reserved_bytes == 0
    await manager.shutdown()


async def test_stopped_detached_command_settles_as_cancelled(
    host_queue, tmp_path, monkeypatch
):
    store, controller, runner = host_queue
    monkeypatch.setattr(ManagedHostRuntimeSession, "DETACHED_CHECK_SECONDS", 0.05)
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat-a")
    await session.admit("a", execution_id="a", labels={})
    runner.groups["command-a"]["populated"] = True
    session.settle_after_exit("a")
    await asyncio.sleep(0.2)
    await controller.service.request_host_command_cancel("command-a", actor_id="op")
    runner.groups["command-a"]["populated"] = False  # the stop emptied the group
    for _ in range(40):
        await asyncio.sleep(0.05)
        job = await controller.service.get_job("command-a")
        if job.state == "finished":
            break
    assert job.outcome == "cancelled" and job.reserved_bytes == 0
    await manager.shutdown()


# -- leftover processes (docs/design/host-command-queue.md) -----------------


async def _turn_and_execution(store, process_id: str):
    from nebula.v3.domain import ChatTurn, CommandExecution

    await store.create(
        ChatTurn(
            id="turn-" + process_id,
            engagement_id="project",
            session_id="chat-a",
            provider_profile_id="provider-a",
            model="synthetic-model",
        )
    )
    return await store.create(
        CommandExecution(
            id="execution-" + process_id,
            engagement_id="project",
            session_id="session-a",
            process_id=process_id,
            command="setsid server &",
            command_sha256="0" * 64,
            runtime_digest="sha256:" + "0" * 64,
            policy_revision=1,
            metadata={"chat_turn_id": "turn-" + process_id},
        )
    )


async def test_leftover_group_is_killed_once_its_turn_ends_and_noted(
    host_queue, tmp_path, monkeypatch
):
    from nebula.v3.domain import ChatTurn, ChatTurnStatus, CommandExecution

    store, controller, runner = host_queue
    monkeypatch.setattr(ManagedHostRuntimeSession, "DETACHED_CHECK_SECONDS", 0.05)
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat-a")
    execution = await _turn_and_execution(store, "a")
    await session.admit("a", execution_id="a", labels={})
    runner.groups["command-a"].update(populated=True, process_count=2)
    session.settle_after_exit("a", manager._leftover_owner(execution))
    await asyncio.sleep(0.3)
    # The turn still runs: what the command started stays, charged and listed.
    job = await controller.service.get_job("command-a")
    assert job.state == "running" and job.labels["detached"] is True
    assert runner.removed == []

    turn = await store.get(ChatTurn, "turn-a")
    await store.update(
        ChatTurn,
        turn.id,
        {"status": ChatTurnStatus.COMPLETE},
        expected_revision=turn.revision,
    )
    await _until_finished(controller, "command-a")
    assert runner.removed == ["command-a"]
    job = await controller.service.get_job("command-a")
    assert job.outcome == "completed" and job.reserved_bytes == 0
    for _ in range(50):
        saved = await store.get(CommandExecution, execution.id)
        if "leftover_processes" in saved.metadata:
            break
        await asyncio.sleep(0.05)
    note = saved.metadata["leftover_processes"]
    assert note["reaped_count"] == 2 and note["reason"] == "turn_ended"
    await manager.shutdown()


async def test_command_without_a_turn_keeps_its_detached_group(
    host_queue, tmp_path, monkeypatch
):
    store, controller, runner = host_queue
    monkeypatch.setattr(ManagedHostRuntimeSession, "DETACHED_CHECK_SECONDS", 0.05)
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "mission-a")
    await session.admit("a", execution_id="a", labels={})
    runner.groups["command-a"]["populated"] = True
    session.settle_after_exit("a", None)
    await asyncio.sleep(0.3)
    assert (await controller.service.get_job("command-a")).state == "running"
    assert runner.removed == []
    await manager.shutdown()
    assert runner.removed == ["command-a"]


@real
async def test_real_leftover_detached_process_is_killed_when_its_turn_ends(
    budgets, tmp_path, monkeypatch
):
    from nebula.v3.automation_runtime import LeftoverOwner

    monkeypatch.setenv("NEBULA_HOST_MEMORY_RUNNER_SOCKET", REAL_SOCKET)
    monkeypatch.setattr(ManagedHostRuntimeSession, "DETACHED_CHECK_SECONDS", 0.1)
    store, controller = budgets
    await store.create(
        AutomationProjectPolicy(
            id=str(uuid5(NAMESPACE_URL, "nebula:automation-policy:project")),
            engagement_id="project",
            execution_mode="host",
            host_access_acknowledged=True,
        )
    )
    manager = _host_manager(store, controller, tmp_path)
    session = await _host_session(manager, "chat")
    assert isinstance(session, ManagedHostRuntimeSession)
    ended = asyncio.Event()
    reaped: list[int | None] = []

    async def is_ended() -> bool:
        return ended.is_set()

    async def record(count: int | None) -> None:
        reaped.append(count)

    owner = LeftoverOwner(turn_id="turn", ended=is_ended, reaped=record)
    await session.admit("d", execution_id="d", labels={})
    # Wait until the sleep has its own session: the command's group is killed
    # as soon as the shell exits, which could otherwise beat setsid().
    code, _output = await _run(
        session,
        "setsid sleep 300 & pid=$!; "
        'until [ "$(cut -d" " -f6 /proc/$pid/stat 2>/dev/null)" = "$pid" ]; do '
        "[ -e /proc/$pid ] || break; done; echo started",
        "d",
    )
    session.settle_after_exit("d", owner)
    assert code == 0
    await asyncio.sleep(1)
    job = await controller.service.get_job("command-d")
    assert job.state == "running" and job.labels["detached"] is True
    ended.set()
    await _until_finished(controller, "command-d")
    job = await controller.service.get_job("command-d")
    assert job.evidence.group_empty and len(reaped) == 1
    await manager.shutdown()


@real
async def test_real_report_pdf_renders_in_a_protected_group_and_releases(
    budgets, tmp_path, monkeypatch
):
    from nebula.v3.domain import Report, ReportRenderStatus
    from nebula.v3.reporting import ReportRenderService

    monkeypatch.setenv("NEBULA_HOST_MEMORY_RUNNER_SOCKET", REAL_SOCKET)
    store, controller = budgets
    report = await store.create(
        Report(
            engagement_id="project",
            title="Runner PDF",
            executive_summary="Held no more.",
        )
    )
    service = ReportRenderService(
        store=store, artifact_store=ArtifactStore(tmp_path / "artifacts")
    )
    service.memory_compute = controller

    queued = await service.request_render(report.id, report_revision=report.revision)
    await service._tasks[queued.id]

    render = await service.store.get(type(queued), queued.id)
    assert render.status == ReportRenderStatus.COMPLETED, render.error_detail
    _artifact, path = await service.pdf(queued.id)
    assert path.read_bytes().startswith(b"%PDF-")
    jobs = [
        job
        for job in await controller.service.list_jobs()
        if job.resource_kind == "report_pdf"
    ]
    assert len(jobs) == 1 and jobs[0].state == "finished"
    assert jobs[0].outcome == "completed"


async def test_a_host_command_that_cannot_start_gives_back_its_slot(
    host_queue, tmp_path
):
    store, controller, _runner = host_queue
    await _limit(controller, 1)
    manager = _host_manager(store, controller, tmp_path)
    with pytest.raises(
        AutomationRuntimeUnavailable,
        match="The command was not run: cannot enter .*/no-such-folder",
    ):
        await manager.run_command(
            engagement_id="project",
            owner_kind="chat",
            owner_id="chat-a",
            request=RunCommandRequest(command="echo hi", cwd="no-such-folder"),
        )
    assert [job.state for job in await controller.service.list_jobs()] == ["finished"]
    (failed,) = await store.list_entities(CommandExecution)
    assert failed.status == "failed"
    assert failed.error.startswith("The command was not run: cannot enter /")
    # The only slot is free again for another chat.
    other = await _host_session(manager, "chat-b")
    await asyncio.wait_for(
        other.admit("next", execution_id="next", labels={}), timeout=15
    )
    await manager.shutdown()


async def test_a_command_admitted_after_its_session_closed_holds_nothing(
    host_queue, tmp_path
):
    store, controller, _runner = host_queue
    await _limit(controller, 1)
    manager = _host_manager(store, controller, tmp_path)
    busy = await _host_session(manager, "chat-busy")
    await busy.admit("busy", execution_id="busy", labels={})
    waiting = await _host_session(manager, "chat-waiting")
    queued = asyncio.create_task(
        waiting.admit("queued", execution_id="queued", labels={})
    )
    await asyncio.sleep(0.5)
    await waiting.close()
    await busy.jobs["busy"].close()
    with pytest.raises(AutomationRuntimeUnavailable, match="closed while"):
        await asyncio.wait_for(queued, timeout=15)
    assert {job.state for job in await controller.service.list_jobs()} == {"finished"}
    await manager.shutdown()


async def test_only_a_changed_boundary_replaces_a_command_session(host_queue, tmp_path):
    store, controller, _runner = host_queue
    scope = await store.create(
        ScopePolicy(engagement_id="project", allow_all_targets=True)
    )
    project = await store.get(Engagement, "project")
    await store.update(
        Engagement,
        "project",
        {"scope_policy_id": scope.id},
        expected_revision=project.revision,
    )
    manager = _host_manager(store, controller, tmp_path)
    owner = {"engagement_id": "project", "owner_kind": "chat", "owner_id": "chat-a"}
    first = await manager.session(**owner)

    scope = await store.update(
        ScopePolicy,
        scope.id,
        {"web_search": True, "always_loaded_tools": ["notes"]},
        expected_revision=scope.revision,
    )
    assert (await manager.session(**owner)).id == first.id
    assert manager._sessions[first.id].scope.revision == scope.revision

    await store.update(
        ScopePolicy,
        scope.id,
        {"allow_all_targets": False, "allowed_cidrs": ["192.0.2.0/24"]},
        expected_revision=scope.revision,
    )
    assert (await manager.session(**owner)).id != first.id
    await manager.shutdown()


@pytest.mark.parametrize("outcome", ["stopped", "failed"])
async def test_a_container_that_ended_is_replaced_for_the_next_command(outcome):
    async def worker():
        if outcome == "failed":
            raise RuntimeError("memory limit exceeded")

    task = asyncio.create_task(worker())
    session = ContainerRuntimeSession(
        runner=None, container_name="nebula-runtime-x", lease=None
    )
    assert session.ended is False
    session.memory_job = PersistentMemoryJob("session-x", None, task)
    assert session.ended is False
    await asyncio.gather(task, return_exceptions=True)
    # The owner lookup replaces an ended session, which closes it first.
    assert session.ended is True
    await session.close()


async def test_a_command_without_an_output_folder_never_starts(
    host_queue, tmp_path, monkeypatch
):
    store, controller, runner = host_queue
    manager = _host_manager(store, controller, tmp_path)
    started = []

    async def spawn(*args):
        started.append(args)
        raise OSError("synthetic start failure")

    monkeypatch.setattr(runner, "spawn", spawn, raising=False)

    async def run():
        return await manager.run_command(
            engagement_id="project",
            owner_kind="chat",
            owner_id="chat-a",
            request=RunCommandRequest(command="echo hi", cwd="."),
        )

    # The folder of a command that could not start is removed again.
    with pytest.raises(OSError, match="synthetic start failure"):
        await run()
    assert len(started) == 1
    assert not [item for item in manager.capture_root.iterdir() if item.is_dir()]

    def full(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(automation_runtime, "create_capture_directory", full)
    with pytest.raises(OSError, match="No space left"):
        await run()
    assert len(started) == 1
    assert {item.status for item in await store.list_entities(CommandExecution)} == {
        "failed"
    }
    assert {job.state for job in await controller.service.list_jobs()} == {"finished"}
    await manager.shutdown()


# -- a command whose folder cannot be entered --------------------------------


def _stage_two(directory: str, *argv: str) -> subprocess.CompletedProcess:
    """The runner's unprivileged stage as shipped, past its gate."""

    script = STAGE_SCRIPT.split("-- /bin/sh -c '", 1)[1].split("' nebula-stage", 1)[0]
    gate, release = os.pipe()
    os.write(release, b"run\n")
    os.close(release)
    try:
        return subprocess.run(
            [
                *("/bin/bash", "-c", f'exec 3<&{gate}; exec /bin/sh -c "$0" "$@"'),
                *(script, "nebula-stage", directory, "PATH=/usr/bin:/bin", *argv),
            ],
            cwd="/",
            pass_fds=(gate,),
            capture_output=True,
            text=True,
            timeout=10,
        )
    finally:
        os.close(gate)


@pytest.fixture(params=["missing", "file", "closed"])
def no_folder(request, tmp_path):
    folder = tmp_path / "it's a % folder"
    if request.param == "file":
        folder.write_text("")
    elif request.param == "closed":
        if os.getuid() == 0:
            pytest.skip("root enters every folder")
        folder.mkdir(mode=0)
    yield folder
    if folder.is_dir():
        folder.chmod(0o700)


def test_the_runner_runs_nothing_when_the_folder_cannot_be_entered(no_folder):
    done = _stage_two(str(no_folder), "/bin/bash", "-c", "echo ran in $PWD")
    assert (done.returncode, done.stdout) == (126, "")
    assert done.stderr == f"The command was not run: cannot enter {no_folder}\n"


def test_the_runner_starts_a_command_in_its_folder(tmp_path):
    done = _stage_two(str(tmp_path), "/bin/bash", "-c", "echo $PWD; exit 3")
    assert (done.returncode, done.stdout) == (3, f"{tmp_path}\n")
    assert done.stderr == ""


class OldHostRunner(FakeHostRunner):
    """Starts each command in "/", as a runner before this fix did."""

    async def spawn(self, _job_id, argv, _cwd, environment):
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd="/",
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def signal(_name):  # The group is empty: the command has ended.
            return None

        process.signal = signal
        process.close = partial(asyncio.sleep, 0)
        return process


async def _managed_session(controller, runner, workspace):
    session = ManagedHostRuntimeSession(
        workspace, runner=runner, memory_compute=controller, project_id="project"
    )
    await session.admit("p", execution_id="p", labels={})
    return session


async def test_an_older_runner_runs_nothing_outside_the_folder(
    host_queue, tmp_path, monkeypatch, no_folder
):
    # Core's check passes, as it does for a folder open only to a group.
    _store, controller, _runner = host_queue
    session = await _managed_session(controller, OldHostRunner(), tmp_path)
    monkeypatch.setattr(session, "_prepare", lambda *_: (no_folder, {}))
    code, output = await _run(session, "echo ran in $PWD")
    assert code == 126
    assert output == f"The command was not run: cannot enter {no_folder}\n"
    await session.close()


async def test_a_host_command_keeps_its_folder_and_its_own_text(host_queue, tmp_path):
    _store, controller, _runner = host_queue
    session = await _managed_session(controller, OldHostRunner(), tmp_path)
    code, output = await _run(session, 'echo "$PWD|$0|$#|${OLDPWD-none}"; exit 4')
    assert (code, output) == (4, f"{tmp_path}|/bin/bash|0|none\n")
    await session.close()


@pytest.mark.parametrize("managed", [True, False])
async def test_core_refuses_a_folder_it_cannot_enter_itself(
    host_queue, tmp_path, no_folder, managed
):
    _store, controller, runner = host_queue
    session = (
        await _managed_session(controller, runner, tmp_path)
        if managed
        else HostRuntimeSession(tmp_path)
    )
    with pytest.raises(AutomationRuntimeUnavailable) as refused:
        await session.run("p", "echo ran", no_folder.name)
    message = f"The command was not run: cannot enter {no_folder}"
    assert str(refused.value) == message
    spec = ToolSpec(
        name="run_command",
        description="Run",
        input_schema={"type": "object", "properties": {"cwd": {"type": "string"}}},
        output_schema={"type": "object"},
        risk_class="high_impact_action",
    )
    seen = tool_failure(spec, {"cwd": "x"}, refused.value, phase="execution")
    # What the model reads.
    assert seen["problem"] == message and seen["side_effects"] == "none"
    await session.close()


@pytest.mark.parametrize("home", ["ok", "gone", None])
def test_a_login_without_a_usable_home_starts_in_the_root_folder(tmp_path, home):
    # The SSH client mode of both runners, as sshd does.
    from nebula.v3 import mac_memory_watchdog

    (tmp_path / "ok").mkdir()
    assert mac_memory_watchdog.LOGIN_COMMAND == LOGIN_COMMAND
    done = subprocess.run(
        ["/bin/sh", "-c", LOGIN_COMMAND, "sh", "echo $PWD ${OLDPWD-none}; exit 5"],
        cwd="/",
        env={
            "PATH": "/usr/bin:/bin",
            **({"HOME": str(tmp_path / home)} if home else {}),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    where = tmp_path / "ok" if home == "ok" else "/"
    assert (done.returncode, done.stdout, done.stderr) == (5, f"{where} none\n", "")
