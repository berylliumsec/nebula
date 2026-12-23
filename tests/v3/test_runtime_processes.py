"""Real inert workers survive their launcher; only disposable data is used."""

import asyncio
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from nebula.v3.database import Database, DeploymentHostRow, RuntimeProcessRow
from nebula.v3.database_pool import PoolSettings
from nebula.v3.deployments import DeploymentCoordinator
from nebula.v3.domain import Engagement
from nebula.v3.process_identity import process_birth, same_process, signal_process
from nebula.v3.release_store import ReleaseStore
from nebula.v3.runtime_coordination import CoordinationConflict, StartAborted
from nebula.v3.runtime_ipc import RuntimeIpcError
from nebula.v3.runtime_http import internal_headers
from nebula.v3.runtime_processes import RuntimeProcessHost, read_worker_bootstrap
from nebula.v3.storage import NebulaStore
from tests.v3.test_release_store import bundle
from tests.v3.test_runtime_coordination import location as location

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        not sys.platform.startswith("linux"),
        reason="Linux detached-process/pidfd fixture",
    ),
]
_SETTINGS = PoolSettings(5, 12, 5, 2)
_TOKEN = "synthetic-operator-private-bootstrap-token"
_API_WORKER = "from nebula.v3.runtime_worker import main\nmain()\n"
_SOURCE = str(Path(__file__).resolve().parents[2] / "src")


@pytest.fixture
def anyio_backend():
    return "asyncio"


_WORKER = r"""
import asyncio, sys
import uvicorn
from nebula.v3.database import Database
from nebula.v3.database_pool import PoolSettings
from nebula.v3.deployments import DeploymentCoordinator
from nebula.v3.runtime_coordination import HEARTBEAT_SECONDS
from nebula.v3.runtime_ipc import RuntimeRpcServer
from nebula.v3.runtime_processes import read_worker_bootstrap, validate_worker_binding

async def main():
    bootstrap=read_worker_bootstrap(sys.stdin.buffer)
    database=Database(bootstrap.database, bootstrap=False, pool_settings=PoolSettings(**bootstrap.pool_settings) if bootstrap.pool_settings else None)
    coordinator=DeploymentCoordinator(database)
    key=await validate_worker_binding(bootstrap,coordinator)
    if bootstrap.identity.version.startswith('fail-'):
        await database.dispose()
        return
    rpc=RuntimeRpcServer(key)
    server=uvicorn.Server(uvicorn.Config(rpc.app,uds=bootstrap.identity.endpoint[7:],access_log=False,log_level='error',lifespan='off'))
    async def identity(_payload):
        return bootstrap.identity.model_dump(mode='json')
    async def shutdown(_payload):
        server.should_exit=True
        return {'stopping':True}
    rpc.register('worker.identity',identity)
    rpc.register('worker.shutdown',shutdown)
    async def beat():
        while True:
            await coordinator.coordination.heartbeat(bootstrap.identity.runtime_id)
            await asyncio.sleep(HEARTBEAT_SECONDS)
    heartbeat=asyncio.create_task(beat())
    try:
        await server.serve()
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat,return_exceptions=True)
        await database.dispose()

asyncio.run(main())
"""


_PARENT = r"""
import asyncio,json,sys
from pathlib import Path
from nebula.v3.database import Database
from nebula.v3.database_pool import PoolSettings
from nebula.v3.deployments import DeploymentCoordinator
from nebula.v3.runtime_processes import RuntimeProcessHost

async def main():
    config=json.loads(Path(sys.argv[1]).read_text())
    settings=PoolSettings(**config['settings'])
    database=Database(config['database'],pool_settings=settings)
    host=RuntimeProcessHost(DeploymentCoordinator(database),Path(config['root']),pool_settings=settings,operator_token=config['token'])
    await host.start()
    identity=await host.spawn('v1','execution')
    # Publish atomically: the test reads the file as soon as it exists.
    staged=Path(config['ready']+'.tmp')
    staged.write_text(identity.model_dump_json())
    staged.replace(config['ready'])
    if config.get('graceful_exit'):
        await host.close()
        await database.dispose()
        return
    await asyncio.Event().wait()

asyncio.run(main())
"""


@pytest.fixture
async def managed(location, tmp_path):
    database = Database(location, pool_settings=_SETTINGS)
    store = NebulaStore(database)
    for project in ("admitted-project", "synthetic-project"):
        await store.create(Engagement(id=project, name="Synthetic process fixture"))
    coordinator = DeploymentCoordinator(database)
    data = tmp_path / "core"
    retained = ReleaseStore(tmp_path / "retained")
    host = RuntimeProcessHost(
        coordinator, data, pool_settings=_SETTINGS, operator_token=_TOKEN
    )
    hosts = [host]
    await host.start()

    async def stage(version, program=None, *, features=()):
        source = tmp_path / ("application-" + version)
        digest = bundle(
            source,
            version=version,
            code=(
                "#!"
                + sys.executable
                + "\n"
                # The detached environment removes PYTHONPATH; pin the source
                # under test so a venv without an installed package still runs it.
                + "import sys\nsys.path.insert(0, "
                + repr(_SOURCE)
                + ")\n"
                + (program if program is not None else _WORKER)
            ).encode(),
            features=features,
        )
        manifest, installed = retained.install(source, expected_manifest_sha256=digest)
        await coordinator.stage(manifest, installed, digest)
        return source, installed

    def new_host():
        replacement = RuntimeProcessHost(
            coordinator, data, pool_settings=_SETTINGS, operator_token=_TOKEN
        )
        hosts.append(replacement)
        return replacement

    try:
        yield SimpleNamespace(
            host=host,
            hosts=hosts,
            coordinator=coordinator,
            data=data,
            stage=stage,
            new_host=new_host,
            database=database,
            store=store,
        )
    finally:
        async with database.session() as session:
            rows = list(await session.scalars(select(RuntimeProcessRow)))
        for row in rows:
            if not row.pid or not same_process(row.pid, row.process_birth):
                continue
            client = await host.rpc(row.runtime_id)
            try:
                await client.call("worker.shutdown", {}, timeout=2)
            except Exception:
                signal_process(row.pid, row.process_birth, signal.SIGKILL)
            finally:
                await client.close()
            async with asyncio.timeout(5):
                while same_process(row.pid, row.process_birth):
                    await asyncio.sleep(0.02)
        for current in hosts:
            for child in current.children.values():
                await asyncio.to_thread(child.wait, timeout=5)
            await current.close()
        sockets = host.socket_root
        if sockets is not None:
            shutil.rmtree(sockets)
        for path in retained.root.rglob("*"):
            if path.is_dir():
                path.chmod(0o700)
        await store.event_history.close()
        await database.dispose()


@pytest.mark.parametrize(
    "frame",
    [
        b"",
        b'{"operator_token":"synthetic-secret","identity":{}}\n',
        b"x" * (64 * 1024 + 1),
    ],
    ids=["empty", "invalid-model", "oversized"],
)
def test_invalid_private_bootstrap_is_bounded_and_does_not_report_credentials(frame):
    with pytest.raises(RuntimeIpcError) as error:
        read_worker_bootstrap(BytesIO(frame))
    assert "synthetic-secret" not in str(error.value)
    assert "no execution was started" in str(error.value)


async def test_only_one_supervisor_holds_a_data_directory(managed):
    replacement = managed.new_host()
    with pytest.raises(BlockingIOError):
        await replacement.start()
    assert managed.host.lock.descriptor is not None


async def test_worker_survives_host_close_and_is_rediscovered_with_retained_assets(
    managed,
):
    source, installed = await managed.stage("v1")
    identity = await managed.host.spawn("v1", "execution")
    assert identity is not None
    assert identity.process_birth == process_birth(identity.pid)
    arguments = Path(f"/proc/{identity.pid}/cmdline").read_bytes()
    assert _TOKEN.encode() not in arguments
    assert b"runtime-worker" in arguments
    shutil.rmtree(source)
    await managed.host.close()
    assert same_process(identity.pid, identity.process_birth)
    replacement = managed.new_host()
    await replacement.start()
    observed = await replacement.rediscover()
    assert len(observed) == 1 and observed[0].reachable
    assert observed[0].identity == identity and observed[0].process_state == "alive"
    assert (installed / "nebula-core").is_file()


@pytest.mark.parametrize("role", ["api", "execution"])
async def test_graceful_retirement_reaps_only_an_empty_worker(managed, role):
    await managed.stage("v1")
    identity = await managed.host.spawn("v1", role)
    assert await managed.host.retire(identity.runtime_id, timeout=5) == identity
    assert not same_process(identity.pid, identity.process_birth)
    async with managed.database.session() as session:
        row = await session.get(RuntimeProcessRow, identity.runtime_id)
        assert row.state == "retired"


async def test_real_api_role_requires_both_private_channel_and_public_auth(managed):
    await managed.stage("v1", _API_WORKER)
    identity = await managed.host.spawn("v1", "api")
    rpc = await managed.host.rpc(identity.runtime_id)
    try:
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=identity.endpoint[7:]),
            base_url="http://private-runtime",
            trust_env=False,
        ) as client:
            assert (
                await client.get(
                    "/api/v1/deployment/status",
                    headers={"Authorization": "Bearer " + _TOKEN},
                )
            ).status_code == 401
            assert (
                await client.get(
                    "/api/v1/deployment/status",
                    headers=internal_headers(rpc.secret, "http"),
                )
            ).status_code == 401
            headers = [
                *internal_headers(rpc.secret, "http"),
                (b"authorization", ("Bearer " + _TOKEN).encode()),
            ]
            response = await client.get("/api/v1/deployment/status", headers=headers)
            assert response.status_code == 200
            assert response.json()["protocol"] == "nebula.runtime/v1"
    finally:
        await rpc.close()
    await managed.host.retire(identity.runtime_id, timeout=5)


async def test_real_api_promotion_keeps_old_worker_until_replacement_is_ready(managed):
    await managed.stage("v1", _API_WORKER)
    await managed.stage("v2", _API_WORKER)
    first = await managed.host.spawn("v1", "api")
    status = await managed.coordinator.status()
    await managed.coordinator.promote_api(
        first.runtime_id, expected_revision=status.revision
    )
    with pytest.raises(CoordinationConflict, match="promote another API"):
        await managed.host.retire(first.runtime_id, timeout=5)
    assert same_process(first.pid, first.process_birth)
    second = await managed.host.spawn("v2", "api")
    status = await managed.coordinator.status()
    await managed.coordinator.promote_api(
        second.runtime_id, expected_revision=status.revision
    )
    await managed.host.retire(first.runtime_id, timeout=5)
    assert same_process(second.pid, second.process_birth)
    assert (await managed.coordinator.status()).api_version == "v2"
    # The fixture has no public supervisor listener. Clearing its synthetic
    # promotion explicitly allows normal teardown of the last API process.
    from nebula.v3.database import DeploymentHostRow

    async with managed.database.session() as session:
        host = await session.get(DeploymentHostRow, "host")
        host.api_runtime_id = None
    await managed.host.retire(second.runtime_id, timeout=5)


async def test_two_failed_real_starts_do_not_prevent_a_later_version(managed):
    for version in ("fail-one", "fail-two"):
        await managed.stage(version)
        with pytest.raises(StartAborted, match="startup exited"):
            await managed.host.spawn(version, "execution", timeout=5)
    await managed.stage("v3")
    assert await managed.host.spawn("v3", "execution") is not None
    assert (await managed.coordinator.status()).resident_versions == ["v3"]


async def test_published_worker_survives_cancellation_after_committed_readiness(
    managed, monkeypatch
):
    await managed.stage("v1")
    publish = managed.coordinator.worker_ready
    admitted = []

    async def lose_response(identity):
        await publish(identity)
        lease = await managed.coordinator.coordination.claim_project(
            "admitted-project", identity.runtime_id
        )
        admitted.append((identity, lease))
        raise asyncio.CancelledError()

    monkeypatch.setattr(managed.coordinator, "worker_ready", lose_response)
    with pytest.raises(asyncio.CancelledError):
        await managed.host.spawn("v1", "execution")
    identity, lease = admitted[0]
    assert same_process(identity.pid, identity.process_birth)
    assert not await managed.coordinator.begin_start_abort(identity.runtime_id)
    async with managed.coordinator.coordination.fenced(lease):
        pass


async def test_refused_third_version_does_not_create_an_orphan_credential(managed):
    for version in ("v1", "v2", "v3"):
        await managed.stage(version)
    await managed.host.spawn("v1", "execution")
    await managed.host.spawn("v2", "execution")
    before = set(managed.host.credentials.directory.iterdir())
    assert await managed.host.spawn("v3", "execution") is None
    assert set(managed.host.credentials.directory.iterdir()) == before
    api = await managed.host.spawn("v3", "api")
    status = await managed.coordinator.status()
    await managed.coordinator.promote_api(
        api.runtime_id, expected_revision=status.revision
    )
    result = await managed.coordinator.status()
    assert result.api_version == "v3" and result.resident_versions == ["v1", "v2"]


async def test_nonreading_bootstrap_child_cannot_block_supervisor_timeouts(
    managed, monkeypatch
):
    await managed.stage("slow", program="import time; time.sleep(5)\n")
    original = subprocess.Popen

    def small_pipe(*args, **kwargs):
        return original(*args, **{**kwargs, "pipesize": 4096})

    monkeypatch.setattr("nebula.v3.runtime_processes.subprocess.Popen", small_pipe)
    managed.host.operator_token = "synthetic-" + "x" * (48 * 1024)
    before = time.monotonic()
    tick = asyncio.create_task(asyncio.sleep(0.05))
    try:
        # The timed-out start is aborted and proven gone, so it is reported
        # as a no-effect refusal that callers may retry.
        with pytest.raises(StartAborted) as aborted:
            await managed.host.spawn("slow", "execution", timeout=0.2)
        assert isinstance(aborted.value.__cause__, TimeoutError)
        await tick
        assert time.monotonic() - before < 2
        assert (await managed.coordinator.status()).resident_versions == []
    finally:
        await tick


@pytest.mark.parametrize("graceful_exit", [False, True])
async def test_actual_supervisor_process_exit_leaves_worker_reachable(
    managed, tmp_path, graceful_exit
):
    from dataclasses import asdict
    from nebula.v3.deployment_protocol import WorkerIdentity

    await managed.stage("v1")
    await managed.host.close()
    config = tmp_path / "parent.json"
    ready = tmp_path / "parent-ready.json"
    config.write_text(
        json.dumps(
            {
                "root": str(managed.data),
                "database": managed.database.url,
                "settings": asdict(_SETTINGS),
                "token": _TOKEN,
                "ready": str(ready),
                "graceful_exit": graceful_exit,
            }
        )
    )
    config.chmod(0o600)
    script = tmp_path / "supervisor.py"
    script.write_text(_PARENT)
    parent = None
    with (tmp_path / "parent.log").open("wb") as output:
        try:
            parent = subprocess.Popen(
                [sys.executable, str(script), str(config)],
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            birth = process_birth(parent.pid)
            deadline = time.monotonic() + 15
            while not ready.exists():
                assert parent.poll() is None, (tmp_path / "parent.log").read_text()
                assert time.monotonic() < deadline, (
                    tmp_path / "parent.log"
                ).read_text()
                await asyncio.sleep(0.05)
            identity = WorkerIdentity.model_validate_json(ready.read_bytes())
            if not graceful_exit:
                assert signal_process(parent.pid, birth, signal.SIGKILL)
            await asyncio.to_thread(parent.wait, timeout=5)
            assert same_process(identity.pid, identity.process_birth)
            replacement = managed.new_host()
            await replacement.start()
            observed = await replacement.rediscover()
            assert (
                len(observed) == 1
                and observed[0].reachable
                and observed[0].identity == identity
            )
            lease = await managed.coordinator.coordination.claim_project(
                "synthetic-project", identity.runtime_id
            )
            async with managed.coordinator.coordination.fenced(lease):
                pass
        finally:
            if parent is not None and parent.poll() is None:
                signal_process(parent.pid, process_birth(parent.pid), signal.SIGKILL)
                await asyncio.to_thread(parent.wait, timeout=5)


async def test_start_returns_committed_worker_after_identity_client_close_fails(
    managed, monkeypatch
):
    await managed.stage("v1")
    original = managed.host.rpc
    armed = True

    async def failing_close(runtime_id):
        nonlocal armed
        client = await original(runtime_id)
        if armed:
            armed = False
            close = client.close

            async def lost_close():
                await close()
                raise TimeoutError("synthetic identity client cleanup failure")

            client.close = lost_close
        return client

    monkeypatch.setattr(managed.host, "rpc", failing_close)
    identity = await managed.host.spawn("v1", "execution")
    assert identity is not None
    assert same_process(identity.pid, identity.process_birth)
    async with managed.database.session() as session:
        row = await session.get(RuntimeProcessRow, identity.runtime_id)
        assert row.state == "ready"
        assert (row.pid, row.process_birth) == (identity.pid, identity.process_birth)


@pytest.mark.parametrize("error_type", [RuntimeError, asyncio.CancelledError])
async def test_migration_admission_checkpoint_failure_closes_and_joins_child(
    monkeypatch, tmp_path, error_type
):
    import nebula.v3.runtime_processes as processes

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, *args):
            return SimpleNamespace(install_path=str(tmp_path), manifest_sha256="a" * 64)

    closed, joined, communicated = [], [], []
    child = SimpleNamespace(
        pid=12345, stdin=SimpleNamespace(close=lambda: closed.append(True))
    )

    async def wait():
        assert closed == [True]
        joined.append(True)

    async def communicate(*args):
        communicated.append(True)
        pytest.fail("bootstrap must not be sent after checkpoint failure")

    child.wait, child.communicate = wait, communicate

    async def spawn(*args, **kwargs):
        return child

    async def checkpoint(**values):
        if values["phase"] == "migration_admitted":
            raise error_type("synthetic admission checkpoint failure")

    async def preflight(*args, **kwargs):
        return {"current_head": "old-head", "schema": 5}

    root = RuntimeProcessHost.__new__(RuntimeProcessHost)
    root._launch = asyncio.Lock()
    root.closed = False
    root.lifetimes = processes.LifetimeLocks(tmp_path)
    root.lock = SimpleNamespace(descriptor=1)
    root.coordinator = SimpleNamespace(
        database=SimpleNamespace(session=Session, url="sqlite:///synthetic"),
        migration_preflight=preflight,
    )
    monkeypatch.setattr(
        processes.ReleaseStore,
        "verify",
        lambda *a, **k: SimpleNamespace(
            migration_head="new-head", core_executable="synthetic"
        ),
    )
    monkeypatch.setattr(processes.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(processes, "detached_worker_environment", lambda *a: {})
    monkeypatch.setattr(processes, "process_birth", lambda pid: "synthetic-birth")
    monkeypatch.setattr(processes, "operation_checkpoint", checkpoint)
    with pytest.raises(error_type, match="synthetic admission"):
        await root.migrate("v2", expected_revision=1)
    assert closed == [True] and joined == [True] and communicated == []


def _with_grandchild(marker: Path) -> str:
    """The inert worker, first starting a grandchild in its own session."""
    return (
        "import subprocess\n"
        "_grandchild = subprocess.Popen(['sleep', '300'])\n"
        f"open({str(marker)!r}, 'w').write(str(_grandchild.pid))\n" + _WORKER
    )


async def _expire_lease(managed, runtime_id, *, overdue_ms):
    from nebula.v3.database import RuntimeInstanceRow

    async with managed.database.session() as session:
        now = await managed.coordinator.coordination._clock_ms(session)
        row = await session.get(RuntimeInstanceRow, runtime_id)
        row.lease_expires_at_ms = now - overdue_ms


def _zombie(pid):
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


@pytest.fixture(params=["pidfd", "no_pidfd"])
def pidfd_mode(request, monkeypatch):
    """Both the pidfd path and the birth-checked path of hosts without one."""
    from tests.v3.test_process_identity import forget_pidfd_probe

    if request.param == "no_pidfd":
        # As on a Python built without os.pidfd_open (macOS, some 3.11 builds).
        monkeypatch.delattr(os, "pidfd_open", raising=False)
        monkeypatch.delattr(signal, "pidfd_send_signal", raising=False)
    forget_pidfd_probe()
    yield request.param
    monkeypatch.undo()
    forget_pidfd_probe()


async def test_frozen_execution_worker_is_killed_with_its_session_after_grace(
    managed, tmp_path, monkeypatch, pidfd_mode
):
    recorded = []
    monkeypatch.setattr(
        "nebula.v3.runtime_processes.record_diagnostic",
        lambda *args, **fields: recorded.append((args, fields)),
    )
    marker = tmp_path / "grandchild.pid"
    await managed.stage("v1", _with_grandchild(marker))
    identity = await managed.host.spawn("v1", "execution")
    grandchild = int(marker.read_text())
    grandchild_birth = process_birth(grandchild)
    assert grandchild_birth is not None
    os.kill(identity.pid, signal.SIGSTOP)
    try:
        # A live lease, or one lapsed less than the grace, keeps the process.
        assert not await managed.host.retire_unresponsive(identity, grace_ms=15_000)
        await _expire_lease(managed, identity.runtime_id, overdue_ms=5_000)
        assert not await managed.host.retire_unresponsive(identity, grace_ms=15_000)
        assert same_process(identity.pid, identity.process_birth)
        observed = {
            worker.runtime_id: worker for worker in await managed.host.rediscover()
        }
        assert observed[identity.runtime_id].process_state == "alive"
        assert not observed[identity.runtime_id].reachable

        await _expire_lease(managed, identity.runtime_id, overdue_ms=20_000)
        assert await managed.host.retire_unresponsive(identity, grace_ms=15_000)
    finally:
        if same_process(identity.pid, identity.process_birth):
            os.kill(identity.pid, signal.SIGCONT)
    # The worker is reaped (not a zombie) and its grandchild died with it.
    assert not Path(f"/proc/{identity.pid}").exists()
    assert identity.runtime_id not in managed.host.children
    async with asyncio.timeout(5):
        while process_birth(grandchild) == grandchild_birth:
            await asyncio.sleep(0.02)
    observed = {worker.runtime_id: worker for worker in await managed.host.rediscover()}
    assert observed[identity.runtime_id].process_state == "gone"
    ((args, fields),) = recorded
    assert args[2] == "runtime.worker.unresponsive_retired"
    assert fields["metadata"]["entity_id"] == identity.runtime_id
    assert fields["metadata"]["count"] == 2
    assert "liveness call failed" in fields["safe_failure_cause"]


async def test_responsive_api_or_unverified_worker_is_never_force_retired(
    managed, pidfd_mode
):
    await managed.stage("v1")
    execution = await managed.host.spawn("v1", "execution")
    api = await managed.host.spawn("v1", "api")
    for identity in (execution, api):
        await _expire_lease(managed, identity.runtime_id, overdue_ms=60_000)
    # The execution worker still answers its liveness call.
    assert not await managed.host.retire_unresponsive(execution, grace_ms=15_000)
    assert same_process(execution.pid, execution.process_birth)
    os.kill(api.pid, signal.SIGSTOP)
    os.kill(execution.pid, signal.SIGSTOP)
    try:
        assert not await managed.host.retire_unresponsive(api, grace_ms=15_000)
        assert same_process(api.pid, api.process_birth)
        # An identity that is not this kernel incarnation is never signalled.
        stale = execution.model_copy(update={"process_birth": "linux:other:1"})
        assert not await managed.host.retire_unresponsive(stale, grace_ms=15_000)
        assert same_process(execution.pid, execution.process_birth)
    finally:
        for identity in (execution, api):
            os.kill(identity.pid, signal.SIGCONT)


async def test_exited_worker_is_reaped_and_reported_gone(managed, pidfd_mode):
    await managed.stage("v1")
    identity = await managed.host.spawn("v1", "execution")
    signal_process(identity.pid, identity.process_birth, signal.SIGKILL)
    async with asyncio.timeout(5):
        while not _zombie(identity.pid):
            await asyncio.sleep(0.02)
    observed = {worker.runtime_id: worker for worker in await managed.host.rediscover()}
    assert observed[identity.runtime_id].process_state == "gone"
    # Rediscovery collects the exit status once the last thread has ended
    # (a killed multi-threaded leader shows as a zombie slightly earlier).
    async with asyncio.timeout(5):
        while Path(f"/proc/{identity.pid}").exists():
            await managed.host.rediscover()
            await asyncio.sleep(0.05)
    assert identity.runtime_id not in managed.host.children


async def test_stopped_overdue_source_ends_its_leases_at_once(managed, pidfd_mode):
    from nebula.v3.database import ProjectOwnershipRow, RuntimeInstanceRow

    await managed.stage("v1")
    execution = await managed.host.spawn("v1", "execution")
    lease = await managed.coordinator.coordination.claim_project(
        "synthetic-project", execution.runtime_id
    )
    await managed.host.stop_overdue_source(execution.runtime_id)
    async with managed.database.session() as session:
        owner = await session.get(ProjectOwnershipRow, "synthetic-project")
        instance = await session.get(RuntimeInstanceRow, execution.runtime_id)
    # Recovery may start now; the grant it reconciles is unchanged.
    assert owner.lease_expires_at_ms == 0
    assert (owner.runtime_id, owner.fencing_token) == (
        lease.runtime_id,
        lease.fencing_token,
    )
    assert instance.lease_expires_at_ms == 0


async def test_overdue_source_is_stopped_and_the_api_worker_never_is(
    managed, pidfd_mode
):
    await managed.stage("v1")
    execution = await managed.host.spawn("v1", "execution")
    api = await managed.host.spawn("v1", "api")
    async with managed.database.session() as session:
        host = await session.get(DeploymentHostRow, "host")
        assert host is not None
        host.api_runtime_id = api.runtime_id
    with pytest.raises(RuntimeIpcError):
        await managed.host.stop_overdue_source(api.runtime_id)
    assert same_process(api.pid, api.process_birth)
    # A live, responsive worker with an unexpired lease is still stopped: the
    # deployment already spent its grace period waiting for it.
    assert await managed.host.stop_overdue_source(execution.runtime_id) >= 1
    assert not same_process(execution.pid, execution.process_birth)
    assert execution.runtime_id not in managed.host.children
    with pytest.raises(RuntimeIpcError):
        await managed.host.stop_overdue_source("unknown-runtime")
    # Let the fixture tear down its API worker normally.
    async with managed.database.session() as session:
        host = await session.get(DeploymentHostRow, "host")
        if host is not None:
            host.api_runtime_id = None
