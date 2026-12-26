"""Typed tool plugins and the mandatory policy/approval execution broker."""

from __future__ import annotations

from .async_utils import MaybeAsync

from .async_utils import resolve_workspace

from .credential_placeholders import scrub, substitute, substituted
from .diagnostics import record_caught_exception

import asyncio
import base64
import hashlib
import ipaddress
import json
import math
import os
import re
import shutil
import socket
from abc import ABC, abstractmethod
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from pathlib import Path
from threading import Lock
from typing import Any, Literal, Protocol, TypeVar, cast
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid4, uuid5

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .artifacts import ArtifactStore
from .domain import (
    Approval,
    ApprovalStatus,
    Artifact,
    Evidence,
    RiskClass,
    ToolCallOrigin,
    ScopePolicy,
    ToolCall as PersistedToolCall,
    ToolCallStatus,
    utc_now,
)
from .policy import PolicyDecision, PolicyEffect, PolicyEngine, PolicyRequest
from .redaction import redacted_display
from .sandbox import SandboxRunner
from .storage import ConflictError, NebulaStore, NotFoundError, RevisionConflict
from .tool_results import (
    MAX_CAPTURE_BYTES,
    MAX_EXCERPT_BYTES,
    MAX_GENERATED_BYTES,
    MAX_GENERATED_FILES,
    MAX_MODEL_ARTIFACT_REFS,
    ParserState,
    ToolArtifactRef,
    ToolOutputPreview,
    ToolParserReceipt,
    ToolResultStatus,
    ToolTimingReceipt,
    ToolResultReceipt,
    ToolOutputService,
    NetworkPortObservation,
    ToolObservation,
    WebResultObservation,
    WorkspaceOutputService,
    artifact_ref,
    artifact_views,
    command_output_preview,
    bytes_are_searchable,
    model_result_bytes,
    small_output_preview,
    structured_output_preview,
    tool_output_read_description,
    tool_output_read_schema,
    tool_output_search_description,
    tool_output_search_schema,
)


WEB_SEARCH_TOOL_NAME = "web.search"


def _without_secrets(error: Exception, secrets: dict[str, str]) -> Exception:
    """``error``, or a copy without any substituted value in its message."""

    if not secrets or isinstance(error, GuidedToolError):
        return error
    text = str(error)
    clean = scrub(text, secrets)
    if clean == text:
        return error
    replacement = ToolBrokerError(clean)
    refused = getattr(error, "_nebula_before_execution", None)
    if refused:
        setattr(replacement, "_nebula_before_execution", True)
    return replacement


class ToolBrokerError(RuntimeError):
    pass


class AmbiguousToolState(ToolBrokerError):
    """A recovered side effect cannot be repeated without an explicit retry."""


class UnknownTool(ToolBrokerError):
    pass


class InvalidToolArguments(ToolBrokerError):
    pass


class GuidedToolError(ToolBrokerError):
    """A Core-owned refusal with fixed, model-safe recovery instructions.

    The public text is authored by Core, never copied from tool arguments or
    upstream MCP output. Only a caller that knows execution has not begun may
    set ``before_execution``.
    """

    def __init__(
        self,
        detail: str,
        *,
        code: str,
        category: str,
        problem: str,
        next_action: str,
        field: str | None = None,
        before_execution: bool = False,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.category = category
        self.problem = problem
        self.next_action = next_action
        self.field = field
        if before_execution:
            refused_before_execution(self)


class CapabilityInputError(InvalidToolArguments):
    """A Butler catalog or argument refusal before the selected action runs.

    ``reason`` selects fixed model-facing advice; the original detail remains in
    the protected diagnostic rather than being copied into a tool result.
    """

    def __init__(self, detail: str, *, reason: str) -> None:
        super().__init__(detail)
        self.reason = reason
        refused_before_execution(self)


class PolicyDenied(ToolBrokerError):
    def __init__(self, decision: PolicyDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


class ProjectHookPolicyDenied(PolicyDenied):
    """A project hook denied a command before it ran; its output is untrusted."""

    def __init__(
        self,
        decision: PolicyDecision,
        *,
        hook_id: str,
        stdout: str,
        stderr: str,
        route_to: Sequence[str] = (),
    ) -> None:
        super().__init__(decision)
        self.hook_id = hook_id
        self.hook_stdout = stdout
        self.hook_stderr = stderr
        # The tools the hook's manifest routes a denied command to.
        self.route_to = tuple(route_to)


class ToolNotPermitted(PolicyDenied):
    """A call this caller or conversation may not make, refused before it ran.

    Not an argument error: the same call stays refused until the operator
    changes the setting, so the model must not repeat it.
    """

    def __init__(self, detail: str, *, rule: str) -> None:
        super().__init__(
            PolicyDecision(effect=PolicyEffect.DENY, reason=detail, rule=rule)
        )
        self._nebula_before_execution = True


class ToolLimitReached(ToolBrokerError):
    """A well-formed call refused before it ran, at an operator or Core limit.

    ``resource``, ``maximum`` and ``current`` are Core's own numbers; the
    failure contract hands them to the model, never this message.
    """

    def __init__(
        self, detail: str, *, resource: str, maximum: int, current: int
    ) -> None:
        super().__init__(detail)
        self.resource = resource
        self.maximum = maximum
        self.current = current
        self._nebula_before_execution = True

    @property
    def limit(self) -> dict[str, Any]:
        return {
            "resource": self.resource,
            "maximum": self.maximum,
            "current": self.current,
        }


class CapacityReached(ToolLimitReached):
    """Running work holds every slot; the same call succeeds once one frees."""


class BudgetExhausted(ToolLimitReached):
    """An allowance the call needs is used up; waiting does not restore it."""


_Refusal = TypeVar("_Refusal", bound=BaseException)


def refused_before_execution(error: _Refusal) -> _Refusal:
    """Mark ``error`` as a refusal that happened before the call ran."""

    setattr(error, "_nebula_before_execution", True)
    return error


class ApprovalRequired(ToolBrokerError):
    """A durable checkpoint: resume the same invocation with this approval."""

    def __init__(self, approval: Approval) -> None:
        super().__init__(approval.policy_rationale)
        self.approval = approval


class IdempotencyBehavior(str, Enum):
    SAFE = "safe"
    KEY_REQUIRED = "key_required"
    NON_IDEMPOTENT = "non_idempotent"


class ParallelismPolicy(str, Enum):
    SERIAL = "serial"
    SAFE_READ = "safe_read"
    DISTINCT_TARGET = "distinct_target"


# Core's own bounded reads of recorded output, project files, the
# The workspace a Butler session in Butler's own project reads: its focus
# project's. Set only around workspace.find/search/read by the focus broker;
# the call's ledger, receipt and evidence stay in Butler's project.
FOCUS_WORKSPACE_READS = frozenset(
    {"workspace.find", "workspace.search", "workspace.read"}
)
_focus_workspace: ContextVar[Path | None] = ContextVar(
    "butler_focus_workspace", default=None
)


@contextmanager
def focus_workspace_reads(workspace: Path) -> Iterator[None]:
    token = _focus_workspace.set(workspace)
    try:
        yield
    finally:
        _focus_workspace.reset(token)


def retrieval_workspace(invocation: "ToolInvocation") -> Path:
    """The workspace a workspace.* read serves: the focus project's, if set."""

    focus = _focus_workspace.get()
    return focus if focus is not None else invocation.workspace


# conversation's archived messages and the project's indexed knowledge. They change nothing, so an attempt
# interrupted by a Core restart can run again.
RETRIEVAL_TOOL_NAMES = frozenset(
    {
        "tool_output.search",
        "tool_output.read",
        "research_result_catalog",
        "research_result_search",
        "research_result_read",
        "research_result_describe",
        "research_result_query",
        "workspace.search",
        "workspace.find",
        "workspace.read",
        "conversation.search",
        "knowledge.search",
    }
)


# Chat preparation rebuilds ToolSpecs from the same MCP snapshots on every
# turn. Checking each schema against the draft meta-schema is CPU intensive.
# Cache only successful checks by full schema content so edits (including nested
# edits) must pass validation again. Hold the lock through a miss so concurrent
# turns do not repeat the same expensive check before either can populate it.
_VALID_SCHEMA_CACHE_LIMIT = 1_024
_MAX_SCHEMA_CACHE_KEY_BYTES = 32 * 1_024
_valid_schema_cache: OrderedDict[str, None] = OrderedDict()
_valid_schema_cache_lock = Lock()


def _schema_cache_key(value: Any) -> str | None:
    """Canonical key only for JSON values; retain original behavior otherwise."""

    def plain_json(item: Any) -> bool:
        if item is None or type(item) in (str, int, bool):
            return True
        if type(item) is float:
            return math.isfinite(item)
        if type(item) is list:
            return all(plain_json(child) for child in item)
        if type(item) is dict:
            return all(
                type(key) is str and plain_json(child) for key, child in item.items()
            )
        return False

    try:
        if plain_json(value):
            key = json.dumps(value, sort_keys=True, separators=(",", ":"))
            # json.dumps emits ASCII by default, so this is also a byte bound.
            return key if len(key) <= _MAX_SCHEMA_CACHE_KEY_BYTES else None
    except (RecursionError, TypeError, ValueError):
        # diagnostic-expected: uncacheable values still take the validator path.
        pass
    return None


class ToolSpec(BaseModel):
    """Security and data contract for a fixed or MCP capability."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,127}$")
    version: str = Field(default="1", min_length=1)
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    risk_class: RiskClass
    network_access: bool = False
    opaque_network_access: bool = False
    filesystem_access: str = Field(
        default="none", pattern=r"^(none|read|workspace_write)$"
    )
    credential_classes: list[str] = Field(default_factory=list)
    timeout_seconds: int = Field(default=300, ge=1, le=86_400)
    parser: str | None = None
    idempotency: IdempotencyBehavior = IdempotencyBehavior.SAFE
    parallelism: ParallelismPolicy = ParallelismPolicy.SERIAL
    target_argument: str | None = None
    port_argument: str | None = None
    path_arguments: list[str] = Field(default_factory=list)
    action: str | None = None
    cloud_transfer: bool = False
    requires_approval: bool = False
    policy_deny_reason: str | None = None
    source_id: str | None = Field(default=None, max_length=400)
    # Readable identity for surfaces an operator reads: the ledger entry in a
    # conversation, and the approval card. ``name`` stays the runtime identity
    # (for MCP it carries a profile digest, which reads as noise).
    display_name: str | None = Field(default=None, max_length=200)
    parser_contract: dict[str, Any] | None = None
    budget_class: Literal["execution", "artifact_query"] = "execution"
    capture_paths: list[str] = Field(default_factory=list, max_length=32)
    # Whether a call holds a process and host tool slot while it runs. Only
    # Core's own control-plane built-ins, which read or write Core records in
    # process, set this false, so long commands holding every slot cannot
    # starve them. Never serialized: a spec read back from data always takes
    # a slot.
    uses_execution_capacity: bool = Field(default=True, exclude=True)

    @field_validator("input_schema", "output_schema")
    @classmethod
    def valid_object_schema(cls, value: dict[str, Any]) -> dict[str, Any]:
        key = _schema_cache_key(value)
        try:
            if key is None:
                Draft202012Validator.check_schema(value)
            else:
                with _valid_schema_cache_lock:
                    if key not in _valid_schema_cache:
                        Draft202012Validator.check_schema(value)
                        _valid_schema_cache[key] = None
                        if len(_valid_schema_cache) > _VALID_SCHEMA_CACHE_LIMIT:
                            _valid_schema_cache.popitem(last=False)
                    else:
                        _valid_schema_cache.move_to_end(key)
        except SchemaError as exc:
            record_caught_exception(
                "runtime",
                "runtime.tools.caught_failure_001",
                "A handled runtime operation raised an exception.",
                exc,
                stage="tools",
            )
            raise ValueError(f"invalid JSON Schema: {exc.message}") from exc
        if value.get("type") != "object":
            raise ValueError("tool schemas must describe an object")
        return value

    @model_validator(mode="after")
    def security_contract_is_consistent(self) -> "ToolSpec":
        if self.opaque_network_access and not self.network_access:
            raise ValueError("opaque network effects require network_access")
        if self.network_access and not (
            self.target_argument or self.opaque_network_access
        ):
            raise ValueError("network tools require a trusted target_argument mapping")
        properties = self.input_schema.get("properties", {})
        for value in self.capture_paths:
            path = Path(value)
            if not value or path.is_absolute() or ".." in path.parts or "\x00" in value:
                raise ValueError("capture paths must be fixed workspace-relative paths")
        if len(self.capture_paths) != len(set(self.capture_paths)):
            raise ValueError("capture paths must be unique")
        mapped = [
            value
            for value in [
                self.target_argument,
                self.port_argument,
                *self.path_arguments,
            ]
            if value
        ]
        unknown = [value for value in mapped if value not in properties]
        if unknown:
            raise ValueError(
                f"security argument mappings are absent from schema: {unknown}"
            )
        if self.target_argument and self.target_argument not in self.input_schema.get(
            "required", []
        ):
            raise ValueError("target_argument must be required by the input schema")
        if self.parallelism != ParallelismPolicy.SERIAL and (
            self.idempotency != IdempotencyBehavior.SAFE
            or self.filesystem_access == "workspace_write"
            or self.requires_approval
        ):
            raise ValueError(
                "parallel tools must be idempotent, approval-free, and non-mutating"
            )
        if (
            self.parallelism == ParallelismPolicy.DISTINCT_TARGET
            and not self.target_argument
        ):
            raise ValueError("distinct-target parallelism requires target_argument")
        if not self.uses_execution_capacity and (
            self.network_access
            or self.opaque_network_access
            or self.cloud_transfer
            or self.filesystem_access != "none"
            or self.credential_classes
            or self.path_arguments
            or self.capture_paths
            or self.source_id
            or self.requires_approval
        ):
            raise ValueError(
                "only in-process control-plane tools may skip execution capacity"
            )
        return self


class ToolInvocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid4()))
    engagement_id: str
    run_id: str
    origin: ToolCallOrigin = ToolCallOrigin.MISSION
    chat_session_id: str | None = None
    chat_turn_id: str | None = None
    task_id: str | None = None
    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    workspace: Path
    target: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    resolved_ips: list[str] = Field(default_factory=list)
    credential_class: str | None = None
    idempotency_key: str | None = None
    requested_by: str = "agent"
    provider_call_id: str | None = Field(default=None, max_length=500)
    provider_step: int | None = Field(default=None, ge=0)
    # The provider call and replay context must survive a crash between the
    # broker's result commit and the owning turn's history commit.
    provider_history_intent: dict[str, Any] | None = None
    runtime_session_kind: Literal["chat", "mission", "harness", "api"] | None = None
    runtime_session_id: str | None = None

    @model_validator(mode="after")
    def runtime_session_fields_match(self) -> "ToolInvocation":
        if (self.runtime_session_kind is None) != (self.runtime_session_id is None):
            raise ValueError(
                "runtime_session_kind and runtime_session_id must be supplied together"
            )
        return self


class ToolExecutionResult(BaseModel):
    output: dict[str, Any]
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    output_truncated: bool = False
    parser_error: str | None = Field(default=None, max_length=1_000)
    execution: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    receipt: ToolResultReceipt | None = None
    result_artifact_id: str | None = None
    stdout_artifact_path: Path | None = Field(default=None, exclude=True)
    stderr_artifact_path: Path | None = Field(default=None, exclude=True)
    output_directory: Path | None = Field(default=None, exclude=True)
    mcp_content_blocks: list[dict[str, Any]] = Field(default_factory=list, exclude=True)
    # The caller converts this trusted in-process cause into the shared public
    # failure envelope. It must never be serialized into an artifact or result.
    failure_error: Any = Field(default=None, exclude=True)
    observed_stdout_bytes: int = Field(default=0, ge=0)
    observed_stderr_bytes: int = Field(default=0, ge=0)
    stdout_truncated: bool = False
    stderr_truncated: bool = False

    def model_result(self) -> dict[str, Any]:
        return (
            self.receipt.as_model_result() if self.receipt is not None else self.output
        )


def _legacy_action_receipt(
    call: PersistedToolCall, spec: ToolSpec
) -> ToolResultReceipt:
    """Keep pre-v2 action bytes durable without replaying them into model context."""

    legacy = call.result if isinstance(call.result, dict) else {}
    execution = legacy.get("execution")
    execution = execution if isinstance(execution, dict) else {}
    exit_code = legacy.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        nested = legacy.get("output")
        nested_exit = nested.get("exit_code") if isinstance(nested, dict) else None
        exit_code = (
            nested_exit
            if isinstance(nested_exit, int) and not isinstance(nested_exit, bool)
            else None
        )
    return ToolResultReceipt(
        tool_call_id=call.id,
        tool_name=spec.name,
        tool_version=spec.version,
        status=ToolResultStatus.COMPLETED,
        exit_code=exit_code,
        timing=ToolTimingReceipt(
            started_at=(
                str(execution["started_at"])
                if execution.get("started_at") is not None
                else None
            ),
            completed_at=(
                str(execution["completed_at"])
                if execution.get("completed_at") is not None
                else None
            ),
            duration_seconds=(
                float(execution["duration_seconds"])
                if isinstance(execution.get("duration_seconds"), (int, float))
                else None
            ),
        ),
        incomplete=True,
        warnings=[
            "Historical pre-v2 action output was retained unchanged and omitted from model context."
        ],
    )


class PreparedToolCall(BaseModel):
    call: PersistedToolCall
    decision: PolicyDecision
    invocation: ToolInvocation
    approval: Approval | None = None
    cached_result: ToolExecutionResult | None = None


class ToolPlugin(ABC):
    spec: ToolSpec

    @abstractmethod
    async def execute(
        self,
        invocation: ToolInvocation,
        runner: SandboxRunner,
    ) -> ToolExecutionResult:
        raise NotImplementedError


class AnalysisTool(ToolPlugin):
    """A trusted, non-executable parser/retriever registered by application code."""

    def __init__(
        self,
        spec: ToolSpec,
        handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        if spec.network_access or spec.risk_class not in {
            RiskClass.LOCAL_READ,
            RiskClass.WORKSPACE_WRITE,
        }:
            raise ValueError("analysis tools cannot declare network or active risk")
        self.spec = spec
        self._handler = handler

    async def execute(
        self,
        invocation: ToolInvocation,
        runner: SandboxRunner,
    ) -> ToolExecutionResult:
        del runner
        return ToolExecutionResult(output=await self._handler(invocation.arguments))


class InvocationAnalysisTool(AnalysisTool):
    """A trusted bounded retriever that also needs owner/workspace context."""

    def __init__(
        self,
        spec: ToolSpec,
        handler: Callable[[ToolInvocation], Awaitable[dict[str, Any]]],
    ) -> None:
        super().__init__(
            spec, lambda arguments: _unreachable_analysis_handler(arguments)
        )
        self._invocation_handler = handler

    async def execute(
        self,
        invocation: ToolInvocation,
        runner: SandboxRunner,
    ) -> ToolExecutionResult:
        del runner
        return ToolExecutionResult(output=await self._invocation_handler(invocation))


async def _unreachable_analysis_handler(arguments: dict[str, Any]) -> dict[str, Any]:
    del arguments
    raise AssertionError("invocation analysis handler was called without context")


class ToolLedger(Protocol):
    async def reserve(
        self,
        invocation: ToolInvocation,
        spec: ToolSpec,
    ) -> PersistedToolCall: ...

    async def transition(
        self,
        call: PersistedToolCall,
        status: ToolCallStatus,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        approval_id: str | None = None,
        result_artifact_id: str | None = None,
    ) -> PersistedToolCall: ...

    async def request_approval(
        self,
        call: PersistedToolCall,
        invocation: ToolInvocation,
        decision: PolicyDecision,
        spec: ToolSpec,
    ) -> Approval: ...

    async def get_approval(self, approval_id: str) -> Approval: ...

    async def expire_approval(self, approval: Approval) -> Approval: ...


class ToolEvidenceRecorder(Protocol):
    async def record(
        self,
        call: PersistedToolCall,
        invocation: ToolInvocation,
        spec: ToolSpec,
        result: ToolExecutionResult,
    ) -> ToolExecutionResult: ...


class StoreToolLedger:
    """Persist every state before the broker exposes or acts on it."""

    def __init__(self, store: NebulaStore, *, enforce_run_budget: bool = True) -> None:
        self.store = store
        self.enforce_run_budget = enforce_run_budget

    @staticmethod
    def _call_id(invocation: ToolInvocation) -> str:
        if invocation.idempotency_key:
            return str(
                uuid5(
                    NAMESPACE_URL,
                    f"nebula:{invocation.run_id}:{invocation.idempotency_key}",
                )
            )
        return invocation.id

    @staticmethod
    def _same_intent(existing: PersistedToolCall, proposed: PersistedToolCall) -> bool:
        if (
            existing.tool_name != proposed.tool_name
            or existing.arguments != proposed.arguments
            or existing.run_id != proposed.run_id
        ):
            return False
        # An approval continuation may supply only the stable step key. Fresh
        # provider calls supply the exact identity and replay context; they
        # must not inherit a different response's completed effect.
        for key in ("provider_call_id", "provider_step", "provider_history_intent"):
            value = proposed.metadata.get(key)
            if value is not None and existing.metadata.get(key) != value:
                return False
        return True

    async def reserve(
        self,
        invocation: ToolInvocation,
        spec: ToolSpec,
    ) -> PersistedToolCall:
        call_id = self._call_id(invocation)
        proposed = PersistedToolCall(
            id=call_id,
            engagement_id=invocation.engagement_id,
            run_id=invocation.run_id,
            origin=invocation.origin,
            chat_session_id=invocation.chat_session_id,
            chat_turn_id=invocation.chat_turn_id,
            task_id=invocation.task_id,
            tool_name=invocation.tool_name,
            risk_class=spec.risk_class,
            arguments=invocation.arguments,
            idempotency_key=invocation.idempotency_key,
            metadata={
                "budget_class": spec.budget_class,
                **(
                    {"provider_call_id": invocation.provider_call_id}
                    if invocation.provider_call_id
                    else {}
                ),
                **(
                    {"provider_step": invocation.provider_step}
                    if invocation.provider_step is not None
                    else {}
                ),
                **(
                    {"provider_history_intent": invocation.provider_history_intent}
                    if invocation.provider_history_intent is not None
                    else {}
                ),
            },
        )
        try:
            if self.enforce_run_budget:
                call = await self.store.reserve_tool_call(proposed)
                if not self._same_intent(call, proposed):
                    raise ToolBrokerError(
                        "idempotency key was reused for a different request"
                    )
            else:
                call = await self.store.create(proposed)
            await self.store.append_event(
                invocation.run_id,
                "tool.proposed",
                {"tool_call": call.model_dump(mode="json")},
                actor_id=invocation.requested_by,
                idempotency_key=f"tool:{call.id}:proposed",
            )
            return call
        except ConflictError as caught_error:
            record_caught_exception(
                "runtime",
                "runtime.tools.caught_failure_005",
                "A handled runtime operation raised an exception.",
                caught_error,
                stage="tools",
            )
            existing = await self.store.get(PersistedToolCall, call_id)
            if not self._same_intent(existing, proposed):
                raise ToolBrokerError(
                    "idempotency key was reused for a different request"
                )
            return existing

    async def transition(
        self,
        call: PersistedToolCall,
        status: ToolCallStatus,
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        approval_id: str | None = None,
        result_artifact_id: str | None = None,
    ) -> PersistedToolCall:
        changes: dict[str, Any] = {"status": status}
        if result is not None:
            changes["result"] = result
        if isinstance(result, dict):
            # The size the model receives, so output cost can be measured per tool.
            changes["metadata"] = {
                **call.metadata,
                "result_bytes": model_result_bytes(result),
            }
        if error is not None:
            changes["error"] = error
        if approval_id is not None:
            changes["approval_id"] = approval_id
        if result_artifact_id is not None:
            changes["result_artifact_id"] = result_artifact_id
        if status == ToolCallStatus.RUNNING:
            changes["started_at"] = utc_now()
        if status in {
            ToolCallStatus.COMPLETE,
            ToolCallStatus.FAILED,
            ToolCallStatus.DENIED,
            ToolCallStatus.CANCELLED,
        }:
            changes["completed_at"] = utc_now()
        try:
            updated, _ = await self.store.update_with_event(
                PersistedToolCall,
                call.id,
                changes,
                expected_revision=call.revision,
                run_id=call.run_id,
                event_type=f"tool.{status.value}",
                event_payload={"tool_call_id": call.id, "status": status.value},
                # Starting is the claim to run the tool: of two brokers holding the
                # same revision, one gets it and the other a revision conflict. A
                # shared key would answer both with the first one's event.
                idempotency_key=(
                    None
                    if status == ToolCallStatus.RUNNING
                    else f"tool:{call.id}:{call.revision + 1}:{status.value}"
                ),
            )
        except RevisionConflict as exc:
            # diagnostic-expected: another broker started or settled the call.
            if status != ToolCallStatus.RUNNING:
                raise
            raise AmbiguousToolState(
                f"tool call {call.id} was started elsewhere; it was not run again"
            ) from exc
        return updated

    async def request_approval(
        self,
        call: PersistedToolCall,
        invocation: ToolInvocation,
        decision: PolicyDecision,
        spec: ToolSpec,
    ) -> Approval:
        approval_id = str(uuid5(NAMESPACE_URL, f"nebula:approval:{call.id}"))
        try:
            approval = await self.store.get(Approval, approval_id)
        except NotFoundError as caught_error:
            record_caught_exception(
                "runtime",
                "runtime.tools.caught_failure_006",
                "A handled runtime operation raised an exception.",
                caught_error,
                stage="tools",
            )
            exact_request: dict[str, Any] = {
                "tool_name": invocation.tool_name,
                "arguments": invocation.arguments,
                **({"display_name": spec.display_name} if spec.display_name else {}),
            }
            approval = Approval(
                id=approval_id,
                engagement_id=invocation.engagement_id,
                run_id=invocation.run_id,
                origin=invocation.origin,
                chat_session_id=invocation.chat_session_id,
                chat_turn_id=invocation.chat_turn_id,
                task_id=invocation.task_id,
                tool_call_id=call.id,
                risk_class=spec.risk_class,
                exact_request=exact_request,
                target=invocation.target,
                credential_class=invocation.credential_class,
                expected_effects=[spec.description],
                policy_rationale=decision.reason,
                requested_by=invocation.requested_by,
            )
            approval = await self.store.create(approval)
            await self.store.append_event(
                call.run_id,
                "approval.requested",
                {"approval": approval.model_dump(mode="json")},
                actor_id=invocation.requested_by,
                idempotency_key=f"approval:{approval.id}:requested",
            )
        if call.status != ToolCallStatus.WAITING_APPROVAL:
            await self.transition(
                call,
                ToolCallStatus.WAITING_APPROVAL,
                approval_id=approval.id,
            )
        return approval

    async def get_approval(self, approval_id: str) -> Approval:
        return await self.store.get(Approval, approval_id)

    async def expire_approval(self, approval: Approval) -> Approval:
        updated, _ = await self.store.update_with_event(
            Approval,
            approval.id,
            {
                "status": ApprovalStatus.EXPIRED,
                "decided_by": "system",
                "decided_at": utc_now(),
                "decision_note": "approval expired before execution",
            },
            expected_revision=approval.revision,
            run_id=approval.run_id,
            event_type="approval.expired",
            event_payload={
                "approval_id": approval.id,
                "status": ApprovalStatus.EXPIRED.value,
            },
            actor_id="system",
            idempotency_key=f"approval:{approval.id}:expired",
        )
        return updated


def _path_has_symlink_component(root: Path, candidate: Path) -> bool:
    """Reject generated evidence reached through any symlink component."""

    try:
        relative = candidate.relative_to(root)
    except ValueError:  # diagnostic-expected: a path outside the root is rejected
        return True
    current = root
    for component in relative.parts:
        current = current / component
        if current.is_symlink():
            return True
    return False


def _regular_files_beneath(root: Path) -> Iterator[Path]:
    """Walk regular files deterministically without materializing a full tree."""

    if root.is_file() and not root.is_symlink():
        yield root
        return
    for directory, child_directories, filenames in os.walk(
        root, topdown=True, followlinks=False
    ):
        parent = Path(directory)
        child_directories[:] = sorted(
            name for name in child_directories if not (parent / name).is_symlink()
        )
        for filename in sorted(filenames):
            candidate = parent / filename
            if candidate.is_symlink():
                continue
            try:
                if candidate.is_file():
                    yield candidate
            except (
                OSError
            ):  # diagnostic-expected: inaccessible files are excluded from capture
                continue


def _produced_streams(result: ToolExecutionResult) -> bool:
    """Whether the tool produced process output to keep as stream artifacts."""

    return bool(
        result.stdout
        or result.stderr
        or result.observed_stdout_bytes
        or result.observed_stderr_bytes
        or any(
            path is not None and path.is_file()
            for path in (result.stdout_artifact_path, result.stderr_artifact_path)
        )
    )


def _mcp_text_json_values(blocks: list[dict[str, Any]]) -> list[Any]:
    """The JSON values that an MCP result's text blocks serialize, if any."""

    values: list[Any] = []
    for block in blocks:
        text = block.get("text") if block.get("type") == "text" else None
        if not isinstance(text, str) or text.lstrip()[:1] not in {"{", "["}:
            continue
        try:
            values.append(json.loads(text))
        except (
            ValueError,
            RecursionError,
        ):  # diagnostic-expected: a text block that is not JSON is kept as it is
            continue
    return values


# Structured MCP content fields that carry command-like text output, in the
# order they are previewed. ``output`` is used only when neither stream is.
_MCP_TEXT_FIELDS = ("stdout", "stderr", "output")


_MCP_BASE64_FIELDS = (
    ("stdout_base64", "stdout"),
    ("stderr_base64", "stderr"),
    ("output_base64", "output"),
)


def _decoded_stream_text(value: Any) -> str | None:
    """A ``*_base64`` stream field as text, or None if it is not text."""

    if not isinstance(value, str) or not value:
        return None
    if len(value) > 4 * ((MAX_CAPTURE_BYTES + 2) // 3):
        return None
    try:
        data = base64.b64decode(value, validate=True)
    except (
        ValueError,
        TypeError,
    ):  # diagnostic-expected: not base64; the envelope keeps it
        return None
    if not data or not bytes_are_searchable(data[:8192], media_type="text/plain"):
        return None
    return data.decode("utf-8", errors="replace")


def _base64_stream_envelopes(value: Any, depth: int = 0) -> Iterator[dict[str, Any]]:
    """Objects, up to three levels deep, that carry ``*_base64`` streams."""

    if depth > 3:
        return
    if isinstance(value, dict):
        if any(isinstance(value.get(key), str) for key, _ in _MCP_BASE64_FIELDS):
            yield value
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from _base64_stream_envelopes(child, depth + 1)
    elif isinstance(value, list):
        for child in value[:16]:
            yield from _base64_stream_envelopes(child, depth + 1)


def _mcp_stream_fields(
    blocks: list[dict[str, Any]], text_values: list[Any]
) -> tuple[list[tuple[str, str]], dict[str, Any] | None]:
    """Command streams an MCP result reports, and the base64 envelope if any.

    Plain ``stdout``/``stderr``/``output`` strings come first. Otherwise a
    server that reports streams base64-encoded (``stdout_base64`` …) has them
    decoded, so the command's real output becomes searchable text instead of
    an opaque string inside JSON.
    """

    plain = _mcp_text_fields(blocks, text_values)
    if plain:
        return plain, None
    values = [
        block.get("value")
        for block in blocks
        if block.get("type") == "structured_content"
    ] + text_values
    for value in values:
        for envelope in _base64_stream_envelopes(value):
            fields = []
            for key, name in _MCP_BASE64_FIELDS:
                text = _decoded_stream_text(envelope.get(key))
                if text:
                    fields.append((name, text))
            streams = [(name, text) for name, text in fields if name != "output"]
            chosen = streams or fields
            if chosen:
                return chosen, envelope
    return [], None


def _mcp_text_fields(
    blocks: list[dict[str, Any]], text_values: list[Any]
) -> list[tuple[str, str]]:
    """Nonempty stdout/stderr (else output) strings of structured MCP content.

    Structured content, or a text block that serializes the same object, may
    report a command's streams as JSON strings. Previewing those strings reads
    as the command's output, where the JSON that holds them would not.
    """

    values = [
        block.get("value")
        for block in blocks
        if block.get("type") == "structured_content"
    ] + text_values
    for value in values:
        if not isinstance(value, dict):
            continue
        fields = [
            (name, value[name])
            for name in _MCP_TEXT_FIELDS
            if isinstance(value.get(name), str)
        ]
        if not fields:
            continue
        streams = [(name, text) for name, text in fields if name != "output"]
        chosen = streams if any(text for _, text in streams) else fields
        return [(name, text) for name, text in chosen if text]
    return []


def _compact_tool_summary(
    result: ToolExecutionResult, status: ToolResultStatus
) -> str | None:
    del status
    if result.output.get("tool") != WEB_SEARCH_TOOL_NAME:
        return None
    # A refusal or runtime failure has to reach the operator's transcript, not
    # only the stderr artifact, because its whole job is to name the next step.
    detail = result.output.get("detail")
    if isinstance(detail, str) and detail.strip():
        return redacted_display(detail)[:1_000]
    count = result.output.get("result_count")
    query = result.output.get("query")
    if isinstance(count, int) and isinstance(query, str):
        found = (
            "no results" if count == 0 else f"{count} result{'' if count == 1 else 's'}"
        )
        return redacted_display(f"Found {found} for \u201c{query}\u201d.")[:1_000]
    return None


def _web_search_observations(result: ToolExecutionResult) -> list[ToolObservation]:
    """Lift bounded, redacted search hits into the receipt.

    The full provider response is still stored as an artifact; this only
    spares the model two round-trips for a handful of titles and links.
    """

    if result.exit_code != 0:
        return []
    observations: list[ToolObservation] = []
    for index, entry in enumerate(result.output.get("results", []), start=1):
        if not isinstance(entry, dict) or index > 10:
            break
        url = str(entry.get("url") or "")
        title = str(entry.get("title") or "")
        if not url or not title:
            continue
        observations.append(
            WebResultObservation(
                rank=index,
                title=redacted_display(title)[:200],
                url=url[:500],
                snippet=redacted_display(str(entry.get("snippet") or ""))[:300],
                engine=(str(entry["engine"])[:40] if entry.get("engine") else None),
                published_at=(
                    str(entry["published_at"])[:40]
                    if entry.get("published_at")
                    else None
                ),
            )
        )
    return observations


def _compact_tool_observations(result: ToolExecutionResult) -> list[ToolObservation]:
    if result.output.get("tool") == WEB_SEARCH_TOOL_NAME:
        return _web_search_observations(result)
    if result.output.get("tool") != "nmap" or result.exit_code != 0:
        return []
    nested_stdout = result.output.get("stdout")
    source = result.stdout or (nested_stdout if isinstance(nested_stdout, str) else "")
    observations: list[ToolObservation] = []
    for line in source.splitlines():
        match = re.match(
            r"^\s*(?P<port>[0-9]{1,5})/(?P<protocol>tcp|udp|sctp)\s+"
            r"(?P<state>[A-Za-z0-9_.-]{1,80})(?:\s+(?P<service>\S{1,120}))?",
            line,
        )
        if match is None:
            continue
        port = int(match.group("port"))
        if not 1 <= port <= 65_535:
            continue
        observations.append(
            NetworkPortObservation(
                kind="network_port",
                protocol=cast(Literal["tcp", "udp", "sctp"], match.group("protocol")),
                port=port,
                state=match.group("state"),
                service=match.group("service"),
            )
        )
        if len(observations) >= 100:
            break
    return observations


class StoreToolEvidenceRecorder:
    """Persist raw streams separately and return only a compact v2 receipt."""

    def __init__(self, store: NebulaStore, artifact_store: ArtifactStore) -> None:
        self.store = store
        self.artifact_store = artifact_store

    async def record(
        self,
        call: PersistedToolCall,
        invocation: ToolInvocation,
        spec: ToolSpec,
        result: ToolExecutionResult,
    ) -> ToolExecutionResult:
        stored_items: list[Any] = []
        try:
            return await self._record(
                call, invocation, spec, result, stored_items=stored_items
            )
        except BaseException:
            for stored in stored_items:
                await asyncio.to_thread(self.artifact_store.discard_new_blob, stored)
            raise
        finally:
            for temporary_path in (
                result.stdout_artifact_path,
                result.stderr_artifact_path,
            ):
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
            if result.output_directory is not None:
                if result.output_directory.exists():
                    shutil.rmtree(result.output_directory)

    async def _record(
        self,
        call: PersistedToolCall,
        invocation: ToolInvocation,
        spec: ToolSpec,
        result: ToolExecutionResult,
        *,
        stored_items: list[Any],
    ) -> ToolExecutionResult:
        runtime_metadata = result.output.get("metadata")
        if not isinstance(runtime_metadata, dict):
            runtime_metadata = {}
        script_sha256 = runtime_metadata.get("script_sha256")
        if not isinstance(script_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", script_sha256
        ):
            script_sha256 = None
        script = invocation.arguments.get("script")
        if script_sha256 is None and isinstance(script, str):
            script_sha256 = hashlib.sha256(script.encode("utf-8")).hexdigest()
        common_metadata = {
            "tool_call_id": call.id,
            "run_id": call.run_id,
            "chat_session_id": call.chat_session_id,
            "chat_turn_id": call.chat_turn_id,
            "task_id": call.task_id,
            "tool": spec.name,
            "tool_version": spec.version,
            "tool_source": spec.source_id,
        }
        artifact_entities: list[Artifact] = []
        references = []
        stream_artifacts = []
        mcp_text_artifacts: list[tuple[Artifact, ToolArtifactRef]] = []
        mcp_structured: list[tuple[str, Any]] = []
        warnings: list[str] = []

        async def store_stream(
            *,
            kind: Literal["stdout", "stderr"],
            path: Path | None,
            fallback: str,
            observed: int,
            truncated: bool,
        ) -> None:
            media_type = "text/plain"
            if path is not None and path.is_file():
                with path.open("rb") as probe:
                    searchable = bytes_are_searchable(
                        probe.read(8192), media_type=media_type
                    )
                stored = await asyncio.to_thread(
                    self.artifact_store.put_file_with_status,
                    path,
                    engagement_id=invocation.engagement_id,
                    filename=f"tool-call-{call.id}-{kind}.txt",
                    media_type=media_type,
                    source=f"tool:{spec.name}@{spec.version}:{kind}",
                    metadata={
                        **common_metadata,
                        "kind": kind,
                        "searchable": searchable,
                        "observed_byte_count": observed,
                        "truncated": truncated,
                    },
                )
            else:
                payload = fallback.encode("utf-8")
                searchable = bytes_are_searchable(payload, media_type=media_type)
                stored = await asyncio.to_thread(
                    self.artifact_store.put_bytes_with_status,
                    payload,
                    engagement_id=invocation.engagement_id,
                    filename=f"tool-call-{call.id}-{kind}.txt",
                    media_type=media_type,
                    source=f"tool:{spec.name}@{spec.version}:{kind}",
                    metadata={
                        **common_metadata,
                        "kind": kind,
                        "searchable": searchable,
                        "observed_byte_count": observed or len(payload),
                        "truncated": truncated,
                    },
                )
            stored_items.append(stored)
            artifact_entities.append(stored.artifact)
            reference = artifact_ref(
                stored.artifact,
                kind=kind,
                observed_byte_count=observed or stored.artifact.size,
                searchable=searchable,
                truncated=truncated,
            )
            references.append(reference)
            stream_artifacts.append((stored.artifact, reference))

        # MCP servers, web search and the built-ins run no process: their
        # empty stream placeholders were two artifacts and two receipt
        # references per call with nothing to read.
        if _produced_streams(result):
            await store_stream(
                kind="stdout",
                path=result.stdout_artifact_path,
                fallback=result.stdout,
                observed=result.observed_stdout_bytes,
                truncated=result.stdout_truncated,
            )
            await store_stream(
                kind="stderr",
                path=result.stderr_artifact_path,
                fallback=result.stderr,
                observed=result.observed_stderr_bytes,
                truncated=result.stderr_truncated,
            )

        parser_configured = bool(
            spec.parser or spec.parser_contract or result.output or result.parser_error
        )
        parsed_artifact_id: str | None = None
        if parser_configured and result.parser_error is None:
            parsed_payload = json.dumps(
                result.output,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode()
            parsed = await asyncio.to_thread(
                self.artifact_store.put_bytes_with_status,
                parsed_payload,
                engagement_id=invocation.engagement_id,
                filename=f"tool-call-{call.id}-parsed.json",
                media_type="application/json",
                source=f"tool:{spec.name}@{spec.version}:parser",
                metadata={
                    **common_metadata,
                    "kind": "parsed",
                    "searchable": True,
                },
            )
            stored_items.append(parsed)
            artifact_entities.append(parsed.artifact)
            references.append(
                artifact_ref(parsed.artifact, kind="parsed", searchable=True)
            )
            parsed_artifact_id = parsed.artifact.id
        elif result.parser_error:
            warnings.append(f"optional parser failed: {result.parser_error}")

        text_values = _mcp_text_json_values(result.mcp_content_blocks)
        for index, block in enumerate(result.mcp_content_blocks):
            block_type = str(block.get("type") or "unknown")
            if block_type == "structured_content" and any(
                value == block.get("value") for value in text_values
            ):
                # MCP servers also send structured content serialized as a
                # text block; that block, in the server's own layout, keeps it.
                continue
            media_type = "application/json"
            payload: bytes
            filename = f"tool-call-{call.id}-mcp-{index:03d}.json"
            if block_type == "text" and isinstance(block.get("text"), str):
                payload = block["text"].encode("utf-8")
                media_type = "text/plain"
                filename = f"tool-call-{call.id}-mcp-{index:03d}.txt"
            elif block_type == "image" and isinstance(block.get("data"), str):
                try:
                    payload = base64.b64decode(block["data"], validate=True)
                    media_type = str(
                        block.get("mimeType") or "application/octet-stream"
                    )
                    filename = f"tool-call-{call.id}-mcp-{index:03d}.bin"
                except (
                    ValueError,
                    TypeError,
                ):  # diagnostic-expected: invalid MCP images are retained as JSON
                    payload = json.dumps(block, ensure_ascii=False).encode()
                    warnings.append(f"MCP image block {index} had invalid base64 data")
            else:
                payload = json.dumps(
                    block, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode()
            searchable = bytes_are_searchable(payload, media_type=media_type)
            stored = await asyncio.to_thread(
                self.artifact_store.put_bytes_with_status,
                payload,
                engagement_id=invocation.engagement_id,
                filename=filename,
                media_type=media_type,
                source=f"mcp:{spec.name}:{block_type}",
                metadata={
                    **common_metadata,
                    "kind": "mcp_content",
                    "block_type": block_type,
                    "block_index": index,
                    "searchable": searchable,
                },
            )
            stored_items.append(stored)
            artifact_entities.append(stored.artifact)
            reference = artifact_ref(
                stored.artifact, kind="mcp_content", searchable=searchable
            )
            references.append(reference)
            if block_type == "text" and media_type == "text/plain":
                mcp_text_artifacts.append((stored.artifact, reference))
            elif block_type == "structured_content" and searchable:
                mcp_structured.append((stored.artifact.id, block.get("value")))

        # MCP text is previewed inline like process output. When the server
        # reports a command's streams as structured fields and its text does
        # not fit whole, the fields are kept as their own text artifacts and
        # previewed instead, so a partial preview reads as output, not JSON.
        preview_streams = [*stream_artifacts, *mcp_text_artifacts]
        mcp_fields, base64_envelope = _mcp_stream_fields(
            result.mcp_content_blocks, text_values
        )
        if base64_envelope is not None:
            for name in ("stdout", "stderr"):
                if base64_envelope.get(f"{name}_truncated") is True:
                    warnings.append(
                        f"the MCP server truncated {name} before returning it"
                    )
        if mcp_fields and (
            base64_envelope is not None
            or not await asyncio.to_thread(
                small_output_preview, self.artifact_store, preview_streams
            )
        ):
            field_artifacts: list[tuple[Artifact, ToolArtifactRef]] = []
            for name, text in mcp_fields:
                payload = text.encode("utf-8")
                searchable = bytes_are_searchable(payload, media_type="text/plain")
                stored = await asyncio.to_thread(
                    self.artifact_store.put_bytes_with_status,
                    payload,
                    engagement_id=invocation.engagement_id,
                    filename=f"tool-call-{call.id}-mcp-{name}.txt",
                    media_type="text/plain",
                    source=f"mcp:{spec.name}:structured_{name}",
                    metadata={
                        **common_metadata,
                        "kind": "mcp_content",
                        "block_type": f"structured_{name}",
                        "preview_kind": name,
                        "searchable": searchable,
                        **(
                            {"decoded_from": f"{name}_base64"}
                            if base64_envelope is not None
                            else {}
                        ),
                    },
                )
                stored_items.append(stored)
                artifact_entities.append(stored.artifact)
                reference = artifact_ref(
                    stored.artifact, kind="mcp_content", searchable=searchable
                )
                references.append(reference)
                field_artifacts.append((stored.artifact, reference))
            preview_streams = [*stream_artifacts, *field_artifacts]
        if mcp_fields or base64_envelope is not None:
            # The structured content is a command envelope whose streams are
            # previewed (or decoded) above; showing it again adds nothing.
            mcp_structured = []

        generated_count = 0
        generated_bytes = 0
        if result.output_directory is not None and result.output_directory.is_dir():
            for path in _regular_files_beneath(result.output_directory):
                if (
                    _path_has_symlink_component(result.output_directory, path)
                    or not path.is_file()
                ):
                    continue
                if generated_count >= MAX_GENERATED_FILES:
                    warnings.append(
                        f"generated file limit reached ({MAX_GENERATED_FILES}); remaining files were not promoted"
                    )
                    break
                try:
                    size = path.stat().st_size
                except (
                    OSError
                ):  # diagnostic-expected: inaccessible generated files are skipped
                    continue
                if generated_bytes + size > MAX_GENERATED_BYTES:
                    warnings.append(
                        "generated output exceeded the 100 MiB combined limit; remaining files were not promoted"
                    )
                    break
                relative = path.relative_to(result.output_directory).as_posix()
                stored = await asyncio.to_thread(
                    self.artifact_store.put_file_with_status,
                    path,
                    engagement_id=invocation.engagement_id,
                    filename=relative,
                    source=f"tool:{spec.name}@{spec.version}:generated",
                    metadata={
                        **common_metadata,
                        "kind": "generated_file",
                        "relative_path": relative,
                    },
                )
                with self.artifact_store.open(stored.artifact) as probe:
                    searchable = bytes_are_searchable(
                        probe.read(8192), media_type=stored.artifact.media_type
                    )
                stored.artifact.metadata["searchable"] = searchable
                stored_items.append(stored)
                artifact_entities.append(stored.artifact)
                references.append(
                    artifact_ref(
                        stored.artifact,
                        kind="generated_file",
                        searchable=searchable,
                    )
                )
                generated_count += 1
                generated_bytes += size

        capture_limit_reached = False
        workspace = invocation.workspace.expanduser().resolve(strict=True)
        for configured in spec.capture_paths:
            if capture_limit_reached:
                break
            unresolved = workspace / configured
            if _path_has_symlink_component(workspace, unresolved):
                warnings.append(
                    f"configured capture path contains a symlink: {configured}"
                )
                continue
            try:
                root = unresolved.resolve(strict=True)
            except (
                OSError
            ):  # diagnostic-expected: absent configured capture paths become warnings
                warnings.append(
                    f"configured capture path was not created: {configured}"
                )
                continue
            if root != workspace and workspace not in root.parents:
                warnings.append(
                    f"configured capture path escaped the workspace: {configured}"
                )
                continue
            if unresolved.is_symlink() or (not root.is_file() and not root.is_dir()):
                warnings.append(
                    f"configured capture path is not a regular file: {configured}"
                )
                continue
            for path in _regular_files_beneath(root):
                if _path_has_symlink_component(workspace, path) or not path.is_file():
                    continue
                resolved = path.resolve(strict=True)
                if resolved != workspace and workspace not in resolved.parents:
                    warnings.append("a configured generated file escaped the workspace")
                    continue
                if generated_count >= MAX_GENERATED_FILES:
                    warnings.append(
                        f"generated file limit reached ({MAX_GENERATED_FILES}); remaining files were not promoted"
                    )
                    capture_limit_reached = True
                    break
                size = resolved.stat().st_size
                if generated_bytes + size > MAX_GENERATED_BYTES:
                    warnings.append(
                        "generated output exceeded the 100 MiB combined limit; remaining files were not promoted"
                    )
                    capture_limit_reached = True
                    break
                relative = resolved.relative_to(workspace).as_posix()
                stored = await asyncio.to_thread(
                    self.artifact_store.put_file_with_status,
                    resolved,
                    engagement_id=invocation.engagement_id,
                    filename=relative,
                    source=f"tool:{spec.name}@{spec.version}:workspace-generated",
                    metadata={
                        **common_metadata,
                        "kind": "generated_file",
                        "relative_path": relative,
                        "capture_path": configured,
                    },
                )
                with self.artifact_store.open(stored.artifact) as probe:
                    searchable = bytes_are_searchable(
                        probe.read(8192), media_type=stored.artifact.media_type
                    )
                stored.artifact.metadata["searchable"] = searchable
                stored_items.append(stored)
                artifact_entities.append(stored.artifact)
                references.append(
                    artifact_ref(
                        stored.artifact,
                        kind="generated_file",
                        searchable=searchable,
                    )
                )
                generated_count += 1
                generated_bytes += size

        timed_out = bool(result.execution.get("timed_out"))
        if result.execution.get("cancelled") is True:
            status = ToolResultStatus.CANCELLED
        elif timed_out:
            status = ToolResultStatus.TIMED_OUT
        elif result.exit_code is not None and result.exit_code != 0:
            status = ToolResultStatus.FAILED
        else:
            status = ToolResultStatus.COMPLETED
        truncated = result.output_truncated or any(ref.truncated for ref in references)
        incomplete = (
            truncated
            or status in {ToolResultStatus.TIMED_OUT, ToolResultStatus.CANCELLED}
            or bool(warnings and any("limit" in item for item in warnings))
        )
        if truncated:
            warnings.append(
                "captured output was truncated after the configured retention limit"
            )
        parser_state = (
            ParserState.FAILED
            if result.parser_error
            else ParserState.COMPLETED
            if parser_configured
            else ParserState.NOT_CONFIGURED
        )
        model_references = references[:MAX_MODEL_ARTIFACT_REFS]
        if len(references) > len(model_references):
            warnings.append(
                f"{len(references) - len(model_references)} additional generated artifacts are available through tool_output.search"
            )
        warning_count = len(warnings)
        warnings = [re.sub(r"\s+", " ", item).strip()[:240] for item in warnings[:8]]
        if warning_count > len(warnings):
            warnings.append(
                f"{warning_count - len(warnings)} additional warnings are available in execution diagnostics"
            )

        artifacts_by_id = {artifact.id: artifact for artifact in artifact_entities}
        for reference in model_references:
            artifact = artifacts_by_id.get(reference.artifact_id)
            if (
                base64_envelope is not None
                and artifact is not None
                and artifact.metadata.get("kind") == "mcp_content"
                and "decoded_from" not in artifact.metadata
            ):
                # The envelope only holds the encoded streams, which are
                # stored decoded beside it; a view of it would mislead.
                continue
            if artifact is not None and reference.searchable:
                reference.views = await asyncio.to_thread(
                    artifact_views, self.artifact_store, artifact
                )
        view_actions = sorted(
            {
                f"tool_output.search view={name}"
                for reference in model_references
                for name in reference.views
            }
        )

        def unpreviewed_view_actions(preview: list[ToolOutputPreview]) -> list[str]:
            shown = {item.artifact_id for item in preview}
            return sorted(
                {
                    f"tool_output.search view={name}"
                    for reference in model_references
                    if reference.artifact_id not in shown
                    for name in reference.views
                }
            )

        def build_receipt(preview: list[ToolOutputPreview]) -> ToolResultReceipt:
            complete = bool(preview) and not any(item.partial for item in preview)
            return ToolResultReceipt(
                tool_call_id=call.id,
                tool_name=spec.name,
                tool_version=spec.version,
                status=status,
                exit_code=result.exit_code,
                summary=_compact_tool_summary(result, status),
                observations=_compact_tool_observations(result),
                timing=ToolTimingReceipt(
                    started_at=result.execution.get("started_at"),
                    completed_at=result.execution.get("completed_at"),
                    duration_seconds=result.execution.get("duration_seconds"),
                ),
                artifacts=model_references,
                output_preview=preview,
                next_actions=(
                    # A complete preview of one block can sit beside a large
                    # structured artifact; still point at that artifact's views.
                    unpreviewed_view_actions(preview)
                    if complete
                    else ["tool_output.search", "tool_output.read", *view_actions]
                ),
                truncated=truncated,
                incomplete=incomplete,
                parser=ToolParserReceipt(
                    state=parser_state,
                    artifact_id=parsed_artifact_id,
                    contract=spec.parser_contract,
                ),
                warnings=warnings,
            )

        preview = await asyncio.to_thread(
            command_output_preview,
            self.artifact_store,
            preview_streams,
            lambda candidate: build_receipt(candidate).as_model_result(),
        )
        if mcp_structured:
            preview = structured_output_preview(
                preview,
                mcp_structured,
                lambda candidate: (
                    model_result_bytes(build_receipt(candidate).as_model_result())
                    <= MAX_EXCERPT_BYTES
                ),
            )
        receipt = build_receipt(preview)
        receipt_payload = json.dumps(
            receipt.as_model_result(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        receipt_stored = await asyncio.to_thread(
            self.artifact_store.put_bytes_with_status,
            receipt_payload,
            engagement_id=invocation.engagement_id,
            filename=f"tool-call-{call.id}-receipt.json",
            media_type="application/json",
            source=f"tool:{spec.name}@{spec.version}:receipt",
            metadata={
                **common_metadata,
                "kind": "receipt",
                "searchable": False,
                "tool_call_id": call.id,
                "script_sha256": script_sha256,
            },
        )
        stored_items.append(receipt_stored)
        artifact_entities.append(receipt_stored.artifact)
        evidence = Evidence(
            engagement_id=invocation.engagement_id,
            evidence_type="tool_execution",
            title=f"{spec.name} execution",
            artifact_id=receipt_stored.artifact.id,
            tool_call_id=call.id,
            sha256=receipt_stored.artifact.sha256,
            captured_by=invocation.requested_by,
            source_version=(
                f"{spec.source_id}:{spec.name}@{spec.version}"
                if spec.source_id
                else f"{spec.name}@{spec.version}"
            ),
            metadata={
                "target": invocation.target,
                "image": result.execution.get("image"),
                "tool_source": spec.source_id,
                "script_sha256": script_sha256,
                "exit_code": result.exit_code,
                "status": status.value,
                "artifact_ids": [item.artifact_id for item in references],
            },
        )
        try:
            await self.store.create_many([*artifact_entities, evidence])
        except Exception as caught_error:
            record_caught_exception(
                "runtime",
                "runtime.tools.caught_failure_007",
                "A handled runtime operation raised an exception.",
                caught_error,
                stage="tools",
            )
            for stored in stored_items:
                await asyncio.to_thread(self.artifact_store.discard_new_blob, stored)
            raise
        finally:
            for temporary_path in (
                result.stdout_artifact_path,
                result.stderr_artifact_path,
            ):
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)
            if result.output_directory is not None:
                if result.output_directory.exists():
                    shutil.rmtree(result.output_directory)
        return result.model_copy(
            update={
                "output": receipt.as_model_result(),
                "artifacts": [item.model_dump(mode="json") for item in references],
                "stdout": "",
                "stderr": "",
                "receipt": receipt,
                "result_artifact_id": receipt_stored.artifact.id,
                "evidence_ids": [evidence.id],
                "stdout_artifact_path": None,
                "stderr_artifact_path": None,
                "output_directory": None,
                "mcp_content_blocks": [],
            }
        )


class ToolRegistry:
    def __init__(self) -> None:
        self._plugins: dict[str, ToolPlugin] = {}

    def register(self, plugin: ToolPlugin) -> None:
        if plugin.spec.name in self._plugins:
            raise ValueError(f"tool is already registered: {plugin.spec.name}")
        self._plugins[plugin.spec.name] = plugin

    def get(self, name: str) -> ToolPlugin:
        try:
            return self._plugins[name]
        except KeyError as exc:
            record_caught_exception(
                "runtime",
                "runtime.tools.caught_failure_008",
                "A handled runtime operation raised an exception.",
                exc,
                stage="tools",
            )
            raise UnknownTool(name) from exc

    def specs(self) -> list[ToolSpec]:
        return [plugin.spec for plugin in self._plugins.values()]


def register_artifact_retrieval_tools(
    registry: ToolRegistry,
    *,
    output_service: ToolOutputService,
) -> None:
    """Install trusted, bounded retrieval capabilities."""

    common_output = {"type": "object", "additionalProperties": True}

    async def tool_search(invocation: ToolInvocation) -> dict[str, Any]:
        return await output_service.search(
            engagement_id=invocation.engagement_id,
            owner_id=invocation.run_id,
            **invocation.arguments,
        )

    async def tool_read(invocation: ToolInvocation) -> dict[str, Any]:
        return await output_service.read(
            engagement_id=invocation.engagement_id,
            owner_id=invocation.run_id,
            **invocation.arguments,
        )

    async def workspace_search(invocation: ToolInvocation) -> dict[str, Any]:
        service = WorkspaceOutputService(retrieval_workspace(invocation))
        return await asyncio.to_thread(service.search, **invocation.arguments)

    async def workspace_find(invocation: ToolInvocation) -> dict[str, Any]:
        service = WorkspaceOutputService(retrieval_workspace(invocation))
        return await asyncio.to_thread(service.find, **invocation.arguments)

    async def workspace_read(invocation: ToolInvocation) -> dict[str, Any]:
        service = WorkspaceOutputService(retrieval_workspace(invocation))
        return await asyncio.to_thread(service.read, **invocation.arguments)

    definitions: list[
        tuple[
            str,
            str,
            dict[str, Any],
            Callable[[ToolInvocation], Awaitable[dict[str, Any]]],
        ]
    ] = [
        (
            "workspace.find",
            "Find file names by substring in a bounded project subtree.",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 200},
                    "path": {"type": "string", "default": "."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "after": {"type": ["string", "null"]},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            workspace_find,
        ),
        (
            "tool_output.search",
            tool_output_search_description(),
            tool_output_search_schema(),
            tool_search,
        ),
        (
            "tool_output.read",
            tool_output_read_description(),
            tool_output_read_schema(),
            tool_read,
        ),
        (
            "workspace.search",
            "Search an authorized project file or directory. Bounded searches return partial results, incomplete status and narrowing guidance when time, byte, file or result limits are reached.",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 512},
                    "path": {
                        "description": "Relative file or directory within the project; no symlinks or parent traversal. Generated directories are skipped recursively; select their explicit path to search them.",
                        "type": "string",
                        "default": ".",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["literal", "regex"],
                        "default": "literal",
                    },
                    "case_sensitive": {"type": "boolean", "default": False},
                    "context_lines": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 5,
                        "default": 0,
                    },
                    "match_limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "default": 20,
                    },
                    "cursor": {"type": ["string", "null"]},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            workspace_search,
        ),
        (
            "workspace.read",
            "Read at most 200 lines and 8 KiB from an authorized workspace file. "
            "line_offset starts inside a long starting_line; a search match and a "
            "continuation name it.",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "starting_line": {"type": "integer", "minimum": 1, "default": 1},
                    "line_offset": {"type": "integer", "minimum": 0, "default": 0},
                    "line_count": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 100,
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            workspace_read,
        ),
    ]
    for name, description, input_schema, handler in definitions:
        registry.register(
            InvocationAnalysisTool(
                ToolSpec(
                    name=name,
                    description=description,
                    input_schema=input_schema,
                    output_schema=common_output,
                    risk_class=RiskClass.LOCAL_READ,
                    budget_class="artifact_query",
                ),
                handler,
            )
        )


class ToolBroker:
    def __init__(
        self,
        *,
        registry: ToolRegistry,
        policy_engine: PolicyEngine,
        runner: SandboxRunner,
        ledger: ToolLedger,
        workspace_resolver: (MaybeAsync[[str], Path]),
        dns_resolver: Callable[[str], Awaitable[list[str]]] | None = None,
        evidence_recorder: ToolEvidenceRecorder | None = None,
        auto_approve: bool = False,
    ) -> None:
        self.registry = registry
        self.policy_engine = policy_engine
        self.runner = runner
        self.ledger = ledger
        self.workspace_resolver = workspace_resolver
        self.dns_resolver = dns_resolver or _resolve_addresses
        self.evidence_recorder = evidence_recorder
        self.auto_approve = auto_approve
        self._locks: dict[str, asyncio.Lock] = {}

    async def _record_subagent_failure(
        self, call: PersistedToolCall, error: BaseException
    ) -> None:
        ledger = self.ledger
        if call.tool_name != "subagent.start" or not isinstance(
            ledger, StoreToolLedger
        ):
            return

        async def save() -> None:
            from .butler_recovery import record_subagent_start_failure

            async with ledger.store.transaction(immediate=True) as transaction:
                (await record_subagent_start_failure(transaction, call, error))

        try:
            await save()
        except Exception as exc:
            record_caught_exception(
                "runtime",
                "runtime.tools.subagent_failure_signal_failed",
                "Butler could not record the failed subagent start signal.",
                exc,
                stage="butler_recovery",
            )

    async def prepare(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
    ) -> PreparedToolCall:
        plugin = self.registry.get(invocation.tool_name)
        call = await self.ledger.reserve(invocation, plugin.spec)
        try:
            self._validate(plugin.spec.input_schema, invocation.arguments, "input")
            if (
                plugin.spec.name == "tool_output.read"
                and isinstance(invocation.arguments.get("artifact_id"), str)
                and re.fullmatch(
                    r"[0-9a-fA-F]{64}", invocation.arguments["artifact_id"]
                )
            ):
                raise InvalidToolArguments(
                    "artifact_id is a SHA-256 digest; use the artifact ID from an authorized receipt"
                )
            invocation = await self._canonicalize(invocation, plugin.spec, scope)
            if (
                plugin.spec.idempotency == IdempotencyBehavior.KEY_REQUIRED
                and not invocation.idempotency_key
            ):
                raise InvalidToolArguments("this tool requires an idempotency key")
        except Exception as exc:
            # A call rejected before execution still needs a durable terminal
            # status; otherwise the activity feed can leave it running forever.
            setattr(exc, "_nebula_before_execution", True)
            if call.status == ToolCallStatus.PROPOSED:
                failed = await self.ledger.transition(
                    call, ToolCallStatus.FAILED, error=str(exc)
                )
                await self._record_subagent_failure(failed, exc)
            raise
        if call.status == ToolCallStatus.COMPLETE and call.result is not None:
            if (
                isinstance(call.result, dict)
                and call.result.get("schema") == "nebula.tool-result/v2"
            ):
                receipt = ToolResultReceipt.model_validate(call.result)
                cached = ToolExecutionResult(
                    output=receipt.as_model_result(),
                    artifacts=[
                        item.model_dump(mode="json") for item in receipt.artifacts
                    ],
                    receipt=receipt,
                    result_artifact_id=call.result_artifact_id,
                )
            elif isinstance(plugin, AnalysisTool):
                # Trusted bounded analysis/retrieval results are not action
                # output and retain their original replay behavior.
                legacy_output = (
                    call.result
                    if isinstance(call.result, dict)
                    else {
                        "schema": "nebula.bounded-result/v1",
                        "status": "incomplete",
                        "warning": "historical analysis result was not an object",
                    }
                )
                cached = ToolExecutionResult(output=legacy_output)
            else:
                # Do not rewrite historical evidence, but never replay its raw
                # action payload into a modern model request.
                receipt = _legacy_action_receipt(call, plugin.spec)
                cached = ToolExecutionResult(
                    output=receipt.as_model_result(),
                    receipt=receipt,
                    result_artifact_id=call.result_artifact_id,
                )
            return PreparedToolCall(
                call=call,
                decision=PolicyDecision(
                    effect=PolicyEffect.ALLOW,
                    reason="completed idempotent call was replayed",
                    rule="idempotent_replay",
                ),
                invocation=invocation,
                cached_result=cached,
            )
        if call.status in {
            ToolCallStatus.RUNNING,
            ToolCallStatus.FAILED,
            ToolCallStatus.CANCELLED,
            ToolCallStatus.DENIED,
        }:
            raise AmbiguousToolState(
                f"tool call {call.id} is {call.status.value}; create an explicit new retry request"
            )
        if plugin.spec.policy_deny_reason and not scope.bypass_permissions:
            decision = PolicyDecision(
                effect=PolicyEffect.DENY,
                reason=plugin.spec.policy_deny_reason,
                rule="tool_policy_deny",
            )
        else:
            decision = self.policy_engine.evaluate(
                scope,
                PolicyRequest(
                    tool_name=plugin.spec.name,
                    risk_class=plugin.spec.risk_class,
                    network_access=plugin.spec.network_access,
                    target=invocation.target,
                    port=invocation.port,
                    ports=_mapped_ports(plugin.spec, invocation.arguments),
                    resolved_ips=invocation.resolved_ips,
                    credential_class=invocation.credential_class,
                    writes_outside_workspace=False,
                    action=plugin.spec.action,
                    cloud_transfer=plugin.spec.cloud_transfer,
                ),
            )
        if (
            decision.effect == PolicyEffect.ALLOW
            and plugin.spec.requires_approval
            and not self.auto_approve
            and not scope.bypass_permissions
        ):
            decision = PolicyDecision(
                effect=PolicyEffect.REQUIRE_APPROVAL,
                reason="the installed capability explicitly requires operator approval",
                rule="tool_contract_approval",
                normalized_target=decision.normalized_target,
                matched_grant_index=decision.matched_grant_index,
            )
        if decision.effect == PolicyEffect.DENY:
            denied = await self.ledger.transition(
                call, ToolCallStatus.DENIED, error=decision.reason
            )
            refusal = PolicyDenied(decision)
            setattr(refusal, "_nebula_before_execution", True)
            await self._record_subagent_failure(denied, refusal)
            raise refusal
        if decision.effect == PolicyEffect.REQUIRE_APPROVAL:
            approval = await self.ledger.request_approval(
                call, invocation, decision, plugin.spec
            )
            return PreparedToolCall(
                call=call,
                decision=decision,
                invocation=invocation,
                approval=approval,
            )
        return PreparedToolCall(call=call, decision=decision, invocation=invocation)

    async def execute(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
        *,
        approval: Approval | None = None,
    ) -> ToolExecutionResult:
        lock_key = invocation.idempotency_key or invocation.id
        lock = self._locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            prepared = await self.prepare(invocation, scope)
            invocation = prepared.invocation
            if prepared.cached_result is not None:
                return prepared.cached_result
            if prepared.approval is not None:
                if approval is not None and approval.id != prepared.approval.id:
                    raise ToolBrokerError("approval does not belong to this tool call")
                # Only the durable operator-authored record is authoritative.
                # A model/client cannot promote the pending object it received.
                supplied = await self.ledger.get_approval(prepared.approval.id)
                if supplied.expires_at is not None and supplied.expires_at <= utc_now():
                    supplied = await self.ledger.expire_approval(supplied)
                    expired = PolicyDecision(
                        effect=PolicyEffect.DENY,
                        reason="operator approval expired before execution",
                        rule="approval_expired",
                    )
                    await self.ledger.transition(
                        prepared.call,
                        ToolCallStatus.DENIED,
                        error=expired.reason,
                    )
                    raise PolicyDenied(expired)
                if supplied.status not in {
                    ApprovalStatus.APPROVED,
                    ApprovalStatus.EDITED,
                }:
                    if supplied.status in {
                        ApprovalStatus.REJECTED,
                        ApprovalStatus.EXPIRED,
                        ApprovalStatus.CANCELLED,
                    }:
                        await self.ledger.transition(
                            prepared.call,
                            ToolCallStatus.DENIED,
                            error=f"approval {supplied.status.value}",
                        )
                        raise PolicyDenied(
                            PolicyDecision(
                                effect=PolicyEffect.DENY,
                                reason=f"operator {supplied.status.value} the request",
                                rule="approval_decision",
                            )
                        )
                    raise ApprovalRequired(prepared.approval)
                if not supplied.decided_by or supplied.decided_at is None:
                    raise ToolBrokerError(
                        "durable approvals require operator identity and decision time"
                    )
                invocation = self._apply_approved_edit(invocation, supplied)
                plugin = self.registry.get(invocation.tool_name)
                self._validate(
                    plugin.spec.input_schema, invocation.arguments, "edited input"
                )
                invocation = await self._canonicalize(invocation, plugin.spec, scope)
                # Any edit receives a fresh deterministic policy evaluation.
                if supplied.status == ApprovalStatus.EDITED:
                    edited = self.policy_engine.evaluate(
                        scope,
                        PolicyRequest(
                            tool_name=plugin.spec.name,
                            risk_class=plugin.spec.risk_class,
                            network_access=plugin.spec.network_access,
                            target=invocation.target,
                            port=invocation.port,
                            ports=_mapped_ports(plugin.spec, invocation.arguments),
                            resolved_ips=invocation.resolved_ips,
                            credential_class=invocation.credential_class,
                            action=plugin.spec.action,
                            cloud_transfer=plugin.spec.cloud_transfer,
                        ),
                    )
                    if edited.effect == PolicyEffect.DENY:
                        raise PolicyDenied(edited)
            plugin = self.registry.get(invocation.tool_name)
            running = await self.ledger.transition(
                prepared.call, ToolCallStatus.RUNNING
            )
            # Saved passwords named as {{credential:<name>}} reach only the
            # copy handed to the tool; the ledger, approvals, hooks and model
            # history keep the placeholder, and echoes are put back below.
            secrets: dict[str, str] = {}
            try:
                from .memory_runtime import managed_compute
                from .saved_credentials import saved_credentials_in, scrub_tool_result

                store = getattr(self.ledger, "store", None)
                if store is not None:
                    secrets = await saved_credentials_in(
                        store, None, invocation.arguments
                    )
                call = (
                    invocation.model_copy(
                        update={"arguments": substitute(invocation.arguments, secrets)}
                    )
                    if secrets
                    else invocation
                )
                with (
                    managed_compute(invocation.engagement_id, "tool", running.id),
                    substituted(secrets),
                ):
                    result = await plugin.execute(call, self.runner)
                result = scrub_tool_result(result, secrets)
                if not isinstance(plugin, AnalysisTool):
                    if self.evidence_recorder is None:
                        raise ToolBrokerError(
                            "executable tools require an immutable evidence recorder"
                        )
                    if result.parser_error is None and (
                        plugin.spec.parser
                        or plugin.spec.parser_contract
                        or result.output
                    ):
                        try:
                            self._validate(
                                plugin.spec.output_schema, result.output, "output"
                            )
                        except InvalidToolArguments as exc:  # diagnostic-expected: parser enrichment failures retain raw evidence
                            # Parsing is optional enrichment.  A schema problem
                            # must not erase a successful process execution or
                            # its raw evidence.
                            result = result.model_copy(
                                update={"parser_error": _bounded_execution_error(exc)}
                            )
                    result = await self.evidence_recorder.record(
                        running, invocation, plugin.spec, result
                    )
                else:
                    self._validate(plugin.spec.output_schema, result.output, "output")
            except asyncio.CancelledError as caught_error:
                record_caught_exception(
                    "runtime",
                    "runtime.tools.caught_failure_009",
                    "A handled runtime operation raised an exception.",
                    caught_error,
                    stage="tools",
                )
                partial = getattr(caught_error, "result", None)
                if isinstance(partial, ToolExecutionResult) and secrets:
                    from .saved_credentials import scrub_tool_result

                    partial = scrub_tool_result(partial, secrets)
                if (
                    isinstance(partial, ToolExecutionResult)
                    and self.evidence_recorder is not None
                ):
                    try:
                        recorded = await asyncio.shield(
                            self.evidence_recorder.record(
                                running, invocation, plugin.spec, partial
                            )
                        )
                    except Exception as exc:  # diagnostic-expected: persisted on the failed tool-call ledger state
                        await self.ledger.transition(
                            running,
                            ToolCallStatus.FAILED,
                            error=(
                                "artifact persistence failed during cancellation: "
                                + _bounded_execution_error(exc)
                            ),
                        )
                    else:
                        await self.ledger.transition(
                            running,
                            ToolCallStatus.CANCELLED,
                            result=(
                                recorded.receipt.as_model_result()
                                if recorded.receipt is not None
                                else recorded.output
                            ),
                            result_artifact_id=recorded.result_artifact_id,
                        )
                else:
                    await self.ledger.transition(running, ToolCallStatus.CANCELLED)
                raise
            except Exception as caught:
                scrubbed = _without_secrets(caught, secrets)
                record_caught_exception(
                    "runtime",
                    "runtime.tools.caught_failure_010",
                    "A handled runtime operation raised an exception.",
                    scrubbed,
                    stage="tools",
                )
                failed = await self.ledger.transition(
                    running, ToolCallStatus.FAILED, error=str(scrubbed)
                )
                await self._record_subagent_failure(failed, scrubbed)
                if scrubbed is caught:
                    raise
                raise scrubbed from None
            terminal_status = ToolCallStatus.COMPLETE
            terminal_error: str | None = None
            if result.receipt is not None and result.receipt.status in {
                ToolResultStatus.FAILED,
                ToolResultStatus.TIMED_OUT,
                ToolResultStatus.CANCELLED,
            }:
                terminal_status = ToolCallStatus.FAILED
                terminal_error = f"tool execution {result.receipt.status.value}"
            await self.ledger.transition(
                running,
                terminal_status,
                result=(
                    result.receipt.as_model_result()
                    if result.receipt is not None
                    else result.output
                ),
                error=terminal_error,
                result_artifact_id=result.result_artifact_id,
            )
            return result

    async def _canonicalize(
        self, invocation: ToolInvocation, spec: ToolSpec, scope: ScopePolicy
    ) -> ToolInvocation:
        workspace = (
            (await resolve_workspace(self.workspace_resolver, invocation.engagement_id))
            .expanduser()
            .resolve(strict=True)
        )
        supplied_workspace = invocation.workspace.expanduser().resolve(strict=False)
        if supplied_workspace != workspace:
            raise InvalidToolArguments(
                "tool workspace does not match the engagement-owned workspace"
            )
        arguments = dict(invocation.arguments)
        target: str | None = None
        if spec.target_argument:
            value = arguments.get(spec.target_argument)
            if not isinstance(value, str) or not value.strip():
                raise InvalidToolArguments(
                    "mapped tool target must be a non-empty string"
                )
            target = value.strip()
            if invocation.target and invocation.target.strip() != target:
                raise InvalidToolArguments(
                    "caller target does not match the tool's mapped target argument"
                )
        elif invocation.target is not None:
            raise InvalidToolArguments("this tool does not declare a target argument")

        ports = _mapped_ports(spec, arguments)
        port = ports[0] if len(ports) == 1 else None
        if invocation.port is not None and invocation.port not in ports:
            raise InvalidToolArguments(
                "caller port does not match the tool's mapped port argument"
            )
        for field in spec.path_arguments:
            values = arguments.get(field)
            paths = values if isinstance(values, list) else [values]
            container_paths: list[str] = []
            for value in paths:
                if not isinstance(value, str):
                    raise InvalidToolArguments(
                        f"mapped path argument {field!r} is invalid"
                    )
                candidate = Path(value)
                if not candidate.is_absolute():
                    candidate = workspace / candidate
                candidate = candidate.expanduser().resolve(strict=False)
                if candidate != workspace and workspace not in candidate.parents:
                    raise InvalidToolArguments(
                        f"mapped path argument {field!r} escapes the engagement workspace"
                    )
                if spec.filesystem_access == "read" and not candidate.exists():
                    raise InvalidToolArguments(
                        f"mapped path argument {field!r} does not exist"
                    )
                relative = candidate.relative_to(workspace)
                container_paths.append(
                    "/workspace"
                    if relative == Path(".")
                    else f"/workspace/{relative.as_posix()}"
                )
            arguments[field] = (
                container_paths if isinstance(values, list) else container_paths[0]
            )
        if invocation.credential_class and (
            invocation.credential_class not in spec.credential_classes
        ):
            raise InvalidToolArguments(
                "requested credential class is not declared by this tool"
            )

        resolved_ips: list[str] = []
        if target and not (scope.allow_all_targets or scope.bypass_permissions):
            host = _target_host(target)
            try:
                resolved_ips = [str(ipaddress.ip_address(host))]
            except ValueError as caught_error:
                record_caught_exception(
                    "runtime",
                    "runtime.tools.caught_failure_011",
                    "A handled runtime operation raised an exception.",
                    caught_error,
                    stage="tools",
                )
                resolved_ips = sorted(
                    {
                        str(ipaddress.ip_address(value))
                        for value in await self.dns_resolver(host)
                    }
                )
                if not resolved_ips and spec.network_access:
                    raise InvalidToolArguments("target hostname did not resolve")
        return invocation.model_copy(
            update={
                "workspace": workspace,
                "arguments": arguments,
                "target": target,
                "port": port,
                "resolved_ips": resolved_ips,
            }
        )

    @staticmethod
    def _validate(schema: dict[str, Any], value: Any, label: str) -> None:
        try:
            Draft202012Validator(schema).validate(value)
        except ValidationError as exc:
            record_caught_exception(
                "runtime",
                "runtime.tools.caught_failure_012",
                "A handled runtime operation raised an exception.",
                exc,
                stage="tools",
            )
            path = ".".join(str(part) for part in exc.absolute_path)
            where = f" at {path}" if path else ""
            raise InvalidToolArguments(
                f"invalid tool {label}{where}: {exc.message}"
            ) from exc

    @staticmethod
    def _apply_approved_edit(
        invocation: ToolInvocation, approval: Approval
    ) -> ToolInvocation:
        if approval.status != ApprovalStatus.EDITED:
            return invocation
        request = approval.exact_request
        if request.get("tool_name") != invocation.tool_name:
            raise ToolBrokerError("an approval edit cannot change the tool identity")
        arguments = request.get("arguments")
        if not isinstance(arguments, dict):
            raise ToolBrokerError("edited approval does not contain object arguments")
        return invocation.model_copy(update={"arguments": arguments})


def invocation_digest(invocation: ToolInvocation) -> str:
    """Stable identifier suitable for audit display and external approval cards."""

    payload = invocation.model_dump(mode="json", exclude={"id", "workspace"})
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _bounded_execution_error(exc: Exception) -> str:
    # Exception messages from optional/custom parsers are not trusted metadata:
    # they can echo the complete tool output (or secrets found in it).  Receipts
    # and persisted call summaries are model-facing, so retain only the failure
    # class here.  The full exception is still available to the internal
    # diagnostic logger at each call site.
    return f"{exc.__class__.__name__}: details withheld; inspect captured artifacts"


def _mapped_ports(spec: ToolSpec, arguments: dict[str, Any]) -> list[int]:
    if not spec.port_argument:
        return []
    value = arguments.get(spec.port_argument)
    values = value if isinstance(value, list) else [value]
    if not values or any(
        isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 65535
        for item in values
    ):
        raise InvalidToolArguments(
            "mapped port argument must contain valid TCP/UDP ports"
        )
    return sorted(set(values))


def _target_host(target: str) -> str:
    candidate = target.strip()
    if "://" in candidate:
        parsed = urlsplit(candidate)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise InvalidToolArguments(
                "mapped target must be an IP, hostname, or HTTP(S) URL"
            )
        return parsed.hostname.rstrip(".").lower()
    if candidate.startswith("[") and "]" in candidate:
        return candidate[1 : candidate.index("]")]
    if candidate.count(":") == 1 and candidate.rsplit(":", 1)[1].isdigit():
        candidate = candidate.rsplit(":", 1)[0]
    return candidate.rstrip(".").lower()


async def _resolve_addresses(host: str) -> list[str]:
    def resolve() -> list[str]:
        return [
            str(result[4][0])
            for result in socket.getaddrinfo(
                host,
                None,
                family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
            )
        ]

    try:
        return await asyncio.to_thread(resolve)
    except socket.gaierror as exc:
        record_caught_exception(
            "runtime",
            "runtime.tools.caught_failure_013",
            "A handled runtime operation raised an exception.",
            exc,
            stage="tools",
        )
        raise InvalidToolArguments(f"could not resolve mapped target {host!r}") from exc


__all__ = [
    "AnalysisTool",
    "AmbiguousToolState",
    "ApprovalRequired",
    "BudgetExhausted",
    "CapacityReached",
    "IdempotencyBehavior",
    "InvalidToolArguments",
    "PolicyDenied",
    "ProjectHookPolicyDenied",
    "PreparedToolCall",
    "StoreToolLedger",
    "ToolBroker",
    "ToolExecutionResult",
    "ToolInvocation",
    "ToolLimitReached",
    "ToolNotPermitted",
    "ToolPlugin",
    "ToolRegistry",
    "ToolSpec",
    "UnknownTool",
    "invocation_digest",
    "refused_before_execution",
]
