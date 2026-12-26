"""Canonical host Settings services, separate from project controllers."""

from __future__ import annotations

import asyncio
import json
import re
from uuid import uuid4

from fastapi import Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse

from .butler_instructions_management import butler_instructions_router
from .butler_memory import ButlerMemoryList, ButlerMemorySearchRequest
from .browser_research import BrowserUtilities, CompareRequest, DecoderRequest
from .diagnostic_incident_routes import diagnostic_incident_router
from .diagnostic_requests import BrowserDiagnosticBatch, DiagnosticsSettingsRequest
from .diagnostics import DiagnosticsError, get_diagnostics
from .domain import Engagement, HarnessTurn
from .host_cpu_budget import HostCpuBudget, HostCpuConflict, HostCpuUpdate
from .host_load import HostLoadGate
from .host_pressure import (
    HostPressureConflict,
    HostPressureSettings,
    HostPressureUpdate,
)
from .runtime_host_automation import HostAutomationRuntime
from .mcp_import import McpImportReport, McpImportRequest, import_mcp_config
from .memory_policy import (
    MemoryBudgetError,
    MemoryBudgetConflict,
    MemoryEnforcementUnavailable,
)
from .sandbox import SandboxUnavailable
from .runtime_coordination import CoordinationConflict
from .runtime_delivery import MAX_REQUEST_BYTES, HttpIntent
from .runtime_integration_effects import HOST_INTEGRATION_WRITES, HostIntegrationEffects
from .runtime_usage import RuntimeUsageResponse, RuntimeUsageService
from .turn_timing_reads import recent_turn_timings

HOST_OBSERVATION_ROUTES = {
    ("GET", "/api/v1/host-cpu-budget"),
    ("PUT", "/api/v1/host-cpu-budget"),
    ("GET", "/api/v1/host-pressure"),
    ("PUT", "/api/v1/host-pressure"),
    ("GET", "/api/v1/host-load"),
    ("GET", "/api/v1/diagnostics/settings"),
    ("PUT", "/api/v1/diagnostics/settings"),
    ("GET", "/api/v1/diagnostics/files"),
    ("GET", "/api/v1/diagnostics/errors"),
    ("GET", "/api/v1/diagnostics/performance"),
    ("GET", "/api/v1/diagnostics/performance/turns"),
    ("POST", "/api/v1/diagnostics/events"),
    ("POST", "/api/v1/diagnostics/incidents/resolve"),
    ("POST", "/api/v1/diagnostics/export"),
    ("POST", "/api/v1/browser-utilities/decode"),
    ("POST", "/api/v1/browser-utilities/compare"),
    ("POST", "/api/v1/mcp-servers/import"),
    ("GET", "/api/v1/butler/instructions"),
    ("PUT", "/api/v1/butler/instructions"),
    ("GET", "/api/v1/butler/check-interval"),
    ("GET", "/api/v1/butler/check-interval/summary-chats"),
    # Butler memory is one host store. Reads need no project worker or fence.
    ("GET", "/api/v1/butler/memory"),
    ("POST", "/api/v1/butler/memory/search"),
    ("PUT", "/api/v1/butler/check-interval"),
    ("GET", "/api/v1/butler/goal-models"),
    ("PUT", "/api/v1/butler/goal-models"),
    ("GET", "/api/v1/butler/reviewer-models"),
    ("PUT", "/api/v1/butler/reviewer-models"),
    ("GET", "/api/v1/butler/night-mode"),
    ("PUT", "/api/v1/butler/night-mode"),
    ("POST", "/api/v1/butler/night-mode/toggle"),
    ("GET", "/api/v1/automation/runtime"),
    ("POST", "/api/v1/automation/runtime/prepare"),
    ("GET", "/api/v1/vpn-profiles"),
    ("GET", "/api/v1/integrations/typesafe"),
    ("GET", "/api/v1/integrations/web-search"),
    ("GET", "/api/v1/runtime-usage"),
}
HOST_OBSERVATION_ROUTES |= HOST_INTEGRATION_WRITES

DIAGNOSTICS_EXPORT_PATH = "/api/v1/diagnostics/export"
# Bodies the project kernel accepted at the ordinary request bound. Every other
# host route keeps the smaller Settings bound.
_LARGE_BODY_PATHS = {
    "/api/v1/diagnostics/incidents/resolve",
    "/api/v1/browser-utilities/decode",
    "/api/v1/browser-utilities/compare",
    "/api/v1/mcp-servers/import",
}
# These post a body but change nothing a caller could need to replay, so they
# are answered directly and never saved.
_DIRECT_POST_PATHS = {
    "/api/v1/diagnostics/events",
    "/api/v1/butler/memory/search",
    "/api/v1/diagnostics/incidents/resolve",
    "/api/v1/browser-utilities/decode",
    "/api/v1/browser-utilities/compare",
}
_INCIDENT = re.compile(r"/api/v1/diagnostics/incidents/[^/]{1,300}")
_INCIDENT_ACTION = re.compile(
    r"/api/v1/diagnostics/incidents/[^/]{1,300}/actions/[^/]{1,300}"
)
_SENSITIVE_DETAIL = re.compile(
    r"/api/v1/diagnostics/incidents/[^/]{1,300}/sensitive-detail"
)
# Inside the host effect's own limit, which ends a request as unconfirmed.
_RETRY_WAIT_SECONDS = 60


def is_host_incident_route(method: str, path: str) -> bool:
    if method == "GET":
        return _INCIDENT.fullmatch(path) is not None
    return method == "POST" and (
        _INCIDENT_ACTION.fullmatch(path) is not None
        or _SENSITIVE_DETAIL.fullmatch(path) is not None
    )


def is_direct_host_post(path: str) -> bool:
    """A POST that is answered directly, so its reply is never written to disk.

    Revealed diagnostic detail must stay out of the saved command replies.
    """

    return path in _DIRECT_POST_PATHS or _SENSITIVE_DETAIL.fullmatch(path) is not None


def host_body_limit(path: str) -> int:
    return MAX_REQUEST_BYTES if path in _LARGE_BODY_PATHS else 128 * 1024


class HostObservations:
    def __init__(self, settings):
        self.settings, self.host = settings, settings.host
        self.gate = HostLoadGate()
        self.pressure = HostPressureSettings(
            self.host.data_root / "host-pressure.json", self.gate
        )

        async def capacity():
            return (await self.gate.snapshot()).cpu_capacity

        # No affinity-only PDF pool may claim memory-managed execution support.
        self.cpus = HostCpuBudget(
            self.host.data_root / "host-cpu-budget.json", capacity
        )
        self.automation = HostAutomationRuntime(settings.store, self.host.data_root)
        self.search = None
        self.integrations = HostIntegrationEffects(self)
        self.diagnostics = None
        self.allow_browser_diagnostics = False
        self._usage = None
        self._usage_lock = asyncio.Lock()

    def runtime_usage(self):
        # Tests and host replacement may supply another canonical credential
        # store. Never keep an independent or stale credential resolver.
        if (
            self._usage is None
            or self._usage.credentials is not self.settings.credentials
        ):
            self._usage = RuntimeUsageService(
                self.settings.store,
                self.settings.credentials,
                harness_account_reader=self.settings.operator.read_harness_account,
            )
        self._usage.transport = self.settings.usage_transport
        return self._usage

    async def start(self):
        await self.pressure.startup()
        if self.search is None:
            from .managed_search_runtime import ManagedSearchRuntime
            from .memory_runtime import MemoryComputeController

            self.memory_compute = MemoryComputeController(
                self.host.shared_services.recovery.budgets, self.host.data_root
            )
            self.search = ManagedSearchRuntime(
                store=self.settings.store,
                data_root=self.host.data_root,
                memory_compute=self.memory_compute,
            )
            self.automation.memory_compute = self.memory_compute

    async def close(self):
        if self._usage is not None:
            await self._usage.recorded_totals.close()
        close = getattr(self.search, "close", None)
        if callable(close):
            await close()
            return
        task = getattr(self.search, "_idle_task", None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def manager(self):
        manager = self.diagnostics or get_diagnostics()
        if manager is None:
            raise HTTPException(503, "Host diagnostics are not initialized")
        return manager

    def diagnostic_health(self) -> dict[str, bool | str]:
        """What an interface needs before it sends its own failures to Core.

        Nothing else from the diagnostics status belongs in the health answer.
        """

        manager = self.diagnostics or get_diagnostics()
        return {
            "degraded": manager is None or manager.degraded,
            "browser_event_ingress": (
                "enabled" if self.allow_browser_diagnostics else "disabled"
            ),
        }

    async def retry_harness_turn(self, turn_id: str, _operator_id: str):
        """Ask the turn's project to retry it, and wait for its answer.

        Only the project's worker owns the harness, so this is the same saved
        command as the chat's own Retry button.
        """

        turn = await self.settings.store.get(HarnessTurn, turn_id)
        delivery = self.settings.effect.delivery
        actor = self.settings.actor.get()
        try:
            receipt = await delivery.accept(
                HttpIntent.capture(
                    "POST",
                    f"/api/v1/harness-turns/{turn.id}/retry",
                    b"",
                    [(b"content-type", b"application/json")],
                    b"",
                ),
                project_id=turn.engagement_id,
                actor_id=actor,
                idempotency_key=f"diagnostic-retry:{uuid4()}",
            )
        except CoordinationConflict as error:
            raise HTTPException(409, str(error)) from error
        pending = {
            "status": "accepted",
            "command_id": receipt.command_id,
            "detail": "The project has not started the retry yet. It stays queued; "
            "do not retry it again.",
        }
        try:
            async with asyncio.timeout(_RETRY_WAIT_SECONDS):
                while True:
                    page = await delivery.page(actor, receipt.command_id, limit=128)
                    if page.state not in {"queued", "running"}:
                        break
                    await asyncio.sleep(0.2)
        except TimeoutError:
            # diagnostic-expected: the saved command is still queued for its project.
            return pending
        if not page.frames:
            raise HTTPException(
                409,
                "The project did not confirm whether the retry started. Check the "
                "chat before retrying.",
            )
        status = json.loads(page.frames[0].content)["status"]
        body = json.loads(
            b"".join(frame.content for frame in page.frames if frame.kind == "body")
            or b"{}"
        )
        if status >= 400:
            raise HTTPException(
                status, body.get("detail") or "The project refused the retry."
            )
        return {
            "status": "started",
            "replacement_turn_id": body["id"],
            "replacement_run_id": body.get("run_id"),
        }

    async def concurrency(self):
        observed = await self.host.shared_services.capacity.status()
        limits, used = observed["limits"], observed["used"]
        return {
            "provider_limit": limits.get("provider", 0),
            "background_limit": limits.get("background", 0),
            "active": used.get("provider", 0),
            "active_background": used.get("background", 0),
            "capacity": observed,
        }

    def mount(self, app, auth):
        def cpu_status(status):
            return status.model_copy(
                update={
                    "activation_unavailable_reason": "Background PDF execution requires a memory-managed CPU runner; this Core has no supported PDF executor."
                }
            )

        dependencies = [Depends(auth)]
        self.integrations.mount(app, auth)

        @app.get(
            "/api/v1/runtime-usage",
            response_model=RuntimeUsageResponse,
            dependencies=dependencies,
        )
        async def runtime_usage(response: Response, refresh: bool = False):
            response.headers["Cache-Control"] = "no-store"
            async with self._usage_lock:
                return await self.runtime_usage().read(refresh=refresh)

        @app.exception_handler(SandboxUnavailable)
        async def sandbox_unavailable(_request, error):
            # diagnostic-expected: unsupported image enforcement is a recorded
            # capability refusal; the memory ledger retains its blocked job.
            from starlette.responses import JSONResponse

            return JSONResponse({"detail": str(error)}, status_code=503)

        @app.exception_handler(MemoryBudgetError)
        async def memory_unavailable(_request, error):
            # diagnostic-expected: expose budget/admission refusals truthfully.
            from starlette.responses import JSONResponse

            return JSONResponse(
                {"detail": str(error)},
                status_code=409
                if isinstance(error, MemoryBudgetConflict)
                else 503
                if isinstance(error, MemoryEnforcementUnavailable)
                else 422,
            )

        app.include_router(
            butler_instructions_router(self.host.data_root, self.settings.store),
            prefix="/api/v1",
            dependencies=dependencies,
        )

        @app.get(
            "/api/v1/butler/memory",
            response_model=ButlerMemoryList,
            dependencies=dependencies,
        )
        async def butler_memory(
            engagement_id: str, limit: int = Query(default=100, ge=1, le=200)
        ):
            await self.settings.store.get(Engagement, engagement_id)
            return await self.host.shared_services.memory.operator_list(
                engagement_id, limit=limit
            )

        @app.post(
            "/api/v1/butler/memory/search",
            response_model=ButlerMemoryList,
            dependencies=dependencies,
        )
        async def search_butler_memory(request: ButlerMemorySearchRequest):
            await self.settings.store.get(Engagement, request.engagement_id)
            return await self.host.shared_services.memory.operator_search(
                request.engagement_id, request.query, limit=request.limit
            )

        @app.get("/api/v1/host-cpu-budget", dependencies=dependencies)
        async def cpu(response: Response):
            response.headers["Cache-Control"] = "private, no-store"
            return cpu_status(await self.cpus.status())

        @app.put("/api/v1/host-cpu-budget", dependencies=dependencies)
        async def save_cpu(body: HostCpuUpdate):
            try:
                return cpu_status(await self.cpus.update(body))
            except HostCpuConflict as error:
                raise HTTPException(409, str(error)) from error

        @app.get("/api/v1/host-pressure", dependencies=dependencies)
        async def pressure(response: Response):
            response.headers["Cache-Control"] = "private, no-store"
            value = await self.pressure.status()
            value["concurrency"] = await self.concurrency()
            return value

        @app.put("/api/v1/host-pressure", dependencies=dependencies)
        async def save_pressure(body: HostPressureUpdate, response: Response):
            try:
                await self.pressure.update(body)
            except HostPressureConflict as error:
                raise HTTPException(409, str(error)) from error
            return await pressure(response)

        @app.get("/api/v1/host-load", dependencies=dependencies)
        async def load():
            return {
                **(await self.gate.snapshot()).public(),
                "concurrency": await self.concurrency(),
            }

        @app.exception_handler(DiagnosticsError)
        async def diagnostics_error(_request, error):
            from starlette.responses import JSONResponse

            return JSONResponse({"detail": str(error)}, status_code=503)

        @app.get("/api/v1/diagnostics/settings", dependencies=dependencies)
        async def diagnostic_settings():
            return self.manager().settings.as_dict()

        @app.put("/api/v1/diagnostics/settings", dependencies=dependencies)
        async def save_diagnostic_settings(body: DiagnosticsSettingsRequest):
            return (
                await asyncio.to_thread(
                    self.manager().update_settings,
                    body.model_dump(mode="json", by_alias=True),
                )
            ).as_dict()

        @app.get("/api/v1/diagnostics/files", dependencies=dependencies)
        async def files():
            manager = self.manager()
            return await asyncio.to_thread(
                lambda: {"files": manager.list_files(), "health": manager.status()}
            )

        @app.get("/api/v1/diagnostics/performance", dependencies=dependencies)
        async def performance():
            # This process's own timings; each project worker keeps its own.
            snapshot = await asyncio.to_thread(
                self.settings.store.database.performance.snapshot
            )
            return JSONResponse(
                snapshot, headers={"Cache-Control": "private, no-store"}
            )

        @app.get("/api/v1/diagnostics/performance/turns", dependencies=dependencies)
        async def turn_performance(
            limit: int = Query(50, ge=1, le=200),
            engagement_id: str | None = Query(None, max_length=200),
        ):
            summary = await recent_turn_timings(
                self.settings.store, limit=limit, engagement_id=engagement_id
            )
            return JSONResponse(summary, headers={"Cache-Control": "private, no-store"})

        @app.get("/api/v1/diagnostics/errors", dependencies=dependencies)
        async def errors(
            feature: str | None = Query(None, min_length=1, max_length=64),
            after: str | None = Query(None, min_length=1, max_length=64),
            limit: int = Query(100, ge=1, le=500),
        ):
            return {
                "errors": await asyncio.to_thread(
                    self.manager().recent_errors,
                    feature=feature,
                    after=after,
                    limit=limit,
                )
            }

        @app.post("/api/v1/diagnostics/events", dependencies=dependencies)
        async def browser_events(body: BrowserDiagnosticBatch):
            if not self.allow_browser_diagnostics:
                raise HTTPException(
                    403,
                    "browser diagnostic ingress is disabled for this Core binding",
                )
            manager, identities = self.manager(), []
            for event in body.events:
                fields = event.model_dump(
                    exclude={
                        "schema_",
                        "level",
                        "feature",
                        "event_code",
                        "message",
                        "sensitive_detail_available",
                        "sensitive_detail_expires_at",
                    }
                )
                identity = manager.record(
                    event.level,
                    event.feature,
                    event.event_code,
                    event.message,
                    source="browser",
                    **fields,
                )
                if identity:
                    identities.append(identity)
            return {"accepted": len(body.events), "error_ids": identities}

        app.include_router(
            diagnostic_incident_router(
                store=self.settings.store,
                manager=self.manager,
                performance=lambda: self.settings.store.database.performance.snapshot(),
                harness_health=self.settings.harness_health,
                retry_turn=self.retry_harness_turn,
            ),
            prefix="/api/v1",
            dependencies=dependencies,
        )

        # Pure text conversion. It needs no project, and the global SQL app
        # would hold its database lock for a megabyte of work.
        utilities = BrowserUtilities()

        @app.post("/api/v1/browser-utilities/decode", dependencies=dependencies)
        async def browser_decode(body: DecoderRequest):
            return await asyncio.to_thread(utilities.decode, body)

        @app.post("/api/v1/browser-utilities/compare", dependencies=dependencies)
        async def browser_compare(body: CompareRequest):
            return await utilities.compare(body)

        @app.post(
            "/api/v1/mcp-servers/import",
            response_model=McpImportReport,
            dependencies=dependencies,
        )
        async def import_mcp_servers(body: McpImportRequest):
            # Imported secrets go to the host's vault, which SQL cannot confirm.
            return await import_mcp_config(
                body,
                store=self.settings.store,
                credential_store=self.settings.credentials,
            )

        @app.get("/api/v1/automation/runtime", dependencies=dependencies)
        async def automation(
            engagement_id: str | None = Query(None, min_length=1, max_length=200),
        ):
            return await self.automation.runtime_info(engagement_id=engagement_id)

        @app.post("/api/v1/automation/runtime/prepare", dependencies=dependencies)
        async def prepare():
            return await self.automation.prepare()

        @app.get("/api/v1/vpn-profiles", dependencies=dependencies)
        async def vpns(
            response: Response,
            offset: int = Query(0, ge=0),
            limit: int = Query(1000, ge=1, le=1000),
        ):
            from .integration_settings import public_vpn_profiles

            rows, next_offset = await public_vpn_profiles(
                self.settings.store,
                self.settings.credentials,
                offset=offset,
                limit=limit,
            )
            if next_offset is not None:
                response.headers["X-Nebula-Next-Offset"] = str(next_offset)
                response.headers["X-Nebula-Partial"] = "true"
            return rows

        @app.get("/api/v1/integrations/typesafe", dependencies=dependencies)
        async def typesafe():
            from .integration_settings import typesafe_integration_status

            return await typesafe_integration_status(
                self.settings.store, self.settings.credentials
            )

        @app.get("/api/v1/integrations/web-search", dependencies=dependencies)
        async def search():
            return await self.integrations.search_status()
