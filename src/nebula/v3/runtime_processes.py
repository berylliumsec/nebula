"""Retained worker launch and rediscovery without desktop-owned lifetimes."""

from __future__ import annotations

import asyncio
from builtins import BaseExceptionGroup
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
from typing import BinaryIO, IO, Literal, TYPE_CHECKING
from uuid import uuid4

import httpx
from pydantic import Field, SecretStr
from sqlalchemy import select

from .database import (
    DeploymentHostRow,
    DeploymentReceiptRow,
    ProjectOwnershipRow,
    RuntimeInstanceRow,
    RuntimeProcessRow,
    RuntimeReleaseRow,
)
from .async_utils import finish_cleanup
from .database_pool import PoolSettings
from .deployment_recovery import checkpoint as operation_checkpoint
from .deployment_protocol import IPC_PROTOCOL, ReleaseManifest, WorkerIdentity
from .deployments import DeploymentCoordinator
from .domain import NebulaModel
from .diagnostics import record_caught_exception, record_diagnostic
from .process_identity import (
    ProcessIdentityUnavailable,
    birth_boot,
    declare_ended_origins,
    kill_process_session,
    origin_boot,
    origin_from_previous_boot,
    process_birth,
    process_origin,
    same_process,
    signal_process,
)
from .release_store import ReleaseStore
from .runtime_coordination import (
    LEASE_MS,
    CoordinationConflict,
    ProjectLease,
    StartAborted,
)
from .runtime_ipc import RuntimeCredentials, RuntimeIpcError, RuntimeRpcClient

if TYPE_CHECKING:
    from .runtime_host_services import HostSharedServices

ORIGIN_MARKER = "process-origin.json"
# Each worker and migration holds a shared flock on its own file here until it
# exits. Unlike a PID, the lock can be checked from another PID namespace, so a
# restarted or replaced Core container can tell whether old workers still run.
LIFETIME_DIRECTORY = "alive"
# Bounds the marker; its reader (also in older releases) accepts 4096 bytes.
MAX_ENDED_ORIGINS = 24
# A worker that died with the previous boot stops renewing within one lease.
PREVIOUS_BOOT_LEASE_WAIT_SECONDS = LEASE_MS / 1000 + 5


NAMESPACE_CHANGE_ADVICE = (
    "Workers recorded in the previous namespace are still running or cannot be "
    "shown to have ended, so they are retained. If Core runs in a container, "
    "stop its previous container and start Core again; workers started by an "
    "older release without this check need one restart of the host"
)


def _unresponsive_worker_grace_ms() -> int:
    raw = os.getenv("NEBULA_V3_UNRESPONSIVE_WORKER_GRACE_SECONDS")
    try:
        seconds = float(raw) if raw else 15.0
    except ValueError:
        # diagnostic-expected: an unparseable override keeps the documented default.
        seconds = 15.0
    return int(min(max(seconds, 5.0), 600.0) * 1000)


# An execution worker whose lease lapsed this long ago (on the database clock)
# and that also fails a fresh liveness call is frozen or hung: a live worker
# renews every five seconds on the same event loop that serves its control
# socket, and a lapsed lease can never be renewed again, so the worker could
# only exit. The supervisor then SIGKILLs its verified session so dead-owner
# recovery can run. Override with NEBULA_V3_UNRESPONSIVE_WORKER_GRACE_SECONDS
# (clamped to 5..600 s; default 15 s).
UNRESPONSIVE_WORKER_GRACE_MS = _unresponsive_worker_grace_ms()
# How long the liveness call may take before the worker counts as unresponsive.
UNRESPONSIVE_WORKER_PROBE_SECONDS = 5.0


def _private_directory(details: os.stat_result | None) -> bool:
    """An lstat result for a real directory only this user can enter or write."""
    return (
        details is not None
        and stat.S_ISDIR(details.st_mode)
        and details.st_uid == os.getuid()
        and not details.st_mode & 0o077
    )


def _new_socket_root() -> Path:
    """Create a fresh owner-only socket directory; never reuse a recorded path.

    It stays under /tmp: socket paths must fit AF_UNIX's ~108-byte limit, which
    arbitrary data roots can exceed, and $XDG_RUNTIME_DIR disappears at logout
    without linger while detached workers keep running. Losing /tmp contents
    at boot is handled by replacing this directory, never by recreating it.
    """
    return Path(tempfile.mkdtemp(prefix="nebula-ipc-", dir="/tmp"))


class WorkerBootstrap(NebulaModel):
    protocol: Literal["nebula.runtime/v1"] = IPC_PROTOCOL
    identity: WorkerIdentity
    data_root: str
    release_root: str
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    database: str = Field(repr=False)
    credential_reference: str
    credential_directory: str
    process_origin: str | None
    pool_settings: dict | None = None
    operator_token: SecretStr | None = Field(default=None, repr=False)

    def private_frame(self) -> bytes:
        values = self.model_dump(mode="json", exclude={"operator_token"})
        values["operator_token"] = (
            self.operator_token.get_secret_value() if self.operator_token else None
        )
        frame = (
            json.dumps(values, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        )
        if len(frame) > 64 * 1024:
            raise ValueError("worker bootstrap exceeds its private channel bound")
        return frame


class MigrationBootstrap(NebulaModel):
    release_root: str
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    database: str = Field(repr=False)
    expected_schema: int
    expected_head: str


def read_worker_bootstrap(source: BinaryIO) -> WorkerBootstrap:
    raw = source.readline(64 * 1024 + 1)
    try:
        if len(raw) > 64 * 1024 or not raw.endswith(b"\n"):
            raise ValueError("incomplete bootstrap")
        return WorkerBootstrap.model_validate_json(raw)
    except ValueError:
        # The frame may contain database and operator credentials. Do not let
        # a validation exception include its input in a diagnostic traceback.
        raise RuntimeIpcError(
            "Invalid private worker bootstrap; no execution was started"
        ) from None


async def validate_worker_binding(
    bootstrap: WorkerBootstrap, coordinator: DeploymentCoordinator
) -> bytes:
    """No service construction precedes the host's committed PID binding."""
    identity = bootstrap.identity
    if identity.pid != os.getpid() or not same_process(
        identity.pid, identity.process_birth
    ):
        raise RuntimeIpcError("worker bootstrap does not identify this OS process")
    if (
        bootstrap.process_origin is not None
        and bootstrap.process_origin != process_origin()
    ):
        raise RuntimeIpcError("worker bootstrap belongs to another process namespace")
    async with coordinator.database.session() as session:
        row = await session.get(RuntimeProcessRow, identity.runtime_id)
        if (
            row is None
            or row.state != "starting"
            or (
                row.pid,
                row.process_birth,
                row.version,
                row.role,
                row.endpoint,
                row.credential_reference,
            )
            != (
                identity.pid,
                identity.process_birth,
                identity.version,
                identity.role,
                identity.endpoint,
                bootstrap.credential_reference,
            )
        ):
            raise RuntimeIpcError(
                "worker incarnation was not bound or its startup was cancelled"
            )
        release = await session.get(RuntimeReleaseRow, identity.version)
        if (
            release is None
            or release.manifest_sha256 != bootstrap.manifest_sha256
            or Path(release.install_path) != Path(bootstrap.release_root)
        ):
            raise RuntimeIpcError(
                "worker bootstrap differs from the accepted retained release"
            )
    return RuntimeCredentials(Path(bootstrap.credential_directory)).read(
        bootstrap.credential_reference
    )


@dataclass(frozen=True)
class ObservedWorker:
    identity: WorkerIdentity | None
    runtime_id: str
    reachable: bool
    process_state: Literal["alive", "gone", "unknown", "unspawned"]
    detail: str


def detached_worker_environment(bundle: Path) -> dict[str, str]:
    values = dict(os.environ)
    for name in (
        "PYTHONPATH",
        "PYTHONHOME",
        "VIRTUAL_ENV",
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "LD_LIBRARY_PATH",
        "LD_LIBRARY_PATH_ORIG",
        "DYLD_LIBRARY_PATH",
    ):
        values.pop(name, None)
    values["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    library = bundle / "lib"
    if library.is_dir():
        values["LD_LIBRARY_PATH"] = str(library)
    return values


async def _write_bootstrap(pipe: IO[bytes], frame: bytes) -> None:
    """Backpressure never blocks the host loop; Popen retains detached lifetime."""
    descriptor = pipe.fileno()
    os.set_blocking(descriptor, False)
    loop = asyncio.get_running_loop()
    remaining = memoryview(frame)
    while remaining:
        try:
            written = os.write(descriptor, remaining)
            remaining = remaining[written:]
        except BlockingIOError:
            # diagnostic-expected: nonblocking bootstrap backpressure waits for writability before retrying.
            ready = loop.create_future()

            def writable():
                if not ready.done():
                    ready.set_result(None)

            loop.add_writer(descriptor, writable)
            try:
                await ready
            finally:
                loop.remove_writer(descriptor)


# A project claimed just before shutdown held admission may still be opening
# its application. It finishes opening (no new work can reach it) and is then
# quiesced, instead of refusing shutdown and reopening admission.
STARTING_PROJECT_WAIT_SECONDS = 30


async def _finish_starting(client, lease, *, timeout=STARTING_PROJECT_WAIT_SECONDS):
    try:
        async with asyncio.timeout(timeout):
            while True:
                status = await client.call("execution.status/v1", {}, timeout=5)
                if (
                    status.get("lease") != asdict(lease)
                    or status.get("state") != "starting"
                ):
                    return
                await asyncio.sleep(0.1)
    except (TimeoutError, httpx.HTTPError, OSError, RuntimeIpcError):
        # diagnostic-expected: quiescence below re-reads the worker and reports why it cannot quiesce.
        return


class CoreAlreadyRunning(RuntimeError):
    """Another supervisor holds this data directory's lock."""


class HostRuntimeLock:
    """Releasing the host lock deliberately leaves independent workers alive."""

    def __init__(self, root: Path):
        if root.is_symlink():
            raise ValueError("runtime roots cannot be symlinks")
        self.root = root.expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        details = self.root.stat()
        if details.st_mode & 0o077 or details.st_uid != os.getuid():
            raise ValueError("the host runtime directory must be owner-only")
        self.descriptor: int | None = None

    def acquire(self):
        import fcntl

        if self.descriptor is not None:
            return
        descriptor = os.open(
            self.root / "supervisor.lock",
            os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            details = os.fstat(descriptor)
            if (
                not stat.S_ISREG(details.st_mode)
                or details.st_uid != os.getuid()
                or details.st_mode & 0o077
            ):
                raise ValueError("the supervisor lock file is not private")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise CoreAlreadyRunning(
                    f"Another Core is running, or still stopping, with the data in "
                    f"{self.root.parent}. Wait until it has exited, then start Core "
                    "again. Nothing was changed."
                ) from error
        except BaseException:
            os.close(descriptor)
            raise
        self.descriptor = descriptor

    def close(self):
        if self.descriptor is not None:
            os.close(self.descriptor)
            self.descriptor = None


class LifetimeLocks:
    """Kernel-released evidence that a spawned process is still running."""

    def __init__(self, root: Path):
        self.root = root / LIFETIME_DIRECTORY

    @contextmanager
    def held(self, name: str) -> Iterator[int]:
        """A locked descriptor to pass to one child; only the child keeps it.

        The lock belongs to the open file, so it lasts until the child exits,
        and needs no cooperation from the (possibly older) release it runs.
        """
        import fcntl

        self.root.mkdir(mode=0o700, exist_ok=True)
        if not _private_directory(os.lstat(self.root)):
            raise ValueError("the worker lifetime directory is not private")
        descriptor = os.open(
            self.root / name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield descriptor
        finally:
            os.close(descriptor)

    def released(self) -> tuple[set[str], set[str]]:
        """Names whose process has ended, and names still held by one."""
        import fcntl

        ended: set[str] = set()
        running: set[str] = set()
        if not self.root.exists():
            return ended, running
        if not _private_directory(os.lstat(self.root)):
            raise ValueError("the worker lifetime directory is not private")
        for path in self.root.iterdir():
            try:
                descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
            except OSError:
                # diagnostic-expected: an entry that is not a lock file proves nothing, so it counts as running.
                running.add(path.name)
                continue
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                ended.add(path.name)
            except BlockingIOError:
                # diagnostic-expected: a held lock is the answer; its process is running.
                running.add(path.name)
            finally:
                os.close(descriptor)
        return ended, running

    def forget(self, names: set[str]) -> None:
        for name in names:
            (self.root / name).unlink(missing_ok=True)


class RuntimeProcessHost:
    def __init__(
        self,
        coordinator: DeploymentCoordinator,
        data_root: Path,
        *,
        pool_settings: PoolSettings | None = None,
        operator_token: str | None = None,
    ):
        self.coordinator = coordinator
        self.data_root = data_root.expanduser().resolve()
        self.root = self.data_root / "runtime"
        self.lock = HostRuntimeLock(self.root)
        self.credentials = RuntimeCredentials(self.root / "credentials")
        self.lifetimes = LifetimeLocks(self.root)
        self.pool_settings, self.operator_token = pool_settings, operator_token
        self._launch = asyncio.Lock()
        self.children: dict[str, subprocess.Popen] = {}
        self.socket_root: Path | None = None
        self.launch_origin: str | None = None
        self.closed = False
        self.shared_services: HostSharedServices | None = None

    async def start(self):
        async with self._launch:
            if self.closed:
                raise RuntimeError("a closed supervisor cannot admit workers")
            if self.socket_root is not None:
                return
            self.lock.acquire()
            try:
                await self.coordinator.database.initialize()
                await self.coordinator.resume_after_shutdown()
                self.launch_origin, self.socket_root = await self._adopt_origin()
                await self._forget_retired_lifetimes()
            except BaseException:
                self.lock.close()
                raise

    async def _adopt_origin(self) -> tuple[str | None, Path]:
        """Read, create, or replace this data root's launch origin under the lock.

        The marker names the process namespace in which recorded worker PIDs
        are meaningful and the private directory that holds worker sockets.
        A different kernel boot, or a namespace of this boot whose workers all
        released their lifetime locks (a restarted or replaced container),
        replaces the recorded origin once no recorded lease is live. A missing
        socket directory alone is replaced without inferring any worker death.
        """
        marker = self.root / ORIGIN_MARKER
        current = process_origin()
        if not marker.exists():
            self._publish_origin(
                {"process_origin": current, "socket_root": str(_new_socket_root())},
                replace=False,
            )
        descriptor = os.open(marker, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "r") as source:
            details = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(details.st_mode)
                or details.st_uid != os.getuid()
                or details.st_mode & 0o077
            ):
                raise ValueError("the process-origin marker is not private")
            document = json.loads(source.read(4096))
        recorded = document["process_origin"]
        # A reused namespace number is judged by process birth again.
        ended = [
            origin for origin in document.get("ended_origins", ()) if origin != current
        ]
        sockets = Path(document["socket_root"])
        socket_details: os.stat_result | None
        try:
            socket_details = os.lstat(sockets)
        except FileNotFoundError:
            # diagnostic-expected: a missing socket directory is classified below and never proves worker death.
            socket_details = None
        if origin_from_previous_boot(recorded, current):
            # Every worker launched on that boot ended with its kernel, unless
            # this data root was copied to a host sharing the database or the
            # boot id is virtualised; a live lease shows either case.
            await self._await_recorded_leases()
            reason = "previous_boot"
            ended = []
        elif recorded != current and await self._namespace_ended(recorded, current):
            await self._await_recorded_leases()
            reason = "namespace_ended"
            ended = [*(item for item in ended if item != recorded), recorded][
                -MAX_ENDED_ORIGINS:
            ]
        elif not _private_directory(socket_details) and recorded == current:
            # Boot cleanup or /tmp ageing removed it, and another user may have
            # recreated the public path. Never reuse, repair or delete it: live
            # same-boot workers stay unreachable and retained, and only new
            # workers use the new root. An unreadable origin (None) stays None.
            reason = (
                "socket_root_missing"
                if socket_details is None
                else "socket_root_untrusted"
            )
        elif not _private_directory(socket_details):
            raise CoordinationConflict(
                "Worker sockets are missing or not private and this supervisor "
                "runs in another process namespace on the same boot. "
                + NAMESPACE_CHANGE_ADVICE
            )
        else:
            reason = None
        if reason is not None:
            fresh = _new_socket_root()
            try:
                self._publish_origin(
                    {
                        "process_origin": current,
                        "socket_root": str(fresh),
                        "ended_origins": ended,
                        "replaced": {
                            "reason": reason,
                            "process_origin": recorded,
                            "socket_root": str(sockets),
                        },
                    },
                    replace=True,
                )
            except BaseException:
                fresh.rmdir()
                raise
            record_diagnostic(
                "info",
                "runtime",
                "runtime.process_origin_replaced",
                "The supervisor replaced its worker socket directory after "
                + {
                    "previous_boot": "a host restart.",
                    "namespace_ended": "its container was restarted or replaced.",
                    "socket_root_missing": "the previous directory was removed.",
                    "socket_root_untrusted": "the recorded path was not its private directory.",
                }[reason],
                stage="startup",
                outcome="success",
                operator_detail=(
                    "Workers recorded under the previous kernel boot are "
                    "recovered after their leases expire."
                    if reason == "previous_boot"
                    else "Every worker of the previous container has ended; "
                    "their projects are recovered."
                    if reason == "namespace_ended"
                    else "Workers that are still running stay retained until "
                    "they are verified."
                ),
                # The marker keeps both origins; diagnostics allow only the kind.
                metadata={"kind": reason},
            )
            recorded, sockets = current, fresh
            socket_details = os.lstat(sockets)
        if not _private_directory(socket_details):
            raise ValueError("worker sockets require an owner-only directory")
        declare_ended_origins(ended)
        return recorded, sockets

    async def _unretired_births(self) -> dict[str, str]:
        async with self.coordinator.database.session() as session:
            rows = await session.execute(
                select(RuntimeProcessRow.runtime_id, RuntimeProcessRow.process_birth)
                .where(RuntimeProcessRow.state != "retired")
                .where(RuntimeProcessRow.pid > 0)
            )
            return {runtime_id: birth for runtime_id, birth in rows}

    async def _namespace_ended(self, recorded: str | None, current: str | None) -> bool:
        """Whether no worker of a foreign same-boot namespace can still run.

        The supervisor lock is already held, so its previous holder is gone.
        Every worker recorded on this boot needs a released lifetime lock of
        its own; one launched by a release without these locks proves nothing.
        """
        boot = origin_boot(current)
        if boot is None or origin_boot(recorded) != boot:
            return False
        ended, running = self.lifetimes.released()
        return not running and all(
            runtime_id in ended or birth_boot(birth) not in {boot, None}
            for runtime_id, birth in (await self._unretired_births()).items()
        )

    async def _forget_retired_lifetimes(self) -> None:
        ended, _running = self.lifetimes.released()
        self.lifetimes.forget(ended - set(await self._unretired_births()))

    async def _await_recorded_leases(self) -> None:
        """Wait up to one lease period for every recorded worker's lease to lapse."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + PREVIOUS_BOOT_LEASE_WAIT_SECONDS
        while live := await self._live_leases():
            if loop.time() >= deadline:
                raise CoordinationConflict(
                    f"{len(live)} recorded worker(s) still renew their leases "
                    "although the host or container that ran them ended; "
                    "another host may share this database. Recorded workers are retained"
                )
            await asyncio.sleep(1)

    def _publish_origin(self, document: dict, *, replace: bool) -> None:
        """Write a private marker; rename keeps either the old or new version."""
        marker = self.root / ORIGIN_MARKER
        descriptor, temporary = tempfile.mkstemp(prefix=".origin-", dir=self.root)
        published = False
        try:
            with os.fdopen(descriptor, "w") as output:
                json.dump(document, output)
                output.flush()
                os.fsync(output.fileno())
            if replace:
                os.replace(temporary, marker)
                published = True
            else:
                # Only the first supervisor of a data root creates its origin.
                os.link(temporary, marker)
        finally:
            if not published:
                os.unlink(temporary)
        directory = os.open(self.root, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    async def close(self):
        self.closed = True

        async def drain_launch():
            if self.shared_services is not None:
                await self.shared_services.close()
            async with self._launch:
                for identity, child in list(self.children.items()):
                    if child.poll() is not None:
                        child.wait()
                        self.children.pop(identity)
                # Neither viewer detach nor supervisor replacement signals children.
                self.lock.close()

        await finish_cleanup(drain_launch())

    async def rpc(self, runtime_id: str) -> RuntimeRpcClient:
        async with self.coordinator.database.session() as session:
            row = await session.get(RuntimeProcessRow, runtime_id)
            if row is None:
                raise CoordinationConflict("unknown worker incarnation")
            return RuntimeRpcClient(
                row.endpoint, self.credentials.read(row.credential_reference)
            )

    async def migrate(self, version: str, *, expected_revision: int) -> dict:
        """Run only an accepted release's migrator while this host owns admission."""
        async with self._launch:
            if self.closed or self.lock.descriptor is None:
                raise CoordinationConflict(
                    "migration requires the active supervisor lock"
                )
            plan = await self.coordinator.migration_preflight(
                version, expected_revision=expected_revision
            )
            async with self.coordinator.database.session() as session:
                release = await session.get(RuntimeReleaseRow, version)
                if release is None:
                    raise CoordinationConflict("stage the migration release first")
                bundle, digest = Path(release.install_path), release.manifest_sha256
            manifest = await asyncio.to_thread(
                ReleaseStore.verify, bundle, expected_manifest_sha256=digest
            )
            if manifest.migration_head == plan["current_head"]:
                return {**plan, "state": "current"}
            bootstrap = MigrationBootstrap(
                release_root=str(bundle),
                manifest_sha256=digest,
                database=self.coordinator.database.url,
                expected_schema=plan["schema"],
                expected_head=plan["current_head"],
            )
            await operation_checkpoint(
                phase="migration_spawn_intent", version=version, manifest_sha256=digest
            )
            with self.lifetimes.held(f"migration-{uuid4()}") as lifetime:
                child = await asyncio.create_subprocess_exec(
                    str(bundle / manifest.core_executable),
                    "runtime-migrate",
                    "--bootstrap-stdin",
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    pass_fds=(lifetime,),
                    env=detached_worker_environment(bundle),
                )

            try:
                birth = process_birth(child.pid)
                if birth is None:
                    await child.wait()
                    raise CoordinationConflict(
                        "migration exited before effect admission"
                    )
                await operation_checkpoint(
                    phase="migration_spawned",
                    children=[
                        {
                            "pid": child.pid,
                            "birth": birth,
                            "kind": "migration",
                            "lifetime_lock": True,
                            "process_origin": process_origin(),
                        }
                    ],
                )
                await operation_checkpoint(phase="migration_admitted")

            except BaseException:
                # Bootstrap was not sent: the child cannot migrate. Close its
                # private input and join it before releasing the operation.
                if child.stdin is not None:
                    child.stdin.close()
                await finish_cleanup(child.wait())
                raise

            # A cancelled request does not interrupt a migration halfway. The
            # operation ledger records uncertainty until authoritative readback.
            async def complete():
                output, _errors = await child.communicate(
                    bootstrap.model_dump_json().encode() + b"\n"
                )
                await operation_checkpoint(phase="migration_exited")
                if child.returncode or len(output) > 64 * 1024:
                    raise CoordinationConflict(
                        "The accepted migration did not confirm completion; inspect current schema before retrying"
                    )
                result = json.loads(output.splitlines()[-1])
                observed = await self.coordinator.migration_preflight(
                    version, expected_revision=None
                )
                if observed["current_head"] != manifest.migration_head:
                    raise CoordinationConflict(
                        "Migration completion differs from the database head"
                    )
                return {**observed, "state": "migrated", "migration": result}

            return await finish_cleanup(complete())

    async def spawn(
        self, version: str, role: Literal["api", "execution"], *, timeout: float = 20
    ) -> WorkerIdentity | None:
        async with self._launch:
            if self.closed or self.lock.descriptor is None or self.socket_root is None:
                raise RuntimeError(
                    "acquire the active supervisor lock before launching workers"
                )
            # A pidfd pins a worker for cleanup where the kernel offers one;
            # other hosts signal only after re-reading the recorded birth.
            if not sys.platform.startswith("linux"):
                raise CoordinationConflict(
                    "Detached startup requires verified process cleanup on this host; configure a supported worker agent before admission"
                )
            own_birth = process_birth(os.getpid())
            if own_birth is None or not signal_process(os.getpid(), own_birth, 0):
                raise CoordinationConflict(
                    "This host cannot verify detached-process cleanup before admission"
                )
            if (
                self.launch_origin is not None
                and self.launch_origin != process_origin()
            ):
                raise CoordinationConflict(
                    "process namespace changed. " + NAMESPACE_CHANGE_ADVICE
                )
            async with self.coordinator.database.session() as session:
                row = await session.get(RuntimeReleaseRow, version)
                if row is None:
                    raise CoordinationConflict(
                        "stage the immutable bundle before launch"
                    )
                bundle, digest = Path(row.install_path), row.manifest_sha256
                accepted = ReleaseManifest.model_validate(row.manifest)
            manifest = await asyncio.to_thread(
                ReleaseStore.verify, bundle, expected_manifest_sha256=digest
            )
            if manifest != accepted:
                raise CoordinationConflict(
                    "retained assets differ from the accepted release"
                )
            endpoint = "unix://" + str(
                self.socket_root / (uuid4().hex + ".control.sock")
            )
            reference = str(uuid4())
            runtime_id = await self.coordinator.reserve_worker(
                version, role=role, endpoint=endpoint, credential_reference=reference
            )
            if runtime_id is None:
                return None
            child = None
            identity = None
            try:
                await operation_checkpoint(
                    phase="worker_spawn_intent",
                    runtime_id=runtime_id,
                    version=version,
                    role=role,
                )
                self.credentials.create(reference=reference)
                descriptor = os.open(
                    self.root / (runtime_id + ".log"),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                with (
                    os.fdopen(descriptor, "wb") as output,
                    self.lifetimes.held(runtime_id) as lifetime,
                ):
                    child = subprocess.Popen(
                        [
                            str(bundle / manifest.core_executable),
                            "runtime-worker",
                            "--bootstrap-stdin",
                        ],
                        stdin=subprocess.PIPE,
                        bufsize=0,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        close_fds=True,
                        pass_fds=(lifetime,),
                        env=detached_worker_environment(bundle),
                    )
                self.children[runtime_id] = child
                birth = process_birth(child.pid)
                if birth is None:
                    raise CoordinationConflict("the worker exited before bootstrap")
                identity = WorkerIdentity(
                    runtime_id=runtime_id,
                    version=version,
                    role=role,
                    pid=child.pid,
                    process_birth=birth,
                    endpoint=endpoint,
                )
                await self.coordinator.bind_spawn(identity)
                bootstrap = WorkerBootstrap(
                    identity=identity,
                    data_root=str(self.data_root),
                    release_root=str(bundle),
                    manifest_sha256=digest,
                    database=self.coordinator.database.url,
                    credential_reference=reference,
                    credential_directory=str(self.credentials.directory),
                    process_origin=self.launch_origin,
                    pool_settings=asdict(self.pool_settings)
                    if self.pool_settings
                    else None,
                    operator_token=SecretStr(self.operator_token)
                    if self.operator_token is not None
                    else None,
                )
                await operation_checkpoint(
                    phase="worker_spawned",
                    children=[
                        {
                            "pid": identity.pid,
                            "birth": identity.process_birth,
                            "kind": "worker",
                            "process_origin": process_origin(),
                        }
                    ],
                    runtime_id=runtime_id,
                    endpoint=identity.endpoint,
                )
                assert child.stdin is not None
                async with asyncio.timeout(timeout):
                    await _write_bootstrap(child.stdin, bootstrap.private_frame())
                    child.stdin.close()
                    client = await self.rpc(runtime_id)
                    try:
                        while True:
                            if child.poll() is not None:
                                raise CoordinationConflict(
                                    "worker startup exited; inspect its private diagnostic log"
                                )
                            try:
                                observed = WorkerIdentity.model_validate(
                                    await client.call("worker.identity", {}, timeout=1)
                                )
                            except (OSError, httpx.HTTPError, RuntimeIpcError):
                                # diagnostic-expected: the bounded startup socket probe retries before any operational command is admitted.
                                # No command is dispatched while the socket is starting.
                                await asyncio.sleep(0.05)
                                continue
                            if observed != identity:
                                raise CoordinationConflict(
                                    "readiness belongs to another worker incarnation"
                                )
                            await self.coordinator.worker_ready(identity)
                            return identity
                    finally:
                        await finish_cleanup(client.close())
            except BaseException:

                async def failed_start() -> bool:
                    if not await self.coordinator.begin_start_abort(runtime_id):
                        # A committed ready worker can already own a project.
                        # Rediscover it rather than killing on a lost acknowledgement.
                        return False
                    failures: list[BaseException] = []
                    if child is not None:
                        try:
                            if identity is not None and same_process(
                                identity.pid, identity.process_birth
                            ):
                                signal_process(
                                    identity.pid, identity.process_birth, signal.SIGKILL
                                )
                        except BaseException as error:
                            # diagnostic-expected: preserve this cleanup failure for the BaseExceptionGroup raised after all steps.
                            failures.append(error)
                        try:
                            if child.stdin is not None and not child.stdin.closed:
                                child.stdin.close()
                        except BaseException as error:
                            # diagnostic-expected: preserve this cleanup failure for the BaseExceptionGroup raised after all steps.
                            failures.append(error)
                        try:
                            await asyncio.to_thread(child.wait, timeout=5)
                        except BaseException as error:
                            # diagnostic-expected: preserve this cleanup failure for the BaseExceptionGroup raised after all steps.
                            failures.append(error)
                    try:
                        await self.coordinator.abort_start(runtime_id)
                    except BaseException as error:
                        # diagnostic-expected: preserve this cleanup failure for the BaseExceptionGroup raised after all steps.
                        failures.append(error)
                    if failures:
                        raise BaseExceptionGroup(
                            "Worker startup cleanup did not complete", failures
                        )
                    return True

                aborted = await finish_cleanup(failed_start())
                error = sys.exc_info()[1]
                if (
                    not aborted
                    and isinstance(error, Exception)
                    and identity is not None
                    and await self._committed_ready(identity)
                ):
                    # Readiness committed before the failure (a deadline that
                    # expired while the probe closed, or a lost commit reply).
                    # The worker is started; report it rather than an unknown.
                    return identity
                if aborted and isinstance(error, Exception):
                    # The process is confirmed gone and its reservation
                    # retired, so this start had no effect and may be retried.
                    # Keep the operator-facing reason (for example "worker
                    # startup exited"); other errors are named by type only.
                    reason = (
                        str(error)
                        if isinstance(error, (CoordinationConflict, RuntimeIpcError))
                        else f"The worker did not become ready ({type(error).__name__})"
                    )
                    raise StartAborted(
                        f"{reason}; its start was aborted cleanly and nothing was started"
                    ) from error
                raise

    async def _committed_ready(self, identity: WorkerIdentity) -> bool:
        """Whether SQL records this exact live incarnation as ready."""
        try:
            async with self.coordinator.database.session() as session:
                row = await session.get(
                    RuntimeProcessRow, identity.runtime_id, populate_existing=True
                )
                if row is None:
                    return False
                committed = (
                    row.state,
                    row.pid,
                    row.process_birth,
                    row.version,
                    row.role,
                    row.endpoint,
                )
        except Exception:
            # diagnostic-expected: an unreadable row keeps the original failure; the start stays unconfirmed.
            return False
        return committed == (
            "ready",
            identity.pid,
            identity.process_birth,
            identity.version,
            identity.role,
            identity.endpoint,
        ) and same_process(identity.pid, identity.process_birth)

    async def reconcile_idle_project_retirements(self, *, limit: int = 8) -> list[str]:
        """Finish bounded retirements of quiesced workers.

        Covers idle-project retirements interrupted after quiescence and
        workers a host shutdown quiesced before it was aborted. Callers run
        this only while no host shutdown holds admission.
        """
        if not 1 <= limit <= 32:
            raise ValueError("idle-project retirement limit is outside its bound")
        async with self.coordinator.database.session() as session:
            receipts = list(
                await session.scalars(
                    select(DeploymentReceiptRow)
                    .join(
                        RuntimeProcessRow,
                        RuntimeProcessRow.runtime_id
                        == DeploymentReceiptRow.result["runtime_id"].as_string(),
                    )
                    .where(
                        DeploymentReceiptRow.action == "project.quiesced",
                        DeploymentReceiptRow.result["reason"]
                        .as_string()
                        .in_(("idle_chat_project", "host_shutdown")),
                        RuntimeProcessRow.state != "retired",
                        ~select(ProjectOwnershipRow.project_id)
                        .where(
                            ProjectOwnershipRow.runtime_id
                            == RuntimeProcessRow.runtime_id
                        )
                        .exists(),
                    )
                    .order_by(DeploymentReceiptRow.occurred_at_ms.desc())
                    .limit(limit * 8)
                )
            )
            candidates = []
            seen = set()
            for receipt in receipts:
                runtime_id = receipt.result.get("runtime_id")
                project_id = receipt.result.get("project_id")
                fencing_token = receipt.result.get("fencing_token")
                if (
                    not isinstance(runtime_id, str)
                    or not runtime_id
                    or not isinstance(project_id, str)
                    or not project_id
                    or not isinstance(fencing_token, int)
                    or runtime_id in seen
                ):
                    continue
                seen.add(runtime_id)
                owner = await session.get(ProjectOwnershipRow, project_id)
                if owner is not None and (
                    owner.fencing_token < fencing_token
                    or owner.runtime_id == runtime_id
                ):
                    continue
                process = await session.get(RuntimeProcessRow, runtime_id)
                if process is None or process.state == "retired":
                    continue
                candidates.append((project_id, runtime_id, fencing_token, process))
                if len(candidates) >= limit:
                    break

        retired = []
        for project_id, runtime_id, fencing_token, process in candidates:
            blockers = await self.coordinator.retirement_blockers(runtime_id)
            if blockers:
                continue
            if same_process(process.pid, process.process_birth):
                client = await self.rpc(runtime_id)
                try:
                    status = await client.call("execution.status/v1", {}, timeout=5)
                except (httpx.HTTPError, OSError, RuntimeIpcError):
                    # diagnostic-expected: an unreachable process remains an unverified retirement candidate.
                    continue
                finally:
                    await client.close()
                lease = status.get("lease")
                if (
                    status.get("runtime_id") != runtime_id
                    or status.get("state") != "closed"
                    or status.get("cleanup_complete") is not True
                    or not isinstance(status.get("quiesce_checkpoint"), dict)
                    or lease is None
                    or lease.get("project_id") != project_id
                    or lease.get("fencing_token") != fencing_token
                ):
                    continue
            await self.retire(runtime_id)
            retired.append(runtime_id)
        return retired

    async def retire_idle_project(
        self, project_id: str, *, for_capacity: bool = False
    ) -> bool:
        """Release and retire this project's worker only after its last chat closes.

        The SQL hold fences new project work before the worker is asked to
        quiesce. Lost replies are reconciled from the durable quiescence receipt;
        any uncertain intermediate state retains the worker for review.
        ``for_capacity`` also retires a worker whose project keeps open chats
        but runs nothing, to give its memory to a project waiting for one.
        """
        async with self.coordinator.database.session() as session:
            owner = await session.get(ProjectOwnershipRow, project_id)
            if owner is not None and owner.runtime_id is not None:
                lease = ProjectLease(
                    project_id=project_id,
                    runtime_id=owner.runtime_id,
                    fencing_token=owner.fencing_token,
                )
                runtime_id = owner.runtime_id
            else:
                lease = None
                receipt = await session.scalar(
                    select(DeploymentReceiptRow)
                    .where(
                        DeploymentReceiptRow.action == "project.quiesced",
                        DeploymentReceiptRow.result["project_id"].as_string()
                        == project_id,
                        DeploymentReceiptRow.result["reason"].as_string()
                        == "idle_chat_project",
                    )
                    .order_by(DeploymentReceiptRow.occurred_at_ms.desc())
                    .limit(1)
                )
                if receipt is None:
                    return False
                receipt_runtime_id = receipt.result.get("runtime_id")
                if not isinstance(receipt_runtime_id, str) or not receipt_runtime_id:
                    raise CoordinationConflict(
                        "Idle-project quiescence receipt lacks its runtime identity"
                    )
                runtime_id = receipt_runtime_id
                process = await session.get(RuntimeProcessRow, receipt_runtime_id)
                if process is None or process.state == "retired":
                    return True

        if lease is None:
            # The owner release committed before a lost retirement response.
            # The receipt is exact; begin_retirement still rechecks every
            # runtime owner, resource, command, and capacity reservation.
            await self.retire(runtime_id)
            return True

        # Hold admission only while this worker can quiesce. A handoff or
        # recovery target stays prepared until the supervisor activates it, and
        # a starting or failed worker would only refuse. Each refused hold
        # fails the project's reads and chat admission until it is released.
        client = await self.rpc(runtime_id)
        try:
            current = await client.call("execution.status/v1", {}, timeout=5)
        except (httpx.HTTPError, OSError, RuntimeIpcError):
            # diagnostic-expected: an unreachable worker keeps its project; idle retirement asks again on a later pass.
            return False
        finally:
            await client.close()
        if current.get("lease") != asdict(lease) or current.get("state") not in {
            "ready",
            # A quiescence already under way finishes under the same hold.
            "quiescing",
            "closed",
        }:
            return False

        if not await self.coordinator.request_project_retirement(
            lease, for_capacity=for_capacity
        ):
            return False
        client = await self.rpc(runtime_id)
        try:
            status = await client.call("execution.quiesce/v1", {}, timeout=30)
        finally:
            await client.close()
        if status.get("quiesce_blockers"):
            await self.coordinator.abort_project_retirement(lease, worker_status=status)
            return False
        if (
            status.get("runtime_id") != runtime_id
            or status.get("state") != "closed"
            or status.get("cleanup_complete") is not True
            or not isinstance(status.get("quiesce_checkpoint"), dict)
        ):
            raise CoordinationConflict(
                "Project worker did not prove completed quiescence"
            )
        async with self.coordinator.database.session() as session:
            current = await session.get(ProjectOwnershipRow, project_id)
            if (
                current is None
                or (current.runtime_id, current.fencing_token)
                != (
                    None,
                    lease.fencing_token,
                )
                or current.retirement_requested
            ):
                raise CoordinationConflict(
                    "Project ownership release did not persist after quiescence"
                )
            receipt = await session.scalar(
                select(DeploymentReceiptRow)
                .where(
                    DeploymentReceiptRow.action == "project.quiesced",
                    DeploymentReceiptRow.result["project_id"].as_string() == project_id,
                    DeploymentReceiptRow.result["runtime_id"].as_string() == runtime_id,
                    DeploymentReceiptRow.result["fencing_token"].as_integer()
                    == lease.fencing_token,
                    DeploymentReceiptRow.result["reason"].as_string()
                    == "idle_chat_project",
                )
                .order_by(DeploymentReceiptRow.occurred_at_ms.desc())
                .limit(1)
            )
            if receipt is None:
                raise CoordinationConflict(
                    "Durable idle-project quiescence receipt is missing"
                )
        await self.retire(runtime_id)
        return True

    async def retire(self, runtime_id: str, *, timeout: float = 30) -> WorkerIdentity:
        """Request graceful retirement only after SQL fences every admission.

        An unreachable or slow worker keeps its process slot and retained assets.
        There is no forced termination deadline for a resident runtime.
        """
        if not 0.1 <= timeout <= 300:
            raise ValueError("runtime retirement timeout is outside its bound")
        async with self._launch:
            if self.closed or self.lock.descriptor is None:
                raise RuntimeError(
                    "retirement requires the active supervisor host lock"
                )
            if self.launch_origin is None or self.launch_origin != process_origin():
                raise RuntimeIpcError(
                    "The original process namespace cannot verify retirement"
                )
            completed = await self.coordinator.retirement_readback(runtime_id)
            if completed is not None:
                return completed
            identity = await self.coordinator.begin_retirement(runtime_id)
            client = await self.rpc(runtime_id)
            try:
                try:
                    await client.call("worker.shutdown", {}, timeout=min(timeout, 5))
                except (httpx.HTTPError, OSError, RuntimeIpcError):
                    # diagnostic-expected: a lost shutdown reply is inconclusive; the following OS identity check proves exit.
                    # A lost reply can follow successful shutdown. Only an OS
                    # identity check, never the missing reply, proves exit.
                    pass
            finally:
                await client.close()
            async with asyncio.timeout(timeout):
                while same_process(identity.pid, identity.process_birth):
                    await asyncio.sleep(0.05)
                # A birth from another boot is never found on this kernel;
                # only its lapsed lease shows that no other host still runs it.
                while birth_boot(identity.process_birth) != origin_boot(
                    self.launch_origin
                ) and await self._live_leases([identity.runtime_id]):
                    await asyncio.sleep(0.5)
            child = self.children.get(runtime_id)
            if child is not None:
                await asyncio.to_thread(child.wait, timeout=5)
                self.children.pop(runtime_id, None)
            await self.coordinator.retired(identity)
            return identity

    async def shutdown(self, *, expected_revision: int) -> dict:
        async with self._launch:
            if self.closed or self.lock.descriptor is None:
                raise CoordinationConflict(
                    "shutdown requires the active supervisor lock"
                )
            leases = await self.coordinator.prepare_shutdown(
                expected_revision=expected_revision
            )
        # A lost reply retains the durable admission hold. Explicit retries
        # inspect the same worker grant instead of restarting its application.
        warnings = []
        for lease in leases:
            # Every refusal names its project so the receipt says what to fix.
            label = await self.coordinator.project_label(lease.project_id)
            client = await self.rpc(lease.runtime_id)
            try:
                await _finish_starting(client, lease)
                try:
                    status = await client.call("execution.quiesce/v1", {}, timeout=30)
                except RuntimeIpcError as error:
                    raise RuntimeIpcError(f"{label}: {error}") from error
                except (httpx.HTTPError, OSError) as error:
                    raise RuntimeIpcError(
                        f"{label}: its worker did not confirm quiescence "
                        f"({type(error).__name__}); the shutdown hold is retained"
                    ) from error
                if status.get("quiesce_blockers"):
                    reason = f"{label}: " + "; ".join(status["quiesce_blockers"])
                    await self.coordinator.abort_shutdown(
                        detail="Shutdown is blocked: " + reason
                    )
                    raise CoordinationConflict(reason)
                if (
                    status.get("lease") != asdict(lease)
                    or status.get("state") != "closed"
                    or status.get("cleanup_complete") is not True
                ):
                    failure = status.get("failure")
                    raise CoordinationConflict(
                        f"{label}: idle project cleanup was not verified"
                        + (f" ({failure})" if isinstance(failure, str) else "")
                        + "; retain its shutdown hold"
                    )
                if isinstance(status.get("failure"), str) and status["failure"]:
                    # Verified cleanup, but an in-process service reported a
                    # failed stop; keep it visible in the shutdown receipt.
                    warnings.append(
                        {
                            "project_id": lease.project_id,
                            "runtime_id": lease.runtime_id,
                            "detail": f"{label}: {status['failure']}",
                        }
                    )
            finally:
                await client.close()
        async with self._launch:
            revision = (await self.coordinator.status()).revision
            runtimes = await self.coordinator.begin_shutdown(expected_revision=revision)
        stopped = []
        for runtime_id in runtimes:
            await self.retire(runtime_id)
            stopped.append(runtime_id)
        return {
            "state": "stopped",
            "retired_runtime_ids": stopped,
            **({"cleanup_warnings": warnings} if warnings else {}),
        }

    async def reconcile_processes(self) -> dict:
        """Release only unspawned or positively absent, unowned incarnations."""
        async with self._launch:
            observed = await self.rediscover()
            retired, retained = [], []
            for worker in observed:
                try:
                    if worker.process_state == "unspawned":
                        await self.coordinator.abort_start(worker.runtime_id)
                        retired.append(worker.runtime_id)
                    elif worker.process_state == "gone" and worker.identity is not None:
                        if worker.identity.role == "api":
                            await self.coordinator.retire_missing_api(worker.identity)
                        else:
                            identity = await self.coordinator.begin_retirement(
                                worker.runtime_id
                            )
                            await self.coordinator.retired(identity)
                        retired.append(worker.runtime_id)
                    else:
                        retained.append(
                            {
                                "runtime_id": worker.runtime_id,
                                "state": worker.process_state,
                                "detail": worker.detail,
                            }
                        )
                except CoordinationConflict as error:
                    # diagnostic-expected: a retirement conflict is retained as an explicit reconciliation blocker.
                    if (
                        worker.process_state == "gone"
                        and worker.identity is not None
                        and worker.identity.role == "execution"
                    ):
                        # Its project still names it until expired-owner
                        # recovery recovers or releases that project; until
                        # then it is retained, but never reported ready.
                        await self.coordinator.mark_process_absent(worker.identity)
                    retained.append(
                        {
                            "runtime_id": worker.runtime_id,
                            "state": worker.process_state,
                            "detail": str(error)[:4000],
                        }
                    )
            return {"retired_runtime_ids": retired, "retained": retained}

    async def _live_leases(self, runtime_ids: list[str] | None = None) -> set[str]:
        """Unretired runtimes whose heartbeat lease is live on the database clock.

        Heartbeats never renew an expired lease, so an expired answer stays
        true; it is the only cross-host evidence for a birth from another boot.
        """
        async with self.coordinator.database.session() as session:
            now = await self.coordinator.coordination._clock_ms(session)
            query = (
                select(RuntimeInstanceRow.id)
                .join(
                    RuntimeProcessRow,
                    RuntimeProcessRow.runtime_id == RuntimeInstanceRow.id,
                )
                .where(
                    RuntimeProcessRow.state != "retired",
                    RuntimeInstanceRow.lease_expires_at_ms > now,
                )
            )
            if runtime_ids is not None:
                query = query.where(RuntimeInstanceRow.id.in_(runtime_ids))
            return set(await session.scalars(query))

    async def boot_ended(self, boot: str) -> bool:
        """No unretired runtime born on that kernel boot still renews a lease."""
        live = await self._live_leases()
        if not live:
            return True
        async with self.coordinator.database.session() as session:
            births = list(
                await session.scalars(
                    select(RuntimeProcessRow.process_birth).where(
                        RuntimeProcessRow.runtime_id.in_(live)
                    )
                )
            )
        return all(birth_boot(birth) != boot for birth in births)

    def proven_exited(self, pid: int, birth: str) -> bool:
        """Whether this exact recorded incarnation has provably ended.

        Memory admission uses it so a dead worker's resident reserve never
        blocks the replacement its own recovery needs. Only a birth from this
        host's launch namespace and current kernel boot that the kernel no
        longer reports is proof; an unspawned reservation, a foreign
        namespace, an earlier boot or an unreadable identity stays resident.
        """
        if not pid or not birth:
            return False
        if self.launch_origin is None or self.launch_origin != process_origin():
            return False
        if birth_boot(birth) != origin_boot(self.launch_origin):
            return False
        try:
            return not same_process(pid, birth)
        except (ProcessIdentityUnavailable, ValueError):
            # diagnostic-expected: an unreadable identity is not proof of exit; the worker keeps its reserve.
            return False

    def reap_exited_children(self) -> list[str]:
        """Collect the exit status of every worker this host spawned that ended.

        A worker that exits (lease lost, failed serving, killed) otherwise
        stays a zombie of this supervisor until it exits itself.
        """
        reaped = []
        for runtime_id, child in list(self.children.items()):
            if child.poll() is not None:
                self.children.pop(runtime_id, None)
                if child.stdin is not None and not child.stdin.closed:
                    child.stdin.close()
                reaped.append(runtime_id)
        return reaped

    async def retire_unresponsive(
        self,
        identity: WorkerIdentity,
        *,
        grace_ms: int | None = None,
    ) -> bool:
        """SIGKILL a frozen or hung execution worker whose lease lapsed.

        Only an execution incarnation recorded by this host's namespace, whose
        runtime lease expired more than ``grace_ms`` ago on the database clock,
        that fails a fresh authenticated liveness call, and whose kernel birth
        still matches (pinned by a pidfd where the host has one) is killed,
        with its whole session. The API
        worker and this supervisor are never signalled. Its SQL authority is
        already gone (an expired lease can never be renewed and every
        execution transaction checks it), so killing only ends a process that
        could otherwise hold its project forever. Returns True once the
        original process is gone.
        """
        grace = UNRESPONSIVE_WORKER_GRACE_MS if grace_ms is None else grace_ms
        if self.closed or self.lock.descriptor is None:
            return False
        if self.launch_origin is None or self.launch_origin != process_origin():
            return False
        if identity.role != "execution" or identity.pid in (
            os.getpid(),
            os.getppid(),
        ):
            return False
        async with self.coordinator.database.session() as session:
            process = await session.get(RuntimeProcessRow, identity.runtime_id)
            instance = await session.get(RuntimeInstanceRow, identity.runtime_id)
            host = await session.get(DeploymentHostRow, "host")
            now = await self.coordinator.coordination._clock_ms(session)
        if (
            process is None
            or process.state == "retired"
            or process.role != "execution"
            or (process.pid, process.process_birth)
            != (identity.pid, identity.process_birth)
            or instance is None
            or instance.role != "execution"
            or (host is not None and host.api_runtime_id == identity.runtime_id)
        ):
            return False
        overdue_ms = now - instance.lease_expires_at_ms
        if overdue_ms < grace:
            return False
        client = await self.rpc(identity.runtime_id)
        try:
            observed = await client.call(
                "worker.identity", {}, timeout=UNRESPONSIVE_WORKER_PROBE_SECONDS
            )
            if WorkerIdentity.model_validate(observed) == identity:
                # It still serves; its lease watcher will stop it on its own.
                return False
            failure = "its control socket answered for another incarnation"
        except (OSError, httpx.HTTPError, RuntimeIpcError) as error:
            # diagnostic-expected: an unanswered liveness call is the evidence recorded below.
            failure = f"its liveness call failed ({type(error).__name__})"
        finally:
            await client.close()
        try:
            signalled = kill_process_session(identity.pid, identity.process_birth)
        except ProcessIdentityUnavailable:
            # diagnostic-expected: an unverifiable process is never signalled; recovery keeps waiting.
            return False
        if signalled:
            record_diagnostic(
                "warning",
                "runtime",
                "runtime.worker.unresponsive_retired",
                "An execution worker stopped renewing its lease and did not "
                "answer its liveness call; Core killed it so its project can "
                "recover.",
                outcome="recovered",
                stage="recovery",
                reason_code="timeout",
                safe_failure_cause=failure,
                metadata={
                    "entity_id": identity.runtime_id,
                    "entity_type": "execution_worker",
                    "count": signalled,
                    "result": (
                        f"pid {identity.pid} killed with its session: lease "
                        f"expired {overdue_ms / 1000:.1f} s ago and {failure}"
                    ),
                },
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5
        while loop.time() < deadline:
            if not same_process(identity.pid, identity.process_birth):
                # A killed multi-threaded leader shows as a zombie before its
                # last thread ends; join our own child once it is reapable.
                child = self.children.get(identity.runtime_id)
                if child is not None:
                    try:
                        await asyncio.to_thread(
                            child.wait, timeout=max(0.1, deadline - loop.time())
                        )
                    except subprocess.TimeoutExpired:
                        # diagnostic-expected: a later rediscovery reaps it; the original process is already gone.
                        pass
                self.reap_exited_children()
                return True
            await asyncio.sleep(0.05)
        return False

    async def stop_overdue_source(self, runtime_id: str, *, timeout: float = 10) -> int:
        """Kill a live execution worker whose deployment handoff ran out of time.

        The deployment already waited its grace period for the worker to reach
        a safe boundary. Ending it now is the same as a worker crash: its
        lease lapses, and dead-owner recovery settles what it left (claims
        released, unfinished work marked interrupted, nothing replayed) and
        restores its projects on a fresh worker. Only an execution incarnation
        this host launched, whose kernel birth still matches, is signalled;
        the API worker and this supervisor never are. Returns the number of
        processes signalled once the original process is gone.
        """
        if self.closed or self.lock.descriptor is None:
            raise RuntimeError("stopping a worker requires the active supervisor lock")
        if self.launch_origin is None or self.launch_origin != process_origin():
            raise RuntimeIpcError(
                "The original process namespace cannot verify this worker"
            )
        async with self.coordinator.database.session() as session:
            process = await session.get(RuntimeProcessRow, runtime_id)
            host = await session.get(DeploymentHostRow, "host")
        if (
            process is None
            or process.state == "retired"
            or process.role != "execution"
            or not process.pid
            or process.pid in (os.getpid(), os.getppid())
            or (host is not None and host.api_runtime_id == runtime_id)
        ):
            raise RuntimeIpcError("Only a recorded execution worker can be stopped")
        signalled = 0
        try:
            if same_process(process.pid, process.process_birth):
                signalled = kill_process_session(process.pid, process.process_birth)
        except ProcessIdentityUnavailable as error:
            # An unverifiable process is never signalled.
            raise RuntimeIpcError(
                "The worker's process identity cannot be verified"
            ) from error
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while same_process(process.pid, process.process_birth):
            if loop.time() >= deadline:
                # Signalled already: not a no-effect refusal. The operation's
                # outcome stays uncertain until status shows the owner gone.
                raise RuntimeError("The stopped worker has not exited yet")
            await asyncio.sleep(0.05)
        child = self.children.get(runtime_id)
        if child is not None:
            try:
                await asyncio.to_thread(child.wait, timeout=5)
            except subprocess.TimeoutExpired:
                # diagnostic-expected: a later rediscovery reaps it; the original process is already gone.
                pass
        self.reap_exited_children()
        # The exact incarnation is gone, so its grant can never be used
        # again: end its leases now and recovery starts on its next pass
        # instead of after the rest of the lease. A failure here only leaves
        # the leases to lapse by themselves.
        try:
            await self.coordinator.expire_stopped_execution(
                runtime_id, process.pid, process.process_birth
            )
        except Exception as error:
            record_caught_exception(
                "runtime",
                "runtime.worker.deployment_stop_lease",
                "A stopped project worker's leases could not be ended early; "
                "recovery starts once they lapse.",
                error,
                stage="deployment",
                metadata={"entity_id": runtime_id, "entity_type": "execution_worker"},
            )
        record_diagnostic(
            "warning",
            "runtime",
            "runtime.worker.deployment_stopped",
            "A project worker did not finish its deployment handoff in time; "
            "Core stopped it so its projects recover on the new release.",
            outcome="recovering",
            stage="deployment",
            retryable=True,
            metadata={"entity_id": runtime_id, "entity_type": "execution_worker"},
        )
        return signalled

    async def rediscover(self) -> list[ObservedWorker]:
        if self.lock.descriptor is None or self.closed:
            raise RuntimeError("rediscovery requires the active supervisor host lock")
        self.reap_exited_children()
        async with self.coordinator.database.session() as session:
            rows = list(
                await session.scalars(
                    select(RuntimeProcessRow).where(
                        RuntimeProcessRow.state != "retired"
                    )
                )
            )
        result = []
        comparable = (
            self.launch_origin is not None and self.launch_origin == process_origin()
        )
        boot = origin_boot(self.launch_origin) if comparable else None
        leases: set[str] | None = None
        for row in rows:
            if not row.pid:
                result.append(
                    ObservedWorker(
                        None,
                        row.runtime_id,
                        False,
                        "unspawned",
                        "Startup reservation has no bound process; no bootstrap was released.",
                    )
                )
                continue
            identity = WorkerIdentity.model_validate(
                dict(
                    runtime_id=row.runtime_id,
                    version=row.version,
                    role=row.role,
                    pid=row.pid,
                    process_birth=row.process_birth,
                    endpoint=row.endpoint,
                )
            )
            client = await self.rpc(row.runtime_id)
            try:
                observed = WorkerIdentity.model_validate(
                    await client.call("worker.identity", {}, timeout=2)
                )
                reachable = observed == identity
            except (OSError, httpx.HTTPError, RuntimeIpcError):
                # diagnostic-expected: rediscovery records an unreachable channel and separately verifies OS process identity.
                reachable = False
            finally:
                await client.close()
            if reachable:
                result.append(
                    ObservedWorker(
                        identity,
                        row.runtime_id,
                        True,
                        "alive",
                        "Authenticated worker incarnation verified.",
                    )
                )
            elif not comparable:
                result.append(
                    ObservedWorker(
                        identity,
                        row.runtime_id,
                        False,
                        "unknown",
                        "Process namespace cannot be compared; retain ownership, assets and resident slot.",
                    )
                )
            else:
                alive = same_process(row.pid, row.process_birth)
                if not alive and birth_boot(row.process_birth) != boot:
                    # Another boot's birth is absent from this kernel, but a
                    # live heartbeat lease means a worker is still renewing it
                    # somewhere, such as a host sharing this database.
                    if leases is None:
                        leases = await self._live_leases(
                            [item.runtime_id for item in rows]
                        )
                    if row.runtime_id in leases:
                        result.append(
                            ObservedWorker(
                                identity,
                                row.runtime_id,
                                False,
                                "unknown",
                                "Recorded under an earlier kernel boot, but its heartbeat lease is still live; retain it until the lease expires.",
                            )
                        )
                        continue
                result.append(
                    ObservedWorker(
                        identity,
                        row.runtime_id,
                        False,
                        "alive" if alive else "gone",
                        "Control channel unavailable; retain SQL authority while its lease is live."
                        if alive
                        else "Original OS process is gone; project/resource recovery is required before retirement.",
                    )
                )
        return result
