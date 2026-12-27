"""Durable HTTP acceptance and delivery independent of any public API process.

Only authenticated adapters call ``accept``. SQL contains keyed encrypted-content
references; credentials never enter an accepted intent. A claimed mutation is
never automatically retried, including after a partial HTTP response. A storage
report is the exception: its response commits only with its outcome and its
recording is idempotent, so an interrupted run is queued again.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from contextlib import nullcontext
from dataclasses import dataclass
import json
import re
from collections.abc import Sequence
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, model_validator
from sqlalchemy import delete, or_, select

from .async_utils import finish_cleanup
from .authentication import runtime_principal
from .database import (
    EntityRow,
    RuntimeChatBindingRow,
    RuntimeCommandRow,
    RuntimeDeliveryRow,
)
from .diagnostics import record_caught_exception
from .domain import NebulaModel, PairedDeviceSession, utc_now
from .execution_scope import (
    CommandWrites,
    execution_context,
    tracking_command_writes,
)
from .memory_actor import memory_actor
from .runtime_coordination import (
    FOLLOWS_TURN_HEADER,
    RUNTIME_RELEASE_LANE_STATE,
    ClaimedCommand,
    CommandReceipt,
    CoordinationConflict,
    LeaseLost,
    ProjectLease,
    RuntimeCoordination,
)
from .process_results import (
    authenticate_process_results,
    parse_process_results_actor,
    process_results_actor_allows,
)
from .runtime_ipc import RuntimeIpcError
from .runtime_routes import recovery_control, rerunnable_request
from .runtime_vault import RuntimeVault
from .runtime_chat_acceptance import (
    CHAT_ACCEPT_COMMAND,
    CHAT_RESUME_COMMAND,
    CHAT_COMMANDS,
    HTTP_INVOKE_COMMAND,
    ChatBinding,
)
from .storage import NebulaStore, NotFoundError
from .runtime_coordination import REPORT_LANE, STORAGE_REPORT_COMMAND
from .deployment_protocol import BUTLER_ACTION_COMMAND
from .storage_report_admission import (
    STORAGE_REPORT_MINIMUM_AGE_MS,
    STORAGE_REPORT_PRUNE_BATCH,
    STORAGE_REPORT_RETAINED,
    STORAGE_REPORT_RETENTION_MS,
    discard_unreferenced,
    storage_report_admission,
)
from .storage_sender import (
    STORAGE_REPORT_PATHS,
    parse_storage_source_actor,
    revalidate_storage_source,
)

MAX_REQUEST_BYTES = 8 * 1024**2
# Only global Library ingestion carries a base64-encoded 20 MiB document in
# JSON. Keep a bounded allowance for the filename, media type and JSON syntax.
MAX_LIBRARY_INGEST_REQUEST_BYTES = 4 * ((20 * 1024**2 + 2) // 3) + 128 * 1024
# The other routes that advertise 20 or 25 MiB files. Each allowance covers the
# route's own document limit in base64 plus its bounded text fields; the route
# still applies that limit when it runs.
_DOCUMENT_REQUEST_BYTES = MAX_LIBRARY_INGEST_REQUEST_BYTES
_EVIDENCE_REQUEST_BYTES = 4 * ((25 * 1024**2 + 2) // 3) + 256 * 1024
# A workspace upload is the file itself, not JSON.
_WORKSPACE_FILE_REQUEST_BYTES = 25 * 1024**2
_UPLOAD_LIMITS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    (
        "POST",
        re.compile(r"/api/v1/library/items/ingest"),
        MAX_LIBRARY_INGEST_REQUEST_BYTES,
    ),
    ("POST", re.compile(r"/api/v1/knowledge/ingest"), _DOCUMENT_REQUEST_BYTES),
    ("POST", re.compile(r"/api/v1/chat/images"), _DOCUMENT_REQUEST_BYTES),
    (
        "POST",
        re.compile(r"/api/v1/engagements/[^/]+/scope-imports"),
        _DOCUMENT_REQUEST_BYTES,
    ),
    ("POST", re.compile(r"/api/v1/evidence/upload"), _EVIDENCE_REQUEST_BYTES),
    (
        "PUT",
        re.compile(r"/api/v1/engagements/[^/]+/workspace/file"),
        _WORKSPACE_FILE_REQUEST_BYTES,
    ),
)
_MAX_INTENT_BODY_BYTES = max(limit for _, _, limit in _UPLOAD_LIMITS)
# The vault stores the whole intent, whose body is base64 again. Every process
# that saves or reads project requests opens the vault with this bound; SQL
# keeps only the payload's reference.
MAX_INTENT_PAYLOAD_BYTES = (_MAX_INTENT_BODY_BYTES + 2) // 3 * 4 + 128 * 1024
MAX_FRAME_BYTES = 256 * 1024
# A storage report's response is buffered until it commits with its outcome;
# Core answers a report with a small JSON object.
MAX_REPORT_RESPONSE = 256 * 1024
# Some routes answer 202 as their final response, so a client cannot tell a
# finished request from a receipt by status. Every answer on a receipt-following
# path says which it is: the request's own final response ("complete"), a
# receipt or status envelope to follow again ("pending"), or a saved request
# that needs reconciliation and is never retried.
REQUEST_STATE_HEADER = "X-Nebula-Request-State"
REQUEST_COMPLETE = "complete"
REQUEST_PENDING = "pending"
REQUEST_NEEDS_RECONCILIATION = "needs-reconciliation"
UNANSWERED_REQUEST_DETAIL = (
    "The saved request needs reconciliation. It has not been retried."
)


def _check_target(method: str | None, path: str | None) -> str:
    """What an operator checks to learn what an unanswered request did."""
    if not path:
        return "the item this request changes"
    if path == "/api/v1/chat/completions":
        return "the conversation for your message"
    if re.fullmatch(r"/api/v1/chat/sessions/[^/]+/goal(?:/.*)?", path):
        return "the conversation's goal"
    if re.fullmatch(r"/api/v1/chat-sessions/[^/]+", path):
        return (
            "whether the conversation still exists"
            if method == "DELETE"
            else "the conversation's title, archive state and settings"
        )
    if re.fullmatch(r"/api/v1/chat/(?:sessions|turns)/.+", path):
        return "the conversation"
    if path == "/api/v1/chat/control-assistant/session":
        return "Butler's conversation for this project"
    if re.fullmatch(r"/api/v1/engagements/[^/]+(?:/.*)?", path):
        return "the project's settings and data"
    return f"what {method or 'this request'} {path} changes"


def unanswered_request(
    state: str, result: Any, method: str | None, path: str | None
) -> dict[str, Any]:
    """Detail and code for a request that ended with no saved response."""
    result = result if isinstance(result, dict) else {}
    target = _check_target(method, path)
    if result.get("saved_turn") is True:
        return {
            "code": "runtime.request.saved_turn",
            "detail": "Your message was saved before the project worker "
            "stopped or failed, and it was not sent again. Reload the "
            "conversation to see its turn.",
        }
    if result.get("saved_changes") is True:
        return {
            "code": "runtime.request.saved_changes",
            "detail": "Your request was saved before the project worker "
            f"stopped or failed, and it was not run again. Reload {target} "
            "to see what it changed.",
        }
    if result.get("saved_changes") is False:
        return {
            "code": "runtime.request.not_saved",
            "detail": "The project worker stopped or failed before this "
            "request saved anything, and it could not run again. Nothing was "
            "saved; send it again.",
        }
    if (
        state == "uncertain"
        or result.get("interrupted_by_runtime_stop") is True
        or (result.get("failed_in_worker") is True)
    ):
        return {
            "code": "runtime.request.outcome_unknown",
            "detail": "The project worker stopped or failed while this "
            "request ran, so Core cannot tell whether it applied. It was not "
            f"retried. Check {target} before you send it again.",
        }
    return {
        "code": "runtime.request.not_answered",
        "detail": UNANSWERED_REQUEST_DETAIL,
    }


_REPLAY_EXCLUDED_HEADERS = {
    "content-length",
    "transfer-encoding",
    "connection",
    REQUEST_STATE_HEADER.lower(),
}
DEBUG_TICKET_HEADER = "x-nebula-debug-ticket"
_INTENT_HEADERS = {
    "content-type",
    "accept",
    "if-match",
    "if-none-match",
    "if-entry-identity",
    "x-nebula-sensitive-data-acknowledged",
    "x-content-sha256",
    "x-parent-identity",
    # The one-use proof that releases a debug session nothing attached to. It
    # rests only in the vault's encrypted intent, like the start response that
    # issued it, and is captured for that one route.
    DEBUG_TICKET_HEADER,
}


# Written to a quiet event stream so affected WebKit fetch readers release the
# data they buffered (https://bugs.webkit.org/show_bug.cgi?id=322545). It says
# nothing about the work: whoever serves the viewer writes it, and a worker's
# saved response never stores it.
SSE_KEEPALIVE = b": keepalive\n\n"
SSE_KEEPALIVE_SECONDS = 1.0


def _json(value) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def replayed_headers(
    saved, command_id: str, *, state: str = REQUEST_COMPLETE
) -> list[tuple[bytes, bytes]]:
    """Headers of a saved response replayed with its command and request state."""
    return [
        (name.lower().encode("latin-1"), value.encode("latin-1"))
        for name, value in saved
        if name.lower() not in _REPLAY_EXCLUDED_HEADERS
        and not name.lower().startswith("x-nebula-internal-")
    ] + [
        (b"x-nebula-command-id", command_id.encode()),
        (REQUEST_STATE_HEADER.lower().encode(), state.encode()),
    ]


def http_intent_body_limit(method: str, path: str) -> int:
    for upload_method, route, limit in _UPLOAD_LIMITS:
        if method == upload_method and route.fullmatch(path):
            return limit
    return MAX_REQUEST_BYTES


def _captured_header(name: str, method: str, path: str) -> bool:
    if name == DEBUG_TICKET_HEADER:
        return (
            method == "DELETE"
            and re.fullmatch(r"/api/v1/debug-sessions/[^/]+", path) is not None
        )
    return name in _INTENT_HEADERS


class HttpIntent(NebulaModel):
    method: Literal["POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(min_length=1, max_length=4096)
    query: str = Field(default="", max_length=8192)
    headers: list[tuple[str, str]] = Field(
        default_factory=list, max_length=len(_INTENT_HEADERS)
    )
    body_base64: str = Field(
        default="", max_length=(_MAX_INTENT_BODY_BYTES + 2) // 3 * 4
    )

    @model_validator(mode="after")
    def valid_intent(self):
        if (
            not self.path.startswith("/api/v1/")
            or "?" in self.path
            or "#" in self.path
            or "\x00" in self.path
            or "\r" in self.query
            or "\n" in self.query
        ):
            raise ValueError("durable commands require a bounded API path")
        maximum = http_intent_body_limit(self.method, self.path)
        if len(self.body_base64) > (maximum + 2) // 3 * 4:
            raise ValueError("durable HTTP request exceeds its bound")
        try:
            self.path.encode("ascii")
            self.query.encode("ascii")
            raw = base64.b64decode(self.body_base64, validate=True)
        except (UnicodeError, ValueError, binascii.Error):
            raise ValueError("invalid durable HTTP request encoding") from None
        if len(raw) > maximum:
            raise ValueError("durable HTTP request exceeds its bound")
        names = []
        for name, value in self.headers:
            if (
                not _captured_header(name, self.method, self.path)
                or len(value) > 4096
                or "\r" in value
                or "\n" in value
            ):
                raise ValueError("durable HTTP request contains an unsupported header")
            try:
                value.encode("latin-1")
            except UnicodeError:
                raise ValueError("invalid durable HTTP header encoding") from None
            names.append(name)
        if len(set(names)) != len(names):
            raise ValueError("durable HTTP headers must be unambiguous")
        return self

    @classmethod
    def capture(cls, method: str, path: str, query: bytes, headers, body: bytes):
        if len(body) > http_intent_body_limit(method, path):
            raise ValueError("durable HTTP request exceeds its bound")
        return cls.model_validate(
            {
                "method": method,
                "path": path,
                "query": query.decode("ascii"),
                "headers": sorted(
                    (key.decode("ascii").lower(), value.decode("latin-1"))
                    for key, value in headers
                    if _captured_header(key.decode("ascii").lower(), method, path)
                ),
                "body_base64": base64.b64encode(body).decode("ascii"),
            }
        )

    def body(self) -> bytes:
        return base64.b64decode(self.body_base64, validate=True)


@dataclass(frozen=True)
class DeliveryFrame:
    sequence: int
    kind: str
    content: bytes


@dataclass(frozen=True)
class DeliveryPage:
    command_id: str
    project_id: str
    state: str
    frames: tuple[DeliveryFrame, ...]


class RuntimeDelivery:
    def __init__(self, coordination: RuntimeCoordination, vault: RuntimeVault):
        self.coordination, self.vault = coordination, vault

    @staticmethod
    def _intent_purpose(actor: str) -> str:
        if (
            actor != "operator"
            and not (actor.startswith("device:") and len(actor) <= 200)
            and parse_storage_source_actor(actor) is None
            and parse_process_results_actor(actor) is None
        ):
            raise ValueError("durable commands require an authenticated Core principal")
        return "intent:" + actor

    @staticmethod
    def _frame_purpose(command_id: str, sequence: int) -> str:
        return f"delivery:{command_id}:{sequence}"

    @staticmethod
    def is_chat_start_intent(intent: HttpIntent) -> bool:
        """Recognize a chat submission, explicit resume or restore from its route."""
        if intent.method not in {"POST", "PATCH"}:
            return False

        try:
            body = json.loads(intent.body()) if intent.body() else {}
        except (ValueError, UnicodeError, RecursionError):
            # diagnostic-expected: malformed bodies cannot establish a chat-start intent.
            body = None

        if intent.method == "PATCH":
            # Unarchiving reopens an exact-project chat. Storage already guards
            # this transition against retirement like a new chat; admission
            # must also see it, or the restore waits for a worker that only an
            # open chat would admit.
            return (
                re.fullmatch(r"/api/v1/chat-sessions/[^/]{1,200}", intent.path)
                is not None
                and isinstance(body, dict)
                and body.get("archived") is False
            )
        if intent.path == "/api/v1/chat/completions":
            return (
                isinstance(body, dict)
                and isinstance(body.get("messages"), list)
                and bool(body["messages"])
                and body.get("backend", "provider") in {"provider", "harness"}
            )
        if intent.path == "/api/v1/chat/goal-conversations":
            # Goal conversations create a durable ChatSession before the first
            # turn, so this request itself is the start of an open chat.
            return (
                isinstance(body, dict)
                and isinstance(body.get("engagement_id"), str)
                and bool(body["engagement_id"])
                and isinstance(body.get("objective"), str)
                and bool(body["objective"])
            )
        if intent.path in {
            "/api/v1/chat/control-assistant/session",
            "/api/v1/chat/temporary-sessions",
        }:
            # These routes create (or reserve) an open project chat session.
            return (
                isinstance(body, dict)
                and isinstance(body.get("engagement_id"), str)
                and bool(body["engagement_id"])
            )
        if re.fullmatch(r"/api/v1/chat/sessions/[^/]{1,200}/fork", intent.path):
            # Forking an archived conversation starts a new exact-project chat.
            return True
        if re.fullmatch(r"/api/v1/runs/[^/]{1,200}/discuss", intent.path):
            # Attaching a completed run creates or returns its project chat.
            return True
        if re.fullmatch(
            r"/api/v1/executions/[^/]{1,200}/chat-attachments", intent.path
        ):
            # An operator explicitly asks to start an execution discussion chat.
            return True
        if re.fullmatch(r"/api/v1/chat/turns/[^/]{1,200}/resume", intent.path):
            return intent.body() in (b"", b"{}")
        return False

    async def accept(
        self,
        intent: HttpIntent,
        *,
        project_id: str,
        actor_id: str,
        idempotency_key: str,
        lane: Literal["work", "control", "report"] = "work",
        expected_revision: int | None = None,
        chat_acceptance: bool = False,
        chat_resume: bool = False,
        chat_start: bool = False,
        storage_release_default: bool | None = None,
    ) -> CommandReceipt:
        """Save one request as a durable command for its project's owner.

        A storage source's report runs on the report lane and is admitted only
        within its source's and project's backlog bounds and, when
        ``storage_release_default`` is given, only while every worker that may
        run it supports storage reports (see ``storage_report_admission``).
        """
        if chat_acceptance and chat_resume:
            raise ValueError("A request has one chat transport")
        if chat_start and not self.is_chat_start_intent(intent):
            raise ValueError(
                "Chat admission requires a valid chat start or resume intent"
            )
        if chat_resume and (
            intent.method != "POST"
            or not re.fullmatch(r"/api/v1/chat/turns/[^/]{1,200}/resume", intent.path)
            or intent.body() not in (b"", b"{}")
        ):
            raise ValueError("Chat resume requires an empty explicit resume intent")
        if chat_acceptance:
            try:
                body = json.loads(intent.body())
            except (ValueError, UnicodeError, RecursionError):
                raise ValueError(
                    "Chat acceptance requires a streaming chat intent"
                ) from None
            if (
                intent.method != "POST"
                or intent.path != "/api/v1/chat/completions"
                or not isinstance(body, dict)
                or body.get("stream") is not True
            ):
                raise ValueError("Chat acceptance requires a streaming chat intent")
        purpose = self._intent_purpose(actor_id)
        storage_report = parse_storage_source_actor(actor_id) is not None
        if storage_report and (
            intent.method != "POST"
            or intent.path not in STORAGE_REPORT_PATHS
            or chat_acceptance
            or chat_resume
            or chat_start
        ):
            raise ValueError("A storage source can only submit storage reports")
        if parse_process_results_actor(actor_id) is not None and (
            not process_results_actor_allows(actor_id, intent.method, intent.path)
            or intent.query
        ):
            raise ValueError("A command's results key can only submit its results")
        # Project and revision also participate in the immutable identity.
        raw = _json(intent.model_dump(mode="json"))
        reference = await asyncio.to_thread(self.vault.put, raw, purpose=purpose)
        admit = None
        if storage_report:
            lane = REPORT_LANE

            async def discard(session):
                await discard_unreferenced(
                    session, self.vault, actor_id, reference, purpose
                )

            admit = storage_report_admission(
                self.coordination,
                project_id=project_id,
                actor_id=actor_id,
                release_default=storage_release_default,
                discard=discard,
            )
        receipt = await self.coordination.submit(
            project_id=project_id,
            actor_id=actor_id,
            idempotency_key=idempotency_key,
            name=STORAGE_REPORT_COMMAND
            if storage_report
            else CHAT_ACCEPT_COMMAND
            if chat_acceptance
            else (CHAT_RESUME_COMMAND if chat_resume else HTTP_INVOKE_COMMAND),
            payload={"format": 1, "request_reference": reference},
            lane=lane,
            expected_revision=expected_revision,
            chat_start=chat_start,
            admit=admit,
        )
        if storage_report and not await asyncio.to_thread(
            (self.vault.root / reference).exists
        ):
            # Pruning removes a finished report's payload under the project's
            # ownership lock. A report saved after that lock was released can
            # share the same content-addressed payload; publish it again.
            await asyncio.to_thread(self.vault.put, raw, purpose=purpose)
        return receipt

    async def peek_intent(self, payload: dict, actor: str) -> HttpIntent:
        """Read a queued command's saved intent without claiming it."""
        if set(payload) != {"format", "request_reference"} or payload["format"] != 1:
            raise RuntimeIpcError("unsupported durable HTTP request format")
        raw = await asyncio.to_thread(
            self.vault.get,
            payload["request_reference"],
            purpose=self._intent_purpose(actor),
        )
        return HttpIntent.model_validate_json(raw)

    async def unanswered(self, actor_id: str, command_id: str) -> dict[str, Any]:
        """The viewer's answer for a request that ended without a response.

        Its command result records what recovery or its owner proved: that
        it saved changes, saved nothing, or may have partly applied. The
        answer says which, with a stable ``code``, and names what to check.
        """
        self._intent_purpose(actor_id)
        async with self.coordination.database.session() as session:
            command = await session.get(RuntimeCommandRow, command_id)
            if command is None or command.actor_id != actor_id:
                raise NotFoundError("accepted request is unavailable")
            state, result, payload = command.state, command.result, command.payload
        method = path = None
        try:
            intent = await self.peek_intent(payload or {}, actor_id)
            method, path = intent.method, intent.path
        except (RuntimeIpcError, OSError, ValueError, KeyError):
            # diagnostic-expected: a pruned or unreadable intent only makes the answer name a generic target.
            pass
        return unanswered_request(state, result, method, path)

    async def request(self, command: ClaimedCommand) -> tuple[HttpIntent, str]:
        async with self.coordination.database.session() as session:
            row = await session.get(RuntimeCommandRow, command.receipt.command_id)
            if (
                row is None
                or row.name
                not in CHAT_COMMANDS | {HTTP_INVOKE_COMMAND, STORAGE_REPORT_COMMAND}
                or row.name != command.name
                or row.payload != command.payload
                # Only a storage source runs a storage report, and it runs
                # nothing else.
                or (row.name == STORAGE_REPORT_COMMAND)
                != (parse_storage_source_actor(row.actor_id) is not None)
            ):
                raise CoordinationConflict(
                    "durable HTTP invocation does not match its receipt"
                )
            actor = row.actor_id
        if (
            set(command.payload) != {"format", "request_reference"}
            or command.payload["format"] != 1
        ):
            raise RuntimeIpcError("unsupported durable HTTP request format")
        raw = await asyncio.to_thread(
            self.vault.get,
            command.payload["request_reference"],
            purpose=self._intent_purpose(actor),
        )
        intent = HttpIntent.model_validate_json(raw)
        if command.name == STORAGE_REPORT_COMMAND and (
            intent.method != "POST" or intent.path not in STORAGE_REPORT_PATHS
        ):
            raise CoordinationConflict("a storage report must be a storage report")
        if parse_process_results_actor(actor) is not None and (
            not process_results_actor_allows(actor, intent.method, intent.path)
        ):
            raise CoordinationConflict("a results principal runs only its own results")
        return intent, actor

    async def append(
        self,
        lease: ProjectLease,
        command_id: str,
        kind: Literal["head", "body"],
        content: bytes,
    ) -> int:
        if kind not in {"head", "body"} or len(content) > MAX_FRAME_BYTES:
            raise RuntimeIpcError("runtime response frame exceeds its bound")
        # Sequence allocation, owner validation and publication share one short
        # fenced transaction. There is exactly one response writer per command.
        async with self.coordination.fenced(lease) as session:
            row = await session.get(RuntimeCommandRow, command_id)
            if row is None or (
                row.project_id,
                row.runtime_id,
                row.fencing_token,
                row.state,
            ) != (lease.project_id, lease.runtime_id, lease.fencing_token, "running"):
                raise CoordinationConflict(
                    "response writer no longer owns this command"
                )
            return await self._append_frame(session, lease, command_id, kind, content)

    async def _append_frame(self, session, lease, command_id, kind, content):
        previous = await session.scalar(
            select(RuntimeDeliveryRow)
            .where(RuntimeDeliveryRow.command_id == command_id)
            .order_by(RuntimeDeliveryRow.sequence.desc())
            .limit(1)
        )
        if (previous is None and kind != "head") or (
            previous is not None and (kind == "head" or previous.kind == "end")
        ):
            raise CoordinationConflict("runtime response frames are out of order")
        sequence = previous.sequence + 1 if previous else 1
        reference = await asyncio.to_thread(
            self.vault.put, content, purpose=self._frame_purpose(command_id, sequence)
        )
        session.add(
            RuntimeDeliveryRow(
                id=str(uuid4()),
                project_id=lease.project_id,
                command_id=command_id,
                sequence=sequence,
                kind=kind,
                content_reference=reference,
            )
        )
        return sequence

    async def complete(
        self,
        lease: ProjectLease,
        command_id: str,
        *,
        status_code: int,
        frames: Sequence[tuple[Literal["head", "body"], bytes]] = (),
    ):
        """Commit the outcome; ``frames`` are published in the same transaction.

        A command whose response is buffered (a storage report) never leaves a
        partial response behind, so running it again needs no reconciliation.
        """
        if any(
            kind not in {"head", "body"} or len(content) > MAX_FRAME_BYTES
            for kind, content in frames
        ):
            raise RuntimeIpcError("runtime response frame exceeds its bound")

        async def terminal(session):
            for kind, content in frames:
                await self._append_frame(session, lease, command_id, kind, content)
                # The next frame's order check reads this one back.
                await session.flush()
            await self._append_frame(session, lease, command_id, "end", b"")

        # A final frame is visible only in the transaction that commits the
        # command outcome. A cancelled controller cannot publish false success.
        await self.coordination.finish_command(
            lease,
            command_id,
            state="succeeded" if status_code < 400 else "failed",
            result={"http_status": status_code},
            apply=terminal,
        )

    async def prune_storage_reports(self, lease: ProjectLease) -> int:
        """Remove this project's finished storage reports past their retention.

        Each pass removes a bounded batch with its response frames and, unless
        another saved report of the same principal shares it, its request
        payload. Files are removed before the commit while the project's
        ownership row is locked; a report saved afterwards republishes its
        payload (see ``accept``).
        """
        async with self.coordination.fenced(lease) as session:
            now = await self.coordination._clock_ms(session)
            finished = (
                RuntimeCommandRow.project_id == lease.project_id,
                RuntimeCommandRow.name == STORAGE_REPORT_COMMAND,
                RuntimeCommandRow.state.in_(("succeeded", "failed")),
            )
            retained = (
                select(RuntimeCommandRow.id)
                .where(*finished)
                .order_by(RuntimeCommandRow.sequence.desc())
                .limit(STORAGE_REPORT_RETAINED)
            )
            rows = list(
                await session.scalars(
                    select(RuntimeCommandRow)
                    .where(
                        *finished,
                        RuntimeCommandRow.accepted_at_ms
                        < now - STORAGE_REPORT_MINIMUM_AGE_MS,
                        or_(
                            RuntimeCommandRow.accepted_at_ms
                            < now - STORAGE_REPORT_RETENTION_MS,
                            RuntimeCommandRow.id.not_in(retained),
                        ),
                    )
                    .order_by(RuntimeCommandRow.sequence)
                    .limit(STORAGE_REPORT_PRUNE_BATCH)
                )
            )
            if not rows:
                return 0
            identities = [row.id for row in rows]
            payloads = {
                (row.actor_id, row.payload.get("request_reference"))
                for row in rows
                if isinstance(row.payload, dict)
            }
            frames = list(
                await session.execute(
                    select(
                        RuntimeDeliveryRow.command_id,
                        RuntimeDeliveryRow.sequence,
                        RuntimeDeliveryRow.content_reference,
                    ).where(RuntimeDeliveryRow.command_id.in_(identities))
                )
            )
            await session.execute(
                delete(RuntimeDeliveryRow)
                .where(RuntimeDeliveryRow.command_id.in_(identities))
                .execution_options(synchronize_session=False)
            )
            await session.execute(
                delete(RuntimeCommandRow)
                .where(RuntimeCommandRow.id.in_(identities))
                .execution_options(synchronize_session=False)
            )
            await session.flush()
            for actor, reference in payloads:
                if isinstance(reference, str):
                    await discard_unreferenced(
                        session,
                        self.vault,
                        actor,
                        reference,
                        self._intent_purpose(actor),
                    )
            for command_id, sequence, reference in frames:
                await asyncio.to_thread(
                    self.vault.discard,
                    reference,
                    purpose=self._frame_purpose(command_id, sequence),
                )
            return len(rows)

    async def lookup(self, actor_id: str, idempotency_key: str) -> str:
        """Find a lost acceptance without submitting or revealing another actor's work."""
        self._intent_purpose(actor_id)
        if re.fullmatch(r"[!-~]{1,200}", idempotency_key) is None:
            raise ValueError(
                "Idempotency-Key must contain 1 to 200 visible ASCII characters"
            )
        async with self.coordination.database.session() as session:
            command_id = await session.scalar(
                select(RuntimeCommandRow.id).where(
                    RuntimeCommandRow.actor_id == actor_id,
                    RuntimeCommandRow.idempotency_key == idempotency_key,
                )
            )
        if command_id is None:
            raise NotFoundError("accepted request is unavailable")
        return command_id

    async def page(
        self, actor_id: str, command_id: str, *, after=0, limit=64
    ) -> DeliveryPage:
        self._intent_purpose(actor_id)
        if (
            type(after) is not int
            or after < 0
            or type(limit) is not int
            or not 1 <= limit <= 128
        ):
            raise ValueError("runtime response cursor is outside its bound")
        async with self.coordination.database.session() as session:
            command = await session.get(RuntimeCommandRow, command_id)
            if command is None or command.actor_id != actor_id:
                raise NotFoundError("accepted request is unavailable")
            rows = list(
                await session.scalars(
                    select(RuntimeDeliveryRow)
                    .where(
                        RuntimeDeliveryRow.command_id == command_id,
                        RuntimeDeliveryRow.sequence > after,
                    )
                    .order_by(RuntimeDeliveryRow.sequence)
                    .limit(limit)
                )
            )
            project_id, state = command.project_id, command.state
        frames = []
        for row in rows:
            content = await asyncio.to_thread(
                self.vault.get,
                row.content_reference,
                purpose=self._frame_purpose(command_id, row.sequence),
            )
            frames.append(DeliveryFrame(row.sequence, row.kind, content))
        return DeliveryPage(command_id, project_id, state, tuple(frames))

    async def chat_binding(self, actor_id: str, command_id: str) -> ChatBinding | None:
        self._intent_purpose(actor_id)
        async with self.coordination.database.session() as session:
            # The binding first: an owner can type a claimed chat start just
            # before binding it, and both commit in that order. Reading the
            # command after the binding cannot see the binding without the
            # typed name, whatever commits between the two reads.
            binding = await session.get(RuntimeChatBindingRow, command_id)
            command = await session.get(RuntimeCommandRow, command_id)
            if command is None or command.actor_id != actor_id:
                raise NotFoundError("accepted request is unavailable")
            if binding is None:
                return None
            if command.name not in CHAT_COMMANDS:
                raise CoordinationConflict(
                    "The chat binding does not belong to a typed chat receipt"
                )
            turn = await session.get(EntityRow, binding.turn_id)
            if (
                turn is None
                or turn.kind != "chat_turns"
                or (
                    binding.project_id,
                    turn.engagement_id,
                    turn.payload.get("session_id"),
                )
                != (command.project_id, command.project_id, binding.session_id)
            ):
                raise CoordinationConflict(
                    "The accepted chat binding needs reconciliation"
                )
            return ChatBinding(
                command_id,
                binding.project_id,
                binding.turn_id,
                binding.session_id,
                binding.stream_after,
                command.name == CHAT_ACCEPT_COMMAND or binding.stream_after is not None,
            )

    async def valid_actor(self, actor: str) -> bool:
        self._intent_purpose(actor)
        if actor == "operator":
            return True
        store = NebulaStore(self.coordination.database)
        if parse_storage_source_actor(actor) is not None:
            return await revalidate_storage_source(store, actor) is not None
        results = parse_process_results_actor(actor)
        if results is not None:
            return await authenticate_process_results(store, *results) is not None
        try:
            device = await store.get(PairedDeviceSession, actor.removeprefix("device:"))
        except NotFoundError:
            # diagnostic-expected: a removed device cannot view or submit a durable command.
            return False
        now = utc_now()
        return (
            device.revoked_at is None
            and now < device.idle_expires_at
            and now < device.absolute_expires_at
        )


def typed_chat_command(intent: HttpIntent) -> str | None:
    """The typed chat transport this request could use, as the API chooses it.

    A streaming provider submission can be accepted as ``chat.accept/v1`` and
    an empty explicit resume as ``chat.resume/v1``. Anything else, including
    harness and non-streaming submissions, keeps the HTTP transport.
    """

    if intent.method != "POST":
        return None
    if intent.path == "/api/v1/chat/completions":
        try:
            body = json.loads(intent.body())
        except (ValueError, UnicodeError, RecursionError):
            # diagnostic-expected: a malformed body keeps the HTTP transport, whose route reports it.
            return None
        if (
            isinstance(body, dict)
            and body.get("stream") is True
            and body.get("backend", "provider") == "provider"
        ):
            return CHAT_ACCEPT_COMMAND
        return None
    if re.fullmatch(
        r"/api/v1/chat/turns/[^/]{1,200}/resume", intent.path
    ) and intent.body() in (b"", b"{}"):
        return CHAT_RESUME_COMMAND
    return None


class _CommandRun:
    """What the runner learns about one run of a claimed command."""

    __slots__ = ("tracker",)

    def __init__(self) -> None:
        # The run's write tracker, when its request is re-runnable.
        self.tracker: CommandWrites | None = None


class DurableHttpRunner:
    """Execution-owned ASGI delivery; viewer cancellation has no task to cancel."""

    def __init__(
        self,
        delivery: RuntimeDelivery,
        app,
        *,
        operator_token: str,
        typed_chat_commands: frozenset[str] = frozenset(),
    ):
        self.delivery, self.app, self.operator_token = delivery, app, operator_token
        # The typed chat transports this owner's application serves.
        self.typed_chat_commands = typed_chat_commands & CHAT_COMMANDS
        self._storage_pruned_at: float | None = None
        # Turn-following responses that no longer hold their lane.
        self._following: set[asyncio.Task] = set()

    async def close(self) -> None:
        """Stop following turns; their commands keep the usual uncertainty."""
        for task in list(self._following):
            task.cancel()
        await asyncio.gather(*self._following, return_exceptions=True)

    async def run_one(
        self, lease: ProjectLease, *, lane: Literal["work", "control", "report"]
    ) -> bool:
        command = await self.delivery.coordination.claim_next(lease, lane=lane)
        if command is None:
            return False
        await self._run_claimed(lease, command)
        return True

    async def run_recovery_control(self, lease: ProjectLease) -> bool:
        """Run the oldest queued control that is safe while restoration is held.

        Other queued controls keep their place until the project activates;
        work is never claimed here. Each candidate is classified from its saved
        intent, then claimed by ID under fence, so a concurrent owner or a
        duplicate claim leaves it untouched.
        """
        coordination = self.delivery.coordination
        for command_id, name, payload, actor in await coordination.queued_controls(
            lease
        ):
            if name != HTTP_INVOKE_COMMAND:
                continue
            try:
                intent = await self.delivery.peek_intent(payload, actor)
            except (CoordinationConflict, RuntimeIpcError, OSError, ValueError):
                # diagnostic-expected: an unreadable intent stays queued; its normal owner reports it after activation.
                continue
            if not recovery_control(intent.method, intent.path, intent.body()):
                continue
            command = await coordination.claim_control(lease, command_id)
            if command is None:
                continue
            await self._run_claimed(lease, command)
            return True
        return False

    async def _run_claimed(self, lease: ProjectLease, command: ClaimedCommand) -> None:
        """Run a claimed command; return early once it only follows a turn.

        A route that started a turn may stream that turn's progress for as long
        as the turn runs. Once it marks its response as following and the
        command leaves its lane head, the rest of the response is delivered by
        a tracked task, so this lane's consumer can claim later work.
        """
        released = asyncio.Event()
        with execution_context(lease):
            # diagnostic-expected: awaited below, or tracked and its failure recorded by _followed.
            task = asyncio.create_task(
                self._run_claimed_inline(lease, command, released),
                name="nebula-command-" + command.receipt.command_id,
            )
        # diagnostic-expected: an Event wait cannot fail; it is cancelled below.
        waiter = asyncio.create_task(released.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        finally:
            waiter.cancel()
        if task.done():
            await task
            return
        self._following.add(task)
        task.add_done_callback(self._followed)

    def _followed(self, task: asyncio.Task) -> None:
        self._following.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None and not isinstance(error, LeaseLost):
            # The command was already marked uncertain; record why it ended.
            record_caught_exception(
                "runtime",
                "runtime.command.follow_failed",
                "A response that followed a running turn ended early; its "
                "request needs explicit reconciliation.",
                error,
                stage="delivery",
            )

    async def _run_claimed_inline(
        self,
        lease: ProjectLease,
        command: ClaimedCommand,
        released: asyncio.Event | None = None,
    ) -> None:
        if command.name == BUTLER_ACTION_COMMAND:
            # Typed, not HTTP: it finishes itself as succeeded or failed and
            # never takes the uncertain path below, which would block this
            # project's control lane.
            from .runtime_butler_actions import run_butler_action

            with execution_context(lease):
                await run_butler_action(
                    self.app, self.delivery.coordination, lease, command
                )
            return
        run = _CommandRun()
        try:
            with execution_context(lease):
                await self._invoke(lease, command, released, run)
        except BaseException as failure:
            # A controller failure can follow a committed external effect.
            # Keep the receipt and never replay such an effect automatically.
            # A storage report has no external effect, records atomically and
            # publishes its response only with its outcome, so it runs again.
            lease_lost = isinstance(failure, LeaseLost)
            tracker = run.tracker
            if tracker is not None:
                # From here on no write of this run can commit, so the
                # request's write record is final once settlement reads it.
                tracker.settling = True

            async def settle():
                if command.name == STORAGE_REPORT_COMMAND:
                    await self.delivery.coordination.requeue_storage_report(
                        lease, command.receipt.command_id
                    )
                    return
                # A chat start that saved no turn has no effect to reconcile;
                # it runs again rather than losing the operator's message.
                if await self.delivery.coordination.requeue_chat_start(
                    lease, command.receipt.command_id
                ):
                    return
                outcome = None
                try:
                    # An owner that lost the project leaves it to recovery,
                    # which settles it once this owner is fenced.
                    if not lease_lost:
                        outcome = (
                            await self.delivery.coordination.settle_failed_request(
                                lease,
                                command.receipt.command_id,
                                tracked=tracker is not None,
                            )
                        )
                except LeaseLost:
                    raise
                except Exception as error:
                    record_caught_exception(
                        "runtime",
                        "runtime.command.settle_failed",
                        "A failed request could not be settled; it is kept as needing reconciliation.",
                        error,
                        stage="delivery",
                        metadata={
                            "entity_id": command.receipt.command_id,
                            "kind": "runtime-command",
                        },
                    )
                if outcome == "saved" and tracker is not None:
                    # Its changes are its outcome: the rest of the run may
                    # finish them, as it would after a successful response.
                    tracker.release()
                if outcome is not None:
                    return
                if tracker is not None:
                    tracker.release()
                await self.delivery.coordination.finish_command(
                    lease,
                    command.receipt.command_id,
                    state="uncertain",
                    result={
                        "detail": "Execution outcome needs explicit reconciliation"
                    },
                )

            await finish_cleanup(settle())
            raise
        if command.name == STORAGE_REPORT_COMMAND:
            await self._prune_storage_reports(lease)

    async def _prune_storage_reports(self, lease: ProjectLease) -> None:
        """Keep finished storage reports bounded, at most once a minute."""
        now = asyncio.get_running_loop().time()
        if self._storage_pruned_at is not None and now - self._storage_pruned_at < 60:
            return
        self._storage_pruned_at = now
        try:
            await self.delivery.prune_storage_reports(lease)
        except LeaseLost:
            raise
        except Exception as error:
            record_caught_exception(
                "runtime",
                "runtime.storage_report.prune_failed",
                "Finished storage reports could not be pruned; Core retries later.",
                error,
                stage="delivery",
            )

    async def _invoke(
        self,
        lease: ProjectLease,
        command: ClaimedCommand,
        released: asyncio.Event | None = None,
        run: _CommandRun | None = None,
    ):
        intent, actor = await self.delivery.request(command)
        command_id = command.receipt.command_id
        # A storage report's response is published only with its outcome.
        buffered: list[tuple[Literal["head", "body"], bytes]] | None = (
            [] if command.name == STORAGE_REPORT_COMMAND else None
        )
        if not await self.delivery.valid_actor(actor):
            storage_source = parse_storage_source_actor(actor)
            refusal: list[tuple[Literal["head", "body"], bytes]] = [
                (
                    "head",
                    _json(
                        {
                            "status": 401,
                            "headers": [["content-type", "application/json"]],
                        }
                    ),
                ),
                (
                    "body",
                    _json(
                        {
                            "detail": "The storage source was disabled, revoked or rotated before this report ran"
                            if storage_source is not None
                            else "The command these results belong to is gone"
                            if parse_process_results_actor(actor) is not None
                            else "The accepting device session expired or was revoked",
                        }
                    ),
                ),
            ]
            if buffered is None:
                for kind, content in refusal:
                    await self.delivery.append(lease, command_id, kind, content)
            await self.delivery.complete(
                lease,
                command_id,
                status_code=401,
                frames=refusal if buffered is not None else (),
            )
            if storage_source is not None:
                # The rest of this principal's queued reports cannot run either.
                await self.delivery.coordination.cancel_storage_reports(
                    lease, source_id=storage_source[0], actor_id=actor
                )
            return
        name = command.name
        typed = typed_chat_command(intent) if name == HTTP_INVOKE_COMMAND else None
        if typed in self.typed_chat_commands:
            # A chat start accepted while the project had no owner. This owner
            # serves the typed transport, so the command ends at acceptance
            # and the turn's journal feeds the viewer; the work lane is free.
            try:
                if await self.delivery.coordination.retype_chat_start(
                    lease, command_id, name=typed
                ):
                    name = typed
            except LeaseLost:
                raise
            except Exception as error:
                # Nothing has run yet, so the request keeps the HTTP transport
                # rather than becoming uncertain. Without a binding the viewer
                # reads its HTTP response even if the rename did commit.
                record_caught_exception(
                    "runtime",
                    "runtime.chat_start.retype_failed",
                    "A chat start kept the streamed HTTP transport; the owner could not mark it accepted.",
                    error,
                    stage="delivery",
                    metadata={"entity_id": command_id, "kind": "runtime-command"},
                )
        body = intent.body()
        headers = [
            (key.encode(), value.encode("latin-1")) for key, value in intent.headers
        ]
        headers.extend(
            [
                (b"host", b"nebula-runtime"),
                (b"authorization", ("Bearer " + self.operator_token).encode()),
                (b"content-length", str(len(body)).encode()),
            ]
        )

        async def release_lane() -> bool:
            """Let later work run past this command; its route has committed
            its effects and only waits for, or follows, a turn now."""
            if released is None or buffered is not None or name != HTTP_INVOKE_COMMAND:
                return False
            if released.is_set():
                return True
            if await self.delivery.coordination.release_follow(lease, command_id):
                released.set()
                return True
            return False

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": intent.method,
            "scheme": "http",
            "path": intent.path,
            "raw_path": intent.path.encode(),
            "query_string": intent.query.encode(),
            "headers": headers,
            "root_path": "",
            "server": ("nebula-runtime", 80),
            "client": None,
            "state": {
                "runtime_command_id": command_id,
                "runtime_chat_acceptance": name == CHAT_ACCEPT_COMMAND,
                "runtime_chat_resume": name == CHAT_RESUME_COMMAND,
                # A route calls this once the rest of its work only waits for
                # or follows a turn; see RUNTIME_RELEASE_LANE_STATE.
                RUNTIME_RELEASE_LANE_STATE: release_lane,
            },
        }
        consumed, started, ended, status_code = False, False, False, 0

        async def receive():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": body, "more_body": False}
            # A public viewer is not this execution-owned request. Only worker
            # shutdown or loss of ownership can cancel this delivery task.
            await asyncio.Event().wait()

        async def send(message):
            nonlocal started, ended, status_code
            if message["type"] == "http.response.start":
                if started:
                    raise RuntimeIpcError("runtime response was started twice")
                status_code = message["status"]
                if type(status_code) is not int or not 100 <= status_code <= 599:
                    raise RuntimeIpcError("runtime response status is invalid")
                raw_headers = message.get("headers", [])
                follows = any(
                    key.lower() == FOLLOWS_TURN_HEADER.encode()
                    for key, _ in raw_headers
                )
                response_headers = [
                    [key.decode("latin-1"), value.decode("latin-1")]
                    for key, value in raw_headers
                    if key.lower()
                    not in {
                        b"connection",
                        b"transfer-encoding",
                        FOLLOWS_TURN_HEADER.encode(),
                    }
                ]
                head = _json({"status": status_code, "headers": response_headers})
                if buffered is not None:
                    buffered.append(("head", head))
                else:
                    await self.delivery.append(lease, command_id, "head", head)
                started = True
                if follows:
                    await release_lane()
            elif message["type"] == "http.response.body":
                if not started or ended:
                    raise RuntimeIpcError("runtime response body is out of order")
                chunk = message.get("body", b"")
                if chunk == SSE_KEEPALIVE:
                    # One saved frame is a fenced project write and a file.
                    chunk = b""
                for offset in range(0, len(chunk), MAX_FRAME_BYTES):
                    part = chunk[offset : offset + MAX_FRAME_BYTES]
                    if buffered is not None:
                        if sum(len(item) for _, item in buffered) > MAX_REPORT_RESPONSE:
                            raise RuntimeIpcError(
                                "a storage report response exceeds its bound"
                            )
                        buffered.append(("body", part))
                    else:
                        await self.delivery.append(lease, command_id, "body", part)
                if not message.get("more_body", False):
                    ended = True
            else:
                raise RuntimeIpcError("unsupported runtime HTTP response extension")

        tracked = False
        if name == HTTP_INVOKE_COMMAND and rerunnable_request(
            intent.method, intent.path, body
        ):
            # If this worker dies before the route saves anything, recovery
            # runs the request again instead of leaving it unresolved.
            try:
                tracked = await self.delivery.coordination.track_command_writes(
                    lease, command_id
                )
            except LeaseLost:
                raise
            except Exception as error:
                # The request runs untracked, with the usual settlement.
                record_caught_exception(
                    "runtime",
                    "runtime.command.write_tracking_failed",
                    "A request runs without its write record; if its worker "
                    "stops, it is not run again.",
                    error,
                    stage="delivery",
                    metadata={"entity_id": command_id, "kind": "runtime-command"},
                )
        # The tracker spans the durable completion too: until the request
        # is complete, a write of its run is one recovery must know about.
        with (
            tracking_command_writes(command_id, lease.project_id)
            if tracked
            else nullcontext()
        ) as tracker:
            if run is not None:
                run.tracker = tracker
            attribution = memory_actor.set(actor)
            try:
                with runtime_principal(actor):
                    await self.app(scope, receive, send)
            finally:
                memory_actor.reset(attribution)
            if not ended:
                raise RuntimeIpcError(
                    "runtime response ended without a durable completion"
                )
            await self.delivery.complete(
                lease, command_id, status_code=status_code, frames=buffered or ()
            )
