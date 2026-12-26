"""Host-owned external Settings operations without a project execution Kernel."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import os
import re
import time
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from starlette.responses import JSONResponse

from .saved_credentials import (
    SAVED_CREDENTIALS_PATH,
    SavedCredentialService,
    mount_saved_credential_routes,
)
from .credentials import (
    CredentialCreateRequest,
    CredentialError,
    CredentialStore,
    CredentialUnavailableError,
)
from .domain import (
    HarnessProfile,
    LibraryItem,
    PairedDeviceSession,
    ProviderProfile,
    RunnerProfile,
    utc_now,
)
from .interrupted_indexes import InterruptedIndexes
from .model_catalog import (
    OPENROUTER_PROVIDER_DIRECTORY_URL,
    openrouter_upstream_providers,
)
from .memory_actor import memory_actor
from .memory_budget import MemoryJob
from .memory_policy import MemoryRunningUpdate
from .public_commit_review import PublicCommitReviewRequest
from .provider_settings import (
    ProviderCapabilityVerifyRequest,
    _discover_local_provider_services,
    _provider_health,
    _verify_provider_capability,
    persist_provider_model_catalog,
)
from .providers import provider_from_profile
from .runtime_delivery import (
    MAX_LIBRARY_INGEST_REQUEST_BYTES,
    HttpIntent,
    RuntimeDelivery,
)
from .runtime_host_delivery import HOST_EFFECT, HostEffectDelivery
from .runtime_host_library import (
    LIBRARY_ARTIFACT_CONTENT,
    LIBRARY_INGEST_PATH,
    HostLibrary,
    is_host_library_route,
)
from .runtime_host_observations import (
    DIAGNOSTICS_EXPORT_PATH,
    HOST_OBSERVATION_ROUTES,
    HostObservations,
    host_body_limit,
    is_direct_host_post,
    is_host_incident_route,
)
from .runtime_host_operator import (
    HOST_OPERATOR_ROUTES,
    HostOperator,
    is_host_operator_route,
)
from .runtime_integration_effects import is_host_integration_write
from .runtime_global_settings import is_global_settings_host_route
from .runtime_vault import RuntimeVault
from .environments import SshEnvironmentSettings
from .storage import ConflictError, NebulaStore, NotFoundError

_MEMORY_JOB = re.compile(r"/api/v1/memory-budgets/jobs/([A-Za-z0-9_.:-]{1,200})")
_MEMORY_APPLY = re.compile(
    r"/api/v1/memory-budgets/jobs/([A-Za-z0-9_.:-]{1,200})/apply"
)
MAX_HOST_LIBRARY_PAYLOAD_BYTES = 40 * 1024**2
# SSH host settings and actions. They name no project, so the host serves them:
# probe and memory-runner install also connect over SSH from Core's host.
_SSH_ENVIRONMENT = re.compile(r"/api/v1/ssh-environments/[^/]{1,200}")
_SSH_ENVIRONMENT_ACTION = re.compile(
    r"/api/v1/ssh-environments/[^/]{1,200}/(?:probe|memory-runner)"
)


def is_ssh_environment_write(method, path):
    return (
        method in {"PUT", "DELETE"} and _SSH_ENVIRONMENT.fullmatch(path) is not None
    ) or (method == "POST" and _SSH_ENVIRONMENT_ACTION.fullmatch(path) is not None)


class _Forward(Response):
    def __init__(self, application):
        super().__init__()
        self.application = application

    async def __call__(self, scope, receive, send):
        await self.application(scope, receive, send)


@dataclass(frozen=True)
class _ReadIntent:
    """A transient read with the same bounded path/query/header validation."""

    path: str
    query: str
    headers: list[tuple[str, str]]
    method: Literal["GET"] = "GET"

    @classmethod
    def capture(cls, path, query, headers):
        # Reuse envelope validation without widening the durable mutation model.
        checked = HttpIntent.capture("POST", path, query, headers, b"")
        return cls(checked.path, checked.query, checked.headers)

    def body(self):
        return b""


def is_host_settings_route(method, path):
    return (
        (method == "GET" and _MEMORY_JOB.fullmatch(path))
        or (method == "POST" and _MEMORY_APPLY.fullmatch(path))
        or (method, path) in HOST_OBSERVATION_ROUTES
        or is_host_incident_route(method, path)
        or is_host_integration_write(method, path)
        or is_global_settings_host_route(method, path)
        or is_host_operator_route(method, path)
        or is_host_library_route(method, path)
        or is_ssh_environment_write(method, path)
        or (
            (
                method == "GET"
                and path in {"/api/v1/desktop-browser-mode", "/api/v1/ssh-environments"}
            )
            or (method == "GET" and path == "/api/v1/credentials/vault")
            or (method == "POST" and path == "/api/v1/credentials")
            or (
                method == "GET"
                and re.fullmatch(r"/api/v1/credentials/[^/]+/status", path)
            )
            or (method == "DELETE" and re.fullmatch(r"/api/v1/credentials/[^/]+", path))
            or (method in {"GET", "POST"} and path == SAVED_CREDENTIALS_PATH)
            or (
                method in {"PATCH", "DELETE"}
                and re.fullmatch(SAVED_CREDENTIALS_PATH + r"/[a-z0-9-]{1,64}", path)
            )
        )
    )


class HostSettings:
    def __init__(
        self,
        host,
        *,
        credentials=None,
        provider_factory=None,
        runner_factory=None,
        harness_factory=None,
    ):
        self.host = host
        self.store = NebulaStore(host.coordinator.database)
        self.credentials = credentials or CredentialStore()
        self.provider_factory = provider_factory or (
            lambda profile: provider_from_profile(profile, self.credentials.resolve)
        )
        self.runner_factory, self.harness_factory = runner_factory, harness_factory
        self.directory_transport = self.credit_transport = None
        self.usage_transport = None
        self.ssh_discover = None
        # ~/.ssh/config by default; tests point it at a fixture file.
        self.ssh_config_path = None
        self._directory = None
        self._directory_at = 0.0
        self.actor = ContextVar("host_settings_actor", default="")
        self.delegated_authority = ContextVar("host_settings_authority", default=None)
        self.effect = None
        self.interrupted_indexes: InterruptedIndexes | None = None
        self.read_slots = asyncio.Semaphore(8)
        self.library_ingest_slots = asyncio.Semaphore(1)
        self.observations = HostObservations(self)
        self.operator = HostOperator(self)
        self.library = HostLibrary(self)
        self.app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        self._routes()
        self.observations.mount(self.app, self._authorized)
        self.operator.mount(self.app, self._authorized)
        self.library.mount(self.app, self._authorized)
        from .runtime_host_settings_bridge import HostSettingsBridge

        self.assistant_bridge = HostSettingsBridge(self)

    async def start(self):
        await self.observations.start()
        await self.operator.start()
        await self.library.start()
        if self.effect is None:
            delivery = RuntimeDelivery(
                self.host.coordinator.coordination,
                RuntimeVault(
                    self.host.data_root / "runtime" / "payloads",
                    # Nested base64 in this route's serialized intent exceeds
                    # the ordinary 16 MiB vault bound. Other bodies stay capped.
                    maximum_bytes=MAX_HOST_LIBRARY_PAYLOAD_BYTES,
                ),
            )
            self.effect = HostEffectDelivery(delivery, self)
            await self.effect.start()
            self.interrupted_indexes = InterruptedIndexes(
                self.store, self.library.artifacts, self.library._index(), LibraryItem
            )
            await self.interrupted_indexes.start()

    async def close(self):
        if self.effect is not None:
            await self.effect.close()
        if self.interrupted_indexes is not None:
            await self.interrupted_indexes.close()
        await self.library.close()
        await self.operator.close()
        await self.observations.close()
        await self.assistant_bridge.close()
        await self.store.event_history.close()

    async def __call__(self, scope, receive, send):
        token = self.actor.set(scope.get("state", {}).get("global_actor", ""))
        try:
            await self.app(scope, receive, send)
        finally:
            self.actor.reset(token)

    async def _authorized(self):
        authority = self.delegated_authority.get()
        if authority is not None:
            async with self.host.coordinator.coordination.fenced(authority):
                pass
        actor = self.actor.get()
        if actor == "operator":
            return actor
        if actor.startswith("device:"):
            try:
                device = await self.store.get(PairedDeviceSession, actor[7:])
            except NotFoundError:
                # diagnostic-expected: a removed accepting device is denied by the authorization check below.
                device = None
            now = utc_now()
            if (
                device
                and device.revoked_at is None
                and device.idle_expires_at > now
                and device.absolute_expires_at > now
            ):
                return actor
        raise HTTPException(401, "The accepting device session is no longer authorized")

    def _routes(self):
        app, auth = self.app, [Depends(self._authorized)]
        mount_saved_credential_routes(
            app,
            SavedCredentialService(self.store, self.credentials),
            dependencies=auth,
        )

        @app.get(
            "/api/v1/memory-budgets/jobs/{job_id}",
            response_model=MemoryJob,
            dependencies=auth,
        )
        async def memory_job(job_id: str):
            # The assistant's apply verification reads the same authoritative
            # job as the public Memory API, without a project controller.
            return await self.host.shared_services.memory_control.api.job_details(
                job_id
            )

        @app.post(
            "/api/v1/memory-budgets/jobs/{job_id}/apply",
            response_model=MemoryJob,
            dependencies=auth,
        )
        async def apply_memory_job(job_id: str, body: MemoryRunningUpdate):
            return await self.host.shared_services.memory_control.api.apply_job_limits(
                job_id, body, memory_actor.get() or self.actor.get()
            )

        @app.get("/api/v1/desktop-browser-mode", dependencies=auth)
        async def desktop_browser_mode():
            services = self.host.shared_services
            cutover = (
                bool(services and services.browser_bridge.enabled)
                or os.environ.get("NEBULA_ONE_BROWSER_CUTOVER") == "1"
            )
            return {
                "one_browser_cutover": cutover,
                "agent_security_enabled": cutover
                or os.environ.get("NEBULA_AGENT_SECURITY_ENABLED") == "1",
            }

        @app.get("/api/v1/ssh-environments", dependencies=auth)
        async def ssh_environments(resolve: bool = Query(default=True)):
            if self.ssh_discover is not None:
                return await self.ssh_discover(resolve=resolve)
            from .environments import SshEnvironmentService

            return await SshEnvironmentService(self.store).discover(resolve=resolve)

        def ssh_service():
            from .environments import SshEnvironmentService

            return SshEnvironmentService(self.store, config_path=self.ssh_config_path)

        @app.put("/api/v1/ssh-environments/{alias}", dependencies=auth)
        async def save_ssh_environment(alias: str, body: SshEnvironmentSettings):
            return await ssh_service().save(alias, body)

        @app.delete(
            "/api/v1/ssh-environments/{alias}", status_code=204, dependencies=auth
        )
        async def forget_ssh_environment(
            alias: str, expected_revision: int | None = Query(default=None, ge=1)
        ):
            await ssh_service().forget(alias, expected_revision=expected_revision)
            return Response(status_code=204)

        @app.post("/api/v1/ssh-environments/{alias}/probe", dependencies=auth)
        async def probe_ssh_environment(alias: str):
            return await ssh_service().probe(alias)

        @app.post("/api/v1/ssh-environments/{alias}/memory-runner", dependencies=auth)
        async def install_ssh_memory_runner(alias: str):
            return await ssh_service().install_memory_runner(alias)

        @app.exception_handler(NotFoundError)
        async def missing(_request, error):
            return JSONResponse({"detail": str(error)}, status_code=404)

        @app.exception_handler(ConflictError)
        async def conflict(_request, error):
            return JSONResponse({"detail": str(error)}, status_code=409)

        @app.exception_handler(ValueError)
        async def invalid(_request, error):
            return JSONResponse({"detail": str(error)}, status_code=422)

        @app.exception_handler(CredentialError)
        async def credential_error(_request, error):
            return JSONResponse(
                {"detail": str(error)},
                status_code=503
                if isinstance(error, CredentialUnavailableError)
                else 409,
            )

        @app.get("/api/v1/credentials/vault", dependencies=auth)
        async def vault():
            state = await asyncio.to_thread(lambda: self.credentials.vault_state)
            return {"state": state, "available": state == "available"}

        @app.get("/api/v1/credentials/{reference}/status", dependencies=auth)
        async def credential_status(reference: str):
            return await asyncio.to_thread(self.credentials.status, reference)

        @app.post("/api/v1/credentials", dependencies=auth, status_code=201)
        async def credential_create(body: CredentialCreateRequest):
            return await asyncio.to_thread(self.credentials.create, body.trimmed())

        @app.delete(
            "/api/v1/credentials/{reference}", dependencies=auth, status_code=204
        )
        async def credential_delete(reference: str):
            await asyncio.to_thread(self.credentials.delete, reference)
            return Response(status_code=204)

        @app.get("/api/v1/providers/discover-local", dependencies=auth)
        async def discover():
            return await _discover_local_provider_services(self.provider_factory)

        @app.get("/api/v1/providers/openrouter/upstream-providers", dependencies=auth)
        async def upstreams():
            if (
                self._directory is not None
                and time.monotonic() - self._directory_at < 3600
            ):
                return self._directory
            try:
                async with httpx.AsyncClient(
                    timeout=10,
                    transport=self.directory_transport,
                    follow_redirects=False,
                ) as client:
                    response = await client.get(OPENROUTER_PROVIDER_DIRECTORY_URL)
                response.raise_for_status()
                value = openrouter_upstream_providers(response.json())
            except (httpx.HTTPError, ValueError):
                raise HTTPException(
                    502,
                    "OpenRouter's provider directory is unavailable; retry shortly.",
                ) from None
            self._directory, self._directory_at = value, time.monotonic()
            return value

        @app.post("/api/v1/providers/{provider_id}/health", dependencies=auth)
        async def health(provider_id: str):
            return await self.provider_health(provider_id)

        @app.post("/api/v1/provider-health/refresh", dependencies=auth)
        async def refresh_all():
            profiles = await self.store.list_entities(ProviderProfile, limit=1000)
            if await self.store.list_entities(ProviderProfile, offset=1000, limit=1):
                raise HTTPException(
                    413,
                    "Refresh at most 1000 providers together; check additional profiles individually",
                )
            semaphore = asyncio.Semaphore(8)

            async def check(profile):
                async with semaphore:
                    return await self.provider_health(profile.id)

            return await asyncio.gather(*(check(profile) for profile in profiles))

        @app.post(
            "/api/v1/providers/{provider_id}/capabilities/verify", dependencies=auth
        )
        async def verify(provider_id: str, body: ProviderCapabilityVerifyRequest):
            profile = await self.store.get(ProviderProfile, provider_id)
            if profile.revision != body.expected_revision:
                raise ConflictError(
                    "Provider revision changed; refresh before verifying"
                )
            return await _verify_provider_capability(
                self.store, profile, body.model, self.provider_factory
            )

        @app.post(
            "/api/v1/providers/{provider_id}/openrouter/credits/refresh",
            dependencies=auth,
        )
        async def credits(provider_id: str):
            from .butler_resources import record_openrouter_credit
            from .provider_credits import read_openrouter_credits

            profile = await self.store.get(ProviderProfile, provider_id)
            snapshot = await read_openrouter_credits(
                profile, self.credentials, transport=self.credit_transport
            )
            if (
                snapshot.status == "observed"
                and profile.openrouter_management_secret_ref
            ):
                await record_openrouter_credit(
                    self.store,
                    snapshot=snapshot,
                    management_ref=profile.openrouter_management_secret_ref,
                )
            return snapshot

        @app.post("/api/v1/runner-profiles/{profile_id}/probe", dependencies=auth)
        async def runner_probe(profile_id: str):
            from .runner_profiles import container_runner_profile
            from .sandbox import ContainerSandboxRunner

            profile = await self.store.get(RunnerProfile, profile_id)
            runner = (
                self.runner_factory(profile)
                if self.runner_factory
                else ContainerSandboxRunner(profile=container_runner_profile(profile))
            )
            healthy, detail = await runner.available()
            return await self.store.update(
                RunnerProfile,
                profile.id,
                {
                    "healthy": healthy,
                    "last_health_at": utc_now(),
                    "last_health_detail": detail,
                },
                expected_revision=profile.revision,
            )

        @app.post("/api/v1/harnesses/{profile_id}/health", dependencies=auth)
        async def harness_health(profile_id: str):
            return await self.harness_health(profile_id)

        @app.post("/api/v1/harnesses/public-commit-review", dependencies=auth)
        async def public_commit_review(body: PublicCommitReviewRequest):
            from .harness_diagnostics import run_host_harness_one_shot
            from .public_commit_review import (
                PublicReviewUnavailable,
                review_public_commit,
            )

            async def runner(profile, model, prompt, timeout_seconds):
                return await run_host_harness_one_shot(
                    self, profile, model, prompt, timeout_seconds
                )

            try:
                return await review_public_commit(
                    self.store, body.prompt, runner, attempt=body.attempt
                )
            except PublicReviewUnavailable as error:
                raise HTTPException(
                    422, {"code": error.code, "detail": error.detail}
                ) from None

        @app.post("/api/v1/harnesses/{profile_id}/test-turn", dependencies=auth)
        async def harness_test_turn(profile_id: str):
            from .harness_diagnostics import run_host_harness_test_turn
            from .harnesses import HarnessConfigurationError

            try:
                return await run_host_harness_test_turn(self, profile_id)
            except HarnessConfigurationError as error:
                raise HTTPException(422, str(error)) from None
            except TimeoutError:
                raise HTTPException(
                    503,
                    "The bounded harness diagnostic timed out; read its saved status before retrying",
                ) from None

    async def harness_health(self, profile_id: str):
        from .harnesses import HarnessRuntimeService

        profile = await self.store.get(HarnessProfile, profile_id)
        adapter = (
            self.harness_factory(profile.kind)
            if self.harness_factory
            else HarnessRuntimeService._default_adapter(profile.kind)
        )
        result = await adapter.probe(profile, self.credentials)
        return await HarnessRuntimeService.record_probe(self.store, profile.id, result)

    async def provider_health(self, provider_id):
        profile = await self.store.get(ProviderProfile, provider_id)
        health = await _provider_health(profile, self.provider_factory)
        stored = await persist_provider_model_catalog(self.store, profile, health)
        return health.model_copy(update={"provider_revision": stored.revision})

    def mount(self, app, authentication, proxy):
        async def observe(intent, actor):
            if self.read_slots.locked():
                raise HTTPException(429, "Host Settings reads are busy; retry shortly")
            try:
                async with self.read_slots, asyncio.timeout(30):
                    status, headers, body = await self.effect._response(intent, actor)
            except TimeoutError:
                raise HTTPException(
                    503, "Host Settings read timed out; retry shortly"
                ) from None
            response = Response(body, status_code=status)
            response.raw_headers = [
                (name.lower().encode("latin-1"), value.encode("latin-1"))
                for name, value in headers
                if name.lower()
                not in {
                    "content-length",
                    "transfer-encoding",
                    "connection",
                    "cache-control",
                }
            ] + [(b"cache-control", b"private, no-store")]
            return response

        def intent_for(request, body=b""):
            try:
                if request.method == "GET":
                    return _ReadIntent.capture(
                        request.scope["path"],
                        request.scope.get("query_string", b""),
                        request.headers.raw,
                    )
                return HttpIntent.capture(
                    request.method,
                    request.scope["path"],
                    request.scope.get("query_string", b""),
                    request.headers.raw,
                    body,
                )
            except (ValueError, UnicodeError):
                raise HTTPException(422, "Host Settings request is invalid") from None

        async def principal(request):
            await authentication.require_auth(
                request, await authentication.bearer(request)
            )
            device = getattr(request.state, "auth_device_id", None)
            return "device:" + device if device else "operator"

        async def request(request: Request):
            actor = await principal(request)
            artifact = (
                LIBRARY_ARTIFACT_CONTENT.fullmatch(request.url.path)
                if request.method == "GET"
                else None
            )
            if artifact is not None:
                if not await self.library.owns_artifact(artifact[1]):
                    return _Forward(proxy)
                if self.read_slots.locked():
                    raise HTTPException(
                        429, "Host Settings reads are busy; retry shortly"
                    )

                async def stream(scope, receive, send):
                    async with self.read_slots:
                        token = self.actor.set(actor)
                        try:
                            try:
                                async with asyncio.timeout(30):
                                    response = await self.library.artifact_content(
                                        artifact[1]
                                    )
                            except TimeoutError:
                                raise HTTPException(
                                    503, "Library verification timed out; retry shortly"
                                ) from None
                            await response(scope, receive, send)
                        finally:
                            self.actor.reset(token)

                return _Forward(stream)
            if (
                request.url.path == "/api/v1/setup/status"
                and "project_id" in request.query_params
            ):
                return _Forward(proxy)
            if not is_host_settings_route(request.method, request.url.path):
                return _Forward(proxy)
            memory_apply = _MEMORY_APPLY.fullmatch(request.url.path)
            if memory_apply is not None:
                job = await self.host.shared_services.memory_control.api.job_details(
                    memory_apply[1]
                )
                if job.project_id is not None:
                    return _Forward(proxy)
            if request.method == "GET":
                return await observe(intent_for(request), actor)
            if request.url.path == DIAGNOSTICS_EXPORT_PATH:
                # The bundle is a file that may exceed a saved reply's bound.
                async def export(scope, receive, send):
                    token = self.actor.set(actor)
                    try:
                        await self.app(dict(scope), receive, send)
                    finally:
                        self.actor.reset(token)

                return _Forward(export)
            direct = is_direct_host_post(request.url.path)
            key = request.headers.get("Idempotency-Key", "")
            if not direct and re.fullmatch(r"[!-~]{1,200}", key) is None:
                raise HTTPException(
                    428,
                    "A client-generated Idempotency-Key is required for this mutation",
                )
            library_ingest = (
                request.method == "POST" and request.url.path == LIBRARY_INGEST_PATH
            )

            async def capture(maximum):
                body = bytearray()
                async for chunk in request.stream():
                    if len(body) + len(chunk) > maximum:
                        raise HTTPException(
                            413,
                            "Library request exceeds its bounded upload envelope"
                            if library_ingest
                            else f"Host Settings request exceeds {maximum // 1024} KiB",
                        )
                    body.extend(chunk)
                return intent_for(request, bytes(body))

            if library_ingest:
                # Reserve before consuming a large body, through encrypted
                # durable acceptance. Concurrent uploads do not collect buffers.
                if self.library_ingest_slots.locked():
                    raise HTTPException(
                        429, "A Library upload is being accepted; retry shortly"
                    )
                async with self.library_ingest_slots:
                    intent = await capture(MAX_LIBRARY_INGEST_REQUEST_BYTES)
                    receipt = await self.effect.execute(
                        intent, actor_id=actor, idempotency_key=key
                    )
            else:
                intent = await capture(host_body_limit(request.url.path))
                if direct:
                    return await observe(intent, actor)
                receipt = await self.effect.execute(
                    intent, actor_id=actor, idempotency_key=key
                )
            return await self.effect.response(
                actor, receipt.command_id, receipt=receipt
            )

        for path, methods in (
            ("/api/v1/desktop-browser-mode", ["GET"]),
            ("/api/v1/ssh-environments", ["GET"]),
            ("/api/v1/ssh-environments/{alias}", ["PUT", "DELETE"]),
            ("/api/v1/ssh-environments/{alias}/probe", ["POST"]),
            ("/api/v1/ssh-environments/{alias}/memory-runner", ["POST"]),
            ("/api/v1/providers/{path:path}", ["GET", "POST"]),
            ("/api/v1/provider-health/refresh", ["POST"]),
            ("/api/v1/runner-profiles/{profile_id}/probe", ["POST"]),
            ("/api/v1/harnesses/{profile_id}/health", ["POST"]),
            ("/api/v1/harnesses/{profile_id}/test-turn", ["POST"]),
            ("/api/v1/harnesses/public-commit-review", ["POST"]),
            ("/api/v1/memory-budgets/jobs/{job_id}/apply", ["POST"]),
            ("/api/v1/credentials", ["POST"]),
            ("/api/v1/credentials/{path:path}", ["GET", "DELETE"]),
            (SAVED_CREDENTIALS_PATH, ["GET", "POST"]),
            (SAVED_CREDENTIALS_PATH + "/{name}", ["PATCH", "DELETE"]),
            (LIBRARY_INGEST_PATH, ["POST"]),
            ("/api/v1/library/items/{item_id}/reindex", ["POST"]),
            ("/api/v1/library/items/{item_id}", ["DELETE"]),
            ("/api/v1/knowledge/index-status", ["GET"]),
            ("/api/v1/artifacts/{artifact_id}/content", ["GET"]),
            ("/api/v1/diagnostics/incidents/{error_id}", ["GET"]),
            (
                "/api/v1/diagnostics/incidents/{error_id}/actions/{action_id}",
                ["POST"],
            ),
            ("/api/v1/diagnostics/incidents/{error_id}/sensitive-detail", ["POST"]),
        ):
            app.add_api_route(path, request, methods=methods)
        for method, path in sorted(HOST_OBSERVATION_ROUTES | HOST_OPERATOR_ROUTES):
            app.add_api_route(path, request, methods=[method])

        async def owned(command_id, actor):
            from .database import RuntimeCommandRow

            async with self.store.database.session() as session:
                row = await session.get(RuntimeCommandRow, command_id)
                if row is None or row.actor_id != actor:
                    raise HTTPException(404, "Accepted request is unavailable")
                return row.name == HOST_EFFECT

        @app.get("/api/v1/runtime/requests/lookup")
        async def lookup(
            request: Request,
            idempotency_key: str = Query(
                min_length=1, max_length=200, pattern=r"^[!-~]+$"
            ),
        ):
            actor = await principal(request)
            try:
                identity = await self.effect.delivery.lookup(actor, idempotency_key)
            except NotFoundError:
                raise HTTPException(404, "Accepted request is unavailable") from None
            if not await owned(identity, actor):
                return _Forward(proxy)
            page = await self.effect.delivery.page(actor, identity, limit=1)
            return {
                "command_id": identity,
                "project_id": page.project_id,
                "state": page.state,
            }

        @app.get("/api/v1/runtime/requests/{command_id}")
        async def status(command_id: str, request: Request):
            actor = await principal(request)
            if not await owned(command_id, actor):
                return _Forward(proxy)
            page = await self.effect.delivery.page(actor, command_id, limit=1)
            return {
                "command_id": command_id,
                "project_id": page.project_id,
                "state": page.state,
            }

        @app.get("/api/v1/runtime/requests/{command_id}/response")
        async def response(
            command_id: str, request: Request, after: int = Query(default=0, ge=0)
        ):
            actor = await principal(request)
            if not await owned(command_id, actor):
                return _Forward(proxy)
            return await self.effect.response(actor, command_id, after=after)
