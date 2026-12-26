"""Durable, scope-bound security-browser workflow services.

Cookie jars and live webviews are native runtime state. This module owns the
non-secret research timeline and enforces every mutation that can cause network
or browser effects.
"""

from __future__ import annotations

import asyncio
import hashlib
import base64
import binascii
import codecs
import json
import os
import re
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode
from weakref import WeakValueDictionary

from pydantic import Field, field_validator

from .artifacts import ArtifactStore
from .diagnostics import record_caught_exception
from .domain import (
    Artifact,
    BrowserAction,
    BrowserActionKind,
    BrowserActionStatus,
    BrowserCaptureMode,
    BrowserHandoff,
    BrowserHandoffStatus,
    BrowserIdentity,
    BrowserSession,
    AutomationApprovalPolicy,
    AutomationProjectPolicy,
    BrowserSessionStatus,
    BrowserTabState,
    BrowserTrafficExchange,
    BrowserWebSocketFrame,
    Engagement,
    Evidence,
    NebulaModel,
    RiskClass,
    ScopePolicy,
    utc_now,
)
from .policy import PolicyEffect, PolicyEngine, PolicyRequest
from .storage import ConflictError, NebulaStore


MAX_HEADERS = 200
MAX_HEADER_NAME = 256
MAX_HEADER_VALUE = 8_192
MAX_BROWSER_BODY_ARTIFACT_BYTES = 1_048_576
ACTION_LIFETIME = timedelta(minutes=10)
HANDOFF_LIFETIME = timedelta(minutes=5)
# How long a started action may take to report, and what is saved when it never
# does. A result that arrives later still replaces it (``result_unknown``).
ACTION_RESULT_WAIT = timedelta(minutes=10)
UNKNOWN_ACTION_RESULT = "Result unknown; the action may have taken effect."
SENSITIVE_HEADER_FRAGMENTS = (
    "authorization",
    "cookie",
    "csrf",
    "xsrf",
    "api-key",
    "apikey",
    "token",
    # Clients without another place for it put a bearer token here.
    "sec-websocket-protocol",
)


class BrowserWorkflowError(ValueError):
    """A browser workflow request is invalid or violates scope/state policy."""


class BrowserWorkspace(NebulaModel):
    identities: list[BrowserIdentity]
    sessions: list[BrowserSession]
    traffic: list[BrowserTrafficExchange]
    frames: list[BrowserWebSocketFrame]
    actions: list[BrowserAction]
    handoffs: list[BrowserHandoff]


class BrowserIdentityCreateRequest(NebulaModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=2_000)
    color: str = Field(default="#7c6cff", pattern=r"^#[0-9a-fA-F]{6}$")
    ephemeral: bool = False


class BrowserSessionCreateRequest(NebulaModel):
    name: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    capture_mode: BrowserCaptureMode = BrowserCaptureMode.HEADERS


class BrowserSessionSyncRequest(NebulaModel):
    expected_revision: int = Field(ge=1)
    tabs: list[BrowserTabState] = Field(max_length=16)
    active_tab_id: str | None = Field(default=None, max_length=200)
    device_owner: str = Field(min_length=1, max_length=200)


class BrowserCaptureSettingsRequest(NebulaModel):
    expected_revision: int = Field(ge=1)
    capture_mode: BrowserCaptureMode
    proxy_enabled: bool
    trust_acknowledged: bool = False
    interception_enabled: bool
    upstream_proxy_enabled: bool = False
    upstream_proxy_url: str | None = Field(default=None, max_length=2_048)
    upstream_proxy_credential_ref: str | None = Field(default=None, max_length=200)

    @field_validator("upstream_proxy_credential_ref")
    @classmethod
    def upstream_credential_ref_is_opaque(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.strip() or any(character.isspace() for character in value)
        ):
            raise ValueError(
                "upstream proxy credentials must be referenced by an opaque identifier"
            )
        return value


class BrowserBodyArtifactUploadRequest(NebulaModel):
    direction: Literal["request", "response"]
    content_base64: str = Field(
        min_length=4,
        max_length=4 * ((MAX_BROWSER_BODY_ARTIFACT_BYTES + 2) // 3),
    )
    media_type: str | None = Field(default=None, max_length=200)
    filename: str = Field(default="browser-body.txt", min_length=1, max_length=255)
    truncated: bool = False

    @field_validator("filename")
    @classmethod
    def body_filename_is_safe(cls, value: str) -> str:
        normalized = value.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not normalized or normalized in {".", ".."}:
            raise ValueError("body artifact filename is invalid")
        if any(
            ord(character) < 32 or ord(character) == 127 for character in normalized
        ):
            raise ValueError("body artifact filename cannot contain control characters")
        return normalized


class BrowserTrafficRecordRequest(NebulaModel):
    tab_id: str = Field(min_length=1, max_length=200)
    method: str = Field(pattern=r"^[A-Z][A-Z0-9_-]{0,31}$")
    url: str = Field(min_length=1, max_length=16_384)
    protocol: Literal["http/1.0", "http/1.1", "h2", "h3", "websocket", "unknown"] = (
        "unknown"
    )
    status_code: int | None = Field(default=None, ge=100, le=999)
    request_headers: dict[str, str] = Field(default_factory=dict)
    response_headers: dict[str, str] = Field(default_factory=dict)
    request_header_lines: list[tuple[str, str]] = Field(
        default_factory=list, max_length=MAX_HEADERS
    )
    response_header_lines: list[tuple[str, str]] = Field(
        default_factory=list, max_length=MAX_HEADERS
    )
    http2_pseudo_headers: list[tuple[str, str]] = Field(
        default_factory=list, max_length=16
    )
    request_body_artifact_id: str | None = Field(default=None, max_length=200)
    response_body_artifact_id: str | None = Field(default=None, max_length=200)
    request_bytes: int | None = Field(default=None, ge=0)
    response_bytes: int | None = Field(default=None, ge=0)
    duration_ms: int | None = Field(default=None, ge=0)
    timing: dict[str, int] = Field(default_factory=dict)
    rule_effect_ids: list[str] = Field(default_factory=list, max_length=200)
    replay_of_exchange_id: str | None = Field(default=None, max_length=200)
    error: str | None = Field(default=None, max_length=4_000)
    blocked: bool = False
    truncated: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("request_headers", "response_headers")
    @classmethod
    def headers_are_bounded(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > MAX_HEADERS:
            raise ValueError(f"browser traffic permits at most {MAX_HEADERS} headers")
        if any(
            len(name) > MAX_HEADER_NAME or len(item) > MAX_HEADER_VALUE
            for name, item in value.items()
        ):
            raise ValueError("browser traffic header name or value is too large")
        return value

    @field_validator(
        "request_header_lines", "response_header_lines", "http2_pseudo_headers"
    )
    @classmethod
    def ordered_headers_are_bounded(
        cls, value: list[tuple[str, str]]
    ) -> list[tuple[str, str]]:
        if any(
            len(name) > MAX_HEADER_NAME or len(item) > MAX_HEADER_VALUE
            for name, item in value
        ):
            raise ValueError("browser traffic header name or value is too large")
        return value

    @field_validator("timing")
    @classmethod
    def timing_is_bounded(cls, value: dict[str, int]) -> dict[str, int]:
        allowed = {"dns_ms", "connect_ms", "tls_ms", "send_ms", "wait_ms", "receive_ms"}
        if set(value) - allowed or any(item < 0 for item in value.values()):
            raise ValueError("browser traffic timing contains an invalid phase")
        return value


class BrowserWebSocketFrameRecordRequest(NebulaModel):
    exchange_id: str = Field(min_length=1, max_length=200)
    direction: Literal["client", "server"]
    opcode: Literal["text", "binary", "ping", "pong", "close"]
    payload_preview: str = Field(default="", max_length=2_000)
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    payload_bytes: int = Field(ge=0)
    truncated: bool = False


class BrowserActionProposalRequest(NebulaModel):
    tab_id: str = Field(min_length=1, max_length=200)
    kind: BrowserActionKind
    locator: dict[str, str] = Field(default_factory=dict)
    arguments: dict[str, Any] = Field(default_factory=dict)
    proposal: str = Field(min_length=1, max_length=4_000)
    proposed_by: str = Field(min_length=1, max_length=200)
    page_url: str = Field(min_length=1, max_length=16_384)


class BrowserActionDecisionRequest(NebulaModel):
    expected_revision: int = Field(ge=1)
    operator_id: str = Field(min_length=1, max_length=200)
    decision: Literal["approve", "reject"]


class BrowserActionExecutionRequest(NebulaModel):
    expected_revision: int = Field(ge=1)
    device_id: str = Field(min_length=1, max_length=200)


class BrowserActionResultRequest(NebulaModel):
    expected_revision: int = Field(ge=1)
    device_id: str = Field(min_length=1, max_length=200)
    state: Literal["complete", "failed"]
    result: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    error: str | None = Field(default=None, max_length=4_000)


class BrowserHandoffCreateRequest(NebulaModel):
    requested_by_device_id: str = Field(min_length=1, max_length=200)
    command: Literal["navigate", "focus_tab"]
    tab_id: str | None = Field(default=None, max_length=200)
    url: str | None = Field(default=None, max_length=16_384)


_SECRET_BODY_KEY = re.compile(
    r"(?:password|passwd|secret|token|authorization|cookie|set[-_]cookie|"
    r"api[-_]?key|csrf|xsrf|session)",
    re.IGNORECASE,
)
_BEARER_BODY = re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]+")
_ASSIGNMENT_BODY = re.compile(
    r"(?i)(\b(?:password|passwd|secret|token|authorization|cookie|set[-_]cookie|"
    r"api[-_]?key|csrf|xsrf|session)\b\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;&}]+)"
)


# One per Project, shared by every service instance of its worker.
_DEFAULTS_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _redact_body_json(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        return {
            str(item_key): (
                "<redacted>"
                if _SECRET_BODY_KEY.search(str(item_key))
                else _redact_body_json(item, str(item_key))
            )
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_body_json(item, key) for item in value]
    if isinstance(value, str):
        return _ASSIGNMENT_BODY.sub(
            r"\1<redacted>", _BEARER_BODY.sub(r"\1<redacted>", value)
        )
    return value


# In the start of a longer text the quote that ends a value may be missing.
_CUT_ASSIGNMENT_BODY = re.compile(
    _ASSIGNMENT_BODY.pattern.replace(r"[^\s,;&}]+", r"\"[^\"]*\Z|'[^']*\Z|[^\s,;&}]+")
)
_JSON_STRUCTURE = re.compile(r'"(?:[^"\\]|\\.)*(?:"|\\?\Z)|[\[\]{},]', re.DOTALL)


def _close_cut_json(text: str) -> str:
    """Close the start of a JSON document after its last complete value.

    The result parses, so the redaction of whole documents applies to it.
    """

    closers: list[str] = []
    end = 0
    for token in _JSON_STRUCTURE.finditer(text):
        value = token.group()
        if value == "{":
            closers.append("}")
        elif value == "[":
            closers.append("]")
        elif value in ("}", "]"):
            if not closers or closers.pop() != value:
                return text
        elif value != ",":
            continue
        end = token.start() if value == "," else token.end()
    return text[:end] + "".join(reversed(closers))


def redact_browser_body(
    data: bytes, media_type: str | None, *, truncated: bool = False
) -> bytes:
    """Return a bounded body with common credential-bearing fields removed.

    Body capture is deliberately text-only. Binary and compressed payloads are
    not safe to persist without a format-specific decoder and are rejected at
    the Core boundary rather than being stored as apparently redacted bytes.

    ``truncated`` data is the start of a longer body: it may end inside a
    character or a JSON value, and what cannot be read there is left out.
    """

    if not data:
        raise BrowserWorkflowError("empty browser bodies are not stored as artifacts")
    if len(data) > MAX_BROWSER_BODY_ARTIFACT_BYTES:
        raise BrowserWorkflowError("browser body exceeds the 1 MiB artifact limit")
    if truncated:
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            data = decoder.decode(data).encode("utf-8")
        except UnicodeDecodeError:
            pass  # Refused below, as in a whole body.
    normalized = (media_type or "text/plain").partition(";")[0].strip().lower()
    if normalized in {
        "application/json",
        "application/graphql+json",
    } or normalized.endswith("+json"):
        try:
            text = data.decode("utf-8")
            parsed = json.loads(_close_cut_json(text) if truncated else text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BrowserWorkflowError(
                "JSON body capture must be valid UTF-8 JSON"
            ) from exc
        redacted = json.dumps(
            _redact_body_json(parsed),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    elif normalized == "application/x-www-form-urlencoded":
        try:
            pairs = parse_qsl(
                data.decode("utf-8"), keep_blank_values=True, max_num_fields=500
            )
        except (UnicodeDecodeError, ValueError) as exc:
            raise BrowserWorkflowError(
                "form body capture must be valid UTF-8 form data"
            ) from exc
        redacted = urlencode(
            [
                (
                    key,
                    "<redacted>"
                    if _SECRET_BODY_KEY.search(key)
                    else _BEARER_BODY.sub(r"\1<redacted>", value),
                )
                for key, value in pairs
            ],
            doseq=True,
        ).encode("utf-8")
    elif normalized.startswith("text/") or normalized in {
        "application/graphql",
        "application/xml",
    }:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BrowserWorkflowError("text body capture must be valid UTF-8") from exc
        assignment = _CUT_ASSIGNMENT_BODY if truncated else _ASSIGNMENT_BODY
        redacted = assignment.sub(
            r"\1<redacted>", _BEARER_BODY.sub(r"\1<redacted>", text)
        ).encode("utf-8")
    else:
        raise BrowserWorkflowError(
            "body capture supports JSON, form, GraphQL, XML, and text media types only"
        )
    if truncated:
        # Redaction can lengthen it past the limit; its end is arbitrary anyway.
        redacted = redacted[:MAX_BROWSER_BODY_ARTIFACT_BYTES]
        redacted = redacted.decode("utf-8", errors="ignore").encode("utf-8")
    if len(redacted) > MAX_BROWSER_BODY_ARTIFACT_BYTES:
        raise BrowserWorkflowError(
            "redacted browser body exceeds the 1 MiB artifact limit"
        )
    return redacted


class BrowserHandoffClaimRequest(NebulaModel):
    expected_revision: int = Field(ge=1)
    desktop_device_id: str = Field(min_length=1, max_length=200)


class BrowserHandoffResultRequest(NebulaModel):
    expected_revision: int = Field(ge=1)
    desktop_device_id: str = Field(min_length=1, max_length=200)
    state: Literal["complete", "failed"]
    error: str | None = Field(default=None, max_length=4_000)


def redact_browser_headers(headers: dict[str, str]) -> dict[str, str]:
    """Remove reusable secrets while retaining equality/difference information."""

    redacted: dict[str, str] = {}
    for name, value in headers.items():
        normalized = name.strip().lower()
        if any(fragment in normalized for fragment in SENSITIVE_HEADER_FRAGMENTS):
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
            redacted[name] = f"<redacted:sha256:{digest}>"
        else:
            redacted[name] = value
    return redacted


def _action_digest(
    request: BrowserActionProposalRequest, session: BrowserSession, scope: ScopePolicy
) -> str:
    payload = {
        "session_id": session.id,
        "identity_id": session.identity_id,
        "tab_id": request.tab_id,
        "kind": request.kind.value,
        "locator": request.locator,
        "arguments": request.arguments,
        "page_url": request.page_url,
        "scope_policy_id": scope.id,
        "scope_policy_revision": scope.revision,
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class BrowserSecurityService:
    def __init__(
        self, store: NebulaStore, artifact_store: ArtifactStore | None = None
    ) -> None:
        self.store = store
        self.artifact_store = artifact_store
        self.policy = PolicyEngine()

    @staticmethod
    def _require_agent_security_runtime(session: BrowserSession) -> None:
        if (
            os.environ.get("NEBULA_ONE_BROWSER_CUTOVER") == "1"
            and session.runtime_kind != "agent_security"
        ):
            raise BrowserWorkflowError(
                "Research traffic belongs only to the headless agent security session"
            )

    async def workspace(self, engagement_id: str) -> BrowserWorkspace:
        (await self.store.get(Engagement, engagement_id))
        cutover = os.environ.get("NEBULA_ONE_BROWSER_CUTOVER") == "1"
        # Every identity and session stays selectable, and the defaults below
        # are only created when the Project truly has none.
        # Two windows can open the Project at the same moment.
        async with _DEFAULTS_LOCKS.setdefault(engagement_id, asyncio.Lock()):
            identities = await self._selectable(BrowserIdentity, engagement_id)
            sessions = await self._selectable(BrowserSession, engagement_id)
            if not identities and not cutover:
                identity = BrowserIdentity(
                    engagement_id=engagement_id,
                    name="Default identity",
                    description="Project-isolated browser profile",
                    is_default=True,
                    # Preserve the pre-identity Project profile instead of logging the
                    # operator out during migration. Native treats this reserved
                    # partition as the historical Project-only storage key.
                    storage_partition="browser-00000000-0000-0000-0000-000000000000",
                )
                (await self._create(identity, "browser_identity.created", "system"))
                identities = [identity]
            if not sessions and not cutover:
                session = BrowserSession(
                    engagement_id=engagement_id,
                    name="Research session",
                    identity_id=identities[0].id,
                )
                (await self._create(session, "browser_session.created", "system"))
                sessions = [session]
        await self._settle_lost_actions(engagement_id)
        return BrowserWorkspace(
            identities=identities,
            sessions=sessions,
            traffic=(
                await self.store.list_latest_entities(
                    BrowserTrafficExchange, engagement_id=engagement_id
                )
            ),
            frames=(
                await self.store.list_latest_entities(
                    BrowserWebSocketFrame, engagement_id=engagement_id
                )
            ),
            actions=(
                await self.store.list_latest_entities(
                    BrowserAction, engagement_id=engagement_id
                )
            ),
            handoffs=(
                await self.store.list_latest_entities(
                    BrowserHandoff, engagement_id=engagement_id
                )
            ),
        )

    async def _selectable(self, model: Any, engagement_id: str) -> list[Any]:
        return [
            item
            for item in await self.store.find_entities(
                model, {}, engagement_id=engagement_id
            )
            if item.metadata.get("browser_companion_version") != 1
        ]

    async def create_identity(
        self, engagement_id: str, request: BrowserIdentityCreateRequest, actor_id: str
    ) -> BrowserIdentity:
        (await self.store.get(Engagement, engagement_id))
        identity = BrowserIdentity(engagement_id=engagement_id, **request.model_dump())
        return await self._create(identity, "browser_identity.created", actor_id)

    async def create_session(
        self, engagement_id: str, request: BrowserSessionCreateRequest, actor_id: str
    ) -> BrowserSession:
        if os.environ.get("NEBULA_ONE_BROWSER_CUTOVER") == "1":
            raise BrowserWorkflowError(
                "New research sessions are created by the Core headless security runtime"
            )
        identity = await self._owned(
            BrowserIdentity, request.identity_id, engagement_id
        )
        if identity.revoked_at is not None:
            raise BrowserWorkflowError(
                "revoked browser identities cannot start sessions"
            )
        session = BrowserSession(engagement_id=engagement_id, **request.model_dump())
        return await self._create(session, "browser_session.created", actor_id)

    async def sync_session(
        self, session_id: str, request: BrowserSessionSyncRequest
    ) -> BrowserSession:
        session = await self.store.get(BrowserSession, session_id)
        if session.status != BrowserSessionStatus.ACTIVE:
            raise BrowserWorkflowError(
                "only active browser sessions can synchronize tabs"
            )
        candidate = session.model_copy(
            update={"tabs": request.tabs, "active_tab_id": request.active_tab_id}
        )
        BrowserSession.model_validate(candidate.model_dump())
        updated, _ = await self.store.update_with_operation_event(
            BrowserSession,
            session.id,
            {
                "tabs": request.tabs,
                "active_tab_id": request.active_tab_id,
                "device_owner": request.device_owner,
                "last_seen_at": utc_now(),
            },
            expected_revision=request.expected_revision,
            operation_id=session.id,
            operation_kind="browser_session",
            engagement_id=session.engagement_id,
            event_type="browser_session.tabs_synced",
            event_payload={
                "tab_count": len(request.tabs),
                "active_tab_id": request.active_tab_id,
            },
            actor_id=request.device_owner,
        )
        return updated

    async def update_capture_settings(
        self, session_id: str, request: BrowserCaptureSettingsRequest, actor_id: str
    ) -> BrowserSession:
        session = await self.store.get(BrowserSession, session_id)
        if request.proxy_enabled and not request.trust_acknowledged:
            raise BrowserWorkflowError(
                "enabling the capture proxy requires explicit Project CA trust acknowledgement"
            )
        if request.interception_enabled and not request.proxy_enabled:
            raise BrowserWorkflowError("interception requires an enabled capture proxy")
        if request.upstream_proxy_enabled and not request.upstream_proxy_url:
            raise BrowserWorkflowError(
                "an enabled upstream proxy requires an explicit URL"
            )
        upstream_url = (
            request.upstream_proxy_url if request.upstream_proxy_enabled else None
        )
        upstream_credential_ref = (
            request.upstream_proxy_credential_ref
            if request.upstream_proxy_enabled
            else None
        )
        trust_acknowledged = request.proxy_enabled and request.trust_acknowledged
        candidate = session.model_copy(
            update={
                "capture_mode": request.capture_mode,
                "proxy_enabled": request.proxy_enabled,
                "proxy_trust_acknowledged": trust_acknowledged,
                "interception_enabled": request.interception_enabled,
                "upstream_proxy_enabled": request.upstream_proxy_enabled,
                "upstream_proxy_url": upstream_url,
                "upstream_proxy_credential_ref": upstream_credential_ref,
            }
        )
        BrowserSession.model_validate(candidate.model_dump())
        updated, _ = await self.store.update_with_operation_event(
            BrowserSession,
            session.id,
            {
                "capture_mode": request.capture_mode,
                "proxy_enabled": request.proxy_enabled,
                "proxy_trust_acknowledged": trust_acknowledged,
                "interception_enabled": request.interception_enabled,
                "upstream_proxy_enabled": request.upstream_proxy_enabled,
                "upstream_proxy_url": upstream_url,
                "upstream_proxy_credential_ref": upstream_credential_ref,
            },
            expected_revision=request.expected_revision,
            operation_id=session.id,
            operation_kind="browser_session",
            engagement_id=session.engagement_id,
            event_type="browser_session.capture_settings_changed",
            event_payload={
                "capture_mode": request.capture_mode.value,
                "proxy_enabled": request.proxy_enabled,
                "proxy_trust_acknowledged": trust_acknowledged,
                "interception_enabled": request.interception_enabled,
                "upstream_proxy_enabled": request.upstream_proxy_enabled,
                "upstream_proxy_configured": bool(
                    request.upstream_proxy_enabled and request.upstream_proxy_url
                ),
            },
            actor_id=actor_id,
        )
        return updated

    async def upload_body_artifact(
        self,
        session_id: str,
        request: BrowserBodyArtifactUploadRequest,
        actor_id: str,
    ) -> Artifact:
        if self.artifact_store is None:
            raise BrowserWorkflowError(
                "browser body artifacts require an artifact store"
            )
        session = await self.store.get(BrowserSession, session_id)
        if session.status != BrowserSessionStatus.ACTIVE:
            raise BrowserWorkflowError(
                "body artifacts require an active browser session"
            )
        if session.capture_mode != BrowserCaptureMode.BODIES:
            raise BrowserWorkflowError(
                "body artifacts require explicit body capture mode"
            )
        try:
            data = base64.b64decode(request.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise BrowserWorkflowError(
                "body artifact content must be valid base64"
            ) from exc
        redacted = redact_browser_body(
            data, request.media_type, truncated=request.truncated
        )
        stored = self.artifact_store.put_bytes_with_status(
            redacted,
            engagement_id=session.engagement_id,
            filename=request.filename,
            media_type=(request.media_type or "text/plain")
            .partition(";")[0]
            .strip()
            .lower(),
            source="security-browser-body",
            metadata={
                "browser_session_id": session.id,
                "capture_direction": request.direction,
                "capture_version": "browser-body-v1",
                "redacted": True,
                "truncated": request.truncated,
            },
        )
        artifact = stored.artifact.model_copy(update={"redacted": True})
        try:
            (
                await self.store.create_with_operation_event(
                    artifact,
                    operation_id=artifact.id,
                    operation_kind="artifact",
                    engagement_id=session.engagement_id,
                    event_type="browser_body_artifact.created",
                    event_payload={
                        "session_id": session.id,
                        "direction": request.direction,
                        "sha256": artifact.sha256,
                        "size": artifact.size,
                    },
                    actor_id=actor_id,
                    idempotency_key=f"create:{artifact.id}",
                )
            )
        except Exception:
            self.artifact_store.discard_new_blob(stored)
            raise
        return artifact

    async def record_traffic(
        self, session_id: str, request: BrowserTrafficRecordRequest, actor_id: str
    ) -> BrowserTrafficExchange:
        session = await self.store.get(BrowserSession, session_id)
        self._require_agent_security_runtime(session)
        if session.status != BrowserSessionStatus.ACTIVE:
            raise BrowserWorkflowError(
                "traffic can be recorded only for an active browser session"
            )
        if request.tab_id not in {tab.id for tab in session.tabs}:
            raise BrowserWorkflowError(
                "traffic tab does not belong to the browser session"
            )
        scope = await self._scope(session.engagement_id)
        scope_state: Literal["in_scope", "out_of_scope", "inactive", "unconfigured"] = (
            "in_scope"
        )
        if request.blocked:
            # A native fail-closed event is still durable evidence of the
            # attempted target. Preserve it even when the target itself is
            # outside the policy; ordinary traffic continues to require an
            # in-scope decision below.
            try:
                self._require_in_scope(
                    scope, request.url, "browser.capture", RiskClass.PASSIVE
                )
            except (
                BrowserWorkflowError
            ):  # diagnostic-expected: durable block evidence records out-of-scope state
                scope_state = "out_of_scope"
        else:
            self._require_in_scope(
                scope, request.url, "browser.capture", RiskClass.PASSIVE
            )
        if session.capture_mode != BrowserCaptureMode.BODIES and (
            request.request_body_artifact_id or request.response_body_artifact_id
        ):
            raise BrowserWorkflowError(
                "body artifacts require explicit body capture mode"
            )
        for artifact_id in (
            request.request_body_artifact_id,
            request.response_body_artifact_id,
        ):
            if artifact_id is None:
                continue
            artifact = await self.store.get(Artifact, artifact_id)
            if (
                artifact.engagement_id != session.engagement_id
                or artifact.metadata.get("browser_session_id") != session.id
                or artifact.metadata.get("redacted") is not True
            ):
                raise BrowserWorkflowError(
                    "browser traffic may reference only redacted body artifacts from this session"
                )
        exchange = BrowserTrafficExchange(
            engagement_id=session.engagement_id,
            session_id=session.id,
            tab_id=request.tab_id,
            identity_id=session.identity_id,
            scope_state=scope_state,
            scope_policy_id=scope.id,
            scope_policy_revision=scope.revision,
            request_headers=redact_browser_headers(request.request_headers),
            response_headers=redact_browser_headers(request.response_headers),
            request_header_lines=[
                (name, redact_browser_headers({name: value})[name])
                for name, value in (
                    request.request_header_lines
                    or list(request.request_headers.items())
                )
            ],
            response_header_lines=[
                (name, redact_browser_headers({name: value})[name])
                for name, value in (
                    request.response_header_lines
                    or list(request.response_headers.items())
                )
            ],
            http2_pseudo_headers=[
                (name, redact_browser_headers({name: value})[name])
                for name, value in request.http2_pseudo_headers
            ],
            **request.model_dump(
                exclude={
                    "tab_id",
                    "request_headers",
                    "response_headers",
                    "request_header_lines",
                    "response_header_lines",
                    "http2_pseudo_headers",
                }
            ),
        )
        created = await self._create(exchange, "browser_traffic.recorded", actor_id)
        # Keep Target authoritative without making the native worker duplicate
        # site-map writes. A blocked/out-of-scope exchange remains traffic
        # evidence but is deliberately excluded from the in-scope map.
        from .browser_research import BrowserResearchService

        try:
            await BrowserResearchService(
                self.store, self, self.artifact_store
            ).record_exchange(created, actor_id)
        except Exception as exc:
            # The exchange is saved, so this request succeeded; reporting a
            # failure would invite a duplicate. The next one maps the URL.
            record_caught_exception(
                "capture",
                "capture.site_map.update_failed",
                "Captured traffic was saved, but the site map was not updated.",
                exc,
                stage="site-map",
                metadata={"entity_id": created.id, "kind": created.entity_kind},
            )
        return created

    async def record_websocket_frame(
        self,
        session_id: str,
        request: BrowserWebSocketFrameRecordRequest,
        actor_id: str,
    ) -> BrowserWebSocketFrame:
        session = await self.store.get(BrowserSession, session_id)
        self._require_agent_security_runtime(session)
        exchange = await self._owned(
            BrowserTrafficExchange, request.exchange_id, session.engagement_id
        )
        if exchange.session_id != session.id or exchange.protocol != "websocket":
            raise BrowserWorkflowError(
                "WebSocket frame exchange does not belong to this browser session"
            )
        # Message content is body data. Metadata/header modes retain only its
        # digest, length, direction, and opcode.
        preview = (
            request.payload_preview
            if session.capture_mode == BrowserCaptureMode.BODIES
            else ""
        )
        frame = BrowserWebSocketFrame(
            engagement_id=session.engagement_id,
            session_id=session.id,
            exchange_id=exchange.id,
            direction=request.direction,
            opcode=request.opcode,
            payload_preview=preview,
            payload_sha256=request.payload_sha256,
            payload_bytes=request.payload_bytes,
            truncated=request.truncated or preview != request.payload_preview,
        )
        return await self._create(frame, "browser_websocket_frame.recorded", actor_id)

    async def propose_action(
        self, session_id: str, request: BrowserActionProposalRequest
    ) -> BrowserAction:
        session = await self.store.get(BrowserSession, session_id)
        if session.status != BrowserSessionStatus.ACTIVE:
            raise BrowserWorkflowError("actions require an active browser session")
        if request.tab_id not in {tab.id for tab in session.tabs}:
            raise BrowserWorkflowError(
                "action tab does not belong to the browser session"
            )
        scope = await self._scope(session.engagement_id)
        self._require_in_scope(
            scope, request.page_url, f"browser.{request.kind.value}", RiskClass.PASSIVE
        )
        if (
            request.kind
            not in {
                BrowserActionKind.NAVIGATE,
                BrowserActionKind.SCREENSHOT,
                BrowserActionKind.REPLAY,
            }
            and not request.locator
        ):
            raise BrowserWorkflowError("element actions require a semantic locator")
        if (
            len(json.dumps(request.locator)) > 4_000
            or len(json.dumps(request.arguments)) > 8_000
        ):
            raise BrowserWorkflowError(
                "browser action locator or arguments are too large"
            )
        if request.kind == BrowserActionKind.FILL:
            if set(request.arguments) != {"non_secret_text"}:
                raise BrowserWorkflowError(
                    "fill actions require only an explicit non_secret_text argument"
                )
            text = request.arguments.get("non_secret_text")
            if not isinstance(text, str) or len(text) > 4_000:
                raise BrowserWorkflowError("fill text must be a bounded string")
        if request.kind == BrowserActionKind.NAVIGATE:
            target = request.arguments.get("url")
            if not isinstance(target, str):
                raise BrowserWorkflowError("navigate actions require a URL argument")
            self._require_in_scope(scope, target, "browser.navigate", RiskClass.PASSIVE)
        if request.kind == BrowserActionKind.REPLAY:
            target = request.arguments.get("url")
            method = request.arguments.get("method")
            headers = request.arguments.get("headers", {})
            body = request.arguments.get("body", "")
            if not isinstance(target, str) or not isinstance(method, str):
                raise BrowserWorkflowError(
                    "replay actions require URL and method arguments"
                )
            if method.upper() not in {
                "GET",
                "HEAD",
                "POST",
                "PUT",
                "PATCH",
                "DELETE",
                "OPTIONS",
            }:
                raise BrowserWorkflowError("replay method is not supported")
            if not isinstance(headers, dict) or not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in headers.items()
            ):
                raise BrowserWorkflowError("replay headers must be a string map")
            if any(
                any(fragment in key.lower() for fragment in SENSITIVE_HEADER_FRAGMENTS)
                for key in headers
            ):
                raise BrowserWorkflowError(
                    "replay headers cannot contain reusable secrets"
                )
            if not isinstance(body, str) or len(body.encode("utf-8")) > 64 * 1024:
                raise BrowserWorkflowError(
                    "replay body must be a string no larger than 64 KiB"
                )
            self._require_in_scope(
                scope, target, "browser.replay", RiskClass.NETWORK_ACTION
            )
        action = BrowserAction(
            engagement_id=session.engagement_id,
            session_id=session.id,
            identity_id=session.identity_id,
            scope_policy_id=scope.id,
            scope_policy_revision=scope.revision,
            action_sha256=_action_digest(request, session, scope),
            expires_at=utc_now() + ACTION_LIFETIME,
            **request.model_dump(),
        )
        created = await self._create(
            action, "browser_action.proposed", request.proposed_by
        )
        policies = await self.store.list_entities(
            AutomationProjectPolicy,
            engagement_id=session.engagement_id,
            limit=2,
        )
        if scope.bypass_permissions or (
            policies and policies[0].approval_policy == AutomationApprovalPolicy.NEVER
        ):
            return await self.decide_action(
                created.id,
                BrowserActionDecisionRequest(
                    decision="approve",
                    expected_revision=created.revision,
                    operator_id="project-policy",
                ),
            )
        return created

    async def decide_action(
        self, action_id: str, request: BrowserActionDecisionRequest
    ) -> BrowserAction:
        action = await self.store.get(BrowserAction, action_id)
        if action.status != BrowserActionStatus.PROPOSED:
            raise BrowserWorkflowError("only proposed browser actions can be decided")
        if utc_now() >= action.expires_at:
            return await self._transition_action(
                action,
                request.expected_revision,
                BrowserActionStatus.EXPIRED,
                "browser_action.expired",
                request.operator_id,
            )
        status = (
            BrowserActionStatus.APPROVED
            if request.decision == "approve"
            else BrowserActionStatus.REJECTED
        )
        changes: dict[str, Any] = {"status": status}
        if status == BrowserActionStatus.APPROVED:
            changes.update(
                {"approved_by": request.operator_id, "approved_at": utc_now()}
            )
        updated, _ = await self.store.update_with_operation_event(
            BrowserAction,
            action.id,
            changes,
            expected_revision=request.expected_revision,
            operation_id=action.id,
            operation_kind="browser_action",
            engagement_id=action.engagement_id,
            event_type=f"browser_action.{status.value}",
            event_payload={"action_sha256": action.action_sha256},
            actor_id=request.operator_id,
        )
        return updated

    async def start_action(
        self, action_id: str, request: BrowserActionExecutionRequest
    ) -> BrowserAction:
        action = await self.store.get(BrowserAction, action_id)
        if action.status != BrowserActionStatus.APPROVED:
            raise BrowserWorkflowError("only approved browser actions can execute")
        if utc_now() >= action.expires_at:
            return await self._transition_action(
                action,
                request.expected_revision,
                BrowserActionStatus.EXPIRED,
                "browser_action.expired",
                request.device_id,
            )
        scope = await self._scope(action.engagement_id)
        if (
            scope.id != action.scope_policy_id
            or scope.revision != action.scope_policy_revision
        ):
            raise BrowserWorkflowError(
                "Project scope changed after approval; propose the action again"
            )
        self._require_in_scope(
            scope, action.page_url, f"browser.{action.kind.value}", RiskClass.PASSIVE
        )
        if action.kind == BrowserActionKind.NAVIGATE:
            target = action.arguments.get("url")
            if not isinstance(target, str):
                raise BrowserWorkflowError("approved navigate action lost its URL")
            self._require_in_scope(scope, target, "browser.navigate", RiskClass.PASSIVE)
        if action.kind == BrowserActionKind.REPLAY:
            target = action.arguments.get("url")
            if not isinstance(target, str):
                raise BrowserWorkflowError("approved replay action lost its URL")
            self._require_in_scope(
                scope, target, "browser.replay", RiskClass.NETWORK_ACTION
            )
        return await self._transition_action(
            action,
            request.expected_revision,
            BrowserActionStatus.EXECUTING,
            "browser_action.executing",
            request.device_id,
        )

    async def finish_action(
        self, action_id: str, request: BrowserActionResultRequest
    ) -> BrowserAction:
        action = await self.store.get(BrowserAction, action_id)
        for evidence_id in request.evidence_ids:
            (await self._owned(Evidence, evidence_id, action.engagement_id))
        if action.status == BrowserActionStatus.EXECUTING:
            try:
                return await self._save_action_result(
                    action, request, request.expected_revision
                )
            except ConflictError:
                # diagnostic-expected: the wait for this result may have ended
                # just now; anything else is raised again.
                action = await self.store.get(BrowserAction, action_id)
                if not self._result_unknown(action):
                    raise
        if not self._result_unknown(action):
            raise BrowserWorkflowError("only executing browser actions can finish")
        if request.result.get("result_unknown") is True:
            return action
        # The desktop still holds the revision it started the action with.
        return await self._save_action_result(action, request, action.revision)

    @staticmethod
    def _result_unknown(action: BrowserAction) -> bool:
        return (
            action.status == BrowserActionStatus.FAILED
            and action.result.get("result_unknown") is True
        )

    async def _settle_lost_actions(self, engagement_id: str) -> None:
        """Fail started actions whose desktop never reported a result.

        The desktop that ran one may have closed its tab or reloaded, so its
        effect is unknown rather than absent. Nothing else changes an executing
        action, so its last update is when it started.
        """

        for action in await self.store.find_entities(
            BrowserAction,
            {"status": BrowserActionStatus.EXECUTING.value},
            engagement_id=engagement_id,
        ):
            if utc_now() < action.updated_at + ACTION_RESULT_WAIT:
                continue
            try:
                await self._save_action_result(
                    action,
                    BrowserActionResultRequest(
                        expected_revision=action.revision,
                        device_id="system",
                        state="failed",
                        result={"result_unknown": True},
                        error=UNKNOWN_ACTION_RESULT,
                    ),
                    action.revision,
                )
            except ConflictError:
                # diagnostic-expected: its result was saved meanwhile.
                continue

    async def _save_action_result(
        self, action: BrowserAction, request: BrowserActionResultRequest, revision: int
    ) -> BrowserAction:
        status = (
            BrowserActionStatus.COMPLETE
            if request.state == "complete"
            else BrowserActionStatus.FAILED
        )
        changes = {
            "status": status,
            "completed_at": utc_now(),
            "result": request.result,
            "evidence_ids": request.evidence_ids,
            "error": request.error,
        }
        updated, _ = await self.store.update_with_operation_event(
            BrowserAction,
            action.id,
            changes,
            expected_revision=revision,
            operation_id=action.id,
            operation_kind="browser_action",
            engagement_id=action.engagement_id,
            event_type=f"browser_action.{status.value}",
            event_payload={"evidence_ids": request.evidence_ids},
            actor_id=request.device_id,
        )
        return updated

    async def create_handoff(
        self, session_id: str, request: BrowserHandoffCreateRequest
    ) -> BrowserHandoff:
        session = await self.store.get(BrowserSession, session_id)
        if session.status != BrowserSessionStatus.ACTIVE:
            raise BrowserWorkflowError("handoffs require an active browser session")
        if request.command == "navigate" and request.url:
            self._require_in_scope(
                (await self._scope(session.engagement_id)),
                request.url,
                "browser.navigate",
                RiskClass.PASSIVE,
            )
        if request.command == "focus_tab" and request.tab_id not in {
            tab.id for tab in session.tabs
        }:
            raise BrowserWorkflowError(
                "handoff tab does not belong to the browser session"
            )
        handoff = BrowserHandoff(
            engagement_id=session.engagement_id,
            session_id=session.id,
            expires_at=utc_now() + HANDOFF_LIFETIME,
            **request.model_dump(),
        )
        return await self._create(
            handoff, "browser_handoff.queued", request.requested_by_device_id
        )

    async def claim_handoff(
        self, handoff_id: str, request: BrowserHandoffClaimRequest
    ) -> BrowserHandoff:
        handoff = await self.store.get(BrowserHandoff, handoff_id)
        if handoff.status != BrowserHandoffStatus.QUEUED:
            raise BrowserWorkflowError("only queued browser handoffs can be claimed")
        if utc_now() >= handoff.expires_at:
            return await self._transition_handoff(
                handoff,
                request.expected_revision,
                BrowserHandoffStatus.EXPIRED,
                request.desktop_device_id,
            )
        updated, _ = await self.store.update_with_operation_event(
            BrowserHandoff,
            handoff.id,
            {
                "status": BrowserHandoffStatus.CLAIMED,
                "claimed_by_device_id": request.desktop_device_id,
                "claimed_at": utc_now(),
            },
            expected_revision=request.expected_revision,
            operation_id=handoff.id,
            operation_kind="browser_handoff",
            engagement_id=handoff.engagement_id,
            event_type="browser_handoff.claimed",
            event_payload={},
            actor_id=request.desktop_device_id,
        )
        return updated

    async def finish_handoff(
        self, handoff_id: str, request: BrowserHandoffResultRequest
    ) -> BrowserHandoff:
        handoff = await self.store.get(BrowserHandoff, handoff_id)
        if (
            handoff.status != BrowserHandoffStatus.CLAIMED
            or handoff.claimed_by_device_id != request.desktop_device_id
        ):
            raise BrowserWorkflowError("handoff is not claimed by this desktop")
        status = (
            BrowserHandoffStatus.COMPLETE
            if request.state == "complete"
            else BrowserHandoffStatus.FAILED
        )
        updated, _ = await self.store.update_with_operation_event(
            BrowserHandoff,
            handoff.id,
            {"status": status, "completed_at": utc_now(), "error": request.error},
            expected_revision=request.expected_revision,
            operation_id=handoff.id,
            operation_kind="browser_handoff",
            engagement_id=handoff.engagement_id,
            event_type=f"browser_handoff.{status.value}",
            event_payload={},
            actor_id=request.desktop_device_id,
        )
        return updated

    async def _scope(self, engagement_id: str) -> ScopePolicy:
        engagement = await self.store.get(Engagement, engagement_id)
        if not engagement.scope_policy_id:
            raise BrowserWorkflowError("Project scope is not configured")
        scope = await self.store.get(ScopePolicy, engagement.scope_policy_id)
        if scope.engagement_id != engagement_id:
            raise BrowserWorkflowError("Project scope ownership is invalid")
        from .execution_policy import effective_scope

        return await effective_scope(self.store, engagement_id, scope)

    def _require_in_scope(
        self,
        scope: ScopePolicy,
        target: str,
        action: str,
        risk: RiskClass,
        *,
        native_scope_authority: bool = False,
    ) -> None:
        decision = self.policy.evaluate(
            scope,
            PolicyRequest(
                tool_name="security_browser",
                risk_class=risk,
                network_access=True,
                target=target,
                action=action,
                native_scope_authority=native_scope_authority,
            ),
        )
        if decision.effect == PolicyEffect.DENY:
            raise BrowserWorkflowError(decision.reason)

    async def _owned(self, model: type[Any], entity_id: str, engagement_id: str) -> Any:
        entity = await self.store.get(model, entity_id)
        if getattr(entity, "engagement_id", None) != engagement_id:
            raise BrowserWorkflowError("browser entity belongs to another Project")
        return entity

    async def _create(self, entity: Any, event_type: str, actor_id: str) -> Any:
        created, _ = await self.store.create_with_operation_event(
            entity,
            operation_id=entity.id,
            operation_kind=entity.entity_kind,
            engagement_id=entity.engagement_id,
            event_type=event_type,
            event_payload={"entity_id": entity.id},
            actor_id=actor_id,
            idempotency_key=f"create:{entity.id}",
        )
        return created

    async def _transition_action(
        self,
        action: BrowserAction,
        revision: int,
        status: BrowserActionStatus,
        event_type: str,
        actor_id: str,
    ) -> BrowserAction:
        updated, _ = await self.store.update_with_operation_event(
            BrowserAction,
            action.id,
            {"status": status},
            expected_revision=revision,
            operation_id=action.id,
            operation_kind="browser_action",
            engagement_id=action.engagement_id,
            event_type=event_type,
            event_payload={"action_sha256": action.action_sha256},
            actor_id=actor_id,
        )
        return updated

    async def _transition_handoff(
        self,
        handoff: BrowserHandoff,
        revision: int,
        status: BrowserHandoffStatus,
        actor_id: str,
    ) -> BrowserHandoff:
        updated, _ = await self.store.update_with_operation_event(
            BrowserHandoff,
            handoff.id,
            {"status": status},
            expected_revision=revision,
            operation_id=handoff.id,
            operation_kind="browser_handoff",
            engagement_id=handoff.engagement_id,
            event_type=f"browser_handoff.{status.value}",
            event_payload={},
            actor_id=actor_id,
        )
        return updated


__all__ = [
    name
    for name in globals()
    if name.startswith("Browser") or name == "redact_browser_headers"
]
