"""Typed, UI-independent domain contracts for Nebula 3.

The relational store is authoritative.  These models are the stable boundary used
by the API, providers, policy engine, importers, and future GUI clients.
"""

from __future__ import annotations

from .diagnostics import record_caught_exception

import ipaddress
import json
import re
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    StringConstraints,
    WrapValidator,
    field_validator,
    model_validator,
)


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""

    return datetime.now(timezone.utc)


class StringEnum(str, Enum):
    """A string-valued enum with stable JSON serialization."""


class ResourceKind(StringEnum):
    """Stable, UI-independent names for resources that can cross surfaces."""

    PROJECT = "project"
    CONVERSATION = "conversation"
    NOTE = "note"
    SOURCE = "source"
    LIBRARY_ITEM = "library_item"
    WORKSPACE_FILE = "workspace_file"
    ASSET = "asset"
    EVIDENCE = "evidence"
    FINDING = "finding"
    REPORT = "report"
    TERMINAL_SESSION = "terminal_session"
    TERMINAL_COMMAND = "terminal_command"
    BROWSER_SESSION = "browser_session"
    BROWSER_TAB = "browser_tab"
    BROWSER_EXCHANGE = "browser_exchange"
    MISSION = "mission"
    EXECUTION = "execution"
    APPROVAL = "approval"
    RECEIPT = "receipt"
    ARTIFACT = "artifact"


class ResourceRef(BaseModel):
    """Canonical identity passed between Core, UI, devices, and durable records."""

    model_config = ConfigDict(extra="forbid")

    project_id: str | None = Field(default=None, max_length=200)
    kind: ResourceKind
    id: str = Field(min_length=1, max_length=4096)
    revision: int | None = Field(default=None, ge=1)


class ResourceResolution(BaseModel):
    """Result of validating a canonical resource reference."""

    ref: ResourceRef
    label: str
    state: Literal["available", "deleted", "inaccessible", "wrong_project"]
    actual_project_id: str | None = None


class RelationPredicate(StringEnum):
    AFFECTS = "affects"
    SUPPORTS = "supports"
    INCLUDES = "includes"
    REFERENCES = "references"
    PRODUCED_BY = "produced_by"
    DERIVED_FROM = "derived_from"


class ResourceRelation(BaseModel):
    """One authoritative, revision-aware edge between two project resources."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()), max_length=200)
    project_id: str = Field(max_length=200)
    source: ResourceRef
    predicate: RelationPredicate
    target: ResourceRef
    attribution: str | None = Field(default=None, max_length=200)
    provenance: dict[str, Any] = Field(default_factory=dict)
    revision: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def endpoints_belong_to_relation_project(self) -> "ResourceRelation":
        if self.source.project_id != self.project_id:
            raise ValueError("relation source must belong to the relation project")
        if self.target.project_id != self.project_id:
            raise ValueError("relation target must belong to the relation project")
        if self.source.kind == self.target.kind and self.source.id == self.target.id:
            raise ValueError("resource relations cannot be self-referential")
        return self


class ResourceRelationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: ResourceRef
    predicate: RelationPredicate
    target: ResourceRef
    attribution: str | None = Field(default=None, max_length=200)
    provenance: dict[str, Any] = Field(default_factory=dict)


class ResourceRelationSet(BaseModel):
    """Atomic desired-edge reconciliation for one source and predicate."""

    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(max_length=200)
    source: ResourceRef
    predicate: RelationPredicate
    targets: list[ResourceRef] = Field(default_factory=list, max_length=500)
    expected_source_revision: int | None = Field(default=None, ge=1)
    attribution: str | None = Field(default=None, max_length=200)
    provenance: dict[str, Any] = Field(default_factory=dict)


class ActionAuthority(StringEnum):
    UI = "ui"
    CORE = "core"
    DEVICE = "device"


class ActionRisk(StringEnum):
    SAFE = "safe"
    MUTATING = "mutating"
    RISKY = "risky"


class ActionConfirmationPolicy(StringEnum):
    NONE = "none"
    MUTATION = "mutation"
    ALWAYS = "always"


class ActionDescriptor(BaseModel):
    """One shared verb after Core capability and security resolution."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,79}$")
    accepted_resource_kinds: list[ResourceKind] = Field(min_length=1)
    result_kind: ResourceKind | None = None
    authority: ActionAuthority
    required_capabilities: list[str] = Field(default_factory=list)
    risk: ActionRisk = ActionRisk.SAFE
    confirmation_policy: ActionConfirmationPolicy = ActionConfirmationPolicy.NONE
    available: bool = True
    disabled_reason: str | None = None

    @model_validator(mode="after")
    def availability_has_a_reason(self) -> "ActionDescriptor":
        if self.available and self.disabled_reason is not None:
            raise ValueError("available actions cannot have a disabled reason")
        if not self.available and not self.disabled_reason:
            raise ValueError("unavailable actions require a disabled reason")
        return self


class ActionResolutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resources: list[ResourceRef] = Field(min_length=1, max_length=100)
    device_id: str | None = Field(default=None, max_length=200)
    device_capabilities: list[str] = Field(default_factory=list, max_length=200)


class SearchScope(StringEnum):
    ACTIVE = "active"
    ALL = "all"


class SearchResult(BaseModel):
    """One ranked, canonical omnibox result with resolved applicable actions."""

    ref: ResourceRef
    project: str
    label: str
    description: str = ""
    snippet: str = ""
    breadcrumb: str = ""
    updated_at: datetime
    score: float
    actions: list[ActionDescriptor] = Field(default_factory=list)


class SearchResponse(BaseModel):
    items: list[SearchResult]
    next_cursor: str | None = None
    partial_index: bool = False


class EngagementStatus(StringEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETE = "complete"
    ARCHIVED = "archived"


class ScopeImportStatus(StringEnum):
    GENERATING = "generating"
    READY = "ready"
    APPLIED = "applied"
    DISCARDED = "discarded"
    FAILED = "failed"


class ScopeImportClassification(StringEnum):
    ALLOWED = "allowed"
    EXCLUDED = "excluded"
    AMBIGUOUS = "ambiguous"


class ScopeImportTargetType(StringEnum):
    CIDR = "cidr"
    DOMAIN = "domain"
    URL = "url"


class RiskClass(StringEnum):
    LOCAL_READ = "local_read"
    PASSIVE = "passive"
    NETWORK_ACTION = "network_action"
    WORKSPACE_WRITE = "workspace_write"
    CREDENTIAL_USE = "credential_use"
    HIGH_IMPACT_ACTION = "high_impact_action"
    PERSISTENT_CHANGE = "persistent_change"
    DESTRUCTIVE_CHANGE = "destructive_change"
    SCOPE_CHANGE = "scope_change"


class BrowserSessionStatus(StringEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    CLOSED = "closed"


class BrowserCaptureMode(StringEnum):
    METADATA = "metadata"
    HEADERS = "headers"
    BODIES = "bodies"


class BrowserActionKind(StringEnum):
    NAVIGATE = "navigate"
    CLICK = "click"
    FILL = "fill"
    SELECT = "select"
    PRESS = "press"
    EXTRACT = "extract"
    SCREENSHOT = "screenshot"
    REPLAY = "replay"


class BrowserActionStatus(StringEnum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    EXECUTING = "executing"
    COMPLETE = "complete"
    FAILED = "failed"
    REJECTED = "rejected"
    EXPIRED = "expired"


class BrowserAutomationLeaseStatus(StringEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    REVOKED = "revoked"
    EXPIRED = "expired"
    COMPLETE = "complete"
    FAILED = "failed"


class BrowserCommandStatus(StringEnum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    COMPLETE = "complete"
    FAILED = "failed"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class BrowserHandoffStatus(StringEnum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class BrowserEngineState(StringEnum):
    READY = "ready"
    DEGRADED = "degraded"
    PREPARING = "preparing"
    UNAVAILABLE = "unavailable"


class FindingStatus(StringEnum):
    CANDIDATE = "candidate"
    VALIDATED = "validated"
    CONFIRMED = "confirmed"
    ACCEPTED_RISK = "accepted-risk"
    FALSE_POSITIVE = "false-positive"
    REMEDIATED = "remediated"
    RETEST_PASSED = "retest-passed"
    RETEST_FAILED = "retest-failed"


class Severity(StringEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class RunStatus(StringEnum):
    QUEUED = "queued"
    PLANNING = "planning"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    COMPLETE = "complete"


class RunBackend(StringEnum):
    NATIVE = "native"
    HARNESS = "harness"


class ChatBackend(StringEnum):
    PROVIDER = "provider"
    HARNESS = "harness"


class HarnessKind(StringEnum):
    CODEX_APP_SERVER = "codex_app_server"
    GROK_ACP = "grok_acp"
    CLAUDE_AGENT_SDK = "claude_agent_sdk"


PROVIDED_HARNESS_KINDS = frozenset(
    {HarnessKind.CODEX_APP_SERVER, HarnessKind.GROK_ACP, HarnessKind.CLAUDE_AGENT_SDK}
)


class HarnessConnectionMode(StringEnum):
    SPAWN = "spawn"
    ENDPOINT = "endpoint"


class HarnessTransport(StringEnum):
    STDIO = "stdio"
    UNIX = "unix"
    WEBSOCKET = "websocket"


class HarnessAuthMode(StringEnum):
    EXISTING_SESSION = "existing_session"
    SECRET_REF = "secret_ref"
    ENDPOINT_BEARER = "endpoint_bearer"


class HarnessWorkspaceAccess(StringEnum):
    NONE = "none"
    READ = "read"
    WRITE = "write"


class HarnessSessionStatus(StringEnum):
    STARTING = "starting"
    IDLE = "idle"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    CLOSED = "closed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class HarnessTurnOrigin(StringEnum):
    CHAT = "chat"
    MISSION = "mission"
    ANALYSIS = "analysis"


class HarnessTurnStatus(StringEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class HarnessInteractionKind(StringEnum):
    USER_INPUT = "user_input"
    MCP_ELICITATION = "mcp_elicitation"


class HarnessInteractionStatus(StringEnum):
    PENDING = "pending"
    ANSWERED = "answered"
    DECLINED = "declined"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class McpTransport(StringEnum):
    STDIO = "stdio"
    STREAMABLE_HTTP = "streamable_http"
    BUILTIN = "builtin"


class McpAuthMode(StringEnum):
    NONE = "none"
    BEARER = "bearer"
    HEADERS = "headers"


class McpApprovalMode(StringEnum):
    RISK_BASED = "risk_based"
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class McpCwdPolicy(StringEnum):
    WORKSPACE = "workspace"
    FIXED = "fixed"


class TaskStatus(StringEnum):
    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    FAILED = "failed"
    COMPLETE = "complete"


class ToolCallStatus(StringEnum):
    PROPOSED = "proposed"
    WAITING_APPROVAL = "waiting_approval"
    APPROVED = "approved"
    RUNNING = "running"
    DENIED = "denied"
    CANCELLED = "cancelled"
    FAILED = "failed"
    COMPLETE = "complete"


class ToolCallOrigin(StringEnum):
    MISSION = "mission"
    CHAT = "chat"


class ApprovalStatus(StringEnum):
    PENDING = "pending"
    APPROVED = "approved"
    EDITED = "edited"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class ProviderVerificationStatus(StringEnum):
    VERIFIED = "verified"
    FAILED = "failed"


class RunnerRuntime(StringEnum):
    PODMAN = "podman"
    DOCKER = "docker"


class RunnerIsolation(StringEnum):
    ROOTLESS = "rootless"
    PODMAN_MACHINE = "podman_machine"
    DOCKER_DESKTOP_VM = "docker_desktop_vm"


class ReportStatus(StringEnum):
    DRAFT = "draft"
    REVIEW = "review"
    FINAL = "final"


class OperatorExecutionStatus(StringEnum):
    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    DENIED = "denied"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class ExecutionNetworkMode(StringEnum):
    NONE = "none"
    SCOPED = "scoped"
    UNRESTRICTED = "unrestricted"


class AutomationApprovalPolicy(StringEnum):
    """When a project command requires an operator decision."""

    ALWAYS = "always"
    ON_BOUNDARY = "on_boundary"
    NEVER = "never"


class AutomationNetworkMode(StringEnum):
    """Network boundary requested by the general command primitive."""

    HOST = "host"

    NONE = "none"
    PROJECT_SCOPE = "project_scope"


class AutomationSessionStatus(StringEnum):
    STARTING = "starting"
    READY = "ready"
    CLOSING = "closing"
    CLOSED = "closed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class CommandExecutionStatus(StringEnum):
    WAITING_APPROVAL = "waiting_approval"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class ExecutionOriginKind(StringEnum):
    ASSISTANT_MESSAGE = "assistant_message"
    RERUN = "rerun"
    SELECTION = "selection"


class GeneratedDraftStatus(StringEnum):
    GENERATING = "generating"
    READY = "ready"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    FAILED = "failed"


class ReportRenderStatus(StringEnum):
    QUEUED = "queued"
    RENDERING = "rendering"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class EngagementExportStatus(StringEnum):
    QUEUED = "queued"
    EXPORTING = "exporting"
    READY = "ready"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # A ready bundle whose file was removed when a newer one finished.
    REPLACED = "replaced"


class CorrelationMethod(StringEnum):
    PURL = "purl"
    CPE = "cpe"
    SCANNER_CVE = "scanner_cve"
    FUZZY_BANNER = "fuzzy_banner"


class CorrelationStatus(StringEnum):
    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    NOT_AFFECTED = "not_affected"


# ``NebulaModel`` trims every string. Text whose edge whitespace is data (a
# password, a request body, source code) opts out field by field.
ExactStr = Annotated[str, StringConstraints(strip_whitespace=False)]
ExactSecret = Annotated[
    SecretStr,
    # StringConstraints does not apply to a SecretStr passed in as one.
    WrapValidator(
        lambda value, handler: (
            SecretStr(value) if isinstance(value, str) else handler(value)
        )
    ),
]


class NebulaModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
        populate_by_name=True,
        protected_namespaces=(),
        str_strip_whitespace=True,
    )


class Entity(NebulaModel):
    """Common persisted-entity fields with optimistic revision support."""

    entity_kind: ClassVar[str]
    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=200)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    revision: int = Field(default=1, ge=1)
    # Keys a newer release stored that this release does not define, set
    # aside by ``stored_entities.decode_stored`` and restored on rewrite.
    _stored_unknown: tuple[Any, ...] = PrivateAttr(default=())

    @field_validator("created_at", "updated_at")
    @classmethod
    def timestamps_must_be_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must include a timezone")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def updated_after_creation(self) -> "Entity":
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot be earlier than created_at")
        return self


class MissionGrant(NebulaModel):
    risk_classes: list[RiskClass]
    tool_names: list[str] = Field(default_factory=list)
    targets: list[str] = Field(default_factory=list)
    granted_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    granted_by: str = Field(min_length=1)

    @field_validator("granted_at", "expires_at")
    @classmethod
    def expiry_must_be_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("grant timestamps must include a timezone")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def expiry_after_grant(self) -> "MissionGrant":
        if self.expires_at <= self.granted_at:
            raise ValueError("expires_at must be later than granted_at")
        return self

    def authority(
        self,
    ) -> tuple[frozenset[RiskClass], frozenset[str], frozenset[str], datetime]:
        """What this grant permits, apart from who granted it and when.

        Order and repeats within each list permit nothing different.
        """

        return (
            frozenset(self.risk_classes),
            frozenset(self.tool_names),
            frozenset(self.targets),
            self.expires_at,
        )


class ScopePolicy(Entity):
    entity_kind: ClassVar[str] = "scope_policies"
    engagement_id: str
    allowed_cidrs: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)
    allowed_urls: list[str] = Field(default_factory=list)
    allowed_ports: list[int] = Field(default_factory=list)
    allow_all_targets: bool = False
    # Explicit opt-in. Existing all-target scopes do not silently gain this mode.
    bypass_permissions: bool = False
    not_before: datetime | None = None
    not_after: datetime | None = None
    prohibited_actions: list[str] = Field(default_factory=list)
    local_only: bool = False
    # Opt-in: send redacted operator messages and tool names to Jev (TypeSafe)
    # for next-turn tool suggestions. Ignored while local_only is set.
    tool_suggestions: bool = False
    # Tools from connected sources (MCP and other non-standard sources) are
    # searched and loaded on demand instead of sent with every request.
    on_demand_tools: bool = True
    # Opt-in: let the agent query the local metasearch runtime for background
    # research. Ignored while local_only is set. Never used against a target.
    web_search: bool = False
    # Opt-in: permit search queries that name an in-scope host, IP or CIDR.
    # Disclosing the client's scoped targets to upstream engines is the
    # operator's call, not the model's.
    web_search_discloses_scope: bool = False
    # Sourced tools the operator keeps in every request's function list, by
    # runtime name. Names that no longer resolve to a tool are simply unused.
    always_loaded_tools: list[str] = Field(default_factory=list, max_length=500)
    max_concurrency: int = Field(default=1, ge=1, le=256)
    grants: list[MissionGrant] = Field(default_factory=list)

    @field_validator("always_loaded_tools")
    @classmethod
    def normalize_always_loaded_tools(cls, values: list[str]) -> list[str]:
        normalized: set[str] = set()
        for value in values:
            name = value.strip()
            if not name:
                continue
            if len(name) > 300:
                raise ValueError(f"tool name is too long: {name[:80]}")
            normalized.add(name)
        return sorted(normalized)

    @field_validator("allowed_cidrs")
    @classmethod
    def normalize_cidrs(cls, values: list[str]) -> list[str]:
        normalized = []
        for value in values:
            normalized.append(str(ipaddress.ip_network(value, strict=False)))
        return sorted(set(normalized))

    @field_validator("allowed_domains")
    @classmethod
    def normalize_domains(cls, values: list[str]) -> list[str]:
        normalized = []
        domain_pattern = re.compile(
            r"^(?:\*\.)?(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
        )
        for value in values:
            candidate = value.strip()
            if "://" in candidate:
                parsed = urlsplit(candidate)
                if (
                    parsed.scheme.lower() not in {"http", "https"}
                    or not parsed.hostname
                    or parsed.username is not None
                    or parsed.password is not None
                    or parsed.port is not None
                    or parsed.path not in {"", "/"}
                    or parsed.query
                    or parsed.fragment
                ):
                    raise ValueError(
                        f"domain URL must contain only an HTTP(S) hostname: {value}"
                    )
                candidate = parsed.hostname
            try:
                domain = candidate.rstrip(".").encode("idna").decode("ascii").lower()
            except UnicodeError as exc:
                raise ValueError(f"invalid domain: {value}") from exc
            if not domain_pattern.fullmatch(domain):
                raise ValueError(f"invalid domain: {value}")
            normalized.append(domain)
        return sorted(set(normalized))

    @field_validator("allowed_ports")
    @classmethod
    def normalize_ports(cls, values: list[int]) -> list[int]:
        for value in values:
            if not 0 <= value <= 65535:
                raise ValueError("ports must be between 0 and 65535")
        return sorted(set(values))

    @field_validator("allowed_urls")
    @classmethod
    def normalize_urls(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            try:
                parsed = urlsplit(value)
                port = parsed.port
            except ValueError as exc:
                record_caught_exception(
                    "projects",
                    "projects.domain.caught_failure_001",
                    "A handled projects operation raised an exception.",
                    exc,
                    stage="domain",
                )
                raise ValueError(f"invalid scoped URL: {value}") from exc
            if parsed.scheme.lower() not in {"http", "https"}:
                raise ValueError("scoped URLs must use http or https")
            if not parsed.hostname:
                raise ValueError("scoped URLs require a hostname")
            if parsed.username is not None or parsed.password is not None:
                raise ValueError("scoped URLs cannot contain credentials")
            if parsed.fragment:
                raise ValueError("scoped URLs cannot contain fragments")
            if any(ord(character) < 32 for character in value):
                raise ValueError("scoped URLs cannot contain control characters")
            try:
                host = parsed.hostname.encode("idna").decode("ascii").lower()
            except UnicodeError as exc:
                record_caught_exception(
                    "projects",
                    "projects.domain.caught_failure_002",
                    "A handled projects operation raised an exception.",
                    exc,
                    stage="domain",
                )
                raise ValueError(f"invalid scoped URL hostname: {value}") from exc
            if ":" in host:
                host = f"[{host}]"
            netloc = f"{host}:{port}" if port is not None else host
            normalized.append(
                urlunsplit(
                    (
                        parsed.scheme.lower(),
                        netloc,
                        parsed.path or "/",
                        parsed.query,
                        "",
                    )
                )
            )
        return sorted(set(normalized))

    @field_validator("not_before", "not_after")
    @classmethod
    def optional_times_must_be_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("scope timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def valid_window(self) -> "ScopePolicy":
        if self.not_before and self.not_after and self.not_after <= self.not_before:
            raise ValueError("not_after must be later than not_before")
        if self.bypass_permissions and self.local_only:
            raise ValueError("permission bypass requires Local only to be off")
        return self


class FailoverRuntime(NebulaModel):
    """The runtime a chat moves to when the other harness hits its limit."""

    harness_profile_id: str | None = Field(default=None, max_length=200)
    """``None`` picks the first enabled, verified profile of this kind."""
    model: str = Field(min_length=1, max_length=500)
    reasoning_effort: str | None = Field(default=None, max_length=100)
    cyber_access_program: Literal["standard", "daybreakBlue", "daybreakRed"] | None = (
        None
    )
    subagent_model: str = Field(min_length=1, max_length=500)
    subagent_reasoning_effort: str | None = Field(default=None, max_length=20)


def _codex_failover_runtime() -> FailoverRuntime:
    return FailoverRuntime(
        model="gpt-6-sol",
        reasoning_effort="medium",
        cyber_access_program="daybreakBlue",
        subagent_model="gpt-6-sol",
        subagent_reasoning_effort="low",
    )


def _claude_failover_runtime() -> FailoverRuntime:
    return FailoverRuntime(
        model="claude-sonnet-5-5",
        reasoning_effort="medium",
        subagent_model="claude-sonnet-5-5",
        subagent_reasoning_effort="low",
    )


class HarnessFailover(NebulaModel):
    """Move a harness chat to the other harness when it hits a usage limit.

    A Codex chat that stops at a usage or rate limit continues on ``claude``,
    and a Claude chat on ``codex``. The chat stays on the harness it moved
    to (docs/design/harness-failover.md).
    """

    enabled: bool = True
    codex: FailoverRuntime = Field(default_factory=_codex_failover_runtime)
    claude: FailoverRuntime = Field(default_factory=_claude_failover_runtime)


class AssistantDefaults(NebulaModel):
    backend: ChatBackend | None = None
    provider_id: str | None = Field(default=None, max_length=200)
    harness_id: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=500)
    reasoning_effort: str | None = Field(default=None, max_length=20)
    harness_reasoning_effort: str | None = Field(default=None, max_length=100)
    harness_service_tier: str | None = Field(default=None, max_length=100)
    harness_mode: str | None = Field(default=None, max_length=100)
    mcp_server_ids: list[str] = Field(default_factory=list, max_length=64)
    mcp_context_mode: Literal["on_demand", "always_loaded"] = "on_demand"
    hook_ids: list[str] = Field(default_factory=list, max_length=64)
    allow_subagents: bool = False
    subagent_provider_id: str | None = Field(default=None, max_length=200)
    subagent_harness_profile_id: str | None = Field(default=None, max_length=200)
    subagent_model: str | None = Field(default=None, max_length=500)
    max_active_subagents: int | None = Field(default=None, ge=1, le=32)
    subagent_reasoning_effort: str | None = Field(default=None, max_length=20)
    allow_agent_messaging: bool = True
    harness_failover: HarnessFailover = Field(default_factory=HarnessFailover)


WORK_STAGE_KEY_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
MAX_WORK_STAGES = 12
MAX_STAGE_SUMMARY_LENGTH = 240


MAX_WORK_KINDS = 12
MAX_WORK_OUTCOMES = 16
MAX_WORK_CRITERIA_LENGTH = 500
MAX_WORK_OUTCOME_REASON_LENGTH = 2_000
WorkOutcomeTone = Literal["green", "red", "orange", "blue", "muted"]


def _label_text(value: str, what: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"{what} label must not be blank")
    return value


class WorkStage(NebulaModel):
    """One project-defined Work stage; the key links items, the label is shown."""

    key: str = Field(pattern=WORK_STAGE_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=60)
    flag_when_empty: bool = False
    # What must be true for an item to enter this stage; shown to agents.
    criteria: str = Field(default="", max_length=MAX_WORK_CRITERIA_LENGTH)

    @field_validator("label")
    @classmethod
    def label_must_have_text(cls, value: str) -> str:
        return _label_text(value, "stage")


class WorkKind(NebulaModel):
    """One project-defined kind of Work item, such as a track or a candidate.

    A kind may name a parent kind (its items then link to an item of that
    kind) and the first and last stage its items may use.
    """

    key: str = Field(pattern=WORK_STAGE_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=MAX_WORK_CRITERIA_LENGTH)
    parent_kind: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    first_stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    last_stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)

    @field_validator("label")
    @classmethod
    def label_must_have_text(cls, value: str) -> str:
        return _label_text(value, "kind")


class WorkOutcome(NebulaModel):
    """One project-defined way a Work item ends, such as rejected or signed.

    A final outcome closes the item at the stage it reached; a non-final one
    (for example paused) records why the item waits and keeps it open.
    """

    key: str = Field(pattern=WORK_STAGE_KEY_PATTERN)
    label: str = Field(min_length=1, max_length=60)
    final: bool = True
    tone: WorkOutcomeTone = "muted"

    @field_validator("label")
    @classmethod
    def label_must_have_text(cls, value: str) -> str:
        return _label_text(value, "outcome")


def validate_work_schema(
    stages: list[WorkStage], kinds: list[WorkKind], outcomes: list[WorkOutcome]
) -> None:
    """Refuse a Work schema whose kinds or outcomes do not fit its stages."""

    for name, keys in (
        ("stage", [stage.key for stage in stages]),
        ("kind", [kind.key for kind in kinds]),
        ("outcome", [outcome.key for outcome in outcomes]),
    ):
        if len(keys) != len(set(keys)):
            raise ValueError(f"Work {name} keys must be unique in a project")
    if (kinds or outcomes) and not stages:
        raise ValueError("Work kinds and outcomes need at least one stage")
    order = {stage.key: index for index, stage in enumerate(stages)}
    by_key = {kind.key: kind for kind in kinds}
    for kind in kinds:
        for bound in (kind.first_stage, kind.last_stage):
            if bound is not None and bound not in order:
                raise ValueError(f"Work kind {kind.key} names unknown stage {bound}")
        if (
            kind.first_stage is not None
            and kind.last_stage is not None
            and order[kind.first_stage] > order[kind.last_stage]
        ):
            raise ValueError(f"Work kind {kind.key} starts after its last stage")
        if kind.parent_kind is not None and kind.parent_kind not in by_key:
            raise ValueError(
                f"Work kind {kind.key} names unknown parent kind {kind.parent_kind}"
            )
        seen = {kind.key}
        parent = kind.parent_kind
        while parent is not None:
            if parent in seen:
                raise ValueError(f"Work kind {kind.key} is its own ancestor")
            seen.add(parent)
            parent = by_key[parent].parent_kind


class GoalCoordinationGroup(BaseModel):
    id: str
    session_ids: list[str] = Field(min_length=2, max_length=50)


class Engagement(Entity):
    entity_kind: ClassVar[str] = "engagements"
    name: str = Field(min_length=1, max_length=300)
    description: str = ""
    status: EngagementStatus = EngagementStatus.DRAFT
    scope_policy_id: str | None = None
    client_name: str | None = None
    owner_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    work_enabled: bool = True
    work_stages: list[WorkStage] = Field(
        default_factory=list, max_length=MAX_WORK_STAGES
    )
    # Kinds and outcomes belong to the same schema as work_stages: a
    # sub-project without its own stages inherits all three from one ancestor.
    work_kinds: list[WorkKind] = Field(default_factory=list, max_length=MAX_WORK_KINDS)
    work_outcomes: list[WorkOutcome] = Field(
        default_factory=list, max_length=MAX_WORK_OUTCOMES
    )
    butler_stage_summaries: dict[str, str] = Field(
        default_factory=dict, max_length=MAX_WORK_STAGES
    )
    parent_engagement_id: str | None = None
    workspace_path: str | None = Field(default=None, max_length=4096)
    assistant_defaults: AssistantDefaults = Field(default_factory=AssistantDefaults)
    goal_coordination: list[GoalCoordinationGroup] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("workspace_path")
    @classmethod
    def workspace_path_must_be_absolute(cls, value: str | None) -> str | None:
        if value is None:
            return None
        candidate = Path(value).expanduser()
        if not candidate.is_absolute() or candidate == Path("/"):
            raise ValueError("workspace_path must be an absolute non-root folder")
        return str(candidate)

    @field_validator("work_stages")
    @classmethod
    def work_stage_keys_must_be_unique(cls, value: list[WorkStage]) -> list[WorkStage]:
        keys = [stage.key for stage in value]
        if len(keys) != len(set(keys)):
            raise ValueError("Work stage keys must be unique in a project")
        return value


class WorkItem(Entity):
    """A project-scoped task; chat goals and runs remain independent records."""

    entity_kind: ClassVar[str] = "work_items"
    engagement_id: str
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=20_000)
    status: Literal["backlog", "ready", "in_progress", "blocked", "review", "done"] = (
        "backlog"
    )
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    assignee_session_id: str | None = Field(default=None, max_length=200)
    source_kind: Literal["chat", "mission", "manual", "import"] = "manual"
    source_id: str | None = Field(default=None, max_length=200)
    stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    last_update_at: datetime | None = None
    # Project-defined kind (WorkKind.key) and the item it belongs under.
    kind: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    parent_item_id: str | None = Field(default=None, max_length=200)
    # Project-defined outcome (WorkOutcome.key). A final outcome closes the
    # item at its stage; the stage itself never changes when it closes.
    outcome: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    outcome_reason: str | None = Field(
        default=None, max_length=MAX_WORK_OUTCOME_REASON_LENGTH
    )


class WorkUpdate(Entity):
    """Append-only progress, blocker, or status update with source attribution."""

    entity_kind: ClassVar[str] = "work_updates"
    engagement_id: str
    item_id: str
    summary: str = Field(min_length=1, max_length=4_000)
    next_step: str | None = Field(default=None, max_length=2_000)
    blocker: str | None = Field(default=None, max_length=2_000)
    status: Literal["backlog", "ready", "in_progress", "blocked", "review", "done"]
    stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    effective_stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    actor_kind: Literal["operator", "agent", "import"]
    actor_id: str = Field(min_length=1, max_length=200)
    source_session_id: str | None = Field(default=None, max_length=200)
    source_engagement_id: str | None = Field(default=None, max_length=200)
    source_turn_id: str | None = Field(default=None, max_length=200)
    source_run_id: str | None = Field(default=None, max_length=200)
    # Stage and outcome history. Set on updates written since outcomes
    # existed; an older update leaves them empty.
    previous_stage: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    outcome: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    previous_outcome: str | None = Field(default=None, pattern=WORK_STAGE_KEY_PATTERN)
    outcome_reason: str | None = Field(
        default=None, max_length=MAX_WORK_OUTCOME_REASON_LENGTH
    )


class AutomationProjectPolicy(Entity):
    """Project-wide policy for the fixed automation command runtime."""

    entity_kind: ClassVar[str] = "automation_policies"
    execution_mode: Literal["docker", "host"] = "docker"
    host_access_acknowledged: bool = False
    engagement_id: str
    # New projects run commands without approval prompts; a project can still
    # choose on_boundary or always in its execution policy.
    approval_policy: AutomationApprovalPolicy = AutomationApprovalPolicy.NEVER
    # Narrow project opt-in for the visible browser and Security Tools MCP only.
    # Command, mission, and other approval policies remain independent.
    browser_security_allow_all: bool = False
    network_enabled: bool = True
    runner_profile_id: str | None = Field(default=None, max_length=200)
    vpn_profile_id: str | None = Field(default=None, max_length=200)
    max_timeout_ms: int = Field(default=300_000, ge=1_000, le=86_400_000)
    metadata: dict[str, Any] = Field(default_factory=dict)

    # Project creation explicitly saves Host with pending consent. A missing
    # policy on a legacy project retains the historical Docker fallback.


class NotebookRun(Entity):
    """Durable cell execution; output is stored in the run event ledger."""

    entity_kind: ClassVar[str] = "notebook_runs"
    engagement_id: str
    notebook_path: str = Field(min_length=1, max_length=4096)
    cell_id: str = Field(min_length=1, max_length=200)
    source_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    execution_mode: Literal["docker", "host"]
    status: Literal["queued", "running", "succeeded", "failed", "interrupted"] = (
        "queued"
    )
    started_at: datetime | None = None
    completed_at: datetime | None = None
    detail: str = Field(default="", max_length=2000)


class ToolSuggestionTest(NebulaModel):
    """Outcome of the fixed-sample connection test; never contains project data."""

    tested_at: datetime
    ok: bool
    latency_ms: int | None = Field(default=None, ge=0)
    model: str | None = Field(default=None, max_length=120)
    error: str | None = Field(default=None, max_length=500)


class ToolSuggestionSettings(Entity):
    """Nebula-wide TypeSafe (Jev) key reference; projects opt in via ScopePolicy."""

    entity_kind: ClassVar[str] = "tool_suggestion_settings"
    secret_ref: str | None = None
    last_test: ToolSuggestionTest | None = None

    @field_validator("secret_ref")
    @classmethod
    def secret_is_core_managed(cls, value: str | None) -> str | None:
        # env: is resolved by name at call time and is never stored here.
        if value is not None and not re.fullmatch(
            r"(?:vault|session):[0-9a-f]{32}", value
        ):
            raise ValueError("secret_ref must use vault:ID or session:ID")
        return value


class ButlerVoiceSettings(Entity):
    entity_kind: ClassVar[str] = "butler_voice_settings"
    auto_pause_seconds: Literal[10, 20, 30, 60] = 20


class WebSearchEngine(StringEnum):
    DUCKDUCKGO = "duckduckgo"
    BRAVE = "brave"
    WIKIPEDIA = "wikipedia"
    STACKEXCHANGE = "stackexchange"
    GITHUB = "github"


class WebSearchRuntimeState(StringEnum):
    ABSENT = "absent"
    STOPPED = "stopped"
    STARTING = "starting"
    READY = "ready"
    FAILED = "failed"


class WebSearchTest(NebulaModel):
    """Outcome of the fixed-sample search test; never contains project data."""

    tested_at: datetime
    ok: bool
    latency_ms: int | None = Field(default=None, ge=0)
    engines_answered: list[str] = Field(default_factory=list, max_length=32)
    error: str | None = Field(default=None, max_length=500)


class WebSearchSettings(Entity):
    """Nebula-wide local search runtime; projects opt in via ScopePolicy.

    The runtime is a loopback-bound metasearch container owned by this host.
    It holds no account and no key, so nothing here is secret. Queries still
    reach upstream engines, which is why ``cloud_transfer`` stays set on the
    tool and ``local_only`` projects keep denying it.
    """

    entity_kind: ClassVar[str] = "web_search_settings"
    image_digest: str | None = Field(default=None, max_length=80)
    container_state: WebSearchRuntimeState = WebSearchRuntimeState.ABSENT
    port: int | None = Field(default=None, ge=1024, le=65_535)
    engines: list[WebSearchEngine] = Field(
        default_factory=lambda: [
            WebSearchEngine.DUCKDUCKGO,
            WebSearchEngine.BRAVE,
            WebSearchEngine.WIKIPEDIA,
        ],
        min_length=1,
        max_length=16,
    )
    last_test: WebSearchTest | None = None
    last_detail: str | None = Field(default=None, max_length=4_000)

    @field_validator("image_digest")
    @classmethod
    def digest_is_pinned(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            raise ValueError("image_digest must be sha256:<64 hex>")
        return value

    @field_validator("engines")
    @classmethod
    def engines_are_unique(cls, values: list[WebSearchEngine]) -> list[WebSearchEngine]:
        if len(values) != len(set(values)):
            raise ValueError("search engines must be unique")
        return values


class VpnProfile(Entity):
    """Public metadata for an OpenVPN profile; secret material stays in the vault."""

    entity_kind: ClassVar[str] = "vpn_profiles"
    name: str = Field(min_length=1, max_length=120)
    filename: str = Field(min_length=1, max_length=255)
    remote_host: str = Field(min_length=1, max_length=253)
    remote_port: int = Field(ge=1, le=65_535)
    protocol: str = Field(pattern=r"^(udp|tcp)$")
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    requires_credentials: bool = False
    secret_ref: str = Field(min_length=1, max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AutomationSession(Entity):
    """One isolated OCI environment owned by an agent session."""

    entity_kind: ClassVar[str] = "automation_sessions"
    execution_mode: Literal["docker", "host"] = "docker"
    engagement_id: str
    owner_kind: str = Field(pattern=r"^(chat|mission|harness|api|notebook)$")
    owner_id: str = Field(min_length=1, max_length=200)
    runtime_image: str = Field(min_length=1, max_length=1_000)
    runtime_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    runner_profile_id: str = Field(min_length=1, max_length=200)
    runner_profile_revision: int = Field(ge=1)
    policy_id: str = Field(min_length=1, max_length=200)
    policy_revision: int = Field(ge=1)
    scope_policy_id: str | None = Field(default=None, max_length=200)
    scope_policy_revision: int | None = Field(default=None, ge=1)
    vpn_profile_id: str | None = Field(default=None, max_length=200)
    vpn_profile_revision: int | None = Field(default=None, ge=1)
    status: AutomationSessionStatus = AutomationSessionStatus.STARTING
    network_granted: bool = False
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None
    failure_detail: str | None = Field(default=None, max_length=4_000)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def scope_snapshot_is_complete(self) -> "AutomationSession":
        if (self.scope_policy_id is None) != (self.scope_policy_revision is None):
            raise ValueError("automation scope id and revision must be stored together")
        if (self.vpn_profile_id is None) != (self.vpn_profile_revision is None):
            raise ValueError("automation VPN id and revision must be stored together")
        return self


class WorkspaceChange(NebulaModel):
    path: str = Field(min_length=1, max_length=4096)
    change: str = Field(pattern=r"^(added|modified|deleted)$")
    size: int | None = Field(default=None, ge=0)


class CommandExecution(Entity):
    """Durable receipt for one Bash process in an automation session."""

    entity_kind: ClassVar[str] = "command_executions"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    process_id: str = Field(min_length=1, max_length=200)
    command: str = Field(min_length=1, max_length=200_000)
    command_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    cwd: str = Field(default=".", min_length=1, max_length=4_096)
    network: AutomationNetworkMode = AutomationNetworkMode.NONE
    background: bool = False
    status: CommandExecutionStatus = CommandExecutionStatus.RUNNING
    runtime_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    policy_revision: int = Field(ge=1)
    scope_policy_revision: int | None = Field(default=None, ge=1)
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None
    exit_code: int | None = None
    stdout_artifact_id: str | None = Field(default=None, max_length=200)
    stderr_artifact_id: str | None = Field(default=None, max_length=200)
    redacted_stdout_artifact_id: str | None = Field(default=None, max_length=200)
    redacted_stderr_artifact_id: str | None = Field(default=None, max_length=200)
    observed_stdout_bytes: int = Field(default=0, ge=0)
    observed_stderr_bytes: int = Field(default=0, ge=0)
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    workspace_changes: list[WorkspaceChange] = Field(
        default_factory=list, max_length=1_000
    )
    error: str | None = Field(default=None, max_length=4_000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class RunnerProfile(Entity):
    """Explicitly configured local OCI runtime; executables are never PATH-resolved."""

    entity_kind: ClassVar[str] = "runner_profiles"
    name: str = Field(min_length=1, max_length=200)
    runtime: RunnerRuntime
    executable: str
    context: str | None = Field(default=None, max_length=500)
    socket: str | None = Field(default=None, max_length=2048)
    platform: str = Field(pattern=r"^linux/(amd64|arm64)$")
    isolation: RunnerIsolation
    seccomp_profile: str | None = None
    enabled: bool = True
    healthy: bool = False
    last_health_at: datetime | None = None
    last_health_detail: str | None = Field(default=None, max_length=4000)

    @field_validator("executable")
    @classmethod
    def runner_executable_is_absolute(cls, value: str) -> str:
        if not value.startswith("/") or "\x00" in value:
            raise ValueError("runner executable must be an absolute path")
        return value

    @field_validator("seccomp_profile")
    @classmethod
    def seccomp_path_is_absolute(cls, value: str | None) -> str | None:
        if value is not None and (not value.startswith("/") or "\x00" in value):
            raise ValueError("seccomp profile must be an absolute path")
        return value

    @field_validator("socket")
    @classmethod
    def runner_socket_is_local(cls, value: str | None) -> str | None:
        if value is not None and not (
            value.startswith("unix://") or value.startswith("/")
        ):
            raise ValueError("runner socket must be a local Unix socket")
        return value

    @field_validator("last_health_at")
    @classmethod
    def runner_health_time_must_be_aware(
        cls, value: datetime | None
    ) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("runner health timestamp must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def runtime_matches_executable(self) -> "RunnerProfile":
        executable_name = self.executable.rsplit("/", 1)[-1]
        if executable_name not in {"docker", "podman"}:
            raise ValueError("runner executable must be docker or podman")
        if executable_name != self.runtime.value:
            raise ValueError("runner runtime must match its executable")
        return self


class Asset(Entity):
    entity_kind: ClassVar[str] = "assets"
    engagement_id: str
    asset_type: str = "host"
    name: str = Field(min_length=1, max_length=500)
    address: str | None = None
    hostname: str | None = None
    criticality: Severity = Severity.MEDIUM
    exposed: bool | None = None
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Service(Entity):
    entity_kind: ClassVar[str] = "services"
    engagement_id: str
    asset_id: str
    protocol: str = "tcp"
    port: int | None = Field(default=None, ge=1, le=65535)
    name: str | None = None
    product: str | None = None
    version: str | None = None
    banner: str | None = None
    cpes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Identity(Entity):
    entity_kind: ClassVar[str] = "identities"
    engagement_id: str
    principal: str
    identity_type: str = "account"
    realm: str | None = None
    asset_ids: list[str] = Field(default_factory=list)
    privileged: bool | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class BrowserTabState(NebulaModel):
    """Durable, non-secret representation of one native browser tab."""

    id: str = Field(min_length=1, max_length=200)
    url: str | None = Field(default=None, max_length=16_384)
    title: str = Field(default="New tab", max_length=500)
    position: int = Field(default=0, ge=0, le=255)
    last_scope_state: Literal[
        "in_scope", "out_of_scope", "inactive", "unconfigured", "unknown"
    ] = "unknown"
    last_scope_revision: int | None = Field(default=None, ge=1)

    @field_validator("url")
    @classmethod
    def browser_tab_url_is_network_only(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("browser tab URLs must use http or https")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("browser tab URLs cannot contain credentials")
        return value


class BrowserIdentity(Entity):
    """Named native storage partition; cookie material is never stored here."""

    entity_kind: ClassVar[str] = "browser_identities"
    engagement_id: str
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=2_000)
    color: str = Field(default="#7c6cff", pattern=r"^#[0-9a-fA-F]{6}$")
    storage_partition: str = Field(
        default_factory=lambda: f"browser-{uuid4()}",
        pattern=r"^browser-[0-9a-f-]{36}$",
    )
    ephemeral: bool = False
    is_default: bool = False
    revoked_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("revoked_at")
    @classmethod
    def browser_identity_revocation_is_aware(
        cls, value: datetime | None
    ) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("browser identity revocation must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None


class BrowserSession(Entity):
    """Durable research timeline; live cookies remain in the identity partition."""

    entity_kind: ClassVar[str] = "browser_sessions"
    engagement_id: str
    # None identifies records written before the browser runtime cutover.
    runtime_kind: (
        Literal[
            "legacy_native", "legacy_assistant", "electron_visible", "agent_security"
        ]
        | None
    ) = None
    name: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    status: BrowserSessionStatus = BrowserSessionStatus.ACTIVE
    capture_mode: BrowserCaptureMode = BrowserCaptureMode.HEADERS
    proxy_enabled: bool = False
    proxy_trust_acknowledged: bool = False
    tabs: list[BrowserTabState] = Field(default_factory=list, max_length=16)
    active_tab_id: str | None = Field(default=None, max_length=200)
    upstream_proxy_enabled: bool = False
    upstream_proxy_url: str | None = Field(default=None, max_length=2_048)
    upstream_proxy_credential_ref: str | None = Field(default=None, max_length=200)
    interception_enabled: bool = False
    device_owner: str | None = Field(default=None, max_length=200)
    last_seen_at: datetime = Field(default_factory=utc_now)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("upstream_proxy_url")
    @classmethod
    def browser_upstream_proxy_is_safe(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() not in {"http", "https", "socks5"}
            or not parsed.hostname
        ):
            raise ValueError("upstream proxy must use http, https, or socks5")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("upstream proxy credentials require protected storage")
        return value

    @field_validator("upstream_proxy_credential_ref")
    @classmethod
    def browser_upstream_credential_ref_is_safe(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.strip() or any(character.isspace() for character in value)
        ):
            raise ValueError("upstream proxy credentials require an opaque reference")
        return value

    @field_validator("last_seen_at")
    @classmethod
    def browser_last_seen_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("browser last_seen_at must include a timezone")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def browser_active_tab_exists(self) -> "BrowserSession":
        ids = [tab.id for tab in self.tabs]
        if len(ids) != len(set(ids)):
            raise ValueError("browser tab ids must be unique")
        if self.active_tab_id is not None and self.active_tab_id not in ids:
            raise ValueError("active browser tab must belong to the session")
        return self


class BrowserEngineCapability(NebulaModel):
    """Normalized readiness receipt for one desktop browser adapter."""

    adapter: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,80}$")
    display_name: str = Field(min_length=1, max_length=120)
    contract_version: str = Field(default="2", pattern=r"^[1-9][0-9]*$")
    state: BrowserEngineState
    installed_version: str | None = Field(default=None, max_length=120)
    digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")
    actions: list[str] = Field(default_factory=list, max_length=200)
    protocols: list[str] = Field(default_factory=list, max_length=40)
    check_families: list[str] = Field(default_factory=list, max_length=200)
    unavailability_reason: str | None = Field(default=None, max_length=2_000)
    recovery_action: str | None = Field(default=None, max_length=500)
    desktop_only: bool = True

    @model_validator(mode="after")
    def browser_engine_readiness_is_actionable(self) -> "BrowserEngineCapability":
        if self.state != BrowserEngineState.READY:
            if not self.unavailability_reason or not self.recovery_action:
                raise ValueError(
                    "unready browser engines require a reason and recovery action"
                )
        return self


class BrowserLoginFlow(Entity):
    """Recorded non-secret login workflow bound to a local browser identity."""

    entity_kind: ClassVar[str] = "browser_login_flows"
    engagement_id: str
    name: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    steps: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    credential_refs: list[str] = Field(default_factory=list, max_length=32)
    success_verifier: dict[str, Any] = Field(default_factory=dict)
    health: Literal["unknown", "healthy", "expired", "failed"] = "unknown"
    last_validated_at: datetime | None = None
    failure: str | None = Field(default=None, max_length=4_000)
    recovery_action: str | None = Field(default=None, max_length=1_000)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("credential_refs")
    @classmethod
    def browser_login_credentials_are_references(cls, values: list[str]) -> list[str]:
        if any(
            not value.strip() or any(char.isspace() for char in value)
            for value in values
        ):
            raise ValueError("login credentials must be opaque references")
        return list(dict.fromkeys(values))

    @field_validator("last_validated_at")
    @classmethod
    def browser_login_validation_time_is_aware(
        cls, value: datetime | None
    ) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("login validation timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def browser_login_flow_is_non_secret_and_actionable(self) -> "BrowserLoginFlow":
        bound_credentials = set(self.credential_refs)
        forbidden_keys = {
            "password",
            "secret",
            "access_token",
            "refresh_token",
            "authorization",
            "cookie",
        }
        for step in self.steps:
            if not isinstance(step, dict):
                raise ValueError("login flow steps must be structured records")
            if forbidden_keys.intersection(key.lower() for key in step):
                raise ValueError(
                    "login flow steps cannot contain secret-bearing fields"
                )
            credential_ref = step.get("credential_ref")
            if credential_ref is not None and credential_ref not in bound_credentials:
                raise ValueError("login step credential_ref must be bound to the flow")
        if self.failure and not self.recovery_action:
            raise ValueError("login flow failures require a recovery action")
        return self


class BrowserTrafficExchange(Entity):
    """Bounded traffic index. Raw bodies live only in integrity-checked artifacts."""

    entity_kind: ClassVar[str] = "browser_traffic"
    engagement_id: str
    # Retired with the built-in attack workflows (abd34d7). Kept so records an
    # earlier release wrote (live had 202 traffic rows carrying it) still load
    # under strict validation; this release never sets it.
    assessment_id: str | None = Field(default=None, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    tab_id: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    method: str = Field(pattern=r"^[A-Z][A-Z0-9_-]{0,31}$")
    url: str = Field(min_length=1, max_length=16_384)
    protocol: Literal["http/1.0", "http/1.1", "h2", "h3", "websocket", "unknown"] = (
        "unknown"
    )
    status_code: int | None = Field(default=None, ge=100, le=999)
    request_headers: dict[str, str] = Field(default_factory=dict)
    response_headers: dict[str, str] = Field(default_factory=dict)
    # Ordered lines preserve duplicate headers for protocol-aware replay while
    # the maps above remain the backwards-compatible summary representation.
    request_header_lines: list[tuple[str, str]] = Field(
        default_factory=list, max_length=200
    )
    response_header_lines: list[tuple[str, str]] = Field(
        default_factory=list, max_length=200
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
    scope_state: Literal["in_scope", "out_of_scope", "inactive", "unconfigured"]
    scope_policy_id: str = Field(min_length=1, max_length=200)
    scope_policy_revision: int = Field(ge=1)
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None
    replay_of_exchange_id: str | None = Field(default=None, max_length=200)
    error: str | None = Field(default=None, max_length=4_000)
    blocked: bool = False
    truncated: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def browser_exchange_url_is_network_only(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() not in {"http", "https", "ws", "wss"}
            or not parsed.hostname
        ):
            raise ValueError("traffic URLs must use http, https, ws, or wss")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("traffic URLs cannot contain credentials")
        return value

    @field_validator("started_at", "completed_at")
    @classmethod
    def browser_exchange_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("browser exchange timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None


class BrowserWebSocketFrame(Entity):
    entity_kind: ClassVar[str] = "browser_websocket_frames"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    exchange_id: str = Field(min_length=1, max_length=200)
    direction: Literal["client", "server"]
    opcode: Literal["text", "binary", "ping", "pong", "close"]
    payload_preview: str = Field(default="", max_length=2_000)
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    payload_artifact_id: str | None = Field(default=None, max_length=200)
    payload_bytes: int = Field(ge=0)
    observed_at: datetime = Field(default_factory=utc_now)
    truncated: bool = False

    @field_validator("observed_at")
    @classmethod
    def websocket_observed_at_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("websocket frame timestamp must include a timezone")
        return value.astimezone(timezone.utc)


class BrowserAction(Entity):
    """Inert AI/operator proposal and its deterministic execution receipt."""

    entity_kind: ClassVar[str] = "browser_actions"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    tab_id: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    kind: BrowserActionKind
    status: BrowserActionStatus = BrowserActionStatus.PROPOSED
    locator: dict[str, str] = Field(default_factory=dict)
    arguments: dict[str, Any] = Field(default_factory=dict)
    proposal: str = Field(min_length=1, max_length=4_000)
    proposed_by: str = Field(min_length=1, max_length=200)
    page_url: str = Field(min_length=1, max_length=16_384)
    scope_policy_id: str = Field(min_length=1, max_length=200)
    scope_policy_revision: int = Field(ge=1)
    action_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    approved_by: str | None = Field(default=None, max_length=200)
    approved_at: datetime | None = None
    expires_at: datetime
    completed_at: datetime | None = None
    result: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    error: str | None = Field(default=None, max_length=4_000)

    @field_validator("page_url")
    @classmethod
    def browser_action_page_is_network_only(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("browser actions require an http or https page")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("browser action page cannot contain credentials")
        return value

    @field_validator("approved_at", "expires_at", "completed_at")
    @classmethod
    def browser_action_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("browser action timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def browser_action_approval_is_coherent(self) -> "BrowserAction":
        approved = self.status in {
            BrowserActionStatus.APPROVED,
            BrowserActionStatus.EXECUTING,
            BrowserActionStatus.COMPLETE,
            BrowserActionStatus.FAILED,
        }
        if approved and (self.approved_by is None or self.approved_at is None):
            raise ValueError("approved browser actions require approval attribution")
        if self.expires_at <= self.created_at:
            raise ValueError("browser action expiry must follow creation")
        return self


class BrowserAutomationLease(Entity):
    """Run-scoped authority for native browser and proxy automation."""

    entity_kind: ClassVar[str] = "browser_automation_leases"
    engagement_id: str
    run_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    scope_policy_id: str = Field(min_length=1, max_length=200)
    scope_policy_revision: int = Field(ge=1)
    target_urls: list[str] = Field(min_length=1, max_length=256)
    allowed_risk_classes: list[RiskClass] = Field(min_length=1, max_length=16)
    credential_refs: list[str] = Field(default_factory=list, max_length=64)
    max_commands: int = Field(default=100, ge=1, le=100_000)
    max_requests: int = Field(default=1_000, ge=1, le=1_000_000)
    max_body_bytes: int = Field(default=1_048_576, ge=0, le=8_388_608)
    commands_used: int = Field(default=0, ge=0)
    requests_used: int = Field(default=0, ge=0)
    status: BrowserAutomationLeaseStatus = BrowserAutomationLeaseStatus.ACTIVE
    expires_at: datetime
    last_heartbeat_at: datetime = Field(default_factory=utc_now)
    revoked_at: datetime | None = None
    stop_reason: str | None = Field(default=None, max_length=4_000)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("target_urls")
    @classmethod
    def browser_lease_targets_are_network_only(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            parsed = urlsplit(value)
            if (
                parsed.scheme.lower() not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.fragment
            ):
                raise ValueError(
                    "browser automation targets must be credential-free HTTP(S) URLs"
                )
            normalized.append(value)
        return list(dict.fromkeys(normalized))

    @field_validator("expires_at", "last_heartbeat_at", "revoked_at")
    @classmethod
    def browser_lease_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError(
                "browser automation lease timestamps must include a timezone"
            )
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def browser_lease_is_coherent(self) -> "BrowserAutomationLease":
        if self.expires_at <= self.created_at:
            raise ValueError("browser automation lease expiry must follow creation")
        if self.commands_used > self.max_commands:
            raise ValueError("browser automation command usage exceeds its budget")
        if self.requests_used > self.max_requests:
            raise ValueError("browser automation request usage exceeds its budget")
        return self


class BrowserCommand(Entity):
    """Durable, idempotent bridge from Core tools to the native browser worker."""

    entity_kind: ClassVar[str] = "browser_commands"
    engagement_id: str
    # Retired with the built-in attack workflows (abd34d7). Kept so records an
    # earlier release wrote (live had 202 traffic rows carrying it) still load
    # under strict validation; this release never sets it.
    assessment_id: str | None = Field(default=None, max_length=200)
    run_id: str = Field(min_length=1, max_length=200)
    lease_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    tab_id: str = Field(min_length=1, max_length=200)
    kind: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,80}$")
    arguments: dict[str, Any] = Field(default_factory=dict)
    expected_page_url: str | None = Field(default=None, max_length=16_384)
    expected_tab_revision: int | None = Field(default=None, ge=1)
    status: BrowserCommandStatus = BrowserCommandStatus.QUEUED
    claimed_by_device_id: str | None = Field(default=None, max_length=200)
    claim_token: str | None = Field(default=None, max_length=200)
    claimed_at: datetime | None = None
    claim_expires_at: datetime | None = None
    expires_at: datetime
    result: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    error: str | None = Field(default=None, max_length=4_000)
    idempotency_key: str | None = Field(default=None, max_length=300)

    @field_validator("expected_page_url")
    @classmethod
    def browser_command_page_is_network_only(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError(
                "browser command pages must use credential-free HTTP(S) URLs"
            )
        return value

    @field_validator("claimed_at", "claim_expires_at", "expires_at")
    @classmethod
    def browser_command_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("browser command timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def browser_command_claim_is_coherent(self) -> "BrowserCommand":
        claimed = self.status == BrowserCommandStatus.CLAIMED
        if claimed and not self.claimed_by_device_id:
            raise ValueError("claimed browser commands require a device id")
        if claimed and not self.claim_token:
            raise ValueError("claimed browser commands require a claim token")
        if self.expires_at <= self.created_at:
            raise ValueError("browser command expiry must follow creation")
        return self


class BrowserProxyRule(Entity):
    """Declarative, bounded, run-owned native proxy rule."""

    entity_kind: ClassVar[str] = "browser_proxy_rules"
    engagement_id: str
    run_id: str = Field(min_length=1, max_length=200)
    lease_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    match: dict[str, Any] = Field(default_factory=dict)
    action: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=100, ge=0, le=10_000)
    enabled: bool = True
    expires_at: datetime
    disabled_at: datetime | None = None
    disabled_reason: str | None = Field(default=None, max_length=4_000)

    @field_validator("expires_at", "disabled_at")
    @classmethod
    def browser_rule_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("browser proxy rule timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None

    @field_validator("match", "action")
    @classmethod
    def browser_rule_payload_is_bounded(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, ensure_ascii=False)) > 32_000:
            raise ValueError("browser proxy rule payload is too large")
        return value

    @model_validator(mode="after")
    def browser_rule_is_coherent(self) -> "BrowserProxyRule":
        if self.expires_at <= self.created_at:
            raise ValueError("browser proxy rule expiry must follow creation")
        return self


class BrowserSiteNode(Entity):
    """One normalized target-map location discovered by browser research."""

    entity_kind: ClassVar[str] = "browser_site_nodes"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=1, max_length=16_384)
    method: str = Field(default="GET", pattern=r"^[A-Z][A-Z0-9_-]{0,31}$")
    kind: Literal["page", "api", "form", "resource", "websocket"] = "page"
    discovery_source: Literal[
        "browser", "proxy", "crawl", "repeater", "har", "automation"
    ] = "proxy"
    status_code: int | None = Field(default=None, ge=100, le=999)
    parameter_names: list[str] = Field(default_factory=list, max_length=256)
    content_type: str | None = Field(default=None, max_length=500)
    scope_policy_id: str = Field(min_length=1, max_length=200)
    scope_policy_revision: int = Field(ge=1)
    last_exchange_id: str | None = Field(default=None, max_length=200)
    evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    first_seen_at: datetime = Field(default_factory=utc_now)
    last_seen_at: datetime = Field(default_factory=utc_now)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def browser_site_url_is_network_only(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() not in {"http", "https", "ws", "wss"}
            or not parsed.hostname
        ):
            raise ValueError("browser site-map URLs must use HTTP(S) or WebSocket")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("browser site-map URLs cannot contain credentials")
        return value


class BrowserSiteEdge(Entity):
    entity_kind: ClassVar[str] = "browser_site_edges"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    source_node_id: str = Field(min_length=1, max_length=200)
    target_node_id: str = Field(min_length=1, max_length=200)
    relation: Literal["navigation", "link", "form", "redirect", "request"]
    discovered_by: Literal["browser", "crawl", "har", "automation"] = "browser"
    metadata: dict[str, Any] = Field(default_factory=dict)


class BrowserCrawlJob(Entity):
    """Bounded crawl intent and acknowledged native-worker progress."""

    entity_kind: ClassVar[str] = "browser_crawl_jobs"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    start_url: str = Field(min_length=1, max_length=16_384)
    state: Literal[
        "draft", "queued", "running", "paused", "complete", "cancelled", "failed"
    ] = "draft"
    max_depth: int = Field(default=2, ge=0, le=10)
    max_requests: int = Field(default=100, ge=1, le=10_000)
    max_concurrency: int = Field(default=2, ge=1, le=16)
    max_duration_seconds: int = Field(default=300, ge=1, le=3_600)
    max_body_bytes: int = Field(default=1_048_576, ge=0, le=16_777_216)
    requests_completed: int = Field(default=0, ge=0)
    nodes_discovered: int = Field(default=0, ge=0)
    checkpoint: int = Field(default=0, ge=0)
    frontier: list[tuple[str, int]] = Field(default_factory=list, max_length=10_000)
    visited_urls: list[str] = Field(default_factory=list, max_length=10_000)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = Field(default=None, max_length=4_000)

    @field_validator("start_url")
    @classmethod
    def browser_crawl_url_is_network_only(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("crawl URLs must use HTTP(S)")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("crawl URLs cannot contain credentials")
        return value

    @field_validator("started_at", "completed_at")
    @classmethod
    def browser_crawl_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("browser crawl timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None


class BrowserInterceptItem(Entity):
    """Durable receipt for a native request/response paused at a breakpoint."""

    entity_kind: ClassVar[str] = "browser_intercepts"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    tab_id: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    transaction_id: str = Field(min_length=1, max_length=300)
    phase: Literal["request", "response"]
    method: str = Field(pattern=r"^[A-Z][A-Z0-9_-]{0,31}$")
    url: str = Field(min_length=1, max_length=16_384)
    status_code: int | None = Field(default=None, ge=100, le=999)
    headers: list[tuple[str, str]] = Field(default_factory=list, max_length=200)
    body_artifact_id: str | None = Field(default=None, max_length=200)
    state: Literal["paused", "forwarded", "dropped", "interrupted", "expired"] = (
        "paused"
    )
    decision: Literal["forward", "drop"] | None = None
    decided_by: str | None = Field(default=None, max_length=200)
    decided_at: datetime | None = None
    expires_at: datetime
    edited_method: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_-]{0,31}$")
    edited_url: str | None = Field(default=None, max_length=16_384)
    edited_headers: list[tuple[str, str]] = Field(default_factory=list, max_length=200)
    edited_body_artifact_id: str | None = Field(default=None, max_length=200)
    error: str | None = Field(default=None, max_length=4_000)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("expires_at", "decided_at")
    @classmethod
    def browser_intercept_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("browser intercept timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None


class BrowserRepeaterTab(Entity):
    entity_kind: ClassVar[str] = "browser_repeater_tabs"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    identity_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    group: str = Field(default="Ungrouped", max_length=200)
    notes: str = Field(default="", max_length=20_000)
    protocol: Literal["http", "websocket"] = "http"
    method: str = Field(default="GET", pattern=r"^[A-Z][A-Z0-9_-]{0,31}$")
    url: str = Field(min_length=1, max_length=16_384)
    headers: list[tuple[str, ExactStr]] = Field(default_factory=list, max_length=200)
    body_template: ExactStr = Field(default="", max_length=65_536)
    body_artifact_id: str | None = Field(default=None, max_length=200)
    source_exchange_id: str | None = Field(default=None, max_length=200)
    history_exchange_ids: list[str] = Field(default_factory=list, max_length=500)
    evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    state: Literal["draft", "queued", "running", "ready", "cancelled", "failed"] = (
        "draft"
    )
    request_count: int = Field(default=0, ge=0)
    error: str | None = Field(default=None, max_length=4_000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class BrowserRepeaterResult(Entity):
    entity_kind: ClassVar[str] = "browser_repeater_results"
    engagement_id: str
    tab_id: str = Field(min_length=1, max_length=200)
    sequence: int = Field(ge=0)
    exchange_id: str | None = Field(default=None, max_length=200)
    status_code: int | None = Field(default=None, ge=100, le=999)
    response_headers: list[tuple[str, str]] = Field(
        default_factory=list, max_length=200
    )
    response_bytes: int | None = Field(default=None, ge=0)
    duration_ms: int | None = Field(default=None, ge=0)
    response_body_artifact_id: str | None = Field(default=None, max_length=200)
    error: str | None = Field(default=None, max_length=4_000)
    created_at: datetime = Field(default_factory=utc_now)

    @field_validator("created_at")
    @classmethod
    def repeater_result_time_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("repeater result timestamps must include a timezone")
        return value.astimezone(timezone.utc)


class BrowserTokenAnalysis(Entity):
    entity_kind: ClassVar[str] = "browser_token_analyses"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=200)
    sample_count: int = Field(ge=1, le=100_000)
    token_length_min: int = Field(ge=0)
    token_length_max: int = Field(ge=0)
    unique_count: int = Field(ge=0)
    collision_count: int = Field(ge=0)
    shannon_bits_per_character: float = Field(ge=0)
    character_frequencies: dict[str, int] = Field(default_factory=dict)
    source_exchange_ids: list[str] = Field(default_factory=list, max_length=1_000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=100)
    metadata: dict[str, Any] = Field(default_factory=dict)


class BrowserHandoff(Entity):
    """Expiring paired-device request; it never carries browser secrets."""

    entity_kind: ClassVar[str] = "browser_handoffs"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    requested_by_device_id: str = Field(min_length=1, max_length=200)
    command: Literal["navigate", "focus_tab"]
    tab_id: str | None = Field(default=None, max_length=200)
    url: str | None = Field(default=None, max_length=16_384)
    status: BrowserHandoffStatus = BrowserHandoffStatus.QUEUED
    expires_at: datetime
    claimed_by_device_id: str | None = Field(default=None, max_length=200)
    claimed_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = Field(default=None, max_length=4_000)

    @field_validator("url")
    @classmethod
    def browser_handoff_url_is_network_only(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError("browser handoff URLs must use http or https")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("browser handoff URLs cannot contain credentials")
        return value

    @field_validator("expires_at", "claimed_at", "completed_at")
    @classmethod
    def browser_handoff_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("browser handoff timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None

    @model_validator(mode="after")
    def browser_handoff_payload_matches_command(self) -> "BrowserHandoff":
        if self.command == "navigate" and self.url is None:
            raise ValueError("navigate handoffs require a URL")
        if self.command == "focus_tab" and self.tab_id is None:
            raise ValueError("focus handoffs require a tab id")
        if self.expires_at <= self.created_at:
            raise ValueError("browser handoff expiry must follow creation")
        return self


class SoftwareComponent(Entity):
    entity_kind: ClassVar[str] = "software_components"
    engagement_id: str
    asset_id: str | None = None
    service_id: str | None = None
    name: str
    vendor: str | None = None
    version: str | None = None
    ecosystem: str | None = None
    purl: str | None = None
    cpes: list[str] = Field(default_factory=list)
    source_evidence_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Observation(Entity):
    entity_kind: ClassVar[str] = "observations"
    engagement_id: str
    observation_type: str
    title: str
    body: str = ""
    asset_ids: list[str] = Field(default_factory=list)
    service_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    source: str | None = None
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Evidence(Entity):
    entity_kind: ClassVar[str] = "evidence"
    engagement_id: str
    evidence_type: str
    title: str
    description: str = ""
    artifact_id: str | None = None
    finding_id: str | None = None
    asset_ids: list[str] = Field(default_factory=list)
    tool_call_id: str | None = None
    execution_id: str | None = None
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    captured_at: datetime = Field(default_factory=utc_now)
    captured_by: str | None = None
    source_version: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class Artifact(Entity):
    entity_kind: ClassVar[str] = "artifacts"
    engagement_id: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=0)
    filename: str | None = None
    media_type: str = "application/octet-stream"
    storage_path: str
    source: str | None = None
    parent_artifact_id: str | None = None
    redacted: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class Remediation(Entity):
    entity_kind: ClassVar[str] = "remediations"
    engagement_id: str
    finding_id: str | None = None
    summary: str
    details: str = ""
    references: list[str] = Field(default_factory=list)
    owner: str | None = None
    due_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class Finding(Entity):
    entity_kind: ClassVar[str] = "findings"
    engagement_id: str
    title: str = Field(min_length=1, max_length=500)
    description: str = ""
    status: FindingStatus = FindingStatus.CANDIDATE
    severity: Severity = Severity.INFO
    severity_rationale: str = ""
    asset_ids: list[str] = Field(default_factory=list)
    service_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    observation_ids: list[str] = Field(default_factory=list)
    correlation_ids: list[str] = Field(default_factory=list)
    remediation_id: str | None = None
    cve_ids: list[str] = Field(default_factory=list)
    cwe_ids: list[str] = Field(default_factory=list)
    verifier_id: str | None = None
    verified_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("cve_ids")
    @classmethod
    def normalize_cve_ids(cls, values: list[str]) -> list[str]:
        normalized = [value.strip().upper() for value in values]
        if any(not re.fullmatch(r"CVE-\d{4}-\d{4,}", value) for value in normalized):
            raise ValueError("CVE identifiers must use the CVE-YYYY-NNNN format")
        return list(dict.fromkeys(normalized))

    @field_validator("cwe_ids")
    @classmethod
    def normalize_cwe_ids(cls, values: list[str]) -> list[str]:
        normalized = [value.strip().upper() for value in values]
        if any(not re.fullmatch(r"CWE-\d+", value) for value in normalized):
            raise ValueError("CWE identifiers must use the CWE-NNN format")
        return list(dict.fromkeys(normalized))

    @model_validator(mode="after")
    def confirmed_findings_are_evidence_backed(self) -> "Finding":
        if self.status == FindingStatus.CONFIRMED:
            if not self.evidence_ids:
                raise ValueError("confirmed findings require evidence")
            if not self.verifier_id or not self.verified_at:
                raise ValueError("confirmed findings require verifier attribution")
        return self


class Advisory(Entity):
    entity_kind: ClassVar[str] = "advisories"
    advisory_id: str
    source: str
    title: str
    description: str = ""
    published_at: datetime | None = None
    modified_at: datetime | None = None
    cvss: dict[str, Any] = Field(default_factory=dict)
    cwes: list[str] = Field(default_factory=list)
    affected: list[dict[str, Any]] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    kev: bool = False
    epss_probability: float | None = Field(default=None, ge=0.0, le=1.0)
    epss_percentile: float | None = Field(default=None, ge=0.0, le=1.0)
    source_snapshot_id: str | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class Correlation(Entity):
    entity_kind: ClassVar[str] = "correlations"
    engagement_id: str
    component_id: str | None = None
    service_id: str | None = None
    advisory_id: str
    method: CorrelationMethod
    status: CorrelationStatus = CorrelationStatus.CANDIDATE
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str
    matched_identifiers: dict[str, str] = Field(default_factory=dict)
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    conflicting_evidence_ids: list[str] = Field(default_factory=list)
    analyst_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def fuzzy_matches_are_not_auto_confirmed(self) -> "Correlation":
        if (
            self.method == CorrelationMethod.FUZZY_BANNER
            and self.status == CorrelationStatus.CONFIRMED
            and not self.analyst_id
        ):
            raise ValueError("fuzzy banner matches require analyst confirmation")
        return self


class RunBudget(NebulaModel):
    max_concurrency: int = Field(default=1, ge=1, le=256)
    max_delegation_depth: int = Field(default=3, ge=0, le=32)
    max_duration_seconds: int | None = Field(default=None, ge=1)
    max_tokens: int | None = Field(default=None, ge=1)
    max_cost_usd: float | None = Field(default=None, ge=0)
    max_tool_calls: int | None = Field(default=None, ge=0)
    max_artifact_queries: int | None = Field(default=None, ge=0)
    max_retries: int = Field(default=2, ge=0, le=100)
    per_target_active_operations: int = Field(default=1, ge=1, le=64)


class AgentRun(Entity):
    entity_kind: ClassVar[str] = "runs"
    engagement_id: str
    objective: str
    status: RunStatus = RunStatus.QUEUED
    backend: RunBackend = RunBackend.NATIVE
    supervisor_provider_id: str | None = None
    supervisor_model: str | None = None
    harness_profile_id: str | None = None
    harness_session_id: str | None = None
    runtime_snapshot: dict[str, Any] = Field(default_factory=dict)
    budget: RunBudget = Field(default_factory=RunBudget)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    last_event_sequence: int = Field(default=0, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def runtime_binding_is_coherent(self) -> "AgentRun":
        if self.backend == RunBackend.HARNESS and not self.harness_profile_id:
            raise ValueError("harness runs require harness_profile_id")
        if self.backend == RunBackend.NATIVE and any(
            value is not None
            for value in (self.harness_profile_id, self.harness_session_id)
        ):
            raise ValueError("native runs cannot reference a harness")
        return self


class Task(Entity):
    entity_kind: ClassVar[str] = "tasks"
    engagement_id: str
    run_id: str
    parent_task_id: str | None = None
    specialist_role: str
    title: str
    instructions: str = ""
    status: TaskStatus = TaskStatus.PENDING
    depends_on: list[str] = Field(default_factory=list)
    assigned_agent_id: str | None = None
    attempt_count: int = Field(default=0, ge=0)
    risk_class: RiskClass = RiskClass.LOCAL_READ
    started_at: datetime | None = None
    completed_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentAttempt(Entity):
    entity_kind: ClassVar[str] = "agent_attempts"
    engagement_id: str
    run_id: str
    task_id: str
    agent_role: str
    attempt_number: int = Field(ge=1)
    provider_profile_id: str | None = None
    model: str | None = None
    status: TaskStatus = TaskStatus.PENDING
    input: dict[str, Any] = Field(default_factory=dict)
    output: dict[str, Any] | None = None
    # The model's routing response for this turn, recorded before any of its
    # calls is brokered. A turn re-dispatched after a Core restart replays it
    # instead of asking the model again, so its calls keep their identity.
    routing_response: dict[str, Any] | None = None
    tokens_used: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None


class ToolCall(Entity):
    entity_kind: ClassVar[str] = "tool_calls"
    engagement_id: str
    run_id: str
    origin: ToolCallOrigin = ToolCallOrigin.MISSION
    chat_session_id: str | None = None
    chat_turn_id: str | None = None
    task_id: str | None = None
    tool_name: str
    mcp_server_id: str | None = None
    mcp_tool_name: str | None = None
    vendor_tool_name: str | None = None
    status: ToolCallStatus = ToolCallStatus.PROPOSED
    risk_class: RiskClass
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | list[Any] | str | None = None
    approval_id: str | None = None
    idempotency_key: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    result_artifact_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ApprovalContinuation(NebulaModel):
    """Delivery to Core's exact request waiter, not proof of tool execution."""

    harness_turn_id: str
    status: Literal["pending", "delivered", "failed"] = "pending"
    detail: str | None = Field(default=None, max_length=1_000)
    adapter_handoff: Literal["transport_write", "sdk_callback"] | None = None
    adapter_status: Literal["not_required", "pending", "sent", "failed", "unknown"] = (
        "not_required"
    )
    adapter_detail: str | None = Field(default=None, max_length=1_000)
    # Ordered activity after this boundary may demonstrate turn progress, not
    # necessarily execution of the approved command. Wall-clock order is unsafe.
    progress_after_sequence: int | None = Field(default=None, ge=0)
    updated_at: datetime = Field(default_factory=utc_now)


class Approval(Entity):
    entity_kind: ClassVar[str] = "approvals"
    engagement_id: str
    run_id: str
    origin: ToolCallOrigin = ToolCallOrigin.MISSION
    chat_session_id: str | None = None
    chat_turn_id: str | None = None
    task_id: str | None = None
    tool_call_id: str | None = None
    status: ApprovalStatus = ApprovalStatus.PENDING
    risk_class: RiskClass
    exact_request: dict[str, Any]
    target: str | None = None
    credential_class: str | None = None
    expected_effects: list[str] = Field(default_factory=list)
    policy_rationale: str
    requested_by: str
    decided_by: str | None = None
    requested_at: datetime = Field(default_factory=utc_now)
    decided_at: datetime | None = None
    expires_at: datetime | None = None
    decision_note: str | None = None
    continuation: ApprovalContinuation | None = None


class ModelCapabilities(NebulaModel):
    streaming: bool = False
    cancellation: bool = False
    tool_calling: bool = False
    strict_structured_output: bool = False
    parallel_tool_calls: bool = False
    vision: bool = False
    documents: bool = False
    audio: bool = False
    embeddings: bool = False
    reasoning_controls: bool = False


class ProviderCapabilityVerification(NebulaModel):
    """A strict tool-call contract result for one exact provider model."""

    model: str = Field(min_length=1, max_length=500)
    status: ProviderVerificationStatus
    checked_at: datetime = Field(default_factory=utc_now)
    contract_version: str = Field(default="required-tool-v1", min_length=1)
    failure_detail: str | None = Field(default=None, max_length=1_000)

    @field_validator("checked_at")
    @classmethod
    def checked_time_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("verification timestamp must include a timezone")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def result_is_coherent(self) -> "ProviderCapabilityVerification":
        if (
            self.status == ProviderVerificationStatus.VERIFIED
            and self.failure_detail is not None
        ):
            raise ValueError("verified capability records cannot contain a failure")
        if self.status == ProviderVerificationStatus.FAILED and not self.failure_detail:
            raise ValueError("failed verification requires a failure detail")
        return self


class ProviderPrivacy(NebulaModel):
    local_only: bool = False
    retention: str | None = None
    residency: list[str] = Field(default_factory=list)
    permits_sensitive_data: bool = False
    # Standing operator consent that replaces the per-turn tool-result prompt.
    auto_share_tool_results: bool = False

    @model_validator(mode="after")
    def standing_consent_requires_sensitive_data(self) -> "ProviderPrivacy":
        if self.auto_share_tool_results and not self.permits_sensitive_data:
            raise ValueError("auto_share_tool_results requires permits_sensitive_data")
        return self


class OperatorProfile(Entity):
    """Durable local operator attribution, independent of authentication."""

    entity_kind: ClassVar[str] = "operator_profiles"
    display_name: str = Field(min_length=1, max_length=200)
    email: str | None = Field(default=None, max_length=320)
    role: str | None = Field(default=None, max_length=200)
    active: bool = False
    activated_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("display_name")
    @classmethod
    def normalize_display_name(cls, value: str) -> str:
        normalized = " ".join(value.split())
        if not normalized:
            raise ValueError("display_name cannot be blank")
        return normalized

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", normalized):
            raise ValueError("email must be a valid address")
        return normalized

    @field_validator("role")
    @classmethod
    def normalize_role(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = " ".join(value.split())
        return normalized or None

    @field_validator("activated_at")
    @classmethod
    def activation_time_must_be_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("activated_at must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None


class RuntimeHold(NebulaModel):
    """An operator's hold on one provider or harness profile.

    A held profile stays configured, signed in and health-probed, but Core
    routes no new work to it: no chat turn, goal, subagent, failover, Butler
    pick or scheduled run starts on it until the hold is released. Turns
    already running finish.
    """

    reason: str | None = Field(default=None, max_length=500)
    placed_at: datetime = Field(default_factory=utc_now)
    placed_by: str | None = Field(default=None, max_length=200)


class ProviderProfile(Entity):
    entity_kind: ClassVar[str] = "providers"
    name: str
    provider_type: str
    endpoint: str | None = None
    enabled: bool = True
    hold: RuntimeHold | None = None
    is_local: bool = False
    secret_ref: str | None = None
    # OpenRouter account-credit checks require an administrative key that must
    # never be used for model inference. Keep its reference separate from the
    # ordinary provider credential.
    openrouter_management_secret_ref: str | None = None
    model_allowlist: list[str] = Field(default_factory=list)
    capabilities: ModelCapabilities = Field(default_factory=ModelCapabilities)
    capability_verifications: dict[str, ProviderCapabilityVerification] = Field(
        default_factory=dict
    )
    privacy: ProviderPrivacy = Field(default_factory=ProviderPrivacy)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("secret_ref", "openrouter_management_secret_ref")
    @classmethod
    def secret_must_be_an_environment_reference(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(
            r"(?:env:[A-Za-z_][A-Za-z0-9_]*|systemd:[A-Za-z0-9_.-]{1,128}|(?:vault|session):[0-9a-f]{32})",
            value,
        ):
            raise ValueError(
                "secret_ref must use env:NAME, systemd:NAME, vault:ID, or session:ID"
            )
        return value

    @field_validator("model_allowlist")
    @classmethod
    def normalize_model_allowlist(cls, values: list[str]) -> list[str]:
        if any(not value for value in values):
            raise ValueError("model allowlist entries cannot be empty")
        return list(dict.fromkeys(values))

    @model_validator(mode="after")
    def provider_policy_is_coherent(self) -> "ProviderProfile":
        if self.openrouter_management_secret_ref is not None:
            if self.provider_type != "openrouter":
                raise ValueError("management credentials require an OpenRouter profile")
            if self.openrouter_management_secret_ref == self.secret_ref:
                raise ValueError(
                    "OpenRouter management and inference credentials must be separate"
                )
        if self.privacy.local_only and not self.is_local:
            raise ValueError("a local-only provider profile must be marked local")
        default_model = self.metadata.get("default_model")
        if (
            isinstance(default_model, str)
            and self.model_allowlist
            and default_model not in self.model_allowlist
        ):
            raise ValueError("default model must be present in model_allowlist")
        options = self.metadata.get("options", {})
        if isinstance(options, dict):
            cyber_program = options.get("openai_cyber_access_program")
            if cyber_program is not None and (
                self.provider_type != "openai" or cyber_program != "daybreak_blue"
            ):
                raise ValueError(
                    "provider option openai_cyber_access_program requires an OpenAI profile and daybreak_blue"
                )
            if (
                self.provider_type == "openrouter"
                and "openrouter_zdr" in options
                and type(options["openrouter_zdr"]) is not bool
            ):
                raise ValueError("provider option openrouter_zdr must be a boolean")
            if (
                self.provider_type == "openrouter"
                and "openrouter_provider_order" in options
            ):
                order = options["openrouter_provider_order"]
                if not isinstance(order, list) or not all(
                    isinstance(item, str) for item in order
                ):
                    raise ValueError(
                        "provider option openrouter_provider_order must be a list of upstream provider slugs"
                    )
                # Most preferred first; empty entries and repeats carry no order.
                options["openrouter_provider_order"] = list(
                    dict.fromkeys(
                        item.strip().lower() for item in order if item.strip()
                    )
                )
            for key in ("context_window", "max_output_tokens"):
                value = options.get(key)
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, int) or value < 1
                ):
                    raise ValueError(
                        f"provider option {key} must be a positive integer"
                    )
        if any(
            key != verification.model
            for key, verification in self.capability_verifications.items()
        ):
            raise ValueError("capability verification keys must match exact model IDs")
        has_verified_model = any(
            verification.status == ProviderVerificationStatus.VERIFIED
            and verification.contract_version == "required-tool-v1"
            for verification in self.capability_verifications.values()
        )
        self.capabilities.tool_calling = has_verified_model
        self.capabilities.parallel_tool_calls = False
        return self

    def tools_verified_for(self, model: str) -> bool:
        verification = self.capability_verifications.get(model)
        return bool(
            verification
            and verification.status == ProviderVerificationStatus.VERIFIED
            and verification.contract_version == "required-tool-v1"
        )


class HarnessRuntimeOption(NebulaModel):
    id: str = Field(min_length=1, max_length=100)
    label: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=1_000)


class HarnessModelOptions(NebulaModel):
    model: str = Field(min_length=1, max_length=500)
    image_input: bool = False
    reasoning_efforts: list[HarnessRuntimeOption] = Field(
        default_factory=list, max_length=32
    )
    default_reasoning_effort: str | None = Field(default=None, max_length=100)
    service_tiers: list[HarnessRuntimeOption] = Field(
        default_factory=list, max_length=32
    )
    default_service_tier: str | None = Field(default=None, max_length=100)
    cyber_access_programs: (
        list[Literal["standard", "daybreakBlue", "daybreakRed"]] | None
    ) = None

    @model_validator(mode="after")
    def defaults_are_advertised(self) -> "HarnessModelOptions":
        efforts = {item.id for item in self.reasoning_efforts}
        tiers = {item.id for item in self.service_tiers}
        if (
            self.default_reasoning_effort
            and self.default_reasoning_effort not in efforts
        ):
            raise ValueError("default reasoning effort must be advertised")
        if self.default_service_tier and self.default_service_tier not in tiers:
            raise ValueError("default service tier must be advertised")
        return self


class HarnessCapabilities(NebulaModel):
    exercised_capabilities: list[str] = Field(default_factory=list, max_length=64)
    authentication_state: Literal["verified", "failed", "unverified"] = "unverified"
    session_state: Literal["verified", "failed", "unverified"] = "unverified"
    turn_state: Literal["verified", "failed", "unverified"] = "unverified"
    last_successful_turn_at: datetime | None = None
    last_turn_failure_reason: str | None = Field(default=None, max_length=100)
    sessions: bool = True
    resume: bool = True
    steering: bool = False
    interruption: bool = True
    approvals: bool = True
    streaming: bool = True
    mcp: bool = True
    activity_replay: bool = False
    reasoning_summaries: bool = False
    plans: bool = False
    planning_mode: bool = False
    goal_monitoring: bool = False
    skill_invocation: bool = False
    modes: list[str] = Field(default_factory=list, max_length=64)
    live_command_output: bool = False
    file_diffs: bool = False
    detailed_usage: bool = False
    interactions: bool = False
    hooks: bool = False
    subagent_activity: bool = False
    subagent_control: bool = False
    checkpoint_rewind: bool = False
    enforceable_cost_limit: bool = False
    enforceable_token_limit: bool = False
    supported_native_capabilities: list[str] = Field(
        default_factory=list, max_length=64
    )
    models: list[str] = Field(default_factory=list, max_length=256)
    model_options: list[HarnessModelOptions] = Field(
        default_factory=list, max_length=256
    )
    harness_version: str | None = Field(default=None, max_length=200)
    adapter_version: str | None = Field(default=None, max_length=200)
    protocol_version: str | None = Field(default=None, max_length=200)
    checked_at: datetime | None = None
    detail: str | None = Field(default=None, max_length=1_000)


class HarnessNativeCapabilities(NebulaModel):
    """Explicit vendor-native capabilities available beside Nebula's gateway."""

    workspace_access: HarnessWorkspaceAccess = HarnessWorkspaceAccess.NONE
    shell: bool = False
    web_search: bool = False
    web_fetch: bool = False
    browser: bool = False
    computer_use: bool = False
    image_generation: bool = False
    skills: bool = False
    subagents: bool = False


class HarnessProfile(Entity):
    entity_kind: ClassVar[str] = "harnesses"
    name: str = Field(min_length=1, max_length=200)
    kind: HarnessKind
    connection_mode: HarnessConnectionMode = HarnessConnectionMode.SPAWN
    transport: HarnessTransport = HarnessTransport.STDIO
    executable: str | None = Field(default=None, max_length=4096)
    home_directory: str | None = Field(default=None, max_length=4096)
    endpoint: str | None = Field(default=None, max_length=4096)
    auth_mode: HarnessAuthMode = HarnessAuthMode.EXISTING_SESSION
    secret_ref: str | None = None
    default_model: str | None = Field(default=None, max_length=500)
    permission_mode: Literal["managed", "unrestricted"] = "managed"
    # "nebula" turns the vendor's built-in tools off so every tool call goes
    # through Core's gateway, which stores raw output and returns a receipt.
    tool_routing: Literal["native", "nebula"] = "native"
    enabled: bool = True
    hold: RuntimeHold | None = None
    privacy: ProviderPrivacy = Field(default_factory=ProviderPrivacy)
    capabilities: HarnessCapabilities = Field(default_factory=HarnessCapabilities)
    native_capabilities: HarnessNativeCapabilities = Field(
        default_factory=HarnessNativeCapabilities
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("executable")
    @classmethod
    def executable_is_absolute(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith("/"):
            raise ValueError("harness executable must be an absolute path")
        return value

    @field_validator("home_directory")
    @classmethod
    def home_is_absolute(cls, value: str | None) -> str | None:
        if value is not None:
            if (
                not value.startswith("/")
                or "\x00" in value
                or any(c in value for c in "\r\n")
            ):
                raise ValueError("account home must be an absolute host directory")
            if ".." in value.split("/"):
                raise ValueError("account home cannot contain parent traversal")
            value = value.rstrip("/") or "/"
        return value

    @field_validator("secret_ref")
    @classmethod
    def secret_is_opaque(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(
            r"(?:env:[A-Za-z_][A-Za-z0-9_]*|(?:vault|session):[0-9a-f]{32})",
            value,
        ):
            raise ValueError("secret_ref must use env:NAME, vault:ID, or session:ID")
        return value

    @model_validator(mode="after")
    def connection_is_supported(self) -> "HarnessProfile":
        if self.permission_mode == "unrestricted" and self.kind not in {
            HarnessKind.CODEX_APP_SERVER,
            HarnessKind.GROK_ACP,
            HarnessKind.CLAUDE_AGENT_SDK,
        }:
            raise ValueError(
                "unrestricted permission mode requires Codex, Grok or Claude"
            )
        if self.home_directory and (
            self.connection_mode != HarnessConnectionMode.SPAWN
            or self.kind
            not in {
                HarnessKind.CODEX_APP_SERVER,
                HarnessKind.GROK_ACP,
                HarnessKind.CLAUDE_AGENT_SDK,
            }
        ):
            raise ValueError(
                "account home is supported only for managed Codex, Grok and "
                "Claude processes"
            )
        native = self.native_capabilities
        if self.kind == HarnessKind.GROK_ACP:
            if self.connection_mode != HarnessConnectionMode.SPAWN:
                raise ValueError("Grok ACP currently supports managed stdio only")
            if not self.executable:
                raise ValueError("spawned Grok ACP harnesses require an executable")
            if self.auth_mode != HarnessAuthMode.EXISTING_SESSION:
                raise ValueError("Grok ACP uses the existing cached Grok login")
        if self.kind == HarnessKind.CLAUDE_AGENT_SDK and (
            native.browser or native.computer_use or native.image_generation
        ):
            raise ValueError(
                "Claude Agent SDK profiles do not support browser, computer-use, "
                "or image-generation capabilities"
            )
        if (
            self.kind == HarnessKind.CLAUDE_AGENT_SDK
            and native.shell
            and self.auth_mode == HarnessAuthMode.SECRET_REF
        ):
            raise ValueError(
                "Claude native shell requires existing-session authentication so "
                "an API key is not present in the vendor process environment"
            )
        if self.kind == HarnessKind.CODEX_APP_SERVER and native.web_fetch:
            raise ValueError(
                "Codex uses web_search for both discovery and page retrieval; "
                "web_fetch is Claude-only"
            )
        if self.auth_mode != HarnessAuthMode.EXISTING_SESSION and not self.secret_ref:
            raise ValueError("selected harness authentication requires secret_ref")
        if self.auth_mode == HarnessAuthMode.EXISTING_SESSION and self.secret_ref:
            raise ValueError(
                "existing-session authentication cannot store a secret_ref"
            )
        if self.connection_mode == HarnessConnectionMode.SPAWN:
            if self.endpoint is not None:
                raise ValueError("spawned harnesses cannot define endpoint")
            if self.transport != HarnessTransport.STDIO:
                raise ValueError("spawned harnesses must use stdio")
            if (
                self.kind in {HarnessKind.CODEX_APP_SERVER, HarnessKind.GROK_ACP}
                and not self.executable
            ):
                raise ValueError("spawned command harnesses require executable")
            if self.auth_mode == HarnessAuthMode.ENDPOINT_BEARER:
                raise ValueError("spawned harnesses cannot use endpoint bearer auth")
        else:
            if self.kind != HarnessKind.CODEX_APP_SERVER:
                raise ValueError("endpoint mode is currently supported only for Codex")
            if self.executable is not None or not self.endpoint:
                raise ValueError(
                    "endpoint harnesses require endpoint and no executable"
                )
            if self.transport not in {
                HarnessTransport.UNIX,
                HarnessTransport.WEBSOCKET,
            }:
                raise ValueError("Codex endpoints must use unix or websocket")
            if self.transport == HarnessTransport.UNIX:
                if not self.endpoint.startswith("unix://"):
                    raise ValueError("unix harness endpoints must use unix://")
                parsed = urlsplit(self.endpoint)
                if not parsed.path.startswith("/") or parsed.query or parsed.fragment:
                    raise ValueError(
                        "unix harness endpoints require an absolute socket path"
                    )
            else:
                parsed = urlsplit(self.endpoint)
                if parsed.scheme != "ws" or parsed.hostname not in {
                    "127.0.0.1",
                    "::1",
                    "localhost",
                }:
                    raise ValueError(
                        "websocket harness endpoints must be loopback ws://"
                    )
                if (
                    parsed.username
                    or parsed.password
                    or parsed.query
                    or parsed.fragment
                ):
                    raise ValueError(
                        "websocket harness endpoints cannot embed credentials or query data"
                    )
            if self.auth_mode == HarnessAuthMode.SECRET_REF:
                raise ValueError(
                    "endpoint harnesses use endpoint_bearer authentication"
                )
        return self


class McpToolSnapshot(NebulaModel):
    name: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=10_000)
    input_schema: dict[str, Any] = Field(default_factory=dict)
    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False
    open_world: bool = True
    credentialed: bool | None = None
    annotations_complete: bool = False


class McpCapabilitySnapshot(NebulaModel):
    protocol_version: str | None = Field(default=None, max_length=100)
    tools: list[McpToolSnapshot] = Field(default_factory=list, max_length=2_000)
    resources: bool = False
    prompts: bool = False
    instructions: str | None = Field(default=None, max_length=10_000)
    # When the tools were last listed; ``connection_sha256`` is the connection
    # that listed them.
    checked_at: datetime | None = None
    connection_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # The last probe failed; ``detail`` says why and the tools are older.
    failed_at: datetime | None = None
    detail: str | None = Field(default=None, max_length=1_000)


class SshEnvironmentApproval(StringEnum):
    ASK = "ask"
    ALLOW = "allow"


class SshEnvironmentProbe(NebulaModel):
    """Result of the last connection test, used to describe the host to agents."""

    status: Literal[
        "reachable", "unreachable", "auth_failed", "host_key_untrusted", "error"
    ]
    latency_ms: int | None = Field(default=None, ge=0)
    system: str = Field(default="", max_length=100)
    os_version: str = Field(default="", max_length=200)
    arch: str = Field(default="", max_length=50)
    model: str = Field(default="", max_length=200)
    tools: list[str] = Field(default_factory=list, max_length=64)
    passwordless_sudo: bool | None = None
    detail: str = Field(default="", max_length=1_000)
    # Protected memory runner on the host: ``ready``, ``stopped`` (installed,
    # not running), ``missing``, ``unsupported`` (not Linux), or ``""``.
    memory_runner: Literal["", "ready", "stopped", "missing", "unsupported"] = ""
    memory_runner_detail: str = Field(default="", max_length=500)
    memory_capacity_bytes: int | None = Field(default=None, ge=0)
    # How a ready runner bounds memory: ``kernel`` (Linux cgroup-v2) or
    # ``watchdog`` (macOS best-effort sampling and process-tree kill).
    memory_enforcement: Literal["", "kernel", "watchdog"] = ""
    checked_at: datetime = Field(default_factory=utc_now)


class SshEnvironment(Entity):
    """Nebula's settings for one ``Host`` alias from the Core's ``~/.ssh/config``.

    Connection facts stay in the ssh config; only operator choices live here.
    """

    entity_kind: ClassVar[str] = "ssh_environments"
    alias: str = Field(min_length=1, max_length=253, pattern=r"^[^\s*?!-][^\s*?!]*$")
    display_name: str = Field(default="", max_length=200)
    enabled: bool = False
    notes: str = Field(default="", max_length=4_000)
    working_directory: str | None = Field(default=None, max_length=1_024)
    command_approval: SshEnvironmentApproval = SshEnvironmentApproval.ASK
    last_probe: SshEnvironmentProbe | None = None

    @property
    def label(self) -> str:
        return self.display_name.strip() or self.alias


SAVED_CREDENTIAL_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,63}$"


class SavedCredential(Entity):
    """A named secret agents can enter without reading it.

    The value lives in Nebula's encrypted credential files; this row holds only
    the reference and the MCP servers allowed to receive it. A tool argument
    that contains ``{{credential:<name>}}`` gets the value substituted at call
    time, and only for an allowed server.
    """

    entity_kind: ClassVar[str] = "saved_credentials"
    name: str = Field(pattern=SAVED_CREDENTIAL_NAME_PATTERN)
    description: str = Field(default="", max_length=500)
    reference: str = Field(pattern=r"^store:[0-9a-f]{32}$")
    allowed_mcp_server_ids: list[str] = Field(default_factory=list, max_length=64)


MCP_DESCRIPTION_MAX_CHARS = 500


class McpServerProfile(Entity):
    entity_kind: ClassVar[str] = "mcp_servers"
    name: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._-]+$")
    # What the server is for, in the operator's words. Jev ranks servers by it,
    # and the model reads it when one of the server's tools is suggested.
    description: str = Field(default="", max_length=MCP_DESCRIPTION_MAX_CHARS)
    transport: McpTransport
    command: str | None = Field(default=None, max_length=4096)
    arguments: list[str] = Field(default_factory=list, max_length=128)
    url: str | None = Field(default=None, max_length=4096)
    auth_mode: McpAuthMode = McpAuthMode.NONE
    bearer_secret_ref: str | None = None
    header_secret_refs: dict[str, str] = Field(default_factory=dict)
    environment: dict[str, str] = Field(default_factory=dict)
    environment_secret_refs: dict[str, str] = Field(default_factory=dict)
    cwd_policy: McpCwdPolicy = McpCwdPolicy.WORKSPACE
    cwd: str | None = Field(default=None, max_length=4096)
    enabled: bool = False
    required: bool = False
    trusted_stdio: bool = False
    startup_timeout_seconds: float = Field(default=10, gt=0, le=120)
    tool_timeout_seconds: float = Field(default=60, gt=0, le=900)
    enabled_tools: list[str] = Field(default_factory=list, max_length=2_000)
    disabled_tools: list[str] = Field(default_factory=list, max_length=2_000)
    default_approval: McpApprovalMode = McpApprovalMode.RISK_BASED
    tool_overrides: dict[str, McpApprovalMode] = Field(default_factory=dict)
    capabilities: McpCapabilitySnapshot = Field(default_factory=McpCapabilitySnapshot)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("command", "cwd")
    @classmethod
    def local_paths_are_absolute(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith("/"):
            raise ValueError("MCP local paths must be absolute")
        return value

    @field_validator(
        "bearer_secret_ref",
        "header_secret_refs",
        "environment_secret_refs",
    )
    @classmethod
    def secrets_are_references(cls, value: Any) -> Any:
        values = value.values() if isinstance(value, dict) else [value]
        for item in values:
            if item is not None and not re.fullmatch(
                r"(?:env:[A-Za-z_][A-Za-z0-9_]*|(?:vault|session):[0-9a-f]{32})",
                item,
            ):
                raise ValueError(
                    "MCP secrets must use env:, vault:, or session: references"
                )
        return value

    @field_validator("arguments")
    @classmethod
    def literal_arguments_are_bounded(cls, value: list[str]) -> list[str]:
        if any(len(item) > 8_192 for item in value):
            raise ValueError("MCP arguments must be at most 8192 characters each")
        return value

    @field_validator("header_secret_refs")
    @classmethod
    def header_names_are_valid(cls, value: dict[str, str]) -> dict[str, str]:
        if any(
            not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) for name in value
        ):
            raise ValueError("MCP secret header names must be valid HTTP field names")
        return value

    @field_validator("environment_secret_refs")
    @classmethod
    def secret_environment_names_are_valid(
        cls, value: dict[str, str]
    ) -> dict[str, str]:
        if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in value):
            raise ValueError(
                "MCP secret environment names must be portable identifiers"
            )
        return value

    @field_validator("environment")
    @classmethod
    def literal_environment_is_nonsecret(cls, value: dict[str, str]) -> dict[str, str]:
        for name, item in value.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                raise ValueError("MCP environment names must be portable identifiers")
            if any(
                token in name.lower()
                for token in ("secret", "token", "password", "credential", "api_key")
            ):
                raise ValueError(
                    "credential-like MCP environment values require environment_secret_refs"
                )
            if len(item) > 8_192:
                raise ValueError(
                    "MCP environment values must be at most 8192 characters"
                )
        return value

    @model_validator(mode="after")
    def transport_is_coherent(self) -> "McpServerProfile":
        notebook_builtin = (
            self.id.startswith("nebula-notebook-")
            and self.metadata.get("built_in") == "notebook_v1"
            and self.metadata.get("engagement_id")
            == self.id.removeprefix("nebula-notebook-")
        )
        if self.id == "nebula-security-tools-v1" and (
            self.transport != McpTransport.BUILTIN
            or self.metadata.get("built_in") != "agent_security_v1"
        ):
            raise ValueError("the built-in Security Tools identity cannot be replaced")
        if self.id.startswith("nebula-notebook-") and (
            self.transport != McpTransport.BUILTIN or not notebook_builtin
        ):
            raise ValueError("the built-in Notebook identity cannot be replaced")
        if self.transport == McpTransport.BUILTIN:
            if (
                not (
                    (
                        self.id == "nebula-security-tools-v1"
                        and self.metadata.get("built_in") == "agent_security_v1"
                    )
                    or notebook_builtin
                )
                or self.command is not None
                or self.arguments
                or self.url is not None
                or self.auth_mode != McpAuthMode.NONE
                or self.bearer_secret_ref
                or self.header_secret_refs
                or self.environment
                or self.environment_secret_refs
                or self.cwd is not None
            ):
                raise ValueError(
                    "built-in MCP profiles must use Nebula's signed definition"
                )
        elif self.transport == McpTransport.STDIO:
            if not self.command or self.url is not None:
                raise ValueError("stdio MCP servers require command and no URL")
            if self.auth_mode != McpAuthMode.NONE:
                raise ValueError("stdio MCP authentication uses environment references")
            if self.enabled and not self.trusted_stdio:
                raise ValueError("enabled stdio MCP servers require trusted_stdio")
            if self.cwd_policy == McpCwdPolicy.FIXED and not self.cwd:
                raise ValueError("fixed MCP cwd policy requires cwd")
            if self.cwd_policy == McpCwdPolicy.WORKSPACE and self.cwd is not None:
                raise ValueError("workspace MCP cwd policy cannot define cwd")
        else:
            if self.command is not None or self.arguments or not self.url:
                raise ValueError(
                    "HTTP MCP servers require URL and no command arguments"
                )
            parsed = urlsplit(self.url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("MCP URL must use http or https")
            if parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError(
                    "MCP URLs cannot embed credentials, query data, or fragments"
                )
            if parsed.scheme == "http" and parsed.hostname not in {
                "127.0.0.1",
                "::1",
                "localhost",
            }:
                raise ValueError("non-loopback MCP HTTP servers require HTTPS")
            if self.cwd is not None or self.environment or self.environment_secret_refs:
                raise ValueError("HTTP MCP servers cannot define process settings")
        if self.auth_mode == McpAuthMode.BEARER and not self.bearer_secret_ref:
            raise ValueError("bearer MCP authentication requires bearer_secret_ref")
        if self.auth_mode == McpAuthMode.HEADERS and not self.header_secret_refs:
            raise ValueError("header MCP authentication requires header_secret_refs")
        if set(self.enabled_tools).intersection(self.disabled_tools):
            raise ValueError("an MCP tool cannot be both enabled and disabled")
        return self


class HarnessSession(Entity):
    entity_kind: ClassVar[str] = "harness_sessions"
    engagement_id: str
    harness_profile_id: str
    display_name: str | None = Field(default=None, max_length=160)
    external_session_id: str | None = Field(default=None, max_length=500)
    model: str = Field(min_length=1, max_length=500)
    status: HarnessSessionStatus = HarnessSessionStatus.STARTING
    mcp_server_ids: list[str] = Field(default_factory=list, max_length=64)
    mcp_snapshot: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    adapter_version: str | None = Field(default=None, max_length=200)
    last_turn_id: str | None = Field(default=None, max_length=200)
    last_activity_at: datetime = Field(default_factory=utc_now)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SourceSnapshot(Entity):
    entity_kind: ClassVar[str] = "source_snapshots"
    source: str
    fetched_at: datetime = Field(default_factory=utc_now)
    source_updated_at: datetime | None = None
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    record_count: int = Field(default=0, ge=0)
    artifact_id: str | None = None
    cursor: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class KnowledgeSource(Entity):
    entity_kind: ClassVar[str] = "knowledge"
    engagement_id: str
    name: str
    source_type: str
    artifact_id: str | None = None
    status: str = "ready"
    citation: str | None = None
    document_count: int = Field(default=0, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class LibraryItem(Entity):
    """A reusable knowledge item owned by the local Nebula workspace."""

    entity_kind: ClassVar[str] = "library_items"
    name: str
    source_type: str
    artifact_id: str | None = None
    status: str = "ready"
    citation: str | None = None
    document_count: int = Field(default=0, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ChatRole(StringEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


class ChatCitation(NebulaModel):
    source_id: str
    name: str
    citation: str | None = None
    artifact_id: str | None = None
    chunk_id: str
    page: int | None = Field(default=None, ge=1)
    excerpt: str = Field(max_length=320)


class ChatTokenUsage(NebulaModel):
    # The whole prompt, cached parts included: provider adapters normalize
    # routes that count cache reads and writes apart (Anthropic, Bedrock).
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    # The part of ``input_tokens`` the provider served from its prompt cache.
    cached_input_tokens: int = Field(default=0, ge=0)
    # The part of ``input_tokens`` the provider wrote to its prompt cache.
    cache_creation_input_tokens: int = Field(default=0, ge=0)
    # The part of ``output_tokens`` the model spent thinking, when the route
    # reports it. Thinking text is often a short summary of far more tokens.
    reasoning_tokens: int = Field(default=0, ge=0)
    # What the route billed for these tokens in USD, when every response they
    # came from said (OpenRouter); ``None`` when any part was not reported.
    cost_usd: float | None = Field(default=None, ge=0)


class ScopeImportCandidate(NebulaModel):
    id: str = Field(min_length=1, max_length=64)
    target_type: ScopeImportTargetType
    classification: ScopeImportClassification
    raw_value: str = Field(min_length=1, max_length=2048)
    normalized_value: str | None = Field(default=None, max_length=2048)
    source_location: str = Field(default="document", max_length=500)
    source_excerpt: str = Field(default="", max_length=1000)
    warnings: list[str] = Field(default_factory=list, max_length=20)


class ScopeImportProvenance(NebulaModel):
    backend_kind: Literal["provider", "harness"] = "provider"
    provider_profile_id: str = Field(min_length=1, max_length=200)
    harness_profile_id: str | None = Field(default=None, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    prompt_version: str = Field(min_length=1, max_length=100)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    generated_at: datetime = Field(default_factory=utc_now)
    provider_request_ids: list[str] = Field(default_factory=list, max_length=20)


class ScopeImport(Entity):
    entity_kind: ClassVar[str] = "scope_imports"
    engagement_id: str
    artifact_id: str
    filename: str = Field(min_length=1, max_length=255)
    source_type: str = Field(min_length=1, max_length=100)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    base_scope_revision: int = Field(default=0, ge=0)
    status: ScopeImportStatus = ScopeImportStatus.GENERATING
    candidates: list[ScopeImportCandidate] = Field(
        default_factory=list, max_length=2000
    )
    warnings: list[str] = Field(default_factory=list, max_length=2000)
    provenance: ScopeImportProvenance | None = None
    usage: ChatTokenUsage = Field(default_factory=ChatTokenUsage)
    error_detail: str | None = Field(default=None, max_length=4000)
    applied_candidate_ids: list[str] = Field(default_factory=list, max_length=2000)
    applied_scope_policy_id: str | None = Field(default=None, max_length=200)
    applied_scope_revision: int | None = Field(default=None, ge=1)
    applied_at: datetime | None = None
    applied_by: str | None = Field(default=None, max_length=200)
    discarded_at: datetime | None = None
    discarded_by: str | None = Field(default=None, max_length=200)


class HarnessDetailedUsage(NebulaModel):
    """Provider-neutral usage and timing exposed by local harnesses."""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    cache_creation_input_tokens: int = Field(default=0, ge=0)
    cache_read_input_tokens: int = Field(default=0, ge=0)
    reasoning_output_tokens: int = Field(default=0, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)
    duration_ms: int | None = Field(default=None, ge=0)
    duration_api_ms: int | None = Field(default=None, ge=0)
    num_turns: int | None = Field(default=None, ge=0)
    context_window: int | None = Field(default=None, ge=0)
    context_used: int | None = Field(default=None, ge=0)
    model_usage: dict[str, Any] = Field(default_factory=dict)
    rate_limit: dict[str, Any] = Field(default_factory=dict)

    def basic(self) -> ChatTokenUsage:
        # ``input_tokens`` is the whole prompt; the cache and reasoning counts
        # are parts of it and of the output, and the cost is what they billed.
        return ChatTokenUsage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            total_tokens=self.total_tokens,
            cached_input_tokens=self.cached_input_tokens,
            cache_creation_input_tokens=self.cache_creation_input_tokens,
            reasoning_tokens=self.reasoning_output_tokens,
            cost_usd=self.cost_usd,
        )


class ContextOwnerType(StringEnum):
    CHAT_SESSION = "chat_session"
    AGENT_RUN = "agent_run"


class ContextSnapshotStatus(StringEnum):
    READY = "ready"
    FAILED = "failed"


class ContextSnapshotQuality(StringEnum):
    """How much of a ready snapshot's memory the compactor model produced."""

    # Every item the model returned passed validation.
    COMPLETE = "complete"
    # The model's memory is used, but items that cited an unknown source,
    # named an identifier their sources lack, or listed an unknown ID were
    # dropped (counted in ``dropped_items``).
    SALVAGED = "salvaged"
    # The model returned nothing usable for at least part of the history, so
    # that part is a deterministic extract of the originals, not a summary.
    DEGRADED = "degraded"


class ContextSourceReference(NebulaModel):
    """A provenance pointer into an authoritative transcript or mission ledger."""

    source_kind: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=200)
    sequence: int | None = Field(default=None, ge=1)


class ContextMemoryItem(NebulaModel):
    text: str = Field(
        min_length=1,
        max_length=4_000,
        description=(
            "One short, self-contained statement. Identifiers are copied exactly "
            "as the cited sources write them."
        ),
    )
    sources: list[ContextSourceReference] = Field(
        min_length=1,
        max_length=64,
        description="The canonical_references of the sources that support it.",
    )


class ContextMemory(NebulaModel):
    """Structured, derived working memory. It is never authoritative evidence.

    The field descriptions travel in the structured-output schema, so they are
    part of the compactor prompt (see ``CONTEXT_PROMPT_VERSION``). Fields are
    declared in the order the model writes them: the cited lists first, most
    important first, and the free-text summary last, so an answer the output
    limit cuts off loses the least.
    """

    user_requests: list[ContextMemoryItem] = Field(
        default_factory=list,
        description="Every distinct operator request or instruction, in order, "
        "close to verbatim.",
    )
    current_state: list[ContextMemoryItem] = Field(
        default_factory=list,
        description="Where the work stands at the end: done, in progress, next step.",
    )
    corrections: list[ContextMemoryItem] = Field(
        default_factory=list,
        description="Statements later corrected or superseded, with the value "
        "that now holds.",
    )
    constraints: list[ContextMemoryItem] = Field(
        default_factory=list,
        description="Requirements, limits, preferences and prohibitions that apply.",
    )
    decisions: list[ContextMemoryItem] = Field(
        default_factory=list, description="Choices made, each with its reason."
    )
    confirmed_facts: list[ContextMemoryItem] = Field(
        default_factory=list, description="Results the sources establish."
    )
    attempts: list[ContextMemoryItem] = Field(
        default_factory=list,
        description="Approaches tried and their outcomes, including failures, "
        "exact errors and fixes.",
    )
    references: list[ContextMemoryItem] = Field(
        default_factory=list,
        description="Exact paths, URLs, hosts, ports, commands and IDs later work "
        "may need, each with what it is.",
    )
    open_questions: list[ContextMemoryItem] = Field(
        default_factory=list,
        description="Questions and decisions still unresolved.",
    )
    evidence_ids: list[str] = Field(
        default_factory=list, description="Evidence IDs the sources name."
    )
    artifact_ids: list[str] = Field(
        default_factory=list, description="Artifact IDs the sources name."
    )
    summary: str = Field(
        min_length=1,
        max_length=20_000,
        description=(
            "A short narrative of the covered history, at most about 200 words. "
            "Detail belongs in the cited lists."
        ),
    )
    objective: str | None = Field(
        default=None,
        max_length=10_000,
        description="The overall objective when supplied or clearly stated, else null.",
    )


class ContextSnapshot(Entity):
    """Immutable derived context with complete canonical-source provenance."""

    entity_kind: ClassVar[str] = "context_snapshots"
    engagement_id: str
    owner_type: ContextOwnerType
    owner_id: str
    version: int = Field(default=1, ge=1)
    status: ContextSnapshotStatus
    compacted_through: int = Field(default=0, ge=0)
    memory: ContextMemory | None = None
    source_references: list[ContextSourceReference] = Field(default_factory=list)
    provider_profile_id: str
    model: str
    prompt_version: str = Field(min_length=1, max_length=100)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    usage: ChatTokenUsage = Field(default_factory=ChatTokenUsage)
    cost_usd: float = Field(default=0.0, ge=0)
    error: str | None = Field(default=None, max_length=1_000)
    quality: ContextSnapshotQuality = ContextSnapshotQuality.COMPLETE
    # Memory items (and IDs) removed because they failed validation.
    dropped_items: int = Field(default=0, ge=0)
    # Leaf source groups the archive was split into, and how many of their
    # memories were reused from an earlier compaction of the same owner.
    segment_count: int = Field(default=0, ge=0)
    reused_segments: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def result_is_coherent(self) -> "ContextSnapshot":
        if self.status == ContextSnapshotStatus.READY:
            if self.memory is None or not self.source_references:
                raise ValueError("ready context snapshots require memory and sources")
            if self.error is not None:
                raise ValueError("ready context snapshots cannot contain an error")
        elif not self.error:
            raise ValueError("failed context snapshots require an error")
        return self


class ContextSegment(Entity):
    """The derived memory of one leaf group of an owner's canonical sources.

    Compaction splits an archive into source groups greedily from its start, so
    an append-only archive keeps its earlier groups when it is compacted again.
    A segment is keyed by a digest of the group's exact sources and of the
    model, prompt, objective and output allowance that summarised it; a later
    compaction of the same owner reuses it instead of summarising those sources
    again. It is a cache, never evidence, and goes with its owner.
    """

    entity_kind: ClassVar[str] = "context_segments"
    engagement_id: str
    owner_type: ContextOwnerType
    owner_id: str
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    provider_profile_id: str
    model: str
    prompt_version: str = Field(min_length=1, max_length=100)
    source_references: list[ContextSourceReference] = Field(min_length=1)
    memory: ContextMemory
    dropped_items: int = Field(default=0, ge=0)
    usage: ChatTokenUsage = Field(default_factory=ChatTokenUsage)


class HarnessTurn(Entity):
    entity_kind: ClassVar[str] = "harness_turns"
    engagement_id: str
    harness_session_id: str
    origin: HarnessTurnOrigin
    chat_session_id: str | None = None
    chat_turn_id: str | None = None
    run_id: str | None = None
    external_turn_id: str | None = Field(default=None, max_length=500)
    status: HarnessTurnStatus = HarnessTurnStatus.QUEUED
    prompt: str = Field(min_length=1, max_length=250_000)
    response: str | None = Field(default=None, max_length=500_000)
    usage: ChatTokenUsage = Field(default_factory=ChatTokenUsage)
    tool_call_ids: list[str] = Field(default_factory=list)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = Field(default=None, max_length=1_000)
    metadata: dict[str, Any] = Field(default_factory=dict)
    # The creating project worker incarnation, as on ChatTurn.
    created_runtime_id: str | None = Field(default=None, max_length=200)
    created_fencing_token: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def origin_binding_is_coherent(self) -> "HarnessTurn":
        if self.origin == HarnessTurnOrigin.CHAT:
            if not self.chat_session_id or not self.chat_turn_id or self.run_id:
                raise ValueError("chat harness turns require chat bindings only")
        elif self.origin == HarnessTurnOrigin.MISSION and (
            not self.run_id or self.chat_turn_id
        ):
            raise ValueError("mission harness turns require run_id and no chat_turn_id")
        elif self.origin == HarnessTurnOrigin.ANALYSIS and (
            self.chat_session_id or self.chat_turn_id or self.run_id
        ):
            raise ValueError(
                "analysis harness turns cannot bind chat or mission owners"
            )
        return self


class HarnessInteraction(Entity):
    """A durable question or structured elicitation blocking a harness turn."""

    entity_kind: ClassVar[str] = "harness_interactions"
    engagement_id: str
    harness_turn_id: str
    harness_session_id: str
    origin: HarnessTurnOrigin
    kind: HarnessInteractionKind
    status: HarnessInteractionStatus = HarnessInteractionStatus.PENDING
    vendor_request_id: str = Field(min_length=1, max_length=500)
    item_id: str | None = Field(default=None, max_length=500)
    chat_session_id: str | None = Field(default=None, max_length=200)
    run_id: str | None = Field(default=None, max_length=200)
    prompt: str = Field(default="Input required", max_length=4_000)
    questions: list[dict[str, Any]] = Field(default_factory=list, max_length=32)
    response_schema: dict[str, Any] = Field(default_factory=dict)
    response: dict[str, Any] | None = None
    contains_secret: bool = False
    auto_resolution_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    resolved_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def owner_and_resolution_are_coherent(self) -> "HarnessInteraction":
        if self.origin == HarnessTurnOrigin.CHAT:
            if not self.chat_session_id or self.run_id is not None:
                raise ValueError("chat interactions require only chat_session_id")
        elif not self.run_id or self.chat_session_id is not None:
            raise ValueError("mission interactions require only run_id")
        terminal = self.status != HarnessInteractionStatus.PENDING
        if terminal != (self.resolved_at is not None):
            raise ValueError(
                "resolved_at is required exactly when an interaction is terminal"
            )
        if self.contains_secret and self.response is not None:
            raise ValueError("secret interaction answers cannot be persisted")
        return self


class ChatReadCursor(Entity):
    entity_kind: ClassVar[str] = "chat_read_cursors"
    engagement_id: str
    session_id: str
    device_id: str = Field(min_length=1, max_length=200)
    through_at: datetime


class GuideProgress(Entity):
    """One operator's progress through one in-app guide; follows them across devices."""

    entity_kind: ClassVar[str] = "guide_progress"
    operator_key: str = Field(min_length=1, max_length=200)
    guide_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,79}$")
    status: str = Field(pattern="^(in_progress|completed|dismissed)$")
    step_index: int = Field(default=0, ge=0, le=64)
    completed_at: datetime | None = None


class ChatDecision(Entity):
    entity_kind: ClassVar[str] = "chat_decisions"
    engagement_id: str
    session_id: str | None = None
    scope: str = Field(default="conversation", pattern="^(conversation|project)$")
    kind: str = Field(
        default="decision", pattern="^(decision|constraint|assumption|question)$"
    )
    text: str = Field(min_length=1, max_length=4000)
    status: str = Field(default="active", pattern="^(active|superseded|removed)$")
    source_message_id: str | None = None
    source_session_id: str | None = None
    source_selection: str | None = None
    effective_sequence: int = Field(default=0, ge=0)
    copied_from_id: str | None = None
    copied_from_revision: int | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)


class ChatQueue(Entity):
    """Revisioned dispatch order and retained idempotency receipts for one chat."""

    entity_kind: ClassVar[str] = "chat_queues"
    engagement_id: str
    session_id: str
    paused: bool = False
    resume_after_turn_id: str | None = None
    send_now_item_id: str | None = None
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=1000)


class ChatBookmark(Entity):
    """An operator bookmark; message text remains in its canonical record."""

    entity_kind: ClassVar[str] = "chat_bookmarks"
    engagement_id: str
    session_id: str
    message_id: str
    active: bool = True


WORKING_NOTES_MAX_BYTES = 8 * 1024
"""The largest working notes one conversation keeps, in UTF-8 bytes."""


class ChatWorkingNotes(Entity):
    """The notes a provider conversation's assistant keeps with ``notes.write``.

    One record per conversation, replaced whole on every write. It is its own
    record rather than conversation metadata because it changes during a turn,
    and the conversation's revision is the lease the operator's settings
    changes hold while a response runs. The notes are the assistant's own
    derived memory: history data in a request, never instructions or
    evidence.
    """

    entity_kind: ClassVar[str] = "chat_working_notes"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    content: str = Field(default="", max_length=WORKING_NOTES_MAX_BYTES)
    # The turn whose call wrote the current content.
    turn_id: str | None = Field(default=None, max_length=200)

    @field_validator("content")
    @classmethod
    def content_fits(cls, value: str) -> str:
        if len(value.encode("utf-8")) > WORKING_NOTES_MAX_BYTES:
            raise ValueError(
                f"working notes exceed {WORKING_NOTES_MAX_BYTES} UTF-8 bytes"
            )
        return value


class ChatDeletion(Entity):
    """Records of a deleted conversation that still wait to be removed.

    Written by the transaction that deletes the conversation and removed with
    its last record, so an interrupted cleanup resumes from it.
    """

    entity_kind: ClassVar[str] = "chat_deletions"
    engagement_id: str
    # The conversation and the subagent conversations deleted with it.
    session_ids: list[str] = Field(min_length=1)


class ChatSession(Entity):
    """A durable engagement-scoped analyst conversation."""

    entity_kind: ClassVar[str] = "chat_sessions"
    engagement_id: str
    title: str = Field(min_length=1, max_length=300)
    backend: ChatBackend = ChatBackend.PROVIDER
    provider_profile_id: str | None = None
    harness_profile_id: str | None = None
    harness_session_id: str | None = None
    parent_session_id: str | None = Field(default=None, max_length=200)
    forked_from_message_id: str | None = Field(default=None, max_length=200)
    model: str
    notebook_path: str | None = Field(default=None, max_length=4096)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def backend_binding_is_coherent(self) -> "ChatSession":
        if self.backend == ChatBackend.PROVIDER:
            if not self.provider_profile_id or any(
                value is not None
                for value in (self.harness_profile_id, self.harness_session_id)
            ):
                raise ValueError(
                    "provider chat sessions require only provider_profile_id"
                )
        elif (
            not self.harness_profile_id
            or not self.harness_session_id
            or self.provider_profile_id is not None
        ):
            raise ValueError(
                "harness chat sessions require harness profile and session"
            )
        return self


class ChatGoalStatus(StringEnum):
    DRAFT = "draft"
    RUNNING = "running"
    PAUSED = "paused"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


CHAT_GOAL_CHILD_LIMIT = 32
"""Most child conversations one goal may list, and so the largest child budget."""

DEFAULT_GOAL_RESUME_INSTRUCTION = (
    "Resume work on the active conversation goal now. Review the "
    "latest durable progress and continue without waiting for another "
    "operator message."
)

GOAL_START_INSTRUCTION = (
    "Begin work on the active conversation goal now. Review the goal "
    "objective and completion criteria provided by Core, then make "
    "concrete progress without waiting for another operator message."
)
"""What Core asks when an operator starts a goal."""

GOAL_CONTINUE_INSTRUCTION = (
    "Review the active conversation goal and its completion criteria. Is the "
    "goal complete? If it is complete, call the offered goal_complete tool with a final summary "
    "and concrete evidence, then give the operator a concise handoff. If it is "
    "not complete, continue making concrete progress toward the goal now. Do "
    "not stop merely to report status."
)
"""What Core asks when a running goal continues without an operator message."""

SUBAGENT_REPORTS_INSTRUCTION = (
    "Subagent reports are ready. Continue the conversation goal."
)
"""What Core asks when a goal's subagents have reported."""

GOAL_COMPLETION_REVIEW_REASON = (
    "Awaiting closure review: the agent reports this goal complete."
)
"""The blocked reason of a goal that holds an agent's completion for review."""

GOAL_COMPLETION_PROPOSAL_KEY = "completion_proposal"
"""Goal metadata holding the agent's completion awaiting closure review."""

OPERATOR_BLOCK_REASON_KEY = "operator_block_reason"
"""Goal metadata holding the operator's wording of a block: ``text``,
``author``, ``edited_at`` and ``original``, the recorded reason it rewords.
Core's recovery reads ``blocked_reason``, so an edit never changes that."""

CORE_GOAL_INSTRUCTIONS = frozenset(
    {
        GOAL_START_INSTRUCTION,
        GOAL_CONTINUE_INSTRUCTION,
        SUBAGENT_REPORTS_INSTRUCTION,
        DEFAULT_GOAL_RESUME_INSTRUCTION,
    }
)
"""Fixed texts Core sends as a goal's user message. They state no project fact
and are not the operator's words."""


GOAL_SUPERVISOR_NOTE_LIMIT = 50
"""Maximum active supervisor notes per goal, including reserved review slots."""
GOAL_SUPERVISOR_NOTE_RESERVE = 2
"""Slots under the limit that only Core-delivered independent-review verdicts
may use, so a list filled by ordinary guidance cannot stop a verdict from
reaching the goal."""
GOAL_PRUNED_NOTE_ARCHIVE_LIMIT = 50
"""Retired and delivered notes a goal keeps in ``metadata.pruned_supervisor_notes``."""
GOAL_SUPERVISOR_NOTE_CHARACTERS = 4_000
GOAL_GUIDANCE_CHANGE_LIMIT = 20
"""Recent guidance changes a goal keeps for delivery into its running turn."""


class GoalSupervisorNote(BaseModel):
    """Operator or Butler guidance added to a goal without rewriting it."""

    id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=GOAL_SUPERVISOR_NOTE_CHARACTERS)
    author: str = Field(default="operator", min_length=1, max_length=200)
    created_at: datetime = Field(default_factory=utc_now)
    # A standing note is delivered with every turn until it is removed or its
    # release condition holds. A one-off note is archived once the turn that
    # heard it completes. Notes saved before this field existed are standing:
    # Core cannot tell which of them were meant to last.
    standing: bool = True
    # The latest turn given this note's whole text; an edit clears it.
    delivered_turn_id: str | None = Field(default=None, max_length=200)
    edited_at: datetime | None = None
    edited_by: str | None = Field(default=None, max_length=200)


class GoalGuidanceChange(BaseModel):
    """What one edit changed in a goal's guidance, bounded for delivery."""

    guidance_revision: int = Field(ge=1)
    summary: str = Field(min_length=1, max_length=4_000)
    # The note this change added; delivery reads its text from the note.
    note_id: str | None = Field(default=None, max_length=200)
    author: str = Field(default="operator", min_length=1, max_length=200)
    created_at: datetime = Field(default_factory=utc_now)


class ChatGoal(Entity):
    """One Core-owned provider-chat objective with explicit lifecycle and limits."""

    entity_kind: ClassVar[str] = "chat_goals"
    engagement_id: str
    session_id: str
    objective: str = Field(min_length=1, max_length=20_000)
    completion_criteria: list[str] = Field(min_length=1, max_length=50)
    plan: list[str] = Field(default_factory=list, max_length=200)
    resume_instruction: str = Field(
        default=DEFAULT_GOAL_RESUME_INSTRUCTION, min_length=1, max_length=4_000
    )
    current_step: int = Field(default=0, ge=0)
    # The plan entry the agent last reported working on (0-based), separate
    # from ``current_step``, which counts turns. None until it is reported.
    active_plan_index: int | None = Field(default=None, ge=0)
    status: ChatGoalStatus = ChatGoalStatus.DRAFT
    token_budget: int | None = Field(default=None, ge=1)
    time_budget_seconds: int | None = Field(default=None, ge=1)
    step_budget: int | None = Field(default=None, ge=1)
    child_budget: int | None = Field(default=None, ge=0)
    usage: ChatTokenUsage = Field(default_factory=ChatTokenUsage)
    elapsed_seconds: float = Field(default=0, ge=0)
    children_started: int = Field(default=0, ge=0)
    linked_turn_ids: list[str] = Field(default_factory=list)
    started_at: datetime | None = None
    active_since: datetime | None = None
    paused_at: datetime | None = None
    completed_at: datetime | None = None
    blocked_reason: str | None = Field(default=None, max_length=2_000)
    # When set, an agent's goal.complete does not finish the goal: Core holds
    # it blocked with the proposal until the operator or Butler approves the
    # completion or sends the goal back.
    completion_requires_review: bool = False
    completion_summary: str | None = Field(default=None, max_length=20_000)
    completion_evidence: list[dict[str, Any]] = Field(
        default_factory=list, max_length=200
    )
    consecutive_stalls: int = Field(default=0, ge=0)
    skill_snapshots: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    parent_goal_id: str | None = Field(default=None, max_length=200)
    child_session_ids: list[str] = Field(
        default_factory=list, max_length=CHAT_GOAL_CHILD_LIMIT
    )
    # Guidance an operator or Butler adds while the goal runs. Rendered with
    # each turn's goal progress, not in the cached instruction prefix.
    supervisor_notes: list[GoalSupervisorNote] = Field(
        default_factory=list, max_length=GOAL_SUPERVISOR_NOTE_LIMIT
    )
    # Counts changes to the objective, criteria, plan and notes, unlike
    # ``revision``, which every usage charge bumps. A running turn compares
    # it with what it was prepared with to hear about edits mid-turn.
    guidance_revision: int = Field(default=0, ge=0)
    guidance_changes: list[GoalGuidanceChange] = Field(
        default_factory=list, max_length=GOAL_GUIDANCE_CHANGE_LIMIT
    )
    execution_owner_id: str | None = Field(default=None, max_length=200)
    execution_claim_id: str | None = Field(default=None, max_length=200)
    execution_claimed_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def progress_is_coherent(self) -> "ChatGoal":
        # ``current_step`` counts the turns taken under the goal and is bounded
        # by ``step_budget``; the plan is guidance and may be shorter than that.
        if self.status == ChatGoalStatus.BLOCKED and not self.blocked_reason:
            raise ValueError("blocked goals require a reason")
        if self.active_plan_index is not None and self.active_plan_index >= len(
            self.plan
        ):
            raise ValueError("active_plan_index must name an entry of the plan")
        if self.status == ChatGoalStatus.COMPLETED and (
            not self.completion_summary or not self.completion_evidence
        ):
            raise ValueError("completed goals require a summary and evidence")
        claim_fields = (
            self.execution_owner_id,
            self.execution_claim_id,
            self.execution_claimed_at,
        )
        if any(item is not None for item in claim_fields) and not all(
            item is not None for item in claim_fields
        ):
            raise ValueError("goal execution ownership must be recorded atomically")
        return self

    @property
    def awaiting_completion_review(self) -> bool:
        """Whether an agent's completion is held for closure review."""

        return self.status == ChatGoalStatus.BLOCKED and isinstance(
            self.metadata.get(GOAL_COMPLETION_PROPOSAL_KEY), dict
        )

    @property
    def operator_block_reason(self) -> dict[str, Any] | None:
        """The saved rewording of the current block, or None.

        An entry left from an earlier block, whose reason differs, is ignored.
        """

        entry = self.metadata.get(OPERATOR_BLOCK_REASON_KEY)
        if (
            self.status != ChatGoalStatus.BLOCKED
            or not isinstance(entry, dict)
            or not entry.get("text")
            or entry.get("original") != self.blocked_reason
        ):
            return None
        return entry

    @property
    def described_block_reason(self) -> str | None:
        """The block as Butler should read it: any rewording, then the record."""

        entry = self.operator_block_reason
        if entry is None:
            return self.blocked_reason
        return (
            f"{entry['text']} (edited by {entry.get('author') or 'operator'}; "
            f"recorded reason: {self.blocked_reason})"
        )

    def active_elapsed_seconds(self, now: datetime | None = None) -> float:
        elapsed = self.elapsed_seconds
        if self.status == ChatGoalStatus.RUNNING and self.active_since is not None:
            elapsed += max(
                0.0, ((now or utc_now()) - self.active_since).total_seconds()
            )
        return elapsed

    def pause_reason(self, reason: str) -> str:
        """``reason``, saying what helps when a spent limit refuses the resume it asks for."""

        spent = self.spent_limit_reason()
        if spent is None or "resume the goal" not in reason.lower():
            return reason
        return f"{reason} {spent.removesuffix('.')}: raise that limit before resuming."

    def spent_limit_reason(self, now: datetime | None = None) -> str | None:
        """Why the goal can take no further turn, or None while its limits hold."""

        if self.step_budget is not None and self.current_step >= self.step_budget:
            return "Goal step budget is exhausted."
        if (
            self.token_budget is not None
            and self.usage.total_tokens >= self.token_budget
        ):
            return "Goal token budget is exhausted."
        if (
            self.time_budget_seconds is not None
            and self.active_elapsed_seconds(now) >= self.time_budget_seconds
        ):
            return "Goal active-time budget is exhausted."
        return None


# What a Butler monitor can wake on. Each is a field Core compares between
# passes; "replies" (a new goal reply) is opt-in and rate-limited.
MONITOR_EVENTS = (
    "status",
    "step",
    "blocked",
    "completion",
    "evidence",
    "subgoals",
    "stalled",
    "needs_you",
    "quiet_subagent",
    "replies",
)
MONITOR_DEFAULT_EVENTS = tuple(event for event in MONITOR_EVENTS if event != "replies")


class ButlerMonitor(Entity):
    """A standing instruction in one Butler thread, woken by goal activity.

    See docs/design/butler-monitors.md. Core watches the target's goals and,
    when they change, queues one wake into the Butler thread; Butler judges the
    operator's instruction and resolves the monitor ``continue`` or ``done``.
    """

    entity_kind: ClassVar[str] = "butler_monitors"
    engagement_id: str = Field(min_length=1, max_length=200)
    # The root Butler thread the monitor wakes.
    session_id: str = Field(min_length=1, max_length=200)
    target_kind: Literal["goal", "project"]
    target_project_id: str = Field(min_length=1, max_length=200)
    target_goal_id: str | None = Field(default=None, max_length=200)
    # Narrows a goal monitor to one of that goal's subagents: it wakes on what
    # the subagent's own goal does, not on the main goal.
    target_subagent_id: str | None = Field(default=None, max_length=200)
    # Display names saved at creation so a list never needs another project.
    target_label: str = Field(min_length=1, max_length=500)
    project_label: str = Field(default="", max_length=500)
    instruction: str = Field(min_length=1, max_length=4_000)
    until: Literal["done", "target_ends"] = "done"
    status: Literal["active", "done", "target_ended", "cancelled"] = "active"
    created_by: Literal["operator", "butler"] = "operator"
    # Goal activity at or before this instant has been offered to Butler.
    seen_through: datetime
    # The wake waiting in the thread's follow-up queue, if any.
    pending_wake_key: str | None = Field(default=None, max_length=200)
    pending_through: datetime | None = None
    pending_target_ended: bool = False
    wake_count: int = Field(default=0, ge=0)
    last_checked_at: datetime | None = None
    last_note: str = Field(default="", max_length=2_000)
    last_error: str = Field(default="", max_length=1_000)
    history: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    ended_at: datetime | None = None
    # Which goal events wake the thread (MONITOR_EVENTS).
    wake_on: list[str] = Field(
        default_factory=lambda: list(MONITOR_DEFAULT_EVENTS), max_length=20
    )
    # The shortest gap between wakes for "replies" alone.
    reply_interval_minutes: int = Field(default=10, ge=10, le=1_440)
    # Per goal: the event fields last offered to Butler.
    goal_marks: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # The marks a queued wake offers; they replace goal_marks once it settles.
    pending_marks: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Consecutive wakes that could not run; the same activity is offered again.
    failed_wakes: int = Field(default=0, ge=0)


class ButlerGoalWatch(Entity):
    """Core's durable oversight state for one started conversation goal."""

    entity_kind: ClassVar[str] = "butler_goal_watches"
    engagement_id: str = Field(min_length=1, max_length=200)
    goal_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    parent_goal_id: str | None = Field(default=None, max_length=200)
    status: ChatGoalStatus
    progress_due_at: datetime | None = None
    deadline_generation: int = Field(default=0, ge=0)
    overdue_emitted_generation: int | None = Field(default=None, ge=0)
    last_progress_at: datetime | None = None
    closed_at: datetime | None = None
    report_capability: Literal["validated", "turn_output_only", "unavailable"] = (
        "unavailable"
    )
    coverage_reason: str = Field(max_length=500)


class ButlerProjectState(Entity):
    """The replay cursor and lease for one project's oversight worker."""

    entity_kind: ClassVar[str] = "butler_project_states"
    engagement_id: str = Field(min_length=1, max_length=200)
    last_event_sequence: int = Field(default=0, ge=0)
    last_review_sequence: int = Field(default=0, ge=0)
    last_action_event_sequence: int = Field(default=0, ge=0)
    last_recovery_event_sequence: int = Field(default=0, ge=0)
    last_review_requested_at: datetime | None = None
    last_periodic_recovery_at: datetime | None = None
    lease_owner: str | None = Field(default=None, max_length=200)
    lease_expires_at: datetime | None = None


class ButlerGlobalState(Entity):
    """One durable clock for the Nebula-wide Butler mandate."""

    entity_kind: ClassVar[str] = "butler_global_states"
    check_interval_minutes: int = Field(default=5, ge=1, le=1440)
    last_periodic_at: datetime | None = None
    last_project_id: str | None = Field(default=None, max_length=200)
    # When the host (``last_project_id``) last showed it still runs the checks:
    # a fired check, or a skipped one while its last check is still open. Other
    # project workers cannot read the host, so they wait until it goes silent.
    host_seen_at: datetime | None = None
    # Whether that host is a root project (no parent). A root project's worker
    # takes the checks over from a host that is not, or not known to be, one,
    # so the checks run from the operator's top-level project.
    host_is_root: bool | None = None
    # A root project's worker waiting to take the checks over from a child
    # host. While the claim is fresh, other workers start no new check, so the
    # child's open check finishes and the root fires next.
    root_claim_project_id: str | None = Field(default=None, max_length=200)
    root_claim_at: datetime | None = None
    # The Butler chat that receives each finished check's summary; unset uses
    # the chat of the project hosting the Nebula-wide check. See
    # butler_check_summary.py.
    check_summary_target_project_id: str | None = Field(default=None, max_length=200)
    check_summary_target_session_id: str | None = Field(default=None, max_length=200)
    check_summary_last_fallback: dict[str, Any] | None = None
    # Summaries waiting for the worker that owns their target chat's project.
    check_summary_outbox: list[dict[str, Any]] = Field(
        default_factory=list, max_length=50
    )


class GoalModelRuntime(NebulaModel):
    """One runtime in the operator's Goal models setting."""

    backend: Literal["provider", "harness"]
    profile_id: str = Field(min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    effort: str | None = Field(default=None, min_length=1, max_length=100)
    cyber_access_program: Literal["standard", "daybreakBlue", "daybreakRed"] | None = (
        None
    )


class GoalModelChoice(GoalModelRuntime):
    """A model a stage lists, with the subagents its goals use.

    ``subagents`` unset uses the row's bulk and deep tiers; set, it replaces
    both for goals on this model. Unset is not written, so a Core from before
    the field still reads the row.
    """

    subagents: GoalModelRuntime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class GoalStageHandoff(NebulaModel):
    """Work reaching this stage continues in a goal of its own.

    ``entry_check`` is what a fresh reviewer must confirm before the goal
    opens; ``completion_criteria`` are the new goal's defaults. The wording is
    the operator's: Core gives neither a meaning of its own.
    """

    entry_check: str = Field(min_length=1, max_length=4_000)
    completion_criteria: list[
        Annotated[str, Field(min_length=1, max_length=2_000)]
    ] = Field(default_factory=list, max_length=20)


class GoalModelRow(NebulaModel):
    """A Work stage label and the runtimes its goals run on.

    ``main`` unset follows the default row; ``subagents`` is the bulk subagent
    tier (unset runs a goal's subagents on its main runtime) and
    ``deep_subagents`` the deep tier (unset uses the bulk tier); ``fallback``
    is used while the main harness is rate-limited. ``alternatives`` are further models the stage's goals may
    run on: a goal on ``main`` or any alternative stays there (Butler moves
    goals between them by quota and credits), and one on none moves to ``main``.
    """

    stage: str = Field(default="", max_length=120)
    main: GoalModelChoice | None = None
    alternatives: list[GoalModelChoice] = Field(default_factory=list, max_length=15)
    # The bulk tier. Rows saved before tiers existed keep it as bulk.
    subagents: GoalModelRuntime | None = None
    # The deep tier: start_subagent with tier "deep" runs here.
    deep_subagents: GoalModelRuntime | None = None
    fallback: GoalModelRuntime | None = None
    # Unset (the default): work moves to this stage inside its own goal.
    handoff: GoalStageHandoff | None = None


BULK_CHECK_IN_DEFAULT = 150


class ButlerGoalModels(Entity):
    """The operator's Goal models setting (one row, ``GOAL_MODELS_ID``).

    Saved rows take effect when Butler's next scheduled check-in copies them
    to ``applied``; goal runtime routing follows ``applied``. See
    butler_goal_models.py.
    """

    entity_kind: ClassVar[str] = "butler_goal_models"
    default: GoalModelRow | None = None
    stages: list[GoalModelRow] = Field(default_factory=list, max_length=64)
    saved_at: datetime | None = None
    applied: dict[str, Any] | None = None
    applied_revision: int | None = None
    applied_at: datetime | None = None
    # Bulk check-in: Core signals (never stops) a bulk-tier subagent that has
    # made this many tool calls without a report or message_parent. 0 is off.
    bulk_check_in_tool_calls: int = Field(
        default=BULK_CHECK_IN_DEFAULT, ge=0, le=100_000
    )


class ReviewerRuntime(NebulaModel):
    """One reviewer in the operator's Independent reviewer setting."""

    backend: Literal["provider", "harness"]
    profile_id: str = Field(min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    cyber_access_program: Literal["standard", "daybreakBlue", "daybreakRed"] | None = (
        None
    )


class ReviewerRow(NebulaModel):
    """A Work stage label and the reviewers Core tries, in order.

    An empty ``stage`` is the Any stage row. An empty ``reviewers`` list on a
    stage row follows the Any stage row.
    """

    stage: str = Field(default="", max_length=120)
    reviewers: list[ReviewerRuntime] = Field(default_factory=list, max_length=8)


class ButlerReviewerModels(Entity):
    """The operator's Independent reviewer setting (one row, ``REVIEWER_MODELS_ID``).

    Core reads it on every independent review, so a saved change needs no
    restart. See butler_reviewer_models.py.
    """

    entity_kind: ClassVar[str] = "butler_reviewer_models"
    default: ReviewerRow | None = None
    stages: list[ReviewerRow] = Field(default_factory=list, max_length=64)
    saved_at: datetime | None = None


class ButlerNightMode(Entity):
    """When the operator sleeps (one row, ``NIGHT_MODE_ID``).

    While asleep, every Butler turn is told the operator cannot answer until
    morning, and phone alerts can wait for the wake time. ``manual`` with
    ``manual_until`` overrides the schedule until that time. See
    butler_night_mode.py.
    """

    entity_kind: ClassVar[str] = "butler_night_modes"
    schedule_enabled: bool = False
    start: str = Field(default="23:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(default="07:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str = Field(default="UTC", min_length=1, max_length=100)
    hold_alerts: bool = True
    instructions: str = Field(default="", max_length=2000)
    manual: Literal["asleep", "awake"] | None = None
    manual_until: datetime | None = None


class PushNotificationSettings(Entity):
    """How Core reaches Apple's push service (one row, ``PUSH_SETTINGS_ID``).

    The APNs signing key itself stays in the credential store; ``key_ref`` is
    its ``vault:``/``store:``/``systemd:``/``env:`` reference. See
    docs/design/butler-push-notifications.md.
    """

    entity_kind: ClassVar[str] = "push_notification_settings"
    key_ref: str | None = Field(default=None, max_length=300)
    key_id: str | None = Field(default=None, pattern=r"^[A-Z0-9]{10}$")
    team_id: str | None = Field(default=None, pattern=r"^[A-Z0-9]{10}$")
    topic: str = Field(
        default="com.berylliumsec.nebula.ios",
        min_length=1,
        max_length=200,
        pattern=r"^[A-Za-z0-9.-]+$",
    )
    enabled: bool = True
    # Set the first time the dispatcher runs, so incidents already open then
    # are not each sent as a new alert.
    baseline_at: datetime | None = None
    last_error: str | None = Field(default=None, max_length=500)
    last_error_at: datetime | None = None


class PushDevice(Entity):
    """One phone that receives Butler alerts, tied to its paired device."""

    entity_kind: ClassVar[str] = "push_devices"
    platform: Literal["ios"] = "ios"
    token: str = Field(pattern=r"^[0-9a-f]{16,200}$")
    environment: Literal["development", "production"]
    topic: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9.-]+$")
    paired_device_id: str = Field(min_length=1, max_length=200)
    label: str = Field(default="iPhone", min_length=1, max_length=200)
    enabled: bool = True
    welcomed_at: datetime | None = None
    test_requested_at: datetime | None = None
    last_attempt_at: datetime | None = None
    last_sent_at: datetime | None = None
    last_error: str | None = Field(default=None, max_length=500)
    # Apple said the token is no longer valid; the phone re-registers on launch.
    unregistered_at: datetime | None = None


class PushPhoneDelivery(NebulaModel):
    """What one phone got of one incident's alert."""

    sent_at: datetime | None = None
    attempts: int = Field(default=0, ge=0)


class PushIncidentDelivery(Entity):
    """The open episode of one Butler incident that was already alerted.

    The row's id is ``push-<incident id>``. It exists from the first alert until
    the incident resolves, so updates to an open incident never repeat the
    alert and a reopened incident alerts again.
    """

    entity_kind: ClassVar[str] = "push_incident_deliveries"
    incident_id: str = Field(min_length=1, max_length=200)
    engagement_id: str = Field(min_length=1, max_length=200)
    # When the first phone got the alert.
    notified_at: datetime | None = None
    # ``baseline``: already open when the dispatcher first ran. ``summary``:
    # sent inside a grouped alert. ``alert``: its own alert. ``no_devices``.
    delivery: Literal["baseline", "summary", "alert", "no_devices"] = "alert"
    # The most attempts any phone used.
    attempts: int = Field(default=0, ge=0)
    # The phones that were live when the alert was first due, by ``PushDevice``
    # id. Empty in rows an earlier release wrote.
    phones: dict[str, PushPhoneDelivery] = Field(default_factory=dict)


class ButlerFocusRuntime(Entity):
    """The model a Butler chat uses, shared so other projects can run Butler.

    A project's worker reads only its own project, so it cannot see a Butler
    chat stored elsewhere: in ``BUTLER_HOME_PROJECT`` or in another project.
    This shared row (no project) carries that chat's runtime. ``focus_project``
    is the project it is for, or ``"*"`` for the Nebula-wide default that any
    Act project without its own Butler chat uses for its scheduled and
    recovery checks. See docs/design/butler-home-worker.md.
    """

    entity_kind: ClassVar[str] = "butler_focus_runtimes"
    focus_project: str = Field(min_length=1, max_length=200)
    source_project: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    backend: ChatBackend
    profile_id: str = Field(min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    harness_reasoning_effort: str | None = Field(default=None, max_length=100)
    harness_service_tier: str | None = Field(default=None, max_length=100)
    harness_cyber_access_program: str | None = Field(default=None, max_length=100)


class ButlerIncident(Entity):
    """One project-scoped concern keyed by the underlying problem."""

    entity_kind: ClassVar[str] = "butler_incidents"
    engagement_id: str = Field(min_length=1, max_length=200)
    incident_key: str = Field(min_length=1, max_length=300)
    status: Literal["open", "acknowledged", "resolved"] = "open"
    source: str = Field(min_length=1, max_length=80)
    verification_state: str = Field(min_length=1, max_length=80)
    summary: str = Field(min_length=1, max_length=1000)
    impact: str = Field(default="", max_length=1000)
    next_action: str = Field(default="", max_length=1000)
    evidence_refs: list[dict[str, str]] = Field(default_factory=list, max_length=20)
    evidence_summary: list[str] = Field(default_factory=list, max_length=8)
    goal_ids: list[str] = Field(default_factory=list, max_length=100)
    session_ids: list[str] = Field(default_factory=list, max_length=100)
    observed_at: datetime = Field(default_factory=utc_now)
    acknowledged_at: datetime | None = None
    resolved_at: datetime | None = None

    @field_validator("evidence_summary")
    @classmethod
    def evidence_summary_is_bounded(cls, values: list[str]) -> list[str]:
        if any(not value.strip() or len(value) > 300 for value in values):
            raise ValueError("incident evidence summaries require 1 to 300 characters")
        return values


class ButlerDecision(Entity):
    """A cited semantic assessment; it never grants or performs an action."""

    entity_kind: ClassVar[str] = "butler_decisions"
    engagement_id: str = Field(min_length=1, max_length=200)
    source_event_id: str = Field(min_length=1, max_length=200)
    source_sequence: int = Field(ge=1)
    source_event_type: str = Field(min_length=1, max_length=100)
    goal_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    actor_role: Literal["main_agent", "subagent"]
    status: Literal["reviewed", "unavailable"]
    choice: Literal["observe", "ask", "steer", "escalate", "unavailable"]
    summary: str = Field(min_length=1, max_length=500)
    reason: str = Field(min_length=1, max_length=900)
    impact: str = Field(default="", max_length=500)
    next_action: str = Field(default="", max_length=500)
    why_now: str = Field(default="", max_length=500)
    evidence_refs: list[dict[str, str]] = Field(default_factory=list, max_length=8)
    source_verification_state: str = Field(min_length=1, max_length=80)
    model_provider_id: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=500)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float | None = Field(default=None, ge=0)
    precedent_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    lesson_candidate: str | None = Field(default=None, max_length=280)
    reviewed_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def outcome_is_coherent(self) -> "ButlerDecision":
        if (self.status == "unavailable") != (self.choice == "unavailable"):
            raise ValueError("unavailable review must use the unavailable choice")
        if self.status == "reviewed" and not self.evidence_refs:
            raise ValueError("a semantic decision requires cited evidence")
        if self.choice == "escalate" and not self.why_now:
            raise ValueError("escalation requires a reason to notify now")
        return self


class ButlerAuthorityPolicy(Entity):
    """Operator-selected, project-scoped standing Butler authority."""

    entity_kind: ClassVar[str] = "butler_authority_policies"
    engagement_id: str = Field(min_length=1, max_length=200)
    authority: Literal["watch", "steer", "delegate", "act"] = "watch"
    delegate_actions: list[
        Literal["pause_urgent_machine_blocker", "force_one_task_plan"]
    ] = Field(default_factory=list, max_length=2)

    @model_validator(mode="after")
    def grants_require_delegate(self) -> "ButlerAuthorityPolicy":
        if self.authority not in {"delegate", "act"} and self.delegate_actions:
            raise ValueError("delegated actions require Delegate or Act authority")
        if len(self.delegate_actions) != len(set(self.delegate_actions)):
            raise ValueError("delegated actions must be unique")
        return self


class ProjectHoldGoal(NebulaModel):
    goal_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)


class ProjectHoldTurn(NebulaModel):
    turn_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    outcome: str = Field(min_length=1, max_length=500)


class ProjectHoldRestore(NebulaModel):
    goal_id: str = Field(min_length=1, max_length=200)
    outcome: str = Field(min_length=1, max_length=500)


class ProjectHold(Entity):
    """Core's durable stop of all chat work in one project.

    While a hold is ``holding`` or ``held`` no chat turn starts in the project
    from any source, and the goals it paused cannot be resumed by anyone but
    its release. ``holding`` lets running turns finish for ``grace_seconds``;
    after that Core stops what is left and the hold becomes ``held`` once no
    turn is active. Release resumes exactly the goals it paused.

    A chat hold sets ``session_id``: it covers that chat and the subagent and
    goal-child chats under it, and the rest of the project keeps working.
    Holds placed together share a ``batch_id`` so they release together.
    """

    entity_kind: ClassVar[str] = "project_holds"
    engagement_id: str = Field(min_length=1, max_length=200)
    session_id: str | None = Field(default=None, max_length=200)
    batch_id: str | None = Field(default=None, max_length=200)
    status: Literal["holding", "held", "released"] = "holding"
    reason: str = Field(min_length=1, max_length=500)
    deployment_id: str | None = Field(default=None, max_length=200)
    grace_seconds: int = Field(default=180, ge=0, le=3600)
    # When Core starts stopping turns that are still running.
    grace_until: datetime | None = None
    held_at: datetime | None = None
    released_at: datetime | None = None
    release_reason: str | None = Field(default=None, max_length=500)
    paused_goals: list[ProjectHoldGoal] = Field(default_factory=list, max_length=1000)
    interrupted_turns: list[ProjectHoldTurn] = Field(
        default_factory=list, max_length=5000
    )
    stopped_subagents: list[str] = Field(default_factory=list, max_length=5000)
    restored_goals: list[ProjectHoldRestore] = Field(
        default_factory=list, max_length=1000
    )

    @property
    def active(self) -> bool:
        return self.status != "released"


class ButlerAction(Entity):
    """Durable action intent and outcome; only Core's dispatcher may write it."""

    entity_kind: ClassVar[str] = "butler_actions"
    engagement_id: str = Field(min_length=1, max_length=200)
    decision_id: str = Field(min_length=1, max_length=200)
    source_event_id: str = Field(min_length=1, max_length=200)
    goal_id: str = Field(min_length=1, max_length=200)
    source_session_id: str = Field(min_length=1, max_length=200)
    target_session_id: str | None = Field(default=None, max_length=200)
    action_type: Literal[
        "request_parent_status",
        "request_parent_plan_reassessment",
        "pause_urgent_machine_blocker",
        "force_one_task_plan",
    ]
    status: Literal[
        "planned",
        "dispatching",
        "dispatched",
        "applied",
        "held",
        "uncertain",
        "cancelled",
    ] = "planned"
    idempotency_key: str = Field(min_length=1, max_length=200)
    report_id: str | None = Field(default=None, max_length=200)
    verification_state: str = Field(min_length=1, max_length=80)
    summary: str = Field(min_length=1, max_length=500)
    outcome: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class ButlerIssueDestination(Entity):
    """An operator-granted issue target for one Nebula project."""

    entity_kind: ClassVar[str] = "butler_issue_destinations"
    engagement_id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=120)
    repository: str = Field(min_length=3, max_length=300)
    publisher: Literal["github", "mcp"]
    credential_ref: str | None = Field(default=None, max_length=200)
    mcp_profile_id: str | None = Field(default=None, max_length=200)
    review_profile_id: str = Field(min_length=1, max_length=200)
    auto_publish: bool = False
    enabled: bool = True
    observe_from: datetime = Field(default_factory=utc_now)


class ButlerIssueScan(Entity):
    """A durable receipt that prevents a finalized source being reviewed twice."""

    entity_kind: ClassVar[str] = "butler_issue_scans"
    engagement_id: str
    destination_id: str
    source_kind: Literal["chat_turn", "incident"]
    source_id: str
    status: Literal["reviewing", "reviewed", "held"] = "reviewing"
    reason: str = ""
    review_turn_id: str | None = None


class ButlerIssueCandidate(Entity):
    """Locally retained draft and publication receipt; source text stays in Core."""

    entity_kind: ClassVar[str] = "butler_issue_candidates"
    engagement_id: str
    destination_id: str
    source_kind: Literal["chat_turn", "incident"]
    source_id: str
    dedup_key: str = Field(min_length=1, max_length=100)
    problem_key: str = Field(min_length=3, max_length=160)
    title: str = Field(min_length=8, max_length=200)
    body: str = Field(min_length=30, max_length=10000)
    reproduction: str = Field(min_length=20, max_length=3000)
    confidence: Literal["hypothesis", "observed", "verified"]
    public_independent: bool = False
    status: Literal["reviewed", "publishing", "held", "uncertain", "published"] = (
        "reviewed"
    )
    reason: str = ""
    issue_id: str | None = None
    issue_url: str | None = None
    review_turn_id: str | None = None


class ButlerRecoveryCase(Entity):
    """One project-scoped Butler investigation and its verified outcome."""

    entity_kind: ClassVar[str] = "butler_recovery_cases"
    engagement_id: str = Field(min_length=1, max_length=200)
    trigger: Literal["immediate", "periodic"]
    signal: str = Field(min_length=1, max_length=100)
    source_event_id: str = Field(min_length=1, max_length=200)
    source_event_sequence: int = Field(ge=1)
    source_session_id: str | None = Field(default=None, max_length=200)
    source_turn_id: str | None = Field(default=None, max_length=200)
    source_tool_call_id: str | None = Field(default=None, max_length=200)
    goal_id: str | None = Field(default=None, max_length=200)
    authority_revision: int = Field(ge=1)
    status: Literal[
        "observed",
        "investigating",
        "verifying",
        "resolved",
        "needs_attention",
        "uncertain",
        "cancelled",
    ] = "observed"
    summary: str = Field(min_length=1, max_length=500)
    outcome: str = Field(default="", max_length=1000)
    steps: list[dict[str, Any]] = Field(default_factory=list)
    # Frozen eligible main goals for a scheduled check. Each entry is keyed by
    # Core's ChatGoal.id and gains a review only through the checklist tool.
    goal_checklist: list[dict[str, Any]] = Field(default_factory=list)
    goal_checklist_projects: list[dict[str, Any]] = Field(default_factory=list)
    goal_checklist_started_at: datetime | None = None
    held_goal_count: int = Field(default=0, ge=0)
    # Open main goals left out because the operator prioritized other goals.
    unprioritized_goal_count: int = Field(default=0, ge=0)
    goal_checklist_exempted_ids: list[str] = Field(default_factory=list)
    model_backend: ChatBackend | None = None
    model_profile_id: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=500)
    investigation_session_id: str | None = Field(default=None, max_length=200)
    investigation_turn_ids: list[str] = Field(default_factory=list)
    model_turn_id: str | None = Field(default=None, max_length=200)
    model_turn_ids: list[str] = Field(default_factory=list, max_length=8)
    capacity_retry_count: int = Field(default=0, ge=0, le=1)
    recovery_goal_ids: list[str] = Field(default_factory=list)
    queued_item_id: str | None = Field(default=None, max_length=200)
    delivered_turn_id: str | None = Field(default=None, max_length=200)
    delivery_hold_reason: str | None = Field(default=None, max_length=200)
    target_session_id: str | None = Field(default=None, max_length=200)
    dialogue_pending_turns: list[dict[str, str]] = Field(default_factory=list)
    dialogue_results: list[dict[str, str]] = Field(default_factory=list)
    dialogue_read_turn_ids: list[str] = Field(default_factory=list)
    dialogue_review_retries: int = Field(default=0, ge=0, le=1)
    next_check_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    # Butler's final reply, kept for the main Butler chat's check summary.
    check_summary: str = Field(default="", max_length=20_000)
    # Set once: whether this check's summary was queued for the main Butler
    # chat or skipped, and why.
    summary_post: dict[str, Any] | None = None


class ButlerAgentReport(Entity):
    """One schema-checked agent claim bound to Core's owning chat turn."""

    entity_kind: ClassVar[str] = "butler_agent_reports"
    engagement_id: str = Field(min_length=1, max_length=200)
    goal_id: str = Field(min_length=1, max_length=200)
    session_id: str = Field(min_length=1, max_length=200)
    turn_id: str = Field(min_length=1, max_length=200)
    report_type: Literal["progress", "attention"]
    source: Literal["provider_tool", "harness_adapter"]
    actor_role: Literal["main_agent", "subagent"]
    idempotency_key: str = Field(min_length=1, max_length=300)
    details: dict[str, Any]
    evidence_refs: list[dict[str, str]] = Field(default_factory=list, max_length=10)
    reported_at: datetime = Field(default_factory=utc_now)


class ButlerAccountCredit(Entity):
    """Latest observed OpenRouter account balance for one watched project."""

    entity_kind: ClassVar[str] = "butler_account_credits"
    engagement_id: str = Field(min_length=1, max_length=200)
    account_key: str = Field(min_length=1, max_length=100)
    provider_id: str = Field(min_length=1, max_length=200)
    provider_ids: list[str] = Field(default_factory=list, max_length=100)
    observation_key: str = Field(min_length=1, max_length=100)
    total_credits_usd: float
    total_usage_usd: float
    remaining_usd: float
    observed_at: datetime
    threshold_state: Literal["above", "at_or_below"]


class ButlerHarnessQuota(Entity):
    """Latest authoritative percentage for one project harness quota window."""

    entity_kind: ClassVar[str] = "butler_harness_quotas"
    engagement_id: str = Field(min_length=1, max_length=200)
    harness_profile_id: str = Field(min_length=1, max_length=200)
    window_id: str = Field(min_length=1, max_length=160)
    window_label: str = Field(min_length=1, max_length=160)
    window_instance: str = Field(min_length=1, max_length=100)
    observation_key: str = Field(min_length=1, max_length=100)
    source: str = Field(min_length=1, max_length=100)
    used_percent: float = Field(ge=0, le=100)
    remaining_percent: float = Field(ge=0, le=100)
    observed_at: datetime
    resets_at: datetime | None = None
    threshold_state: Literal["above", "at_or_below"]


class HarnessQuotaObservation(Entity):
    """Latest plan window a harness reported during one project's turns.

    Claude reports plan utilization only inside a turn, so Core keeps what it
    last said for ``/usage`` and Usage and credits. One row per project,
    profile and window; the newest across projects is the account's figure.
    """

    entity_kind: ClassVar[str] = "harness_quota_observations"
    engagement_id: str = Field(min_length=1, max_length=200)
    harness_profile_id: str = Field(min_length=1, max_length=200)
    window_id: str = Field(min_length=1, max_length=160)
    window_label: str = Field(min_length=1, max_length=160)
    source: str = Field(min_length=1, max_length=100)
    used_percent: float = Field(ge=0, le=100)
    remaining_percent: float = Field(ge=0, le=100)
    observed_at: datetime
    resets_at: datetime | None = None


class ChatGoalUsageCharge(Entity):
    """What one child turn has debited to its parent goal so far.

    One row per (goal, child turn). ``usage`` is the turn's usage already
    charged; each accrual, settle or restart repair charges only the turn's
    usage beyond it, so no token is debited twice.
    """

    entity_kind: ClassVar[str] = "chat_goal_usage_charges"
    engagement_id: str
    goal_id: str = Field(min_length=1, max_length=200)
    subagent_id: str = Field(min_length=1, max_length=200)
    child_turn_id: str = Field(min_length=1, max_length=200)
    usage: ChatTokenUsage


class ChatContentBlock(NebulaModel):
    """One ordered, durable block in a multimodal chat message."""

    type: Literal["text", "code", "image", "artifact", "citation", "activity"]
    text: str | None = Field(default=None, max_length=200_000)
    language: str | None = Field(default=None, max_length=100)
    artifact_id: str | None = Field(default=None, max_length=200)
    media_type: str | None = Field(default=None, max_length=200)
    alt: str | None = Field(default=None, max_length=1_000)
    activity_id: str | None = Field(default=None, max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def required_reference_is_present(self) -> "ChatContentBlock":
        if self.type in {"text", "code"} and self.text is None:
            raise ValueError(f"{self.type} blocks require text")
        if self.type in {"image", "artifact"} and not self.artifact_id:
            raise ValueError(f"{self.type} blocks require artifact_id")
        if self.type == "activity" and not self.activity_id:
            raise ValueError("activity blocks require activity_id")
        return self


class ChatTurnStatus(StringEnum):
    QUEUED = "queued"
    ROUTING = "routing"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_CALLBACK = "waiting_callback"
    FINALIZING = "finalizing"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class ChatTurn(Entity):
    """A durable, idempotently resumable provider response."""

    entity_kind: ClassVar[str] = "chat_turns"
    engagement_id: str
    session_id: str
    goal_id: str | None = None
    backend: ChatBackend = ChatBackend.PROVIDER
    provider_profile_id: str | None = None
    harness_turn_id: str | None = None
    model: str
    status: ChatTurnStatus = ChatTurnStatus.ROUTING
    queued_at: datetime | None = None
    admitted_at: datetime | None = None
    capacity_lane: Literal["direct", "background"] = "direct"
    admission_reason: str | None = Field(default=None, max_length=500)
    ledger_sequence: int = Field(default=0, ge=0)
    # No longer written: the turn ledger's checkpoint rows are the authority.
    # Kept so turns that recorded it still validate.
    checkpoint_through_step: int = Field(default=0, ge=0)
    tools_enabled: bool = False
    max_tool_calls: int | None = Field(default=None, ge=0)
    max_artifact_queries: int | None = Field(default=None, ge=0)
    next_step: int = Field(default=0, ge=0)
    execution_tool_calls: int = Field(default=0, ge=0)
    artifact_queries: int = Field(default=0, ge=0)
    tool_call_ids: list[str] = Field(default_factory=list)
    tool_history: list[dict[str, Any]] = Field(default_factory=list)
    approval_id: str | None = None
    scope_policy_id: str | None = None
    scope_revision: int | None = Field(default=None, ge=1)
    request_snapshot: dict[str, Any] = Field(default_factory=dict)
    usage: ChatTokenUsage = Field(default_factory=ChatTokenUsage)
    # Every thought the turn produced, in order: a reasoning model thinks once
    # per routing step, so the final response carries only the last of them.
    reasoning: str = Field(default="", max_length=200_000)
    # Visible assistant prose produced before tool results arrive. It survives
    # approval pauses and is included in the final transcript on completion.
    content: str = Field(default="", max_length=200_000)
    final_message_id: str | None = None
    error: str | None = Field(default=None, max_length=1_000)
    execution_owner_id: str | None = Field(default=None, max_length=200)
    execution_claim_id: str | None = Field(default=None, max_length=200)
    execution_claimed_at: datetime | None = None
    # The project worker incarnation that created the turn (its runtime and
    # project fencing token). Storage stamps them when a worker saves the
    # turn; None for turns saved outside a worker or before this was kept.
    created_runtime_id: str | None = Field(default=None, max_length=200)
    created_fencing_token: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def backend_binding_is_coherent(self) -> "ChatTurn":
        if self.backend == ChatBackend.PROVIDER and not self.provider_profile_id:
            raise ValueError("provider chat turns require provider_profile_id")
        if self.backend == ChatBackend.HARNESS and self.provider_profile_id is not None:
            raise ValueError("harness chat turns cannot reference a provider")
        claim_fields = (
            self.execution_owner_id,
            self.execution_claim_id,
            self.execution_claimed_at,
        )
        if any(item is not None for item in claim_fields) and not all(
            item is not None for item in claim_fields
        ):
            raise ValueError("turn execution ownership must be recorded atomically")
        return self


class ChatTaskPlan(Entity):
    """Core's durable pre-execution contract for one chat or child round."""

    entity_kind: ClassVar[str] = "chat_task_plans"
    engagement_id: str
    session_id: str
    turn_id: str
    harness_turn_id: str | None = None
    goal_id: str | None = None
    subagent_id: str | None = None
    schema_version: Literal[1] = 1
    plan_version: int = Field(default=1, ge=1)
    phase: Literal[
        "discovery", "execution", "replanning", "blocked", "answered_without_tools"
    ] = "discovery"
    steps: list[dict[str, str]] = Field(default_factory=list, max_length=30)
    tool_names: list[str] = Field(default_factory=list, max_length=128)
    native_categories: list[str] = Field(default_factory=list, max_length=32)
    files: list[str] = Field(default_factory=list, max_length=200)
    discovered_files: list[str] = Field(default_factory=list, max_length=500)
    discovery_calls: int = Field(default=0, ge=0, le=20)
    no_file_work: bool = False
    unresolved_dependencies: list[str] = Field(default_factory=list, max_length=30)
    reason: str | None = Field(default=None, max_length=2000)
    directive_id: str | None = Field(default=None, max_length=200)


class ChatPlanDirective(Entity):
    """Butler's one-task requirement, consumed at an enforceable boundary."""

    entity_kind: ClassVar[str] = "chat_plan_directives"
    engagement_id: str
    session_id: str
    target_kind: Literal["agent", "goal", "child", "turn"]
    target_id: str
    status: Literal["pending", "applied", "completed"] = "pending"
    reason: str = Field(min_length=1, max_length=2000)
    turn_id: str | None = None
    deferred_after_turn_id: str | None = None


class ChatSnapshotPart(Entity):
    """One write-once value from a conversation record's snapshot, keyed by content.

    A turn's request snapshot and a goal's skill snapshots are fixed when they
    are written, but share their rows with counters Core rewrites on every
    routing step or goal charge. Their large values are stored here once per
    conversation instead, so those writes rewrite only the fields that change.
    """

    entity_kind: ClassVar[str] = "chat_snapshot_parts"
    engagement_id: str
    session_id: str = Field(min_length=1, max_length=200)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    value: Any = None


class ChatSubagentStatus(StringEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"
    INTERRUPTED = "interrupted"


CHAT_SUBAGENT_TERMINAL_STATUSES = frozenset(
    {
        ChatSubagentStatus.COMPLETED,
        ChatSubagentStatus.FAILED,
        ChatSubagentStatus.STOPPED,
        ChatSubagentStatus.INTERRUPTED,
    }
)


class ChatSubagentGoal(NebulaModel):
    """What a subagent must achieve, and what it declared about it.

    ``active`` until the subagent declares an outcome. Core starts another
    round while it is; a finished subagent whose goal is still active ended
    without meeting it.
    """

    objective: str = Field(min_length=1, max_length=4_000)
    completion_criteria: list[str] = Field(min_length=1, max_length=20)
    status: Literal["active", "met", "blocked"] = "active"
    summary: str = Field(default="", max_length=4_000)
    # One entry per completion criterion, in order, once it is met.
    evidence: list[str] = Field(default_factory=list, max_length=20)
    # Rounds Core started since the parent's last instruction.
    # Raised by each edit; the record's own revision changes as the child works.
    revision: int = Field(default=1, ge=1)
    continuations: int = Field(default=0, ge=0)


class ChatSubagent(Entity):
    """A child conversation delegated by a parent turn.

    The parent is a provider chat (children share its model) or a harness chat
    (children run on the provider model the operator picked for that chat).
    """

    entity_kind: ClassVar[str] = "chat_subagents"
    engagement_id: str
    parent_session_id: str = Field(min_length=1, max_length=200)
    parent_turn_id: str = Field(min_length=1, max_length=200)
    parent_backend: ChatBackend = ChatBackend.PROVIDER
    child_session_id: str = Field(min_length=1, max_length=200)
    child_turn_id: str | None = Field(default=None, max_length=200)
    provider_profile_id: str | None = Field(default=None, max_length=200)
    harness_profile_id: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=500)
    # The reasoning level the child was asked for; None is the model's default.
    reasoning_effort: str | None = Field(default=None, max_length=20)
    # When the parent model received the final report: a wait or list
    # result, an update Core delivered before its next step, a harness's next
    # prompt, or the result message posted to a provider conversation.
    reported_at: datetime | None = None
    # A finished subagent the parent messages again runs another round in the
    # same child conversation; each round ends with its own report.
    rounds: int = Field(default=1, ge=1)
    name: str = Field(min_length=1, max_length=120)
    task: str = Field(min_length=1, max_length=20_000)
    # Required for a subagent started while its conversation works on a goal.
    goal: ChatSubagentGoal | None = None
    status: ChatSubagentStatus = ChatSubagentStatus.RUNNING
    usage: ChatTokenUsage = Field(default_factory=ChatTokenUsage)
    started_at: datetime = Field(default_factory=utc_now)
    finished_at: datetime | None = None
    result: str = Field(default="", max_length=20_000)
    error: str | None = Field(default=None, max_length=1_000)
    result_message_id: str | None = Field(default=None, max_length=200)
    # Set in the terminal-state write and cleared atomically with the durable
    # goal charge. Older records default to None and are never back-charged.
    pending_goal_charge_turn_id: str | None = Field(default=None, max_length=200)
    # Request flags inherited from the parent turn so a Core-owned continuation
    # can reuse the same capabilities without re-asking the operator.
    parent_request: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def terminal_state_is_coherent(self) -> "ChatSubagent":
        terminal = self.status in CHAT_SUBAGENT_TERMINAL_STATUSES
        if terminal != (self.finished_at is not None):
            raise ValueError("finished_at is required exactly for finished subagents")
        return self


class ChatSubagentMessageDirection(StringEnum):
    TO_CHILD = "to_child"
    TO_PARENT = "to_parent"


class ChatSubagentMessageStatus(StringEnum):
    # Not yet seen by the receiving model.
    PENDING = "pending"
    DELIVERED = "delivered"
    # Could not reach the receiving model; ``note`` says why and the sender
    # was told.
    UNDELIVERED = "undelivered"


class ChatSubagentMessage(Entity):
    """One message between a subagent and the assistant that delegated to it."""

    entity_kind: ClassVar[str] = "chat_subagent_messages"
    engagement_id: str
    subagent_id: str = Field(min_length=1, max_length=200)
    parent_session_id: str = Field(min_length=1, max_length=200)
    direction: ChatSubagentMessageDirection
    content: str = Field(min_length=1, max_length=20_000)
    # A child's question that pauses it until the parent answers.
    expects_reply: bool = False
    # True while that question is open. A reply clears it; so does a parent
    # that cannot answer, with ``note`` saying why.
    awaiting_reply: bool = False
    status: ChatSubagentMessageStatus = ChatSubagentMessageStatus.PENDING
    delivered_at: datetime | None = None
    note: str | None = Field(default=None, max_length=1_000)
    # The transcript message that shows it in the parent conversation, when
    # it arrived while that conversation was idle.
    posted_message_id: str | None = Field(default=None, max_length=200)
    # A retried tool step sends the same message once.
    idempotency_key: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def reply_state_is_coherent(self) -> "ChatSubagentMessage":
        if self.awaiting_reply and not self.expects_reply:
            raise ValueError("only a question can await a reply")
        if (
            self.expects_reply
            and self.direction != ChatSubagentMessageDirection.TO_PARENT
        ):
            raise ValueError("only a subagent asks its parent a question")
        return self


class ChatAgentMessageStatus(StringEnum):
    """Delivery state for a message between independent main conversations."""

    PENDING = "pending"
    DELIVERED = "delivered"
    UNDELIVERED = "undelivered"


class ChatAgentMessage(Entity):
    """One durable, project-scoped message between independent main agents."""

    entity_kind: ClassVar[str] = "chat_agent_messages"
    engagement_id: str
    sender_session_id: str = Field(min_length=1, max_length=200)
    recipient_session_id: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=20_000)
    status: ChatAgentMessageStatus = ChatAgentMessageStatus.PENDING
    delivered_at: datetime | None = None
    note: str | None = Field(default=None, max_length=1_000)
    transcript_message_id: str = Field(min_length=1, max_length=200)
    idempotency_key: str | None = Field(default=None, max_length=300)

    @model_validator(mode="after")
    def endpoints_and_delivery_are_coherent(self) -> "ChatAgentMessage":
        if self.sender_session_id == self.recipient_session_id:
            raise ValueError("agent messages require different sender and recipient")
        terminal = self.status != ChatAgentMessageStatus.PENDING
        if terminal != (self.delivered_at is not None):
            raise ValueError(
                "delivered_at is required exactly for terminal agent messages"
            )
        return self


class NativeCheckpoint(Entity):
    """A conflict-aware snapshot of workspace files under Nebula edit control."""

    entity_kind: ClassVar[str] = "native_checkpoints"
    engagement_id: str
    chat_session_id: str
    label: str = Field(min_length=1, max_length=120)
    files: list[dict[str, Any]] = Field(default_factory=list, max_length=64)


class ChatSchedule(Entity):
    """A Core-owned recurring provider-chat occurrence with skip receipts."""

    entity_kind: ClassVar[str] = "chat_schedules"
    engagement_id: str
    session_id: str
    provider_profile_id: str
    model: str
    interval_seconds: int = Field(ge=3_600, le=30 * 24 * 3_600)
    next_run_at: datetime
    enabled: bool = True
    # Set when archiving the conversation paused the schedule, so unarchiving
    # resumes it without overriding a pause the operator chose.
    paused_by: Literal["archive"] | None = None
    last_run_at: datetime | None = None
    last_turn_id: str | None = Field(default=None, max_length=200)
    last_status: str | None = Field(default=None, max_length=40)
    skip_reason: str | None = Field(default=None, max_length=1_000)

    @field_validator("next_run_at", "last_run_at")
    @classmethod
    def run_times_must_be_aware(cls, value: datetime | None) -> datetime | None:
        # A naive time cannot be compared with the scheduler's aware clock;
        # one such row would raise inside the tick and stop every schedule.
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("schedule times must include a timezone")
        return value.astimezone(timezone.utc)


class NativeHookLateOutcome(NebulaModel):
    """A hook's process result observed after its turn was interrupted."""

    status: Literal["complete", "failed", "timed_out"]
    exit_code: int | None = None
    stdout: str = Field(default="", max_length=64 * 1024)
    stderr: str = Field(default="", max_length=64 * 1024)
    error: str | None = Field(default=None, max_length=1_000)
    observed_at: datetime = Field(default_factory=utc_now)


class NativeHookExecution(Entity):
    """A durable project-native lifecycle or tool-hook attempt."""

    entity_kind: ClassVar[str] = "native_hook_executions"
    engagement_id: str
    chat_session_id: str | None = None
    chat_turn_id: str | None = None
    owner_kind: Literal["chat", "mission", "harness", "api"] = "chat"
    owner_id: str | None = None
    hook_id: str
    hook_snapshot: dict[str, Any]
    event_name: str
    event_version: int = Field(default=1, ge=1)
    status: Literal[
        "running", "complete", "failed", "timed_out", "interrupted", "reconciled"
    ] = "running"
    side_effects: Literal["none", "workspace", "external"] = "none"
    started_at: datetime
    completed_at: datetime | None = None
    exit_code: int | None = None
    stdout: str = Field(default="", max_length=64 * 1024)
    stderr: str = Field(default="", max_length=64 * 1024)
    error: str | None = Field(default=None, max_length=1_000)
    late_outcome: NativeHookLateOutcome | None = None
    reconciliation: dict[str, Any] | None = None

    @model_validator(mode="after")
    def terminal_state_is_coherent(self) -> "NativeHookExecution":
        terminal = self.status != "running"
        if terminal != (self.completed_at is not None):
            raise ValueError("completed_at is required exactly for terminal hook runs")
        return self


class WorkspaceProvenanceObservation(Entity):
    """One time-bounded before/after observation used to attribute dirty paths.

    The workspace remains authoritative for file content.  This record is an
    append-only attribution receipt for lifecycle hooks; it never grants write
    authority and never hides unobserved repository state.
    """

    entity_kind: ClassVar[str] = "workspace_provenance_observations"
    engagement_id: str
    workspace_root: str = Field(min_length=1, max_length=4_096)
    scope_kind: Literal["turn", "tool"]
    scope_id: str = Field(min_length=1, max_length=200)
    actor_id: str = Field(min_length=1, max_length=200)
    owner_kind: Literal["chat", "mission", "harness", "api"] = "chat"
    owner_id: str | None = Field(default=None, max_length=200)
    chat_session_id: str | None = Field(default=None, max_length=200)
    chat_turn_id: str | None = Field(default=None, max_length=200)
    status: Literal["active", "complete"] = "active"
    supported: bool = True
    unsupported_reason: str | None = Field(default=None, max_length=1_000)
    # New observations keep large maps in content-addressed, shared chunks.
    # The inline fields remain readable for observations written before the
    # provenance ledger was introduced.
    baseline_snapshot_id: str | None = Field(default=None, max_length=64)
    current_snapshot_id: str | None = Field(default=None, max_length=64)
    attribution_snapshot_id: str | None = Field(default=None, max_length=64)
    baseline: dict[str, dict[str, Any]] = Field(default_factory=dict)
    current: dict[str, dict[str, Any]] = Field(default_factory=dict)
    mutations: list[dict[str, Any]] = Field(default_factory=list)
    attribution: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    confidence: Literal["exact", "uncertain_parallel_turns", "unsupported"] = "exact"
    concurrent_scope_ids: list[str] = Field(default_factory=list, max_length=128)
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def terminal_state_is_coherent(self) -> "WorkspaceProvenanceObservation":
        if (self.status == "complete") != (self.completed_at is not None):
            raise ValueError(
                "completed_at is required exactly for complete observations"
            )
        if self.supported == (self.confidence == "unsupported"):
            raise ValueError("unsupported observations require unsupported confidence")
        if not self.supported and not self.unsupported_reason:
            raise ValueError("unsupported observations require a reason")
        return self


class ChatMessage(Entity):
    """One immutable message in a durable analyst conversation."""

    entity_kind: ClassVar[str] = "chat_messages"
    engagement_id: str
    session_id: str
    sequence: int = Field(ge=1)
    role: ChatRole
    content: str = Field(default="", max_length=200_000)
    reasoning: str = Field(default="", max_length=200_000)
    content_blocks: list[ChatContentBlock] = Field(default_factory=list, max_length=64)
    source_message_id: str | None = Field(default=None, max_length=200)
    provider_profile_id: str | None = None
    model: str | None = None
    usage: ChatTokenUsage | None = None
    # Wall clock from the turn's first request to this message, and the part of
    # it the turn spent waiting for an operator approval.
    elapsed_ms: int | None = Field(default=None, ge=0)
    approval_wait_ms: int | None = Field(default=None, ge=0)
    finish_reason: str | None = None
    provider_request_id: str | None = None
    citations: list[ChatCitation] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def user_messages_require_content(self) -> "ChatMessage":
        if self.role == ChatRole.USER and not self.content.strip():
            raise ValueError("user messages require content")
        return self


def message_is_replaced(message: ChatMessage) -> bool:
    """Report whether an in-place edit retracted this message from the transcript."""

    return bool(message.metadata.get("retracted_at"))


class PairedDeviceSession(Entity):
    """Revocable browser-device session; only token hashes are durable."""

    entity_kind: ClassVar[str] = "paired_device_sessions"
    name: str = Field(min_length=1, max_length=200)
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    csrf_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime = Field(default_factory=utc_now)
    last_used_at: datetime = Field(default_factory=utc_now)
    idle_expires_at: datetime
    absolute_expires_at: datetime
    revoked_at: datetime | None = None
    platform: str | None = Field(default=None, max_length=100)
    app_version: str | None = Field(default=None, max_length=100)
    capabilities: list[str] = Field(default_factory=list, max_length=128)
    ownership_claims: list[ResourceRef] = Field(default_factory=list, max_length=100)
    heartbeat_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def expiry_order_is_valid(self) -> "PairedDeviceSession":
        if self.idle_expires_at > self.absolute_expires_at:
            raise ValueError("idle expiry cannot exceed absolute expiry")
        return self


class DeviceCapabilitySnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: str = Field(min_length=1, max_length=100)
    app_version: str = Field(min_length=1, max_length=100)
    capabilities: list[str] = Field(default_factory=list, max_length=128)
    ownership_claims: list[ResourceRef] = Field(default_factory=list, max_length=100)
    heartbeat_at: datetime = Field(default_factory=utc_now)
    expected_revision: int | None = Field(default=None, ge=1)


class ActionIntentStatus(StringEnum):
    QUEUED = "queued"
    CLAIMED = "claimed"
    PREPARED = "prepared"
    COMMITTED = "committed"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    COMPENSATING = "compensating"
    COMPENSATED = "compensated"
    RECONCILE_REQUIRED = "reconcile_required"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class ActionIntent(Entity):
    """Durable device action with explicit prepare, commit, and apply states."""

    entity_kind: ClassVar[str] = "action_intents"
    engagement_id: str
    resources: list[ResourceRef] = Field(min_length=1, max_length=100)
    action_id: str = Field(min_length=1, max_length=80)
    requester: str = Field(min_length=1, max_length=200)
    eligible_device_ids: list[str] = Field(default_factory=list, max_length=100)
    selected_device_id: str | None = Field(default=None, max_length=200)
    idempotency_key: str = Field(min_length=1, max_length=300)
    expected_revisions: dict[str, int] = Field(default_factory=dict)
    logical_lease_key: str = Field(min_length=1, max_length=500)
    lease_expires_at: datetime | None = None
    status: ActionIntentStatus = ActionIntentStatus.QUEUED
    expires_at: datetime
    prepared_at: datetime | None = None
    committed_at: datetime | None = None
    receipt: dict[str, Any] | None = None
    result_refs: list[ResourceRef] = Field(default_factory=list, max_length=100)
    error: str | None = Field(default=None, max_length=2_000)
    core_mutation_committed: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def intent_lifecycle_is_coherent(self) -> "ActionIntent":
        if self.expires_at <= self.created_at:
            raise ValueError("action intent expiry must follow creation")
        if (
            self.selected_device_id
            and self.selected_device_id not in self.eligible_device_ids
        ):
            raise ValueError("selected device must be eligible")
        if (
            self.status
            in {
                ActionIntentStatus.CLAIMED,
                ActionIntentStatus.PREPARED,
                ActionIntentStatus.COMMITTED,
            }
            and not self.selected_device_id
        ):
            raise ValueError("active action intents require a selected device")
        if (
            self.status in {ActionIntentStatus.PREPARED, ActionIntentStatus.COMMITTED}
            and not self.prepared_at
        ):
            raise ValueError("prepared action intents require prepared_at")
        if self.status == ActionIntentStatus.COMMITTED and not self.committed_at:
            raise ValueError("committed action intents require committed_at")
        return self


class HandoffStatus(StringEnum):
    PENDING = "pending"
    CONSUMED = "consumed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class HandoffEnvelope(Entity):
    """Reference-only handoff; selected or unsaved bytes never enter this entity."""

    entity_kind: ClassVar[str] = "handoff_envelopes"
    engagement_id: str
    source_refs: list[ResourceRef] = Field(default_factory=list, max_length=20)
    action_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,79}$")
    target_ref: ResourceRef | None = None
    origin_device_id: str = Field(min_length=1, max_length=200)
    source_hashes: dict[str, str] = Field(default_factory=dict, max_length=20)
    source_labels: dict[str, str] = Field(default_factory=dict, max_length=20)
    transient: bool = False
    status: HandoffStatus = HandoffStatus.PENDING
    expires_at: datetime
    consumed_at: datetime | None = None
    consumed_by_device_id: str | None = Field(default=None, max_length=200)
    consume_idempotency_key: str | None = Field(default=None, max_length=300)

    @field_validator("source_hashes")
    @classmethod
    def handoff_hashes_are_sha256(cls, values: dict[str, str]) -> dict[str, str]:
        if any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in values.values()):
            raise ValueError("handoff source hashes must be lowercase SHA-256 values")
        return values

    @field_validator("source_labels")
    @classmethod
    def handoff_labels_are_bounded(cls, values: dict[str, str]) -> dict[str, str]:
        if any(not value.strip() or len(value) > 300 for value in values.values()):
            raise ValueError("handoff source labels must contain 1 to 300 characters")
        return values

    @model_validator(mode="after")
    def handoff_is_bounded_and_coherent(self) -> "HandoffEnvelope":
        if self.expires_at <= self.created_at:
            raise ValueError("handoff expiry must follow creation")
        if any(ref.project_id != self.engagement_id for ref in self.source_refs):
            raise ValueError("handoff sources must belong to its project")
        if self.target_ref and self.target_ref.project_id != self.engagement_id:
            raise ValueError("handoff target must belong to its project")
        allowed_keys = {f"{ref.kind.value}:{ref.id}" for ref in self.source_refs}
        if not set(self.source_hashes).issubset(allowed_keys):
            raise ValueError("handoff hashes must identify a source reference")
        if not set(self.source_labels).issubset(allowed_keys):
            raise ValueError("handoff labels must identify a source reference")
        if self.status == HandoffStatus.CONSUMED and not self.consumed_at:
            raise ValueError("consumed handoffs require a consumption timestamp")
        return self


class ExecutionOrigin(NebulaModel):
    kind: ExecutionOriginKind
    message_id: str | None = Field(default=None, max_length=200)
    block_ordinal: int | None = Field(default=None, ge=0, le=10_000)
    block_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    selection_start_byte: int | None = Field(default=None, ge=0, le=1_000_000)
    selection_end_byte: int | None = Field(default=None, ge=0, le=1_000_000)
    execution_id: str | None = Field(default=None, max_length=200)
    source_kind: str | None = Field(default=None, pattern=r"^[a-z0-9._-]{1,100}$")
    source_id: str | None = Field(default=None, max_length=200)
    source_label: str | None = Field(default=None, min_length=1, max_length=500)
    source_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def complete_origin(self) -> "ExecutionOrigin":
        if self.kind == ExecutionOriginKind.ASSISTANT_MESSAGE:
            required = (self.message_id, self.block_ordinal, self.block_sha256)
            if any(value is None for value in required):
                raise ValueError(
                    "assistant-message origins require message, block, and hash"
                )
            if self.execution_id is not None:
                raise ValueError(
                    "assistant-message origins cannot reference an execution"
                )
            if (self.selection_start_byte is None) != (self.selection_end_byte is None):
                raise ValueError("selection byte offsets must be supplied together")
            if (
                self.selection_start_byte is not None
                and self.selection_end_byte is not None
                and self.selection_end_byte <= self.selection_start_byte
            ):
                raise ValueError("selection end must be greater than selection start")
            if any(
                value is not None
                for value in (
                    self.source_kind,
                    self.source_id,
                    self.source_label,
                    self.source_sha256,
                )
            ):
                raise ValueError(
                    "assistant-message origins cannot contain selection-source metadata"
                )
        elif self.kind == ExecutionOriginKind.RERUN:
            if not self.execution_id:
                raise ValueError("rerun origins require an execution_id")
            if any(
                value is not None
                for value in (
                    self.message_id,
                    self.block_ordinal,
                    self.block_sha256,
                    self.selection_start_byte,
                    self.selection_end_byte,
                    self.source_kind,
                    self.source_id,
                    self.source_label,
                    self.source_sha256,
                )
            ):
                raise ValueError("rerun origins cannot contain other origin metadata")
        else:
            if not self.source_kind or not self.source_label or not self.source_sha256:
                raise ValueError(
                    "selection origins require source kind, label, and SHA-256"
                )
            if any(
                value is not None
                for value in (
                    self.message_id,
                    self.block_ordinal,
                    self.block_sha256,
                    self.selection_start_byte,
                    self.selection_end_byte,
                    self.execution_id,
                )
            ):
                raise ValueError(
                    "selection origins cannot contain message or execution coordinates"
                )
        return self


class ExecutionLimitsSnapshot(NebulaModel):
    cpu_count: float = Field(default=1.0, gt=0)
    memory_mb: int = Field(default=512, ge=32)
    pids: int = Field(default=128, ge=1)
    timeout_seconds: int = Field(default=300, ge=1)
    output_bytes_per_stream: int = Field(default=2_000_000, ge=1)


class ExecutionRuntimeSnapshot(NebulaModel):
    language: str = Field(pattern=r"^(bash|sh|python)$")
    interpreter: str = Field(min_length=1, max_length=500)
    arguments: list[str] = Field(default_factory=list, max_length=32)
    runtime_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    image: str = Field(min_length=1, max_length=1000)
    runner_profile_id: str = Field(min_length=1, max_length=200)
    runner_profile_revision: int = Field(ge=1)
    runner_runtime: RunnerRuntime
    runner_isolation: RunnerIsolation
    runner_executable: str = Field(min_length=1, max_length=2048)
    runner_platform: str = Field(pattern=r"^linux/(amd64|arm64)$")
    runner_context: str | None = Field(default=None, max_length=500)
    runner_socket: str | None = Field(default=None, max_length=2048)


class ExecutionNetworkSnapshot(NebulaModel):
    mode: ExecutionNetworkMode = ExecutionNetworkMode.NONE
    target: str | None = Field(default=None, max_length=2048)
    ports: list[int] = Field(default_factory=list, max_length=1024)
    resolved_addresses: list[str] = Field(default_factory=list, max_length=64)
    scope_policy_id: str | None = Field(default=None, max_length=200)
    scope_policy_revision: int | None = Field(default=None, ge=1)

    @field_validator("ports")
    @classmethod
    def valid_network_ports(cls, values: list[int]) -> list[int]:
        if any(
            isinstance(value, bool) or value < 1 or value > 65_535 for value in values
        ):
            raise ValueError("network ports must be integers between 1 and 65535")
        return sorted(set(values))

    @model_validator(mode="after")
    def network_fields_match_mode(self) -> "ExecutionNetworkSnapshot":
        scoped = self.mode == ExecutionNetworkMode.SCOPED
        if scoped and (
            not self.target
            or not self.ports
            or not self.resolved_addresses
            or not self.scope_policy_id
            or self.scope_policy_revision is None
        ):
            raise ValueError("scoped network execution requires a pinned policy target")
        if not scoped and any(
            (self.target, self.ports, self.resolved_addresses, self.scope_policy_id)
        ):
            raise ValueError("unscoped execution cannot contain network scope")
        return self


class OperatorExecution(Entity):
    """One operator-confirmed, container-isolated code execution."""

    entity_kind: ClassVar[str] = "operator_executions"
    engagement_id: str
    operator_id: str
    origin: ExecutionOrigin
    language: str = Field(pattern=r"^(bash|sh|python)$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_artifact_id: str
    source_preview: str = Field(default="", max_length=4096)
    runtime: ExecutionRuntimeSnapshot
    network: ExecutionNetworkSnapshot = Field(default_factory=ExecutionNetworkSnapshot)
    limits: ExecutionLimitsSnapshot = Field(default_factory=ExecutionLimitsSnapshot)
    workspace: str = Field(default="/workspace", pattern=r"^/workspace$")
    policy_decision: str = Field(default="allowed", max_length=100)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_idempotency_key: str = Field(min_length=1, max_length=300)
    status: OperatorExecutionStatus = OperatorExecutionStatus.QUEUED
    error_code: str | None = Field(default=None, max_length=100)
    error_detail: str | None = Field(default=None, max_length=4000)
    queued_at: datetime = Field(default_factory=utc_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    exit_code: int | None = None
    output_truncated: bool = False
    stdout_artifact_id: str | None = None
    stderr_artifact_id: str | None = None
    redacted_stdout_artifact_id: str | None = None
    redacted_stderr_artifact_id: str | None = None
    manifest_artifact_id: str | None = None
    evidence_id: str | None = None
    workspace_changes: list[WorkspaceChange] = Field(
        default_factory=list, max_length=1000
    )

    @field_validator("queued_at", "started_at", "completed_at")
    @classmethod
    def execution_times_are_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("execution timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None


class PotentialFindingDraft(NebulaModel):
    title: str = Field(min_length=1, max_length=500)
    rationale: str = Field(default="", max_length=20_000)


class SuggestedCommand(NebulaModel):
    title: str = Field(min_length=1, max_length=500)
    rationale: str = Field(default="", max_length=20_000)
    command: str = Field(min_length=1, max_length=50_000)
    language: str = Field(default="bash", pattern=r"^(bash|sh|python)$")
    network_target: str | None = Field(default=None, max_length=500)
    network_ports: list[int] = Field(default_factory=list, max_length=100)


class GeneratedDraftContent(NebulaModel):
    title: str = Field(min_length=1, max_length=500)
    summary: str = Field(default="", max_length=50_000)
    observations: list[str] = Field(default_factory=list, max_length=100)
    potential_findings: list[PotentialFindingDraft] = Field(
        default_factory=list, max_length=100
    )
    evidence_ids: list[str] = Field(default_factory=list, max_length=500)
    next_step: SuggestedCommand | None = None


class GeneratedDraft(Entity):
    entity_kind: ClassVar[str] = "generated_drafts"
    engagement_id: str
    execution_id: str
    provider_profile_id: str
    model: str = Field(min_length=1, max_length=500)
    prompt_version: str = Field(min_length=1, max_length=100)
    context_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: GeneratedDraftStatus = GeneratedDraftStatus.GENERATING
    content: GeneratedDraftContent | None = None
    observation_id: str | None = None
    provider_request_id: str | None = Field(default=None, max_length=500)
    usage: ChatTokenUsage | None = None
    error_detail: str | None = Field(default=None, max_length=4000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AIWritingProvenance(NebulaModel):
    """Review metadata for AI-assisted prose that an operator chose to keep."""

    backend_kind: Literal["provider", "harness"] = "provider"
    provider_profile_id: str = Field(min_length=1, max_length=200)
    harness_profile_id: str | None = Field(default=None, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    prompt_version: str = Field(min_length=1, max_length=100)
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    instruction: str = Field(min_length=1, max_length=4000)
    generated_at: datetime = Field(default_factory=utc_now)
    provider_request_id: str | None = Field(default=None, max_length=500)

    @field_validator("generated_at")
    @classmethod
    def writing_time_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("AI writing timestamps must include a timezone")
        return value.astimezone(timezone.utc)


class ReportNoteTransform(NebulaModel):
    """An editable, report-local rendering of a linked project note."""

    observation_id: str = Field(min_length=1, max_length=200)
    source_revision: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=500)
    body: str = Field(max_length=100_000)
    provenance: AIWritingProvenance


REPORT_TEMPLATE_FORMAT = "nebula-report-template/v1"
_REPORT_KEY = r"^[A-Za-z][A-Za-z0-9_]{0,63}$"
# Report prose keeps its exact whitespace: selections and proposed edits
# match text byte for byte.
_VERBATIM = ConfigDict(
    extra="forbid",
    validate_assignment=True,
    populate_by_name=True,
    protected_namespaces=(),
    str_strip_whitespace=False,
)


ReportLimitEnforcement = Literal["advisory", "sign_off", "strict"]


class ReportFieldKind(StringEnum):
    TEXT = "text"
    TEXTAREA = "textarea"
    SELECT = "select"
    RADIO = "radio"
    CHECKBOX = "checkbox"
    FILE = "file"


class ReportTemplateOption(NebulaModel):
    value: str = Field(min_length=1, max_length=200)
    label: str = Field(min_length=1, max_length=300)
    group: str | None = Field(default=None, max_length=200)


class ReportTemplateDependentOptions(NebulaModel):
    """Options that depend on another field's value, e.g. area by platform."""

    field: str = Field(pattern=_REPORT_KEY)
    map: dict[str, list[ReportTemplateOption]] = Field(max_length=100)

    @field_validator("map")
    @classmethod
    def bounded_option_lists(
        cls, value: dict[str, list[ReportTemplateOption]]
    ) -> dict[str, list[ReportTemplateOption]]:
        if any(len(options) > 1000 for options in value.values()):
            raise ValueError("a dependent option list can hold at most 1000 options")
        return value


class ReportTemplateField(NebulaModel):
    """One form value a report of this template carries."""

    key: str = Field(pattern=_REPORT_KEY)
    label: str = Field(min_length=1, max_length=200)
    kind: ReportFieldKind
    required: bool = False
    min_length: int | None = Field(default=None, ge=0, le=1_000_000)
    max_length: int | None = Field(default=None, ge=1, le=1_000_000)
    options: list[ReportTemplateOption] = Field(default_factory=list, max_length=1000)
    options_by: ReportTemplateDependentOptions | None = None
    default: str | None = Field(default=None, max_length=2000)
    locked: bool = False
    help: str = Field(default="", max_length=1000)
    portal_label: str | None = Field(default=None, max_length=500)
    multiple: bool = False
    max_file_size_bytes: int | None = Field(default=None, ge=1)
    assembled_from_sections: bool = False

    @model_validator(mode="after")
    def coherent_field(self) -> "ReportTemplateField":
        if (
            self.min_length is not None
            and self.max_length is not None
            and self.min_length > self.max_length
        ):
            raise ValueError(f"field {self.key}: min_length exceeds max_length")
        if self.options_by is not None and self.kind is not ReportFieldKind.SELECT:
            raise ValueError(f"field {self.key}: dependent options need a select")
        if self.locked and self.default is None:
            raise ValueError(f"field {self.key}: a locked field needs a default")
        values = [option.value for option in self.options]
        if len(values) != len(set(values)):
            raise ValueError(f"field {self.key}: option values must be unique")
        return self


class ReportTemplateSection(NebulaModel):
    """One prose section; sections with a target field assemble into it."""

    model_config = _VERBATIM

    key: str = Field(pattern=_REPORT_KEY)
    heading: str = Field(min_length=1, max_length=200)
    guidance: str = Field(default="", max_length=2000)
    required: bool = False
    max_length: int | None = Field(default=None, ge=1, le=1_000_000)
    scaffold: str = Field(default="", max_length=4000)
    target_field: str | None = Field(default=None, pattern=_REPORT_KEY)


class ReportTemplateAssembly(NebulaModel):
    model_config = _VERBATIM

    sections: list[str] = Field(max_length=100)
    heading_style: Literal["plain", "markdown"] = "plain"
    separator: str = Field(default="\n\n", max_length=20)


class ReportTemplateSpec(NebulaModel):
    """A project's report format: form fields plus prose sections.

    Nebula ships no program-specific templates; operators import them.
    """

    format: Literal["nebula-report-template/v1"] = REPORT_TEMPLATE_FORMAT
    name: str = Field(min_length=1, max_length=200)
    version: str = Field(default="1", min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    fields: list[ReportTemplateField] = Field(default_factory=list, max_length=100)
    sections: list[ReportTemplateSection] = Field(default_factory=list, max_length=100)
    assembly: dict[str, ReportTemplateAssembly] = Field(
        default_factory=dict, max_length=20
    )
    source: dict[str, Any] = Field(default_factory=dict, max_length=50)
    # How the field and section limits apply: shown only (advisory), required
    # before sign-off, or strict (no save or accepted edit may exceed a maximum).
    limit_enforcement: ReportLimitEnforcement = "sign_off"

    @model_validator(mode="after")
    def references_resolve(self) -> "ReportTemplateSpec":
        field_keys = [field.key for field in self.fields]
        section_keys = [section.key for section in self.sections]
        if len(field_keys) != len(set(field_keys)):
            raise ValueError("template field keys must be unique")
        if len(section_keys) != len(set(section_keys)):
            raise ValueError("template section keys must be unique")
        if not field_keys and not section_keys:
            raise ValueError("a template needs at least one field or section")
        fields = {field.key: field for field in self.fields}
        for field in self.fields:
            if field.options_by is None:
                continue
            parent = fields.get(field.options_by.field)
            if parent is None or parent.key == field.key:
                raise ValueError(
                    f"field {field.key}: options depend on unknown field "
                    f"{field.options_by.field}"
                )
            parent_values = {option.value for option in parent.options}
            unknown = set(field.options_by.map) - parent_values
            if parent_values and unknown:
                raise ValueError(
                    f"field {field.key}: options keyed by unknown values "
                    f"{sorted(unknown)}"
                )
        for section in self.sections:
            if section.target_field is not None and section.target_field not in fields:
                raise ValueError(
                    f"section {section.key}: unknown target field {section.target_field}"
                )
        for target, plan in self.assembly.items():
            if target not in fields:
                raise ValueError(f"assembly targets unknown field {target}")
            missing = [key for key in plan.sections if key not in section_keys]
            if missing:
                raise ValueError(
                    f"assembly for {target} names unknown sections {missing}"
                )
        return self


class ReportTemplate(Entity):
    """A project-owned report template; reports keep a snapshot of it."""

    entity_kind: ClassVar[str] = "report_templates"
    engagement_id: str
    is_default: bool = False
    spec: ReportTemplateSpec


class ReportSection(NebulaModel):
    model_config = _VERBATIM

    key: str = Field(pattern=_REPORT_KEY)
    heading: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=100_000)


class ReportProposedEdit(NebulaModel):
    """A change Butler proposed; the report changes only when it is accepted."""

    model_config = _VERBATIM

    id: str = Field(default_factory=lambda: str(uuid4()), min_length=1, max_length=200)
    # Exactly one target: a section body or a text form value.
    section_key: str | None = Field(default=None, pattern=_REPORT_KEY)
    field_key: str | None = Field(default=None, pattern=_REPORT_KEY)
    # The exact text to replace; empty replaces the whole target.
    original: str = Field(default="", max_length=20_000)
    proposed: str = Field(max_length=100_000)
    request: str = Field(default="", max_length=4000)
    sources: list[str] = Field(default_factory=list, max_length=50)
    created_by: str = Field(default="butler", min_length=1, max_length=200)
    created_at: datetime = Field(default_factory=utc_now)
    base_revision: int = Field(ge=1)
    # The whole target's text when an edit that replaces all of it was proposed;
    # absent on proposals saved before it existed.
    target_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def one_target(self) -> "ReportProposedEdit":
        if (self.section_key is None) == (self.field_key is None):
            raise ValueError("a proposed edit targets exactly one section or field")
        if any(len(source) > 500 for source in self.sources):
            raise ValueError("proposed edit sources are at most 500 characters")
        return self


ReportFieldValue = str | bool | list[str]


class Report(Entity):
    entity_kind: ClassVar[str] = "reports"
    engagement_id: str
    title: str = Field(min_length=1, max_length=500)
    status: ReportStatus = ReportStatus.DRAFT
    executive_summary: str = ""
    finding_ids: list[str] = Field(default_factory=list)
    observation_ids: list[str] = Field(default_factory=list)
    note_transforms: list[ReportNoteTransform] = Field(
        default_factory=list, max_length=500
    )
    artifact_ids: list[str] = Field(default_factory=list)
    executive_summary_provenance: AIWritingProvenance | None = None
    signed_off_by: str | None = None
    signed_off_at: datetime | None = None
    # Template reports: the template's frozen copy, form values and sections.
    template_id: str | None = Field(default=None, max_length=200)
    template_snapshot: ReportTemplateSpec | None = None
    field_values: dict[str, ReportFieldValue] = Field(
        default_factory=dict, max_length=100
    )
    sections: list[ReportSection] = Field(default_factory=list, max_length=100)
    # Goals (chat sessions with a goal) Butler drafts this report from.
    goal_session_ids: list[str] = Field(default_factory=list, max_length=20)
    # The report's own choice; None follows its template copy.
    limit_enforcement: ReportLimitEnforcement | None = None
    proposed_edits: list[ReportProposedEdit] = Field(
        default_factory=list, max_length=100
    )
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def template_content_is_coherent(self) -> "Report":
        if self.template_id is not None and self.template_snapshot is None:
            raise ValueError("a template report needs its template snapshot")
        keys = [section.key for section in self.sections]
        if len(keys) != len(set(keys)):
            raise ValueError("report section keys must be unique")
        if len(self.goal_session_ids) != len(set(self.goal_session_ids)):
            raise ValueError("report goals must be unique")
        if self.template_snapshot is not None:
            known = {field.key for field in self.template_snapshot.fields}
            unknown = sorted(set(self.field_values) - known)
            if unknown:
                raise ValueError(f"report values name unknown fields {unknown}")
        for value in self.field_values.values():
            if isinstance(value, str) and len(value) > 100_000:
                raise ValueError("a report field value is at most 100000 characters")
            if isinstance(value, list) and (
                len(value) > 100 or any(len(item) > 500 for item in value)
            ):
                raise ValueError("a report list value holds at most 100 short items")
        if self.status == ReportStatus.FINAL and self.proposed_edits:
            raise ValueError("resolve proposed edits before finalizing a report")
        return self

    @model_validator(mode="after")
    def final_reports_require_complete_signoff(self) -> "Report":
        has_operator = self.signed_off_by is not None
        has_time = self.signed_off_at is not None
        if has_operator != has_time:
            raise ValueError("report signoff requires both operator and timestamp")
        if self.status == ReportStatus.FINAL and not has_operator:
            raise ValueError("final reports require operator signoff")
        if self.status != ReportStatus.FINAL and has_operator:
            raise ValueError("only final reports may contain signoff fields")
        transformed_ids = [item.observation_id for item in self.note_transforms]
        if len(transformed_ids) != len(set(transformed_ids)):
            raise ValueError(
                "report note transforms must reference unique observations"
            )
        if any(item not in self.observation_ids for item in transformed_ids):
            raise ValueError("report note transforms require a selected observation")
        return self


class ReportRender(Entity):
    entity_kind: ClassVar[str] = "report_renders"
    engagement_id: str
    report_id: str
    report_revision: int = Field(ge=1)
    input_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    template_version: str = Field(min_length=1, max_length=100)
    renderer_version: str = Field(min_length=1, max_length=100)
    font_hashes: dict[str, str] = Field(default_factory=dict)
    status: ReportRenderStatus = ReportRenderStatus.QUEUED
    snapshot_artifact_id: str | None = None
    pdf_artifact_id: str | None = None
    warnings: list[str] = Field(default_factory=list, max_length=1000)
    generated_at: datetime | None = None
    error_detail: str | None = Field(default=None, max_length=4000)

    @field_validator("generated_at")
    @classmethod
    def render_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("render timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None


class EngagementExport(Entity):
    """One engagement bundle export: a job Core runs, then a file to download.

    The bundle is built by a helper process beside the project worker. A
    queued or exporting export is started again by the project's next worker
    after a handoff or restart: building a bundle only reads the project.
    """

    entity_kind: ClassVar[str] = "engagement_exports"
    engagement_id: str
    status: EngagementExportStatus = EngagementExportStatus.QUEUED
    include_artifact_files: bool = True
    attempts: int = Field(default=0, ge=0)
    phase: str | None = Field(default=None, max_length=40)
    records_written: int = Field(default=0, ge=0)
    files_written: int = Field(default=0, ge=0)
    files_total: int | None = Field(default=None, ge=0)
    file_name: str | None = Field(default=None, max_length=300)
    size_bytes: int | None = Field(default=None, ge=0)
    record_count: int | None = Field(default=None, ge=0)
    file_count: int | None = Field(default=None, ge=0)
    excluded_entity_kinds: list[str] = Field(default_factory=list, max_length=100)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error_detail: str | None = Field(default=None, max_length=4000)

    @field_validator("started_at", "completed_at")
    @classmethod
    def export_time_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("export timestamps must include a timezone")
        return value.astimezone(timezone.utc) if value is not None else None


class RunEvent(NebulaModel):
    """An immutable, monotonically sequenced event in an agent run."""

    id: str = Field(default_factory=lambda: str(uuid4()))
    run_id: str
    sequence: int = Field(ge=1)
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    actor_id: str | None = None
    occurred_at: datetime = Field(default_factory=utc_now)
    idempotency_key: str | None = None


class OperationEvent(NebulaModel):
    """An immutable event for operator workflows outside an AgentRun."""

    id: str = Field(default_factory=lambda: str(uuid4()))
    operation_id: str = Field(min_length=1, max_length=200)
    operation_kind: str = Field(min_length=1, max_length=80)
    engagement_id: str = Field(min_length=1, max_length=200)
    sequence: int = Field(ge=1)
    event_type: str = Field(min_length=1, max_length=200)
    payload: dict[str, Any] = Field(default_factory=dict)
    actor_id: str | None = Field(default=None, max_length=200)
    occurred_at: datetime = Field(default_factory=utc_now)
    idempotency_key: str | None = Field(default=None, max_length=300)

    @field_validator("occurred_at")
    @classmethod
    def event_time_is_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("event timestamps must include a timezone")
        return value.astimezone(timezone.utc)


class CompanionRequest(NebulaModel):
    operation: Literal[
        "tabs",
        "new_tab",
        "close_tab",
        "navigate",
        "capture",
        "click",
        "fill",
        "upload",
        "select",
        "press",
        "scroll",
        "highlight",
    ]
    tab_id: str = Field(default="", max_length=200)
    page_revision: str | None = Field(default=None, max_length=200)
    url: str | None = Field(default=None, max_length=16384)
    element_id: str | None = Field(default=None, max_length=200)
    # Typed into the page as given.
    text: ExactStr = Field(default="", max_length=4000)
    file_ref: str | None = Field(default=None, max_length=200)
    credential_ref: str | None = Field(default=None, max_length=200)
    x: float = Field(default=0, ge=0, le=10000)
    y: float = Field(default=0, ge=0, le=10000)
    delta: float = Field(default=0, ge=-2000, le=2000)
    capture_kind: Literal["page", "selection", "element", "region"] = "page"
    width: float = Field(default=0, ge=0, le=1920)
    height: float = Field(default=0, ge=0, le=1080)


class CompanionAction(Entity):
    entity_kind: ClassVar[str] = "browser_companion_actions"
    engagement_id: str
    browser_session_id: str
    chat_turn_id: str | None = None
    operator_requested: bool = False
    request: CompanionRequest
    status: Literal["pending", "running", "complete", "failed", "revoked"] = "pending"
    expires_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc) + timedelta(minutes=5)
    )
    result: dict[str, Any] | None = None


class StructuredResultStats(NebulaModel):
    """Shape facts the explorer shows before it materialises a large payload."""

    byte_size: int = Field(default=0, ge=0)
    node_count: int = Field(default=0, ge=0)
    max_depth: int = Field(default=0, ge=0)
    root_type: Literal["object", "array", "string", "number", "boolean", "null"] = (
        "null"
    )
    top_level_count: int = Field(default=0, ge=0)


class StructuredResult(Entity):
    """A producer's JSON-compatible output, retained exactly as it was published.

    ``result`` is authoritative and is never rewritten: the dashboard derives
    every view from it. ``hints`` is optional presentation advice kept beside
    the payload so presentation metadata never contaminates the result itself.
    """

    entity_kind: ClassVar[str] = "structured_results"
    engagement_id: str
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(default="", max_length=2_000)
    producer: str = Field(default="", max_length=200)
    origin: Literal["agent", "tool", "operator", "api"] = "api"
    chat_session_id: str | None = Field(default=None, max_length=200)
    chat_turn_id: str | None = Field(default=None, max_length=200)
    tool_call_id: str | None = Field(default=None, max_length=200)
    labels: list[str] = Field(default_factory=list, max_length=12)
    # Snapshots a producer publishes as it works share a stream key, which
    # orders them into one series without changing any published value. The
    # key is stable (a goal's id); the label is what an operator reads.
    stream: str | None = Field(default=None, max_length=200)
    stream_label: str = Field(default="", max_length=200)
    sequence: int = Field(default=1, ge=1)
    result: Any = None
    hints: dict[str, Any] | None = None
    stats: StructuredResultStats = Field(default_factory=StructuredResultStats)


class StorageSource(Entity):
    """Operator-enrolled storage sender; only a digest of its bearer token persists."""

    entity_kind: ClassVar[str] = "storage_sources"
    name: str = Field(min_length=1, max_length=200)
    engagement_id: str
    backend: ChatBackend = ChatBackend.PROVIDER
    profile_id: str = Field(min_length=1, max_length=200)
    model: str = Field(min_length=1, max_length=500)
    enabled: bool = False
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reporting_interval_seconds: int = Field(default=900, ge=60, le=604800)
    callback_url: str | None = Field(default=None, max_length=2048)
    callback_credential_ref: str | None = Field(default=None, max_length=200)
    last_report_at: datetime | None = None


class StorageDevice(Entity):
    entity_kind: ClassVar[str] = "storage_devices"
    source_id: str
    device_id: str = Field(min_length=1, max_length=200)
    label: str = Field(min_length=1, max_length=300)
    last_report_at: datetime | None = None


class StorageVolume(Entity):
    entity_kind: ClassVar[str] = "storage_volumes"
    source_id: str
    device_id: str
    volume_id: str
    label: str = Field(min_length=1, max_length=300)
    path: str | None = Field(default=None, max_length=2048)
    state: Literal["healthy", "warning", "critical", "unavailable"]
    free_bytes: int | None = Field(default=None, ge=0)
    total_bytes: int | None = Field(default=None, ge=0)
    observed_at: datetime
    received_at: datetime
    incident_id: str | None = None


class StorageIncident(Entity):
    entity_kind: ClassVar[str] = "storage_incidents"
    source_id: str
    volume_key: str
    state: Literal["warning", "critical", "unavailable", "resolved"]
    opened_at: datetime
    last_observed_at: datetime
    resolved_at: datetime | None = None
    chat_session_id: str
    dispatch_status: Literal["pending", "queued", "failed"] = "pending"
    dispatch_error: str | None = Field(default=None, max_length=1000)
    callback_error: str | None = Field(default=None, max_length=1000)
    # Free bytes when Butler was last woken, raised as space recovers. A
    # volume that stays at one level wakes Butler again once it loses half.
    wake_free_bytes: int | None = Field(default=None, ge=0)


class StorageEventReceipt(Entity):
    entity_kind: ClassVar[str] = "storage_event_receipts"
    source_id: str
    event_id: str
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_at: datetime


class StorageDispatch(Entity):
    entity_kind: ClassVar[str] = "storage_dispatches"
    incident_id: str
    source_id: str
    event_id: str
    prompt: str = Field(min_length=1, max_length=20000)
    status: Literal["pending", "queued", "failed"] = "pending"
    error: str | None = Field(default=None, max_length=1000)


class StorageAction(Entity):
    entity_kind: ClassVar[str] = "storage_actions"
    source_id: str
    incident_id: str
    offer_id: str
    title: str = Field(min_length=1, max_length=300)
    status: Literal[
        "offered",
        "previewed",
        "expired",
        "approved",
        "executing",
        "uncertain",
        "complete",
        "failed",
    ] = "offered"
    digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    effects: list[dict[str, Any]] = Field(default_factory=list, max_length=50)
    expires_at: datetime | None = None
    idempotency_key: str | None = None
    approved_by: str | None = None
    receipt: dict[str, Any] | None = None
    error: str | None = Field(default=None, max_length=1000)


ENTITY_MODELS: tuple[type[Entity], ...] = (
    StorageSource,
    StorageDevice,
    StorageVolume,
    StorageIncident,
    StorageEventReceipt,
    StorageDispatch,
    StorageAction,
    CompanionAction,
    StructuredResult,
    GuideProgress,
    Engagement,
    WorkItem,
    WorkUpdate,
    ScopePolicy,
    AutomationProjectPolicy,
    NotebookRun,
    VpnProfile,
    ToolSuggestionSettings,
    ButlerVoiceSettings,
    WebSearchSettings,
    AutomationSession,
    CommandExecution,
    RunnerProfile,
    Asset,
    Service,
    Identity,
    BrowserIdentity,
    BrowserSession,
    BrowserLoginFlow,
    BrowserTrafficExchange,
    BrowserWebSocketFrame,
    BrowserAction,
    BrowserAutomationLease,
    BrowserCommand,
    BrowserProxyRule,
    BrowserCrawlJob,
    BrowserSiteNode,
    BrowserSiteEdge,
    BrowserInterceptItem,
    BrowserRepeaterTab,
    BrowserRepeaterResult,
    BrowserTokenAnalysis,
    BrowserHandoff,
    SoftwareComponent,
    Observation,
    Finding,
    Evidence,
    Artifact,
    Advisory,
    Correlation,
    Remediation,
    AgentRun,
    Task,
    AgentAttempt,
    ToolCall,
    Approval,
    OperatorProfile,
    ProviderProfile,
    HarnessProfile,
    McpServerProfile,
    SavedCredential,
    SshEnvironment,
    HarnessSession,
    SourceSnapshot,
    KnowledgeSource,
    LibraryItem,
    ScopeImport,
    ChatSession,
    ChatGoal,
    ButlerGoalWatch,
    ButlerMonitor,
    ButlerProjectState,
    ButlerGlobalState,
    ButlerGoalModels,
    ButlerReviewerModels,
    ButlerNightMode,
    PushNotificationSettings,
    PushDevice,
    PushIncidentDelivery,
    ButlerFocusRuntime,
    ButlerIncident,
    ButlerDecision,
    ButlerAuthorityPolicy,
    ProjectHold,
    ButlerAction,
    ButlerIssueDestination,
    ButlerIssueScan,
    ButlerIssueCandidate,
    ButlerRecoveryCase,
    ButlerAgentReport,
    ButlerAccountCredit,
    ButlerHarnessQuota,
    HarnessQuotaObservation,
    ChatGoalUsageCharge,
    ChatBookmark,
    ChatWorkingNotes,
    ChatDeletion,
    ChatQueue,
    ChatDecision,
    ChatReadCursor,
    ChatTurn,
    ChatTaskPlan,
    ChatPlanDirective,
    ChatSnapshotPart,
    ChatSubagent,
    ChatSubagentMessage,
    ChatAgentMessage,
    NativeCheckpoint,
    ChatSchedule,
    NativeHookExecution,
    WorkspaceProvenanceObservation,
    ChatMessage,
    PairedDeviceSession,
    ActionIntent,
    HandoffEnvelope,
    HarnessTurn,
    HarnessInteraction,
    ContextSnapshot,
    ContextSegment,
    OperatorExecution,
    GeneratedDraft,
    ReportTemplate,
    Report,
    ReportRender,
    EngagementExport,
)

ENTITY_MODEL_BY_KIND: dict[str, type[Entity]] = {
    model.entity_kind: model for model in ENTITY_MODELS
}


def entity_engagement_id(entity: Entity) -> str | None:
    """Return an entity's owning engagement without importing storage concerns."""

    if isinstance(entity, Engagement):
        return entity.id
    value = getattr(entity, "engagement_id", None)
    return value if isinstance(value, str) else None
