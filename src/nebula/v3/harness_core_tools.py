"""Shared Core brokers exposed through a managed harness's authenticated gateway.

Vendor-native tools stay at the adapter boundary. These capabilities use the
same implementations, invocation ownership and policy as provider-chat tools.
"""

from __future__ import annotations

from .stored_entities import decode_stored
from .async_utils import resolve_workspace

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from .automation_tools import command_specs
from .browser_tools import BrowserToolPlatform, combine_tool_components
from .butler_reporting_tools import report_components
from .chat_goal_tools import (
    goal_completion_components,
    scheduled_check_components,
    scheduled_check_goal,
)
from .chat_subagents import (
    SUBAGENT_GOAL_KEY,
    SUBAGENT_GOAL_TOOL_NAME,
    SubagentWaitPending,
    is_subagent_session,
    subagent_child_components,
)
from .domain import (
    ChatSession,
    ChatTurn,
    Engagement,
    HarnessKind,
    HarnessProfile,
    McpServerProfile,
    ScopePolicy,
    SshEnvironment,
    BrowserSession,
    ToolCall,
    ToolCallOrigin,
    ToolCallStatus,
)
from .mcp import gateway_call_digest
from .research_results import ResearchResultService
from .storage import revise_latest
from .runtime_platform import (
    RuntimeToolComponents,
    conversation_search_components,
    notes_components,
)
from .sandbox import AnalysisOnlyRunner
from .policy import PolicyEngine
from .skill_catalog import SkillSnapshot, skill_resource_components
from .harness_tool_deferral import (
    attached_servers_on_demand,
    catalog_directory,
    core_tool_deferred,
    runtime_tool_deferred,
)
from .tool_catalog import catalog_components
from .tools import (
    ApprovalRequired,
    AmbiguousToolState,
    InvocationAnalysisTool,
    StoreToolLedger,
    ToolBroker,
    ToolInvocation,
    ToolRegistry,
    ToolExecutionResult,
    ToolNotPermitted,
    InvalidToolArguments,
)
from .tool_results import MAX_EXCERPT_BYTES, serialize_model_result


async def core_components(
    runtime: Any, session: Any, harness_turn: Any
) -> RuntimeToolComponents | None:
    components = await _core_components(runtime, session, harness_turn)
    if components is not None and SUBAGENT_GOAL_TOOL_NAME in components.specs:
        return components
    if not harness_turn.chat_turn_id or runtime.provider_subagents is None:
        return components
    # A subagent must be able to declare its goal's outcome even where it gets
    # no other Core tool (Butler's own children, or a harness project data may
    # not reach). The call reads no project data.
    turn = await runtime.store.get(ChatTurn, harness_turn.chat_turn_id)
    chat = await runtime.store.get(ChatSession, turn.session_id)
    if not is_subagent_session(chat) or not chat.metadata.get(SUBAGENT_GOAL_KEY):
        return components
    child = subagent_child_components(
        runtime.provider_subagents,
        engagement_id=turn.engagement_id,
        workspace=await resolve_workspace(
            runtime.workspace_resolver, turn.engagement_id
        ),
        goal=True,
    )
    child = replace(
        child, specs={SUBAGENT_GOAL_TOOL_NAME: child.specs[SUBAGENT_GOAL_TOOL_NAME]}
    )
    return child if components is None else combine_tool_components(components, child)


async def _core_components(
    runtime: Any, session: Any, harness_turn: Any
) -> RuntimeToolComponents | None:
    if not harness_turn.chat_turn_id or session.metadata.get("analysis_only"):
        return None
    store = runtime.store
    if session.metadata.get("control_assistant"):
        # Butler works through nebula.capabilities. Completing its own
        # scheduled check is the one Core tool it needs; the call reads no
        # project data, so the sharing checks below do not apply.
        check_turn = await store.get(ChatTurn, harness_turn.chat_turn_id)
        if not await scheduled_check_goal(store, check_turn):
            return None
        return scheduled_check_components(
            store,
            engagement_id=check_turn.engagement_id,
            workspace=await resolve_workspace(
                runtime.workspace_resolver, check_turn.engagement_id
            ),
        )
    profile = await store.get(HarnessProfile, session.harness_profile_id)
    if not profile.privacy.local_only and not profile.privacy.permits_sensitive_data:
        return None
    turn = await store.get(ChatTurn, harness_turn.chat_turn_id)
    from .chat_snapshot_parts import resolve_request_snapshot

    # The MCP catalog snapshot is kept in a snapshot part on newer turns.
    snapshot = await resolve_request_snapshot(
        store, turn.request_snapshot, session_id=turn.session_id
    )
    if not profile.privacy.local_only and not snapshot.get("remote_mcp_confirmed"):
        return None
    project = await store.get(Engagement, turn.engagement_id)
    scope = (
        (await store.get(ScopePolicy, project.scope_policy_id))
        if project.scope_policy_id
        else ScopePolicy(id=f"scope:{project.id}", engagement_id=project.id)
    )
    from .execution_policy import effective_scope

    scope = await effective_scope(store, project.id, scope)
    workspace = await resolve_workspace(runtime.workspace_resolver, project.id)
    components = notes_components(store, scope, workspace)
    components = combine_tool_components(
        components,
        conversation_search_components(
            store,
            scope,
            workspace,
            session_id=turn.session_id,
            text_of=lambda message: message.content,
        ),
    )
    registry = ToolRegistry()
    for name, spec in command_specs().items():
        if not name.startswith("research_result_"):
            continue

        async def query(
            invocation: ToolInvocation,
            action: str = name.removeprefix("research_result_"),
        ) -> dict[str, Any]:
            return await asyncio.to_thread(
                ResearchResultService().query, action, invocation.arguments
            )

        registry.register(InvocationAnalysisTool(spec, query))
    components = combine_tool_components(
        components,
        RuntimeToolComponents(
            broker=ToolBroker(
                registry=registry,
                policy_engine=PolicyEngine(),
                runner=AnalysisOnlyRunner(),
                ledger=StoreToolLedger(store),
                workspace_resolver=lambda _: workspace,
            ),
            scope=scope,
            workspace=workspace,
            specs={spec.name: spec for spec in registry.specs()},
            runtime_digest="",
        ),
    )
    if runtime.tool_platform is not None:
        catalog_profiles = tuple(
            decode_stored(McpServerProfile, item)
            for item in snapshot.get("mcp_catalog_snapshot", [])
        )
        if profile.kind == HarnessKind.CLAUDE_AGENT_SDK:
            from .harnesses import claude_compaction_window

            attached = tuple(
                decode_stored(McpServerProfile, item) for item in session.mcp_snapshot
            )
            on_demand = attached_servers_on_demand(
                attached,
                window_tokens=claude_compaction_window(),
                bypass_permissions=scope.bypass_permissions,
                allowed=snapshot.get("allowed_tool_names"),
            )
            listed = {item.id for item in catalog_profiles}
            catalog_profiles += tuple(
                item
                for item in attached
                if item.id in on_demand and item.id not in listed
            )
        ssh = tuple(
            decode_stored(SshEnvironment, item)
            for item in snapshot.get("ssh_environment_snapshot", [])
        )
        extra = await runtime.tool_platform.chat_components(
            engagement_id=project.id,
            turn_id=turn.id,
            provider=None,
            model=session.model,
            mcp_profiles=catalog_profiles,
            ssh_environments=ssh,
            allow_empty=True,
        )
        components = combine_tool_components(components, extra)
    allowed = snapshot.get("allowed_tool_names")
    deferred = {
        name
        for name, spec in components.specs.items()
        if (spec.source_id or core_tool_deferred(name))
        and (allowed is None or name in allowed)
    }
    # Rarely used command-runtime tools are listed here for search and load;
    # the harness routes their tool_catalog.call to the runtime's own broker.
    runtime_components = await runtime._ensure_oci_components(session)
    runtime_specs = {
        name: spec
        for name, spec in (
            runtime_components.specs.items() if runtime_components else ()
        )
        if spec.budget_class == "execution"
        and runtime_tool_deferred(name)
        and (allowed is None or name in allowed)
        and name not in components.specs
    }
    lookup = SimpleNamespace(
        specs={**components.specs, **runtime_specs},
        scope=components.scope,
        workspace=components.workspace,
    )
    offered = deferred | set(runtime_specs)
    tool_index = getattr(runtime, "tool_index", None)
    catalog = catalog_components(
        lookup,
        deferred=offered,
        index=tool_index() if tool_index is not None else None,
        search_note=catalog_directory({name: lookup.specs[name] for name in offered}),
    )
    if catalog is not None:
        components = combine_tool_components(components, catalog)
    if turn.goal_id:
        components = combine_tool_components(
            components,
            report_components(
                store, engagement_id=project.id, workspace=workspace, scope=scope
            ),
        )
        components = combine_tool_components(
            components,
            goal_completion_components(
                store, engagement_id=project.id, workspace=workspace, scope=scope
            ),
        )
    skills = [
        SkillSnapshot.model_validate(item)
        for item in snapshot.get("skill_snapshots", [])
    ]
    selected = skill_resource_components(
        skills, engagement_id=project.id, workspace=workspace, scope=scope
    )
    if selected is not None:
        components = combine_tool_components(components, selected)
    browser_id = snapshot.get("browser_session_id")
    if browser_id:
        browser = await store.get(BrowserSession, browser_id)
        if browser.metadata.get("browser_companion_version") != 1:
            components = combine_tool_components(
                components,
                (
                    await BrowserToolPlatform(store).chat_components(
                        engagement_id=project.id, browser_session_id=browser_id
                    )
                ),
            )
    chat = await store.get(ChatSession, turn.session_id)
    if runtime.provider_subagents is not None and is_subagent_session(chat):
        components = combine_tool_components(
            components,
            subagent_child_components(
                runtime.provider_subagents,
                engagement_id=project.id,
                workspace=workspace,
                scope=scope,
                goal=bool(chat.metadata.get(SUBAGENT_GOAL_KEY)),
            ),
        )
    return components


async def call_core_tool(
    runtime: Any,
    session: Any,
    turn: Any,
    components: RuntimeToolComponents,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch through the provider broker, retaining ledger/approval ownership."""
    active = await runtime.store.get(type(turn), turn.id)
    from .domain import HarnessTurnStatus, ChatTurnStatus

    chat_turn = await runtime.store.get(ChatTurn, turn.chat_turn_id)
    if active.status not in {
        HarnessTurnStatus.RUNNING,
        HarnessTurnStatus.WAITING_APPROVAL,
    } or chat_turn.status not in {
        ChatTurnStatus.ROUTING,
        ChatTurnStatus.WAITING_APPROVAL,
    }:
        raise ToolNotPermitted(
            "this harness turn no longer owns tool execution", rule="harness.core_turn"
        )
    catalog_call = name == "tool_catalog.call"
    if name == "tool_catalog.call":
        target_name, target_arguments = (
            arguments.get("name"),
            arguments.get("arguments"),
        )
        if (
            not isinstance(target_name, str)
            or target_name not in components.specs
            or not (
                components.specs[target_name].source_id
                or core_tool_deferred(target_name)
            )
            or not isinstance(target_arguments, dict)
        ):
            raise InvalidToolArguments(
                "choose a catalog tool and use its loaded input schema"
            )
        # No load is required first: a harness keeps an earlier load result
        # in its own context across turns, and the schema is enforced below.
        name, arguments = target_name, target_arguments
    allowed = chat_turn.request_snapshot.get("allowed_tool_names")
    if catalog_call and allowed is not None and name not in allowed:
        raise ToolNotPermitted(
            "this catalog tool was not assigned to the child",
            rule="harness.child_tools",
        )
    spec = components.specs[name]
    from jsonschema import Draft202012Validator, ValidationError

    try:
        Draft202012Validator(spec.input_schema).validate(arguments)
    except ValidationError as exc:
        if not catalog_call:
            raise
        # Hand back the schema so a wrong call needs no search or load.
        raise InvalidToolArguments(
            f"{name} arguments are invalid ({exc.message[:300]}); input schema: "
            + json.dumps(spec.input_schema, separators=(",", ":"))[:6_000]
        ) from exc
    digest = gateway_call_digest(name, arguments)
    invocation = ToolInvocation(
        engagement_id=turn.engagement_id,
        run_id=turn.chat_turn_id,
        origin=ToolCallOrigin.CHAT,
        chat_session_id=turn.chat_session_id,
        chat_turn_id=turn.chat_turn_id,
        tool_name=name,
        arguments=arguments,
        workspace=components.workspace,
        requested_by="harness-gateway",
        runtime_session_kind="harness",
        runtime_session_id=session.id,
        idempotency_key=f"core:{turn.id}:{digest}"
        if spec.budget_class == "execution"
        or name
        in {
            "notes.write",
            "report_progress",
            "report_attention",
            "message_parent",
        }
        else None,
    )

    async def execute(approval: Any = None) -> Any:
        if spec.budget_class == "execution":
            async with await runtime._gateway_execution_gate(turn):
                return await components.broker.execute(
                    invocation, components.scope, approval=approval
                )
        return await components.broker.execute(
            invocation, components.scope, approval=approval
        )

    ledger = StoreToolLedger(runtime.store)
    call = await ledger.reserve(invocation, spec)
    call = await runtime._attach_gateway_tool_call(turn, call.id)
    if call.status == ToolCallStatus.COMPLETE:
        value = call.result
    else:
        if call.metadata.get("core_dispatch_started"):
            raise AmbiguousToolState(
                "this Core tool already started; inspect its saved outcome before retrying"
            )
        call = await runtime.store.update(
            ToolCall,
            call.id,
            {"metadata": {**call.metadata, "core_dispatch_started": True}},
            expected_revision=call.revision,
        )
        try:
            try:
                result = await execute()
            except SubagentWaitPending as pending:  # diagnostic-expected: durable child question waits without replaying the tool
                # A child can ask its parent without consuming an execution
                # slot. Cancellation still ends the gateway wait.
                service = runtime.provider_subagents
                await service._deliver(await service._invoking_child(invocation))
                while not await service.wait_ready(pending.wait):
                    await asyncio.sleep(0.05)
                output, _ = await service.wait_result(pending.wait)
                result = ToolExecutionResult(output=output)
            except ApprovalRequired as required:  # diagnostic-expected: the broker persisted the approval before yielding execution
                await runtime._wait_for_broker_approval(turn, required.approval)
                from .domain import Approval

                approval = await runtime.store.get(Approval, required.approval.id)
                result = await execute(approval)
            value = (
                result.receipt.as_model_result()
                if result.receipt is not None
                else result.output
            )
            # Provider result bounds also apply to the MCP boundary. Preserve
            # larger outputs as artifacts rather than dropping recovery data.
            if len(json.dumps(value, ensure_ascii=False).encode()) > MAX_EXCERPT_BYTES:
                result = await runtime.evidence_recorder.record(
                    (await runtime.store.get(ToolCall, call.id)),
                    invocation,
                    spec,
                    result,
                )
                value = result.receipt.as_model_result()
            latest = await runtime.store.get(ToolCall, call.id)
            if latest.status != ToolCallStatus.COMPLETE or latest.result != value:
                await ledger.transition(latest, ToolCallStatus.COMPLETE, result=value)
        except BaseException as exc:
            latest = await runtime.store.get(ToolCall, call.id)
            if latest.status not in {
                ToolCallStatus.COMPLETE,
                ToolCallStatus.DENIED,
                ToolCallStatus.CANCELLED,
            }:
                await ledger.transition(
                    latest,
                    ToolCallStatus.CANCELLED
                    if isinstance(exc, asyncio.CancelledError)
                    else ToolCallStatus.FAILED,
                    error=str(exc)[:1000],
                )
            raise
    # The tool has run. Its record on the chat turn is merged into the newest
    # turn, which the harness's own tools record on concurrently: only this
    # record is planned again on a conflict, never the tool.
    if (
        name == "goal.complete"
        and isinstance(value, dict)
        and value.get("accepted") is True
    ):
        (
            await revise_latest(
                runtime.store,
                ChatTurn,
                turn.chat_turn_id,
                lambda latest: {
                    "request_snapshot": {
                        **latest.request_snapshot,
                        "goal_completion_proposal": arguments,
                    }
                },
            )
        )
    if name == "tool_catalog.load":

        def load_plan(latest: ChatTurn) -> dict[str, Any] | None:
            loaded = sorted(
                set(latest.request_snapshot.get("core_loaded_tools", []))
                | set(arguments["names"])
            )
            if loaded == latest.request_snapshot.get("core_loaded_tools"):
                return None
            return {
                "request_snapshot": {
                    **latest.request_snapshot,
                    "core_loaded_tools": loaded,
                }
            }

        (await revise_latest(runtime.store, ChatTurn, turn.chat_turn_id, load_plan))
    encoded = serialize_model_result(value)
    return {
        "content": [{"type": "text", "text": encoded}],
        "structuredContent": value,
        "isError": isinstance(value, dict)
        and value.get("schema") == "nebula.tool-result/v2"
        and value.get("status") != "completed",
    }
