"""A harness profile can route every tool call through Nebula's gateway.

Routed sessions get none of the vendor's built-in tools, so tool output
reaches the model only as a gateway receipt.
"""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

from pathlib import Path
from typing import Any

from nebula.v3 import harnesses as harness_module
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    Engagement,
    HarnessKind,
    HarnessNativeCapabilities,
    HarnessSession,
    HarnessWorkspaceAccess,
)
from nebula.v3.harnesses import (
    ClaudeAgentSdkAdapter,
    HarnessRuntimeService,
    _CLAUDE_NATIVE_TOOLS,
    _gateway_only_core_planned_session,
    _harness_developer_instructions,
    _session_native_capabilities,
)
from nebula.v3.storage import NebulaStore
from tests.v3.test_butler_claude_harness import (
    CLAUDE_MODEL,
    _Client,
    _claude_harness,
    _fake_sdk,
)

HOST_TOOLS = HarnessNativeCapabilities(
    workspace_access=HarnessWorkspaceAccess.WRITE,
    shell=True,
    web_search=True,
    web_fetch=True,
    skills=True,
    subagents=True,
)


async def test_routed_host_session_gets_no_vendor_tools(tmp_path: Path) -> None:
    store = NebulaStore(tmp_path / "routing.db")
    project = await store.create(Engagement(name="Routed project"))
    native = await store.create(_claude_harness(native_capabilities=HOST_TOOLS))
    routed = await store.create(
        _claude_harness(native_capabilities=HOST_TOOLS).model_copy(
            update={"tool_routing": "nebula"}
        )
    )
    runtime = HarnessRuntimeService(
        store, credential_store=CredentialStore(), workspace_resolver=lambda _: tmp_path
    )

    async def host_mode(*_args: Any, **_kwargs: Any) -> str:
        return "host"

    runtime._project_execution_mode = host_mode  # type: ignore[method-assign]
    native_session = await runtime.create_session(
        engagement_id=project.id, profile_id=native.id, model=CLAUDE_MODEL
    )
    routed_session = await runtime.create_session(
        engagement_id=project.id, profile_id=routed.id, model=CLAUDE_MODEL
    )

    assert native_session.metadata["harness_tool_routing"] == "native"
    assert _session_native_capabilities(native_session, native).shell is True
    assert routed_session.metadata["harness_tool_routing"] == "nebula"
    assert (
        _session_native_capabilities(routed_session, routed)
        == HarnessNativeCapabilities()
    )


def test_routed_codex_and_grok_sessions_are_gateway_only() -> None:
    session = HarnessSession(
        engagement_id="project",
        harness_profile_id="profile",
        model="model",
        metadata={"execution_mode": "host", "harness_tool_routing": "nebula"},
    )
    unrouted = session.model_copy(update={"metadata": {"execution_mode": "host"}})
    for kind in (HarnessKind.CODEX_APP_SERVER, HarnessKind.GROK_ACP):
        assert _gateway_only_core_planned_session(session, kind) is True
        assert _gateway_only_core_planned_session(unrouted, kind) is False


async def test_routed_claude_process_disallows_every_native_tool(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(ClaudeAgentSdkAdapter, "_sdk", staticmethod(_fake_sdk))
    _Client.opened.clear()
    profile = _claude_harness(native_capabilities=HOST_TOOLS).model_copy(
        update={"tool_routing": "nebula"}
    )
    session = HarnessSession(
        engagement_id="project",
        harness_profile_id=profile.id,
        model=CLAUDE_MODEL,
        metadata={
            "execution_mode": "host",
            "harness_tool_routing": "nebula",
            "native_capabilities": HOST_TOOLS.model_dump(mode="json"),
        },
    )

    async def deny(_request: Any) -> Any:
        raise AssertionError("no permission request expected")

    connection = await ClaudeAgentSdkAdapter().open(
        harness_module.AdapterOpenRequest(
            profile=profile,
            session=session,
            workspace=tmp_path,
            mcp_profiles=(),
            credential_store=CredentialStore(),
            permission_handler=deny,
        )
    )
    await connection.close()

    options = _Client.opened[0].options.kwargs
    assert options["tools"] == []
    assert set(options["disallowed_tools"]) == _CLAUDE_NATIVE_TOOLS
    assert "routes every tool call" in options["system_prompt"]


def test_routed_instructions_point_at_receipt_retrieval() -> None:
    session = HarnessSession(
        engagement_id="project",
        harness_profile_id="profile",
        model="model",
        metadata={"execution_mode": "host", "harness_tool_routing": "nebula"},
    )
    text = _harness_developer_instructions(
        session, HarnessNativeCapabilities(), vendor="Codex"
    )
    assert "built-in tools are off" in text
    assert "tool_output.search" in text
    # Codex and Grok refusals carry no reason, so the instructions say what to do.
    assert "If a built-in tool is refused" in text
    # Codex reports a read-only sandbox in routed sessions; writes go through Nebula.
    assert "run_command can write to the project" in text
    assert "vendor-native filesystem and shell tools" not in text


async def test_connection_reopens_when_profile_tool_routing_changes(
    tmp_path: Path,
) -> None:
    from nebula.v3.domain import HarnessProfile
    from tests.v3.test_harnesses import _runtime

    store, project, profile, _mcp, adapter, runtime = await _runtime(tmp_path)
    _chat, _chat_turn, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="Synthetic tool routing transition",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    session = await store.get(HarnessSession, turn.harness_session_id)
    first = await runtime._connection(session, turn)
    assert await runtime._connection(session, turn) is first

    await store.update(
        HarnessProfile,
        profile.id,
        {"tool_routing": "nebula"},
        expected_revision=profile.revision,
    )
    second = await runtime._connection(session, turn)
    assert second is not first
    assert first.closed
    reopened = adapter.opens[-1].session
    assert reopened.metadata["harness_tool_routing"] == "nebula"
    assert (
        _session_native_capabilities(
            reopened, await store.get(HarnessProfile, profile.id)
        )
        == HarnessNativeCapabilities()
    )


async def test_claude_refusal_names_the_nebula_tool_to_use(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    from tests.v3.test_harness_adapters import (
        FakeClaudeClient,
        FakeClaudeOptions,
        FakeHookMatcher,
    )

    sdk = SimpleNamespace(
        ClaudeAgentOptions=FakeClaudeOptions,
        ClaudeSDKClient=FakeClaudeClient,
        HookMatcher=FakeHookMatcher,
    )
    monkeypatch.setattr(ClaudeAgentSdkAdapter, "_sdk", staticmethod(lambda: sdk))
    profile = _claude_harness(native_capabilities=HOST_TOOLS)
    session = HarnessSession(
        engagement_id="project",
        harness_profile_id=profile.id,
        model=CLAUDE_MODEL,
        metadata={"execution_mode": "host", "harness_tool_routing": "nebula"},
    )

    async def deny(_request: Any) -> Any:
        raise AssertionError("no permission request expected")

    connection = await ClaudeAgentSdkAdapter().open(
        harness_module.AdapterOpenRequest(
            profile=profile,
            session=session,
            workspace=tmp_path,
            mcp_profiles=(),
            credential_store=CredentialStore(),
            permission_handler=deny,
        )
    )
    hook = FakeClaudeClient.latest.options.kwargs["hooks"]["PreToolUse"][0].hooks[0]
    output = (await hook({"tool_name": "Bash", "tool_input": {}}, None, None))[
        "hookSpecificOutput"
    ]
    await connection.close()
    assert output["permissionDecision"] == "deny"
    assert "nebula__run_command" in output["permissionDecisionReason"]
