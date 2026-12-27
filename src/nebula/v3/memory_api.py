"""Authenticated memory settings shared by the browser and Butler."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response

from .diagnostics import record_caught_exception
from .domain import NebulaModel, RunnerProfile
from .memory_actor import memory_actor
from .memory_budget import (
    HostCommandItem,
    HostCommandSettings,
    HostCommandSettingsUpdate,
    HostCommandView,
    MemoryBudgetService,
    MemoryBudgetStatus,
    MemoryJob,
)
from .memory_policy import (
    ExecutionEnvironment,
    MemoryBudgetConflict,
    MemoryBudgetError,
    MemoryBudgetUpdate,
    MemoryEnforcementUnavailable,
    MemoryRunnerCapabilities,
    MemoryRunningUpdate,
)
from .memory_runtime import probe_memory_runner
from .storage import NebulaStore


class MemoryRunnerChoice(NebulaModel):
    id: str
    name: str
    enabled: bool
    environment: ExecutionEnvironment = "container"
    capabilities: MemoryRunnerCapabilities | None = None


class MemoryBudgetSettings(MemoryBudgetStatus):
    profiles: list[MemoryRunnerChoice]


class MemoryJobList(NebulaModel):
    items: list[MemoryJob]
    display_limit: int
    at_limit: bool


class MemoryApi:
    def __init__(
        self,
        app: FastAPI,
        store: NebulaStore,
        service: MemoryBudgetService,
        require_auth,
        *,
        runner_factory: Callable[[RunnerProfile], Any] | None = None,
        apply_running: Callable[[str, MemoryRunningUpdate, str], Awaitable[MemoryJob]]
        | None = None,
        register_running_apply: bool = True,
        host_runner: Any = None,
    ):
        self.host_runner = host_runner
        self.store, self.service, self.runner_factory, self.apply_running = (
            store,
            service,
            runner_factory,
            apply_running,
        )
        self.capabilities: dict[str, MemoryRunnerCapabilities] = {}
        self.runners: dict[str, Any] = {}
        prefix = "/api/v1/memory-budgets"
        dependencies = [Depends(require_auth)]

        @app.get(
            prefix,
            response_model=MemoryBudgetSettings,
            tags=["system"],
            dependencies=dependencies,
        )
        async def read(response: Response):
            response.headers["Cache-Control"] = "private, no-store"
            await self._refresh_host_runner()
            profiles = await self._profiles()
            result = await self.service.status(self._capabilities())
            return {**result.model_dump(mode="json"), "profiles": profiles}

        @app.put(
            prefix,
            response_model=MemoryBudgetSettings,
            tags=["system"],
            dependencies=dependencies,
        )
        async def save(body: MemoryBudgetUpdate, request: Request, response: Response):
            response.headers["Cache-Control"] = "private, no-store"
            await self._refresh_host_runner()
            profiles = await self._profiles()
            try:
                result = await self.service.save(
                    body,
                    actor_id=self._actor(request),
                    permitted_profiles=[item.id for item in profiles if item.enabled],
                    capabilities=self._capabilities(),
                )
                await self._limit_host_commands()
                return {**result.model_dump(mode="json"), "profiles": profiles}
            except MemoryBudgetConflict as error:
                # diagnostic-expected: revision conflicts require explicit readback.
                raise HTTPException(409, str(error)) from error
            except MemoryBudgetError as error:
                # diagnostic-expected: invalid limits never reach a runner.
                raise HTTPException(422, str(error)) from error

        @app.get(
            prefix + "/jobs",
            response_model=MemoryJobList,
            tags=["system"],
            dependencies=dependencies,
        )
        async def jobs(
            response: Response, limit: int = Query(default=100, ge=1, le=256)
        ):
            response.headers["Cache-Control"] = "private, no-store"
            items = await self.service.list_jobs(limit=limit)
            return {
                "items": items,
                "display_limit": limit,
                "at_limit": len(items) == limit,
            }

        @app.get(
            prefix + "/jobs/{job_id}",
            response_model=MemoryJob,
            tags=["system"],
            dependencies=dependencies,
        )
        async def job(job_id: str, response: Response):
            response.headers["Cache-Control"] = "private, no-store"
            return await self.job_details(job_id)

        @app.post(
            prefix + "/runners/{profile_id}/probe",
            response_model=MemoryRunnerCapabilities,
            tags=["system"],
            dependencies=dependencies,
        )
        async def probe(profile_id: str, response: Response):
            response.headers["Cache-Control"] = "private, no-store"
            profiles = await self._profiles()
            if not any(item.id == profile_id and item.enabled for item in profiles):
                raise HTTPException(
                    404, "Choose an enabled execution profile from the list"
                )
            runner = self.runners.get(profile_id)
            if runner is None:
                if self.runner_factory is None:
                    raise HTTPException(
                        503,
                        "Connect a verified container execution profile before checking enforcement",
                    )
                profile = await self.store.get(RunnerProfile, profile_id)
                runner = self.runner_factory(profile)
            capability = await probe_memory_runner(runner, profile_id=profile_id)
            self.capabilities[profile_id], self.runners[profile_id] = capability, runner
            return capability

        @app.get(
            prefix + "/host-commands",
            response_model=HostCommandView,
            tags=["system"],
            dependencies=dependencies,
        )
        async def host_commands(
            response: Response,
            tool_call_id: str | None = Query(default=None, max_length=200),
        ):
            """Running and queued Host commands across every project."""
            response.headers["Cache-Control"] = "private, no-store"
            view = await self.service.host_command_view()
            if tool_call_id is None and self.host_runner is not None:
                try:
                    async with asyncio.timeout(2):
                        capability = await self.host_runner.capabilities()
                except TimeoutError:
                    # diagnostic-expected: a slow runner leaves this unknown.
                    return view
                if capability.kernel_enforced:
                    view = view.model_copy(
                        update={"total_limit": capability.total_limit}
                    )
            if tool_call_id is not None:
                view = view.model_copy(
                    update={
                        "running": [
                            item
                            for item in view.running
                            if item.tool_call_id == tool_call_id
                        ],
                        "queued": [
                            item
                            for item in view.queued
                            if item.tool_call_id == tool_call_id
                        ],
                    }
                )
            return view

        @app.put(
            prefix + "/host-commands/settings",
            response_model=HostCommandSettings,
            tags=["system"],
            dependencies=dependencies,
        )
        async def save_host_command_settings(
            body: HostCommandSettingsUpdate, request: Request, response: Response
        ):
            response.headers["Cache-Control"] = "private, no-store"
            try:
                return await self.service.save_host_command_settings(
                    body, actor_id=self._actor(request)
                )
            except MemoryBudgetConflict as error:
                raise HTTPException(409, str(error)) from error

        @app.post(
            prefix + "/host-commands/{job_id}/cancel",
            response_model=HostCommandItem,
            tags=["system"],
            dependencies=dependencies,
        )
        async def cancel_host_command(
            job_id: str, request: Request, response: Response
        ):
            response.headers["Cache-Control"] = "private, no-store"
            return await self.cancel_host_command(job_id, self._actor(request))

        async def apply(job_id: str, body: MemoryRunningUpdate, request: Request):
            return await self.apply_job_limits(job_id, body, self._actor(request))

        if register_running_apply:
            app.add_api_route(
                prefix + "/jobs/{job_id}/apply",
                apply,
                methods=["POST"],
                response_model=MemoryJob,
                tags=["system"],
                dependencies=dependencies,
            )

    async def cancel_host_command(self, job_id: str, actor_id: str) -> HostCommandItem:
        """Cancel a queued Host command, or stop a running one and its group.

        A running command is stopped by removing its protected group, which
        kills every process in it; its worker then reports it as cancelled.
        """
        try:
            job = await self.service.request_host_command_cancel(
                job_id, actor_id=actor_id
            )
        except MemoryBudgetConflict as error:
            raise HTTPException(409, str(error)) from error
        except MemoryBudgetError as error:
            raise HTTPException(404, str(error)) from error
        if job.state not in {"finished", "queued", "blocked"}:
            if self.host_runner is None:
                raise HTTPException(
                    503, "The protected Host runner is unavailable; try again"
                )
            try:
                await self.host_runner.remove(job_id)
            except Exception as error:
                # The worker's own cleanup can remove the group first once the
                # killed command exits; only a group that still exists failed.
                if await self.host_runner.observe(job_id) is not None:
                    raise HTTPException(
                        503, "The command could not be stopped yet; try again"
                    ) from error
        return HostCommandItem.from_job(await self.service.get_job(job_id))

    async def job_details(self, job_id: str) -> MemoryJob:
        try:
            return await self.service.get_job(job_id)
        except MemoryBudgetError as error:
            # diagnostic-expected: a deleted or unknown job has no application proof.
            raise HTTPException(404, str(error)) from error

    async def apply_job_limits(
        self, job_id: str, body: MemoryRunningUpdate, actor_id: str
    ) -> MemoryJob:
        if self.apply_running is None:
            raise HTTPException(
                503,
                "This runner cannot change running limits. Save budgets for new jobs and explicitly retry instead.",
            )
        try:
            return await self.apply_running(job_id, body, actor_id)
        except MemoryBudgetConflict as error:
            # diagnostic-expected: no stale application may change a job.
            raise HTTPException(409, str(error)) from error
        except MemoryEnforcementUnavailable as error:
            # diagnostic-expected: unsupported limits never fall back to unrestricted execution.
            raise HTTPException(503, str(error)) from error
        except MemoryBudgetError as error:
            # diagnostic-expected: explicit impact acknowledgement and bounds are validated before application.
            raise HTTPException(422, str(error)) from error

    @staticmethod
    def _actor(request: Request) -> str:
        return (
            memory_actor.get()
            or getattr(request.state, "auth_device_id", None)
            or "operator"
        )

    async def _profiles(self) -> list[MemoryRunnerChoice]:
        profiles = await self.store.list_entities(RunnerProfile)
        return [
            MemoryRunnerChoice(
                id=profile.id,
                name=profile.name,
                enabled=profile.enabled,
                capabilities=self.capabilities.get(profile.id),
            )
            for profile in profiles
        ]

    async def _limit_host_commands(self) -> None:
        """Give the runner the saved budget; the next command also sends it."""

        if self.host_runner is None:
            return
        try:
            async with asyncio.timeout(5):
                total = await self.service.host_command_total_bytes(
                    await self.host_runner.capabilities()
                )
                if total is not None:
                    await self.host_runner.limit_total(total)
        except (MemoryBudgetError, TimeoutError) as error:
            record_caught_exception(
                "runtime",
                "memory.total_limit_unapplied",
                "The saved memory budget did not reach the host memory runner; the next Host command applies it.",
                error,
                stage="memory-budget",
            )

    async def _refresh_host_runner(self) -> None:
        """Report the protected local runner as the Host (local) environment."""
        if self.host_runner is None:
            return
        capability = await self.host_runner.capabilities()
        self.capabilities[capability.profile_id or "host"] = capability

    def _capabilities(self) -> list[MemoryRunnerCapabilities]:
        items = list(self.capabilities.values())
        known = {item.environment for item in items}
        environments: tuple[ExecutionEnvironment, ...] = (
            "local",
            "container",
            "ssh",
            "remote",
            "cpu-worker",
        )
        for environment in environments:
            if environment not in known:
                items.append(
                    MemoryRunnerCapabilities(
                        environment=environment,
                        detail="Choose a verified memory-managed runner. Unrestricted execution is unavailable for required budgets.",
                    )
                )
        return items
