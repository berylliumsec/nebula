"""SSH commands run only inside the protected memory runner on their host.

Unit tests drive Core's admission and the SSH tool against an in-process fake
runner. The real tests at the end run only when ``NEBULA_TEST_SSH_MEMORY_RUNNER``
names an SSH alias (``NEBULA_TEST_SSH_CONFIG`` its config file) whose host runs
a disposable runner for the login user; ``NEBULA_TEST_SSH_RUNNER_SOCKET`` and
``NEBULA_TEST_SSH_RUNNER_PATH`` point at it when it is not installed.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from nebula.v3 import environments
from nebula.v3.domain import Engagement, SshEnvironment, ToolCallOrigin
from nebula.v3.host_memory_client import HostRunnerError, host_group_id
from nebula.v3.memory_budget import MemoryBudgetService
from nebula.v3.memory_policy import (
    GIB,
    MemoryAdministratorLimits,
    MemoryBudgetUpdate,
    MemoryEnforcementUnavailable,
    MemoryLimits,
    MemoryRunnerCapabilities,
    MemoryRunningUpdate,
)
from nebula.v3.memory_recovery import MemoryReconciler
from nebula.v3.memory_runtime import MemoryComputeController
from nebula.v3.ssh_environments import parse_memory_runner
from nebula.v3.ssh_memory_client import (
    RUNNER_UNIT,
    SshMemoryRunner,
    cleanup_runner_for_profile,
    refusal,
    ssh_runner_profile_id,
)
from nebula.v3.storage import NebulaStore

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeSshRunner:
    """The client surface Core uses, backed by in-memory groups."""

    profile = None
    sample_seconds = 0.05

    def __init__(self, alias: str, *, enforced: bool = True, capacity: int = 64 * GIB):
        self.alias = alias
        self.memory_profile_id = ssh_runner_profile_id(alias)
        self.enforced, self.capacity = enforced, capacity
        self.groups: dict[str, dict] = {}
        self.ran: list[str] = []
        self.leave_running = False

    def memory_fingerprint(self) -> str:
        return "c" * 64

    async def memory_identity(self) -> str:
        return "ssh:host-runner:" + "d" * 64

    async def available(self):
        return self.enforced, "fake"

    async def capabilities(self) -> MemoryRunnerCapabilities:
        return MemoryRunnerCapabilities(
            environment="ssh",
            profile_id=self.memory_profile_id,
            kernel_enforced=self.enforced,
            protected_process_tree=self.enforced,
            explicit_swap=self.enforced,
            pressure_threshold=self.enforced,
            live_update=self.enforced,
            capacity_bytes=self.capacity,
            detail="fake runner" if self.enforced else "no runner on " + self.alias,
        )

    def _report(self, job_id: str) -> dict:
        return {
            "job_id": job_id,
            "group_id": host_group_id(job_id),
            **self.groups[job_id],
        }

    async def create(self, job_id: str, limits: MemoryLimits) -> dict:
        self.groups[job_id] = {
            "max_bytes": limits.max_bytes,
            "swap_bytes": limits.swap_bytes,
            "high_bytes": limits.high_bytes,
            "current_bytes": 0,
            "peak_bytes": 0,
            "oom_kill_count": 0,
            "populated": False,
        }
        return self._report(job_id)

    async def observe(self, job_id: str):
        return self._report(job_id) if job_id in self.groups else None

    async def remove(self, job_id: str) -> dict:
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

    async def run(self, job_id: str, command: str, *, timeout_seconds: int):
        assert job_id in self.groups, "commands start only in a created group"
        self.ran.append(command)
        self.groups[job_id]["populated"] = self.leave_running
        return 0, b"ok\n", b"", False


@pytest.fixture
async def budgets(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    await store.create(Engagement(id="project", name="Synthetic SSH project"))
    admin = MemoryAdministratorLimits(
        capacity_bytes=4 * GIB,
        maximum_job_bytes=2 * GIB,
        maximum_aggregate_bytes=2 * GIB,
        minimum_reserve_bytes=1 * GIB,
    )
    service = MemoryBudgetService(store.database, administrator=lambda: admin)
    initial = await service.status()
    await service.save(
        MemoryBudgetUpdate(
            expected_revision=initial.revision,
            policy=initial.policy.model_copy(
                update={
                    "default_job": MemoryLimits(max_bytes=1 * GIB),
                    "aggregate_bytes": 2 * GIB,
                    "reserve_bytes": 2 * GIB,
                }
            ),
        ),
        actor_id="fixture",
    )
    controller = MemoryComputeController(service, tmp_path)
    try:
        yield store, controller
    finally:
        await store.database.dispose()


async def _open(controller, runner, job_id: str):
    return await controller.open_host_job(
        runner,
        job_id=job_id,
        project_id="project",
        resource_kind="ssh_command",
        resource_id=job_id,
    )


async def test_each_ssh_host_has_its_own_budget_apart_from_core(budgets):
    store, controller = budgets
    first = FakeSshRunner("lab-a")
    # Two 1 GiB commands fill one host's 2 GiB job budget.
    a1 = await _open(controller, first, "a1")
    a2 = await _open(controller, first, "a2")
    # Another host still admits, and none of it counts against Core.
    b1 = await _open(controller, FakeSshRunner("lab-b"), "b1")
    status = await controller.service.status()
    assert status.reserved_bytes == 0
    assert (await controller.service.get_job("b1")).reserved_bytes == 1 * GIB

    # A third command on the full host waits instead of overcommitting it.
    waiting = asyncio.create_task(_open(controller, first, "a3"))
    await asyncio.sleep(0.5)
    assert (await controller.service.get_job("a3")).state == "queued"
    await a1.close()
    a3 = await asyncio.wait_for(waiting, 5)
    for handle in (a2, a3, b1):
        await handle.close()
    assert (await controller.service.get_job("a3")).evidence.group_empty


async def test_small_ssh_host_is_bounded_by_its_own_memory(budgets):
    _store, controller = budgets
    # 2.5 GiB of RAM less the 1 GiB minimum reserve leaves room for one job.
    tiny = FakeSshRunner("tiny", capacity=int(2.5 * GIB))
    first = await _open(controller, tiny, "t1")
    waiting = asyncio.create_task(_open(controller, tiny, "t2"))
    await asyncio.sleep(0.5)
    assert (await controller.service.get_job("t2")).state == "queued"
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    await first.close()


def _invocation(command: str = "uname -a") -> SimpleNamespace:
    return SimpleNamespace(
        id="call-1",
        engagement_id="project",
        origin=ToolCallOrigin.CHAT,
        arguments={"command": command, "cwd": "~/work"},
    )


def _plugin(memory_compute, monkeypatch, runner: FakeSshRunner):
    monkeypatch.setattr(environments, "SshMemoryRunner", lambda alias, **_: runner)

    async def raw(*_args, **_kwargs):
        raise AssertionError("raw SSH must not run")

    monkeypatch.setattr(environments, "run_remote_command", raw)
    environment = SshEnvironment(id="ssh:lab-a", alias="lab-a", enabled=True)
    return environments.build_ssh_tool_plugins(
        (environment,), memory_compute=memory_compute
    )[0]


async def test_ssh_tool_runs_in_a_memory_group_and_releases_it(budgets, monkeypatch):
    _store, controller = budgets
    runner = FakeSshRunner("lab-a")
    result = await _plugin(controller, monkeypatch, runner).execute(_invocation(), None)
    assert result.exit_code == 0 and result.stdout == "ok\n"
    [script] = runner.ran
    assert script.startswith('cd "$HOME"/work || ')
    assert script.endswith("\nuname -a")
    assert result.execution["memory_managed"] is True
    job = await controller.service.get_job(result.execution["memory_job_id"])
    assert job.state == "finished" and job.reserved_bytes == 0
    assert job.evidence.group_empty and job.snapshot.environment == "ssh"
    assert runner.groups == {}


async def test_ssh_process_left_running_keeps_its_reservation(budgets, monkeypatch):
    _store, controller = budgets
    runner = FakeSshRunner("lab-a")
    runner.leave_running = True
    monkeypatch.setattr(environments, "DETACHED_CHECK_SECONDS", 0.05)
    result = await _plugin(controller, monkeypatch, runner).execute(
        _invocation("nohup server &"), None
    )
    job_id = result.execution["memory_job_id"]
    assert (await controller.service.get_job(job_id)).reserved_bytes == 1 * GIB
    runner.groups[job_id]["populated"] = False
    for _ in range(100):
        await asyncio.sleep(0.05)
        if (await controller.service.get_job(job_id)).state == "finished":
            break
    assert (await controller.service.get_job(job_id)).reserved_bytes == 0


async def test_ssh_host_without_runner_is_held_and_says_how_to_install(
    budgets, monkeypatch
):
    _store, controller = budgets
    runner = FakeSshRunner("lab-a", enforced=False)
    with pytest.raises(MemoryEnforcementUnavailable, match="no runner on lab-a"):
        await _plugin(controller, monkeypatch, runner).execute(_invocation(), None)
    assert runner.ran == []


def test_probe_reports_the_hosts_memory_runner_state():
    ready = (
        '{"ok":true,"result":{"protocol":"nebula.memory-runner/v1",'
        '"kernel_enforced":true,"capacity_bytes":8589934592}}'
    )
    assert parse_memory_runner(ready) == ("ready", "", 8 * GIB, "kernel")
    watchdog = (
        '{"ok":true,"result":{"protocol":"nebula.memory-runner/v1",'
        '"enforcement":"watchdog","kernel_enforced":false,"capacity_bytes":8589934592}}'
    )
    assert parse_memory_runner(watchdog) == ("ready", "", 8 * GIB, "watchdog")
    stopped = '{"ok":false,"error":"unavailable","detail":"not running"}'
    assert parse_memory_runner(stopped) == ("stopped", "not running", None, "")
    assert parse_memory_runner("missing") == ("missing", "", None, "")
    assert parse_memory_runner("unsupported") == ("unsupported", "", None, "")
    assert parse_memory_runner("") == ("", "", None, "")


def test_runner_refusals_and_recovery_identity():
    assert refusal("out\nnebula-memory-runner-refused: absent: no group\n") == (
        "absent",
        "no group",
    )
    assert refusal("plain failure") is None
    runner = cleanup_runner_for_profile(ssh_runner_profile_id("lab-a"))
    assert runner is not None and runner.alias == "lab-a"
    assert cleanup_runner_for_profile("host-memory-runner") is None


def test_installed_unit_matches_the_packaged_unit():
    packaged = (
        Path(__file__).parents[2] / "packaging/linux/nebula-memory-runner@.service"
    )
    assert RUNNER_UNIT == packaged.read_text()


async def test_install_without_bundled_runner_files_reports_and_never_connects(
    monkeypatch,
):
    # A frozen Core that lacks the runner files must say so, not leave the
    # host request unconfirmed after starting ssh.
    import nebula.v3.ssh_memory_client as client

    def missing():
        raise FileNotFoundError("host_memory_runner.py")

    async def connect(*_args, **_kwargs):
        raise AssertionError("ssh must not start without the runner files")

    monkeypatch.setattr(client, "install_script", missing)
    monkeypatch.setattr(client.asyncio, "create_subprocess_exec", connect)

    installed, detail = await client.install_runner("neo")

    assert installed is False
    assert "does not include the memory runner files" in detail
    assert "nothing was installed on neo" in detail


REAL_ALIAS = os.environ.get("NEBULA_TEST_SSH_MEMORY_RUNNER")
real = pytest.mark.skipif(
    not REAL_ALIAS, reason="set NEBULA_TEST_SSH_MEMORY_RUNNER to an SSH alias"
)


def _real_runner() -> SshMemoryRunner:
    options = {}
    if path := os.environ.get("NEBULA_TEST_SSH_RUNNER_PATH"):
        options["runner_path"] = path
    return SshMemoryRunner(
        REAL_ALIAS or "",
        config_path=os.environ.get("NEBULA_TEST_SSH_CONFIG"),
        socket_path=os.environ.get("NEBULA_TEST_SSH_RUNNER_SOCKET"),
        **options,
    )


async def _until_finished(controller, job_id: str, seconds: float = 20) -> None:
    for _ in range(int(seconds * 10)):
        if (await controller.service.get_job(job_id)).state == "finished":
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{job_id} still holds its reservation")


@real
async def test_real_ssh_command_is_contained_and_cleaned_up(budgets):
    _store, controller = budgets
    runner = _real_runner()
    assert (await runner.capabilities()).kernel_enforced

    (
        code,
        out,
        err,
        timed_out,
        job_id,
        note,
    ) = await environments.run_managed_remote_command(
        controller,
        runner,
        "cat /proc/self/cgroup; "
        "{ echo $$ > /sys/fs/cgroup/cgroup.procs; } 2>/dev/null || echo moved-denied; "
        "grep -E '^(NoNewPrivs|CapEff)' /proc/self/status; echo err >&2; exit 3",
        project_id="project",
        resource_id="real-1",
        timeout_seconds=30,
    )
    text = out.decode()
    assert code == 3 and not timed_out and err.decode().strip() == "err"
    assert host_group_id(job_id) in text and "moved-denied" in text
    assert "NoNewPrivs:\t1" in text and "CapEff:\t0000000000000000" in text
    job = await controller.service.get_job(job_id)
    assert job.state == "finished" and job.evidence.group_empty and not note


@real
async def test_real_timeout_ends_every_process_the_command_started(budgets):
    _store, controller = budgets
    runner = _real_runner()
    (
        code,
        _out,
        _err,
        timed_out,
        job_id,
        _note,
    ) = await environments.run_managed_remote_command(
        controller,
        runner,
        "(setsid sleep 300 &); sleep 300",
        project_id="project",
        resource_id="real-2",
        timeout_seconds=2,
    )
    assert timed_out and code is None
    job = await controller.service.get_job(job_id)
    assert job.state == "finished" and job.outcome == "cancelled"
    assert job.evidence.group_empty and await runner.observe(job_id) is None


@real
async def test_real_detached_process_holds_until_it_exits(budgets, monkeypatch):
    _store, controller = budgets
    monkeypatch.setattr(environments, "DETACHED_CHECK_SECONDS", 0.5)
    runner = _real_runner()
    (
        code,
        out,
        _err,
        _timed_out,
        job_id,
        _note,
    ) = await environments.run_managed_remote_command(
        controller,
        runner,
        "(setsid sleep 3 >/dev/null 2>&1 &); echo started",
        project_id="project",
        resource_id="real-3",
        timeout_seconds=30,
    )
    assert code == 0 and out.decode().strip() == "started"
    job = await controller.service.get_job(job_id)
    assert job.state == "running" and job.reserved_bytes == 1 * GIB
    await _until_finished(controller, job_id)
    assert (await controller.service.get_job(job_id)).evidence.group_empty


@real
async def test_real_oversized_command_reports_the_memory_limit(budgets):
    _store, controller = budgets
    runner = _real_runner()
    (
        code,
        _out,
        _err,
        _timed_out,
        job_id,
        note,
    ) = await environments.run_managed_remote_command(
        controller,
        runner,
        "exec /usr/bin/python3 -c 'b = bytearray(1536 * 2**20)'",
        project_id="project",
        resource_id="real-4",
        timeout_seconds=60,
    )
    assert code == 137 and "exceeding this command's memory limit" in note
    job = await controller.service.get_job(job_id)
    assert job.outcome == "memory_limit_exceeded" and job.evidence.group_empty


@real
async def test_real_unknown_group_is_refused_without_running(budgets):
    runner = _real_runner()
    with pytest.raises(HostRunnerError) as caught:
        await runner.run("never-created", "echo should-not-run", timeout_seconds=10)
    assert caught.value.code == "absent"


OUTDATED_RUNNER_STDERR = (
    "usage: host_memory_runner.py [-h] --client-user CLIENT_USER [--socket SOCKET]\n"
    "host_memory_runner.py: error: the following arguments are required: "
    "--client-user"
)


async def test_runner_installed_before_ssh_support_is_named_as_outdated(monkeypatch):
    runner = SshMemoryRunner("lab-a")

    async def argv(**_kwargs):
        script = f"printf '%s\\n' {OUTDATED_RUNNER_STDERR!r} >&2; exit 2"
        return ["/bin/sh", "-c", script]

    monkeypatch.setattr(runner, "_argv", argv)
    healthy, detail = await runner.available()
    assert not healthy
    assert "from before SSH command support" in detail
    assert "no running" not in detail
    status, probe_detail, _, _ = parse_memory_runner(
        OUTDATED_RUNNER_STDERR.splitlines()[-1]
    )
    assert status == "stopped" and "before SSH command support" in probe_detail


def test_ssh_tool_says_when_its_host_is_the_core_machine(monkeypatch):
    import socket

    from nebula.v3 import ssh_environments as ssh

    short = socket.gethostname().split(".", 1)[0]
    hostnames = {"self": f"{short}.local", "lab-a": "lab-a.example.net"}
    monkeypatch.setattr(ssh, "_core_host_cache", {})
    monkeypatch.setattr(
        ssh,
        "resolve_host",
        lambda alias, _path=None: SimpleNamespace(hostname=hostnames[alias]),
    )
    plugins = environments.build_ssh_tool_plugins(
        tuple(
            SshEnvironment(id=f"ssh:{alias}", alias=alias, enabled=True)
            for alias in ("self", "lab-a")
        )
    )
    own, other = (plugin.spec.description for plugin in plugins)
    assert "same machine as the Nebula host" in own
    assert own.splitlines()[0].startswith(
        "Run a shell command on the operator's machine"
    )
    assert "same machine as the Nebula host" not in other


# -- a host that dropped off while Core's worker lives on (#1707) -------------


class LostHostRunner(FakeSshRunner):
    """An SSH host that can go offline, as a reboot or network drop does."""

    offline = False
    probes = 0

    async def available(self):
        self.probes += 1
        return not self.offline, "fake"

    async def observe(self, job_id: str):
        if self.offline:
            raise HostRunnerError("unavailable", "connection failed")
        return await super().observe(job_id)

    async def remove(self, job_id: str) -> dict:
        if self.offline:
            raise HostRunnerError("unavailable", "connection failed")
        return await super().remove(job_id)


async def _lose(controller, runner, job_id: str):
    handle = await _open(controller, runner, job_id)
    runner.offline = True
    with pytest.raises(HostRunnerError):
        await handle.close("failed")
    job = await controller.service.get_job(job_id)
    assert job.state == "uncertain" and job.reserved_bytes == 1 * GIB


@pytest.mark.parametrize("after", ["group gone", "group empty", "still running"])
async def test_lost_ssh_job_is_settled_while_its_owner_lives(budgets, after):
    _store, controller = budgets
    runner = LostHostRunner("lab-a")
    await _lose(controller, runner, "one")
    runner.offline = False
    await _lose(controller, runner, "two")

    async def resolve(_job):
        return runner

    reconciler = MemoryReconciler(controller.service, resolve)
    # Still down: everything stays charged, after one probe for the host.
    assert await reconciler.once() == [] and runner.probes == 1
    runner.offline = False
    if after == "group gone":
        runner.groups.clear()
    elif after == "still running":
        for group in runner.groups.values():
            group["populated"] = True
    released = await reconciler.once()
    job = await controller.service.get_job("one")
    if after == "still running":
        # Nothing is killed under a live owner.
        assert released == [] and set(runner.groups) == {"one", "two"}
        assert job.reserved_bytes == 1 * GIB
    else:
        assert released == ["one", "two"] and runner.groups == {}
        assert job.state == "finished" and job.reserved_bytes == 0
        assert job.outcome == "worker_lost" and job.evidence.group_empty


async def test_unverified_limit_change_does_not_end_an_idle_live_job(budgets):
    """Such a job is uncertain too, but its worker still uses the group."""

    _store, controller = budgets
    runner = LostHostRunner("lab-a")
    handle = await _open(controller, runner, "one")
    service = controller.service
    job = await service.get_job("one")
    await service.request_running_update(
        "one",
        MemoryRunningUpdate(
            expected_revision=job.revision,
            limits=MemoryLimits(max_bytes=GIB // 2),
            acknowledge_possible_termination=True,
        ),
        await runner.capabilities(),
        actor_id="fixture",
    )
    await service.worker_lost("one", (await service.get_job("one")).revision)

    async def resolve(_job):
        return runner

    assert await MemoryReconciler(service, resolve).once() == []
    assert "one" in runner.groups
    handle.monitor.cancel()


async def test_finished_ssh_command_survives_a_failed_group_read(budgets, monkeypatch):
    _store, controller = budgets
    runner = LostHostRunner("lab-a")
    monkeypatch.setattr(environments, "DETACHED_CHECK_SECONDS", 0.05)
    run = runner.run

    async def run_then_drop(*args, **kwargs):
        result = await run(*args, **kwargs)
        runner.offline = True
        return result

    runner.run = run_then_drop
    result = await _plugin(controller, monkeypatch, runner).execute(_invocation(), None)
    assert result.exit_code == 0 and result.stdout == "ok\n"
    job_id = result.execution["memory_job_id"]
    assert (await controller.service.get_job(job_id)).reserved_bytes == 1 * GIB
    runner.offline = False
    await _until_finished(controller, job_id)
