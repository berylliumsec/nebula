"""Ephemeral human-operated terminals in the fixed official Kali container."""

from __future__ import annotations

from .async_utils import MaybeAsync

from .async_utils import call_async

from .diagnostics import (
    create_diagnostic_task,
    gather_diagnostic,
    record_caught_exception,
)

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import AsyncIterator, Callable, Literal
from urllib.parse import urlencode
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import AwareDatetime, Field, field_validator

from .domain import (
    AutomationProjectPolicy,
    Engagement,
    ExecutionLimitsSnapshot,
    NebulaModel,
    RunnerIsolation,
    RunnerRuntime,
    VpnProfile,
    utc_now,
)
from .credentials import CredentialStore
from .execution_scope import current_execution_lease
from .executions import (
    ExecutionService,
    WorkspaceOperationLock,
    _digest_json,
)
from .memory_policy import MemoryEnforcementUnavailable
from .sandbox import (
    SandboxContainerUser,
    SandboxExecutionKind,
    SandboxError,
    SandboxLimits,
    SandboxNetwork,
    SandboxPublishedPort,
    SandboxRequest,
    SandboxRootFilesystem,
    SandboxTerminalProcess,
    SandboxWorkspaceAccess,
)
from .storage import NebulaStore, NotFoundError
from .terminal_history import (
    CapturedTerminalCommand,
    Osc633CommandParser,
    TerminalCommandHistory,
    TerminalCommandParseResult,
)
from .runtime_platform import (
    DEFAULT_HUMAN_TERMINAL_SOURCE_IMAGE,
    HumanTerminalRuntimeResolution,
    RuntimePlatform,
    RuntimePlatformError,
)

PREVIEW_TTL_SECONDS = 300
TICKET_TTL_SECONDS = 60
TERMINAL_RECONNECT_GRACE_SECONDS = 10 * 60
TERMINAL_REPLAY_MAX_BYTES = 1024 * 1024
MAX_TERMINAL_INPUT_BYTES = 1024 * 1024
TERMINAL_OUTPUT_CHUNK_BYTES = 32_768
# Interactive terminals have no application-level lifetime cutoff. The 24-hour
# value is only the maximum representable sandbox safety limit. Zero disables
# the optional inactivity cutoff; connected sessions otherwise end on explicit
# stop, process exit, a workspace-limit violation, or Core shutdown.
TERMINAL_MAX_DURATION_SECONDS = 24 * 60 * 60
TERMINAL_IDLE_TIMEOUT_SECONDS = 0
TERMINAL_COMMAND = ("--noprofile", "--norc", "-i")
# The container refreshes its public IP file every five minutes, but every open
# tab polled it every 15 s and each poll spawned a runtime ``exec``. Reads are
# shared per terminal for this long; a failed read is retried sooner.
PUBLIC_IP_CACHE_SECONDS = 30.0
PUBLIC_IP_FAILURE_CACHE_SECONDS = 10.0
LOGGER = logging.getLogger(__name__)


def terminal_ps0(nonce: str) -> str:
    """Emit a nonce-bound marker after input echo and before command output."""

    return (
        "${__nebula_in_ps0:=}$(HISTCONTROL= HISTIGNORE=; shopt -s cmdhist lithist; "
        "__nebula_line=\"$(HISTTIMEFORMAT=$'\\036' builtin history 1 2>/dev/null)\"; "
        "__nebula_command=\"${__nebula_line#*$'\\036'}\"; "
        '__nebula_cwd_b64="$(printf \'%s\' "$PWD" '
        "| base64 2>/dev/null | tr -d '\\n')\"; "
        '__nebula_command_b64="$(printf \'%s\' "$__nebula_command" '
        "| base64 2>/dev/null | tr -d '\\n')\"; "
        'if [ -n "$__nebula_command" ] && [ -n "$__nebula_cwd_b64" ] '
        '&& [ -n "$__nebula_command_b64" ]; then '
        "printf '\\033]633;NebulaCommandStart;%s;%s;%s;%s\\007' "
        f'\'{nonce}\' "${{HISTCMD:-0}}" "$__nebula_cwd_b64" '
        '"$__nebula_command_b64"; fi)'
    )


def terminal_prompt_command(nonce: str) -> str:
    """Emit the matching command completion marker before drawing the prompt.

    Markers go to the terminal itself, never to the shell's standard output:
    the DEBUG trap also runs inside ``$(...)``, functions and redirected loops,
    where standard output is the operator's variable or file.

    The trap always succeeds. Bash keeps ``$?`` for the next command by itself,
    and under ``set -e`` a failing trap ends the shell, for example after the
    first half of ``false || true``.
    """

    to_terminal = "2>/dev/null >/dev/tty || :"
    return (
        "__nebula_exit=$?; __nebula_in_prompt=1; "
        "HISTCONTROL=; HISTIGNORE=; "
        "shopt -s cmdhist lithist; "
        '__nebula_classifier_ok=0; case "$(trap -p DEBUG 2>/dev/null)" in '
        "*__nebula_debug*) __nebula_classifier_ok=1;; esac; "
        'if [ "${__nebula_history_ready:-0}" = 1 ] '
        '&& [ "${HISTCMD:-0}" != "${__nebula_last_histcmd:-0}" ]; then '
        "printf '\\033]633;NebulaCommandEnd;%s;%s;%s;%s\\007\\r\\n' "
        f'\'{nonce}\' "${{HISTCMD:-0}}" "$__nebula_exit" '
        f'"$__nebula_classifier_ok" {to_terminal}; fi; '
        '__nebula_last_histcmd="${HISTCMD:-0}"; '
        "__nebula_history_ready=1; "
        "__nebula_debug() { "
        'local __nebula_seen="$BASH_COMMAND"; '
        'if [ "${__nebula_in_ps0+x}" = x ] '
        '&& [ "${BASH_SUBSHELL:-0}" -gt 0 ]; then '
        "return 0; fi; "
        'if [ "${__nebula_in_ps0+x}" = x ]; then unset __nebula_in_ps0; fi; '
        'if [ "${__nebula_in_prompt:-0}" != 1 ] '
        '&& [ "${__nebula_in_debug:-0}" != 1 ]; then '
        "__nebula_in_debug=1; "
        '__nebula_seen_b64="$(printf \'%s\' "$__nebula_seen" '
        "| base64 2>/dev/null | tr -d '\\n')\"; "
        'if [ -n "$__nebula_seen_b64" ]; then '
        "printf '\\033]633;NebulaCommandExec;%s;%s;%s\\007' "
        f'\'{nonce}\' "${{HISTCMD:-0}}" "$__nebula_seen_b64" {to_terminal}; fi; '
        "unset __nebula_in_debug __nebula_seen_b64; fi; "
        "return 0; }; "
        "trap '__nebula_debug' DEBUG; set -o functrace; "
        "unset __nebula_exit __nebula_classifier_ok __nebula_in_prompt"
    )


# Stable examples retained for documentation and shell-integration tests. Live
# sessions replace the nonce immediately before the sandbox process is opened.
TERMINAL_AUDIT_PREVIEW_NONCE = "nebulaauditpreview"
TERMINAL_PS0 = terminal_ps0(TERMINAL_AUDIT_PREVIEW_NONCE)
TERMINAL_PROMPT_COMMAND = terminal_prompt_command(TERMINAL_AUDIT_PREVIEW_NONCE)


# Not a failure of the terminal: only this view lost it to another one.
TERMINAL_OPENED_ELSEWHERE = "terminal_opened_elsewhere"


class ContainerTerminalError(RuntimeError):
    def __init__(self, code: str, detail: str, *, status_code: int = 409) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status_code = status_code

    @property
    def retryable(self) -> bool:
        """Whether the same request may work later; a held compute path refuses every one."""

        start = self.__cause__
        held = start is not None and isinstance(
            start.__cause__, MemoryEnforcementUnavailable
        )
        return self.status_code >= 500 and not held


class ContainerTerminalPublishedPort(NebulaModel):
    port: int = Field(ge=1, le=65_535)
    protocol: Literal["tcp", "udp"] = "tcp"


class ContainerTerminalPreflightRequest(NebulaModel):
    engagement_id: str = Field(min_length=1, max_length=200)
    columns: int = Field(default=100, ge=1, le=1_000)
    rows: int = Field(default=30, ge=1, le=1_000)
    published_ports: list[ContainerTerminalPublishedPort] = Field(
        default_factory=list, max_length=16
    )

    @field_validator("published_ports")
    @classmethod
    def valid_published_ports(
        cls, values: list[ContainerTerminalPublishedPort]
    ) -> list[ContainerTerminalPublishedPort]:
        keys = [(item.port, item.protocol) for item in values]
        if len(keys) != len(set(keys)):
            raise ValueError("published port and protocol pairs must be unique")
        return sorted(values, key=lambda item: (item.port, item.protocol))


class ContainerTerminalStartRequest(ContainerTerminalPreflightRequest):
    preview_token: str = Field(min_length=1, max_length=65_536)
    preview_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    client_idempotency_key: str = Field(min_length=1, max_length=300)


class ContainerTerminalRuntimeSnapshot(NebulaModel):
    source_image: str = Field(min_length=1, max_length=1_000)
    base_image: str = Field(min_length=1, max_length=1_000)
    base_image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    image: str = Field(min_length=1, max_length=1_000)
    image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    installed_packages: list[str] = Field(min_length=1, max_length=16)
    interpreter: str = Field(min_length=1, max_length=500)
    arguments: list[str] = Field(default_factory=list, max_length=32)
    runner_profile_id: str = Field(min_length=1, max_length=200)
    runner_profile_revision: int = Field(ge=1)
    runner_runtime: RunnerRuntime
    runner_isolation: RunnerIsolation
    runner_executable: str = Field(min_length=1, max_length=2_048)
    runner_platform: str = Field(pattern=r"^linux/(amd64|arm64)$")
    runner_context: str | None = Field(default=None, max_length=500)


class ContainerTerminalNetworkSnapshot(NebulaModel):
    mode: Literal["unrestricted", "vpn"] = "unrestricted"
    runtime_network: Literal["bridge", "private_namespace"] = "bridge"
    vpn_profile_id: str | None = Field(default=None, max_length=200)
    vpn_profile_revision: int | None = Field(default=None, ge=1)
    vpn_profile_name: str | None = Field(default=None, max_length=120)
    published_ports: list[ContainerTerminalPublishedPort] = Field(
        default_factory=list, max_length=16
    )


class ContainerTerminalSecuritySnapshot(NebulaModel):
    container_user: Literal["root"] = "root"
    root_filesystem: Literal["writable"] = "writable"
    linux_capabilities: list[str] = Field(default_factory=list, max_length=0)
    no_new_privileges: bool = True
    host_network: bool = False
    runtime_socket: bool = False
    host_shell: bool = False


class ContainerTerminalCapabilities(NebulaModel):
    engagement_id: str
    ready: bool
    detail: str | None = None
    error_code: str | None = None
    workspace_entries: int | None = Field(default=None, ge=0)
    workspace_max_entries: int | None = Field(default=None, ge=1)
    source_image: str = DEFAULT_HUMAN_TERMINAL_SOURCE_IMAGE
    installed_packages: list[str] = Field(
        default_factory=lambda: ["kali-linux-headless", "iputils-ping"],
        min_length=1,
        max_length=16,
    )
    network: ContainerTerminalNetworkSnapshot = Field(
        default_factory=ContainerTerminalNetworkSnapshot
    )
    security: ContainerTerminalSecuritySnapshot = Field(
        default_factory=ContainerTerminalSecuritySnapshot
    )
    workspace: str = "/workspace"
    limits: ExecutionLimitsSnapshot = Field(
        default_factory=lambda: ExecutionLimitsSnapshot(
            timeout_seconds=TERMINAL_MAX_DURATION_SECONDS
        )
    )
    idle_timeout_seconds: int = TERMINAL_IDLE_TIMEOUT_SECONDS
    fresh_container: bool = True


class ContainerTerminalPreflightResponse(NebulaModel):
    allowed: bool
    error_code: str | None = None
    detail: str
    runtime: ContainerTerminalRuntimeSnapshot | None = None
    network: ContainerTerminalNetworkSnapshot = Field(
        default_factory=ContainerTerminalNetworkSnapshot
    )
    security: ContainerTerminalSecuritySnapshot = Field(
        default_factory=ContainerTerminalSecuritySnapshot
    )
    limits: ExecutionLimitsSnapshot = Field(
        default_factory=lambda: ExecutionLimitsSnapshot(
            timeout_seconds=TERMINAL_MAX_DURATION_SECONDS
        )
    )
    workspace: str = "/workspace"
    policy_rule: str | None = None
    preview_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    preview_token: str | None = None
    expires_at: datetime | None = None
    idle_timeout_seconds: int = TERMINAL_IDLE_TIMEOUT_SECONDS
    fresh_container: bool = True


class ContainerTerminalStartResponse(NebulaModel):
    session_id: str
    created_at: datetime
    websocket_ticket: str
    ticket_expires_at: datetime
    websocket_path: str
    reconnect_grace_seconds: int = TERMINAL_RECONNECT_GRACE_SECONDS
    replay_max_bytes: int = TERMINAL_REPLAY_MAX_BYTES
    last_sequence: int = 0


class ContainerTerminalRecoveryResponse(NebulaModel):
    active: bool
    session: ContainerTerminalStartResponse | None = None
    runtime: ContainerTerminalRuntimeSnapshot | None = None
    network: ContainerTerminalNetworkSnapshot | None = None


class ContainerTerminalRecoveredSession(NebulaModel):
    session: ContainerTerminalStartResponse
    runtime: ContainerTerminalRuntimeSnapshot
    network: ContainerTerminalNetworkSnapshot


class ContainerTerminalRecoveryListResponse(NebulaModel):
    sessions: list[ContainerTerminalRecoveredSession] = Field(default_factory=list)


class ContainerTerminalSessionSummary(NebulaModel):
    session_id: str
    created_at: datetime
    state: Literal["pending", "claimed", "launching", "running", "stopping"]
    attached: bool


class ContainerTerminalSessionList(NebulaModel):
    engagement_id: str
    sessions: list[ContainerTerminalSessionSummary] = Field(default_factory=list)


class ContainerTerminalCloseRequest(NebulaModel):
    expected_created_at: AwareDatetime


class ContainerTerminalCapacity(NebulaModel):
    active_sessions: int = Field(ge=0)
    available_sessions: int = Field(ge=0)
    max_active_sessions: int = Field(ge=1, le=32)


class ContainerTerminalPublicIpStatus(NebulaModel):
    address: str
    observed_at: datetime
    stale: bool = False


@dataclass(frozen=True)
class _PreparedTerminal:
    resolution: HumanTerminalRuntimeResolution
    runtime: ContainerTerminalRuntimeSnapshot
    network: ContainerTerminalNetworkSnapshot
    security: ContainerTerminalSecuritySnapshot
    sandbox_request: SandboxRequest
    policy_rule: str
    policy_detail: str
    vpn_config: str | None = None


@dataclass
class _TerminalReservation:
    id: str
    request: ContainerTerminalPreflightRequest
    request_fingerprint: str
    preview_fingerprint: str
    runtime: ContainerTerminalRuntimeSnapshot
    network: ContainerTerminalNetworkSnapshot
    operator_id: str
    websocket_ticket: str
    ticket_expires_at: datetime | None
    start_websocket_ticket: str
    start_ticket_expires_at: datetime
    created_at: datetime
    audit_nonce: str
    state: Literal["pending", "claimed", "launching", "running"] = "pending"
    process: SandboxTerminalProcess | None = None
    expiry_task: asyncio.Task[None] | None = None
    grace_task: asyncio.Task[None] | None = None
    reader_task: asyncio.Task[None] | None = None
    monitor_task: asyncio.Task[None] | None = None
    watchdog_task: asyncio.Task[None] | None = None
    audit_task: asyncio.Task[None] | None = None
    audit_queue: asyncio.Queue[CapturedTerminalCommand | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=64)
    )
    last_activity: float = 0.0
    parser: Osc633CommandParser = field(default_factory=Osc633CommandParser)
    parser_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    finished: asyncio.Event = field(default_factory=asyncio.Event)
    cleanup_error: Exception | None = None
    # Output the audit parser could not take, such as on a full disk.
    audit_error: Exception | None = None
    replay: deque["ContainerTerminalOutput"] = field(default_factory=deque)
    replay_bytes: int = 0
    next_sequence: int = 1
    attachment: "ContainerTerminalAttachment | None" = None
    idempotency_key: tuple[str, str] | None = None
    # Issued to a view that wants to take this terminal over. It is a second
    # one-use ticket beside ``websocket_ticket``, so a view that only waits
    # cannot end the reconnect of the view in use.
    recovery_ticket: str | None = None
    # Tickets another view made useless, so their holders can be told why.
    superseded_tickets: deque[str] = field(default_factory=lambda: deque(maxlen=16))


@dataclass(frozen=True, slots=True)
class ContainerTerminalOutput:
    sequence: int
    data: bytes


@dataclass(frozen=True, slots=True)
class ContainerTerminalExit:
    outcome: str
    exit_code: int | None = None
    error_code: str | None = None
    detail: str | None = None


@dataclass(slots=True)
class ContainerTerminalAttachment:
    id: str
    session_id: str
    engagement_id: str
    reconnect_ticket: str
    reconnect_grace_seconds: int
    replay_max_bytes: int
    oldest_sequence: int
    latest_sequence: int
    replay_truncated: bool
    next_sequence: int
    terminal_replay: deque[ContainerTerminalOutput] = field(default_factory=deque)
    wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    terminal_event: ContainerTerminalExit | None = None
    terminal_event_delivered: bool = False
    terminal_finishing: bool = False
    detached: bool = False


@dataclass
class _PublicIpRead:
    """The last public IP observation read from one terminal's container."""

    process: object
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    expires_at: float = 0.0
    address: str | None = None
    observed_at: datetime | None = None
    failure: tuple[str, str, int] | None = None


def _websocket_path(project_id: str, session_id: str) -> str:
    """Where a viewer connects; the API worker routes it by the project."""

    return f"/api/v1/container-terminals/{session_id}/ws?" + urlencode(
        {"engagement_id": project_id}
    )


def _terminal_container_prefix(project_id: str) -> str:
    """Start of the container names of one project's terminals."""

    digest = hashlib.sha256(project_id.encode("utf-8")).hexdigest()[:12]
    return f"nebula-terminal-{digest}-"


class ContainerTerminalService:
    """Owns short-lived terminal review, tickets, capacity, and cleanup."""

    def __init__(
        self,
        *,
        store: NebulaStore,
        tool_platform: RuntimePlatform | None,
        execution_service: ExecutionService | None = None,
        command_history: TerminalCommandHistory | None = None,
        credential_store: CredentialStore | None = None,
        operator_id: (MaybeAsync[[], str] | None) = None,
        audit_nonce_factory: Callable[[], str] | None = None,
        max_active: int = 32,
        reconnect_grace_seconds: float = TERMINAL_RECONNECT_GRACE_SECONDS,
        idle_timeout_seconds: float = TERMINAL_IDLE_TIMEOUT_SECONDS,
        watchdog_interval_seconds: float = 1.0,
        replay_max_bytes: int = TERMINAL_REPLAY_MAX_BYTES,
    ) -> None:
        if not 1 <= max_active <= 32:
            raise ValueError("terminal concurrency must be between 1 and 32")
        if reconnect_grace_seconds <= 0:
            raise ValueError("terminal reconnect grace must be positive")
        if idle_timeout_seconds < 0:
            raise ValueError("terminal idle timeout must be non-negative")
        if watchdog_interval_seconds <= 0:
            raise ValueError("terminal watchdog interval must be positive")
        if not 1 <= replay_max_bytes <= TERMINAL_REPLAY_MAX_BYTES:
            raise ValueError(
                f"terminal replay must be between 1 and {TERMINAL_REPLAY_MAX_BYTES} bytes"
            )
        self.store = store
        self.tool_platform = tool_platform
        self.execution_service = execution_service
        self.command_history = command_history
        self.credential_store = credential_store
        self.operator_id = operator_id or (lambda: "system")
        self.audit_nonce_factory = audit_nonce_factory or (
            lambda: secrets.token_urlsafe(24)
        )
        self.max_active = max_active
        self.reconnect_grace_seconds = reconnect_grace_seconds
        self.idle_timeout_seconds = idle_timeout_seconds
        self.watchdog_interval_seconds = watchdog_interval_seconds
        self.replay_max_bytes = replay_max_bytes
        self._preview_secret = os.urandom(32)
        self._lock = asyncio.Lock()
        self._sessions: dict[str, _TerminalReservation] = {}
        self._finishing_sessions: dict[str, _TerminalReservation] = {}
        # Ends in progress, held until their end record is written.
        self._ending_tasks: set[asyncio.Task[None]] = set()
        self._idempotency: dict[tuple[str, str], tuple[str, str]] = {}
        self._workspace_locks: dict[str, asyncio.Lock] = {}
        self._workspace_operations: set[str] = set()
        self._public_ip_reads: dict[str, _PublicIpRead] = {}
        self._shutting_down = False

    async def startup(self) -> None:
        # A project worker shares the container runtime and the spool directory
        # with the workers of every other project, whose terminals are live.
        lease = current_execution_lease()
        project_id = lease.project_id if lease is not None else None
        if self.command_history is not None:
            recovered = await self.command_history.recover_spools(project_id)
            if recovered:
                LOGGER.warning(
                    "recovered %d interrupted terminal audit spool(s)", recovered
                )
        if self.tool_platform is not None:
            await self.tool_platform.cleanup_operator_terminals(
                None
                if project_id is None
                else await self._owned_terminal_names(project_id)
            )
        await self._recover_interrupted_events()

    async def _owned_terminal_names(self, project_id: str) -> Callable[[str], bool]:
        prefix = _terminal_container_prefix(project_id)
        # Containers started before names carried their project.
        unmarked = {
            f"nebula-terminal-{event.operation_id.replace('-', '')[:40]}"
            for event in await self.store.open_container_terminal_events()
            if event.engagement_id == project_id
        }
        return lambda name: (
            name.startswith(prefix) or name.removesuffix("-egress") in unmarked
        )

    def bind_execution_service(self, service: ExecutionService) -> None:
        if service.store is not self.store:
            raise ValueError("execution service must share the terminal store")
        if self._sessions:
            raise ValueError("cannot bind execution service after terminal startup")
        self.execution_service = service

    def bind_command_history(self, history: TerminalCommandHistory) -> None:
        if history.database is not self.store.database:
            raise ValueError("command history must share the terminal database")
        if self._sessions:
            raise ValueError("cannot bind command history after terminal startup")
        self.command_history = history

    def bind_credential_store(self, credentials: CredentialStore) -> None:
        if self._sessions:
            raise ValueError("cannot bind credential storage after terminal startup")
        self.credential_store = credentials

    def uses_vpn_profile(self, profile_id: str) -> bool:
        return any(
            session.network.vpn_profile_id == profile_id
            for session in (
                *self._sessions.values(),
                *self._finishing_sessions.values(),
            )
        )

    async def _selected_vpn(self, engagement_id: str) -> tuple[VpnProfile, str] | None:
        policy_id = str(
            uuid5(NAMESPACE_URL, f"nebula:automation-policy:{engagement_id}")
        )
        try:
            policy = await self.store.get(AutomationProjectPolicy, policy_id)
        except NotFoundError:
            # diagnostic-expected: projects without a saved policy use direct networking.
            return None
        if policy.vpn_profile_id is None:
            return None
        if not policy.network_enabled:
            raise ContainerTerminalError(
                "vpn_unavailable",
                "enable project networking before starting a VPN terminal",
            )
        try:
            profile = await self.store.get(VpnProfile, policy.vpn_profile_id)
        except NotFoundError as exc:
            raise ContainerTerminalError(
                "vpn_unavailable",
                "the selected VPN profile no longer exists; choose another profile",
            ) from exc
        if self.credential_store is None:
            raise ContainerTerminalError(
                "vpn_unavailable", "VPN secret storage is unavailable"
            )
        from .runtime_credential_access import (
            credential_available_async,
            resolve_credential_async,
        )

        if not await credential_available_async(
            self.credential_store,
            profile.secret_ref,
            purpose="vpn",
            profile_id=profile.id,
        ):
            raise ContainerTerminalError(
                "vpn_unavailable",
                "the selected VPN profile is unavailable; upload it again or choose another profile",
            )
        return profile, (
            await resolve_credential_async(
                self.credential_store,
                profile.secret_ref,
                purpose="vpn",
                profile_id=profile.id,
            )
        ).get_secret_value()

    def workspace_lock(
        self, engagement_id: str
    ) -> asyncio.Lock | WorkspaceOperationLock:
        if self.execution_service is not None:
            return self.execution_service.engagement_lock(engagement_id)
        return self._workspace_locks.setdefault(engagement_id, asyncio.Lock())

    async def engagement_active(self, engagement_id: str) -> bool:
        return await self.engagement_active_count(engagement_id) > 0

    async def engagement_active_count(self, engagement_id: str) -> int:
        async with self._lock:
            return sum(
                session.request.engagement_id == engagement_id
                for session in (
                    *self._sessions.values(),
                    *self._finishing_sessions.values(),
                )
            )

    async def list_sessions(self, engagement_id: str) -> ContainerTerminalSessionList:
        """Read one Project's live sessions without issuing WebSocket tickets."""

        (await self.store.get(Engagement, engagement_id))
        await self._finish_expired_reconnects(engagement_id)
        async with self._lock:
            sessions = [
                ContainerTerminalSessionSummary(
                    session_id=session.id,
                    created_at=session.created_at,
                    state=(
                        "stopping"
                        if session.id in self._finishing_sessions
                        else session.state
                    ),
                    attached=session.attachment is not None,
                )
                for session in (
                    *self._sessions.values(),
                    *self._finishing_sessions.values(),
                )
                if session.request.engagement_id == engagement_id
            ]
        sessions.sort(key=lambda item: (item.created_at, item.session_id))
        return ContainerTerminalSessionList(
            engagement_id=engagement_id, sessions=sessions
        )

    async def close_project_session(
        self, engagement_id: str, session_id: str, expected_created_at: datetime
    ) -> ContainerTerminalSessionList:
        """Stop only the exact session previously read in this Project."""

        (await self.store.get(Engagement, engagement_id))
        async with self._lock:
            session = self._sessions.get(session_id) or self._finishing_sessions.get(
                session_id
            )
            if session is None or session.request.engagement_id != engagement_id:
                raise ContainerTerminalError(
                    "terminal_not_found",
                    "terminal session was not found in this Project",
                    status_code=404,
                )
            if session.created_at != expected_created_at:
                raise ContainerTerminalError(
                    "terminal_changed",
                    "terminal session changed; read its current identity before stopping it",
                )
        await self.close(session_id)
        if session.cleanup_error is not None:
            raise ContainerTerminalError(
                "terminal_cleanup_failed",
                "terminal container removal could not be verified; retry this stop",
                status_code=503,
            )
        return await self.list_sessions(engagement_id)

    async def capacity(self) -> ContainerTerminalCapacity:
        async with self._lock:
            active = len(self._sessions) + len(self._finishing_sessions)
            return ContainerTerminalCapacity(
                active_sessions=active,
                available_sessions=max(0, self.max_active - active),
                max_active_sessions=self.max_active,
            )

    async def public_ip(self, session_id: str) -> ContainerTerminalPublicIpStatus:
        async with self._lock:
            session = self._require_session_locked(session_id)
            process = session.process
            if process is None or session.state != "running":
                raise ContainerTerminalError(
                    "public_ip_pending",
                    "public IP is still being checked inside the container",
                    status_code=503,
                )
            # Forget reads of terminals that have ended.
            for stale in set(self._public_ip_reads) - set(self._sessions):
                self._public_ip_reads.pop(stale, None)
            read = self._public_ip_reads.get(session_id)
            if read is None or read.process is not process:
                read = _PublicIpRead(process=process)
                self._public_ip_reads[session_id] = read
        # Concurrent polls of one terminal share a single container exec.
        async with read.lock:
            if read.expires_at <= monotonic():
                try:
                    raw = await process.read_public_ip_status()
                    lines = raw.splitlines()
                    if len(lines) != 2:
                        raise ValueError("unexpected public IP status shape")
                    read.address = str(ipaddress.ip_address(lines[0].strip()))
                    read.observed_at = datetime.fromtimestamp(
                        int(lines[1]), tz=timezone.utc
                    )
                    read.failure = None
                    read.expires_at = monotonic() + PUBLIC_IP_CACHE_SECONDS
                except (
                    OSError,
                    ValueError,
                    SandboxError,
                ):  # diagnostic-expected: reported to the caller as public_ip_unavailable (503)
                    read.address = read.observed_at = None
                    read.failure = (
                        "public_ip_unavailable",
                        "the container has not reported a valid public IP yet",
                        503,
                    )
                    read.expires_at = monotonic() + PUBLIC_IP_FAILURE_CACHE_SECONDS
            address, observed_at, failure = (
                read.address,
                read.observed_at,
                read.failure,
            )
        if failure is not None or address is None or observed_at is None:
            code, detail, status_code = failure or (
                "public_ip_unavailable",
                "the container has not reported a valid public IP yet",
                503,
            )
            raise ContainerTerminalError(code, detail, status_code=status_code)
        return ContainerTerminalPublicIpStatus(
            address=address,
            observed_at=observed_at,
            stale=(utc_now() - observed_at).total_seconds() > 600,
        )

    async def engagement_public_ip(
        self, engagement_id: str
    ) -> ContainerTerminalPublicIpStatus:
        async with self._lock:
            candidates = [
                session
                for session in self._sessions.values()
                if session.request.engagement_id == engagement_id
                and session.state == "running"
                and session.process is not None
            ]
            if not candidates:
                raise ContainerTerminalError(
                    "public_ip_unavailable",
                    "start a terminal to observe its container public IP",
                    status_code=404,
                )
            session_id = max(candidates, key=lambda item: item.created_at).id
        return await self.public_ip(session_id)

    @asynccontextmanager
    async def guard_workspace_operation(
        self, engagement_id: str
    ) -> AsyncIterator[None]:
        """Serialize workspace mutations with terminals and code executions."""

        async with self._lock:
            if engagement_id in self._workspace_operations or any(
                session.request.engagement_id == engagement_id
                for session in (
                    *self._sessions.values(),
                    *self._finishing_sessions.values(),
                )
            ):
                raise ContainerTerminalError(
                    "workspace_busy",
                    "workspace cannot be changed while a terminal is pending or running",
                )
            self._workspace_operations.add(engagement_id)
        lock = self.workspace_lock(engagement_id)
        acquired = False
        try:
            await lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                lock.release()
            async with self._lock:
                self._workspace_operations.discard(engagement_id)

    async def shutdown(self) -> None:
        self._shutting_down = True
        async with self._lock:
            session_ids = [*self._sessions, *self._finishing_sessions]
        await gather_diagnostic(
            *(
                self.finish(
                    session_id,
                    outcome="interrupted",
                    detail="Core shut down before the terminal session ended",
                )
                for session_id in session_ids
            ),
            feature="terminal",
            event_code="terminal.shutdown.session_failed",
            failure_message="A terminal session did not shut down cleanly.",
            stage="shutdown",
        )
        # An end whose caller has left still owes its record. Its own task
        # already reports a failure.
        await asyncio.gather(*self._ending_tasks, return_exceptions=True)

    async def capabilities(self, engagement_id: str) -> ContainerTerminalCapabilities:
        (await self.store.get(Engagement, engagement_id))
        ready = False
        detail: str | None = None
        error_code: str | None = None
        workspace_entries: int | None = None
        workspace_max_entries: int | None = None
        network = ContainerTerminalNetworkSnapshot()
        if self.tool_platform is None:
            detail = "human terminal container execution is not configured"
        else:
            try:
                (await self.tool_platform.resolve_human_terminal_profile(engagement_id))
                ready = True
                selected_vpn = await self._selected_vpn(engagement_id)
                if selected_vpn is not None:
                    profile, _config = selected_vpn
                    network = ContainerTerminalNetworkSnapshot(
                        mode="vpn",
                        runtime_network="private_namespace",
                        vpn_profile_id=profile.id,
                        vpn_profile_revision=profile.revision,
                        vpn_profile_name=profile.name,
                    )
            except (RuntimePlatformError, ContainerTerminalError) as exc:
                record_caught_exception(
                    "terminal",
                    "terminal.container_terminal.caught_failure_001",
                    "A handled terminal operation raised an exception.",
                    exc,
                    stage="container_terminal",
                )
                detail = (
                    exc.detail if isinstance(exc, ContainerTerminalError) else str(exc)
                )
                error_code = (
                    exc.code
                    if isinstance(exc, ContainerTerminalError)
                    else "runner_unavailable"
                )
        return ContainerTerminalCapabilities(
            engagement_id=engagement_id,
            ready=ready,
            detail=detail,
            error_code=error_code,
            workspace_entries=workspace_entries,
            workspace_max_entries=workspace_max_entries,
            network=network,
            idle_timeout_seconds=int(self.idle_timeout_seconds),
        )

    async def preflight(
        self, request: ContainerTerminalPreflightRequest
    ) -> ContainerTerminalPreflightResponse:
        try:
            response, _prepared = await self._create_preview(request)
            return response
        except ContainerTerminalError as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_002",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            return ContainerTerminalPreflightResponse(
                allowed=False,
                error_code=exc.code,
                detail=exc.detail,
            )
        except RuntimePlatformError as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_003",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            return ContainerTerminalPreflightResponse(
                allowed=False,
                error_code="runtime_unavailable",
                detail=str(exc),
            )

    async def start(
        self, request: ContainerTerminalStartRequest
    ) -> ContainerTerminalStartResponse:
        base = ContainerTerminalPreflightRequest.model_validate(
            request.model_dump(
                exclude={
                    "preview_token",
                    "preview_fingerprint",
                    "client_idempotency_key",
                }
            )
        )
        request_fingerprint = _digest_json(base.model_dump(mode="json"))
        signed = self._verify_preview(
            request.preview_token, request.preview_fingerprint
        )
        if signed.get("request_fingerprint") != request_fingerprint:
            raise ContainerTerminalError(
                "preview_stale", "terminal preview does not match the request"
            )
        if signed.get("operator_id") != (await call_async(self.operator_id)):
            raise ContainerTerminalError(
                "preview_stale", "active operator changed after terminal review"
            )
        preview, prepared = await self._create_preview(base)
        if not preview.allowed:
            raise ContainerTerminalError(
                preview.error_code or "policy_denied", preview.detail
            )
        if preview.preview_fingerprint != request.preview_fingerprint:
            raise ContainerTerminalError(
                "preview_stale",
                "runner, policy, target resolution, or limits changed after review",
            )
        if self._shutting_down:
            raise ContainerTerminalError(
                "runner_unavailable", "Core is shutting down", status_code=503
            )

        key = (request.engagement_id, request.client_idempotency_key)
        async with self._lock:
            existing = self._idempotency.get(key)
            if existing is not None:
                prior_fingerprint, prior_session_id = existing
                if prior_fingerprint != request_fingerprint:
                    raise ContainerTerminalError(
                        "idempotency_conflict",
                        "idempotency key was reused for different terminal input",
                    )
                prior = self._sessions.get(prior_session_id)
                if prior is None:
                    raise ContainerTerminalError(
                        "idempotency_conflict",
                        "that request already created a terminal session; use a new idempotency key",
                    )
                return self._start_response(prior)
            if request.engagement_id in self._workspace_operations:
                raise ContainerTerminalError(
                    "workspace_busy",
                    "workspace cannot start a terminal while a destructive operation is running",
                )
            if len(self._sessions) + len(self._finishing_sessions) >= self.max_active:
                raise ContainerTerminalError(
                    "terminal_capacity",
                    "container terminal capacity is currently full",
                    status_code=429,
                )
            session_id = str(uuid4())
            ticket = secrets.token_urlsafe(32)
            audit_nonce = self.audit_nonce_factory()
            operator_id = await call_async(self.operator_id)
            expires = utc_now() + timedelta(seconds=TICKET_TTL_SECONDS)
            parser = (
                self.command_history.new_parser(
                    nonce=audit_nonce,
                    engagement_id=base.engagement_id,
                    session_id=session_id,
                    operator_id=operator_id,
                    runtime_image_digest=prepared.resolution.image.digest,
                    manifest_sha256=(
                        prepared.resolution.image.security_tool_manifest_sha256
                    ),
                    default_tools=prepared.resolution.image.security_tools,
                )
                if self.command_history is not None
                else Osc633CommandParser(nonce=audit_nonce)
            )
            reservation = _TerminalReservation(
                id=session_id,
                request=base,
                request_fingerprint=request_fingerprint,
                preview_fingerprint=request.preview_fingerprint,
                runtime=prepared.runtime,
                network=prepared.network,
                operator_id=operator_id,
                websocket_ticket=ticket,
                ticket_expires_at=expires,
                start_websocket_ticket=ticket,
                start_ticket_expires_at=expires,
                created_at=utc_now(),
                audit_nonce=audit_nonce,
                last_activity=monotonic(),
                parser=parser,
                idempotency_key=key,
            )
            self._sessions[session_id] = reservation
            self._idempotency[key] = (request_fingerprint, session_id)
            reservation.expiry_task = create_diagnostic_task(
                self._expire_ticket(session_id),
                feature="terminal",
                event_code="terminal.ticket_expiry",
                failure_message="Terminal ticket expiry supervision failed.",
                name=f"container-terminal-ticket-{session_id}",
            )
        (
            await self._event(
                reservation,
                "container_terminal.pending",
                {
                    "status": "pending",
                    "preview_fingerprint": request.preview_fingerprint,
                    "runtime": prepared.runtime.model_dump(mode="json"),
                    "network": prepared.network.model_dump(mode="json"),
                    "security": prepared.security.model_dump(mode="json"),
                    "limits": _terminal_limits().model_dump(mode="json"),
                    "workspace": "/workspace",
                },
                key="pending",
            )
        )
        return self._start_response(reservation)

    async def recover(
        self,
        engagement_id: str,
    ) -> ContainerTerminalRecoveryResponse:
        """Issue a fresh one-use ticket for this Project's active terminal.

        Recovery never creates a process or extends a running session's
        disconnect grace. Repeated authenticated calls rotate the one recovery
        ticket, so a response lost during a webview restart can be retried
        without collecting valid credentials. The view in use keeps its own
        reconnect ticket: if its transport drops briefly, either view may
        attach first. While it is attached, attach() rejects a second live
        socket and the bounded client retry can claim the terminal after the
        old transport closes; that ends the older view's ticket.
        """

        (await self.store.get(Engagement, engagement_id))
        await self._finish_expired_reconnects(engagement_id)
        async with self._lock:
            sessions = sorted(
                (
                    item
                    for item in self._sessions.values()
                    if item.request.engagement_id == engagement_id
                ),
                key=lambda item: (item.created_at, item.id),
            )
            if not sessions:
                return ContainerTerminalRecoveryResponse(active=False)
            if len(sessions) > 1:
                raise ContainerTerminalError(
                    "multiple_terminals_active",
                    "this Project has multiple active terminals; use multi-terminal recovery",
                )
            session = sessions[0]
            if session.state == "claimed":
                raise ContainerTerminalError(
                    "terminal_connecting",
                    "terminal is already being connected",
                )
            return self._recover_session_locked(session, utc_now())

    async def recover_all(
        self,
        engagement_id: str,
    ) -> ContainerTerminalRecoveryListResponse:
        """Issue fresh one-use tickets for every active Project terminal."""

        (await self.store.get(Engagement, engagement_id))
        await self._finish_expired_reconnects(engagement_id)
        async with self._lock:
            sessions = sorted(
                (
                    item
                    for item in self._sessions.values()
                    if item.request.engagement_id == engagement_id
                ),
                key=lambda item: (item.created_at, item.id),
            )
            if any(session.state == "claimed" for session in sessions):
                raise ContainerTerminalError(
                    "terminal_connecting",
                    "a terminal is already being connected",
                )
            recovered: list[ContainerTerminalRecoveredSession] = []
            now = utc_now()
            for session in sessions:
                response = self._recover_session_locked(session, now)
                assert response.session is not None
                assert response.runtime is not None
                assert response.network is not None
                recovered.append(
                    ContainerTerminalRecoveredSession(
                        session=response.session,
                        runtime=response.runtime,
                        network=response.network,
                    )
                )
            return ContainerTerminalRecoveryListResponse(sessions=recovered)

    async def _finish_expired_reconnects(self, engagement_id: str) -> None:
        now = utc_now()
        async with self._lock:
            expired_session_ids = [
                session.id
                for session in self._sessions.values()
                if session.request.engagement_id == engagement_id
                and session.state == "running"
                and session.attachment is None
                and session.ticket_expires_at is not None
                and session.ticket_expires_at <= now
            ]
        for session_id in expired_session_ids:
            await self.finish(
                session_id,
                outcome="reconnect_timeout",
                detail="terminal reconnect grace expired",
                error_code="reconnect_timeout",
            )

    def _recover_session_locked(
        self,
        session: _TerminalReservation,
        now: datetime,
    ) -> ContainerTerminalRecoveryResponse:
        if session.state == "pending":
            ticket_expires_at = now + timedelta(seconds=TICKET_TTL_SECONDS)
            self._cancel_session_task_locked(session, "expiry_task")
            session.expiry_task = create_diagnostic_task(
                self._expire_ticket(session.id),
                feature="terminal",
                event_code="terminal.ticket_expiry",
                failure_message="Terminal ticket expiry supervision failed.",
                name=f"container-terminal-ticket-{session.id}",
            )
        elif session.attachment is None and session.ticket_expires_at is not None:
            # Preserve the original disconnect deadline. Merely viewing a
            # route must not keep an unattended container alive forever.
            ticket_expires_at = session.ticket_expires_at
        else:
            ticket_expires_at = now + timedelta(seconds=self.reconnect_grace_seconds)

        ticket = secrets.token_urlsafe(32)
        if session.recovery_ticket is not None:
            session.superseded_tickets.append(session.recovery_ticket)
        session.recovery_ticket = ticket
        if session.attachment is None:
            session.ticket_expires_at = ticket_expires_at
        if (
            session.attachment is None
            and session.state == "running"
            and session.grace_task is None
        ):
            session.grace_task = create_diagnostic_task(
                self._expire_reconnect_grace(session.id),
                feature="terminal",
                event_code="terminal.reconnect_grace",
                failure_message="Terminal reconnect-grace supervision failed.",
                name=f"container-terminal-grace-{session.id}",
            )

        recovered = ContainerTerminalStartResponse(
            session_id=session.id,
            created_at=session.created_at,
            websocket_ticket=ticket,
            ticket_expires_at=ticket_expires_at,
            websocket_path=_websocket_path(session.request.engagement_id, session.id),
            reconnect_grace_seconds=max(1, int(self.reconnect_grace_seconds)),
            replay_max_bytes=self.replay_max_bytes,
            # A recovered view owns a new terminal surface. Replaying from zero
            # restores as much bounded viewport history as Core still holds.
            last_sequence=0,
        )
        return ContainerTerminalRecoveryResponse(
            active=True,
            session=recovered,
            runtime=session.runtime,
            network=session.network,
        )

    async def claim(self, session_id: str, ticket: str) -> str:
        """Compatibility seam for direct service users.

        WebSocket callers should use :meth:`attach`, which atomically claims a
        ticket, launches when needed, and establishes replay state.
        """

        async with self._lock:
            session = self._require_session_locked(session_id)
            if session.state != "pending":
                raise ContainerTerminalError(
                    "ticket_used", "terminal WebSocket ticket has already been used"
                )
            self._validate_ticket_locked(session, ticket)
            self._spend_ticket_locked(session, ticket)
            session.state = "claimed"
            self._rotate_ticket_locked(session)
            self._cancel_session_task_locked(session, "expiry_task")
        await self._record_claim(session)
        return session.request.engagement_id

    async def launch(self, session_id: str) -> SandboxTerminalProcess:
        """Compatibility seam that launches a previously claimed session."""

        return await self._launch_session(session_id, expected_state="claimed")

    async def attach(
        self,
        session_id: str,
        ticket: str,
        *,
        after_sequence: int = 0,
    ) -> ContainerTerminalAttachment:
        if after_sequence < 0:
            raise ContainerTerminalError(
                "invalid_sequence", "terminal replay sequence cannot be negative"
            )
        launch_required = False
        async with self._lock:
            session = self._require_session_locked(session_id)
            if any(
                hmac.compare_digest(superseded, ticket)
                for superseded in session.superseded_tickets
            ):
                raise ContainerTerminalError(
                    TERMINAL_OPENED_ELSEWHERE,
                    "This terminal was opened in another tab or window. "
                    "It is still running there.",
                )
            if session.attachment is not None:
                raise ContainerTerminalError(
                    "terminal_attached",
                    "terminal already has an active WebSocket attachment",
                )
            if session.state not in {"pending", "running"}:
                raise ContainerTerminalError(
                    "terminal_connecting",
                    "terminal is already being connected",
                )
            self._validate_ticket_locked(session, ticket)
            latest_sequence = session.next_sequence - 1
            if after_sequence > latest_sequence:
                raise ContainerTerminalError(
                    "invalid_sequence",
                    "terminal replay sequence is newer than available output",
                )
            oldest_sequence = (
                session.replay[0].sequence if session.replay else session.next_sequence
            )
            next_sequence = max(after_sequence + 1, oldest_sequence)
            reconnect_ticket = secrets.token_urlsafe(32)
            attachment = ContainerTerminalAttachment(
                id=str(uuid4()),
                session_id=session.id,
                engagement_id=session.request.engagement_id,
                reconnect_ticket=reconnect_ticket,
                reconnect_grace_seconds=max(1, int(self.reconnect_grace_seconds)),
                replay_max_bytes=self.replay_max_bytes,
                oldest_sequence=oldest_sequence,
                latest_sequence=latest_sequence,
                replay_truncated=(after_sequence < oldest_sequence - 1),
                next_sequence=next_sequence,
            )
            self._spend_ticket_locked(session, ticket)
            session.websocket_ticket = reconnect_ticket
            session.ticket_expires_at = None
            session.attachment = attachment
            self._cancel_session_task_locked(session, "expiry_task")
            self._cancel_session_task_locked(session, "grace_task")
            if session.state == "pending":
                session.state = "launching"
                launch_required = True
        if launch_required:
            await self._record_claim(session)
            try:
                await self._launch_session(session_id, expected_state="launching")
            except asyncio.CancelledError as caught_error:
                # The WebSocket task went away (tab closed, server shutdown)
                # while the container was starting. ``CancelledError`` is not
                # an ``Exception``, so the session used to stay in
                # ``launching`` with both watchdog tasks already cancelled:
                # nothing reaped it, every reconnect answered
                # ``terminal_attached`` and workspace reset stayed blocked.
                record_caught_exception(
                    "terminal",
                    "terminal.container_terminal.caught_failure_027",
                    "A handled terminal operation raised an exception.",
                    caught_error,
                    stage="container_terminal",
                )
                await asyncio.shield(self._abandon_launch(session_id))
                raise
            except Exception as caught_error:
                record_caught_exception(
                    "terminal",
                    "terminal.container_terminal.caught_failure_004",
                    "A handled terminal operation raised an exception.",
                    caught_error,
                    stage="container_terminal",
                )
                await self.detach(attachment)
                raise
        return attachment

    async def _record_claim(self, session: _TerminalReservation) -> None:
        """Record a claim; a session whose claim is not saved ends here.

        Its ticket is spent and no timer runs, so nothing else would free it.
        """

        try:
            await self._event(
                session,
                "container_terminal.claimed",
                {"status": "connecting"},
                key="claimed",
            )
        except BaseException as error:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.claim_unrecorded",
                "A terminal was closed because its connection was not recorded.",
                error,
                stage="container_terminal",
            )
            try:
                await asyncio.shield(
                    self.finish(
                        session.id,
                        outcome="failed",
                        detail="the terminal connection could not be recorded",
                        error_code="claim_unrecorded",
                    )
                )
            except Exception as finish_error:
                # The store that refused the claim may refuse this event too.
                # The session is already released; the next start records it.
                record_caught_exception(
                    "terminal",
                    "terminal.container_terminal.claim_end_unrecorded",
                    "The end of an unrecorded terminal was not saved.",
                    finish_error,
                    stage="container_terminal",
                )
            raise

    async def _abandon_launch(self, session_id: str) -> None:
        """Release a session whose attach was cancelled mid-launch."""

        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None or session.state != "launching":
                return
        await self.finish(
            session_id,
            outcome="failed",
            detail="terminal launch was cancelled before the container connected",
            error_code="launch_cancelled",
        )

    async def next_event(
        self, attachment: ContainerTerminalAttachment
    ) -> ContainerTerminalOutput | ContainerTerminalExit:
        while True:
            async with self._lock:
                if attachment.detached:
                    raise ContainerTerminalError(
                        "terminal_detached", "terminal attachment is closed"
                    )
                if attachment.terminal_replay:
                    output = attachment.terminal_replay.popleft()
                    attachment.next_sequence = output.sequence + 1
                    return output
                session = self._sessions.get(attachment.session_id)
                if session is not None and session.attachment is attachment:
                    # Replay sequences are contiguous, so the next one is found
                    # by position; a scan here took seconds on many small chunks.
                    replay = session.replay
                    index = (
                        max(0, attachment.next_sequence - replay[0].sequence)
                        if replay
                        else 0
                    )
                    if index < len(replay):
                        output = replay[index]
                        attachment.next_sequence = output.sequence + 1
                        return output
                if (
                    attachment.terminal_event is not None
                    and not attachment.terminal_event_delivered
                ):
                    attachment.terminal_event_delivered = True
                    return attachment.terminal_event
                if session is None and attachment.terminal_finishing:
                    attachment.wakeup.clear()
                elif session is None or session.attachment is not attachment:
                    raise ContainerTerminalError(
                        "terminal_detached", "terminal attachment is closed"
                    )
                else:
                    attachment.wakeup.clear()
            await attachment.wakeup.wait()

    async def detach(self, attachment: ContainerTerminalAttachment) -> None:
        async with self._lock:
            session = self._sessions.get(attachment.session_id)
            if (
                session is None
                or session.attachment is not attachment
                or attachment.detached
            ):
                attachment.detached = True
                attachment.wakeup.set()
                return
            session.attachment = None
            attachment.detached = True
            attachment.wakeup.set()
            if session.state == "running":
                session.ticket_expires_at = utc_now() + timedelta(
                    seconds=self.reconnect_grace_seconds
                )
                session.grace_task = create_diagnostic_task(
                    self._expire_reconnect_grace(session.id),
                    feature="terminal",
                    event_code="terminal.reconnect_grace",
                    failure_message="Terminal reconnect-grace supervision failed.",
                    name=f"container-terminal-grace-{session.id}",
                )

    async def write_input(
        self, attachment: ContainerTerminalAttachment, data: bytes
    ) -> None:
        async with self._lock:
            session = self._require_attachment_locked(attachment)
            process = session.process
            if process is None or session.state != "running":
                raise ContainerTerminalError(
                    "terminal_not_ready", "terminal process is not running"
                )
        await process.write(data)
        await self.touch(attachment.session_id)

    async def resize(
        self,
        attachment: ContainerTerminalAttachment,
        columns: int,
        rows: int,
    ) -> None:
        async with self._lock:
            session = self._require_attachment_locked(attachment)
            process = session.process
            if process is None or session.state != "running":
                raise ContainerTerminalError(
                    "terminal_not_ready", "terminal process is not running"
                )
        process.resize(columns, rows)

    async def close_attachment(self, attachment: ContainerTerminalAttachment) -> None:
        async with self._lock:
            self._require_attachment_locked(attachment)
        await self.finish(attachment.session_id, outcome="closed")

    async def close(self, session_id: str) -> None:
        """Idempotently stop a terminal whether or not a WebSocket is attached."""

        await self.finish(session_id, outcome="closed")

    async def touch(self, session_id: str) -> None:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                session.last_activity = monotonic()

    async def idle_seconds(self, session_id: str) -> float:
        async with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                return float("inf")
            return max(0.0, monotonic() - session.last_activity)

    async def finish(
        self,
        session_id: str,
        *,
        outcome: str,
        exit_code: int | None = None,
        detail: str | None = None,
        error_code: str | None = None,
    ) -> None:
        """End a session once; other callers wait for that end.

        The session leaves the live list first, so its cleanup and end record
        run in their own task: a caller cancelled meanwhile (a closing
        WebSocket) stops waiting at once and never cuts them short.
        """

        tasks: list[asyncio.Task[None]] = []
        finishing_waiter: asyncio.Event | None = None
        finishing: _TerminalReservation | None = None
        async with self._lock:
            session = self._sessions.pop(session_id, None)
            if session is None:
                finishing = self._finishing_sessions.get(session_id)
                if finishing is None:
                    return
                finishing_waiter = finishing.finished
            else:
                self._finishing_sessions[session_id] = session
                if session.idempotency_key is not None:
                    recorded = self._idempotency.get(session.idempotency_key)
                    if recorded is not None and recorded[1] == session_id:
                        # The terminal tab re-posts the same key on Retry;
                        # keeping the entry after the session died made that
                        # a permanent 409 and grew the map for the process
                        # lifetime.
                        del self._idempotency[session.idempotency_key]
                for attribute in (
                    "expiry_task",
                    "grace_task",
                    "reader_task",
                    "monitor_task",
                    "watchdog_task",
                ):
                    task = getattr(session, attribute)
                    setattr(session, attribute, None)
                    if task is not None and task is not asyncio.current_task():
                        task.cancel()
                        tasks.append(task)
                if session.attachment is not None:
                    session.attachment.terminal_finishing = True
        if finishing_waiter is not None:
            await finishing_waiter.wait()
            assert finishing is not None
            if finishing.cleanup_error is not None and finishing.process is not None:
                try:
                    await finishing.process.close()
                except Exception as exc:
                    record_caught_exception(
                        "terminal",
                        "terminal.container_terminal.cleanup_retry_failed",
                        "Terminal container removal retry could not be verified.",
                        exc,
                        stage="cleanup",
                    )
                    finishing.cleanup_error = exc
                else:
                    finishing.cleanup_error = None
                    async with self._lock:
                        if self._finishing_sessions.get(session_id) is finishing:
                            self._finishing_sessions.pop(session_id, None)
            return
        assert session is not None
        # Nothing awaits between taking the session above and starting this.
        ending = create_diagnostic_task(
            self._end_session(
                session,
                tasks,
                outcome=outcome,
                exit_code=exit_code,
                detail=detail,
                error_code=error_code,
            ),
            feature="terminal",
            event_code="terminal.session.end",
            failure_message="A terminal session's end was not recorded.",
            name=f"container-terminal-end-{session_id}",
        )
        self._ending_tasks.add(ending)
        ending.add_done_callback(self._ending_tasks.discard)
        await asyncio.shield(ending)

    async def _end_session(
        self,
        session: _TerminalReservation,
        tasks: list[asyncio.Task[None]],
        *,
        outcome: str,
        exit_code: int | None,
        detail: str | None,
        error_code: str | None,
    ) -> None:
        """Release a session taken by ``finish`` and record how it ended."""

        session_id = session.id
        unfinished_capture = None
        if tasks:
            await gather_diagnostic(
                *tasks,
                feature="terminal",
                event_code="terminal.session.cleanup_task_failed",
                failure_message="A terminal supervision task failed during cleanup.",
                stage="cleanup",
            )
        tail = TerminalCommandParseResult(b"")
        async with session.parser_lock:
            unrecorded = session.parser.active_command
            try:
                tail, unfinished_capture = await asyncio.to_thread(
                    _finish_terminal_parser,
                    session.parser,
                    exit_code,
                    outcome,
                    detail,
                )
            except Exception as exc:
                # A full disk fails this last spool sync too. The terminal must
                # still end; the gap is recorded below and the spool stays for
                # recovery when Core next starts.
                record_caught_exception(
                    "terminal-audit",
                    "terminal-audit.parser.finish_failed",
                    "The last terminal command could not be recorded.",
                    exc,
                    stage="audit-integrity",
                )
                session.audit_error = session.audit_error or exc
        if tail.passthrough:
            self._publish_output_locked(session, tail.passthrough)
        if session.attachment is not None:
            session.attachment.terminal_replay.extend(
                output
                for output in session.replay
                if output.sequence >= session.attachment.next_sequence
            )
        cleanup_error: Exception | None = None
        try:
            if session.process is not None:
                await session.process.close()
        except Exception as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_006",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            cleanup_error = exc
        if cleanup_error is not None:
            if detail is None:
                detail = f"terminal cleanup reported: {type(cleanup_error).__name__}"
            error_code = error_code or "cleanup_failed"
        if session.audit_task is not None:
            if unfinished_capture is not None:
                await session.audit_queue.put(unfinished_capture)
            await session.audit_queue.put(None)
            await gather_diagnostic(
                session.audit_task,
                feature="terminal-audit",
                event_code="terminal-audit.writer.cleanup_failed",
                failure_message="The terminal audit writer did not stop cleanly.",
                stage="cleanup",
            )
            session.audit_task = None
        elif unfinished_capture is not None:
            await self._persist_capture(session, unfinished_capture)
        if session.audit_error is not None and self.command_history is not None:
            sequence, command = unrecorded or (None, None)
            await self._record_audit_gap(
                session,
                session.audit_error,
                {
                    "shell_sequence": sequence,
                    "command_sha256": hashlib.sha256(
                        command.encode("utf-8")
                    ).hexdigest()
                    if command is not None
                    else None,
                    "output_sha256": None,
                },
                key="audit-gap-parser",
            )
        async with self._lock:
            session.cleanup_error = cleanup_error
            if cleanup_error is None:
                self._finishing_sessions.pop(session_id, None)
            session.finished.set()
        if session.attachment is not None:
            session.attachment.terminal_event = ContainerTerminalExit(
                outcome=outcome,
                exit_code=exit_code,
                error_code=error_code,
                detail=detail,
            )
            session.attachment.terminal_finishing = False
            session.attachment.wakeup.set()
        duration = max(0.0, (utc_now() - session.created_at).total_seconds())
        payload: dict[str, object] = {
            "status": outcome,
            "exit_code": exit_code,
            "error_code": error_code,
            "duration_seconds": duration,
        }
        if detail:
            payload["detail"] = detail[:1_000]
        (
            await self._event(
                session,
                "container_terminal.terminal",
                payload,
                key="terminal",
            )
        )

    async def _launch_session(
        self,
        session_id: str,
        *,
        expected_state: Literal["claimed", "launching"],
    ) -> SandboxTerminalProcess:
        async with self._lock:
            session = self._require_session_locked(session_id)
            if session.state != expected_state:
                raise ContainerTerminalError(
                    "terminal_not_found",
                    "terminal session is not connectable",
                    status_code=404,
                )
        try:
            preview, prepared = await self._create_preview(session.request)
            if (
                not preview.allowed
                or preview.preview_fingerprint != session.preview_fingerprint
            ):
                raise ContainerTerminalError(
                    "preview_stale",
                    "runner, policy, DNS, or limits changed before container launch",
                )
            audit_environment = {
                **prepared.sandbox_request.environment,
                "PS0": terminal_ps0(session.audit_nonce),
                "PROMPT_COMMAND": terminal_prompt_command(session.audit_nonce),
            }
            sandbox_request = prepared.sandbox_request.model_copy(
                update={"environment": audit_environment}
            )
            from .memory_runtime import managed_compute

            with managed_compute(
                session.request.engagement_id, "interactive_terminal", session.id
            ):
                process = await prepared.resolution.runner.open_terminal(
                    sandbox_request,
                    container_name=_terminal_container_prefix(
                        session.request.engagement_id
                    )
                    + session.id.replace("-", "")[:32],
                    columns=session.request.columns,
                    rows=session.request.rows,
                    vpn_config=prepared.vpn_config,
                )
        except (SandboxError, RuntimePlatformError) as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_007",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            await self.finish(
                session_id,
                outcome="failed",
                detail=str(exc),
                error_code="runner_unavailable",
            )
            raise ContainerTerminalError(
                "runner_unavailable", str(exc), status_code=503
            ) from exc
        except ContainerTerminalError as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_008",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            await self.finish(
                session_id,
                outcome="failed",
                detail=exc.detail,
                error_code=exc.code,
            )
            raise
        except Exception as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_009",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            detail = f"terminal launch failed ({type(exc).__name__})"
            await self.finish(
                session_id,
                outcome="failed",
                detail=detail,
                error_code="runner_unavailable",
            )
            raise ContainerTerminalError(
                "runner_unavailable",
                detail,
                status_code=503,
            ) from exc
        interrupted = False
        try:
            await self._lock.acquire()
        except asyncio.CancelledError as caught_error:
            # Cancelled while waiting for the service lock after the container
            # started: nothing references the process yet, so close it here or
            # it would run until the next Core restart.
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_028",
                "A handled terminal operation raised an exception.",
                caught_error,
                stage="container_terminal",
            )
            await asyncio.shield(process.close())
            raise
        try:
            current = self._sessions.get(session_id)
            if current is None or current.state != expected_state:
                interrupted = True
            else:
                current.process = process
                current.state = "running"
                current.last_activity = monotonic()
                current.reader_task = create_diagnostic_task(
                    self._read_process_output(current.id, process),
                    feature="terminal",
                    event_code="terminal.output_reader",
                    failure_message="Terminal output supervision stopped unexpectedly.",
                    name=f"container-terminal-reader-{current.id}",
                )
                current.audit_task = create_diagnostic_task(
                    self._audit_writer(current),
                    feature="terminal-audit",
                    event_code="terminal-audit.writer",
                    failure_message="Terminal audit persistence stopped unexpectedly.",
                    name=f"container-terminal-audit-{current.id}",
                )
                current.monitor_task = create_diagnostic_task(
                    self._monitor_process(current.id, process),
                    feature="terminal",
                    event_code="terminal.process_monitor",
                    failure_message="Terminal process monitoring stopped unexpectedly.",
                    name=f"container-terminal-monitor-{current.id}",
                )
                current.watchdog_task = create_diagnostic_task(
                    self._watchdog(current.id),
                    feature="terminal",
                    event_code="terminal.idle_watchdog",
                    failure_message="Terminal idle supervision stopped unexpectedly.",
                    name=f"container-terminal-watchdog-{current.id}",
                )
                session = current
        finally:
            self._lock.release()
        if interrupted:
            await process.close()
            raise ContainerTerminalError(
                "interrupted", "terminal launch was interrupted"
            )
        (
            await self._event(
                session,
                "container_terminal.running",
                {
                    "status": "running",
                    "container_name": process.container_name,
                    "workspace": "/workspace",
                },
                key="running",
            )
        )
        return process

    async def _read_process_output(
        self, session_id: str, process: SandboxTerminalProcess
    ) -> None:
        try:
            while True:
                data = await process.read(TERMINAL_OUTPUT_CHUNK_BYTES)
                if not data:
                    async with self._lock:
                        session = self._sessions.get(session_id)
                        if session is None or session.process is not process:
                            return
                    async with session.parser_lock:
                        tail = session.parser.flush()
                    if tail.passthrough:
                        self._publish_output_locked(session, tail.passthrough)
                    return
                async with self._lock:
                    session = self._sessions.get(session_id)
                    if session is None or session.process is not process:
                        return
                    session.last_activity = monotonic()
                async with session.parser_lock:
                    try:
                        parsed = await _feed_terminal_parser(session.parser, data)
                    except Exception as exc:
                        # diagnostic-expected: recorded by the outer handler; finish() records the audit gap.
                        session.audit_error = exc
                        raise
                async with self._lock:
                    still_active = (
                        self._sessions.get(session_id) is session
                        and session.process is process
                    )
                    if parsed.passthrough:
                        self._publish_output_locked(session, parsed.passthrough)
                if self.command_history is not None:
                    for capture in parsed.captures:
                        if session.audit_task is not None:
                            await session.audit_queue.put(capture)
                        else:
                            await self._persist_capture(session, capture)
                    for command_record in parsed.records:
                        try:
                            await self.command_history.record(
                                engagement_id=session.request.engagement_id,
                                session_id=session.id,
                                command=command_record.command,
                                cwd=command_record.cwd,
                                exit_code=command_record.exit_code,
                            )
                        except Exception as exc:
                            record_caught_exception(
                                "terminal",
                                "terminal.container_terminal.caught_failure_010",
                                "A handled terminal operation raised an exception.",
                                exc,
                                stage="container_terminal",
                            )
                            LOGGER.warning(
                                "terminal command history write failed (%s)",
                                type(exc).__name__,
                            )
                if not still_active:
                    return
        except asyncio.CancelledError as caught_error:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_011",
                "A handled terminal operation raised an exception.",
                caught_error,
                stage="container_terminal",
            )
            raise
        except Exception as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_012",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            await self.finish(
                session_id,
                outcome="failed",
                error_code="terminal_io",
                detail=f"terminal output reader failed ({type(exc).__name__})",
            )

    async def _audit_writer(self, session: _TerminalReservation) -> None:
        while True:
            capture = await session.audit_queue.get()
            try:
                if capture is None:
                    return
                await self._persist_capture(session, capture)
            finally:
                session.audit_queue.task_done()

    async def _persist_capture(
        self,
        session: _TerminalReservation,
        capture: CapturedTerminalCommand,
    ) -> None:
        if self.command_history is None:
            return
        try:
            await self.command_history.record_capture(
                engagement_id=session.request.engagement_id,
                session_id=session.id,
                operator_id=session.operator_id,
                capture=capture,
            )
        except Exception as exc:
            record_caught_exception(
                "terminal-audit",
                "terminal-audit.persistence.caught_failure_013",
                "A handled terminal audit operation raised an exception.",
                exc,
                stage="audit-persistence",
            )
            LOGGER.error(
                "terminal audit persistence failed for session %s (%s)",
                session.id,
                type(exc).__name__,
            )
            await self._record_audit_gap(
                session,
                exc,
                {
                    "shell_sequence": capture.shell_sequence,
                    "command_sha256": hashlib.sha256(
                        capture.command.encode("utf-8")
                    ).hexdigest(),
                    "output_sha256": capture.output_sha256,
                },
                key=f"audit-gap-{capture.shell_sequence}",
            )

    async def _record_audit_gap(
        self,
        session: _TerminalReservation,
        error: Exception,
        payload: dict[str, object],
        *,
        key: str,
    ) -> None:
        try:
            await self._event(
                session,
                "container_terminal.audit_gap",
                {
                    "status": "capture_failed",
                    **payload,
                    "error": type(error).__name__,
                },
                key=key,
            )
        except Exception as caught_error:
            record_caught_exception(
                "terminal-audit",
                "terminal-audit.gap_event.caught_failure_014",
                "A terminal audit integrity gap could not be persisted.",
                caught_error,
                stage="audit-integrity",
            )
            LOGGER.exception("terminal audit-gap event persistence also failed")

    def _publish_output_locked(
        self,
        session: _TerminalReservation,
        data: bytes,
    ) -> None:
        offset = 0
        while offset < len(data):
            chunk = data[offset : offset + self.replay_max_bytes]
            offset += len(chunk)
            output = ContainerTerminalOutput(
                sequence=session.next_sequence,
                data=chunk,
            )
            session.next_sequence += 1
            session.replay.append(output)
            session.replay_bytes += len(chunk)
            while session.replay_bytes > self.replay_max_bytes:
                removed = session.replay.popleft()
                session.replay_bytes -= len(removed.data)
            if session.attachment is not None:
                session.attachment.wakeup.set()

    async def _monitor_process(
        self, session_id: str, process: SandboxTerminalProcess
    ) -> None:
        try:
            exit_code = await process.wait()
            async with self._lock:
                session = self._sessions.get(session_id)
                reader = session.reader_task if session is not None else None
            if reader is not None and reader is not asyncio.current_task():
                try:
                    await asyncio.wait_for(asyncio.shield(reader), timeout=1)
                except asyncio.TimeoutError as caught_error:
                    record_caught_exception(
                        "terminal",
                        "terminal.container_terminal.caught_failure_015",
                        "A handled terminal operation raised an exception.",
                        caught_error,
                        stage="container_terminal",
                    )
                    pass
            if exit_code == 0:
                await self.finish(
                    session_id,
                    outcome="completed",
                    exit_code=exit_code,
                )
            else:
                detail = (
                    f"terminal container stopped by signal {-exit_code}"
                    if exit_code < 0
                    else f"terminal container exited with status {exit_code}"
                )
                await self.finish(
                    session_id,
                    outcome="failed",
                    exit_code=exit_code,
                    error_code=(
                        "terminal_signal" if exit_code < 0 else "terminal_exit_nonzero"
                    ),
                    detail=detail,
                )
        except asyncio.CancelledError as caught_error:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_016",
                "A handled terminal operation raised an exception.",
                caught_error,
                stage="container_terminal",
            )
            raise
        except Exception as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_017",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            await self.finish(
                session_id,
                outcome="failed",
                error_code="terminal_wait",
                detail=f"terminal process wait failed ({type(exc).__name__})",
            )

    async def _watchdog(self, session_id: str) -> None:
        try:
            while True:
                await asyncio.sleep(self.watchdog_interval_seconds)
                if (
                    self.idle_timeout_seconds > 0
                    and await self.idle_seconds(session_id) >= self.idle_timeout_seconds
                ):
                    await self.finish(
                        session_id,
                        outcome="idle_timeout",
                        error_code="idle_timeout",
                        detail=(
                            "terminal closed after its configured inactivity limit "
                            "without input or output"
                        ),
                    )
                    return
        except asyncio.CancelledError as caught_error:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_019",
                "A handled terminal operation raised an exception.",
                caught_error,
                stage="container_terminal",
            )
            raise

    async def _expire_ticket(self, session_id: str) -> None:
        try:
            await asyncio.sleep(TICKET_TTL_SECONDS)
            await self.finish(
                session_id,
                outcome="expired",
                detail="terminal WebSocket ticket expired before use",
                error_code="ticket_expired",
            )
        except asyncio.CancelledError as caught_error:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_020",
                "A handled terminal operation raised an exception.",
                caught_error,
                stage="container_terminal",
            )
            return

    async def _expire_reconnect_grace(self, session_id: str) -> None:
        try:
            await asyncio.sleep(self.reconnect_grace_seconds)
            await self.finish(
                session_id,
                outcome="reconnect_timeout",
                detail="terminal reconnect grace expired",
                error_code="reconnect_timeout",
            )
        except asyncio.CancelledError as caught_error:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_021",
                "A handled terminal operation raised an exception.",
                caught_error,
                stage="container_terminal",
            )
            return

    def has_session(self, session_id: str) -> bool:
        """Whether a view may still reach this terminal, now or on a retry."""

        return session_id in self._sessions

    def _require_session_locked(self, session_id: str) -> _TerminalReservation:
        session = self._sessions.get(session_id)
        if session is None:
            raise ContainerTerminalError(
                "terminal_not_found",
                "terminal session was not found",
                status_code=404,
            )
        return session

    def _require_attachment_locked(
        self, attachment: ContainerTerminalAttachment
    ) -> _TerminalReservation:
        session = self._require_session_locked(attachment.session_id)
        if attachment.detached or session.attachment is not attachment:
            raise ContainerTerminalError(
                "terminal_detached", "terminal attachment is closed"
            )
        return session

    @staticmethod
    def _validate_ticket_locked(session: _TerminalReservation, ticket: str) -> None:
        if session.ticket_expires_at is None:
            raise ContainerTerminalError(
                "ticket_used", "terminal WebSocket ticket has already been used"
            )
        if session.ticket_expires_at <= utc_now():
            raise ContainerTerminalError(
                "ticket_expired", "terminal WebSocket ticket has expired"
            )
        if not hmac.compare_digest(session.websocket_ticket, ticket) and not (
            session.recovery_ticket is not None
            and hmac.compare_digest(session.recovery_ticket, ticket)
        ):
            raise ContainerTerminalError(
                "ticket_invalid",
                "terminal WebSocket ticket is invalid",
                status_code=401,
            )

    @staticmethod
    def _spend_ticket_locked(session: _TerminalReservation, ticket: str) -> None:
        """Retire the view in use when a waiting view claims the terminal."""

        if session.recovery_ticket is not None and hmac.compare_digest(
            session.recovery_ticket, ticket
        ):
            session.superseded_tickets.append(session.websocket_ticket)
            session.recovery_ticket = None

    @staticmethod
    def _rotate_ticket_locked(session: _TerminalReservation) -> None:
        session.websocket_ticket = secrets.token_urlsafe(32)
        session.ticket_expires_at = None

    @staticmethod
    def _cancel_session_task_locked(
        session: _TerminalReservation,
        attribute: Literal["expiry_task", "grace_task"],
    ) -> None:
        task = getattr(session, attribute)
        setattr(session, attribute, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def _create_preview(
        self, request: ContainerTerminalPreflightRequest
    ) -> tuple[ContainerTerminalPreflightResponse, _PreparedTerminal]:
        prepared = await self._prepare(request)
        binding = {
            "request_fingerprint": _digest_json(request.model_dump(mode="json")),
            "operator_id": (await call_async(self.operator_id)),
            "runtime": prepared.runtime.model_dump(mode="json"),
            "network": prepared.network.model_dump(mode="json"),
            "security": prepared.security.model_dump(mode="json"),
            "limits": _terminal_limits().model_dump(mode="json"),
            "workspace": "/workspace",
            # Bind the reviewed session to the resolved host workspace without
            # disclosing that host path to the remote browser.
            "workspace_identity": hashlib.sha256(
                os.fsencode(prepared.resolution.workspace)
            ).hexdigest(),
            "policy_rule": prepared.policy_rule,
            "fresh_container": True,
            "idle_timeout_seconds": int(self.idle_timeout_seconds),
        }
        fingerprint = _digest_json(binding)
        expires = utc_now() + timedelta(seconds=PREVIEW_TTL_SECONDS)
        return (
            ContainerTerminalPreflightResponse(
                allowed=True,
                detail=prepared.policy_detail,
                runtime=prepared.runtime,
                network=prepared.network,
                security=prepared.security,
                policy_rule=prepared.policy_rule,
                preview_fingerprint=fingerprint,
                preview_token=self._sign_preview(binding, fingerprint, expires),
                expires_at=expires,
                idle_timeout_seconds=int(self.idle_timeout_seconds),
            ),
            prepared,
        )

    async def _prepare(
        self, request: ContainerTerminalPreflightRequest
    ) -> _PreparedTerminal:
        (await self.store.get(Engagement, request.engagement_id))
        if self.tool_platform is None:
            raise ContainerTerminalError(
                "runner_unavailable",
                "human terminal container execution is not configured",
                status_code=503,
            )
        try:
            (
                await self.tool_platform.resolve_human_terminal_profile(
                    request.engagement_id
                )
            )
        except RuntimePlatformError as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_023",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            raise ContainerTerminalError(
                "runner_unavailable", str(exc), status_code=503
            ) from exc
        try:
            resolution = await self.tool_platform.resolve_human_terminal_runtime(
                request.engagement_id
            )
        except RuntimePlatformError as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_024",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            raise ContainerTerminalError(
                "image_unavailable", str(exc), status_code=503
            ) from exc
        if (
            self.command_history is not None
            and resolution.image.security_tools
            and resolution.image.security_tool_manifest_sha256 is not None
        ):
            self.command_history.register_tool_inventory(
                runtime_image_digest=resolution.image.digest,
                manifest_sha256=resolution.image.security_tool_manifest_sha256,
                default_tools=resolution.image.security_tools,
            )
        runtime = _runtime_snapshot(resolution)
        selected_vpn = await self._selected_vpn(request.engagement_id)
        vpn_config: str | None = None
        if selected_vpn is None:
            network = ContainerTerminalNetworkSnapshot(
                published_ports=request.published_ports
            )
        else:
            vpn_profile, vpn_config = selected_vpn
            network = ContainerTerminalNetworkSnapshot(
                mode="vpn",
                runtime_network="private_namespace",
                vpn_profile_id=vpn_profile.id,
                vpn_profile_revision=vpn_profile.revision,
                vpn_profile_name=vpn_profile.name,
                published_ports=request.published_ports,
            )
        security = ContainerTerminalSecuritySnapshot()
        sandbox_request = SandboxRequest(
            image=resolution.image.resolved_reference,
            command=[runtime.interpreter, *runtime.arguments],
            workspace=resolution.workspace,
            workspace_access=SandboxWorkspaceAccess.WRITE,
            environment={
                "HISTFILE": "/dev/null",
                "LANG": "C.UTF-8",
                "PS0": TERMINAL_PS0,
                "PROMPT_COMMAND": TERMINAL_PROMPT_COMMAND,
                "TERM": "xterm-256color",
            },
            network=(
                SandboxNetwork.VPN
                if selected_vpn is not None
                else SandboxNetwork.UNRESTRICTED
            ),
            published_ports=[
                SandboxPublishedPort.model_validate(item.model_dump(mode="json"))
                for item in request.published_ports
            ],
            execution_kind=SandboxExecutionKind.HUMAN_TERMINAL,
            container_user=SandboxContainerUser.ROOT,
            root_filesystem=SandboxRootFilesystem.WRITABLE,
            limits=SandboxLimits(
                cpu_count=1,
                memory_mb=512,
                pids=128,
                timeout_seconds=TERMINAL_MAX_DURATION_SECONDS,
                output_bytes=2_000_000,
            ),
        )
        return _PreparedTerminal(
            resolution=resolution,
            runtime=runtime,
            network=network,
            security=security,
            sandbox_request=sandbox_request,
            policy_rule=(
                "human_terminal_vpn"
                if selected_vpn is not None
                else "human_terminal_unrestricted"
            ),
            policy_detail=(
                f"{resolution.image.detail}; "
                + (
                    f"all terminal egress is fail-closed through VPN profile {vpn_profile.name!r}"
                    if selected_vpn is not None
                    else "human terminal has unrestricted outbound bridge networking"
                )
                + (
                    "; inbound ports "
                    + ", ".join(
                        f"{item.port}/{item.protocol}"
                        for item in request.published_ports
                    )
                    + " are published on host loopback"
                    if request.published_ports
                    else "; no inbound ports are published"
                )
            ),
            vpn_config=vpn_config,
        )

    async def _recover_interrupted_events(self) -> None:
        # Runs at startup, so it reads only the sessions that never recorded a
        # terminal event, not the project's whole event history. An unreadable
        # project is skipped, not fatal.
        unsettled = await self.store.open_container_terminal_events()
        if not unsettled:
            return
        readable = {
            engagement.id
            async for engagement in self.store.iter_readable_entities(Engagement)
        }
        for event in unsettled:
            if event.engagement_id not in readable:
                continue
            (
                await self.store.append_operation_event(
                    event.operation_id,
                    "container_terminal",
                    event.engagement_id,
                    "container_terminal.terminal",
                    {
                        "status": "interrupted",
                        "exit_code": None,
                        "error_code": "interrupted",
                        "detail": "Core restarted before the terminal session ended",
                    },
                    actor_id=event.actor_id,
                    idempotency_key=(
                        f"container-terminal:{event.operation_id}:terminal"
                    ),
                )
            )

    async def _event(
        self,
        session: _TerminalReservation,
        event_type: str,
        payload: dict[str, object],
        *,
        key: str,
    ) -> None:
        (
            await self.store.append_operation_event(
                session.id,
                "container_terminal",
                session.request.engagement_id,
                event_type,
                payload,
                actor_id=session.operator_id,
                idempotency_key=f"container-terminal:{session.id}:{key}",
            )
        )

    def _sign_preview(
        self, binding: dict[str, object], fingerprint: str, expires: datetime
    ) -> str:
        payload = json.dumps(
            {
                "binding": binding,
                "fingerprint": fingerprint,
                "expires": int(expires.timestamp()),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        signature = hmac.new(self._preview_secret, payload, hashlib.sha256).digest()
        return f"{_b64(payload)}.{_b64(signature)}"

    def _verify_preview(self, token: str, fingerprint: str) -> dict[str, object]:
        try:
            encoded_payload, encoded_signature = token.split(".", 1)
            payload = _unb64(encoded_payload)
            signature = _unb64(encoded_signature)
            expected = hmac.new(self._preview_secret, payload, hashlib.sha256).digest()
            decoded = json.loads(payload)
        except Exception as exc:
            record_caught_exception(
                "terminal",
                "terminal.container_terminal.caught_failure_025",
                "A handled terminal operation raised an exception.",
                exc,
                stage="container_terminal",
            )
            raise ContainerTerminalError(
                "preview_stale", "terminal preview token is invalid"
            ) from exc
        if not hmac.compare_digest(signature, expected):
            raise ContainerTerminalError(
                "preview_stale", "terminal preview token is invalid"
            )
        if decoded.get("fingerprint") != fingerprint:
            raise ContainerTerminalError(
                "preview_stale", "terminal preview token does not match the request"
            )
        if int(decoded.get("expires", 0)) <= int(utc_now().timestamp()):
            raise ContainerTerminalError(
                "preview_stale", "terminal preview has expired"
            )
        binding = decoded.get("binding")
        if not isinstance(binding, dict) or _digest_json(binding) != fingerprint:
            raise ContainerTerminalError(
                "preview_stale", "terminal preview binding is invalid"
            )
        return binding

    def _start_response(
        self,
        session: _TerminalReservation,
    ) -> ContainerTerminalStartResponse:
        return ContainerTerminalStartResponse(
            session_id=session.id,
            created_at=session.created_at,
            websocket_ticket=session.start_websocket_ticket,
            ticket_expires_at=session.start_ticket_expires_at,
            websocket_path=_websocket_path(session.request.engagement_id, session.id),
            reconnect_grace_seconds=max(1, int(self.reconnect_grace_seconds)),
            replay_max_bytes=self.replay_max_bytes,
            last_sequence=session.next_sequence - 1,
        )


async def _feed_terminal_parser(
    parser: Osc633CommandParser,
    data: bytes,
) -> TerminalCommandParseResult:
    """Finish an in-flight durable spool write before honoring cancellation."""

    # diagnostic-expected: this filesystem worker is shielded, awaited, and
    # cancellation is classified below before the durable write completes.
    worker = asyncio.create_task(parser.feed_async(data))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError as caught_error:
        # ``to_thread`` cannot stop the underlying filesystem operation. Wait
        # for it so the parser is never mutated after its session lock is freed.
        record_caught_exception(
            "terminal",
            "terminal.container_terminal.caught_failure_026",
            "A handled terminal operation raised an exception.",
            caught_error,
            stage="container_terminal",
        )
        return await worker


def _finish_terminal_parser(
    parser: Osc633CommandParser,
    exit_code: int | None,
    outcome: str,
    detail: str | None,
) -> tuple[TerminalCommandParseResult, CapturedTerminalCommand | None]:
    tail = parser.flush()
    capture = parser.finish_active(
        exit_code=exit_code,
        status="interrupted",
        detail=(detail or f"terminal session ended with status {outcome}")[:1_000],
    )
    return tail, capture


def _runtime_snapshot(
    resolution: HumanTerminalRuntimeResolution,
) -> ContainerTerminalRuntimeSnapshot:
    profile = resolution.profile
    return ContainerTerminalRuntimeSnapshot(
        source_image=resolution.image.source_reference,
        base_image=resolution.image.base_resolved_reference,
        base_image_digest=resolution.image.base_digest,
        image=resolution.image.resolved_reference,
        image_digest=resolution.image.digest,
        installed_packages=list(resolution.image.installed_packages),
        interpreter="/bin/bash",
        arguments=list(TERMINAL_COMMAND),
        runner_profile_id=profile.id,
        runner_profile_revision=profile.revision,
        runner_runtime=profile.runtime,
        runner_isolation=profile.isolation,
        runner_executable=profile.executable,
        runner_platform=profile.platform,
        runner_context=profile.context,
    )


def _terminal_limits() -> ExecutionLimitsSnapshot:
    return ExecutionLimitsSnapshot(timeout_seconds=TERMINAL_MAX_DURATION_SECONDS)


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


__all__ = [
    "ContainerTerminalAttachment",
    "ContainerTerminalCapabilities",
    "ContainerTerminalError",
    "ContainerTerminalExit",
    "ContainerTerminalNetworkSnapshot",
    "ContainerTerminalOutput",
    "ContainerTerminalPreflightRequest",
    "ContainerTerminalPreflightResponse",
    "ContainerTerminalPublicIpStatus",
    "ContainerTerminalRecoveryResponse",
    "ContainerTerminalRuntimeSnapshot",
    "ContainerTerminalSecuritySnapshot",
    "ContainerTerminalService",
    "ContainerTerminalStartRequest",
    "ContainerTerminalStartResponse",
    "MAX_TERMINAL_INPUT_BYTES",
    "TERMINAL_IDLE_TIMEOUT_SECONDS",
    "TERMINAL_MAX_DURATION_SECONDS",
    "TERMINAL_OUTPUT_CHUNK_BYTES",
    "TERMINAL_RECONNECT_GRACE_SECONDS",
    "TERMINAL_REPLAY_MAX_BYTES",
]
