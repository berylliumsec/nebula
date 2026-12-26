"""Fixed model tools backed by :mod:`nebula.v3.automation_runtime`."""

from __future__ import annotations

from .stored_entities import decode_stored
from .async_utils import finish_cleanup, resolve_workspace

from copy import deepcopy

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from jsonschema import Draft202012Validator

from .agent_tooling import BrokeredToolSpecialist, ToolMissionSupervisor
from .browser_automation import BrowserAutomationService
from .browser_tools import (
    BrowserAutomationBroker,
    autonomous_browser_specs,
)
from .automation_runtime import (
    AutomationPolicyDenied,
    AutomationRuntimeManager,
    AutomationRuntimeUnavailable,
    CommandApprovalRequired,
    ProcessIORequest,
    RunCommandRequest,
)
from .context import default_output_tokens
from .diagnostics import record_caught_exception
from .domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    Artifact,
    CommandExecution,
    CommandExecutionStatus,
    Engagement,
    McpServerProfile,
    RiskClass,
    ScopePolicy,
    ToolCallStatus,
)
from .missions import MissionComponents, MissionConfigurationError
from .native_hooks import NativeHookBlocked, NativeHookError, run_project_tool_hooks
from .orchestration import SpecialistRole
from .providers import ModelProvider
from .storage import NebulaStore, StoreTransaction
from .tool_results import (
    ArtifactKind,
    ToolOutputPreview,
    ToolResultReceipt,
    ToolResultStatus,
    ToolTimingReceipt,
    ToolOutputService,
    WorkspaceOutputService,
    artifact_ref,
    artifact_views,
    command_output_preview,
    tool_output_read_description,
    tool_output_read_schema,
    tool_output_search_description,
    tool_output_search_schema,
)
from .research_results import ResearchResultService
from .tools import (
    AmbiguousToolState,
    ApprovalRequired,
    RETRIEVAL_TOOL_NAMES,
    retrieval_workspace,
    InvalidToolArguments,
    PolicyDenied,
    ProjectHookPolicyDenied,
    StoreToolLedger,
    ToolBrokerError,
    ToolExecutionResult,
    ToolInvocation,
    ToolSpec,
    ParallelismPolicy,
)
from .workspace_provenance import WorkspaceProvenanceService
from .policy import PolicyDecision, PolicyEffect


RUN_COMMAND_NAME = "run_command"
PROCESS_IO_NAME = "process_io"


def command_specs(
    binary_inventory: tuple[dict[str, str], ...] = (),
) -> dict[str, ToolSpec]:
    common_output = {"type": "object", "additionalProperties": True}
    inventory_names = ", ".join(
        item["name"]
        for item in binary_inventory[:200]
        if isinstance(item.get("name"), str)
    )
    inventory_prompt = (
        f" The pinned Kali inventory includes: {inventory_names}."
        if inventory_names
        else ""
    )
    specs = [
        ToolSpec(
            name=RUN_COMMAND_NAME,
            version="1",
            description=(
                "Run a Bash command in the session-scoped pinned automation container. "
                "Use ordinary PATH binaries such as rg, python3, git, or curl. "
                "Processes a finished command leaves running (nohup, setsid, &) "
                "may be stopped when the turn ends; use background=true for work a "
                "later turn reads with process_io." + inventory_prompt
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 200_000,
                    },
                    "cwd": {
                        "type": "string",
                        "default": ".",
                        "maxLength": 4_096,
                        "description": (
                            "Folder to run in, relative to the project workspace. "
                            "Omit it to use the workspace itself."
                        ),
                    },
                    "timeout_ms": {
                        "type": ["integer", "null"],
                        "minimum": 1_000,
                        "maximum": 86_400_000,
                    },
                    "background": {"type": "boolean", "default": False},
                    "network": {
                        "type": "string",
                        "enum": ["none", "project_scope"],
                        "default": "none",
                        "description": (
                            "Use project_scope only for a command that must reach "
                            "the network."
                        ),
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.WORKSPACE_WRITE,
            filesystem_access="workspace_write",
        ),
        ToolSpec(
            name=PROCESS_IO_NAME,
            version="1",
            description=(
                "Poll, write to, or terminate a process previously returned by "
                "run_command. This is stream I/O, not a full-screen PTY."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "process_id": {"type": "string", "minLength": 1, "maxLength": 200},
                    "action": {
                        "type": "string",
                        "enum": ["poll", "write", "terminate"],
                        "default": "poll",
                    },
                    "input": {"type": ["string", "null"], "maxLength": 1_048_576},
                    "max_bytes": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 32_768,
                        "default": 32_768,
                    },
                },
                "required": ["process_id"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.WORKSPACE_WRITE,
            filesystem_access="workspace_write",
        ),
        ToolSpec(
            name="tool_output.search",
            parallelism=ParallelismPolicy.SAFE_READ,
            description=tool_output_search_description(),
            input_schema=tool_output_search_schema(),
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
        ToolSpec(
            name="tool_output.read",
            parallelism=ParallelismPolicy.SAFE_READ,
            description=tool_output_read_description(),
            input_schema=tool_output_read_schema(),
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
        ToolSpec(
            name="research_result_catalog",
            parallelism=ParallelismPolicy.SAFE_READ,
            description="Legacy artifact listing for a durable research result. For a new result, call research_result_describe(handle), then research_result_query using its advertised collections and fields, and research_result_read on a returned match_id.",
            input_schema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string", "minLength": 1, "maxLength": 160},
                },
                "required": ["handle"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
        ToolSpec(
            name="research_result_search",
            parallelism=ParallelismPolicy.SAFE_READ,
            description="Legacy literal or typed-filter search. For Recon, Atlas, and simulation results, call research_result_describe(handle), then research_result_query with an advertised collection, fields, and links; read selected evidence with research_result_read.",
            input_schema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string", "minLength": 1, "maxLength": 160},
                    "text": {
                        "type": ["string", "null"],
                        "minLength": 1,
                        "maxLength": 4096,
                    },
                    "filters": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "cursor": {"type": ["string", "null"]},
                },
                "required": ["handle"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
        ToolSpec(
            name="research_result_read",
            parallelism=ParallelismPolicy.SAFE_READ,
            description="Read one hash-bound research result match. Use fields to select exact values; otherwise context_lines returns source context. Match IDs come from research_result_query or research_result_search.",
            input_schema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string", "minLength": 1, "maxLength": 160},
                    "match_id": {"type": "string", "minLength": 1, "maxLength": 100},
                    "context_lines": {"type": "integer", "minimum": 0, "maximum": 5},
                    "fields": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "maxItems": 32,
                    },
                },
                "required": ["handle", "match_id"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
        ToolSpec(
            name="research_result_describe",
            parallelism=ParallelismPolicy.SAFE_READ,
            description="Describe queryable collections, fields, relationships, counts, and coverage for one terminal research result. Start here with the handle from its completion receipt; then query only the collection and fields the task needs.",
            input_schema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string", "minLength": 1, "maxLength": 160},
                    "collection": {"type": "string", "minLength": 1},
                },
                "required": ["handle"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
        ToolSpec(
            name="research_result_query",
            parallelism=ParallelismPolicy.SAFE_READ,
            description="Query one terminal research result. First call research_result_describe(handle) and use its exact collection, fields, operators, and links. where predicates support only advertised eq/in operators; related_to follows one advertised link. Select only needed fields. If more matches exist, continue with the returned cursor. Zero matches prove absence only when coverage and index_status are complete.",
            input_schema={
                "type": "object",
                "properties": {
                    "handle": {"type": "string", "minLength": 1, "maxLength": 160},
                    "collection": {"type": "string", "minLength": 1},
                    "where": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "field": {"type": "string", "minLength": 1},
                                "op": {"type": "string", "enum": ["eq", "in"]},
                                "value": {},
                            },
                            "required": ["field", "op", "value"],
                            "additionalProperties": False,
                        },
                        "maxItems": 16,
                    },
                    "related_to": {
                        "type": "object",
                        "properties": {
                            "match_id": {"type": "string", "minLength": 1},
                            "relation": {"type": "string", "minLength": 1},
                            "direction": {
                                "type": "string",
                                "enum": ["outgoing", "incoming"],
                            },
                        },
                        "required": ["match_id", "relation", "direction"],
                        "additionalProperties": False,
                    },
                    "select": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "maxItems": 32,
                    },
                    "text": {"type": "string", "minLength": 1, "maxLength": 4096},
                    "cursor": {"type": ["string", "null"], "maxLength": 8192},
                },
                "required": ["handle", "collection"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
        ToolSpec(
            name="workspace.find",
            parallelism=ParallelismPolicy.SAFE_READ,
            description="Find workspace-relative file names by substring in a bounded project subtree.",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 200},
                    "path": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "after": {"type": ["string", "null"]},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
        ToolSpec(
            name="workspace.search",
            parallelism=ParallelismPolicy.SAFE_READ,
            description="Search an authorized project file or directory. Budget exhaustion preserves partial results with incomplete status and narrowing guidance.",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1, "maxLength": 512},
                    "path": {
                        "description": "Relative file or directory within the project; no symlinks or parent traversal. Generated directories are skipped recursively; select their explicit path to search them.",
                        "type": "string",
                    },
                    "mode": {"type": "string", "enum": ["literal", "regex"]},
                    "case_sensitive": {"type": "boolean"},
                    "context_lines": {"type": "integer", "minimum": 0, "maximum": 5},
                    "match_limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "cursor": {"type": ["string", "null"]},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
        ToolSpec(
            name="workspace.read",
            parallelism=ParallelismPolicy.SAFE_READ,
            description="Read a bounded redacted excerpt from a project file. line_offset starts inside a long starting_line; a search match and a continuation name it.",
            input_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "starting_line": {"type": "integer", "minimum": 1},
                    "line_offset": {"type": "integer", "minimum": 0},
                    "line_count": {"type": "integer", "minimum": 1, "maximum": 200},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            output_schema=common_output,
            risk_class=RiskClass.LOCAL_READ,
            budget_class="artifact_query",
        ),
    ]
    return {item.name: item for item in specs}


class AutomationBroker:
    """ToolBroker-compatible dispatcher for the two fixed runtime primitives."""

    def __init__(
        self,
        *,
        manager: AutomationRuntimeManager,
        store: NebulaStore,
        output_service: ToolOutputService,
        execution_mode: Literal["docker", "host"] = "docker",
    ) -> None:
        self.manager = manager
        self.store = store
        self.output_service = output_service
        self.execution_mode = execution_mode
        self.specs = command_specs(
            manager.binary_inventory if execution_mode == "docker" else ()
        )
        if execution_mode == "host":
            command = self.specs[RUN_COMMAND_NAME]
            schema = deepcopy(command.input_schema)
            schema["properties"]["network"] = {
                "type": "string",
                "enum": ["host", "none", "project_scope"],
                "default": "host",
                "description": "Host OS networking applies to every host command; Docker network isolation is unavailable.",
            }
            self.specs[RUN_COMMAND_NAME] = command.model_copy(
                update={
                    "description": "Run Bash directly on the Nebula host as Core's OS user. The default cwd is the linked project folder. Absolute paths and other host folders or mounted devices are accessible subject to OS permissions. Host OS networking applies; container VPN and egress isolation do not. Use this tool for host paths outside the project.",
                    "input_schema": schema,
                }
            )
        self.ledger = StoreToolLedger(store)

    async def _hook_payload(
        self,
        invocation: ToolInvocation,
        call_id: str,
        *,
        status: str | None = None,
        exit_code: int | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "tool_name": invocation.tool_name,
            "tool_call_id": call_id,
            "arguments": invocation.arguments,
            "workspace_path": str(invocation.workspace.resolve()),
            "origin": invocation.origin.value,
            "requested_by": invocation.requested_by,
            "execution_mode": self.execution_mode,
            **({"status": status} if status is not None else {}),
            **({"exit_code": exit_code} if exit_code is not None else {}),
            **({"error": error[:1_000]} if error else {}),
        }
        if (
            invocation.tool_name == PROCESS_IO_NAME
            and invocation.arguments.get("action") == "write"
        ):
            process_id = invocation.arguments.get("process_id")
            if isinstance(process_id, str):
                owner_id = (
                    invocation.runtime_session_id
                    or invocation.chat_session_id
                    or invocation.run_id
                )
                process_context = await self.manager.native_hook_process_context(
                    process_id,
                    engagement_id=invocation.engagement_id,
                    owner_id=owner_id,
                )
                if process_context is not None:
                    payload["process_context"] = process_context
        return payload

    async def _run_tool_hooks(
        self,
        invocation: ToolInvocation,
        call_id: str,
        event_name: Literal["tool.before", "tool.after"],
        *,
        status: str | None = None,
        exit_code: int | None = None,
        error: str | None = None,
    ) -> None:
        owner_kind = invocation.runtime_session_kind or (
            "chat" if invocation.origin.value == "chat" else "mission"
        )
        owner_id = (
            invocation.runtime_session_id
            or invocation.chat_session_id
            or invocation.run_id
        )
        await run_project_tool_hooks(
            self.store,
            invocation.workspace,
            engagement_id=invocation.engagement_id,
            event_name=event_name,
            payload=(
                await self._hook_payload(
                    invocation,
                    call_id,
                    status=status,
                    exit_code=exit_code,
                    error=error,
                )
            ),
            owner_kind=owner_kind,
            owner_id=owner_id,
            chat_session_id=invocation.chat_session_id,
            chat_turn_id=invocation.chat_turn_id,
            enforce_blocking=event_name == "tool.before",
        )

    async def _audit_tool_outcome(
        self,
        invocation: ToolInvocation,
        call_id: str,
        *,
        status: str,
        exit_code: int | None = None,
        error: str | None = None,
    ) -> None:
        try:
            await self._run_tool_hooks(
                invocation,
                call_id,
                "tool.after",
                status=status,
                exit_code=exit_code,
                error=error,
            )
        except Exception as exc:
            # The command effect already happened. Preserve its primary result;
            # the durable hook attempt (when one started) and this diagnostic
            # make the audit failure visible without pretending it prevented it.
            record_caught_exception(
                "executions",
                "automation.tool_after_hook_failed",
                "A project after-tool hook did not complete.",
                exc,
                stage="tool.after",
                metadata={
                    "project_id": invocation.engagement_id,
                    "tool_call_id": call_id,
                },
            )

    async def execute(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
        *,
        approval: Approval | None = None,
    ) -> ToolExecutionResult:
        del scope
        try:
            spec = self.specs[invocation.tool_name]
        except KeyError as exc:
            raise InvalidToolArguments(
                f"unknown automation capability: {invocation.tool_name}"
            ) from exc
        call = await self.ledger.reserve(invocation, spec)
        errors = sorted(
            Draft202012Validator(spec.input_schema).iter_errors(invocation.arguments),
            key=lambda item: list(item.path),
        )
        if errors or (
            invocation.tool_name == "tool_output.read"
            and isinstance(invocation.arguments.get("artifact_id"), str)
            and re.fullmatch(r"[0-9a-fA-F]{64}", invocation.arguments["artifact_id"])
        ):
            error = InvalidToolArguments(
                "artifact_id is a SHA-256 digest; use the artifact ID from an authorized receipt"
                if not errors
                else errors[0].message
            )
            if errors:
                error.__cause__ = errors[0]
            setattr(error, "_nebula_before_execution", True)
            if call.status == ToolCallStatus.PROPOSED:
                await self.ledger.transition(
                    call, ToolCallStatus.FAILED, error=str(error)
                )
            raise error
        retrieval = invocation.tool_name in RETRIEVAL_TOOL_NAMES
        if call.status == ToolCallStatus.COMPLETE and isinstance(call.result, dict):
            if retrieval:
                return ToolExecutionResult(output=call.result)
            receipt = ToolResultReceipt.model_validate(call.result)
            return ToolExecutionResult(
                output=receipt.as_model_result(), receipt=receipt
            )
        if retrieval:
            running = await self.ledger.transition(call, ToolCallStatus.RUNNING)
            try:
                output = await self._retrieve(invocation)
            except Exception as exc:
                await self.ledger.transition(
                    running, ToolCallStatus.FAILED, error=str(exc)
                )
                raise
            await self.ledger.transition(
                running, ToolCallStatus.COMPLETE, result=output
            )
            return ToolExecutionResult(output=output)
        if call.status not in {
            ToolCallStatus.PROPOSED,
            ToolCallStatus.WAITING_APPROVAL,
        }:
            # This ledger slot already started, or ended without a receipt, so
            # its effect is unknown. Running the identical invocation again
            # could repeat the command; the caller must issue a new request.
            raise AmbiguousToolState(
                f"tool call {call.id} is {call.status.value}; create an "
                "explicit new retry request"
            )
        try:
            return await self._execute_observed(invocation, call, approval)
        finally:
            # Cancelled, denied, failed or parked for approval: the call runs
            # nothing now, so it must not keep a workspace observation open.
            await finish_cleanup(self._settle_observation(invocation, call.id))

    async def _settle_observation(
        self, invocation: ToolInvocation, call_id: str
    ) -> None:
        try:
            await WorkspaceProvenanceService(self.store).settle(
                invocation.workspace,
                engagement_id=invocation.engagement_id,
                scope_kind="tool",
                scope_id=call_id,
            )
        except Exception as exc:
            record_caught_exception(
                "executions",
                "automation.workspace_provenance.unsettled",
                "An ended tool's workspace observation could not be closed; the next Core start closes it.",
                exc,
                stage="workspace-provenance",
                metadata={
                    "project_id": invocation.engagement_id,
                    "tool_call_id": call_id,
                },
            )

    async def _restart_observation(
        self, invocation: ToolInvocation, call_id: str
    ) -> None:
        """Observe an approved call from now, not from before its approval."""

        try:
            await WorkspaceProvenanceService(self.store).restart(
                invocation.workspace,
                engagement_id=invocation.engagement_id,
                scope_kind="tool",
                scope_id=call_id,
            )
        except Exception as exc:
            record_caught_exception(
                "executions",
                "automation.workspace_provenance.restart_failed",
                "Workspace provenance could not be captured for an approved tool call.",
                exc,
                stage="workspace-provenance",
                metadata={
                    "project_id": invocation.engagement_id,
                    "tool_call_id": call_id,
                },
            )

    async def _execute_observed(
        self, invocation: ToolInvocation, call: Any, approval: Approval | None
    ) -> ToolExecutionResult:
        resumed = call.status == ToolCallStatus.WAITING_APPROVAL
        if resumed:
            approval = await self._waiting_call_approval(call, approval)
        if call.status == ToolCallStatus.PROPOSED:
            try:
                await self._run_tool_hooks(invocation, call.id, "tool.before")
            except NativeHookBlocked as exc:
                await self.ledger.transition(
                    call, ToolCallStatus.DENIED, error=str(exc)
                )
                raise ProjectHookPolicyDenied(
                    PolicyDecision(
                        effect=PolicyEffect.DENY,
                        reason=str(exc),
                        rule="project_native_hook",
                    ),
                    hook_id=exc.execution.hook_id,
                    stdout=exc.execution.stdout,
                    stderr=exc.execution.stderr,
                    route_to=exc.route_to,
                ) from exc
            except (NativeHookError, OSError) as exc:
                await self.ledger.transition(
                    call, ToolCallStatus.DENIED, error=str(exc)
                )
                raise PolicyDenied(
                    PolicyDecision(
                        effect=PolicyEffect.DENY,
                        reason=str(exc),
                        rule="project_native_hook",
                    )
                ) from exc
        running = await self.ledger.transition(call, ToolCallStatus.RUNNING)
        if resumed:
            await self._restart_observation(invocation, call.id)
        owner_kind = invocation.runtime_session_kind or (
            "chat" if invocation.origin.value == "chat" else "mission"
        )
        owner_id = (
            invocation.runtime_session_id
            or invocation.chat_session_id
            or invocation.run_id
        )
        try:
            if invocation.tool_name == RUN_COMMAND_NAME:
                result = await self.manager.run_command(
                    engagement_id=invocation.engagement_id,
                    owner_kind=owner_kind,
                    owner_id=owner_id,
                    request=RunCommandRequest.model_validate(invocation.arguments),
                    approval=approval,
                    requested_by=invocation.requested_by,
                    tool_call_id=call.id,
                    chat_session_id=invocation.chat_session_id,
                    chat_turn_id=invocation.chat_turn_id,
                    chat_origin=invocation.origin.value == "chat",
                    expected_execution_mode=self.execution_mode,
                )
            else:
                arguments = dict(invocation.arguments)
                process_id = str(arguments.pop("process_id"))
                result = await self.manager.process_io(
                    process_id,
                    ProcessIORequest.model_validate(arguments),
                    engagement_id=invocation.engagement_id,
                    owner_id=owner_id,
                )
        except CommandApprovalRequired as exc:
            # Bind the card to this ledger slot and, for a Mission, to the
            # task that must consume it, as ToolBroker approvals are bound.
            links: dict[str, Any] = {}
            if exc.approval.tool_call_id is None:
                links["tool_call_id"] = call.id
            if exc.approval.task_id is None and invocation.task_id is not None:
                links["task_id"] = invocation.task_id
            updated = (
                (
                    await self.store.update(
                        Approval,
                        exc.approval.id,
                        links,
                        expected_revision=exc.approval.revision,
                    )
                )
                if links
                else exc.approval
            )
            await self.ledger.transition(
                running,
                ToolCallStatus.WAITING_APPROVAL,
                approval_id=updated.id,
            )
            raise ApprovalRequired(updated) from exc
        except AutomationPolicyDenied as exc:
            await self.ledger.transition(running, ToolCallStatus.DENIED, error=str(exc))
            await self._audit_tool_outcome(
                invocation, call.id, status="denied", error=str(exc)
            )
            raise PolicyDenied(
                PolicyDecision(
                    effect=PolicyEffect.DENY,
                    reason=str(exc),
                    rule="automation_boundary",
                )
            ) from exc
        except Exception as exc:
            await self.ledger.transition(running, ToolCallStatus.FAILED, error=str(exc))
            await self._audit_tool_outcome(
                invocation, call.id, status="failed", error=str(exc)
            )
            raise
        receipt = await self._receipt(call.id, invocation.tool_name, result)
        waiting_callback = bool(result.results_url and result.results_api_key)
        if waiting_callback:
            # The key reaches only the process, as NEBULA_RESULTS_KEY. The
            # receipt is durable and model-visible, so it never carries it.
            receipt = receipt.model_copy(
                update={
                    "results_url": result.results_url,
                    "incomplete": True,
                    "next_actions": ["process_io"],
                    "warnings": [
                        *receipt.warnings,
                        "The command POSTs its results to NEBULA_RESULTS_URL with "
                        "the X-Nebula-Api-Key header set to NEBULA_RESULTS_KEY "
                        "when the work finishes.",
                    ],
                }
            )
        await self._audit_tool_outcome(
            invocation,
            call.id,
            status="waiting_callback" if waiting_callback else receipt.status.value,
            exit_code=result.exit_code,
        )
        await self.ledger.transition(
            running,
            ToolCallStatus.RUNNING if waiting_callback else ToolCallStatus.COMPLETE,
            result=receipt.as_model_result(),
        )
        return ToolExecutionResult(
            output=receipt.as_model_result(),
            artifacts=[item.model_dump(mode="json") for item in receipt.artifacts],
            exit_code=result.exit_code,
            receipt=receipt,
        )

    async def _waiting_call_approval(
        self, call: Any, supplied: Approval | None
    ) -> Approval:
        """The durable decision a call parked for approval may continue with.

        Only the approval linked to this ledger slot can release it. Re-entry
        without a decision in hand reuses that card instead of asking the
        operator a second time for the same invocation.
        """

        if not call.approval_id:
            raise AmbiguousToolState(
                f"tool call {call.id} is waiting for an approval it does not name"
            )
        if supplied is not None and supplied.id != call.approval_id:
            raise ToolBrokerError("approval does not belong to this tool call")
        durable = await self.ledger.get_approval(call.approval_id)
        if durable.status == ApprovalStatus.PENDING:
            raise ApprovalRequired(durable)
        return durable

    async def _retrieve(self, invocation: ToolInvocation) -> dict[str, Any]:
        if invocation.tool_name.startswith("research_result_"):
            return ResearchResultService().query(
                invocation.tool_name.removeprefix("research_result_"),
                invocation.arguments,
            )
        if invocation.tool_name == "tool_output.search":
            return await self.output_service.search(
                engagement_id=invocation.engagement_id,
                owner_id=invocation.run_id,
                **invocation.arguments,
            )
        if invocation.tool_name == "tool_output.read":
            return await self.output_service.read(
                engagement_id=invocation.engagement_id,
                owner_id=invocation.run_id,
                **invocation.arguments,
            )
        workspace = WorkspaceOutputService(retrieval_workspace(invocation))
        if invocation.tool_name == "workspace.find":
            return workspace.find(**invocation.arguments)
        if invocation.tool_name == "workspace.search":
            return workspace.search(**invocation.arguments)
        return workspace.read(**invocation.arguments)

    async def _receipt(self, call_id: str, name: str, result: Any) -> ToolResultReceipt:
        execution = await self.store.get(CommandExecution, result.execution_id)
        source_call_id = execution.metadata.get("tool_call_id")
        receipt_call_id = (
            source_call_id
            if name == PROCESS_IO_NAME and isinstance(source_call_id, str)
            else call_id
        )
        refs = []
        stream_artifacts = []
        artifact_streams: tuple[tuple[str | None, ArtifactKind], ...] = (
            (execution.stdout_artifact_id, "stdout"),
            (execution.stderr_artifact_id, "stderr"),
        )
        for identifier, kind in artifact_streams:
            if identifier is None:
                continue
            artifact = await self.store.get(Artifact, identifier)
            ref = artifact_ref(
                artifact,
                kind=kind,
                observed_byte_count=(
                    execution.observed_stdout_bytes
                    if kind == "stdout"
                    else execution.observed_stderr_bytes
                ),
                truncated=(
                    execution.stdout_truncated
                    if kind == "stdout"
                    else execution.stderr_truncated
                ),
                views=(
                    []
                    if execution.status == CommandExecutionStatus.RUNNING
                    else await asyncio.to_thread(
                        artifact_views, self.output_service.artifact_store, artifact
                    )
                ),
            )
            refs.append(ref)
            stream_artifacts.append((artifact, ref))
        failed = execution.status in {
            CommandExecutionStatus.FAILED,
            CommandExecutionStatus.TIMED_OUT,
            CommandExecutionStatus.CANCELLED,
            CommandExecutionStatus.INTERRUPTED,
        }
        status = (
            ToolResultStatus.TIMED_OUT
            if execution.status == CommandExecutionStatus.TIMED_OUT
            else ToolResultStatus.CANCELLED
            if execution.status
            in {CommandExecutionStatus.CANCELLED, CommandExecutionStatus.INTERRUPTED}
            else ToolResultStatus.FAILED
            if failed
            else ToolResultStatus.COMPLETED
        )
        running = execution.status == CommandExecutionStatus.RUNNING
        unreadable = False
        if execution.exit_code and execution.stderr_artifact_id:
            artifact = await self.store.get(Artifact, execution.stderr_artifact_id)
            try:
                with self.output_service.artifact_store.open(artifact) as stream:
                    unreadable = b"permission denied" in stream.read(64 * 1024).lower()
            except OSError:
                # diagnostic-expected: optional error hint; the original failed receipt remains visible.
                pass  # The original receipt and artifact reference remain authoritative.

        def build(preview: list[ToolOutputPreview]) -> ToolResultReceipt:
            complete = bool(preview) and not any(item.partial for item in preview)
            return ToolResultReceipt(
                tool_call_id=receipt_call_id,
                tool_name=name,
                tool_version="1",
                process_id=execution.process_id,
                status=status,
                exit_code=execution.exit_code,
                summary=(
                    "Command failed: some files were unreadable. Partial output is preserved. Use workspace.search for project-file inspection; the container user may differ from the linked folder owner."
                    if unreadable
                    else f"Process is running with id {execution.process_id}"
                    if running
                    else f"Command finished with status {execution.status.value}"
                ),
                timing=ToolTimingReceipt(
                    started_at=execution.started_at.isoformat(),
                    completed_at=(
                        execution.completed_at.isoformat()
                        if execution.completed_at is not None
                        else None
                    ),
                ),
                artifacts=refs,
                output_preview=preview,
                truncated=execution.stdout_truncated or execution.stderr_truncated,
                incomplete=running or unreadable,
                warnings=(
                    ["Process output is available through artifact tools."]
                    if refs and not complete
                    else []
                ),
                next_actions=(
                    [PROCESS_IO_NAME]
                    if running
                    else []
                    if complete
                    else ["tool_output.search", "tool_output.read"]
                ),
            )

        if running:
            return build([])
        preview = await asyncio.to_thread(
            command_output_preview,
            self.output_service.artifact_store,
            stream_artifacts,
            lambda candidate: build(candidate).as_model_result(),
        )
        return build(preview)


class CompositeBroker:
    def __init__(self, brokers: Mapping[str, Any]) -> None:
        self.brokers = dict(brokers)

    async def execute(
        self,
        invocation: ToolInvocation,
        scope: ScopePolicy,
        *,
        approval: Approval | None = None,
    ) -> ToolExecutionResult:
        try:
            broker = self.brokers[invocation.tool_name]
        except KeyError as exc:
            raise InvalidToolArguments(
                f"unknown capability: {invocation.tool_name}"
            ) from exc
        return await broker.execute(invocation, scope, approval=approval)


@dataclass(frozen=True)
class AutomationToolComponents:
    broker: Any
    scope: ScopePolicy
    workspace: Any
    specs: Mapping[str, ToolSpec]
    runtime_digest: str


class AutomationToolPlatform:
    def __init__(
        self,
        *,
        manager: AutomationRuntimeManager,
        store: NebulaStore,
        artifact_store: Any,
        workspace_resolver: Any,
        mcp_platform: Any | None = None,
        browser_automation: BrowserAutomationService | None = None,
    ) -> None:
        self.manager = manager
        self.store = store
        self.artifact_store = artifact_store
        self.workspace_resolver = workspace_resolver
        self.mcp_platform = mcp_platform
        self.browser_automation = browser_automation

    async def project_execution_mode(
        self, engagement_id: str, *, transaction: StoreTransaction | None = None
    ) -> Literal["docker", "host"]:
        return (
            await self.manager.project_policy(engagement_id, transaction=transaction)
        ).execution_mode

    async def command_runtime_unavailable_detail(
        self, engagement_id: str, error: BaseException | None = None
    ) -> str:
        """Operator-facing text for a session that has no command tools.

        It names what is missing and the two ways to fix it, so a chat or
        goal that cannot run commands says so instead of failing silently.
        """

        reason = ""
        try:
            reason = (
                (await self.manager.runtime_info(engagement_id=engagement_id)).detail
                or ""
            ).strip()
        except Exception as exc:
            # The admission error below still explains the missing runtime.
            record_caught_exception(
                "executions",
                "automation.command_runtime_detail_unavailable",
                "Could not read the command runtime state for an unavailable-commands notice.",
                exc,
                stage="runtime.detail",
                metadata={"project_id": engagement_id},
            )
        if not reason and error is not None:
            reason = str(error).strip()
        reason = (reason or "the command runtime is not prepared").rstrip(".")
        return (
            "Command tools (run_command, process_io) are unavailable in this "
            f"session: {reason}. Prepare the runtime in Settings > Automation "
            "runtime, or switch this project to Host mode in Project policy, "
            "then send the next message."
        )

    async def chat_components(
        self,
        *,
        engagement_id: str,
        extra_components: Any | None = None,
    ) -> AutomationToolComponents:
        runtime_digest = await self.manager.project_runtime_digest(engagement_id)
        if not runtime_digest:
            raise AutomationRuntimeUnavailable(
                "prepare the existing Kali headless runtime before enabling commands"
            )
        engagement = await self.store.get(Engagement, engagement_id)
        scope = (
            (await self.store.get(ScopePolicy, engagement.scope_policy_id))
            if engagement.scope_policy_id is not None
            else ScopePolicy(id=f"scope:{engagement.id}", engagement_id=engagement.id)
        )
        from .execution_policy import effective_scope

        scope = await effective_scope(self.store, engagement_id, scope)
        broker = AutomationBroker(
            manager=self.manager,
            store=self.store,
            output_service=ToolOutputService(self.store, self.artifact_store),
            execution_mode=(await self.project_execution_mode(engagement_id)),
        )
        specs = dict(broker.specs)
        selected: Any = broker
        if extra_components is not None:
            duplicates = set(specs).intersection(extra_components.specs)
            action_duplicates = {
                name
                for name in duplicates
                if specs[name].budget_class != "artifact_query"
            }
            if action_duplicates:
                raise ValueError(
                    f"duplicate fixed/MCP capabilities: {sorted(duplicates)}"
                )
            specs.update(
                {
                    name: spec
                    for name, spec in extra_components.specs.items()
                    if name not in duplicates
                }
            )
            selected = CompositeBroker(
                {
                    **{name: broker for name in broker.specs},
                    **{
                        name: extra_components.broker
                        for name in extra_components.specs
                        if name not in duplicates
                    },
                }
            )
        return AutomationToolComponents(
            broker=selected,
            scope=scope,
            workspace=(await resolve_workspace(self.workspace_resolver, engagement_id)),
            specs=specs,
            runtime_digest=runtime_digest,
        )

    async def mission_components(
        self, run: AgentRun, provider: ModelProvider
    ) -> MissionComponents:
        selected = run.metadata.get("tool_names")
        if not isinstance(selected, list) or not selected:
            raise MissionConfigurationError(
                "command mission has no runtime capabilities"
            )
        browser_only = bool(
            self.browser_automation is not None
            and run.metadata.get("browser_autonomy")
            and not any(
                name in {RUN_COMMAND_NAME, PROCESS_IO_NAME}
                for name in run.metadata.get("command_tool_names", [])
            )
            and not run.runtime_snapshot.get("mcp_snapshot")
        )
        if browser_only:
            assert self.browser_automation is not None
            engagement = await self.store.get(Engagement, run.engagement_id)
            if not engagement.scope_policy_id:
                raise MissionConfigurationError(
                    "browser missions require an engagement scope policy"
                )
            browser_scope = await self.store.get(
                ScopePolicy, engagement.scope_policy_id
            )
            if browser_scope.engagement_id != engagement.id:
                raise MissionConfigurationError(
                    "engagement scope policy ownership is inconsistent"
                )
            from .execution_policy import effective_scope

            browser_scope = await effective_scope(
                self.store, engagement.id, browser_scope
            )
            browser_specs = autonomous_browser_specs()
            components = AutomationToolComponents(
                broker=BrowserAutomationBroker(self.store, self.browser_automation),
                scope=browser_scope,
                workspace=(
                    await resolve_workspace(self.workspace_resolver, run.engagement_id)
                ),
                specs=browser_specs,
                runtime_digest="browser-native-v1",
            )
        else:
            extra_components = None
            if run.runtime_snapshot.get("mcp_snapshot"):
                if self.mcp_platform is None:
                    raise MissionConfigurationError(
                        "mission MCP runtime is unavailable"
                    )
                try:
                    mcp_profiles = tuple(
                        decode_stored(McpServerProfile, item)
                        for item in run.runtime_snapshot.get("mcp_snapshot", [])
                    )
                    extra_components = await self.mcp_platform.chat_components(
                        engagement_id=run.engagement_id,
                        turn_id=run.id,
                        provider=provider,
                        model=run.supervisor_model or "",
                        mcp_profiles=mcp_profiles,
                        include_oci=False,
                        allow_empty=True,
                    )
                except Exception as exc:
                    raise MissionConfigurationError(str(exc)) from exc
            if self.browser_automation is not None and run.metadata.get(
                "browser_autonomy"
            ):
                browser_specs = autonomous_browser_specs()
                browser_broker = BrowserAutomationBroker(
                    self.store, self.browser_automation
                )
                browser_scope = (
                    await self.chat_components(engagement_id=run.engagement_id)
                ).scope
                browser_workspace = await resolve_workspace(
                    self.workspace_resolver, run.engagement_id
                )
                browser_components = AutomationToolComponents(
                    broker=browser_broker,
                    scope=browser_scope,
                    workspace=browser_workspace,
                    specs=browser_specs,
                    runtime_digest="browser-native-v1",
                )
                if extra_components is None:
                    extra_components = browser_components
                else:
                    duplicate_names = set(extra_components.specs).intersection(
                        browser_specs
                    )
                    if duplicate_names:
                        raise MissionConfigurationError(
                            f"duplicate browser capabilities: {sorted(duplicate_names)}"
                        )
                    extra_components = AutomationToolComponents(
                        broker=CompositeBroker(
                            {
                                **{
                                    name: extra_components.broker
                                    for name in extra_components.specs
                                },
                                **{name: browser_broker for name in browser_specs},
                            }
                        ),
                        scope=extra_components.scope,
                        workspace=extra_components.workspace,
                        specs={**extra_components.specs, **browser_specs},
                        runtime_digest=f"{extra_components.runtime_digest}+browser-native-v1",
                    )
            components = await self.chat_components(
                engagement_id=run.engagement_id,
                extra_components=extra_components,
            )
        runtime_digest = (
            "browser-native-v1" if browser_only else components.runtime_digest
        )
        snapshot = {
            "automation_runtime_digest": runtime_digest,
            **(
                {
                    "automation_policy_revision": (
                        await self.manager.project_policy(run.engagement_id)
                    ).revision,
                }
                if not browser_only
                else {}
            ),
            "scope_policy_revision": components.scope.revision,
        }
        frozen = {
            key: run.runtime_snapshot.get(key)
            for key in snapshot
            if run.runtime_snapshot.get(key) is not None
        }
        if frozen and frozen != snapshot:
            raise MissionConfigurationError(
                "automation runtime or project policy changed before execution"
            )
        run.runtime_snapshot.update(snapshot)
        unknown = sorted(set(selected) - components.specs.keys())
        if unknown:
            raise MissionConfigurationError(
                f"frozen command capabilities are unavailable: {unknown}"
            )
        action_specs = {name: components.specs[name] for name in selected}
        specialist_specs = {
            name: spec
            for name, spec in components.specs.items()
            if name in action_specs or spec.budget_class == "artifact_query"
        }
        specialist = BrokeredToolSpecialist(
            provider,
            role=SpecialistRole.NETWORK_SERVICE,
            broker=components.broker,
            scope=components.scope,
            workspace=components.workspace,
            specs=specialist_specs,
            model=run.supervisor_model,
            max_output_tokens=(
                await default_output_tokens(
                    self.store,
                    run.supervisor_provider_id,
                    run.supervisor_model or provider.config.default_model,
                    token_budget=run.budget.max_tokens,
                )
            ),
            store=self.store,
        )
        return MissionComponents(
            supervisor=ToolMissionSupervisor(action_specs),
            specialists={SpecialistRole.NETWORK_SERVICE: specialist},
            context={
                "tool_names": selected,
                "runtime_digest": runtime_digest,
                "scope_summary": json.dumps(
                    {
                        "allow_all_targets": components.scope.allow_all_targets,
                        "cidrs": components.scope.allowed_cidrs,
                        "domains": components.scope.allowed_domains,
                        "ports": components.scope.allowed_ports,
                    },
                    sort_keys=True,
                ),
            },
        )


__all__ = [
    "AutomationBroker",
    "AutomationToolComponents",
    "AutomationToolPlatform",
    "CompositeBroker",
    "PROCESS_IO_NAME",
    "RUN_COMMAND_NAME",
    "command_specs",
]
