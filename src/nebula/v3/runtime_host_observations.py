"""Canonical host Settings services, separate from project controllers."""

from __future__ import annotations

import asyncio

from fastapi import Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse

from .butler_instructions_management import butler_instructions_router
from .butler_memory import ButlerMemoryList, ButlerMemorySearchRequest
from .diagnostic_requests import BrowserDiagnosticBatch, DiagnosticsSettingsRequest
from .diagnostics import DiagnosticsError, get_diagnostics
from .domain import Engagement
from .host_cpu_budget import HostCpuBudget, HostCpuConflict, HostCpuUpdate
from .host_load import HostLoadGate
from .host_pressure import (
    HostPressureConflict,
    HostPressureSettings,
    HostPressureUpdate,
)
from .runtime_host_automation import HostAutomationRuntime
from .memory_policy import (
    MemoryBudgetError,
    MemoryBudgetConflict,
    MemoryEnforcementUnavailable,
)
from .sandbox import SandboxUnavailable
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
                    "browser diagnostic ingress is disabled outside development mode",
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
