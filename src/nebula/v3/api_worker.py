"""Public API role: authenticate, accept durable commands and deliver results.

No execution factory, producer, scheduler or recovery controller is constructed
here. Private viewer channels and SQL delivery outlive replaceable API workers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from functools import partial
import json
from pathlib import Path
import re

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.encoders import jsonable_encoder
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
from sqlalchemy import select
from starlette.responses import JSONResponse, StreamingResponse

from .authentication import CoreAuthentication
from .butler_home import (
    butler_home_enabled,
    ensure_butler_home,
    is_home_reservation,
    target_release_hosts_butler_home,
)
from .database import RuntimeCommandRow
from .authentication_api import AuthenticationApi
from .deployment_protocol import GLOBAL_EXECUTION_PROJECT
from .deployments import DeploymentCoordinator
from .device_session_guard import DeviceSessionGuard
from .domain import ChatTurn
from .process_results import (
    INVALID_RESULTS_KEY,
    MAX_PROCESS_RESULTS_BODY_BYTES,
    PROCESS_RESULTS_ACK_WAIT_SECONDS,
    PROCESS_RESULTS_SLOTS,
    PROCESS_RESULTS_TOO_LARGE,
    ProcessResultsRequest,
    authenticate_process_results,
    canonical_process_results,
    process_results_actor,
    process_results_key,
    process_results_path,
    results_key_digest,
)
from .project_execution_status import project_execution_waiting
from .runtime_chat_stream import RuntimeChatJournal
from .runtime_coordination import CoordinationConflict, ProjectRetiring, REPORT_LANE
from .runtime_delivery import (
    HttpIntent,
    MAX_REQUEST_BYTES,
    REQUEST_COMPLETE,
    REQUEST_NEEDS_RECONCILIATION,
    REQUEST_PENDING,
    REQUEST_STATE_HEADER,
    SSE_KEEPALIVE,
    SSE_KEEPALIVE_SECONDS,
    RuntimeDelivery,
    http_intent_body_limit,
    replayed_headers,
)
from .runtime_http import HttpUpstream, RuntimeHttpProxy, mount_read_outage
from .runtime_ipc import (
    ProjectRuntimeUnavailable,
    RuntimeIpcError,
    UnownedProjectRequest,
    project_runtime_unavailable_body,
    project_runtime_unavailable_headers,
)
from .runtime_routes import command_lane
from .runtime_identity import mount_runtime_identity
from .runtime_static import RuntimeStatic
from .runtime_view_leases import (
    VIEW_LEASE_TTL_SECONDS,
    ProjectViewLeases,
    ViewLeaseRefused,
)
from .storage import NebulaStore, NotFoundError
from .storage_report_admission import (
    StorageReportBacklog,
    StorageReportUnsupported,
    refuse_backlog,
    storage_report_backlog as pending_storage_reports,
)
from .storage_sender import (
    MAX_EVENT_BYTES,
    STORAGE_ACK_WAIT_SECONDS,
    STORAGE_EVENTS_PATH,
    STORAGE_INVENTORY_PATH,
    STORAGE_SENDER_SLOTS,
    STORAGE_TEST_PATH,
    authenticate_storage_source,
    canonical_storage_report,
    sender_transport_allowed,
    storage_report_key,
    storage_source_actor,
)

# How many failed or interrupted runs of one report a sender request skips
# before it asks the sender to retry later.
STORAGE_REPORT_RUNS = 8


class _Forward(Response):
    def __init__(self, proxy):
        super().__init__()
        self.proxy = proxy

    async def __call__(self, scope, receive, send):
        await self.proxy(scope, receive, send)


class _ViewerResponse(StreamingResponse):
    def __init__(self, *args, slots, **kwargs):
        super().__init__(*args, **kwargs)
        self.slots = slots

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.slots.release()


_ApiStatic = RuntimeStatic

# A retiring project worker refuses new commands until it has released the
# project, normally within a second and bounded by its 30 s quiesce call. Waiting
# here admits a fresh worker for the request instead of returning a 409.
RETIREMENT_WAIT_SECONDS = 35.0


async def _accept_after_retirement(accept: Callable[[], Awaitable], *, wait: float):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    delay = 0.1
    while True:
        try:
            return await accept()
        except ProjectRetiring:
            # diagnostic-expected: retirement is a short, expected hold; the same idempotent request is resubmitted until the bound, then the 409 is returned.
            if loop.time() + delay > deadline:
                raise
        await asyncio.sleep(delay)
        delay = min(delay * 2, 1.0)


def create_api_worker(
    store: NebulaStore,
    delivery: RuntimeDelivery,
    *,
    operator_token: str,
    project_for: Callable[[HttpIntent], Awaitable[str]],
    upstream_for: Callable[[dict], Awaitable[HttpUpstream]],
    chat_acceptance_for: Callable[[str], Awaitable[bool]] | None = None,
    chat_resume_for: Callable[[str], Awaitable[bool]] | None = None,
    storage_report_release_default: bool | None = None,
    static_dir: Path | None = None,
    maximum_waiting_views: int = 32,
    maximum_control_views: int = 8,
    command_start_timeout: float = 15,
    poll_interval: float = 0.25,
    retirement_wait: float = RETIREMENT_WAIT_SECONDS,
    allow_insecure_device_pairing: bool = False,
    global_api=None,
    work_batches=None,
    dispose_database: bool = True,
) -> FastAPI:
    if (
        not operator_token
        or not 1 <= maximum_waiting_views <= 128
        or not 1 <= maximum_control_views <= 32
    ):
        raise ValueError(
            "API workers require authentication and bounded viewer capacity"
        )
    if (
        not 0.01 <= poll_interval <= 2
        or not 0.01 <= command_start_timeout <= 60
        or not 0 <= retirement_wait <= 60
    ):
        raise ValueError("API delivery polling is outside its configured bounds")
    if store.database._bootstrap:
        raise ValueError(
            "API workers validate supervisor-owned migrations; they never migrate"
        )
    auth = CoreAuthentication(store, operator_token)
    coordinator = DeploymentCoordinator(store.database)
    proxy = RuntimeHttpProxy(upstream_for, project_reads=True)
    work_slots = asyncio.Semaphore(maximum_waiting_views)
    control_slots = asyncio.Semaphore(maximum_control_views)
    journal = RuntimeChatJournal(delivery.coordination, store)
    if global_api is None:
        from .runtime_global_api import RuntimeGlobalApi

        global_api = RuntimeGlobalApi(store.database)
    from .runtime_global_delivery import GlobalSqlDelivery

    global_delivery = GlobalSqlDelivery(delivery, global_api)

    @asynccontextmanager
    async def lifespan(_app):
        await store.database.initialize()
        try:
            yield
        finally:
            await proxy.close()
            await global_api.close()
            await store.event_history.close()
            if dispose_database:
                await store.database.dispose()

    app = FastAPI(
        title="Nebula public API worker",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(DeviceSessionGuard, authentication=auth)
    app.state.runtime_delivery = delivery
    app.state.viewer_proxy = proxy
    app.state.store = store
    app.state.work_batches = work_batches
    app.state.authentication_api = AuthenticationApi(
        app, store, auth, allow_insecure_pairing=allow_insecure_device_pairing
    )
    mount_runtime_identity(app, store, auth)

    mount_read_outage(app)

    @app.exception_handler(CoordinationConflict)
    async def conflict(_request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(NotFoundError)
    async def unavailable(_request, _error):
        return JSONResponse(
            {"detail": "Accepted request is unavailable"}, status_code=404
        )

    @app.exception_handler(UnownedProjectRequest)
    async def unowned(_request, _error):
        # An unknown or deleted ID: definitive, so clients stop retrying.
        return JSONResponse(
            {"detail": "Not found. It may have been deleted.", "code": "not_found"},
            status_code=404,
        )

    @app.exception_handler(RuntimeIpcError)
    async def private_channel_unavailable(_request, error):
        if isinstance(error, ProjectRuntimeUnavailable):
            # Reads never admit a worker. An idle project's worker has retired,
            # or a readmitted one is still starting: the read can be repeated.
            return JSONResponse(
                project_runtime_unavailable_body(
                    str(error)
                    if error.reason == "held"
                    else "The project runtime is not ready. Saved work is unchanged; read again shortly."
                    if error.reason != "idle"
                    else "The project is idle. Saved work is unchanged; it loads when work resumes in the project.",
                    error.reason,
                ),
                status_code=503,
                headers=project_runtime_unavailable_headers(),
            )
        return JSONResponse(
            {
                "detail": "Runtime delivery is unavailable. The saved request has not been retried."
            },
            status_code=503,
        )

    async def principal(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(auth.bearer),
    ) -> str:
        await auth.require_auth(request, credentials)
        device = getattr(request.state, "auth_device_id", None)
        return "device:" + device if device else "operator"

    def receipt_response(receipt):
        return JSONResponse(
            {
                "state": "accepted",
                "receipt": asdict(receipt),
                "detail": "Saved; waiting for its execution owner",
            },
            status_code=202,
            headers={
                "X-Nebula-Command-Id": receipt.command_id,
                "Retry-After": "1",
                REQUEST_STATE_HEADER: REQUEST_PENDING,
            },
        )

    async def response_view(
        actor,
        command_id,
        *,
        after=0,
        slots=work_slots,
        receipt=None,
        pending=None,
        unsettled=None,
        start_timeout=None,
    ):
        pending = pending or receipt_response
        if slots.locked():
            if receipt is None:
                raise HTTPException(
                    429, "Viewer capacity is busy; reconnect using the saved request ID"
                )
            return pending(receipt)
        await slots.acquire()
        handed_off = False
        try:
            deadline = asyncio.get_running_loop().time() + (
                command_start_timeout if start_timeout is None else start_timeout
            )
            while True:
                page = await delivery.page(actor, command_id, limit=1)
                binding = await delivery.chat_binding(actor, command_id)
                if (
                    binding is not None
                    and binding.ready
                    and await journal.has_history(binding.turn_id)
                ):
                    cursor = max(after, binding.stream_after or 0)
                    await journal.validate_cursor(
                        binding.turn_id, after_sequence=cursor
                    )
                    response = _ViewerResponse(
                        journal.sse(binding.turn_id, after_sequence=cursor),
                        slots=slots,
                        media_type="text/event-stream",
                        headers={
                            "Cache-Control": "no-store",
                            "X-Accel-Buffering": "no",
                            "X-Nebula-Command-Id": command_id,
                            REQUEST_STATE_HEADER: REQUEST_COMPLETE,
                        },
                    )
                    handed_off = True
                    return response
                if page.frames:
                    head = page.frames[0]
                    if head.kind != "head":
                        raise RuntimeIpcError("saved HTTP response has no header")
                    metadata = json.loads(head.content)
                    break
                if page.state in {"uncertain", "failed"}:
                    if unsettled is not None:
                        return unsettled(command_id)
                    unstarted = (
                        await unstarted_failure(command_id)
                        if page.state == "failed"
                        else None
                    )
                    if unstarted is not None:
                        # Settled before any worker ran it (it waited out the
                        # memory bound): a final answer, nothing to reconcile.
                        status, detail = unstarted
                        return JSONResponse(
                            {
                                "detail": detail,
                                "command_id": command_id,
                                "state": page.state,
                                "not_started": True,
                            },
                            status_code=status,
                            headers={
                                "X-Nebula-Command-Id": command_id,
                                REQUEST_STATE_HEADER: REQUEST_COMPLETE,
                            },
                        )
                    return JSONResponse(
                        {
                            # What its command result proved: saved changes,
                            # nothing saved, or an unknown outcome to check.
                            **(await delivery.unanswered(actor, command_id)),
                            "command_id": command_id,
                            "state": page.state,
                        },
                        status_code=409,
                        headers={
                            "X-Nebula-Command-Id": command_id,
                            REQUEST_STATE_HEADER: REQUEST_NEEDS_RECONCILIATION,
                        },
                    )
                if asyncio.get_running_loop().time() >= deadline:
                    if receipt is not None:
                        return pending(receipt)
                    return JSONResponse(
                        {"state": page.state, "command_id": command_id},
                        status_code=202,
                        headers={
                            "Retry-After": "1",
                            REQUEST_STATE_HEADER: REQUEST_PENDING,
                        },
                    )
                await asyncio.sleep(poll_interval)
            content_type = next(
                (
                    value
                    for name, value in metadata["headers"]
                    if name.lower() == "content-type"
                ),
                "",
            )

            async def body():
                cursor = max(1, after)
                clock = asyncio.get_running_loop().time
                written, between = clock(), True
                while True:
                    current = await delivery.page(
                        actor, command_id, after=cursor, limit=4
                    )
                    for frame in current.frames:
                        cursor = frame.sequence
                        if frame.kind == "body":
                            yield frame.content
                            written = clock()
                            # A long event is saved as several frames.
                            between = frame.content.endswith(b"\n\n")
                        elif frame.kind == "end":
                            return
                    if not current.frames and current.state in {
                        "succeeded",
                        "failed",
                        "uncertain",
                    }:
                        if current.state == "uncertain" and content_type.startswith(
                            "text/event-stream"
                        ):
                            yield b'event: error\ndata: {"type":"error","detail":"The saved request needs reconciliation","retryable":false}\n\n'
                        return
                    if (
                        content_type.startswith("text/event-stream")
                        and between
                        and clock() - written >= SSE_KEEPALIVE_SECONDS
                    ):
                        yield SSE_KEEPALIVE
                        written = clock()
                    await asyncio.sleep(poll_interval)

            response = _ViewerResponse(
                body(), status_code=metadata["status"], slots=slots
            )
            # A chat command's answer is its turn stream. Its saved 202
            # acceptance only says the turn exists, so the client follows on.
            response.raw_headers = replayed_headers(
                metadata["headers"],
                command_id,
                state=REQUEST_PENDING
                if binding is not None and metadata["status"] == 202
                else REQUEST_COMPLETE,
            )
            handed_off = True
            return response
        finally:
            if not handed_off:
                slots.release()

    @app.get("/api/v1/deployment/status")
    async def deployment_status(_actor=Depends(principal)):
        return await coordinator.status()

    async def status_payload(command_id: str, _actor: str):
        page = await delivery.page(_actor, command_id, limit=1)
        binding = await delivery.chat_binding(_actor, command_id)
        waiting = None
        if (
            page.state in {"queued", "running"}
            and page.project_id != GLOBAL_EXECUTION_PROJECT
        ):
            # "queued" or "running" alone cannot tell a moment's wait from a
            # project whose worker is gone; say why nothing is progressing.
            async with delivery.coordination.database.session() as session:
                waiting = await project_execution_waiting(session, page.project_id)
        return {
            "command_id": command_id,
            "project_id": page.project_id,
            "state": page.state,
            **({"execution": waiting.model_dump()} if waiting is not None else {}),
            **(
                {
                    "turn_id": binding.turn_id,
                    "session_id": binding.session_id,
                    "stream_after": binding.stream_after,
                    "stream_ready": binding.ready,
                }
                if binding is not None
                else {}
            ),
        }

    @app.get("/api/v1/runtime/requests/lookup")
    async def lookup_request(
        idempotency_key: str = Query(min_length=1, max_length=200, pattern=r"^[!-~]+$"),
        _actor=Depends(principal),
    ):
        return await status_payload(
            await delivery.lookup(_actor, idempotency_key), _actor
        )

    @app.get("/api/v1/runtime/requests/{command_id}")
    async def request_status(command_id: str, _actor=Depends(principal)):
        return await status_payload(command_id, _actor)

    @app.get("/api/v1/runtime/requests/{command_id}/response")
    async def request_response(
        command_id: str, after: int = 0, _actor=Depends(principal)
    ):
        if after < 0:
            raise HTTPException(422, "Response cursor must be nonnegative")
        return await response_view(_actor, command_id, after=after)

    @app.get("/api/v1/chat/turns/{turn_id}/events")
    async def chat_events(
        turn_id: str,
        after: int = Query(default=0, ge=0),
        epoch: str | None = Query(default=None, min_length=1, max_length=64),
        _actor=Depends(principal),
    ):
        turn = await store.get(ChatTurn, turn_id)
        if turn.harness_turn_id or not await journal.has_history(turn_id):
            return _Forward(proxy)
        await journal.validate_cursor(turn_id, after_sequence=after, epoch=epoch)
        if work_slots.locked():
            raise HTTPException(
                429, "Viewer capacity is busy; reconnect with the same cursor"
            )
        await work_slots.acquire()
        return _ViewerResponse(
            journal.sse(turn_id, after_sequence=after, epoch=epoch),
            slots=work_slots,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    view_leases = ProjectViewLeases(store.database, delivery.coordination)

    def view_lease_refused(error: ViewLeaseRefused) -> JSONResponse:
        return JSONResponse({"detail": error.detail}, status_code=error.status)

    # An open project view holds a lease that the host counts as worker
    # demand. These are the only lease writes, on this SQL-global path. A PUT
    # keyed by the client's lease ID is idempotent (a replay renews, or after
    # expiry recreates, the same lease), so it needs no Idempotency-Key.
    @app.put("/api/v1/engagements/{project_id}/view-leases/{lease_id}")
    async def hold_view_lease(
        project_id: str, lease_id: str, request: Request, actor=Depends(principal)
    ):
        body = await request.body()
        try:
            values = json.loads(body) if body else {}
        except (ValueError, UnicodeError, RecursionError):
            # diagnostic-expected: a malformed lease body is a client validation error.
            raise HTTPException(422, "The view lease body must be JSON") from None
        if not isinstance(values, dict) or set(values) - {"ttl_seconds"}:
            raise HTTPException(422, "A view lease accepts only ttl_seconds")
        try:
            return await view_leases.hold(
                actor,
                project_id,
                lease_id,
                values.get("ttl_seconds", VIEW_LEASE_TTL_SECONDS),
            )
        except ViewLeaseRefused as error:
            # diagnostic-expected: refusals are explained to the client.
            return view_lease_refused(error)

    @app.delete(
        "/api/v1/engagements/{project_id}/view-leases/{lease_id}", status_code=204
    )
    async def release_view_lease(
        project_id: str, lease_id: str, actor=Depends(principal)
    ):
        await view_leases.release(actor, project_id, lease_id)
        return Response(status_code=204)

    def storage_report_saved(receipt):
        # The sender contract acknowledges a durably saved report; whether it
        # is a duplicate or current is known once the project's worker runs it.
        return JSONResponse(
            {
                "accepted": True,
                "queued": True,
                "duplicate": None,
                "current": None,
                "command_id": receipt.command_id,
                "detail": "Saved; Core records it when the project's worker runs",
            },
            status_code=202,
            headers={"X-Nebula-Command-Id": receipt.command_id},
        )

    def storage_report_retry(command_id=None, *, retry_after=5):
        # 409 tells a sender its event ID changed content, which it must not
        # retry. Anything temporary on Core's side is a retryable 503.
        return JSONResponse(
            {
                "detail": "Core could not record the storage report yet; retry the same report",
                **({"command_id": command_id} if command_id else {}),
            },
            status_code=503,
            headers={"Retry-After": str(retry_after)},
        )

    def storage_report_backlog(error: StorageReportBacklog):
        # The source (or its project) already has its bound of reports waiting
        # to run. Nothing was saved; the sender retries the same report later.
        return JSONResponse(
            {"detail": str(error) + "; retry the same report later"},
            status_code=429,
            headers={"Retry-After": str(error.retry_after)},
        )

    async def storage_backlog_refusal(actor, key, project_id, source_id):
        """Refuse a new report over its backlog bound before writing its payload.

        A resend of a report that is already saved is never refused here. The
        bound is enforced again where the report is saved.
        """
        async with store.database.session() as session:
            saved = await session.scalar(
                select(RuntimeCommandRow.id).where(
                    RuntimeCommandRow.actor_id == actor,
                    RuntimeCommandRow.idempotency_key == key,
                )
            )
            if saved is not None:
                return None
            counts = await pending_storage_reports(session, project_id, source_id)
        try:
            refuse_backlog(*counts)
        except StorageReportBacklog as error:
            # diagnostic-expected: a full backlog is the sender's retryable 429.
            return storage_report_backlog(error)
        return None

    async def unstarted_failure(command_id: str) -> tuple[int, str] | None:
        """The status and reason of a request Core failed before it started."""
        async with store.database.session() as session:
            row = await session.get(RuntimeCommandRow, command_id)
        result = (row.result if row is not None else None) or {}
        status, detail = result.get("http_status"), result.get("detail")
        if (
            result.get("not_started") is not True
            or type(status) is not int
            or not 400 <= status <= 599
            or not isinstance(detail, str)
        ):
            return None
        return status, detail[:1000]

    # Sender reports wait in their own small pool: a source token never takes
    # the operator's viewer capacity, and a full pool acknowledges at once.
    sender_slots = asyncio.Semaphore(min(STORAGE_SENDER_SLOTS, maximum_waiting_views))
    storage_wait = min(command_start_timeout, STORAGE_ACK_WAIT_SECONDS)

    async def storage_report_needs_new_run(command_id: str) -> bool:
        """A failed or interrupted run of this report must not be replayed.

        Recording a report is idempotent by event ID, so a sender's retry after
        a Core-side failure (5xx), an interruption, or a source check that has
        since passed again (401/403) runs the report again.
        """
        async with store.database.session() as session:
            row = await session.get(RuntimeCommandRow, command_id)
        if row is None:
            return False
        status = (row.result or {}).get("http_status")
        return row.state == "uncertain" or (
            row.state == "failed"
            and (status is None or status in {401, 403} or status >= 500)
        )

    @app.post(STORAGE_TEST_PATH)
    @app.post(STORAGE_EVENTS_PATH)
    @app.post(STORAGE_INVENTORY_PATH)
    async def storage_sender(request: Request):
        """A storage sender authenticates with its source token, not the operator's.

        The token never enters the durable command: this worker checks it and
        the sender's transport, validates the report, then saves it for the
        source's project under a principal that names the source and the token
        digest it used.
        """
        # The matched route's own path, never the request URL: an encoded or
        # dot-segment spelling of a sender path is the same endpoint, and the
        # durable command always names the canonical route.
        path = request.scope["route"].path
        client = request.client.host if request.client else ""
        if not sender_transport_allowed(request.url.scheme, client):
            raise HTTPException(403, "remote storage senders require HTTPS")
        source = await authenticate_storage_source(
            store,
            request.headers.get("authorization"),
            allow_disabled=path == STORAGE_TEST_PATH,
        )
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_EVENT_BYTES:
                raise HTTPException(413, "storage request exceeds 64 KiB")
        try:
            # The report is saved in one canonical encoding, so a padded or
            # reordered copy of the same event is the same durable report.
            report = canonical_storage_report(path, bytes(body))
        except ValidationError as error:
            # The raw input can be bytes that are not UTF-8; never echo it.
            raise HTTPException(
                422,
                jsonable_encoder(error.errors(include_url=False, include_input=False)),
            ) from None
        if path == STORAGE_TEST_PATH:
            return {"valid": True, "source_id": source.id}
        intent = HttpIntent.capture(
            "POST",
            path,
            b"",
            [(b"content-type", b"application/json")],
            report,
        )
        actor = storage_source_actor(source)
        base_key = storage_report_key(source, path, report)
        key = base_key
        refused = await storage_backlog_refusal(
            actor, key, source.engagement_id, source.id
        )
        if refused is not None:
            return refused
        try:
            for _ in range(STORAGE_REPORT_RUNS):
                receipt = await delivery.accept(
                    intent,
                    project_id=source.engagement_id,
                    actor_id=actor,
                    idempotency_key=key,
                    lane=REPORT_LANE,
                    storage_release_default=storage_report_release_default,
                )
                if not await storage_report_needs_new_run(receipt.command_id):
                    break
                # Chain from the failed run so every retry of this report
                # finds the same next run.
                key = f"{base_key}-after-{receipt.command_id}"
            else:
                return storage_report_retry()
        except (
            StorageReportBacklog
        ) as error:  # diagnostic-expected: a full backlog is the sender's retryable 429
            return storage_report_backlog(error)
        except StorageReportUnsupported:  # diagnostic-expected: a release that cannot run reports is temporary; the sender retries
            return storage_report_retry(retry_after=30)
        except CoordinationConflict:  # diagnostic-expected: a closing or draining owner is temporary; the sender retries
            # 409 means a changed duplicate to senders, which they must not retry.
            return storage_report_retry()
        try:
            return await response_view(
                actor,
                receipt.command_id,
                receipt=receipt,
                slots=sender_slots,
                pending=storage_report_saved,
                unsettled=storage_report_retry,
                start_timeout=storage_wait,
            )
        except (
            NotFoundError,
            FileNotFoundError,
        ):  # diagnostic-expected: a finished report pruned while it was read; the resend runs again
            return storage_report_retry()

    # A command's results wait in their own small pool, like sender reports.
    results_slots = asyncio.Semaphore(min(PROCESS_RESULTS_SLOTS, maximum_waiting_views))
    results_wait = min(command_start_timeout, PROCESS_RESULTS_ACK_WAIT_SECONDS)

    def process_results_saved(receipt):
        return JSONResponse(
            {
                "accepted": True,
                "queued": True,
                "detail": "Saved; Core records the results when the project's worker runs",
            },
            status_code=202,
            headers={"X-Nebula-Command-Id": receipt.command_id},
        )

    def process_results_retry(_command_id=None):
        return JSONResponse(
            {
                "detail": "Core could not record the results yet; post the same results again"
            },
            status_code=503,
            headers={"Retry-After": "5"},
        )

    async def process_results_run(actor: str, base_key: str) -> str | None:
        """The idempotency key for these results, or None to refuse them.

        A saved run answers its own repeat. One that failed or was interrupted
        is run again under a key chained from it, so parallel repeats share the
        next run; recording results is idempotent. While one run waits, other
        results for the same command are refused: only one outcome can be kept.
        """
        async with store.database.session() as session:
            rows = (
                await session.execute(
                    select(
                        RuntimeCommandRow.id,
                        RuntimeCommandRow.idempotency_key,
                        RuntimeCommandRow.state,
                    )
                    .where(RuntimeCommandRow.actor_id == actor)
                    .order_by(RuntimeCommandRow.sequence.desc())
                )
            ).all()
        for command_id, key, state in rows:
            if key.startswith(base_key):
                if state in {"failed", "uncertain"}:
                    return f"{base_key}-after-{command_id}"
                return key
        if any(state in {"queued", "running"} for _, _, state in rows):
            return None
        return base_key

    @app.post("/api/v1/automation-processes/{process_id}/results")
    async def process_results(process_id: str, request: Request):
        """A background command posts its results with its own key.

        The key authenticates this one command only. This worker checks it
        before reading the body, then saves the results for the command's
        project under a principal that names the process and the key's digest;
        the key itself is never saved. Like the operator token, the key is
        accepted over the origin Core gave the command, HTTP or HTTPS.
        """
        credentials = await auth.bearer(request)
        api_key = request.headers.get("X-Nebula-Api-Key") or (
            credentials.credentials if credentials is not None else None
        )
        if not api_key:
            raise HTTPException(
                401,
                "results API key required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        digest = results_key_digest(api_key)
        execution = await authenticate_process_results(store, process_id, digest)
        if execution is None:
            raise HTTPException(401, INVALID_RESULTS_KEY)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_PROCESS_RESULTS_BODY_BYTES:
                raise HTTPException(413, PROCESS_RESULTS_TOO_LARGE)
            body.extend(chunk)
        try:
            results = canonical_process_results(
                ProcessResultsRequest.model_validate_json(bytes(body))
            )
        except ValidationError as error:
            # The posted output can hold private data; never echo it.
            raise HTTPException(
                422,
                jsonable_encoder(
                    error.errors(
                        include_url=False, include_input=False, include_context=False
                    )
                ),
            ) from None
        actor = process_results_actor(process_id, digest)
        key = await process_results_run(actor, process_results_key(results))
        if key is None:
            raise HTTPException(
                409, "other results for this process are already waiting to be recorded"
            )
        intent = HttpIntent.capture(
            "POST",
            process_results_path(process_id),
            b"",
            [(b"content-type", b"application/json")],
            results,
        )
        accept = partial(
            delivery.accept,
            intent,
            project_id=execution.engagement_id,
            actor_id=actor,
            idempotency_key=key,
        )
        try:
            receipt = await _accept_after_retirement(accept, wait=retirement_wait)
        except CoordinationConflict:
            # diagnostic-expected: a closing owner is temporary, and 409 would
            # tell the command that its results were refused for good.
            return process_results_retry()
        return await response_view(
            actor,
            receipt.command_id,
            receipt=receipt,
            slots=results_slots,
            pending=process_results_saved,
            unsettled=process_results_retry,
            start_timeout=results_wait,
        )

    @app.api_route(
        "/api/v1/{path:path}",
        methods=["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"],
    )
    async def public_request(request: Request):
        if request.url.path.startswith("/api/v1/auth/"):
            raise HTTPException(404, "Authentication route is unavailable")
        actor = await principal(request, await auth.bearer(request))
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            if global_api.supports(request.scope):
                request.scope.setdefault("state", {})["global_actor"] = actor
                return _Forward(global_api)
            return _Forward(proxy)
        key = request.headers.get("Idempotency-Key", "")
        if not re.fullmatch(r"[!-~]{1,200}", key):
            raise HTTPException(
                428, "A client-generated Idempotency-Key is required for this mutation"
            )
        body = bytearray()
        limit = http_intent_body_limit(request.method, request.scope["path"])
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                raise HTTPException(
                    413,
                    "The saved request exceeds the 8 MiB command bound"
                    if limit == MAX_REQUEST_BYTES
                    else f"The upload exceeds this route's {limit // 1024**2} MiB request bound",
                )
            body.extend(chunk)
        try:
            intent = HttpIntent.capture(
                request.method,
                request.scope["path"],
                request.scope.get("query_string", b""),
                request.headers.raw,
                bytes(body),
            )
        except (ValueError, UnicodeError):
            raise HTTPException(
                422, "The request cannot be represented as a bounded durable command"
            ) from None
        # The goal action route holds pause and start in one path; the saved
        # body decides, so a pause is a control and start/resume stay work.
        lane = command_lane(intent.path, method=intent.method, body=intent.body())
        if (intent.method, intent.path) in {
            ("POST", "/api/v1/work/import"),
            ("PATCH", "/api/v1/work/projects"),
        }:
            if work_batches is None:
                raise HTTPException(
                    503,
                    "Work batch coordination is unavailable. Update or reconnect Core; existing work continues.",
                )
            receipt = await work_batches.accept(
                intent, actor_id=actor, idempotency_key=key
            )
            return await response_view(
                actor, receipt.command_id, receipt=receipt, slots=work_slots
            )
        # Only explicitly mounted SQL-global routes enter this path. Their
        # parameters can contain project references without changing ownership
        # (for example a guide ID equal to a project ID).
        if global_api.supports(request.scope):
            receipt = await global_delivery.execute(
                intent, actor_id=actor, idempotency_key=key
            )
            # The write has committed. With every viewer busy, answer with its
            # receipt to follow, never a rejection a client could resubmit.
            return await response_view(
                actor, receipt.command_id, receipt=receipt, slots=control_slots
            )
        if is_home_reservation(intent.method, intent.path, intent.body()):
            # Routing refuses a project with no row, and only the host or API
            # creates projects: make Butler's home before it is routed.
            if not butler_home_enabled():
                raise HTTPException(
                    409, "Butler's own worker is not turned on in this Core."
                )
            if not await target_release_hosts_butler_home(store):
                raise HTTPException(
                    409,
                    "Butler's own worker needs a newer Core release; "
                    "use Butler inside the project for now.",
                )
            await ensure_butler_home(store)
        project_id = await project_for(intent)
        chat_acceptance = False
        chat_resume = False
        chat_start = delivery.is_chat_start_intent(intent)
        if intent.method == "POST" and re.fullmatch(
            r"/api/v1/chat/turns/[^/]{1,200}/resume", intent.path
        ):
            if chat_start and chat_resume_for is not None:
                chat_resume = await chat_resume_for(project_id)
        if intent.method == "POST" and intent.path == "/api/v1/chat/completions":
            try:
                chat_body = json.loads(intent.body())
                requested = (
                    isinstance(chat_body, dict)
                    and chat_body.get("stream") is True
                    and chat_body.get("backend", "provider") == "provider"
                )
            except (ValueError, UnicodeError, RecursionError):
                # diagnostic-expected: the stream hint is optional; malformed bodies still reach normal request validation.
                requested = False
            if requested and chat_acceptance_for is not None:
                chat_acceptance = await chat_acceptance_for(project_id)
        accept = partial(
            delivery.accept,
            intent,
            project_id=project_id,
            actor_id=actor,
            idempotency_key=key,
            lane=lane,
            chat_acceptance=chat_acceptance,
            chat_resume=chat_resume,
            chat_start=chat_start,
        )
        receipt = await _accept_after_retirement(accept, wait=retirement_wait)
        del body, intent, accept
        return await response_view(
            actor,
            receipt.command_id,
            receipt=receipt,
            slots=control_slots if lane == "control" else work_slots,
        )

    @app.websocket("/api/v1/{path:path}")
    async def public_websocket(websocket: WebSocket):
        # The execution adapter authenticates the bearer token or cookie when a
        # socket opens; DeviceSessionGuard closes it when the device's session
        # ends. This is a viewer channel only.
        await proxy(websocket.scope, websocket.receive, websocket.send)

    if static_dir is not None:
        app.mount("/", _ApiStatic(directory=static_dir, html=True), name="workspace")
    return app
