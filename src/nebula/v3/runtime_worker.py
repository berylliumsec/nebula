"""Private worker process lifecycle, independent of a desktop or API viewer."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import sys
from typing import Any, NoReturn

import uvicorn
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from .credential_file_store import configure_credential_file_root
from .database import (
    Database,
    transient_database_error,
    ProjectHandoffRow,
    ProviderToolManifestRow,
    RuntimeChatBindingRow,
    RuntimeProcessRow,
    RuntimeWorkBatchProjectRow,
)
from .database_pool import PoolSettings
from .deployment_protocol import (
    BUTLER_ACTION_COMMAND,
    BUTLER_HOME_FEATURE,
    IDLE_RETIREMENT_FEATURE,
    ReleaseManifest,
)
from .deployments import DeploymentCoordinator
from .diagnostics import record_caught_exception, record_diagnostic
from .loop_watchdog import EventLoopWatchdog
from .release_store import ReleaseStore
from .runtime_coordination import (
    HEARTBEAT_SECONDS,
    LeaseLost,
    LeaseRenewal,
    RuntimeCoordination,
)
from .runtime_coordination import STORAGE_REPORT_COMMAND as STORAGE_REPORT_FEATURE
from .stored_entities import (
    ENTITY_FIELD_ADDITION_FEATURE,
    TOLERANT_ENTITY_READ_FEATURE,
)
from .runtime_context_requirements import (
    HOST_SEARCH_FEATURE,
    PROVIDER_TOOLS_FEATURE,
    PROVIDER_TOOLS_OWNERSHIP_FEATURE,
    STANDING_INSTRUCTIONS_FEATURE,
    WORK_BATCH_FEATURE,
)
from .runtime_http import PrivateRuntimeHttp
from .runtime_ipc import RPC_PATH, RuntimeIpcError, RuntimeRpcServer
from .runtime_processes import (
    WorkerBootstrap,
    MigrationBootstrap,
    read_worker_bootstrap,
    validate_worker_binding,
)


@dataclass
class WorkerContext:
    bootstrap: WorkerBootstrap
    database: Database
    coordinator: DeploymentCoordinator
    manifest: ReleaseManifest
    secret: bytes = field(repr=False)
    rpc: RuntimeRpcServer = field(repr=False)
    # The heartbeat's proof that this incarnation's leases are still live.
    renewal: LeaseRenewal = field(default_factory=LeaseRenewal, repr=False)
    # Asks this worker process to exit; set by run_worker once it serves.
    request_exit: Callable[[], None] | None = field(default=None, repr=False)


WorkerFactory = Callable[[WorkerContext], AbstractAsyncContextManager[Any]]
# A timer firing this late means the event loop was blocked, not SQL.
LOOP_STALL_SECONDS = 2.0
# Open requests and streams, such as a chat event stream on a replaced API,
# get this long after shutdown is requested; then uvicorn cancels them so the
# process exits within the supervisor's retirement wait.
WORKER_GRACEFUL_SHUTDOWN_SECONDS = 5


async def keep_lease(
    renew: Callable[[], Awaitable[None]],
    renewal: LeaseRenewal,
    *,
    interval: float,
    lock_wait: Callable[[], str | None] | None = None,
    stall_report: Callable[[], str | None] | None = None,
) -> NoReturn:
    """Renew this incarnation's leases until ownership can no longer be proven.

    The first renewal runs at once. Afterwards a refused, reset or timed-out
    SQL connection is retried with backoff for as long as the last renewal
    SQL acknowledged still proves the leases live (``LeaseRenewal``); an
    attempt still unanswered when that bound is spent is abandoned. LeaseLost
    or any other answer from SQL ends at once. This returns only by raising,
    and the caller then stops the worker as before.

    ``lock_wait`` names a SQL lock the latest renewal waited on, when that
    (not an unreachable server) is why renewals did not complete. A timer that
    fired well past its deadline means this process's event loop was blocked
    (CPU-bound work in the worker), which is reported as that instead;
    ``stall_report`` then names the code the loop watchdog caught holding it.
    """
    failures = 0
    cause: BaseException | None = None
    waited: str | None = None
    stalled = 0.0

    def overran(deadline: float) -> None:
        nonlocal stalled
        late = renewal.clock() - deadline
        if late > LOOP_STALL_SECONDS:
            stalled = max(stalled, late)

    while True:
        if renewal.spent:
            if waited is not None:
                raise LeaseLost(
                    "Lease renewal stayed blocked on a SQL lock until this runtime "
                    f"could no longer prove its lease ({waited}); SQL was reachable. "
                    "It stops before the lease can expire"
                ) from cause
            if stalled:
                captured = stall_report() if stall_report is not None else None
                raise LeaseLost(
                    f"This worker's event loop was blocked for {stalled:.0f} s past a "
                    "lease renewal deadline (CPU-bound work in the worker), so it "
                    "could no longer prove its lease; it stops before the lease can "
                    "expire" + (f"; {captured}" if captured else "")
                ) from cause
            raise LeaseLost(
                "SQL stayed unreachable until this runtime could no longer prove "
                "its lease; it stops before the lease can expire"
            ) from cause
        started = renewal.clock()
        budget = renewal.remaining()
        try:
            if renewal.renewed_at is None:
                await renew()
            else:
                async with asyncio.timeout(budget):
                    await renew()
        except Exception as error:
            if renewal.renewed_at is None or not transient_database_error(error):
                raise
            if isinstance(error, TimeoutError):
                overran(started + budget)
            cause = error
            failures += 1
            waited = lock_wait() if lock_wait is not None else None
            if failures == 1:
                record_caught_exception(
                    "runtime",
                    "runtime.lease.renewal_waiting",
                    "A lease renewal waited on a SQL lock; it is retried only while the leases are provably live."
                    if waited is not None
                    else "A lease renewal failed while SQL was unreachable; it is retried only while the leases are provably live.",
                    error,
                    stage="lease",
                    metadata={
                        "seconds_left": round(renewal.remaining(), 1),
                        **({"lock_wait": waited} if waited is not None else {}),
                    },
                )
            delay = min(interval, 0.25 * 2 ** min(failures - 1, 5), renewal.remaining())
            wake = renewal.clock() + delay
            await asyncio.sleep(delay)
            overran(wake)
            continue
        renewal.renewed(started)
        if failures:
            record_diagnostic(
                "info",
                "runtime",
                "runtime.lease.renewed_after_outage",
                "SQL returned before this worker's leases could expire; it kept running.",
                outcome="recovered",
                stage="lease",
                metadata={"failed_attempts": failures},
            )
        failures, cause, waited, stalled = 0, None, None, 0.0
        wake = renewal.clock() + interval
        await asyncio.sleep(interval)
        overran(wake)


async def run_migration(bootstrap: MigrationBootstrap) -> dict:
    """Apply this accepted executable's additive migrations, never a worker's."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    manifest = ReleaseStore.verify(
        Path(bootstrap.release_root),
        expected_manifest_sha256=bootstrap.manifest_sha256,
    )
    config = Config()
    config.set_main_option(
        "script_location", str(Path(__file__).with_name("migrations"))
    )
    if not manifest.additive_migrations or ScriptDirectory.from_config(
        config
    ).get_heads() != [manifest.migration_head]:
        raise RuntimeIpcError("Accepted migration head does not match this executable")
    database = Database(bootstrap.database, bootstrap=False)
    try:
        await database.initialize()
        schema = await database.current_schema_version()
        async with database.session() as session:
            heads = list(
                await session.scalars(text("SELECT version_num FROM alembic_version"))
            )
        if schema != bootstrap.expected_schema or heads != [bootstrap.expected_head]:
            raise RuntimeIpcError("SQL changed after migration preflight")
        await database.bootstrap()
        schema = await database.current_schema_version()
        async with database.session() as session:
            heads = list(
                await session.scalars(text("SELECT version_num FROM alembic_version"))
            )
        if (
            heads != [manifest.migration_head]
            or not manifest.schema_min <= schema <= manifest.schema_max
        ):
            raise RuntimeIpcError(
                "Migration did not reach the accepted compatible schema"
            )
        return {"version": manifest.version, "schema": schema, "head": heads[0]}
    finally:
        await database.dispose()


def migration_main() -> None:
    raw = sys.stdin.buffer.readline(64 * 1024 + 1)
    if len(raw) > 64 * 1024 or not raw.endswith(b"\n"):
        raise RuntimeIpcError("Invalid private migration bootstrap")
    bootstrap = MigrationBootstrap.model_validate_json(raw)
    print(json.dumps(asyncio.run(run_migration(bootstrap)), separators=(",", ":")))


@asynccontextmanager
async def api_application(context: WorkerContext) -> AsyncIterator[Any]:
    # Imports stay local to the selected role. This path never imports the
    # execution kernel or constructs any producer or shared host service.
    from .api_worker import create_api_worker
    from .runtime_delivery import MAX_INTENT_PAYLOAD_BYTES, RuntimeDelivery
    from .runtime_host_services import host_service_client
    from .runtime_routing import RuntimeRouting
    from .runtime_vault import RuntimeVault
    from .runtime_work_batches import RuntimeWorkBatches, WORK_BATCH_CAPABILITY
    from .storage import NebulaStore

    bootstrap = context.bootstrap
    if bootstrap.operator_token is None:
        raise RuntimeIpcError("API worker requires the private operator bootstrap")
    # Global SQL handlers and their command receipts must share the exact
    # task-owned Session. A second Database for the same URL is a different
    # transaction owner and deadlocks SQLite's outer writer.
    store = NebulaStore(context.database)
    configure_credential_file_root(bootstrap.data_root)
    routing = RuntimeRouting(
        context.coordinator.coordination,
        Path(bootstrap.credential_directory),
        request_admission=True,
    )
    delivery = RuntimeDelivery(
        context.coordinator.coordination,
        RuntimeVault(
            Path(bootstrap.data_root) / "runtime" / "payloads",
            maximum_bytes=MAX_INTENT_PAYLOAD_BYTES,
        ),
    )
    host_services = host_service_client(bootstrap, context.secret)

    async def batch_availability():
        return await host_services.call(WORK_BATCH_CAPABILITY, {}, timeout=3)

    work_batches = RuntimeWorkBatches(delivery, availability=batch_availability)
    try:
        app = create_api_worker(
            store,
            delivery,
            operator_token=bootstrap.operator_token.get_secret_value(),
            project_for=routing.project_for,
            chat_acceptance_for=routing.supports_chat_acceptance,
            chat_resume_for=routing.supports_chat_resume,
            # With no promoted target, a project's next owner starts from this
            # API's build.
            storage_report_release_default=STORAGE_REPORT_FEATURE
            in context.manifest.features,
            upstream_for=routing.upstream_for,
            static_dir=Path(bootstrap.release_root) / context.manifest.ui_directory,
            dispose_database=False,
            work_batches=work_batches,
        )
        async with app.router.lifespan_context(app):
            yield app
    finally:
        try:
            await work_batches.close()
        finally:
            await host_services.close()


async def run_worker(
    bootstrap: WorkerBootstrap, *, execution_factory: WorkerFactory | None = None
):
    """Validate the committed incarnation before opening controllers or sockets.

    The execution role opens its private control socket before project assignment.
    Controllers are constructed only after an exact SQL ownership grant. Tests
    may inject an inert role; compatibility launchers remain separately gated.
    """
    if not bootstrap.identity.endpoint.startswith("unix:///"):
        raise RuntimeIpcError("workers require an explicit private Unix endpoint")
    settings = (
        PoolSettings(**bootstrap.pool_settings) if bootstrap.pool_settings else None
    )
    database = Database(bootstrap.database, bootstrap=False, pool_settings=settings)
    renewal = LeaseRenewal()
    # Sessions wait out a short SQL outage only while the leases are provable.
    database.ride_out_outages(renewal.remaining)
    coordinator = DeploymentCoordinator(database)
    # The lease renewal and its lock probe each get one connection of their
    # own. On the shared pool, fenced writes waiting behind the project's
    # open transactions took every connection, and the renewal waited for
    # one until the lease could no longer be proven.
    lease_databases = [
        Database(
            bootstrap.database,
            bootstrap=False,
            pool_settings=replace(settings, requested_size=1) if settings else None,
        )
        for _ in range(2)
    ]
    for lease_database in lease_databases:
        lease_database.ride_out_outages(renewal.remaining)
    lease_coordination = RuntimeCoordination(
        lease_databases[0], probe_database=lease_databases[1]
    )
    heartbeat = None
    server = None
    diagnostics = None
    watchdog: EventLoopWatchdog | None = None
    try:
        secret = await validate_worker_binding(bootstrap, coordinator)
        manifest = await asyncio.to_thread(
            ReleaseStore.verify,
            Path(bootstrap.release_root),
            expected_manifest_sha256=bootstrap.manifest_sha256,
        )
        if manifest.version != bootstrap.identity.version:
            raise RuntimeIpcError(
                "worker version differs from its retained application"
            )
        if set(manifest.features) - {
            "chat.accept/v1",
            "chat.resume/v1",
            "project.handoff/v1",
            "project.participants/v1",
            "project.quiesce/v1",
            IDLE_RETIREMENT_FEATURE,
            PROVIDER_TOOLS_FEATURE,
            PROVIDER_TOOLS_OWNERSHIP_FEATURE,
            STANDING_INSTRUCTIONS_FEATURE,
            HOST_SEARCH_FEATURE,
            WORK_BATCH_FEATURE,
            STORAGE_REPORT_FEATURE,
            BUTLER_HOME_FEATURE,
            BUTLER_ACTION_COMMAND,
            TOLERANT_ENTITY_READ_FEATURE,
            ENTITY_FIELD_ADDITION_FEATURE,
        }:
            raise RuntimeIpcError(
                "The retained worker cannot provide its declared release features"
            )
        schema = await database.current_schema_version()
        if not manifest.schema_min <= schema <= manifest.schema_max:
            raise RuntimeIpcError(
                "retained application cannot use the current SQL schema"
            )
        if bootstrap.identity.role == "api" or set(manifest.features) & {
            "chat.accept/v1",
            "chat.resume/v1",
        }:
            try:
                async with database.session() as session:
                    await session.execute(select(RuntimeChatBindingRow).limit(0))
            except SQLAlchemyError:
                raise RuntimeIpcError(
                    "The supervisor must apply additive chat migrations before worker readiness"
                ) from None
        if "project.handoff/v1" in manifest.features:
            try:
                async with database.session() as session:
                    await session.execute(select(ProjectHandoffRow).limit(0))
            except SQLAlchemyError:
                raise RuntimeIpcError(
                    "The supervisor must apply additive handoff migrations before readiness"
                ) from None
        if set(manifest.features) & {
            PROVIDER_TOOLS_FEATURE,
            PROVIDER_TOOLS_OWNERSHIP_FEATURE,
        }:
            try:
                async with database.session() as session:
                    await session.execute(select(ProviderToolManifestRow).limit(0))
            except SQLAlchemyError:
                # diagnostic-expected: missing additive schema holds readiness;
                # the independently retained worker never applies migrations.
                raise RuntimeIpcError(
                    "The supervisor must apply additive provider tool migrations before worker readiness"
                ) from None
        if WORK_BATCH_FEATURE in manifest.features:
            try:
                async with database.session() as session:
                    await session.execute(select(RuntimeWorkBatchProjectRow).limit(0))
            except SQLAlchemyError:
                # diagnostic-expected: an independently retained worker cannot
                # provide Work barriers before the host migrates their ledger.
                raise RuntimeIpcError(
                    "The supervisor must apply additive Work batch migrations before worker readiness"
                ) from None
        from .diagnostics import configure_diagnostics

        diagnostic_root = (
            Path(bootstrap.data_root)
            / "runtime"
            / "workers"
            / bootstrap.identity.runtime_id
        )
        diagnostics = configure_diagnostics(
            diagnostic_root,
            log_dir=diagnostic_root / "logs",
            settings_path=Path(
                os.getenv(
                    "NEBULA_V3_DIAGNOSTICS_SETTINGS",
                    str(Path(bootstrap.data_root) / "diagnostics-settings.json"),
                )
            ),
            desktop_parent=False,
        )
        factory: WorkerFactory
        if bootstrap.identity.role == "api":
            factory = api_application
        else:
            from .execution_worker import execution_application

            factory = execution_factory or execution_application
        rpc = RuntimeRpcServer(secret)
        context = WorkerContext(
            bootstrap, database, coordinator, manifest, secret, rpc, renewal
        )

        def request_exit() -> None:
            # Ends this process like a crash; its heartbeat stops with it.
            if server is not None:
                server.should_exit = True

        context.request_exit = request_exit

        async def identity(payload):
            if payload:
                raise RuntimeIpcError("worker identity accepts no arguments")
            return bootstrap.identity.model_dump(mode="json")

        async def shutdown(payload):
            if payload:
                raise RuntimeIpcError("worker shutdown accepts no arguments")
            async with database.session() as session:
                process = await session.get(
                    RuntimeProcessRow, bootstrap.identity.runtime_id
                )
                if process is None or process.state != "draining":
                    raise RuntimeIpcError(
                        "Supervisor must fence retirement before worker shutdown"
                    )
            blockers = await coordinator.retirement_blockers(
                bootstrap.identity.runtime_id
            )
            if blockers:
                raise RuntimeIpcError("Resident project work prevents worker shutdown")
            assert server is not None
            server.should_exit = True
            return {"stopping": True}

        rpc.register("worker.identity", identity)
        rpc.register("worker.shutdown", shutdown)

        async def pulse():
            try:
                await keep_lease(
                    lambda: lease_coordination.heartbeat(
                        bootstrap.identity.runtime_id
                    ),
                    renewal,
                    interval=HEARTBEAT_SECONDS,
                    lock_wait=lambda: lease_coordination.renewal_wait,
                    stall_report=loop_watchdog.describe_last_stall,
                )
            except BaseException:
                if server is not None:
                    server.should_exit = True
                raise

        # Names the code holding the loop before a blocked loop costs the lease.
        watchdog = loop_watchdog = EventLoopWatchdog()
        watchdog.start()
        # diagnostic-expected: lost or unprovable leases request server exit and are awaited before the worker returns.
        heartbeat = asyncio.create_task(pulse(), name="nebula-worker-heartbeat")
        async with factory(context) as application:
            private = PrivateRuntimeHttp(application, secret)

            async def multiplex(scope, receive, send):
                if scope["type"] == "http" and scope["path"] == RPC_PATH:
                    await rpc.app(scope, receive, send)
                else:

                    async def identified(message):
                        if message["type"] == "http.response.start":
                            message = {
                                **message,
                                "headers": [
                                    *message.get("headers", []),
                                    (
                                        b"x-nebula-api-version"
                                        if bootstrap.identity.role == "api"
                                        else b"x-nebula-execution-version",
                                        bootstrap.identity.version.encode(),
                                    ),
                                ],
                            }
                        await send(message)

                    await private(scope, receive, identified)

            server = uvicorn.Server(
                uvicorn.Config(
                    multiplex,
                    uds=bootstrap.identity.endpoint[7:],
                    lifespan="off",
                    access_log=False,
                    log_level="error",
                    timeout_graceful_shutdown=WORKER_GRACEFUL_SHUTDOWN_SECONDS,
                )
            )
            if heartbeat.done():
                await heartbeat
            await server.serve()
            if heartbeat.done():
                await heartbeat
    finally:
        if heartbeat is not None:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
        if watchdog is not None:
            watchdog.stop()
        for lease_database in lease_databases:
            await lease_database.dispose()
        await database.dispose()
        if diagnostics is not None:
            await asyncio.to_thread(diagnostics.close)


def main():
    os.umask(0o077)
    bootstrap = read_worker_bootstrap(sys.stdin.buffer)
    asyncio.run(run_worker(bootstrap))
