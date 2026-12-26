"""One immutable project incarnation and its execution-owned application tasks."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from starlette.responses import JSONResponse

from .credential_file_store import configure_credential_file_root
from .async_utils import ServiceCleanupError, finish_cleanup
from .database import Database, transient_database_error
from .database_pool import PoolSettings
from .diagnostics import record_caught_exception, record_diagnostic
from .execution_memory import ExecutionMemoryBudget
from .execution_scope import execution_context
from .runtime_capacity import RuntimeCapacity
from .runtime_coordination import (
    COMMAND_LANES,
    CoordinationConflict,
    HEARTBEAT_SECONDS,
    LeaseLost,
    ProjectLease,
    RecoveryBlocked,
    REPORT_LANE,
)
from .deployment_protocol import BUTLER_HOME_PROJECT
from .runtime_butler_actions import RemoteButlerActions
from .runtime_delivery import (
    DurableHttpRunner,
    MAX_INTENT_PAYLOAD_BYTES,
    RuntimeDelivery,
)
from .runtime_host_services import host_service_client
from .runtime_ipc import (
    RuntimeIpcError,
    project_runtime_unavailable_body,
    project_runtime_unavailable_headers,
)
from .runtime_vault import RuntimeVault
from .shared_memory_rpc import MemoryAuthority, RemoteButlerMemory

# Idle command dispatch. One lock-free probe per worker decides when a fenced
# claim can act; consumers then claim at once. While a lane runs a command, or
# shortly after one was delivered, the probe keeps today's pickup cadence.
ACTIVE_PROBE_SECONDS = 0.1
IDLE_PROBE_SECONDS = 0.5
ACTIVE_WINDOW_SECONDS = 30.0
# Every consumer and the handoff watcher still claim or tick at least this often
# without a probe hint, so liveness never depends on the probe alone.
SAFETY_CLAIM_SECONDS = 30.0
PROBE_FAILURE_MAX_SECONDS = 5.0
MAX_FAILURE_CHARS = 1000
# While restoration or activation is held, pause and stop are looked for at
# this cadence; held recovery rechecks its blockers at the retry cadence.
RECOVERY_CONTROL_SECONDS = 0.5
RECOVERY_RETRY_SECONDS = 1.0


def failure_summary(error: BaseException) -> str:
    """Operator-safe reason a project application stopped.

    Refusal texts and named service failures are written for operators. Any
    other exception may carry private values, so only its type is reported.
    """
    if isinstance(error, (RuntimeIpcError, CoordinationConflict, ServiceCleanupError)):
        text = str(error) or type(error).__name__
    else:
        text = f"{type(error).__name__} stopped the project application"
    return text[:MAX_FAILURE_CHARS]


@asynccontextmanager
async def project_application(context, lease) -> AsyncIterator[object]:
    """Construct controllers only after SQL grants this exact project lease.

    The coordination pool is deliberately separate from the application's
    fenced pool. Shared services use the committed private peer identity; this
    process never constructs a Chroma or legacy Butler-memory owner.
    """
    from .artifacts import ArtifactStore
    from .execution_kernel import create_execution_kernel
    from .remote_knowledge import RemoteKnowledgeIndex
    from .runtime_platform import default_runtime_platform
    from .runtime_chat_stream import RuntimeChatJournal
    from .runtime_chat_acceptance import CHAT_ACCEPT_FEATURE
    from .runtime_project_admission import HANDOFF_FEATURE, PARTICIPANT_FEATURE
    from .runtime_project_handoff import ProjectHandoffAgent, restored_checkpoint
    from .runtime_memory_control import RemoteMemorySettings
    from .runtime_host_credentials import RemoteSessionCredentials
    from .runtime_host_pressure import RemoteHostLoadGate
    from .runtime_integration_credentials import RemoteExecutionCredentials
    from .runtime_host_settings_bridge import RemoteHostSettings
    from .runtime_host_search import RemoteProjectSearch
    from .web_search import UnavailableProjectSearch
    from .runtime_browser_bridge import RemoteBrowserBridge
    from .storage import NebulaStore

    bootstrap = context.bootstrap
    if bootstrap.operator_token is None:
        raise RuntimeIpcError("Execution requires the private operator bootstrap")
    root = Path(bootstrap.data_root)
    # Saved credentials resolve in this worker from the shared data root.
    configure_credential_file_root(root)
    controllers = root / "runtime" / "workers" / bootstrap.identity.runtime_id
    controllers.mkdir(parents=True, exist_ok=True, mode=0o700)
    client = host_service_client(bootstrap, context.secret)
    settings = (
        PoolSettings(**bootstrap.pool_settings) if bootstrap.pool_settings else None
    )
    database = Database(
        bootstrap.database,
        bootstrap=False,
        pool_settings=settings,
        execution_runtime_id=lease.runtime_id,
    )
    renewal = getattr(context, "renewal", None)
    if renewal is not None:
        # Project writes wait out a short SQL outage, bounded like the heartbeat.
        database.ride_out_outages(renewal.remaining)
    store = NebulaStore(database)
    knowledge = None
    try:
        if (
            PARTICIPANT_FEATURE not in context.manifest.features
            and await context.coordinator.project_requires_participants(
                lease.project_id
            )
        ):
            raise RuntimeIpcError(
                "This release cannot restore the project's durable participants"
            )
        services = await client.call("host.services/v1", {})
        if (
            not isinstance(services, dict)
            or services.get("protocol") != "nebula.host-services/v1"
            or services.get("memory") is not True
            or services.get("capacity") is not True
            or type(services.get("knowledge")) is not bool
        ):
            raise RuntimeIpcError("Required host services are not ready")
        if services["knowledge"]:
            knowledge = RemoteKnowledgeIndex(client, root)
            await knowledge.refresh()
        artifacts = ArtifactStore(root / "artifacts")
        platform = default_runtime_platform(
            store=store,
            artifact_store=artifacts,
            data_root=root,
            search_runtime=RemoteProjectSearch(client, store, lease)
            if services.get("web_search") is True
            else UnavailableProjectSearch(),
        )
        if (
            lease.project_id == BUTLER_HOME_PROJECT
            and services.get("butler_actions") is True
        ):
            # Butler's home worker sends its changes to other projects as
            # commands their own workers run; see runtime_butler_actions.py.
            platform.butler_actions = RemoteButlerActions(client, lease)
        restore_digest = (
            await restored_checkpoint(context.coordinator, lease)
            if HANDOFF_FEATURE in context.manifest.features
            else None
        )
        recovery = await context.coordinator.recovery_status(lease.project_id)
        app = create_execution_kernel(
            store,
            artifact_store=artifacts,
            credential_store=RemoteExecutionCredentials(client)
            if services.get("integration_credentials") is True
            else None,
            auth_token=bootstrap.operator_token.get_secret_value(),
            execution_data_root=root,
            controller_root=controllers,
            tool_platform=platform,
            mission_checkpoint_path=root / "mission-checkpoints.db",
            knowledge_index=knowledge,
            butler_memory_service=RemoteButlerMemory(client),
            runtime_capacity=RuntimeCapacity(context.coordinator.coordination),
            memory_budget_service=ExecutionMemoryBudget(
                context.coordinator.coordination, lease
            ),
            stream_journal=RuntimeChatJournal(
                context.coordinator.coordination,
                store,
                outage_remaining=renewal.remaining if renewal is not None else None,
            ),
            durable_chat_acceptance=CHAT_ACCEPT_FEATURE in context.manifest.features,
            durable_chat_resume="chat.resume/v1" in context.manifest.features,
            settings_memory_request=RemoteMemorySettings(client).request
            if services.get("memory_control") is True
            else None,
            settings_host_request=RemoteHostSettings(client, services["host_settings"])
            if "host_settings" in services
            else None,
            provider_session_resolver=RemoteSessionCredentials(client).resolve
            if services.get("provider_credentials") is True
            else None,
            host_load_gate=RemoteHostLoadGate(client)
            if services.get("host_pressure") is True
            else None,
        )
        if (
            lease.project_id != BUTLER_HOME_PROJECT
            and services.get("butler_background_actions") is True
        ):
            # A Nebula-wide Butler check hosted by this project sends its
            # changes to other projects as commands their workers run.
            app.state.control_assistant_work.global_butler_actions = (
                RemoteButlerActions(client, lease)
            )
        if services.get("browser_bridge") is True:
            app.state.browser_companion.bind_bridge(RemoteBrowserBridge(client).resolve)
        storage = getattr(app.state, "storage_integrations", None)
        if storage is not None:
            from .storage_report_admission import StorageReportControl

            # Disabling, revoking, rotating or moving a source cancels its
            # queued reports in this project.
            storage.bind_report_control(
                StorageReportControl(context.coordinator.coordination, lease)
            )
        if HANDOFF_FEATURE in context.manifest.features:
            app.state.runtime_recovery_operation_id = (
                recovery["operation_id"]
                if recovery and recovery["lease"] == asdict(lease)
                else None
            )
            app.state.control_assistant_work.chat.restoring_handoff = (
                restore_digest is not None
            )
            app.state.runtime_handoff = ProjectHandoffAgent(
                context, lease, app, restored_digest=restore_digest
            )
        async with AsyncExitStack() as lifetime:

            async def activate():
                await lifetime.enter_async_context(app.router.lifespan_context(app))

            # Restoration is prepared without starting schedulers, recovery
            # scans, callbacks or goal producers. The host first commits the
            # matching checkpoint verification, then explicitly activates it.
            if restore_digest is not None:
                app.state.runtime_activate = activate
            else:
                await activate()
            yield app
    finally:
        if knowledge is not None:
            await finish_cleanup(knowledge.close())
        await finish_cleanup(client.close())
        await finish_cleanup(store.event_history.close())
        await finish_cleanup(database.dispose())
        context.restore_cleanup_completed = True


class ProjectExecution:
    """A worker can be attached once; a later token needs a new process.

    Startup, recovery loops, producers and their children inherit the original
    ContextVar. Neither a new request nor a supervisor restart can retoken them.
    Work and control have independent consumers so a held work request cannot
    prevent its stop, approval or user-input decision from being delivered.
    """

    def __init__(self, context, *, application_factory: Callable = project_application):
        self.context, self.application_factory = context, application_factory
        self.lease: ProjectLease | None = None
        self.application = None
        self.state = "unassigned"
        self.task: asyncio.Task | None = None
        self.closed = False
        self._lock = asyncio.Lock()
        self._stop = asyncio.Event()
        self._close_task: asyncio.Task | None = None
        self.restored_checkpoint_digest = None
        self.recovery_operation_id = None
        self._activate = asyncio.Event()
        self.activation_started = False
        self.cleanup_complete = False
        self.quiesce_proof = None
        self.failure: str | None = None
        self.served = False
        self.recovery_blockers: list[str] = []
        context.rpc.register("execution.attach/v1", self.attach)
        context.rpc.register("execution.status/v1", self.status)
        context.rpc.register("execution.activate/v1", self.activate)
        context.rpc.register("execution.relinquish/v1", self.relinquish)
        context.rpc.register("execution.quiesce/v1", self.quiesce)

    def _lease_provable(self) -> bool:
        renewal = getattr(self.context, "renewal", None)
        return renewal is not None and renewal.remaining() > 0

    async def _recheck(self, lease) -> bool:
        """Recheck ownership in SQL; False while SQL is unreachable but provable.

        The heartbeat stops this whole process once the leases can no longer
        be proven live, so an unreachable database inside that bound neither
        fences nor fails the project. LeaseLost and any answer from SQL raise.
        """
        try:
            async with self.context.coordinator.coordination.fenced(lease):
                pass
        except Exception as error:
            if not transient_database_error(error) or not self._lease_provable():
                raise
            # diagnostic-expected: the caller reports the wait once; the heartbeat ends it at the lease bound.
            return False
        return True

    async def status(self, payload):
        if payload:
            raise RuntimeIpcError("Execution status accepts no arguments")
        return {
            "runtime_id": self.context.bootstrap.identity.runtime_id,
            "state": self.state,
            "lease": asdict(self.lease) if self.lease is not None else None,
            "restored_checkpoint_digest": self.restored_checkpoint_digest,
            "recovery_operation_id": self.recovery_operation_id,
            "activation_started": self.activation_started,
            "cleanup_complete": self.cleanup_complete,
            "quiesce_checkpoint": self.quiesce_proof,
            "failure": self.failure,
            "recovery_blockers": list(self.recovery_blockers),
        }

    async def quiesce(self, payload):
        if payload:
            raise RuntimeIpcError("Project quiescence accepts no arguments")
        async with self._lock:
            if self.lease is None:
                raise RuntimeIpcError("The project has no ownership grant")
            if self.state == "closed" and self.cleanup_complete and self.quiesce_proof:
                await self.context.coordinator.release_quiesced_project(
                    self.lease, checkpoint=self.quiesce_proof
                )
                return await self.status({})
            try:
                self.quiesce_proof = await self._prepare_quiescence()
            except (CoordinationConflict, RuntimeIpcError) as error:
                # diagnostic-expected: a refused quiescence returns its blockers before this call stops any controller.
                # This call stopped nothing (a failed worker stopped earlier
                # and keeps its grant). The host may reopen admission so the
                # blocker can be resolved.
                return {
                    **await self.status({}),
                    "quiesce_blockers": [str(error)[:4000]],
                }
            self.closed, self.state = True, "quiescing"
            self._stop.set()
            if self.task is not None:
                await asyncio.gather(self.task, return_exceptions=True)
            if not self.cleanup_complete or self.state != "closed":
                raise RuntimeIpcError(self._retained_reason())
            await self.context.coordinator.release_quiesced_project(
                self.lease, checkpoint=self.quiesce_proof
            )
            return await self.status({})

    def _retained_reason(self) -> str:
        cause = f" ({self.failure})" if self.failure else ""
        if not self.cleanup_complete:
            return f"Project cleanup is unverified{cause}; its ownership is retained"
        return (
            f"The project worker stopped in state {self.state}{cause}; "
            "its ownership is retained"
        )

    async def _prepare_quiescence(self):
        if self.state == "failed":
            raise RuntimeIpcError(
                "The project worker failed"
                + (f" ({self.failure})" if self.failure else "")
                + " and cannot quiesce; its ownership is retained"
            )
        if self.state != "ready" or self.application is None:
            raise RuntimeIpcError(
                f"Only a ready idle project can quiesce; its worker is {self.state}"
            )
        agent = getattr(
            getattr(self.application, "state", None), "runtime_handoff", None
        )
        if agent is None:
            raise RuntimeIpcError("This worker cannot prove its shutdown inventory")
        local = list(agent.handles().values())
        chat = agent.chat
        if any(not runtime.done for runtime in chat._active_provider_turns.values()):
            local.append("A provider response is still active")
        if any(not task.done() for task in chat._naming_tasks) or any(
            not item.task.done() for item in chat._precompactions.values()
        ):
            local.append("Conversation maintenance is still active")
        indexes = getattr(self.application.state, "interrupted_indexes", None)
        if indexes is not None and indexes.pending:
            # Only a handoff leaves them to a next owner that starts at once.
            local.append("Documents are waiting to be indexed")
        local.extend(agent.dispatch_blockers())
        proof = await self.context.coordinator.quiesce_checkpoint(
            self.lease, local_blockers=local
        )
        # Read again after the checkpoint, as a handoff does: a follow-up claim
        # or Butler dispatch that began while it ran is not visible in SQL, and
        # stopping the worker now would strand it for the next owner to review
        # as a crash. Nothing has stopped yet, so this is still a refusal.
        late = agent.dispatch_blockers()
        if late:
            raise RuntimeIpcError("; ".join(late))
        return proof

    async def relinquish(self, payload):
        if payload:
            raise RuntimeIpcError(
                "Failed restoration relinquishment accepts no arguments"
            )
        async with self._lock:
            if (
                self.state != "failed"
                or self.lease is None
                or self.activation_started
                or not self.cleanup_complete
            ):
                raise RuntimeIpcError(
                    "Only a failed, unactivated and cleaned restoration may relinquish"
                )
            await self.context.coordinator.relinquish_failed_restoration(self.lease)
            self.state, self.closed = "fenced", True
            self._stop.set()
            # An execution process attaches once, so this one can never serve
            # again. Exiting lets recovery see the expired owner as gone and
            # restore the project on a fresh target; the reply is sent first.
            request_exit = getattr(self.context, "request_exit", None)
            if request_exit is not None:
                request_exit()
            return await self.status({})

    async def activate(self, payload):
        if payload:
            raise RuntimeIpcError("Execution activation accepts no arguments")
        async with self._lock:
            if self.state == "ready":
                return await self.status({})
            if self.state != "prepared" or self.lease is None:
                raise RuntimeIpcError("The project has not prepared its restoration")
            from .runtime_project_handoff import activation_allowed

            await activation_allowed(self.context.coordinator, self.lease)
            self._activate.set()
            return await self.status({})

    async def attach(self, payload):
        try:
            lease = ProjectLease(**MemoryAuthority.model_validate(payload).model_dump())
        except (TypeError, ValueError):
            raise RuntimeIpcError(
                "A valid project ownership grant is required"
            ) from None
        if lease.runtime_id != self.context.bootstrap.identity.runtime_id:
            raise RuntimeIpcError("The grant belongs to another process incarnation")
        async with self._lock:
            if self.closed:
                raise RuntimeIpcError("This execution process is detaching")
            if self.lease is not None:
                if lease != self.lease:
                    raise RuntimeIpcError(
                        "An execution process cannot change its project grant"
                    )
                return await self.status({})
            async with self.context.coordinator.coordination.fenced(lease):
                pass
            self.lease, self.state = lease, "starting"
            with execution_context(lease):
                # diagnostic-expected: the owned lifetime records unexpected failures, updates status, and is joined on close.
                self.task = asyncio.create_task(
                    self._lifetime(lease), name="nebula-project-execution"
                )
        return await self.status({})

    async def _recovery_controls(self, lease, until: asyncio.Event, applied=None):
        """Run recovery-safe pause and stop until ``until`` or worker stop.

        Only controls classified as recovery-safe are claimed; work and every
        other control stay queued for the activated application.
        """
        from .runtime_recovery_controls import recovery_control_runner

        async with recovery_control_runner(self.context, lease) as runner:
            while not self._stop.is_set() and not until.is_set():
                try:
                    with execution_context(lease):
                        delivered = await runner.run_recovery_control(lease)
                except LeaseLost:
                    # diagnostic-expected: ordinary lease loss fences the project and stops this worker.
                    self.state = "fenced"
                    self._stop.set()
                    return
                except Exception as error:
                    # The runner already recorded the command as uncertain.
                    record_caught_exception(
                        "runtime",
                        "runtime.command.uncertain",
                        "A command needs explicit reconciliation.",
                        error,
                        stage="delivery",
                    )
                    delivered = False
                if delivered:
                    if applied is not None:
                        await applied()
                    continue
                stop_wait = asyncio.ensure_future(self._stop.wait())
                until_wait = asyncio.ensure_future(until.wait())
                try:
                    await asyncio.wait(
                        [stop_wait, until_wait],
                        timeout=RECOVERY_CONTROL_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    stop_wait.cancel()
                    until_wait.cancel()
                    await asyncio.gather(stop_wait, until_wait, return_exceptions=True)

    async def _hold_for_recovery(self, lease) -> bool:
        """Wait until granted recovery can prepare; pause and stop still run.

        Returns False when the worker stopped first. The project application
        is not constructed while held: its restoration needs a prepared
        recovery checkpoint, which unresolved effects prevent.
        """
        coordinator = self.context.coordinator
        pending = getattr(coordinator, "pending_recovery_operation", None)
        if pending is None:
            return True
        operation_id = await pending(lease)
        if operation_id is None:
            return True

        async def prepare() -> bool:
            try:
                await coordinator.prepare_recovery(lease, operation_id=operation_id)
            except RecoveryBlocked as blocked:
                # diagnostic-expected: held recovery reports these blockers in worker status and retries.
                self.recovery_blockers = blocked.blockers
                return False
            self.recovery_blockers = []
            return True

        if await prepare():
            return True
        self.state, self.recovery_operation_id = "recovering", operation_id
        # Set once preparation succeeds or its retry fails; either ends the hold.
        settled = asyncio.Event()
        outcome: list[BaseException | bool] = []

        async def retry():
            try:
                while not self._stop.is_set():
                    stop_wait = asyncio.ensure_future(self._stop.wait())
                    try:
                        await asyncio.wait([stop_wait], timeout=RECOVERY_RETRY_SECONDS)
                    finally:
                        stop_wait.cancel()
                        await asyncio.gather(stop_wait, return_exceptions=True)
                    if self._stop.is_set():
                        return
                    await self._recheck(lease)
                    # A cheap blocker read first; the full checkpoint scan
                    # runs only once nothing is known to block it.
                    status = await coordinator.recovery_status(lease.project_id)
                    if status is not None and status.get("blockers"):
                        self.recovery_blockers = list(status["blockers"])
                        continue
                    if await prepare():
                        outcome.append(True)
                        return
            except Exception as error:
                # diagnostic-expected: the hold re-raises this error into the project lifetime, which records the failure.
                outcome.append(error)
            finally:
                settled.set()

        # diagnostic-expected: the preparation retry is joined below and its error is raised to the lifetime.
        retrying = asyncio.create_task(retry(), name="nebula-project-recovery-hold")
        try:
            await self._recovery_controls(lease, settled)
        finally:
            if self._stop.is_set() or not settled.is_set():
                retrying.cancel()
            await asyncio.gather(retrying, return_exceptions=True)
        if outcome and isinstance(outcome[0], BaseException):
            raise outcome[0]
        if self._stop.is_set() or outcome != [True]:
            return False
        self.state = "starting"
        return True

    async def _lifetime(self, lease):
        tasks: list[asyncio.Task] = []
        self.context.restore_cleanup_completed = False
        try:
            with execution_context(lease):
                if not await self._hold_for_recovery(lease):
                    # Nothing project-owned was constructed while held.
                    self.context.restore_cleanup_completed = True
                    return
                async with self.application_factory(self.context, lease) as app:
                    async with self.context.coordinator.coordination.fenced(lease):
                        pass
                    self.application = app
                    handoff_agent = getattr(
                        getattr(app, "state", None), "runtime_handoff", None
                    )
                    if handoff_agent is not None:
                        self.restored_checkpoint_digest = handoff_agent.restored_digest
                    self.recovery_operation_id = getattr(
                        getattr(app, "state", None),
                        "runtime_recovery_operation_id",
                        None,
                    )
                    deferred = getattr(
                        getattr(app, "state", None), "runtime_activate", None
                    )
                    if deferred is not None:
                        self.state = "prepared"
                        # diagnostic-expected: this Event waiter is cancelled and joined in the immediately enclosing finally.
                        activate_wait = asyncio.create_task(self._activate.wait())
                        # diagnostic-expected: this Event waiter is cancelled and joined in the immediately enclosing finally.
                        stop_wait = asyncio.create_task(self._stop.wait())
                        controls = None
                        if self.recovery_operation_id is not None:

                            async def reprepare():
                                # A control changed project state after its
                                # checkpoint; prepare again so verification
                                # compares the state the operator left.
                                try:
                                    digest = (
                                        await self.context.coordinator.prepare_recovery(
                                            lease,
                                            operation_id=self.recovery_operation_id,
                                        )
                                    )
                                except RecoveryBlocked as blocked:
                                    # diagnostic-expected: held recovery reports these blockers in worker status.
                                    self.recovery_blockers = blocked.blockers
                                    return
                                self.recovery_blockers = []
                                self.restored_checkpoint_digest = digest
                                if handoff_agent is not None:
                                    handoff_agent.restored_digest = digest

                            # diagnostic-expected: the recovery control loop records its failures and is stopped and joined before activation.
                            controls = asyncio.create_task(
                                self._recovery_controls(
                                    lease, self._activate, applied=reprepare
                                ),
                                name="nebula-project-recovery-controls",
                            )
                        try:
                            while (
                                not self._activate.is_set() and not self._stop.is_set()
                            ):
                                await asyncio.wait(
                                    [activate_wait, stop_wait],
                                    timeout=HEARTBEAT_SECONDS,
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                await self._recheck(lease)
                        finally:
                            activate_wait.cancel()
                            stop_wait.cancel()
                            await asyncio.gather(
                                activate_wait, stop_wait, return_exceptions=True
                            )
                            if controls is not None:
                                # Let a control in flight finish its outcome
                                # before producers can start.
                                await asyncio.gather(controls, return_exceptions=True)
                        if self._stop.is_set():
                            return
                        from .runtime_project_handoff import activation_allowed

                        await activation_allowed(self.context.coordinator, lease)
                        self.activation_started = True
                        await deferred()
                        state = getattr(app, "state", None)
                        work = getattr(state, "control_assistant_work", None)
                        chat = getattr(work, "chat", None)
                        if chat is not None:
                            chat.restoring_handoff = False
                    self.state = "ready"
                    # Producers start from here: a later failure is a crash.
                    self.served = True
                    delivery = RuntimeDelivery(
                        self.context.coordinator.coordination,
                        RuntimeVault(
                            Path(self.context.bootstrap.data_root)
                            / "runtime"
                            / "payloads",
                            maximum_bytes=MAX_INTENT_PAYLOAD_BYTES,
                        ),
                    )
                    runner = DurableHttpRunner(
                        delivery,
                        app,
                        operator_token=self.context.bootstrap.operator_token.get_secret_value(),
                        typed_chat_commands=getattr(
                            getattr(app, "state", None),
                            "typed_chat_commands",
                            frozenset(),
                        ),
                    )

                    loop = asyncio.get_running_loop()
                    coordination = self.context.coordinator.coordination
                    # Every wake starts set so a new owner claims at once.
                    wake = {lane: asyncio.Event() for lane in COMMAND_LANES}
                    for event in wake.values():
                        event.set()
                    handoff_wake = asyncio.Event()
                    handoff_wake.set()
                    busy: set[str] = set()
                    last_delivery = [loop.time()]

                    async def wait_for_wake(event: asyncio.Event) -> None:
                        # asyncio.timeout, unlike wait_for on Python 3.11, never
                        # swallows the cancellation that stops this worker.
                        try:
                            async with asyncio.timeout(SAFETY_CLAIM_SECONDS):
                                await event.wait()
                        except TimeoutError:
                            # diagnostic-expected: the safety interval elapsed without a probe hint; the caller claims or ticks anyway.
                            pass

                    def resident_activity() -> bool:
                        # A chat turn runs in the background after its command
                        # returns; Stop and approvals for it must stay prompt.
                        state = getattr(app, "state", None)
                        work = getattr(state, "control_assistant_work", None)
                        turns = getattr(
                            getattr(work, "chat", None), "_active_provider_turns", {}
                        )
                        return any(not turn.done for turn in turns.values())

                    async def consume(lane):
                        while not self._stop.is_set():
                            await wait_for_wake(wake[lane])
                            if self._stop.is_set():
                                # Never start a claim once this worker is stopping.
                                return
                            # Clear before claiming so a hint raised during
                            # this claim is kept for the next iteration.
                            wake[lane].clear()
                            busy.add(lane)
                            try:
                                delivered = await runner.run_one(lease, lane=lane)
                            except LeaseLost:
                                # diagnostic-expected: ordinary lease loss stops this consumer and fences the project.
                                self.state = "fenced"
                                self._stop.set()
                                return
                            except Exception as error:
                                # The runner already records uncertain effects.
                                # Keep the other lane and later explicit operator
                                # reconciliation available; never replay here.
                                record_caught_exception(
                                    "runtime",
                                    "runtime.command.uncertain",
                                    "A command needs explicit reconciliation.",
                                    error,
                                    stage="delivery",
                                )
                                delivered = False
                            finally:
                                busy.discard(lane)
                            if delivered:
                                last_delivery[0] = loop.time()
                                # Drain this lane. The active-cadence probe finds
                                # any head this command unblocked on the other.
                                wake[lane].set()

                    async def probe():
                        failures = 0
                        while not self._stop.is_set():
                            try:
                                snapshot = await coordination.dispatch_snapshot(lease)
                            except Exception as error:
                                failures += 1
                                if failures == 1:
                                    record_caught_exception(
                                        "runtime",
                                        "runtime.dispatch_probe.unavailable",
                                        "Idle command checks failed; fenced claims continue at a bounded rate.",
                                        error,
                                        stage="dispatch",
                                    )
                                # Fail open: fenced claims recheck ownership and holds.
                                for event in wake.values():
                                    event.set()
                                handoff_wake.set()
                                await asyncio.sleep(
                                    min(
                                        PROBE_FAILURE_MAX_SECONDS,
                                        ACTIVE_PROBE_SECONDS * 2 ** min(failures, 10),
                                    )
                                )
                                continue
                            failures = 0
                            if not snapshot.owned:
                                # A fenced claim raises LeaseLost and fences promptly.
                                for event in wake.values():
                                    event.set()
                            for lane in snapshot.lanes:
                                wake[lane].set()
                            if snapshot.handoff_active:
                                handoff_wake.set()
                            active = (
                                bool(busy)
                                or resident_activity()
                                or loop.time() - last_delivery[0]
                                < ACTIVE_WINDOW_SECONDS
                            )
                            await asyncio.sleep(
                                ACTIVE_PROBE_SECONDS if active else IDLE_PROBE_SECONDS
                            )

                    async def watch_lease():
                        waiting = False
                        while not self._stop.is_set():
                            await asyncio.sleep(HEARTBEAT_SECONDS)
                            try:
                                if await self._recheck(lease):
                                    waiting = False
                                elif not waiting:
                                    waiting = True
                                    record_diagnostic(
                                        "warning",
                                        "runtime",
                                        "runtime.project.lease_waiting",
                                        "SQL is unreachable; the project keeps running while its lease is provably live.",
                                        outcome="waiting",
                                        stage="lease",
                                        retryable=True,
                                    )
                            except LeaseLost:
                                # diagnostic-expected: ordinary lease loss fences and stops the owned project.
                                self.state = "fenced"
                                self._stop.set()
                            except Exception as error:
                                record_caught_exception(
                                    "runtime",
                                    "runtime.project.lease_unavailable",
                                    "Project ownership could not be verified; admission is fenced.",
                                    error,
                                    stage="lease",
                                )
                                self.state = "fenced"
                                self._stop.set()

                    async def watch_handoff():
                        while not self._stop.is_set():
                            await wait_for_wake(handoff_wake)
                            if self._stop.is_set():
                                return
                            handoff_wake.clear()
                            try:
                                phase = await handoff_agent.tick()
                            except LeaseLost:
                                # diagnostic-expected: ordinary lease loss stops handoff work and fences the project.
                                self.state = "fenced"
                                self._stop.set()
                                return
                            except Exception as error:
                                record_caught_exception(
                                    "runtime",
                                    "runtime.handoff.waiting",
                                    "Project transfer is waiting for its current resources.",
                                    error,
                                    stage="handoff",
                                )
                                phase = True
                            # tick() returns None only when no source handoff
                            # applies; otherwise keep the one-second cadence.
                            if phase is not None:
                                handoff_wake.set()
                                await asyncio.sleep(1)

                    tasks = [
                        # diagnostic-expected: the work consumer classifies operation failures and is cancelled and joined below.
                        asyncio.create_task(
                            consume("work"), name="nebula-project-work"
                        ),
                        # diagnostic-expected: the control consumer classifies operation failures and is cancelled and joined below.
                        asyncio.create_task(
                            consume("control"), name="nebula-project-control"
                        ),
                        # diagnostic-expected: the storage report consumer classifies operation failures and is cancelled and joined below.
                        asyncio.create_task(
                            consume(REPORT_LANE), name="nebula-project-reports"
                        ),
                        # diagnostic-expected: the lease watcher fences and classifies failures and is cancelled and joined below.
                        asyncio.create_task(watch_lease(), name="nebula-project-lease"),
                        # diagnostic-expected: the dispatch probe records its failure streak, fails open, and is cancelled and joined below.
                        asyncio.create_task(probe(), name="nebula-project-dispatch"),
                    ]
                    if handoff_agent is not None:
                        tasks.append(
                            # diagnostic-expected: the handoff watcher classifies operation failures and is cancelled and joined below.
                            asyncio.create_task(
                                watch_handoff(), name="nebula-project-handoff"
                            )
                        )
                    try:
                        await self._stop.wait()
                    finally:
                        self.application = None
                        for task in tasks:
                            task.cancel()

                        async def join_consumers():
                            await asyncio.gather(*tasks, return_exceptions=True)
                            # Responses that only follow a turn end with it.
                            await runner.close()

                        await finish_cleanup(join_consumers())
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.failure = failure_summary(error)
            # Quiescence already proved the project idle and stopped every
            # controller. A stop error from services that live only in this
            # process leaves nothing that can act for the project once the
            # worker's own teardown below finishes; any other error fails.
            contained = (
                self.state == "quiescing"
                and type(error) is ServiceCleanupError
                and error.contained
            )
            if self.state != "fenced" and not contained:
                self.state = "failed"
            record_caught_exception(
                "runtime",
                "runtime.project.stop_incomplete"
                if contained
                else "runtime.project.unavailable",
                "A project service did not stop cleanly while the project quiesced."
                if contained
                else "The project execution process could not continue.",
                error,
                stage="execution",
            )
        finally:
            self.application = None
            self.cleanup_complete = bool(
                getattr(self.context, "restore_cleanup_completed", False)
            )
            if self.state == "quiescing" and self.failure and not self.cleanup_complete:
                # The worker's own pools or clients did not close: unverified.
                self.state = "failed"
            if self.state not in {"failed", "fenced"}:
                self.state = "closed"
            if self.state == "failed":
                await self._record_failure(lease)
                if not self.closed:
                    self._exit_after_failure()

    def _exit_after_failure(self) -> None:
        """End this process after its project failed, served or not.

        The process heartbeat renews every grant this runtime holds, so a
        live process would keep the failed project's lease forever, and Core
        recovers only owners whose process has exited. An execution process
        attaches once, so a failed one can never serve again: not after a
        first start that failed, nor after a restoration that failed before
        or during activation, nor after an operator control it ran while
        held. Exiting hands the project to the existing dead-owner
        reconciliation, exactly as a crash would: interrupted turns and
        commands are settled, unknown effects stay flagged, and repeated
        failures back off. A failure while the worker quiesces, relinquishes
        or closes keeps the process: that caller owns the outcome.
        """
        request_exit = getattr(self.context, "request_exit", None)
        if request_exit is None:
            return
        record_diagnostic(
            "warning",
            "runtime",
            "runtime.project.failed_worker_exiting",
            "The project application failed; its worker exits so Core recovers the project.",
            outcome="recovering",
            stage="execution",
            retryable=True,
        )
        request_exit()

    async def _record_failure(self, lease) -> None:
        """Publish why this owner failed, so deployment status can show it."""
        try:
            await finish_cleanup(
                self.context.coordinator.record_execution_failure(
                    lease,
                    detail=self.failure or "The project application stopped",
                    cleanup_complete=self.cleanup_complete,
                )
            )
        except Exception as error:
            record_caught_exception(
                "runtime",
                "runtime.project.failure_unrecorded",
                "A failed project worker could not publish its reason to deployment status.",
                error,
                stage="execution",
            )

    async def app(self, scope, receive, send):
        if self.state != "ready" or self.lease is None:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4413})
            elif scope["type"] == "http" and self.state == "failed":
                # A failed execution keeps its ownership for review; waiting
                # would never succeed, so viewers see an uncoded failure.
                await JSONResponse(
                    {
                        "detail": "Project execution stopped; accepted work remains saved. Review the project runtime status."
                    },
                    status_code=503,
                )(scope, receive, send)
            elif scope["type"] == "http":
                await JSONResponse(
                    project_runtime_unavailable_body(
                        "Project execution is reconnecting; accepted work remains saved",
                        "starting"
                        if self.state in {"unassigned", "prepared", "recovering"}
                        else "closing",
                    ),
                    status_code=503,
                    headers=project_runtime_unavailable_headers(),
                )(scope, receive, send)
            return
        if scope["type"] == "http" and scope["method"] not in {
            "GET",
            "HEAD",
            "OPTIONS",
        }:
            await JSONResponse(
                {"detail": "Mutations require a durable API receipt"}, status_code=405
            )(scope, receive, send)
            return
        with execution_context(self.lease):
            try:
                # Admission only proves this owner is current; it need not
                # wait for the project's open transactions.
                async with self.context.coordinator.coordination.fenced(
                    self.lease, own_transactions=True
                ):
                    pass
            except LeaseLost:
                # diagnostic-expected: ordinary lease loss fences admission and returns the existing reconnect response.
                self.state = "fenced"
                self._stop.set()
                await self.app(scope, receive, send)
                return
            await self.application(scope, receive, send)

    async def close(self):
        if self._close_task is None:
            self.closed = True
            # diagnostic-expected: this cleanup task is shielded and joined by finish_cleanup below.
            self._close_task = asyncio.create_task(self._close())

        async def join():
            await self._close_task

        await finish_cleanup(join())

    async def _close(self):
        async with self._lock:
            self._stop.set()
            if self.task is not None:
                # This is a physical worker shutdown, never an API/viewer
                # disconnect. Join controller cleanup before releasing pools.
                await asyncio.gather(self.task, return_exceptions=True)
            else:
                self.state = "closed"


@asynccontextmanager
async def execution_application(context):
    execution = ProjectExecution(context)
    try:
        yield execution.app
    finally:
        await execution.close()
