"""One gateway request runs once; asking again for the same command runs again.

A gateway call used to be identified by its turn, name and arguments, so the
second ``pytest -q`` of a turn returned the first one's result without running.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nebula.v3.automation_tools import AutomationBroker
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    Approval,
    ApprovalStatus,
    AutomationApprovalPolicy,
    AutomationProjectPolicy,
    ChatTurn,
    HarnessKind,
    HarnessProfile,
    HarnessSession,
    HarnessTurn,
    HarnessTurnStatus,
    RiskClass,
    ScopePolicy,
    ToolCall,
    utc_now,
)
from nebula.v3.harness_core_tools import call_core_tool
from nebula.v3.harnesses import HarnessPermissionDecision, HarnessRuntimeService
from nebula.v3.mcp import McpGatewaySession, gateway_call_digest
from nebula.v3.mcp_gateway import GatewayClient
from nebula.v3.runtime_platform import RuntimeToolComponents
from nebula.v3.tool_results import ToolOutputService
from nebula.v3.tools import ToolExecutionResult, ToolSpec
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_automation_runtime import runtime
from tests.v3.test_harnesses import FakeAdapter, _runtime

pytestmark = pytest.mark.anyio


class _Connection:
    """The vendor's side of one gateway connection."""

    def __init__(self, call_tool) -> None:
        self.gateway = McpGatewaySession(
            list_tools=lambda _params: {"tools": []}, call_tool=call_tool
        )

    async def __aenter__(self):
        launch = await self.gateway.start()
        self.client = GatewayClient(launch.socket_path, launch.token)
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.client.close()
        await self.gateway.close()

    async def call(self, request_id, name="run_command", *, meta=None, **arguments):
        params = {"name": name, "arguments": arguments}
        if meta:
            params["_meta"] = meta
        return await self.client.request(
            "tools/call", params, vendor_request_id=request_id
        )


async def test_what_identifies_a_gateway_request():
    def digest(name, arguments):
        return {"digest": gateway_call_digest(name, arguments)}

    async with _Connection(digest) as first:
        original = await first.call(1, command="pytest -q")
        assert await first.call(1, command="pytest -q") == original
        assert await first.call(2, command="pytest -q") != original
        # An id reused for other work is never answered with the first result.
        assert await first.call(1, command="ls") != original
        claude = {"claudecode/toolUseId": "toolu-1"}
        used = await first.call(3, command="pytest -q", meta=claude)
        assert await first.call(4, command="pytest -q", meta=claude) == used
    async with _Connection(digest) as second:
        # JSON-RPC ids start again at 1 on a new connection.
        assert await second.call(1, command="pytest -q") != original
        # Claude repeats its tool-use id when it retries on a new connection.
        assert await second.call(1, command="pytest -q", meta=claude) == used


async def _command_gateway(tmp_path):
    manager, store, artifacts, engagement, sessions = await runtime(tmp_path)
    workspace = tmp_path / "workspaces" / engagement.id
    await store.create(
        HarnessProfile(
            id="h",
            name="Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="m",
            privacy={"local_only": True, "permits_sensitive_data": True},
        )
    )
    service = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: workspace,
        adapter_factory=lambda _: FakeAdapter(),
    )
    _, _, turn = await service.prepare_chat(
        engagement_id=engagement.id,
        profile_id="h",
        model=None,
        prompt="x",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    session = await store.get(HarnessSession, turn.harness_session_id)
    broker = AutomationBroker(
        manager=manager,
        store=store,
        output_service=ToolOutputService(store, artifacts),
    )
    service._gateway_oci_components[session.id] = SimpleNamespace(
        specs=broker.specs,
        broker=broker,
        scope=await store.get(ScopePolicy, f"scope:{engagement.id}"),
        workspace=workspace,
    )

    async def call_tool(name, arguments):
        result = await service._gateway_oci_call(session, turn, name, name, arguments)
        return result["structuredContent"]

    def started() -> int:
        return sum(len(item.processes) for item in sessions)

    return store, service, engagement, call_tool, started


async def test_a_repeated_command_runs_again_and_a_redelivered_one_does_not(tmp_path):
    store, service, _engagement, call_tool, started = await _command_gateway(tmp_path)
    async with _Connection(call_tool) as vendor:
        first = await vendor.call(1, command="pytest -q")
        again = await vendor.call(2, command="pytest -q")
        assert started() == 2
        assert again["tool_call_id"] != first["tool_call_id"]

        redelivered = await vendor.call(2, command="pytest -q")
        assert started() == 2
        assert redelivered["tool_call_id"] == again["tool_call_id"]
    assert len(await store.list_entities(ToolCall)) == 2
    await service.shutdown()


async def test_an_approved_command_continues_its_original_call(tmp_path, monkeypatch):
    store, service, engagement, call_tool, started = await _command_gateway(tmp_path)
    policy = (await store.list_entities(AutomationProjectPolicy))[0]
    await store.update(
        AutomationProjectPolicy,
        policy.id,
        {"approval_policy": AutomationApprovalPolicy.ALWAYS},
        expected_revision=policy.revision,
    )
    asked: list[str] = []

    async def approve(_turn, approval):
        asked.append(approval.id)
        latest = await store.get(Approval, approval.id)
        await store.update(
            Approval,
            latest.id,
            {
                "status": ApprovalStatus.APPROVED,
                "decided_by": "operator",
                "decided_at": utc_now(),
            },
            expected_revision=latest.revision,
        )
        return HarnessPermissionDecision(allowed=True, approval_id=approval.id)

    monkeypatch.setattr(service, "_wait_for_broker_approval", approve)
    async with _Connection(call_tool) as vendor:
        await vendor.call(1, command="pytest -q")
        assert (len(asked), started()) == (1, 1)
        await vendor.call(1, command="pytest -q")
        assert (len(asked), started()) == (1, 1)
        # The same command asked for again needs, and gets, its own decision.
        await vendor.call(2, command="pytest -q")
        assert (len(asked), started()) == (2, 2)
    calls = await store.list_entities(ToolCall)
    assert sorted(call.approval_id for call in calls) == sorted(asked)
    await service.shutdown()


async def test_a_repeated_core_tool_runs_again(tmp_path):
    """SSH commands, notes and messages to a parent share this dispatch."""

    store, engagement, profile, _mcp, _adapter, service = await _runtime(tmp_path)
    _, _, turn = await service.prepare_chat(
        engagement_id=engagement.id,
        profile_id=profile.id,
        model=None,
        prompt="Write notes",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    turn = await store.update(
        HarnessTurn,
        turn.id,
        {"status": HarnessTurnStatus.RUNNING},
        expected_revision=turn.revision,
    )
    session = await store.get(HarnessSession, turn.harness_session_id)
    effects: list[str] = []

    class Broker:
        async def execute(self, invocation, _scope, *, approval=None):
            effects.append(invocation.idempotency_key)
            return ToolExecutionResult(output={"written": len(effects)})

    schema = {"type": "object", "additionalProperties": True}
    spec = ToolSpec(
        name="notes.write",
        description="Synthetic note",
        input_schema=schema,
        output_schema=schema,
        risk_class=RiskClass.LOCAL_READ,
    )
    components = RuntimeToolComponents(
        broker=Broker(),
        scope=ScopePolicy(engagement_id=engagement.id),
        workspace=tmp_path,
        specs={spec.name: spec},
    )

    async def call_tool(name, arguments):
        result = await call_core_tool(
            service, session, turn, components, name, arguments
        )
        return result["structuredContent"]

    async with _Connection(call_tool) as vendor:
        assert await vendor.call(1, "notes.write", text="same") == {"written": 1}
        assert await vendor.call(2, "notes.write", text="same") == {"written": 2}
        assert await vendor.call(2, "notes.write", text="same") == {"written": 2}
    assert len(set(effects)) == len(effects) == 2
    saved = await store.get(ChatTurn, turn.chat_turn_id)
    assert len(saved.tool_call_ids) == 2
    await service.shutdown()


async def test_a_repeated_browser_action_runs_again(tmp_path, monkeypatch):
    """Scrolling twice is two actions; the same request delivered twice is one."""

    import nebula.v3.browser_companion_tools as companion
    import nebula.v3.harnesses as harnesses

    store, engagement, profile, _mcp, _adapter, service = await _runtime(tmp_path)
    _, _, turn = await service.prepare_chat(
        engagement_id=engagement.id,
        profile_id=profile.id,
        model=None,
        prompt="Scroll",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    session = await store.get(HarnessSession, turn.harness_session_id)
    session = await store.update(
        HarnessSession,
        session.id,
        {
            "metadata": {
                **session.metadata,
                "browser_companion_session_id": "browser-1",
            }
        },
        expected_revision=session.revision,
    )
    keys: list[str] = []

    class Broker:
        async def execute(self, invocation, _scope):
            keys.append(invocation.idempotency_key)
            return ToolExecutionResult(output={})

    async def attached(*_args):
        return "browser-1"

    async def components(*_args, **_kwargs):
        return SimpleNamespace(broker=Broker(), scope=None, workspace=tmp_path)

    async def active(_session_id):
        return turn

    async def no_core(*_args):
        return None

    monkeypatch.setattr(companion, "attached_session", attached)
    monkeypatch.setattr(harnesses, "companion_components", components)
    monkeypatch.setattr(service, "_active_gateway_turn", active)
    monkeypatch.setattr(service, "_core_tool_components", no_core)

    async def call_tool(name, arguments):
        return await service._gateway_call_unwrapped(session, name, arguments)

    async with _Connection(call_tool) as vendor:
        for request_id in (1, 2, 2):
            await vendor.call(request_id, "browser.companion", operation="scroll")
    first, second, redelivered = keys
    assert first != second == redelivered
    await service.shutdown()
