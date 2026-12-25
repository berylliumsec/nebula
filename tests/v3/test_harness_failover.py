"""A harness chat that stops at a usage limit continues on the other harness."""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import ipaddress
import secrets
import socket
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn

from nebula.v3.api import create_app
from nebula.v3.chat import ChatService
from nebula.v3.chat_assistant_config import (
    ChatAssistantConfigPatch,
    chat_assistant_config,
    update_chat_assistant_config,
)
from nebula.v3.chat_goals import ChatGoalService, GoalConversationCreate
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    AssistantDefaults,
    ChatBackend,
    ChatSession,
    ChatTurn,
    Engagement,
    HarnessCapabilities,
    HarnessFailover,
    HarnessKind,
    HarnessModelOptions,
    HarnessProfile,
    HarnessRuntimeOption,
    HarnessSession,
    HarnessTurn,
)
from nebula.v3.harness_failover import FAILOVER_KEY, TURN_MARK
from nebula.v3.harnesses import (
    AdapterOpenRequest,
    HarnessAdapter,
    HarnessConnection,
    HarnessEvent,
    HarnessRuntimeService,
    HarnessStateError,
    HarnessTurnFailedError,
    _claude_turn_failure,
    _harness_goal_retryable_failure,
    HarnessTransportError,
)
from nebula.v3.recovery_markers import GOAL_PROVIDER_RETRY
from nebula.v3.storage import NebulaStore

CODEX_MODEL = "gpt-6-sol"
CLAUDE_MODEL = "claude-sonnet-5-5"
EFFORTS = [
    HarnessRuntimeOption(id=effort, label=effort.title())
    for effort in ("low", "medium", "high")
]


class Connection(HarnessConnection):
    adapter_version = "test/failover"

    def __init__(self, request: AdapterOpenRequest, adapter: "Adapter") -> None:
        self.request = request
        self.adapter = adapter
        self.external_session_id = request.session.external_session_id

    async def run_turn(
        self, prompt: str, *, model: str, images=None
    ) -> AsyncIterator[HarnessEvent]:
        del images
        options = self.request.session.metadata.get("runtime_options") or {}
        self.adapter.turns.append((model, prompt, dict(options)))
        self.external_session_id = self.external_session_id or f"{self.adapter.kind}-t"
        yield HarnessEvent(
            type="started",
            external_session_id=self.external_session_id,
            external_turn_id=f"vendor-turn-{len(self.adapter.turns)}",
        )
        if self.adapter.failures:
            raise self.adapter.failures.pop(0)
        yield HarnessEvent(type="completed", message="Continued.")

    async def steer(self, text: str) -> None:
        del text

    async def interrupt(self) -> None:
        pass

    async def close(self) -> None:
        pass


class Adapter(HarnessAdapter):
    def __init__(self, kind: HarnessKind) -> None:
        self.kind = kind
        self.turns: list[tuple[str, str, dict[str, Any]]] = []
        self.failures: list[BaseException] = []

    async def probe(self, profile, credential_store):  # pragma: no cover - unused
        raise AssertionError("probe is not used")

    async def open(self, request: AdapterOpenRequest) -> HarnessConnection:
        return Connection(request, self)


def _profile(
    profile_id: str, kind: HarnessKind, model: str, *, verified: bool = True
) -> HarnessProfile:
    return HarnessProfile(
        id=profile_id,
        name=f"{profile_id.title()} fixture",
        kind=kind,
        executable="/bin/true",
        default_model=model,
        privacy={"permits_sensitive_data": True, "auto_share_tool_results": True},
        capabilities=HarnessCapabilities(
            models=[model],
            model_options=[
                HarnessModelOptions(
                    model=model,
                    reasoning_efforts=EFFORTS,
                    cyber_access_programs=(
                        ["standard", "daybreakBlue"]
                        if kind == HarnessKind.CODEX_APP_SERVER
                        else None
                    ),
                )
            ],
            mcp=True,
            authentication_state="verified",
            session_state="verified",
            turn_state="verified" if verified else "unverified",
        ),
    )


class Env:
    def __init__(self, store, chat, runtime, adapters):
        self.store: NebulaStore = store
        self.chat: ChatService = chat
        self.runtime: HarnessRuntimeService = runtime
        self.adapters: dict[HarnessKind, Adapter] = adapters
        self.tasks: list[asyncio.Task[None]] = []

    async def settled(self) -> None:
        async with asyncio.timeout(10):
            while pending := [task for task in self.tasks if not task.done()]:
                await asyncio.wait(pending)

    async def close(self) -> None:
        await self.chat.shutdown()
        await self.chat.runtime_switcher.shutdown()
        await self.runtime.shutdown()
        await self.store.event_history.close()
        await self.store.database.dispose()


async def _env(
    tmp_path: Path,
    *,
    failover: HarnessFailover | None = None,
    claude_verified: bool = True,
    with_claude: bool = True,
    second_claude: bool = False,
) -> Env:
    store = NebulaStore(tmp_path / "failover.db")
    await store.create(
        Engagement(
            id="project",
            name="Failover fixture",
            assistant_defaults=AssistantDefaults(
                harness_failover=failover or HarnessFailover()
            ),
        )
    )
    await store.create(_profile("codex", HarnessKind.CODEX_APP_SERVER, CODEX_MODEL))
    if with_claude:
        await store.create(
            _profile(
                "claude",
                HarnessKind.CLAUDE_AGENT_SDK,
                CLAUDE_MODEL,
                verified=claude_verified,
            )
        )
    if second_claude:
        await store.create(
            _profile("claude-2", HarnessKind.CLAUDE_AGENT_SDK, CLAUDE_MODEL)
        )
    chat = ChatService(
        store,
        provider_factory=lambda _profile: None,
        worker_id="worker",
        workspace_resolver=lambda _: tmp_path,
    )
    adapters = {kind: Adapter(kind) for kind in HarnessKind}
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda kind: adapters[kind],
    )
    runtime.bind_provider_subagents(chat.subagents)
    chat.subagents.bind_harness_runtime(runtime)
    chat.runtime_switcher.harness_runtime = runtime
    chat.goal_dispatcher = runtime.dispatch_running_goal
    env = Env(store, chat, runtime, adapters)
    start = runtime.start_chat_turn

    async def tracked(turn_id: str) -> asyncio.Task[None]:
        task = await start(turn_id)
        env.tasks.append(task)
        return task

    runtime.start_chat_turn = tracked  # type: ignore[method-assign]
    return env


async def _codex_chat_turn(env: Env, failure: BaseException) -> ChatSession:
    env.adapters[HarnessKind.CODEX_APP_SERVER].failures.append(failure)
    session, _turn, harness_turn = await env.runtime.prepare_chat(
        engagement_id="project",
        profile_id="codex",
        model=CODEX_MODEL,
        prompt="Map the attack surface.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        harness_reasoning_effort="medium",
    )
    await env.runtime.start_chat_turn(harness_turn.id)
    await env.settled()
    return await env.store.get(ChatSession, session.id)


def _usage_limit() -> HarnessTurnFailedError:
    return HarnessTurnFailedError(
        "Codex turn failed: You've hit your usage limit.",
        reason_code="quota_exhausted",
        vendor_error_info={"usageLimitExceeded": None},
    )


@pytest.mark.anyio
async def test_codex_usage_limit_continues_on_claude_sonnet(tmp_path):
    env = await _env(tmp_path)
    try:
        session = await _codex_chat_turn(env, _usage_limit())
        assert session.backend == ChatBackend.HARNESS
        assert session.harness_profile_id == "claude"
        assert session.model == CLAUDE_MODEL
        config = await chat_assistant_config(env.store, session)
        assert config["harness_reasoning_effort"] == "medium"
        assert config["subagent_harness_profile_id"] == "claude"
        assert config["subagent_model"] == CLAUDE_MODEL
        assert config["subagent_reasoning_effort"] == "low"

        claude = env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns
        assert len(claude) == 1
        model, prompt, options = claude[0]
        assert model == CLAUDE_MODEL
        assert options.get("reasoning_effort") == "medium"
        assert "Codex (Codex fixture) stopped at a usage or rate limit" in prompt
        assert "user: Map the attack surface." in prompt
        harness = await env.store.get(HarnessSession, session.harness_session_id)
        assert harness.metadata["provider_subagent"]["reasoning_effort"] == "low"

        turns = await env.store.list_session_entities(ChatTurn, session.id)
        assert len(turns) == 2
        second = await env.store.get(HarnessTurn, turns[1].harness_turn_id)
        assert second.metadata[TURN_MARK] == turns[0].harness_turn_id
        events = session.metadata[FAILOVER_KEY]
        assert [item["action"] for item in events] == ["switched"]
        assert events[0]["from"] == "codex" and events[0]["to"] == "claude"
    finally:
        await env.close()


def _claude_limit() -> BaseException:
    return _claude_turn_failure(
        SimpleNamespace(
            result="You've hit your weekly limit · resets Dec 5, 7am (UTC) · out of usage credits",
            api_error_status=429,
        )
    )


async def _claude_chat_turn(env: Env) -> ChatSession:
    env.adapters[HarnessKind.CLAUDE_AGENT_SDK].failures.append(_claude_limit())
    session, _turn, harness_turn = await env.runtime.prepare_chat(
        engagement_id="project",
        profile_id="claude",
        model=CLAUDE_MODEL,
        prompt="Review the findings.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    await env.runtime.start_chat_turn(harness_turn.id)
    await env.settled()
    return await env.store.get(ChatSession, session.id)


@pytest.mark.anyio
async def test_claude_limit_continues_on_another_claude_account_never_codex(tmp_path):
    # Codex is the operator's review-only harness: a limited Claude chat moves
    # to another Claude account.
    env = await _env(tmp_path, second_claude=True)
    try:
        session = await _claude_chat_turn(env)
        assert session.harness_profile_id == "claude-2"
        assert session.model == CLAUDE_MODEL
        assert env.adapters[HarnessKind.CODEX_APP_SERVER].turns == []
        claude = env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns
        assert len(claude) == 2
        assert (
            "Claude (Claude fixture) stopped at a usage or rate limit" in claude[1][1]
        )
        [event] = session.metadata[FAILOVER_KEY]
        assert (event["action"], event["from"], event["to"]) == (
            "switched",
            "claude",
            "claude-2",
        )
    finally:
        await env.close()


@pytest.mark.anyio
async def test_claude_limit_with_no_other_claude_account_stays_off_codex(tmp_path):
    env = await _env(tmp_path)
    try:
        session = await _claude_chat_turn(env)
        assert session.harness_profile_id == "claude"
        assert env.adapters[HarnessKind.CODEX_APP_SERVER].turns == []
        assert all(
            item.get("to") != "codex" for item in session.metadata.get(FAILOVER_KEY, [])
        )
    finally:
        await env.close()


@pytest.mark.parametrize(
    ("message", "status"),
    [
        ("You've hit your limit · resets 3pm (America/New_York)", None),
        ("You've hit your weekly limit · resets Dec 5, 7am (UTC)", 429),
    ],
)
def test_claude_plan_limit_text_is_spent_quota(message, status):
    failure = _claude_turn_failure(
        SimpleNamespace(result=message, api_error_status=status)
    )
    assert failure.reason_code == "quota_exhausted"
    assert not _harness_goal_retryable_failure(failure)


def test_claude_workspace_out_of_credits_is_spent_quota():
    failure = _claude_turn_failure(
        type(
            "Result",
            (),
            {
                "is_error": True,
                "subtype": "success",
                "result": "Your workspace is out of credits. Add credits to continue.",
                "errors": None,
            },
        )()
    )
    assert failure.reason_code == "quota_exhausted"


def test_claude_transient_429_remains_retryable():
    failure = _claude_turn_failure(
        SimpleNamespace(
            result="Too many requests. Try again shortly.", api_error_status=429
        )
    )
    assert failure.reason_code == "rate_limited"
    assert _harness_goal_retryable_failure(failure)


@pytest.mark.anyio
async def test_claude_weekly_quota_pauses_goal_on_lan_core(tmp_path):
    token = secrets.token_urlsafe(32)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))
        host = probe.getsockname()[0]
    assert not ipaddress.ip_address(host).is_loopback
    env = await _env(tmp_path)
    claude = env.adapters[HarnessKind.CLAUDE_AGENT_SDK]
    claude.failures.append(_claude_limit())
    created = await ChatGoalService(env.store, env.runtime).create_conversation(
        GoalConversationCreate(
            engagement_id="project",
            backend=ChatBackend.HARNESS,
            harness_profile_id="claude",
            model=CLAUDE_MODEL,
            tools_enabled=False,
            objective="Summarize the fixture notes",
            completion_criteria=["The summary is saved"],
        )
    )
    app = create_app(
        env.store,
        auth_token=token,
        harness_runtime_service=env.runtime,
        execution_data_root=tmp_path,
    )
    with socket.socket() as listener:
        listener.bind((host, 0))
        listener.listen()
        origin = f"http://{host}:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    if serving.done():
                        await serving
                        pytest.fail("Synthetic LAN Core did not start")
                    await asyncio.sleep(0.01)
            path = f"/api/v1/chat/sessions/{created.session.id}/goal"
            async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
                assert (await client.get(path)).status_code == 401
                headers = {"Authorization": f"Bearer {token}"}
                started = await client.post(
                    f"{path}/actions",
                    headers=headers,
                    json={
                        "action": "start",
                        "expected_revision": created.goal.revision,
                    },
                )
                assert started.status_code == 200, started.text
                await env.settled()
                assert await env.runtime.reconcile_idle_running_goals() == []
                assert await env.runtime.reconcile_idle_running_goals() == []
                refreshed = await client.get(path, headers=headers)
                assert refreshed.status_code == 200, refreshed.text
                goal = refreshed.json()
                assert goal["status"] == "paused"
                assert "weekly limit" in goal["blocked_reason"]
                assert GOAL_PROVIDER_RETRY not in goal["metadata"]
            [turn] = await env.store.list_session_entities(ChatTurn, created.session.id)
            harness_turn = await env.store.get(HarnessTurn, turn.harness_turn_id)
            assert (
                harness_turn.metadata["diagnostic"]["reason_code"] == "quota_exhausted"
            )
            assert len(claude.turns) == 1
            print(f"Disposable authenticated LAN Core: {origin}")
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=15)
            await env.close()


@pytest.mark.anyio
async def test_second_limit_stops_after_one_hop(tmp_path):
    env = await _env(tmp_path)
    try:
        env.adapters[HarnessKind.CLAUDE_AGENT_SDK].failures.append(
            HarnessTurnFailedError(
                "Claude turn failed: rate limited",
                reason_code="rate_limited",
                vendor_error_info={"api_error_status": 429},
            )
        )
        session = await _codex_chat_turn(env, _usage_limit())
        assert session.harness_profile_id == "claude"
        turns = await env.store.list_session_entities(ChatTurn, session.id)
        assert len(turns) == 2
        assert len(env.adapters[HarnessKind.CODEX_APP_SERVER].turns) == 1
        actions = [item["action"] for item in session.metadata[FAILOVER_KEY]]
        assert actions == ["switched", "exhausted"]
    finally:
        await env.close()


@pytest.mark.anyio
async def test_disabled_setting_leaves_the_chat_on_its_harness(tmp_path):
    env = await _env(tmp_path, failover=HarnessFailover(enabled=False))
    try:
        session = await _codex_chat_turn(env, _usage_limit())
        assert session.harness_profile_id == "codex"
        assert FAILOVER_KEY not in session.metadata
        assert env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns == []
    finally:
        await env.close()


@pytest.mark.anyio
async def test_unverified_fallback_is_refused_and_recorded(tmp_path):
    env = await _env(tmp_path, claude_verified=False)
    try:
        session = await _codex_chat_turn(env, _usage_limit())
        assert session.harness_profile_id == "codex"
        events = session.metadata[FAILOVER_KEY]
        assert events[-1]["action"] == "unavailable"
        assert "no successful turn" in events[-1]["summary"]
        assert env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns == []
    finally:
        await env.close()


@pytest.mark.anyio
async def test_no_other_harness_changes_nothing(tmp_path):
    env = await _env(tmp_path, with_claude=False)
    try:
        session = await _codex_chat_turn(env, _usage_limit())
        assert session.harness_profile_id == "codex"
        assert FAILOVER_KEY not in session.metadata
    finally:
        await env.close()


@pytest.mark.anyio
async def test_refusal_and_ordinary_failures_do_not_fail_over(tmp_path):
    env = await _env(tmp_path)
    try:
        session = await _codex_chat_turn(
            env,
            HarnessTurnFailedError(
                "Codex turn failed: sandbox denied", reason_code="tool_failed"
            ),
        )
        assert session.harness_profile_id == "codex"
        assert env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns == []
    finally:
        await env.close()


@pytest.mark.anyio
async def test_limited_goal_turn_continues_on_claude_and_keeps_running(tmp_path):
    from nebula.v3.chat_goals import (
        ChatGoalService,
        GoalConversationCreate,
        GoalWrite,
    )
    from nebula.v3.domain import ChatGoalStatus

    env = await _env(tmp_path)
    try:
        goals = ChatGoalService(env.store, env.runtime)
        created = await goals.create_conversation(
            GoalConversationCreate(
                engagement_id="project",
                backend=ChatBackend.HARNESS,
                harness_profile_id="codex",
                model=CODEX_MODEL,
                harness_reasoning_effort="medium",
                objective="Validate one synthetic candidate",
                step_budget=2,
                completion_criteria=["Evidence is saved"],
            )
        )
        session = created.session
        env.adapters[HarnessKind.CODEX_APP_SERVER].failures.append(_usage_limit())
        goal = await goals.get(session.id)
        await goals.write(
            session.id, GoalWrite(expected_revision=goal.revision, action="start")
        )
        assert await env.runtime.dispatch_running_goal(session.id, "Begin")
        await env.settled()

        session = await env.store.get(ChatSession, session.id)
        assert session.harness_profile_id == "claude"
        assert session.model == CLAUDE_MODEL
        claude = env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns
        assert claude, "the goal did not continue on Claude"
        assert "Codex (Codex fixture) stopped at a usage or rate limit" in claude[0][1]
        assert claude[0][2].get("reasoning_effort") == "medium"
        events = session.metadata[FAILOVER_KEY]
        assert events[0]["action"] == "switched"
        assert events[0]["goal_id"] == goal.id
        goal = await goals.get(session.id)
        assert goal.status != ChatGoalStatus.PAUSED or (
            "usage" not in (goal.blocked_reason or "")
        ), goal.blocked_reason
    finally:
        await env.close()


async def _butler_chat_turn(env: Env, *, check_case: str | None = None) -> ChatSession:
    """A Butler chat on Claude at high effort whose turn stops at a limit."""

    from nebula.v3.butler_sessions import DEFAULT_RUNTIME_FOCUS, record_focus_runtime

    env.adapters[HarnessKind.CLAUDE_AGENT_SDK].failures.append(_claude_limit())
    session, _turn, harness_turn = await env.runtime.prepare_chat(
        engagement_id="project",
        profile_id="claude",
        model=CLAUDE_MODEL,
        prompt="Which chats need me?",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        harness_reasoning_effort="high",
    )
    metadata = {**session.metadata, "control_assistant": True}
    if check_case:
        metadata["butler_recovery_case_id"] = check_case
    session = await env.store.update(
        ChatSession,
        session.id,
        {"metadata": metadata},
        expected_revision=session.revision,
    )
    await record_focus_runtime(env.store, session, DEFAULT_RUNTIME_FOCUS)
    await env.runtime.start_chat_turn(harness_turn.id)
    await env.settled()
    return await env.store.get(ChatSession, session.id)


@pytest.mark.anyio
async def test_butler_limit_moves_to_another_claude_account_with_its_own_runtime(
    tmp_path,
):
    from nebula.v3.butler_sessions import DEFAULT_RUNTIME_FOCUS, focus_runtime_id
    from nebula.v3.domain import ButlerFocusRuntime

    env = await _env(tmp_path, second_claude=True)
    try:
        session = await _butler_chat_turn(env)
        assert session.harness_profile_id == "claude-2"
        config = await chat_assistant_config(env.store, session, butler_default=False)
        # Butler keeps its own effort, not the project's failover runtime.
        assert config["harness_reasoning_effort"] == "high"
        assert env.adapters[HarnessKind.CODEX_APP_SERVER].turns == []
        claude = env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns
        assert len(claude) == 2
        assert claude[1][2].get("reasoning_effort") == "high"
        turns = await env.store.list_session_entities(ChatTurn, session.id)
        continued = await env.store.get(HarnessTurn, turns[1].harness_turn_id)
        assert continued.metadata[TURN_MARK] == turns[0].harness_turn_id
        harness = await env.store.get(HarnessSession, continued.harness_session_id)
        assert harness.harness_profile_id == "claude-2"
        [event] = session.metadata[FAILOVER_KEY]
        assert (event["action"], event["from"], event["to"]) == (
            "switched",
            "claude",
            "claude-2",
        )
        shared = await env.store.get(
            ButlerFocusRuntime, focus_runtime_id(DEFAULT_RUNTIME_FOCUS)
        )
        assert shared.profile_id == "claude-2"
    finally:
        await env.close()


@pytest.mark.anyio
async def test_butler_check_chat_keeps_its_own_fallback(tmp_path):
    env = await _env(tmp_path, second_claude=True)
    try:
        session = await _butler_chat_turn(env, check_case="case-1")
        assert session.harness_profile_id == "claude"
        assert FAILOVER_KEY not in session.metadata
        assert len(env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns) == 1
    finally:
        await env.close()


async def _say(env: Env, chat_id: str | None, profile_id: str, prompt: str):
    model = CODEX_MODEL if profile_id == "codex" else CLAUDE_MODEL
    chat, _owner, turn = await env.runtime.prepare_chat(
        engagement_id="project",
        profile_id=profile_id,
        model=model,
        prompt=prompt,
        chat_session_id=chat_id,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    await env.runtime.start_chat_turn(turn.id)
    await env.settled()
    return (
        await env.store.get(ChatSession, chat.id),
        await env.store.get(HarnessTurn, turn.id),
    )


async def _switch_to_claude(env: Env, chat: ChatSession) -> ChatSession:
    return await update_chat_assistant_config(
        env.store,
        chat,
        ChatAssistantConfigPatch(
            backend="harness", profile_id="claude", model=CLAUDE_MODEL
        ),
        expected_revision=chat.revision,
        workspace_resolver=lambda _: None,
    )


@pytest.mark.anyio
async def test_settings_switch_hands_the_conversation_over_once(tmp_path):
    env = await _env(tmp_path)
    try:
        chat, _ = await _say(env, None, "codex", "The staging host is blue-7.")
        chat = await _switch_to_claude(env, chat)
        assert chat.harness_profile_id == "claude"
        await _say(env, chat.id, "claude", "Which host was it?")
        await _say(env, chat.id, "claude", "And its port?")
        first, second = [
            turn[1] for turn in env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns
        ]
        assert first.count("user: The staging host is blue-7.") == 1
        assert "Nebula conversation handoff" not in second
    finally:
        await env.close()


@pytest.mark.anyio
async def test_settings_switch_of_an_empty_chat_hands_nothing_over(tmp_path):
    env = await _env(tmp_path)
    try:
        session = await env.runtime.create_session(
            engagement_id="project",
            profile_id="codex",
            model=CODEX_MODEL,
            mcp_server_ids=[],
            tools_enabled=True,
        )
        chat = await env.store.create(
            ChatSession(
                engagement_id="project",
                title="Empty",
                backend=ChatBackend.HARNESS,
                harness_profile_id="codex",
                harness_session_id=session.id,
                model=CODEX_MODEL,
            )
        )
        chat = await _switch_to_claude(env, chat)
        assert chat.metadata["harness_context_handoff_pending"] is False
        await _say(env, chat.id, "claude", "Hello.")
        [(_, prompt, _options)] = env.adapters[HarnessKind.CLAUDE_AGENT_SDK].turns
        assert "Nebula conversation handoff" not in prompt
    finally:
        await env.close()


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["switch", "edit"])
async def test_handoff_survives_a_turn_that_never_connected(
    tmp_path, monkeypatch, change
):
    env = await _env(tmp_path)
    try:
        chat, _ = await _say(env, None, "codex", "The staging host is blue-7.")
        if change == "edit":
            chat = await env.runtime.rewind_chat_session(chat)
        target = "codex" if change == "edit" else "claude"
        adapter = env.adapters[
            HarnessKind.CODEX_APP_SERVER
            if change == "edit"
            else HarnessKind.CLAUDE_AGENT_SDK
        ]

        async def unavailable(_request):
            raise HarnessTransportError("the vendor process did not start")

        with monkeypatch.context() as patched:
            patched.setattr(adapter, "open", unavailable)
            chat, failed = await _say(env, chat.id, target, "Which host was it?")
        assert failed.status.value == "interrupted"

        delivered = len(adapter.turns)
        await _say(env, chat.id, target, "Try again.")
        await _say(env, chat.id, target, "And its port?")
        first, second = [turn[1] for turn in adapter.turns[delivered:]]
        assert first.count("user: The staging host is blue-7.") == 1
        assert "Nebula conversation handoff" not in second
    finally:
        await env.close()


@pytest.mark.anyio
async def test_retry_restarts_a_failed_butler_turn_but_not_its_own_checks(tmp_path):
    env = await _env(tmp_path)
    try:
        env.adapters[HarnessKind.CLAUDE_AGENT_SDK].failures.append(
            HarnessTurnFailedError(
                "API Error: 500", reason_code="dependency_unavailable"
            )
        )
        chat, _owner, turn = await env.runtime.prepare_chat(
            engagement_id="project",
            profile_id="claude",
            model=CLAUDE_MODEL,
            prompt="Status?",
            chat_session_id=None,
            harness_session_id=None,
            mcp_server_ids=[],
            control_assistant=True,
        )
        await env.runtime.start_chat_turn(turn.id)
        await env.settled()
        again = await env.runtime.retry_turn(turn.id)
        await env.settled()
        again = await env.store.get(HarnessTurn, again.id)
        assert again.status.value == "complete"
        assert again.chat_session_id == chat.id
        assert again.metadata["retry_of_turn_id"] == turn.id

        failed = await env.store.get(HarnessTurn, turn.id)
        await env.store.update(
            HarnessTurn,
            failed.id,
            {"metadata": {**failed.metadata, "butler_recovery_case_id": "case"}},
            expected_revision=failed.revision,
        )
        with pytest.raises(HarnessStateError, match="own checks"):
            await env.runtime.retry_turn(failed.id)
    finally:
        await env.close()
