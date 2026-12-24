"""A Claude profile offers the models its CLI reports, not a list in Nebula."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

from nebula.v3.claude_catalog import claude_model_options
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    Engagement,
    HarnessCapabilities,
    HarnessKind,
    HarnessProfile,
)
from nebula.v3.harnesses import ClaudeAgentSdkAdapter, HarnessRuntimeService
from nebula.v3.storage import NebulaStore

EFFORTS = ["low", "medium", "high", "max"]
ANSWER = {
    "models": [
        {
            "value": "default",
            "resolvedModel": "claude-new-9",
            "supportedEffortLevels": EFFORTS,
        },
        {
            "value": "fast[1m]",
            "resolvedModel": "claude-fast-9[1m]",
            "supportedEffortLevels": ["low"],
        },
        {
            "value": "claude-old-1",
            "resolvedModel": "claude-old-1",
            "supportedEffortLevels": EFFORTS,
        },
        {"value": "claude-plain-1", "resolvedModel": "claude-plain-1"},
        "not a model",
        {"value": None},
    ]
}
CLI = """#!/usr/bin/env python3
import json, os, sys
answer = open(os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "answer")).read()
for line in sys.stdin:
    request = json.loads(line)
    if not answer:
        sys.exit(1)
    print(json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": request["request_id"],
        "response": json.loads(answer)}}), flush=True)
"""


def _efforts(capabilities: HarnessCapabilities, model: str) -> list[str]:
    [option] = [item for item in capabilities.model_options if item.model == model]
    return [item.id for item in option.reasoning_efforts]


def test_the_reported_catalog_becomes_the_offered_models():
    options = claude_model_options(ANSWER)
    assert [item.model for item in options] == [
        "fast[1m]",
        "claude-old-1",
        "claude-plain-1",
        "claude-new-9",
        "fast",
        "claude-fast-9[1m]",
        "claude-fast-9",
    ]
    assert claude_model_options({}) == claude_model_options(None) == []


async def test_check_saves_the_cli_catalog_and_keeps_it_when_the_cli_is_silent(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        ClaudeAgentSdkAdapter,
        "_sdk",
        staticmethod(lambda: SimpleNamespace(__version__="0.2.118")),
    )

    async def logged_in(*_args: Any) -> bool:
        return True

    monkeypatch.setattr(ClaudeAgentSdkAdapter, "_cli_logged_in", logged_in)
    cli = tmp_path / "claude"
    cli.write_text(CLI)
    cli.chmod(0o755)
    answer = tmp_path / "answer"
    answer.write_text(json.dumps(ANSWER))
    store = NebulaStore(tmp_path / "models.db")
    profile = await store.create(
        HarnessProfile(
            name="Claude",
            kind=HarnessKind.CLAUDE_AGENT_SDK,
            executable=str(cli),
            default_model="custom",
            capabilities=HarnessCapabilities(models=["claude-gone-1"]),
        )
    )
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
    )

    assert (await runtime.health(profile.id)).healthy is True
    saved = (await store.get(HarnessProfile, profile.id)).capabilities
    # The operator's own default stays selectable with the CLI's efforts.
    assert saved.models[0] == "custom"
    assert set(_efforts(saved, "custom")) == set(EFFORTS)
    # Only what this CLI supports: no invented model or effort level.
    assert _efforts(saved, "claude-old-1") == EFFORTS
    assert _efforts(saved, "claude-plain-1") == []
    assert "claude-gone-1" not in saved.models

    answer.write_text("")
    assert (await runtime.health(profile.id)).healthy is True
    kept = (await store.get(HarnessProfile, profile.id)).capabilities
    assert kept.models == saved.models
    assert kept.model_options == saved.model_options


async def test_a_completed_turn_saves_the_models_its_session_reported(
    tmp_path, monkeypatch
):
    from tests.v3.test_butler_claude_harness import (
        CLAUDE_MODEL,
        _claude_harness,
        _Client,
        _fake_sdk,
    )

    async def server_info(_self: Any) -> dict[str, Any]:
        return ANSWER

    async def mcp_status(self: Any) -> dict[str, Any]:
        names = self.options.kwargs.get("mcp_servers") or {}
        return {"mcpServers": [{"name": n, "status": "connected"} for n in names]}

    monkeypatch.setattr(_Client, "get_server_info", server_info, raising=False)
    monkeypatch.setattr(_Client, "get_mcp_status", mcp_status)
    monkeypatch.setattr(ClaudeAgentSdkAdapter, "_sdk", staticmethod(_fake_sdk))
    store = NebulaStore(tmp_path / "turn.db")
    project = await store.create(Engagement(name="Synthetic project"))
    profile = await store.create(_claude_harness())
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
    )
    _, _, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=CLAUDE_MODEL,
        prompt="hello",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    try:
        events = [event async for event in runtime.stream_turn(turn.id)]
    finally:
        await runtime.shutdown()
    assert not [event for event in events if event.type == "error"]

    saved = (await store.get(HarnessProfile, profile.id)).capabilities
    assert saved.turn_state == "verified"
    assert saved.models[0] == CLAUDE_MODEL
    assert "claude-old-1" in saved.models and "sonnet" not in saved.models
