"""The macOS memory watchdog: a best-effort runner for SSH hosts without cgroups.

Unit tests drive the watchdog against a fake process table and Core's SSH
path against a fake watchdog runner. The real tests at the end run only when
``NEBULA_TEST_SSH_MAC_WATCHDOG`` names an SSH alias of a Mac, with
``NEBULA_TEST_SSH_MAC_WATCHDOG_DIR`` a scratch directory on it that holds
``mac_memory_watchdog.py`` (its state goes in ``<dir>/state``).
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
from types import SimpleNamespace

import pytest

from nebula.v3 import environments
from nebula.v3 import mac_memory_watchdog as watchdog
from nebula.v3.domain import SshEnvironment, ToolCallOrigin
from nebula.v3.host_memory_client import HostRunnerError, host_group_id
from nebula.v3.memory_policy import GIB, MIB, MemoryLimits, MemoryRunnerCapabilities
from nebula.v3.ssh_memory_client import SshMemoryRunner, ssh_runner_profile_id

from .test_ssh_memory_runner import FakeSshRunner, budgets  # noqa: F401 - fixture

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


# -- the watchdog against a fake process table ------------------------------------


class FakeTable:
    def __init__(self) -> None:
        self.procs: dict[int, watchdog.Proc] = {}
        self.sizes: dict[int, int] = {}
        self.env: dict[int, bytes] = {}
        self.clock = 1000

    def add(
        self, pid: int, ppid: int, *, pgid: int | None = None, size: int = 0, env=b""
    ):
        self.clock += 1
        uid = os.getuid()
        self.procs[pid] = watchdog.Proc(
            pid, ppid, pgid or pid, uid, uid, self.clock, False
        )
        self.sizes[pid], self.env[pid] = size, env

    def scan(self):
        return dict(self.procs)

    def read(self, pid):
        return self.procs.get(pid)

    def footprint(self, pid):
        return self.sizes.get(pid)

    def environment(self, pid):
        return self.env.get(pid, b"")

    @staticmethod
    def capacity():
        return 8 * GIB


@pytest.fixture
def mac(tmp_path, monkeypatch):
    table = FakeTable()
    killed: list[int] = []

    def kill(pid, value):
        if value == signal.SIGKILL and pid in table.procs:
            killed.append(pid)
            del table.procs[pid]

    def killpg(group, value):
        for pid in [p for p, proc in table.procs.items() if proc.pgid == group]:
            kill(pid, value)

    monkeypatch.setattr(watchdog.os, "kill", kill)
    monkeypatch.setattr(watchdog.os, "killpg", killpg)
    monkeypatch.setattr(watchdog, "_session", lambda pid: None)
    runner = watchdog.Watchdog(tmp_path / "state", table=table)
    runner.prepare()
    return runner, table, killed


def _start(runner, table, job_id="job", leader=100, max_bytes=64 * MIB):
    runner.create({"job_id": job_id, "max_bytes": max_bytes, "swap_bytes": 0})
    job = runner.jobs[job_id]
    table.add(leader, 50)
    job.tracked[leader] = table.procs[leader].start
    job.leaders.append(leader)
    return job


def test_watchdog_reports_itself_as_best_effort(mac):
    runner, _table, _killed = mac
    info = runner.info()
    assert info["enforcement"] == "watchdog"
    assert info["kernel_enforced"] is False and info["protected_process_tree"] is False
    assert info["tracked_process_tree"] is True and info["capacity_bytes"] == 8 * GIB
    with pytest.raises(watchdog.RunnerError, match="pressure threshold"):
        runner.create(
            {"job_id": "j", "max_bytes": 64 * MIB, "swap_bytes": 0, "high_bytes": MIB}
        )


def test_watchdog_kills_the_whole_tree_above_the_limit(mac):
    runner, table, killed = mac
    job = _start(runner, table)
    table.add(101, 100, pgid=100, size=40 * MIB)
    runner.sample()
    assert job.tracked.keys() == {100, 101} and not killed
    table.sizes[101] = 80 * MIB
    runner.sample()
    report = runner.observe({"job_id": "job"})
    assert sorted(killed) == [100, 101]
    assert report["oom_kill_count"] == 1 and report["populated"] is False
    assert report["peak_bytes"] == 80 * MIB and report["group_id"] == host_group_id(
        "job"
    )


def test_watchdog_keeps_reparented_and_detached_descendants(mac):
    runner, table, killed = mac
    job = _start(runner, table)
    marker = f"\0{watchdog.JOB_MARKER}={job.group}\0".encode()
    # A child joins by its parent; it stays tracked once that parent exits.
    table.add(101, 100)
    runner.sample()
    del table.procs[100]
    table.procs[101].ppid = 1
    # A double-forked child in its own session and group joins by the job's
    # environment marker; an unrelated process of the same user does not.
    table.add(102, 1, pgid=102, env=b"sleep\0" + marker)
    table.add(103, 1, pgid=103, env=b"\0HOME=/Users/x\0")
    runner.sample()
    assert job.tracked.keys() == {101, 102}
    assert runner.observe({"job_id": "job"})["populated"] is True
    # Job state is on disk: a restarted supervisor still tracks the tree.
    restarted = watchdog.Watchdog(runner.state, table=table)
    restarted.prepare()
    assert restarted.jobs["job"].tracked.keys() == {101, 102}
    final = restarted.remove({"job_id": "job"})
    assert final["group_empty"] is True and sorted(killed) == [101, 102]
    assert 103 in table.procs
    assert restarted.observe({"job_id": "job"}) == {
        "absent": True,
        "group_id": host_group_id("job"),
    }


def test_a_reused_pid_is_not_mistaken_for_a_tracked_process(mac):
    runner, table, killed = mac
    job = _start(runner, table)
    del table.procs[100]
    table.add(100, 1)  # same pid, later start time
    runner.sample()
    assert job.tracked == {}
    runner.remove({"job_id": "job"})
    assert killed == [] and 100 in table.procs


def test_a_restart_does_not_adopt_a_reused_process_group(mac):
    runner, table, killed = mac
    job = _start(runner, table)
    runner._save(job)
    # The Mac rebooted: an unrelated program now leads group 100. The job's own
    # survivor, which only its environment names, is still found.
    table.procs.clear()
    table.add(100, 1)
    table.add(101, 100, pgid=100)
    marker = f"\0{watchdog.JOB_MARKER}={job.group}\0".encode()
    table.add(102, 1, env=b"sleep\0" + marker)
    restarted = watchdog.Watchdog(runner.state, table=table)
    restarted.prepare()
    assert restarted.jobs["job"].tracked.keys() == {102}
    final = restarted.remove({"job_id": "job"})
    assert final["group_empty"] is True and killed == [102]
    assert {100, 101} <= table.procs.keys()


def test_a_group_is_followed_only_while_the_job_is_in_it(mac):
    runner, table, killed = mac
    job = _start(runner, table)
    runner.sample()
    # The command forked and exited between two passes: its child is adopted.
    del table.procs[100]
    table.add(101, 1, pgid=100)
    runner.sample()
    assert job.tracked.keys() == {101}
    # Once the group is empty its number means nothing to the job.
    del table.procs[101]
    runner.sample()
    assert job.tracked == {} and job.leaders == []
    table.add(100, 1)
    table.add(103, 100, pgid=100)
    runner.remove({"job_id": "job"})
    assert killed == []


def test_a_child_that_outlives_its_command_before_the_first_pass_is_limited(
    mac, monkeypatch
):
    runner, table, killed = mac
    runner.create({"job_id": "job", "max_bytes": 64 * MIB, "swap_bytes": 0})

    class Command:
        """`sh -c 'big_job &'`: gone before any pass, its environment unreadable."""

        pid = 100

        def __init__(self, *_args, **_options):
            table.add(100, 50)

        def wait(self):
            del table.procs[100]
            table.add(101, 1, pgid=100, size=500 * MIB)
            return 0

    monkeypatch.setattr(watchdog.subprocess, "Popen", Command)
    client, server = socket.socketpair()
    with client, server:
        fds = [os.open(os.devnull, os.O_RDWR) for _ in range(3)]
        client.shutdown(socket.SHUT_WR)  # no signals to forward
        runner.spawn({"job_id": "job", "argv": ["sh"], "cwd": "/"}, fds, server)
        runner.sample()
        assert killed == [101] and runner.jobs["job"].kills == 1


@pytest.mark.parametrize("folder", ["ok", "gone", "file", "closed"])
def test_nothing_runs_when_the_folder_cannot_be_entered(mac, tmp_path, folder):
    runner, _table, _killed = mac
    runner.create({"job_id": "job", "max_bytes": 64 * MIB, "swap_bytes": 0})
    (tmp_path / "ok").mkdir()
    (tmp_path / "file").write_text("")
    if folder == "closed":
        if os.getuid() == 0:
            pytest.skip("root enters every folder")
        (tmp_path / "closed").mkdir(mode=0)
    cwd, output = str(tmp_path / folder), tmp_path / "output"
    client, server = socket.socketpair()

    def spawn():
        fds = [os.open(os.devnull, os.O_RDWR) for _ in range(2)]
        fds.insert(1, os.open(output, os.O_CREAT | os.O_WRONLY))
        argv = ["/bin/sh", "-c", "pwd"]
        runner.spawn({"job_id": "job", "argv": argv, "cwd": cwd}, fds, server)

    with client, server:
        client.shutdown(socket.SHUT_WR)  # no signals to forward
        if folder == "ok":
            spawn()
            assert output.read_text() == cwd + "\n"
            return
        with pytest.raises(watchdog.RunnerError) as refused:
            spawn()
    if folder == "closed":
        (tmp_path / "closed").chmod(0o700)
    assert str(refused.value) == f"The command was not run: cannot enter {cwd}"
    assert output.read_text() == "" and not runner.jobs["job"].leaders


# -- Core's SSH path with a watchdog host ------------------------------------------


class FakeWatchdogRunner(FakeSshRunner):
    async def capabilities(self) -> MemoryRunnerCapabilities:
        return MemoryRunnerCapabilities(
            environment="ssh",
            profile_id=self.memory_profile_id,
            enforcement="watchdog",
            explicit_swap=True,
            live_update=True,
            capacity_bytes=self.capacity,
            detail="fake watchdog",
        )

    def _report(self, job_id: str) -> dict:
        return {**super()._report(job_id), "enforcement": "watchdog"}

    async def run(self, job_id: str, command: str, *, timeout_seconds: int):
        result = await super().run(job_id, command, timeout_seconds=timeout_seconds)
        if "allocate" in command:
            self.groups[job_id].update(oom_kill_count=1, peak_bytes=2 * GIB)
            return 137, b"", b"", False
        return result


def _invocation(command: str) -> SimpleNamespace:
    return SimpleNamespace(
        id="call-1",
        engagement_id="project",
        origin=ToolCallOrigin.CHAT,
        arguments={"command": command},
    )


def _plugin(memory_compute, monkeypatch, runner):
    monkeypatch.setattr(environments, "SshMemoryRunner", lambda alias, **_: runner)
    environment = SshEnvironment(id="ssh:mac", alias="mac", enabled=True)
    return environments.build_ssh_tool_plugins(
        (environment,), memory_compute=memory_compute
    )[0]


async def test_a_watchdog_host_runs_commands_and_reports_its_kills(budgets):  # noqa: F811
    _store, controller = budgets
    runner = FakeWatchdogRunner("mac")
    monkeypatch = pytest.MonkeyPatch()
    try:
        plugin = _plugin(controller, monkeypatch, runner)
        result = await plugin.execute(_invocation("uname -a"), None)
        assert result.exit_code == 0 and result.execution["memory_managed"] is True
        killed = await plugin.execute(_invocation("allocate"), None)
    finally:
        monkeypatch.undo()
    job = await controller.service.get_job(killed.execution["memory_job_id"])
    assert job.outcome == "memory_limit_exceeded" and job.evidence.group_empty
    assert "watchdog killed" in job.evidence.detail


async def test_ssh_client_reads_a_watchdog_as_best_effort(monkeypatch):
    runner = SshMemoryRunner("mac")

    async def request(operation, **_fields):
        assert operation == "info"
        return {
            "protocol": "nebula.memory-runner/v1",
            "authority": "mac-watchdog:" + "a" * 64,
            "enforcement": "watchdog",
            "kernel_enforced": False,
            "protected_process_tree": False,
            "tracked_process_tree": True,
            "explicit_swap": True,
            "live_update": True,
            "capacity_bytes": 8 * GIB,
        }

    monkeypatch.setattr(runner, "_request", request)
    capability = await runner.capabilities()
    assert capability.enforcement == "watchdog" and capability.enforced
    assert not capability.kernel_enforced and not capability.pressure_threshold
    assert "not kernel containment" in capability.detail
    assert capability.profile_id == ssh_runner_profile_id("mac")


# -- a real Mac over SSH -------------------------------------------------------------

REAL_ALIAS = os.environ.get("NEBULA_TEST_SSH_MAC_WATCHDOG")
REAL_DIR = os.environ.get("NEBULA_TEST_SSH_MAC_WATCHDOG_DIR", "")
real = pytest.mark.skipif(
    not (REAL_ALIAS and REAL_DIR),
    reason="set NEBULA_TEST_SSH_MAC_WATCHDOG and NEBULA_TEST_SSH_MAC_WATCHDOG_DIR",
)


def _real() -> SshMemoryRunner:
    return SshMemoryRunner(
        REAL_ALIAS or "",
        config_path=os.environ.get("NEBULA_TEST_SSH_CONFIG"),
        socket_path=f"{REAL_DIR}/state",
        runner_path=f"{REAL_DIR}/mac_memory_watchdog.py",
    )


async def _run(controller, command: str, resource: str, timeout: int = 30):
    return await environments.run_managed_remote_command(
        controller,
        _real(),
        command,
        project_id="project",
        resource_id=resource,
        timeout_seconds=timeout,
    )


async def _until_finished(controller, job_id: str, seconds: float = 30) -> None:
    for _ in range(int(seconds * 10)):
        if (await controller.service.get_job(job_id)).state == "finished":
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"{job_id} still holds its reservation")


# Detaches the way daemons do: fork, new session, parent exits at once.
DETACH = "perl -e 'use POSIX; fork and exit; POSIX::setsid(); exec @ARGV'"


@real
async def test_real_mac_limit_kill(budgets):  # noqa: F811
    _store, controller = budgets
    capability = await _real().capabilities()
    assert capability.enforcement == "watchdog" and capability.capacity_bytes
    code, out, _err, _t, job_id, note = await _run(
        controller,
        'echo before; /usr/bin/python3 -c \'import time; b = b"x" * (1536 * 2**20); '
        "time.sleep(20)'; echo after",
        "mac-limit",
    )
    assert code == 137 and out.decode().strip() == "before"
    assert "watchdog killed" in note
    job = await controller.service.get_job(job_id)
    assert job.outcome == "memory_limit_exceeded" and job.evidence.group_empty
    assert job.evidence.peak_bytes > 1 * GIB


@real
async def test_real_mac_timeout_kills_detached_tree(budgets):  # noqa: F811
    _store, controller = budgets
    code, _out, _err, timed_out, job_id, _note = await _run(
        controller,
        f"({DETACH} sleep 311 >/dev/null 2>&1 &); sleep 312",
        "mac-timeout",
        timeout=3,
    )
    assert timed_out and code is None
    job = await controller.service.get_job(job_id)
    assert job.outcome == "cancelled" and job.evidence.group_empty
    assert await _real().observe(job_id) is None


@real
async def test_real_mac_detached_process_holds_until_it_exits(budgets, monkeypatch):  # noqa: F811
    _store, controller = budgets
    monkeypatch.setattr(environments, "DETACHED_CHECK_SECONDS", 0.5)
    code, out, _err, _t, job_id, _note = await _run(
        controller,
        f"({DETACH} sleep 4 >/dev/null 2>&1 &); echo started",
        "mac-detached",
    )
    assert code == 0 and out.decode().strip() == "started"
    job = await controller.service.get_job(job_id)
    assert job.state == "running" and job.reserved_bytes == 1 * GIB
    await _until_finished(controller, job_id)
    assert (await controller.service.get_job(job_id)).evidence.group_empty


@real
async def test_real_mac_remove_ends_a_left_running_process(budgets):  # noqa: F811
    _store, controller = budgets
    runner = _real()
    await runner.create("mac-remove", MemoryLimits(max_bytes=256 * MIB))
    code, _out, _err, _t = await runner.run(
        "mac-remove", "nohup sleep 313 >/dev/null 2>&1 & echo $!", timeout_seconds=30
    )
    assert code == 0
    observed = await runner.observe("mac-remove")
    assert observed["populated"] is True and observed["process_count"] >= 1
    final = await runner.remove("mac-remove")
    assert final["group_empty"] is True and await runner.observe("mac-remove") is None
    with pytest.raises(HostRunnerError) as caught:
        await runner.run("mac-remove", "echo should-not-run", timeout_seconds=10)
    assert caught.value.code == "absent"
