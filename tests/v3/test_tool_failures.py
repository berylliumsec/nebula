from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import hashlib
import json
import stat
from dataclasses import replace
from types import SimpleNamespace

import pytest

from nebula.v3.diagnostics import configure_diagnostics, shutdown_diagnostics
from nebula.v3.harnesses import HarnessRuntimeService
from nebula.v3.automation_tools import AutomationBroker
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.butler_capabilities import ButlerCapabilities
from nebula.v3.domain import (
    Artifact,
    ChatTurn,
    Engagement,
    RiskClass,
    ScopePolicy,
    ToolCall as StoredCall,
    ToolCallStatus,
)
from nebula.v3.policy import PolicyDecision, PolicyEffect, PolicyEngine
from nebula.v3.providers import ToolCall
from nebula.v3.sandbox import AnalysisOnlyRunner
from nebula.v3.storage import NebulaStore
from nebula.v3.tool_results import ToolOutputAccessError, ToolOutputService
from nebula.v3.tool_results import (
    ToolOutputPreview,
    ToolResultReceipt,
    ToolResultStatus,
)
from nebula.v3.tool_failures import (
    FAILURE_SCHEMA,
    tool_failure,
    with_failed_result_receipt,
)
from nebula.v3.tools import (
    AnalysisTool,
    BudgetExhausted,
    CapacityReached,
    InvalidToolArguments,
    PolicyDenied,
    StoreToolLedger,
    ToolBroker,
    ToolExecutionResult,
    ToolInvocation,
    ToolNotPermitted,
    ToolPlugin,
    ToolRegistry,
    ToolSpec,
)
from tests.v3.test_chat_tool_loop import RecordingBroker, _prepared, _response
from tests.v3.test_specialist_routing_tolerance import (
    ScriptedProvider as MissionProvider,
    _call as mission_call,
    _context as mission_context,
    _specialist,
)


def _spec():
    return ToolSpec(
        name="tool_output.read",
        description="Read an authorized artifact.",
        input_schema={
            "type": "object",
            "properties": {
                "artifact_id": {
                    "type": "string",
                    "description": "ID from the artifact receipt; sha256 is separate.",
                },
                "line_count": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            "required": ["artifact_id"],
            "additionalProperties": False,
        },
        output_schema={"type": "object", "additionalProperties": True},
        risk_class=RiskClass.LOCAL_READ,
    )


def test_failure_contract_keeps_exact_schema_in_private_diagnostic(tmp_path):
    configure_diagnostics(tmp_path / "diagnostics", watch_settings=False)
    try:
        spec = _spec()
        digest = "a" * 64
        failure = tool_failure(
            spec,
            {"artifact_id": digest},
            InvalidToolArguments("artifact_id is a SHA-256 digest"),
            phase="before_execution",
            call_id="call-1",
        )
        assert failure["schema"] == FAILURE_SCHEMA
        assert failure["invalid_input"] == "artifact_id"
        assert "receipt" in failure["next_action"]
        assert "sha256" in failure["next_action"]
        assert failure["side_effects"] == "none"
        assert failure["retry_safe"] is True
        assert failure["diagnostic_available"] is True
        assert failure["effective_input_schema"] == spec.input_schema
        assert failure["schema_truncated"] is False
        assert digest not in json.dumps(failure)
        path = (
            tmp_path
            / "diagnostics"
            / "tool-failure-diagnostics"
            / f"{failure['diagnostic_reference']}.json"
        )
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        detail = json.loads(path.read_text())
        assert detail["effective_input_schema"] == spec.input_schema
        assert "SHA-256 digest" in detail["original_failure"]
    finally:
        shutdown_diagnostics()


def test_schema_is_repeated_only_for_failures_about_the_input():
    spec = _spec().model_copy(
        update={"name": "mutating.write", "risk_class": RiskClass.WORKSPACE_WRITE}
    )
    failed = with_failed_result_receipt(
        tool_failure(
            spec,
            {"artifact_id": "receipt-id"},
            RuntimeError("exit status 2"),
            phase="after_execution",
        ),
        {"schema": "nebula.tool-result/v2", "tool_call_id": "call-1", "exit_code": 2},
    )
    assert failed["category"] == "execution_failed"
    assert failed["effective_input_schema"] is None
    assert failed["schema_truncated"] is False
    assert failed["schema_reference"].startswith("mutating.write@")
    assert "schema" not in failed["next_action"]
    invalid = tool_failure(
        spec,
        {"artifact_id": 7},
        InvalidToolArguments("artifact_id has the wrong type"),
        phase="before_execution",
    )
    assert invalid["category"] == "invalid_arguments"
    assert invalid["effective_input_schema"] == spec.input_schema


@pytest.mark.parametrize(
    "arguments,invalid_input",
    [({}, "artifact_id"), ({"artifact_id": "receipt-id", "extra": True}, "extra")],
)
def test_validation_reports_the_missing_or_unexpected_field(arguments, invalid_input):
    spec = _spec()
    with pytest.raises(InvalidToolArguments) as caught:
        ToolBroker._validate(spec.input_schema, arguments, "input")
    failure = tool_failure(spec, arguments, caught.value, phase="before_execution")
    assert failure["category"] == "invalid_arguments"
    assert failure["invalid_input"] == invalid_input
    assert failure["effective_input_schema"] == spec.input_schema


async def test_broker_rejects_hash_before_execution_and_finishes_call(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    (await store.create(Engagement(id="project", name="Project")))
    (
        await store.create(
            StoredCall(
                id="prior",
                engagement_id="project",
                run_id="run-1",
                tool_name="safe_read",
                risk_class=RiskClass.LOCAL_READ,
                status=ToolCallStatus.COMPLETE,
            )
        )
    )
    (
        await store.create(
            Artifact(
                id="receipt-artifact-id",
                engagement_id="project",
                sha256="b" * 64,
                size=0,
                storage_path=str(tmp_path / "artifact"),
                metadata={"tool_call_id": "prior"},
            )
        )
    )
    assert (
        await ToolOutputService(store, None)._authorized_artifact(
            engagement_id="project", owner_id="run-1", artifact_id="receipt-artifact-id"
        )
    ).sha256 == "b" * 64
    effects = []

    async def handler(arguments):
        effects.append(arguments)
        return {"ok": True}

    registry = ToolRegistry()
    registry.register(AnalysisTool(_spec(), handler))
    broker = ToolBroker(
        registry=registry,
        policy_engine=PolicyEngine(),
        runner=AnalysisOnlyRunner(),
        ledger=StoreToolLedger(store, enforce_run_budget=False),
        workspace_resolver=lambda _: tmp_path,
    )
    invocation = ToolInvocation(
        id="call-1",
        engagement_id="project",
        run_id="run-1",
        tool_name="tool_output.read",
        arguments={"artifact_id": "b" * 64},
        workspace=tmp_path,
    )
    with pytest.raises(InvalidToolArguments):
        (await broker.execute(invocation, ScopePolicy(engagement_id="project")))
    assert effects == []
    assert (await store.get(StoredCall, "call-1")).status == ToolCallStatus.FAILED


async def test_missing_and_unauthorized_artifacts_have_same_public_failure(tmp_path):
    store = NebulaStore(tmp_path / "access.db")
    (await store.create(Engagement(id="project-a", name="A")))
    (await store.create(Engagement(id="project-b", name="B")))
    (
        await store.create(
            StoredCall(
                id="other-call",
                engagement_id="project-b",
                run_id="other-run",
                tool_name="safe_read",
                risk_class=RiskClass.LOCAL_READ,
                status=ToolCallStatus.COMPLETE,
            )
        )
    )
    (
        await store.create(
            Artifact(
                id="other-artifact",
                engagement_id="project-b",
                sha256="a" * 64,
                size=0,
                storage_path=str(tmp_path / "private"),
                metadata={"tool_call_id": "other-call"},
            )
        )
    )
    output = ToolOutputService(store, None)
    public = []
    for artifact_id in ("missing-artifact", "other-artifact"):
        with pytest.raises(ToolOutputAccessError) as caught:
            (
                await output._authorized_artifact(
                    engagement_id="project-a",
                    owner_id="run-a",
                    artifact_id=artifact_id,
                )
            )
        failure = tool_failure(
            _spec(),
            {"artifact_id": artifact_id},
            caught.value,
            phase="after_execution",
        )
        failure.pop("diagnostic_reference")
        public.append(failure)
    assert public[0] == public[1]


def test_read_only_missing_and_permission_errors_have_same_public_failure():
    spec = _spec()
    public = []
    for error in (
        FileNotFoundError("missing artifact"),
        PermissionError("private artifact"),
    ):
        failure = tool_failure(
            spec, {"artifact_id": "receipt-id"}, error, phase="after_execution"
        )
        failure.pop("diagnostic_reference")
        public.append(failure)
    assert public[0] == public[1]
    assert public[0]["category"] == "unavailable_resource"


async def test_next_model_request_reads_guidance_and_corrects_arguments(tmp_path):
    responses = [
        _response(
            calls=[ToolCall(id="bad", name="safe_read", arguments={"value": 42})]
        ),
        _response(
            calls=[
                ToolCall(
                    id="fixed", name="safe_read", arguments={"value": "receipt-id"}
                )
            ]
        ),
        _response(calls=[ToolCall(id="finish", name="finish_response", arguments={})]),
        _response(text="The corrected read succeeded."),
    ]
    store, service, prepared, provider = await _prepared(
        tmp_path, responses, RecordingBroker()
    )
    registry = ToolRegistry()

    async def read(arguments):
        return {"value": arguments["value"]}

    registry.register(AnalysisTool(prepared.tool_components.specs["safe_read"], read))
    broker = ToolBroker(
        registry=registry,
        policy_engine=PolicyEngine(),
        runner=AnalysisOnlyRunner(),
        ledger=StoreToolLedger(store, enforce_run_budget=False),
        workspace_resolver=lambda _: tmp_path,
    )
    prepared.tool_components = replace(prepared.tool_components, broker=broker)
    completed = await service.complete(prepared)
    assert completed.message.content == "The corrected read succeeded."
    guidance = provider.requests[1].tool_results[0]
    assert guidance.is_error is True
    assert guidance.output["schema"] == FAILURE_SCHEMA
    assert guidance.output["category"] == "invalid_arguments"
    assert guidance.output["invalid_input"] == "value"
    assert guidance.output["side_effects"] == "none"
    assert guidance.output["schema_reference"].startswith("safe_read@")
    assert (
        guidance.output["effective_input_schema"]
        == prepared.tool_components.specs["safe_read"].input_schema
    )
    assert provider.requests[2].tool_results[-1].output["value"] == "receipt-id"
    assert [
        (await store.get(StoredCall, call_id)).status
        for call_id in (await store.get(ChatTurn, "turn")).tool_call_ids
    ] == [ToolCallStatus.FAILED, ToolCallStatus.COMPLETE]
    assert [
        entry["status"] for entry in (await store.get(ChatTurn, "turn")).tool_history
    ] == [
        "failed",
        "complete",
    ]


async def test_chat_next_request_keeps_failed_receipt_evidence_and_usage(tmp_path):
    class FailedBroker:
        async def execute(self, invocation, scope, *, approval=None):
            receipt = ToolResultReceipt(
                tool_call_id=invocation.id,
                tool_name=invocation.tool_name,
                tool_version="1",
                status=ToolResultStatus.FAILED,
                summary="The command failed.",
                output_preview=[
                    ToolOutputPreview(
                        artifact_id="stderr-id",
                        kind="stderr",
                        text="invalid option",
                    )
                ],
            )
            return ToolExecutionResult(
                output=receipt.as_model_result(),
                receipt=receipt,
                result_artifact_id="receipt-id",
            )

    responses = [
        _response(
            calls=[ToolCall(id="bad", name="safe_read", arguments={"value": "x"})]
        ),
        _response(calls=[ToolCall(id="finish", name="finish_response", arguments={})]),
        _response(text="The call failed and I inspected its result."),
    ]
    _, service, prepared, provider = await _prepared(
        tmp_path, responses, RecordingBroker()
    )
    prepared.tool_components = replace(prepared.tool_components, broker=FailedBroker())
    completed = await service.complete(prepared)
    assert "inspected" in completed.message.content
    failure = provider.requests[1].tool_results[0].output
    assert failure["schema"] == FAILURE_SCHEMA
    assert failure["usage"]["description"]
    assert "result_receipt" in failure, failure
    assert failure["result_receipt"]["tool_call_id"]
    assert failure["result_receipt"]["artifact_id"] == "receipt-id"
    assert failure["result_receipt"]["output_preview"][0]["text"] == "invalid option"


async def test_butler_unknown_operation_guidance_reaches_next_provider_request(
    tmp_path,
):
    responses = [
        _response(
            calls=[
                ToolCall(
                    id="bad-work-name",
                    name="nebula.capabilities.read",
                    arguments={"operation": "work.list", "arguments": {}},
                )
            ]
        ),
        _response(
            calls=[
                ToolCall(
                    id="discover",
                    name="nebula.capabilities.search",
                    arguments={"query": "settings"},
                )
            ]
        ),
        _response(text="The catalog search returned available actions."),
    ]
    store, service, prepared, provider = await _prepared(
        tmp_path, responses, RecordingBroker()
    )
    capabilities = await ButlerCapabilities.create(
        store, ArtifactStore(tmp_path / "artifacts"), "project"
    )
    registry = ToolRegistry()
    plugins = {plugin.spec.name: plugin for plugin in capabilities.plugins()}
    for plugin in plugins.values():
        registry.register(plugin)
    broker = ToolBroker(
        registry=registry,
        policy_engine=PolicyEngine(),
        runner=AnalysisOnlyRunner(),
        ledger=StoreToolLedger(store, enforce_run_budget=False),
        workspace_resolver=lambda _: tmp_path,
    )
    prepared.tool_components = replace(
        prepared.tool_components,
        broker=broker,
        specs={name: plugin.spec for name, plugin in plugins.items()},
    )
    completed = await service.complete(prepared)
    assert completed.message.content == "The catalog search returned available actions."
    delivered = provider.requests[1].tool_results[0]
    assert delivered.is_error is True
    assert delivered.output["category"] == "invalid_arguments"
    assert delivered.output["invalid_input"] == "operation"
    assert delivered.output["side_effects"] == "none"
    assert "nebula.capabilities.search" in delivered.output["next_action"]
    assert "work_list" in delivered.output["next_action"]
    assert provider.requests[2].tool_results[-1].is_error is False
    assert provider.requests[2].tool_results[-1].output["matches"]
    assert [
        entry["status"] for entry in (await store.get(ChatTurn, "turn")).tool_history
    ] == [
        "failed",
        "complete",
    ]


@pytest.mark.parametrize(
    "error,phase,category,side_effects,retry_safe",
    [
        (
            ToolOutputAccessError("artifact is unavailable"),
            "before_execution",
            "unavailable_resource",
            "none",
            False,
        ),
        (
            ToolOutputAccessError("artifact is unavailable"),
            "after_execution",
            "unavailable_resource",
            "none",
            False,
        ),
        (
            PermissionError("private target exists"),
            "before_execution",
            "permission_denied",
            "none",
            False,
        ),
        (
            ConnectionError("secret endpoint"),
            "after_execution",
            "unavailable_dependency",
            "unknown",
            False,
        ),
        (
            TimeoutError("secret timeout"),
            "after_execution",
            "timeout",
            "unknown",
            False,
        ),
        (
            asyncio.CancelledError("secret cancel"),
            "after_execution",
            "cancelled",
            "unknown",
            False,
        ),
        (
            RuntimeError("secret mutation response"),
            "after_execution",
            "execution_failed",
            "unknown",
            False,
        ),
    ],
)
def test_failure_categories_never_expose_exception_text(
    error,
    phase,
    category,
    side_effects,
    retry_safe,
):
    spec = _spec()
    if category == "permission_denied" or (
        phase == "after_execution" and category != "unavailable_resource"
    ):
        spec = spec.model_copy(
            update={"name": "mutating.write", "risk_class": RiskClass.WORKSPACE_WRITE}
        )
    failure = tool_failure(spec, {"artifact_id": "receipt-id"}, error, phase=phase)
    assert failure["category"] == category
    assert failure["side_effects"] == side_effects
    assert failure["retry_safe"] is retry_safe
    assert "secret" not in json.dumps(failure)
    assert "private target" not in json.dumps(failure)
    assert "receipt-id" not in json.dumps(failure)


async def test_mission_next_request_receives_effective_schema(tmp_path):
    class InvalidBroker:
        async def execute(self, invocation, scope):
            if invocation.arguments["ports"] == "wrong":
                raise InvalidToolArguments("ports has the wrong type")
            return ToolExecutionResult(output={"ok": True})

    provider = MissionProvider(
        [
            {"calls": [mission_call("bad", "nmap.tcp", {"ports": "wrong"})]},
            {"calls": [mission_call("fixed", "nmap.tcp", {"ports": [443]})]},
            {
                "calls": [
                    mission_call(
                        "finish",
                        "nebula.finish_task",
                        {
                            "status": "complete",
                            "summary": "Reviewed corrected result",
                            "rationale": "The corrected call completed",
                        },
                    )
                ]
            },
        ]
    )
    specialist = _specialist(tmp_path, provider, InvalidBroker())
    first = await specialist.run(mission_context())
    second = await specialist.run(mission_context(prior_turns=[first]))
    (await specialist.run(mission_context(prior_turns=[first, second])))
    delivered = provider.requests[1].tool_results[0]
    assert delivered.output["schema"] == FAILURE_SCHEMA
    assert (
        delivered.output["effective_input_schema"]
        == specialist.specs["nmap.tcp"].input_schema
    )
    assert provider.requests[2].tool_results[-1].output["ok"] is True


async def test_mission_failed_receipt_reaches_next_request_with_uncertain_effects(
    tmp_path,
):
    class ReceiptBroker:
        async def execute(self, invocation, scope):
            receipt = ToolResultReceipt(
                tool_call_id=invocation.id,
                tool_name=invocation.tool_name,
                tool_version="1",
                status=ToolResultStatus.TIMED_OUT,
                output_preview=[
                    ToolOutputPreview(
                        artifact_id="stderr-id", kind="stderr", text="partial result"
                    )
                ],
            )
            return ToolExecutionResult(
                output=receipt.as_model_result(),
                receipt=receipt,
                execution={"timed_out": True},
            )

    provider = MissionProvider(
        [
            {"calls": [mission_call("timed", "nmap.tcp", {"ports": [443]})]},
            {
                "calls": [
                    mission_call(
                        "finish",
                        "nebula.finish_task",
                        {
                            "status": "blocked",
                            "summary": "Outcome uncertain",
                            "rationale": "Inspect recorded state before another action",
                        },
                    )
                ]
            },
        ]
    )
    specialist = _specialist(tmp_path, provider, ReceiptBroker())
    first = await specialist.run(mission_context())
    (await specialist.run(mission_context(prior_turns=[first])))
    failure = provider.requests[1].tool_results[0].output
    assert failure["schema"] == FAILURE_SCHEMA
    assert failure["category"] == "timeout"
    assert failure["side_effects"] == "unknown"
    assert failure["retry_safe"] is False
    assert failure["result_receipt"]["tool_call_id"]
    assert failure["result_receipt"]["output_preview"][0]["text"] == "partial result"
    # A timeout leaves nothing in the input to correct.
    assert failure["effective_input_schema"] is None
    assert failure["schema_reference"].startswith("nmap.tcp@")


@pytest.mark.parametrize(
    "artifact_id,expected_status",
    [
        ("d" * 64, "invalid_arguments"),
        ("missing-receipt-id", "unavailable_resource"),
    ],
)
async def test_fixed_runtime_retrieval_failures_are_terminal(
    tmp_path, artifact_id, expected_status
):
    store = NebulaStore(tmp_path / "automation.db")
    (await store.create(Engagement(id="project", name="Project")))
    broker = AutomationBroker.__new__(AutomationBroker)
    broker.specs = {"tool_output.read": _spec()}
    broker.ledger = StoreToolLedger(store, enforce_run_budget=False)

    class MissingOutput:
        def read(self, **kwargs):
            raise ToolOutputAccessError("artifact is unavailable")

    broker.output_service = MissingOutput()
    invocation = ToolInvocation(
        id="call-1",
        engagement_id="project",
        run_id="run-1",
        tool_name="tool_output.read",
        arguments={"artifact_id": artifact_id},
        workspace=tmp_path,
    )
    with pytest.raises((InvalidToolArguments, ToolOutputAccessError)) as caught:
        (await broker.execute(invocation, ScopePolicy(engagement_id="project")))
    failure = tool_failure(
        _spec(),
        invocation.arguments,
        caught.value,
        phase="before_execution"
        if expected_status == "invalid_arguments"
        else "after_execution",
    )
    assert failure["category"] == expected_status
    assert (await store.get(StoredCall, "call-1")).status == ToolCallStatus.FAILED


async def test_gateway_preserves_mcp_schema_and_name_on_denial(tmp_path):
    schema = {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
        "additionalProperties": False,
    }

    class Gateway:
        # The offered-catalog check reads through the store's read-only mode.
        store = NebulaStore(tmp_path / "core.db")
        _gateway_offered_tool = HarnessRuntimeService._gateway_offered_tool

        async def _active_gateway_turn(self, session_id):
            return None

        async def _gateway_catalog(self, session, params=None, *, turn=None):
            return {
                "tools": [
                    {
                        "name": "mcp_abc_readFile",
                        "description": "Read a file",
                        "inputSchema": schema,
                    }
                ]
            }

        async def _gateway_call_unwrapped(self, session, name, arguments):
            return {
                "structuredContent": {"status": "denied", "detail": "private path"},
                "isError": True,
            }

    response = await HarnessRuntimeService._gateway_call(
        Gateway(),
        SimpleNamespace(id="session"),
        "mcp_abc_readFile",
        {"path": "file.txt"},
    )
    failure = response["structuredContent"]
    assert response["isError"] is True
    assert failure["schema"] == FAILURE_SCHEMA
    assert failure["tool"] == "mcp_abc_readFile"
    # A denial leaves nothing in the input to correct: the MCP schema is named
    # by its digest, not repeated.
    assert failure["effective_input_schema"] is None
    assert failure["schema_reference"].endswith(
        hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()
    )
    assert failure["category"] == "permission_denied"
    assert failure["side_effects"] == "none"
    assert "private path" not in json.dumps(failure)


def _start_spec() -> ToolSpec:
    return ToolSpec(
        name="start_subagent",
        description="Delegate a task.",
        input_schema={
            "type": "object",
            "properties": {"task": {"type": "string"}},
            "required": ["task"],
            "additionalProperties": False,
        },
        output_schema={"type": "object", "additionalProperties": True},
        risk_class=RiskClass.LOCAL_READ,
    )


# Whatever phase a caller reports, a limit refusal happened before the call
# ran: that is what makes a capacity refusal safe to retry after waiting.
@pytest.mark.parametrize("phase", ["before_execution", "after_execution"])
def test_capacity_refusal_says_wait_then_retry_with_core_numbers(phase):
    refusal = CapacityReached(
        "the operator allows 1 running at once and 1 already are",
        resource="running_subagents",
        maximum=1,
        current=1,
    )
    failure = tool_failure(_start_spec(), {"task": "Two."}, refusal, phase=phase)

    assert failure["category"] == "capacity_reached"
    assert failure["side_effects"] == "none"
    assert failure["retry_safe"] is True
    assert failure["next_action"] == (
        "Wait for running work to finish, then retry this call."
    )
    assert failure["invalid_input"] is None
    assert failure["limit"] == {
        "resource": "running_subagents",
        "maximum": 1,
        "current": 1,
    }
    # The limit travels as Core's numbers, never as the refusal's text.
    assert "operator allows" not in json.dumps(failure)


def test_exhausted_budget_is_not_retried():
    refusal = BudgetExhausted(
        "the goal's token budget is used up",
        resource="goal_tokens",
        maximum=20_000,
        current=20_150,
    )
    failure = tool_failure(
        _start_spec(), {"task": "More."}, refusal, phase="after_execution"
    )

    assert failure["category"] == "budget_exhausted"
    assert failure["side_effects"] == "none"
    assert failure["retry_safe"] is False
    assert failure["next_action"].startswith("Do not retry this call")
    assert failure["limit"] == {
        "resource": "goal_tokens",
        "maximum": 20_000,
        "current": 20_150,
    }
    assert "goal's token budget" not in json.dumps(failure)


def test_rule_refusal_is_not_permitted_and_other_failures_carry_no_limit():
    denied = tool_failure(
        _start_spec(),
        {"task": "Nested."},
        ToolNotPermitted(
            "subagents cannot start their own subagents", rule="subagents.depth"
        ),
        phase="before_execution",
    )
    assert denied["category"] == "permission_denied"
    assert denied["side_effects"] == "none"
    assert denied["retry_safe"] is False
    assert "do not retry unchanged" in denied["next_action"]
    assert "limit" not in denied
    assert "own subagents" not in json.dumps(denied)

    invalid = tool_failure(
        _start_spec(),
        {"task": " "},
        InvalidToolArguments("task must describe the delegated work"),
        phase="before_execution",
    )
    assert invalid["category"] == "invalid_arguments"
    assert "limit" not in invalid


def test_command_boundary_refusal_names_the_argument_to_correct():
    reason = "cwd must be a folder inside the project workspace"
    refusal = tool_failure(
        _spec(),
        {"cwd": "/"},
        PolicyDenied(
            PolicyDecision(
                effect=PolicyEffect.DENY, reason=reason, rule="automation_boundary"
            )
        ),
        phase="before_execution",
    )
    assert refusal["category"] == "permission_denied"
    assert refusal["problem"] == reason
    assert "correct it" in refusal["next_action"]


def test_policy_refusal_tells_the_model_why_and_what_to_change():
    reason = (
        "this network-capable tool cannot prove its destination under bounded scope; "
        "an operator must enable all destinations or use a target-aware capability"
    )
    refusal = tool_failure(
        _spec(),
        {"artifact_id": "receipt-id"},
        PolicyDenied(
            PolicyDecision(
                effect=PolicyEffect.DENY,
                reason=reason,
                rule="target_required",
            )
        ),
        phase="before_execution",
    )
    assert refusal["category"] == "permission_denied"
    assert refusal["problem"] == reason
    assert refusal["policy_rule"] == "target_required"
    assert "operator" in refusal["next_action"]
    assert refusal["side_effects"] == "none"
    assert refusal["retry_safe"] is False


async def test_broker_applies_distinct_modes_to_a_targetless_network_tool(tmp_path):
    store = NebulaStore(tmp_path / "policy.db")
    (await store.create(Engagement(id="project", name="Project")))

    class OpaqueTool(ToolPlugin):
        def __init__(self, contract):
            self.spec = contract

        async def execute(self, invocation, runner):
            raise AssertionError("the policy test must not execute the tool")

    spec = ToolSpec(
        name="opaque.lookup",
        description="A connected-source lookup without a trusted target mapping.",
        input_schema={"type": "object", "additionalProperties": False},
        output_schema={"type": "object", "additionalProperties": True},
        risk_class=RiskClass.LOCAL_READ,
        network_access=True,
        opaque_network_access=True,
        requires_approval=True,
    )
    registry = ToolRegistry()
    registry.register(OpaqueTool(spec))
    broker = ToolBroker(
        registry=registry,
        policy_engine=PolicyEngine(),
        runner=AnalysisOnlyRunner(),
        ledger=StoreToolLedger(store, enforce_run_budget=False),
        workspace_resolver=lambda _: tmp_path,
    )

    def invocation(call_id):
        return ToolInvocation(
            id=call_id,
            engagement_id="project",
            run_id="run-1",
            tool_name=spec.name,
            arguments={},
            workspace=tmp_path,
        )

    with pytest.raises(PolicyDenied) as bounded:
        (
            await broker.prepare(
                invocation("bounded"), ScopePolicy(engagement_id="project")
            )
        )
    assert bounded.value.decision.rule == "target_required"
    all_destinations = await broker.prepare(
        invocation("all-destinations"),
        ScopePolicy(engagement_id="project", allow_all_targets=True),
    )
    assert all_destinations.decision.effect == PolicyEffect.REQUIRE_APPROVAL
    assert all_destinations.approval is not None
    bypass = ScopePolicy(engagement_id="project", bypass_permissions=True)
    prepared = await broker.prepare(invocation("bypass"), bypass)
    assert prepared.decision.rule == "permission_bypass"
    assert prepared.approval is None

    denied_spec = spec.model_copy(
        update={
            "name": "opaque.denied",
            "policy_deny_reason": "MCP policy denies this tool",
        }
    )
    registry.register(OpaqueTool(denied_spec))
    denied_call = invocation("mcp-denied").model_copy(
        update={"tool_name": denied_spec.name}
    )
    with pytest.raises(PolicyDenied) as mcp_denied:
        (await broker.prepare(denied_call, ScopePolicy(engagement_id="project")))
    assert mcp_denied.value.decision.rule == "tool_policy_deny"
    bypass_call = denied_call.model_copy(update={"id": "mcp-bypass"})
    allowed = await broker.prepare(bypass_call, bypass)
    assert allowed.decision.rule == "permission_bypass"


pytestmark = pytest.mark.anyio
