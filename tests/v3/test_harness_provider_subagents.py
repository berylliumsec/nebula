"""Harness chats delegating to a Nebula provider model as a subagent."""

from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from sqlalchemy import select

from nebula.v3.chat import ChatConfigurationError, ChatPrivacyError, ChatService
from nebula.v3.credentials import CredentialStore
from nebula.v3.database import OperationEventRow
from nebula.v3.mission_delegation import DelegatedMissionService
from nebula.v3.domain import (
    ChatBackend,
    ChatMessage,
    ChatQueue,
    ChatSession,
    ChatSubagent,
    ChatSubagentMessage,
    ChatSubagentMessageStatus,
    ChatSubagentStatus,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    HarnessKind,
    HarnessCapabilities,
    HarnessModelOptions,
    HarnessProfile,
    HarnessRuntimeOption,
    HarnessSession,
    HarnessTurn,
    HarnessTurnStatus,
    NativeHookExecution,
    ProviderCapabilityVerification,
    ProviderProfile,
    ProviderVerificationStatus,
    ScopePolicy,
    AgentRun,
    RunBackend,
    RunBudget,
    RunStatus,
    Task,
    TaskStatus,
    ToolCall,
    ToolCallStatus,
)
from nebula.v3.harnesses import (
    AdapterOpenRequest,
    HarnessAdapter,
    HarnessConnection,
    HarnessEvent,
    HarnessRuntimeService,
    _gateway_subagent_tools,
    _harness_developer_instructions,
    _portable_gateway_tool_name,
    _session_native_capabilities,
)
from nebula.v3.providers import (
    ModelCapabilities,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    ProviderConfig,
    ProviderHealth,
    ProviderKind,
    ToolCall as ModelToolCall,
    ToolChoice,
)
from nebula.v3.storage import NebulaStore

CHILD_MARKER = "You are a subagent."
SUBAGENT_TOOLS = {
    "subagent.capabilities",
    "subagent.start",
    "subagent.wait",
    "subagent.list",
    "subagent.message",
    "subagent.stop",
}

Script = Callable[["ScriptedConnection", str], Awaitable[str]]


class ChildProvider(ModelProvider):
    """Answer subagent turns from a script, optionally held behind a gate."""

    def __init__(self, provider_id: str = "provider", *, local: bool = True) -> None:
        super().__init__(
            ProviderConfig(
                id=provider_id,
                kind=ProviderKind.OPENAI_COMPATIBLE,
                base_url="http://127.0.0.1:8000/v1"
                if local
                else "https://provider.invalid/v1",
                default_model="model-a",
                model_allowlist=["model-a"],
                local=local,
                capabilities=ModelCapabilities(
                    streaming=True, tools=True, strict_tools=True
                ),
            )
        )
        # Final answers, or a scripted routing response such as a message to
        # the parent.
        self.answers: list[str | ModelResponse] = []
        self.requests: list[ModelRequest] = []
        self.gate: asyncio.Event | None = None

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if request.metadata.get("operation") == "conversation_naming":
            return self._response("Named")
        if CHILD_MARKER not in (request.instructions or ""):
            raise AssertionError("only subagent turns reach this provider")
        self.requests.append(request)
        if self.gate is not None:
            await self.gate.wait()
        if not self.answers:
            raise AssertionError("child script was exhausted")
        if isinstance(self.answers[0], ModelResponse):
            return self.answers.pop(0)  # type: ignore[return-value]
        if request.tool_choice != ToolChoice.NONE:
            # Every subagent routes tools, so a scripted answer first
            # finishes routing. The synthesis keeps its tools declared with
            # calling off.
            return ModelResponse(
                provider_id=self.config.id,
                model="model-a",
                tool_calls=[
                    ModelToolCall(
                        id=f"finish{len(self.requests)}",
                        name="finish_response",
                        arguments={},
                    )
                ],
                usage=ModelUsage(input_tokens=2, output_tokens=1, total_tokens=3),
                finish_reason="tool_calls",
            )
        return self._response(str(self.answers.pop(0)))

    def _response(self, text: str) -> ModelResponse:
        return ModelResponse(
            provider_id=self.config.id,
            model="model-a",
            text=text,
            usage=ModelUsage(input_tokens=2, output_tokens=1, total_tokens=3),
            finish_reason="stop",
        )

    async def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider_id=self.config.id, healthy=True, models=["model-a"]
        )


class ScriptedConnection(HarnessConnection):
    adapter_version = "test/scripted"

    def __init__(
        self, request: AdapterOpenRequest, runtime: HarnessRuntimeService
    ) -> None:
        self.request = request
        self.runtime = runtime
        self.external_session_id = request.session.external_session_id
        self.prompts: list[str] = []
        self.steered: list[str] = []
        self.script: Script | None = None
        self.interrupted = False

    async def call(self, tool: str, /, **arguments) -> dict:
        return await self.runtime._gateway_call(self.request.session, tool, arguments)

    async def run_turn(
        self, prompt: str, *, model: str, images=None
    ) -> AsyncIterator[HarnessEvent]:
        del model, images
        self.prompts.append(prompt)
        self.external_session_id = self.external_session_id or "vendor-thread"
        yield HarnessEvent(
            type="started",
            external_session_id=self.external_session_id,
            external_turn_id=f"vendor-turn-{len(self.prompts)}",
        )
        answer = await self.script(self, prompt) if self.script else "Done."
        yield HarnessEvent(type="message_delta", delta=answer)
        yield HarnessEvent(type="completed", message=answer)

    async def steer(self, text: str) -> None:
        self.steered.append(text)

    async def interrupt(self) -> None:
        self.interrupted = True

    async def close(self) -> None:
        pass


class ScriptedAdapter(HarnessAdapter):
    kind = HarnessKind.CODEX_APP_SERVER

    def __init__(self) -> None:
        self.runtime: HarnessRuntimeService | None = None
        self.opens: list[AdapterOpenRequest] = []
        self.connections: list[ScriptedConnection] = []
        self.script: Script | None = None

    async def probe(self, profile, credential_store):  # pragma: no cover - unused
        raise AssertionError("probe is not used")

    async def open(self, request: AdapterOpenRequest) -> HarnessConnection:
        assert self.runtime is not None
        self.opens.append(request)
        connection = ScriptedConnection(request, self.runtime)
        connection.script = self.script
        self.connections.append(connection)
        return connection


async def _setup(
    tmp_path: Path,
    *,
    providers: dict[str, ChildProvider] | None = None,
    local_only_project: bool = False,
):
    store = NebulaStore(tmp_path / "nebula.db")
    project = await store.create(Engagement(id="project", name="Provider subagents"))
    if local_only_project:
        policy = await store.create(
            ScopePolicy(id="policy", engagement_id=project.id, local_only=True)
        )
        project = await store.update(
            Engagement,
            project.id,
            {"scope_policy_id": policy.id},
            expected_revision=project.revision,
        )
    harness = await store.create(
        HarnessProfile(
            id="codex",
            name="Codex fixture",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="gpt-test",
            privacy={"local_only": True, "permits_sensitive_data": True},
        )
    )
    providers = providers or {"provider": ChildProvider()}
    for provider_id, provider in providers.items():
        (
            await store.create(
                ProviderProfile(
                    id=provider_id,
                    name=provider_id.title(),
                    provider_type="vllm" if provider.config.local else "openrouter",
                    is_local=provider.config.local,
                    model_allowlist=["model-a", "model-unverified"],
                    capabilities={"streaming": True, "tool_calling": True},
                    capability_verifications={
                        "model-a": ProviderCapabilityVerification(
                            model="model-a", status=ProviderVerificationStatus.VERIFIED
                        )
                    },
                    privacy={"permits_sensitive_data": provider_id != "closed"},
                )
            )
        )
    chat = ChatService(
        store,
        provider_factory=lambda profile: providers[profile.id],
        worker_id="worker",
    )
    adapter = ScriptedAdapter()
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: adapter,
    )
    adapter.runtime = runtime
    runtime.bind_provider_subagents(chat.subagents)
    chat.subagents.bind_harness_runtime(runtime)
    return store, project, harness, chat, adapter, runtime


SETTING = {"provider_profile_id": "provider", "model": "model-a"}


@pytest.mark.parametrize("butler", [False, True])
async def test_harness_delegates_to_harness_and_reuses_child_for_another_round(
    tmp_path, butler: bool
):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        setting = {"harness_profile_id": harness.id, "model": "gpt-test"}
        seen: dict = {}

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            if "Count route files" in prompt:
                return "Found three routes."
            if "after your last report" in prompt:
                return "The correction is complete."
            seen["capabilities"] = _payload(
                await connection.call("subagent.capabilities")
            )
            started = _payload(
                await connection.call(
                    "subagent.start", task="Count route files", name="Routes"
                )
            )
            seen["started"] = started
            seen["first"] = _payload(await connection.call("subagent.wait"))
            seen["message"] = _payload(
                await connection.call(
                    "subagent.message",
                    subagent_id=started["subagent_id"],
                    message="Correct the summary.",
                )
            )
            seen["second"] = _payload(await connection.call("subagent.wait"))
            return "The child completed both rounds."

        adapter.script = script
        parent, _, turn = await runtime.prepare_chat(
            engagement_id=project.id,
            profile_id=harness.id,
            model="gpt-test",
            prompt="Delegate the work.",
            chat_session_id=None,
            harness_session_id=None,
            mcp_server_ids=[],
            provider_subagent=setting,
            control_assistant=butler,
        )
        await (await runtime.start_chat_turn(turn.id))
        assert (
            await store.get(HarnessTurn, turn.id)
        ).status == HarnessTurnStatus.COMPLETE, (
            (await store.get(HarnessTurn, turn.id)).error,
            seen,
        )
        record = await store.get(ChatSubagent, seen["started"]["subagent_id"])
        child = await store.get(ChatSession, record.child_session_id)
        assert child.backend == ChatBackend.HARNESS
        assert child.harness_profile_id == harness.id
        assert child.parent_session_id == parent.id
        assert record.harness_profile_id == harness.id
        assert record.rounds == 2
        assert record.status == ChatSubagentStatus.COMPLETED
        assert seen["capabilities"]["runtime"] == "harness"
        assert seen["capabilities"]["subagents"]["available"] is True
        assert seen["capabilities"]["subagents"]["child_delegation_available"] is True
        assert "notes.write" in seen["capabilities"]["tool_names"]
        assert seen["first"]["subagents"][0]["report"] == "Found three routes."
        assert seen["message"]["delivery"] == "new_round"
        assert seen["second"]["subagents"][0]["report"] == "The correction is complete."

    (await scenario())


async def test_harness_child_inherits_the_parents_daybreak_access(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        harness = await store.update(
            HarnessProfile,
            harness.id,
            {
                "capabilities": HarnessCapabilities(
                    models=["gpt-test"],
                    model_options=[
                        HarnessModelOptions(
                            model="gpt-test",
                            cyber_access_programs=["daybreakBlue"],
                        )
                    ],
                )
            },
            expected_revision=harness.revision,
        )
        seen: dict = {}

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            if "Probe the parser" in prompt:
                return "Probed."
            seen["started"] = _payload(
                await connection.call("subagent.start", task="Probe the parser")
            )
            _payload(await connection.call("subagent.wait"))
            return "Done."

        adapter.script = script
        _, _, turn = await runtime.prepare_chat(
            engagement_id=project.id,
            profile_id=harness.id,
            model="gpt-test",
            prompt="Delegate the probe.",
            chat_session_id=None,
            harness_session_id=None,
            mcp_server_ids=[],
            provider_subagent={"harness_profile_id": harness.id, "model": "gpt-test"},
            harness_cyber_access_program="daybreakBlue",
        )
        await (await runtime.start_chat_turn(turn.id))
        record = await store.get(ChatSubagent, seen["started"]["subagent_id"])
        child = await store.get(ChatSession, record.child_session_id)
        vendor = await store.get(HarnessSession, child.harness_session_id)
        # Without it Codex's cybersecurity filter can pause the child's work.
        assert vendor.metadata["runtime_options"]["cyber_access_program"] == (
            "daybreakBlue"
        )

    (await scenario())


async def test_harness_subagent_stop_cancels_its_harness_turn(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        gate = asyncio.Event()
        seen: dict = {}

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            if "Wait for the stop" in prompt:
                await gate.wait()
                return "This child should have stopped."
            started = _payload(
                await connection.call(
                    "subagent.start", task="Wait for the stop", name="Stopped child"
                )
            )
            seen["id"] = started["subagent_id"]
            seen["stopped"] = _payload(
                await connection.call(
                    "subagent.stop", subagent_id=started["subagent_id"]
                )
            )
            return "Stopped the child."

        adapter.script = script
        _, _, parent_turn = await _prepare(
            runtime,
            project,
            harness,
            "Start and stop.",
            setting={"harness_profile_id": harness.id, "model": "gpt-test"},
        )
        await (await runtime.start_chat_turn(parent_turn.id))
        record = await store.get(ChatSubagent, seen["id"])
        child_turn = await store.get(ChatTurn, record.child_turn_id)
        assert seen["stopped"]["status"] == "stopped"
        assert record.status == ChatSubagentStatus.STOPPED
        assert child_turn.harness_turn_id
        assert (
            await store.get(HarnessTurn, child_turn.harness_turn_id)
        ).status == HarnessTurnStatus.CANCELLED
        gate.set()

    (await scenario())


async def _prepare(runtime, project, harness, prompt, *, chat_id=None, setting=SETTING):
    return await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model=None,
        prompt=prompt,
        chat_session_id=chat_id,
        harness_session_id=None,
        mcp_server_ids=[],
        provider_subagent=setting,
    )


async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.01)


async def _until_saved(store, kind, entity_id, check, timeout: float = 5.0) -> None:
    """Wait until the saved entity satisfies ``check``; the store is async."""

    deadline = asyncio.get_running_loop().time() + timeout
    while not check(await store.get(kind, entity_id)):
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.01)


def _payload(response: dict) -> dict:
    assert response["isError"] is False, response
    return json.loads(response["content"][0]["text"])


async def _messages(store: NebulaStore, session_id: str) -> list[ChatMessage]:
    return sorted(
        (
            item
            for item in (await store.list_entities(ChatMessage, limit=1_000))
            if item.session_id == session_id
        ),
        key=lambda item: item.sequence,
    )


async def test_harness_delegates_to_provider_model_and_waits_for_report(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = ["Found 3 route files."]
        seen: dict = {}

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            started = _payload(
                await connection.call(
                    "subagent.start",
                    task="Count the route files.",
                    name="Count routes",
                )
            )
            seen["started"] = started
            waited = _payload(await connection.call("subagent.wait"))
            seen["waited"] = waited
            listed = _payload(await connection.call("subagent.list"))
            seen["listed"] = listed
            return "There are three route files."

        adapter.script = script
        parent_chat, chat_turn, turn = await _prepare(
            runtime, project, harness, "Split the work."
        )
        await (await runtime.start_chat_turn(turn.id))

        assert (
            await store.get(HarnessTurn, turn.id)
        ).status == HarnessTurnStatus.COMPLETE, (
            await store.get(HarnessTurn, turn.id)
        ).error
        assert seen["started"]["model"] == "model-a"
        report = seen["waited"]["subagents"][0]
        assert report["report"] == "Found 3 route files."
        assert seen["waited"]["still_running"] == []
        assert seen["listed"]["subagents"][0]["status"] == "completed"

        (record,) = await store.list_entities(ChatSubagent)
        assert record.parent_backend == ChatBackend.HARNESS
        assert record.parent_session_id == parent_chat.id
        assert record.parent_turn_id == chat_turn.id
        assert (record.provider_profile_id, record.model) == ("provider", "model-a")
        assert record.status == ChatSubagentStatus.COMPLETED
        # The harness read the report through subagent.wait.
        assert record.reported_at is not None
        child_session = await store.get(ChatSession, record.child_session_id)
        assert child_session.backend == ChatBackend.PROVIDER
        assert child_session.provider_profile_id == "provider"
        assert child_session.model == "model-a"
        assert child_session.parent_session_id == parent_chat.id
        # Children never get delegation tools of their own.
        assert not any(
            "subagent" in tool.name for tool in child.requests[0].tools or []
        )

        # Each gateway call is a durable tool call on the harness turn.
        calls = [
            item
            for item in (await store.list_entities(ToolCall, limit=100))
            if item.chat_turn_id == chat_turn.id
        ]
        assert sorted(item.tool_name for item in calls) == [
            "subagent.list",
            "subagent.start",
            "subagent.wait",
        ]
        assert {item.status for item in calls} == {ToolCallStatus.COMPLETE}

        # Once the harness turn ends the report is posted for the operator.
        await _until_saved(
            store,
            ChatSubagent,
            record.id,
            lambda saved: saved.result_message_id is not None,
        )
        messages = await _messages(store, parent_chat.id)
        assert messages[-2].content == "There are three route files."
        assert messages[-1].metadata["kind"] == "subagent_result"
        assert messages[-1].content.startswith("Subagent finished: Count routes")
        view = await chat.subagents.view((await store.get(ChatSubagent, record.id)))
        assert view["model"] == "model-a"
        assert view["parent_backend"] == "harness"
        await chat.shutdown()

    (await scenario())


async def test_harness_mission_supervisor_uses_chat_gateway_and_records_child(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child_provider = chat.provider_factory(
            (await store.get(ProviderProfile, "provider"))
        )
        child_provider.answers = ["Route count complete."]
        calls = 0

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            nonlocal calls
            calls += 1
            if calls > 1:
                return "Final Mission result."
            catalog = _payload(await connection.call("subagent.capabilities"))
            assert catalog["subagents"]["available"] is True
            assert catalog["subagents"]["selected"] is True
            _payload(
                await connection.call(
                    "subagent.start",
                    task="Count routes",
                    name="Counter",
                    capabilities={"tool_names": []},
                )
            )
            result = _payload(await connection.call("subagent.wait"))
            assert result["subagents"][0]["report"] == "Route count complete."
            return "First supervisor result."

        adapter.script = script
        service = DelegatedMissionService(store, chat, runtime)
        run = await service.start(
            engagement_id=project.id,
            name="Harness route review",
            objective="Review routes",
            backend=RunBackend.HARNESS,
            provider_id=None,
            harness_profile_id=harness.id,
            harness_session_id=None,
            model=harness.default_model,
            subagent_provider_id="provider",
            subagent_model="model-a",
            mcp_server_ids=[],
            stages=[],
            budget=RunBudget(max_concurrency=2),
            tools_enabled=False,
            allow_cloud_tool_results=True,
        )
        await _until_saved(
            store,
            type(run),
            run.id,
            lambda saved: saved.status in {RunStatus.COMPLETE, RunStatus.FAILED},
        )
        final = await store.get(type(run), run.id)
        assert final.status == RunStatus.COMPLETE, final.metadata.get("final_summary")
        assert final.metadata["final_summary"] == "Final Mission result."
        tasks = await store.find_entities(Task, {"run_id": run.id})
        assert {task.status for task in tasks} == {TaskStatus.COMPLETE}
        assert len(tasks) == 2
        assert calls == 2
        # The operator's consent to share project knowledge covers the last turn.
        last = await store.get(ChatTurn, final.metadata["supervisor_chat_turn_id"])
        assert last.request_snapshot["cloud_knowledge_confirmed"] is True
        await service.shutdown()
        await chat.shutdown()

    (await scenario())


@pytest.mark.parametrize("operator_message", ["still being answered", "other model"])
async def test_mission_finishes_after_the_operator_writes_in_its_supervisor_chat(
    tmp_path, operator_message: str
):
    store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
    child_provider = chat.provider_factory(await store.get(ProviderProfile, "provider"))
    child_provider.answers = ["Route count complete."]
    child_provider.gate = asyncio.Event()
    answer = asyncio.Event()
    prompts: list[str] = []

    async def script(connection: ScriptedConnection, prompt: str) -> str:
        prompts.append(prompt)
        if "All delegated work has settled" in prompt:
            return "Final Mission result."
        if "How is it going?" in prompt:
            await answer.wait()
            return "The count is still running."
        _payload(
            await connection.call(
                "subagent.start",
                task="Count routes",
                name="Counter",
                capabilities={"tool_names": []},
            )
        )
        return "Started a subagent."

    adapter.script = script
    service = DelegatedMissionService(store, chat, runtime)
    run = await service.start(
        engagement_id=project.id,
        name="Harness route review",
        objective="Review routes",
        backend=RunBackend.HARNESS,
        provider_id=None,
        harness_profile_id=harness.id,
        harness_session_id=None,
        model=harness.default_model,
        subagent_provider_id="provider",
        subagent_model="model-a",
        mcp_server_ids=[],
        stages=[],
        budget=RunBudget(max_concurrency=2),
        tools_enabled=False,
        allow_cloud_tool_results=False,
    )
    await _until_saved(
        store,
        ChatTurn,
        run.metadata["supervisor_chat_turn_id"],
        lambda saved: saved.status == ChatTurnStatus.COMPLETE,
    )
    changed = operator_message == "other model"
    _, _, asked = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=harness.id,
        model="gpt-other" if changed else "gpt-test",
        prompt="How is it going?",
        chat_session_id=run.metadata["supervisor_chat_session_id"],
        harness_session_id=None,
        mcp_server_ids=[],
        provider_subagent=SETTING,
    )
    await runtime.start_chat_turn(asked.id)
    if changed:
        answer.set()
        await _until_saved(
            store,
            ChatTurn,
            asked.chat_turn_id,
            lambda saved: saved.status == ChatTurnStatus.COMPLETE,
        )
    child_provider.gate.set()
    if not changed:
        await _until_saved(
            store,
            ChatSubagent,
            (await store.list_entities(ChatSubagent))[0].id,
            lambda saved: saved.status == ChatSubagentStatus.COMPLETED,
        )
        # Longer than the Mission's own polling interval.
        await asyncio.sleep(0.6)
        assert (await store.get(type(run), run.id)).status == RunStatus.RUNNING
        answer.set()
    await _until_saved(
        store,
        type(run),
        run.id,
        lambda saved: saved.status not in {RunStatus.RUNNING, RunStatus.QUEUED},
        timeout=10,
    )
    final = await store.get(type(run), run.id)
    assert final.status == RunStatus.COMPLETE, final.metadata.get("final_summary")
    assert final.metadata["final_summary"] == "Final Mission result."
    await service.shutdown()
    await runtime.shutdown()
    await chat.shutdown()


async def test_harness_supervisor_can_narrow_one_child_capability_set(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        chat.workspace_resolver = lambda _: tmp_path
        hook_dir = tmp_path / ".agents" / "hooks" / "audit"
        hook_dir.mkdir(parents=True)
        executable = hook_dir / "run.sh"
        executable.write_text("#!/bin/sh\ncat >/dev/null\n", encoding="utf-8")
        executable.chmod(0o700)
        (hook_dir / "hook.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "name": "Audit",
                    "events": ["chat.turn.completed"],
                    "command": ["run.sh"],
                    "side_effects": "none",
                }
            ),
            encoding="utf-8",
        )
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = ["Done."]

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            available = _payload(await connection.call("subagent.capabilities"))
            assert "notes.write" in available["tool_names"]
            assert available["mcp_servers"] == []
            assert [item["id"] for item in available["hooks"]] == ["audit"]
            _payload(
                await connection.call(
                    "subagent.start",
                    task="Check one thing",
                    capabilities={
                        "tool_names": [],
                        "mcp_server_ids": [],
                        "hook_ids": ["audit"],
                        "include_knowledge": True,
                        "command_runtime": False,
                    },
                )
            )
            _payload(await connection.call("subagent.wait"))
            return "Done."

        adapter.script = script
        _, _, turn = await _prepare(runtime, project, harness, "Delegate a check")
        await (await runtime.start_chat_turn(turn.id))
        assert (
            await store.get(HarnessTurn, turn.id)
        ).status == HarnessTurnStatus.COMPLETE, (
            await store.get(HarnessTurn, turn.id)
        ).error
        names = {tool.name for tool in child.requests[0].tools or []}
        assert "notes.write" not in names
        assert {"message_parent", "read_parent_messages"} <= names
        (record,) = await store.list_entities(ChatSubagent)
        assert record.parent_request["capabilities"] == {
            "tool_names": [],
            "mcp_server_ids": [],
            "hook_ids": ["audit"],
            "include_knowledge": True,
            "command_runtime": False,
        }
        assert record.parent_request["include_knowledge"] is True
        assert record.parent_request["tools_enabled"] is False
        assert any(
            item.chat_turn_id == record.child_turn_id
            and item.event_name == "chat.turn.completed"
            and item.status == "complete"
            for item in (await store.list_entities(NativeHookExecution))
        )
        await chat.shutdown()

    (await scenario())


async def test_late_report_reaches_the_harness_at_its_next_turn(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = ["Cookies lack SameSite."]
        child.gate = asyncio.Event()

        async def delegate(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            _payload(
                await connection.call(
                    "subagent.start",
                    task="Review the auth module.",
                    context="Focus on session cookies.",
                )
            )
            return "Started a review."

        adapter.script = delegate
        parent_chat, _, turn = await _prepare(runtime, project, harness, "Review auth.")
        await (await runtime.start_chat_turn(turn.id))
        (record,) = await store.list_entities(ChatSubagent)
        assert record.status == ChatSubagentStatus.RUNNING

        child.gate.set()
        await _until_saved(
            store,
            ChatSubagent,
            record.id,
            lambda saved: saved.result_message_id is not None,
        )
        assert (await store.get(ChatSubagent, record.id)).reported_at is None
        assert "Focus on session cookies." in child.requests[0].messages[-1].content

        async def follow_up(connection: ScriptedConnection, prompt: str) -> str:
            del connection, prompt
            return "Noted."

        adapter.script = follow_up
        adapter.connections[0].script = follow_up
        _, _, second = await _prepare(
            runtime, project, harness, "What did it find?", chat_id=parent_chat.id
        )
        assert "Cookies lack SameSite." in second.prompt
        assert "arrived after your last turn" in second.prompt
        # Received only once the vendor accepts the prompt carrying it.
        assert (await store.get(ChatSubagent, record.id)).reported_at is None
        await (await runtime.start_chat_turn(second.id))
        assert "Cookies lack SameSite." in adapter.connections[0].prompts[-1]
        assert (await store.get(ChatSubagent, record.id)).reported_at is not None

        # A report is handed over once.
        _, _, third = await _prepare(
            runtime, project, harness, "Anything else?", chat_id=parent_chat.id
        )
        assert "Cookies lack SameSite." not in third.prompt
        await (await runtime.start_chat_turn(third.id))
        await chat.shutdown()

    (await scenario())


async def test_wait_is_bounded_and_reports_what_is_still_running(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = ["Late answer."]
        child.gate = asyncio.Event()
        seen: dict = {}

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            started = _payload(
                await connection.call("subagent.start", task="Take a while.")
            )
            seen["waited"] = _payload(
                await connection.call(
                    "subagent.wait",
                    subagent_ids=[started["subagent_id"]],
                    timeout_seconds=1,
                )
            )
            return "Moving on."

        adapter.script = script
        _, _, turn = await _prepare(runtime, project, harness, "Delegate slowly.")
        await asyncio.wait_for(await runtime.start_chat_turn(turn.id), timeout=5)
        (record,) = await store.list_entities(ChatSubagent)
        assert seen["waited"]["still_running"] == [record.id]
        assert "subagent.wait again" in seen["waited"]["note"]
        assert (await store.get(ChatSubagent, record.id)).reported_at is None
        child.gate.set()
        await _until_saved(
            store,
            ChatSubagent,
            record.id,
            lambda saved: saved.status == ChatSubagentStatus.COMPLETED,
        )
        await chat.shutdown()

    (await scenario())


async def test_queued_follow_up_ends_a_harness_subagent_wait(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = ["Late answer."]
        child.gate = asyncio.Event()
        seen: dict = {}

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            started = _payload(
                await connection.call("subagent.start", task="Take a while.")
            )
            seen["waited"] = _payload(
                await connection.call(
                    "subagent.wait",
                    subagent_ids=[started["subagent_id"]],
                    timeout_seconds=600,
                )
            )
            return "Ending for the follow-up."

        adapter.script = script
        parent_chat, _, turn = await _prepare(
            runtime, project, harness, "Delegate slowly."
        )
        await store.create(
            ChatQueue(
                id="chat-queue-" + parent_chat.id,
                engagement_id=project.id,
                session_id=parent_chat.id,
                items=[{"id": "follow-up", "status": "queued"}],
            )
        )
        # Without the follow-up this wait would last its full 600 seconds.
        await asyncio.wait_for(await runtime.start_chat_turn(turn.id), timeout=10)
        (record,) = await store.list_entities(ChatSubagent)
        assert seen["waited"]["still_running"] == [record.id]
        assert "follow-up message is queued" in seen["waited"]["follow_up_waiting"]
        assert (await store.get(ChatSubagent, record.id)).status == (
            ChatSubagentStatus.RUNNING
        )
        child.gate.set()
        await _until_saved(
            store,
            ChatSubagent,
            record.id,
            lambda saved: saved.status == ChatSubagentStatus.COMPLETED,
        )
        await chat.shutdown()

    (await scenario())


async def test_stopping_the_harness_turn_stops_its_subagents(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = ["Never delivered."]
        child.gate = asyncio.Event()
        started = asyncio.Event()

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            _payload(await connection.call("subagent.start", task="Run long."))
            started.set()
            await asyncio.Event().wait()
            return "unreachable"

        adapter.script = script
        parent_chat, _, turn = await _prepare(runtime, project, harness, "Delegate.")
        task = await runtime.start_chat_turn(turn.id)
        await asyncio.wait_for(started.wait(), timeout=5)
        await runtime.cancel_turn(turn.id, reason="Operator stop")
        try:
            await task
        except asyncio.CancelledError:
            pass

        (record,) = await store.list_entities(ChatSubagent)
        await _until_saved(
            store,
            ChatSubagent,
            record.id,
            lambda saved: saved.status == ChatSubagentStatus.STOPPED,
        )
        await _until_saved(
            store,
            ChatSubagent,
            record.id,
            lambda saved: saved.result_message_id is not None,
        )
        assert (await _messages(store, parent_chat.id))[-1].metadata[
            "subagent_status"
        ] == ("stopped")
        await chat.shutdown()

    (await scenario())


async def test_subagent_tools_follow_the_chat_setting(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        parent_chat, off_chat_turn, off_turn = await _prepare(
            runtime, project, harness, "No delegation.", setting=None
        )
        assert (await chat.subagents.available_capabilities(off_chat_turn.id))[
            "subagents"
        ]["selected"] is False
        session = await store.get(HarnessSession, off_turn.harness_session_id)
        names = {
            item["name"] for item in (await runtime._gateway_catalog(session))["tools"]
        }
        assert not names & SUBAGENT_TOOLS
        await (await runtime.start_chat_turn(off_turn.id))
        assert "provider_subagent" not in (
            await store.get(ChatSession, parent_chat.id)
        ).metadata or (
            (await store.get(ChatSession, parent_chat.id)).metadata["provider_subagent"]
            is None
        )

        _, chat_turn, on_turn = await _prepare(
            runtime, project, harness, "Delegate now.", chat_id=parent_chat.id
        )
        # Turning subagents on keeps the vendor session and thread.
        assert on_turn.harness_session_id == off_turn.harness_session_id
        session = await store.get(HarnessSession, on_turn.harness_session_id)
        assert session.metadata["provider_subagent"] == SETTING
        assert (await store.get(ChatSession, parent_chat.id)).metadata[
            "provider_subagent"
        ] == SETTING
        assert chat_turn.request_snapshot["provider_subagent"] == SETTING
        names = {
            item["name"] for item in (await runtime._gateway_catalog(session))["tools"]
        }
        assert SUBAGENT_TOOLS <= names
        await (await runtime.start_chat_turn(on_turn.id))
        # The vendor catalog is fixed per connection, so the change reopens it
        # and the new instructions name the subagent model.
        assert len(adapter.opens) == 2
        instructions = _harness_developer_instructions(
            adapter.opens[1].session,
            _session_native_capabilities(adapter.opens[1].session, harness),
            vendor="Codex",
            gateway_tools=adapter.opens[1].gateway_tools,
        )
        assert "Provider subagents" in instructions
        assert "model-a" in instructions
        assert {item["name"] for item in adapter.opens[1].gateway_tools} >= (
            SUBAGENT_TOOLS
        )

        # Unchecking Subagents saves the choice on the conversation, as the
        # composer's settings update does; the binding follows that choice.
        saved = await store.get(ChatSession, parent_chat.id)
        (
            await store.update(
                ChatSession,
                saved.id,
                {
                    "metadata": {
                        key: value
                        for key, value in saved.metadata.items()
                        if key != "provider_subagent"
                    }
                },
                expected_revision=saved.revision,
            )
        )

        # A turn without the setting refuses the tools even on an old catalog:
        # the session no longer offers them, so the call names no tool.
        refused: dict = {}

        async def stale(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            refused.update(await connection.call("subagent.start", task="Nope."))
            return "Refused."

        _, _, off_again = await _prepare(
            runtime,
            project,
            harness,
            "Stop delegating.",
            chat_id=parent_chat.id,
            setting=None,
        )
        adapter.script = stale
        await (await runtime.start_chat_turn(off_again.id))
        assert refused["isError"] is True
        assert refused["structuredContent"]["category"] == "unavailable_tool"
        assert len(adapter.opens) == 3
        assert not SUBAGENT_TOOLS & {
            item["name"] for item in adapter.opens[2].gateway_tools
        }
        assert not (await store.list_entities(ChatSubagent))
        await chat.shutdown()

    (await scenario())


async def test_operator_limit_reaches_the_harness_and_is_enforced(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = ["First."]
        child.gate = asyncio.Event()
        limited = {**SETTING, "max_active": 1}
        seen: dict = {}

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            _payload(await connection.call("subagent.start", task="One."))
            seen["refused"] = await connection.call("subagent.start", task="Two.")
            return "Limited."

        def instructions(opened) -> str:
            return _harness_developer_instructions(
                opened.session,
                _session_native_capabilities(opened.session, harness),
                vendor="Codex",
                gateway_tools=opened.gateway_tools,
            )

        adapter.script = script
        parent_chat, chat_turn, turn = await _prepare(
            runtime, project, harness, "Fan out.", setting=limited
        )
        assert chat_turn.request_snapshot["provider_subagent"] == limited
        assert (await store.get(ChatSession, parent_chat.id)).metadata[
            "provider_subagent"
        ] == limited
        await (await runtime.start_chat_turn(turn.id))
        # The refusal is a schema-guided failure (#520), which carries no
        # Core error text: a capacity refusal says to wait for running work
        # and retry, with the operator's limit as Core's own numbers.
        refused = seen["refused"]
        assert refused["isError"] is True
        failure = refused["structuredContent"]
        assert failure["schema"] == "nebula.tool-failure/v1"
        assert failure["tool"] == "subagent.start"
        assert failure["category"] == "capacity_reached"
        assert failure["side_effects"] == "none"
        assert failure["retry_safe"] is True
        assert failure["next_action"] == (
            "Wait for running work to finish, then retry this call."
        )
        assert failure["limit"] == {
            "resource": "running_subagents",
            "maximum": 1,
            "current": 1,
        }
        assert "running at once" not in refused["content"][0]["text"]
        (record,) = await store.list_entities(ChatSubagent)
        assert "at most 1 run at once" in instructions(adapter.opens[0])

        child.gate.set()
        await _until_saved(
            store,
            ChatSubagent,
            record.id,
            lambda saved: saved.status == ChatSubagentStatus.COMPLETED,
        )
        # Clearing the limit changes the instructions, so the connection reopens.
        adapter.script = None
        _, _, unlimited = await _prepare(
            runtime, project, harness, "No limit now.", chat_id=parent_chat.id
        )
        await (await runtime.start_chat_turn(unlimited.id))
        assert len(adapter.opens) == 2
        assert "run at once" not in instructions(adapter.opens[1])
        await chat.shutdown()

    (await scenario())


async def test_subagent_setting_is_validated_before_anything_is_stored(tmp_path):
    store, project, harness, chat, _adapter, runtime = await _setup(
        tmp_path,
        providers={
            "provider": ChildProvider("provider"),
            "cloud": ChildProvider("cloud", local=False),
            "closed": ChildProvider("closed", local=False),
        },
    )
    with pytest.raises(ChatConfigurationError, match="tool check"):
        await _prepare(
            runtime,
            project,
            harness,
            "Hi",
            setting={"provider_profile_id": "provider", "model": "model-unverified"},
        )
    with pytest.raises(ChatConfigurationError, match="does not exist"):
        await _prepare(
            runtime,
            project,
            harness,
            "Hi",
            setting={"provider_profile_id": "missing", "model": "model-a"},
        )
    with pytest.raises(ChatPrivacyError, match="does not permit project data"):
        await _prepare(
            runtime,
            project,
            harness,
            "Hi",
            setting={"provider_profile_id": "closed", "model": "model-a"},
        )
    with pytest.raises(ChatConfigurationError, match="between 1 and 100"):
        await _prepare(
            runtime, project, harness, "Hi", setting={**SETTING, "max_active": 0}
        )
    assert not (await store.list_entities(ChatTurn))
    assert not (await store.list_entities(ChatSession))
    # A cloud provider that accepts project data is fine: turning subagents on
    # is the consent to send it their tool results.
    await _prepare(
        runtime,
        project,
        harness,
        "Hi",
        setting={"provider_profile_id": "cloud", "model": "model-a"},
    )


async def test_local_only_projects_refuse_cloud_subagent_models(tmp_path):
    store, project, harness, chat, _adapter, runtime = await _setup(
        tmp_path,
        providers={"cloud": ChildProvider("cloud", local=False)},
        local_only_project=True,
    )
    with pytest.raises(ChatPrivacyError, match="local-only"):
        await _prepare(
            runtime,
            project,
            harness,
            "Hi",
            setting={"provider_profile_id": "cloud", "model": "model-a"},
        )


async def test_subagent_gateway_calls_read_as_delegated_work(tmp_path):
    store, project, harness, chat, _adapter, runtime = await _setup(tmp_path)
    _, _, turn = await _prepare(runtime, project, harness, "Hi")
    session = await store.get(HarnessSession, turn.harness_session_id)
    for name in ("subagent.start", _portable_gateway_tool_name("subagent.wait")):
        event = await runtime._record_tool_event(
            turn,
            session,
            HarnessEvent(
                type="tool_started",
                item_id="call-1",
                item_kind="tool",
                server_id="nebula",
                tool_name=name,
            ),
        )
        assert event.item_kind == "subagent"
    other = await runtime._record_tool_event(
        turn,
        session,
        HarnessEvent(
            type="tool_started",
            item_id="call-2",
            item_kind="tool",
            server_id="nebula",
            tool_name="knowledge.search",
        ),
    )
    assert other.item_kind == "tool"


def test_waits_stay_below_each_harness_tool_timeout(tmp_path):
    # Codex allows a Nebula tool call 900 s and Grok 6000 s (its documented
    # tool_timeout_sec default; the ACP servers Nebula passes set none), so
    # both wait up to 300 s by default: each re-wait is a full model step.
    codex = _gateway_subagent_tools(HarnessKind.CODEX_APP_SERVER)["subagent.wait"]
    grok = _gateway_subagent_tools(HarnessKind.GROK_ACP)["subagent.wait"]
    assert codex[1]["properties"]["timeout_seconds"]["maximum"] == 600
    assert "default 300" in codex[0]
    assert grok[1]["properties"]["timeout_seconds"]["maximum"] == 600
    assert "default 300" in grok[0]
    session = HarnessSession(
        engagement_id="project",
        harness_profile_id="grok",
        model="grok-4",
        metadata={"provider_subagent": SETTING},
    )
    instructions = _harness_developer_instructions(
        session,
        _session_native_capabilities(
            session,
            HarnessProfile(
                id="grok",
                name="Grok",
                kind=HarnessKind.GROK_ACP,
                executable="/bin/true",
            ),
        ),
        vendor="Grok",
        gateway_tools=({"name": _portable_gateway_tool_name("subagent.start")},),
    )
    assert "waits up to 300 seconds" in instructions
    assert "Choose reasoning_effort on subagent.start" in instructions
    start = _gateway_subagent_tools(HarnessKind.GROK_ACP)["subagent.start"]
    assert "omit it for low where the model" in start[0]
    assert (
        "Omit for low, Nebula's default"
        in start[1]["properties"]["reasoning_effort"]["description"]
    )


async def test_harness_subagents_use_model_choice_unless_the_operator_forces_effort(
    tmp_path,
):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        harness = await store.update(
            HarnessProfile,
            harness.id,
            {
                "capabilities": harness.capabilities.model_copy(
                    update={
                        "models": ["gpt-test"],
                        "model_options": [
                            HarnessModelOptions(
                                model="gpt-test",
                                reasoning_efforts=[
                                    HarnessRuntimeOption(id="high", label="High"),
                                    HarnessRuntimeOption(id="max", label="Max"),
                                ],
                            )
                        ],
                    }
                )
            },
            expected_revision=harness.revision,
        )
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = ["Done.", "Done.", "Done.", "Done."]
        started: list[dict] = []

        async def delegate(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            started.append(
                _payload(
                    await connection.call("subagent.start", task="Map the API routes.")
                )
            )
            started.append(
                _payload(
                    await connection.call(
                        "subagent.start",
                        task="List the config files.",
                        reasoning_effort="high",
                    )
                )
            )
            rejected = await connection.call(
                "subagent.start", task="Guess.", reasoning_effort="extreme"
            )
            assert rejected["isError"] is True
            _payload(await connection.call("subagent.wait"))
            return "Delegated."

        async def prepare(effort: str, setting: dict = SETTING):
            return await runtime.prepare_chat(
                engagement_id=project.id,
                profile_id=harness.id,
                model="gpt-test",
                prompt="Split the work.",
                chat_session_id=None,
                harness_session_id=None,
                mcp_server_ids=[],
                harness_reasoning_effort=effort,
                provider_subagent=setting,
            )

        adapter.script = delegate
        _, _, turn = await prepare("high")
        await (await runtime.start_chat_turn(turn.id))
        assert [item["reasoning_effort"] for item in started] == [
            "model default",
            "high",
        ]
        assert {
            request.messages[-1].content: request.reasoning_effort
            for request in child.requests
        } == {"Map the API routes.": None, "List the config files.": "high"}
        assert {
            item.reasoning_effort for item in (await store.list_entities(ChatSubagent))
        } == {None, "high"}

        # The harness's own level does not change the child's model default.
        async def delegate_once(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            started.append(
                _payload(await connection.call("subagent.start", task="Count tests."))
            )
            _payload(await connection.call("subagent.wait"))
            return "Delegated."

        adapter.script = delegate_once
        _, _, other = await prepare("max")
        await (await runtime.start_chat_turn(other.id))
        assert started[-1]["reasoning_effort"] == "model default"
        assert child.requests[-1].messages[-1].content == "Count tests."
        assert child.requests[-1].reasoning_effort is None

        async def delegate_forced(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            started.append(
                _payload(
                    await connection.call(
                        "subagent.start",
                        task="Check the contract.",
                        reasoning_effort="low",
                    )
                )
            )
            _payload(await connection.call("subagent.wait"))
            return "Delegated."

        adapter.script = delegate_forced
        _, _, forced = await prepare("high", {**SETTING, "reasoning_effort": "xhigh"})
        await (await runtime.start_chat_turn(forced.id))
        assert started[-1]["reasoning_effort"] == "xhigh"
        assert child.requests[-1].reasoning_effort == "xhigh"
        await chat.shutdown()

    (await scenario())


def _ask_parent(message: str, *, wait: bool) -> ModelResponse:
    return ModelResponse(
        provider_id="provider",
        model="model-a",
        tool_calls=[
            ModelToolCall(
                id="ask",
                name="message_parent",
                arguments={"message": message, "wait_for_reply": wait},
            )
        ],
        usage=ModelUsage(input_tokens=2, output_tokens=1, total_tokens=3),
        finish_reason="tool_calls",
    )


async def test_harness_answers_a_subagent_question_with_subagent_message(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = [
            _ask_parent("Staging or production?", wait=True),
            "Checked staging: healthy.",
        ]
        seen: dict = {}

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            started = _payload(
                await connection.call("subagent.start", task="Check the deploy.")
            )
            seen["asked"] = _payload(await connection.call("subagent.wait"))
            seen["replied"] = _payload(
                await connection.call(
                    "subagent.message",
                    subagent_id=started["subagent_id"],
                    message="Use staging.",
                )
            )
            seen["reported"] = _payload(await connection.call("subagent.wait"))
            return "Staging is healthy."

        adapter.script = script
        _, _, turn = await _prepare(runtime, project, harness, "Check the deploy.")
        await asyncio.wait_for(await runtime.start_chat_turn(turn.id), timeout=10)
        (record,) = await store.list_entities(ChatSubagent)

        # The wait returned as soon as the subagent asked, well before timeout.
        asked = seen["asked"]
        assert asked["awaiting_your_reply"] == [record.id]
        (question,) = asked["subagents"][0]["messages"]
        assert question["content"] == "Staging or production?"
        assert question["awaiting_reply"] is True
        assert seen["replied"]["delivery"] == "answered"
        assert seen["reported"]["subagents"][0]["report"] == "Checked staging: healthy."

        child_turn = await store.get(ChatTurn, record.child_turn_id)
        (entry,) = [
            item
            for item in (await chat._turn_history(child_turn))
            if item["name"] == "message_parent"
        ]
        assert "Use staging." in entry["provider_result"]
        await chat.shutdown()

    (await scenario())


async def test_harness_subagent_question_waits_in_the_gateway_for_the_reply(tmp_path):
    """A harness child's message_parent(wait_for_reply) pauses its Core tool
    call until the parent answers, and returns that answer in the same round."""

    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        seen: dict = {"child_prompts": []}

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            if connection is not adapter.connections[0]:
                seen["child_prompts"].append(prompt)
                if "Ask which environment" not in prompt:
                    return "A later round started instead of the answer."
                seen["answer"] = await connection.call(
                    "message_parent",
                    message="Staging or production?",
                    wait_for_reply=True,
                )
                return "Checked staging: healthy."
            started = _payload(
                await connection.call(
                    "subagent.start", task="Ask which environment to check."
                )
            )
            seen["asked"] = _payload(await connection.call("subagent.wait"))
            seen["replied"] = _payload(
                await connection.call(
                    "subagent.message",
                    subagent_id=started["subagent_id"],
                    message="Use staging.",
                )
            )
            seen["reported"] = _payload(await connection.call("subagent.wait"))
            return "Staging is healthy."

        adapter.script = script
        _, _, turn = await _prepare(
            runtime,
            project,
            harness,
            "Check the deploy.",
            setting={"harness_profile_id": harness.id, "model": "gpt-test"},
        )
        await asyncio.wait_for(await runtime.start_chat_turn(turn.id), timeout=20)
        (record,) = await store.list_entities(ChatSubagent)
        assert record.harness_profile_id == harness.id

        # The parent saw the question while the child was paused on it.
        asked = seen["asked"]
        assert asked["awaiting_your_reply"] == [record.id]
        (question,) = asked["subagents"][0]["messages"]
        assert question["content"] == "Staging or production?"
        assert seen["replied"]["delivery"] == "answered"

        # The child's paused tool call returned the parent's answer.
        answer = _payload(seen["answer"])
        assert [item["content"] for item in answer["messages"]] == ["Use staging."]
        (call,) = [
            item
            for item in await store.list_entities(ToolCall)
            if item.tool_name == "message_parent"
        ]
        assert call.status == ToolCallStatus.COMPLETE, call.error

        # The answer finished the same round instead of starting another one.
        assert len(seen["child_prompts"]) == 1
        assert seen["reported"]["subagents"][0]["report"] == "Checked staging: healthy."
        record = await store.get(ChatSubagent, record.id)
        assert record.rounds == 1
        assert record.status == ChatSubagentStatus.COMPLETED
        assert (
            await store.get(HarnessTurn, turn.id)
        ).status == HarnessTurnStatus.COMPLETE
        await chat.shutdown()

    (await scenario())


async def test_subagent_message_is_steered_into_the_running_harness_turn(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = [
            _ask_parent("Found credentials in .env; stop the others?", wait=False),
            "Reviewed the configuration.",
        ]

        async def script(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            await connection.call("subagent.start", task="Review the config.")
            await _until(lambda: bool(connection.steered))
            return "Handled the update."

        adapter.script = script
        _, _, turn = await _prepare(runtime, project, harness, "Review config.")
        await asyncio.wait_for(await runtime.start_chat_turn(turn.id), timeout=10)
        steered = adapter.connections[0].steered[0]
        assert steered.startswith("Nebula subagent update")
        assert "Found credentials in .env; stop the others?" in steered
        (message,) = await store.list_entities(ChatSubagentMessage)
        assert message.status == ChatSubagentMessageStatus.DELIVERED
        await chat.shutdown()

    (await scenario())


async def test_harness_gets_unread_subagent_messages_at_its_next_turn(tmp_path):
    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        child = chat.provider_factory((await store.get(ProviderProfile, "provider")))
        child.answers = [
            _ask_parent("Which region?", wait=True),
            "Used us-east-1.",
        ]
        child.gate = asyncio.Event()

        async def delegate(connection: ScriptedConnection, prompt: str) -> str:
            del prompt
            await connection.call("subagent.start", task="Provision a bucket.")
            return "Started provisioning."

        adapter.script = delegate
        parent_chat, _, turn = await _prepare(runtime, project, harness, "Provision.")
        await (await runtime.start_chat_turn(turn.id))
        child.gate.set()
        (record,) = await store.list_entities(ChatSubagent)
        await _until_saved(
            store,
            ChatSubagent,
            record.id,
            lambda saved: saved.result_message_id is not None,
        )
        # Asked while the harness was idle: the child went on without waiting.
        child_turn = await store.get(ChatTurn, record.child_turn_id)
        (entry,) = [
            item
            for item in (await chat._turn_history(child_turn))
            if item["name"] == "message_parent"
        ]
        assert "not working right now" in entry["provider_result"]
        (question,) = await store.list_entities(ChatSubagentMessage)
        assert question.status == ChatSubagentMessageStatus.PENDING
        kinds = [
            item.metadata.get("kind")
            for item in (await _messages(store, parent_chat.id))
        ]
        assert "subagent_message" in kinds

        adapter.script = None
        adapter.connections[0].script = None
        _, _, second = await _prepare(
            runtime, project, harness, "What happened?", chat_id=parent_chat.id
        )
        assert "Which region?" in second.prompt
        assert "continued without your answer" in second.prompt
        assert "Used us-east-1." in second.prompt
        # Received once the vendor accepts the prompt that carries it.
        assert (
            await store.get(ChatSubagentMessage, question.id)
        ).status == ChatSubagentMessageStatus.PENDING
        await (await runtime.start_chat_turn(second.id))
        assert (
            await store.get(ChatSubagentMessage, question.id)
        ).status == ChatSubagentMessageStatus.DELIVERED
        await chat.shutdown()

    (await scenario())


async def test_binding_follows_saved_choice_not_a_transient_ready_flag(tmp_path):
    """A send that omits the saved subagent choice must not drop the binding.

    The composer leaves the choice out while a model's tool check is still
    loading after a reload. Rebinding the vendor session from that transient
    request removed the subagent tools, reopened the connection, and then
    reopened it again at the next send. The binding follows the conversation's
    saved choice instead, so one send opens one connection.
    """

    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
        # First send carries the verified choice and saves it on the chat.
        parent_chat, _, first = await _prepare(runtime, project, harness, "Delegate.")
        await (await runtime.start_chat_turn(first.id))
        assert (await store.get(ChatSession, parent_chat.id)).metadata[
            "provider_subagent"
        ] == (SETTING)
        assert len(adapter.opens) == 1

        # A later send omits the choice (composer still verifying the model).
        _, chat_turn, second = await _prepare(
            runtime,
            project,
            harness,
            "Keep going.",
            chat_id=parent_chat.id,
            setting=None,
        )
        # The saved choice is reapplied, so the turn keeps subagents ...
        assert second.metadata["provider_subagent"] == SETTING
        assert chat_turn.request_snapshot["provider_subagent"] == SETTING
        session = await store.get(HarnessSession, second.harness_session_id)
        assert session.metadata["provider_subagent"] == SETTING
        await (await runtime.start_chat_turn(second.id))
        # ... and the connection is reused rather than reopened twice.
        assert len(adapter.opens) == 1
        await chat.shutdown()

    (await scenario())


pytestmark = pytest.mark.anyio


async def test_reports_continue_the_goal_on_the_chats_current_harness_runtime(
    tmp_path,
):
    """A chat switched from a provider to a harness (with provider subagents)
    continues its goal on the harness when a report arrives. The subagent was
    started by the provider turn before the switch, so its record still says
    ``parent_backend=provider``; continuing on that provider with the harness's
    model used to fail (model not allowed by provider) and pause the goal."""

    from nebula.v3.domain import ChatGoal, ChatGoalStatus, ChatTurnStatus

    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)

        async def reply(connection: ScriptedConnection, prompt: str) -> str:
            del connection, prompt
            return "Ready."

        adapter.script = reply
        parent_chat, _, turn = await _prepare(runtime, project, harness, "Start.")
        await (await runtime.start_chat_turn(turn.id))
        parent_chat = await store.get(ChatSession, parent_chat.id)
        assert parent_chat.backend == ChatBackend.HARNESS
        assert parent_chat.provider_profile_id is None
        goal = await store.create(
            ChatGoal(
                engagement_id=project.id,
                session_id=parent_chat.id,
                objective="Finish the synthetic objective.",
                completion_criteria=["The synthetic criterion holds."],
                status=ChatGoalStatus.RUNNING,
            )
        )
        # The provider turn that started the subagent, before the switch.
        provider_turn = await store.create(
            ChatTurn(
                engagement_id=project.id,
                session_id=parent_chat.id,
                goal_id=goal.id,
                backend=ChatBackend.PROVIDER,
                provider_profile_id="provider",
                model="model-a",
                status=ChatTurnStatus.COMPLETE,
            )
        )
        record = await store.create(
            ChatSubagent(
                engagement_id=project.id,
                parent_session_id=parent_chat.id,
                parent_turn_id=provider_turn.id,
                parent_backend=ChatBackend.PROVIDER,
                child_session_id="child-session",
                provider_profile_id="provider",
                model="model-a",
                name="Synthetic child",
                task="Report one synthetic fact.",
                status=ChatSubagentStatus.COMPLETED,
                finished_at=provider_turn.created_at,
                result="One synthetic fact.",
            )
        )
        dispatched: list[tuple[str, str]] = []

        async def dispatch(session_id: str, instruction: str, **_: object) -> None:
            dispatched.append((session_id, instruction))

        runtime.dispatch_running_goal = dispatch  # type: ignore[method-assign]
        await chat.subagents._continue_goal(record)

        assert dispatched and dispatched[0][0] == parent_chat.id
        saved = await store.get(ChatGoal, goal.id)
        assert saved.status == ChatGoalStatus.RUNNING, saved.blocked_reason
        assert saved.blocked_reason is None
        # No provider turn was started from the stale binding.
        provider_turns = [
            item
            for item in await store.list_entities(ChatTurn, limit=100)
            if item.session_id == parent_chat.id
            and item.backend == ChatBackend.PROVIDER
        ]
        assert [item.id for item in provider_turns] == [provider_turn.id]
        # The report is held for the harness's next prompt, not marked as read
        # from a provider history the harness never sees.
        assert (await chat.subagents._parent_backend_now(record)) == ChatBackend.HARNESS
        await chat.subagents._post_result(record)
        posted = await store.get(ChatSubagent, record.id)
        assert posted.result_message_id is not None
        assert posted.reported_at is None
        assert posted.parent_backend == ChatBackend.HARNESS
        assert not chat.subagents._reported(posted)
        await chat.shutdown()

    (await scenario())


async def test_retry_of_a_harness_turn_follows_the_chats_current_runtime(tmp_path):
    """A failed harness turn is not retried on the harness after the chat moved
    to a provider: that rebound the chat to the old harness, undoing the switch."""

    from nebula.v3.harnesses import HarnessStateError

    async def scenario() -> None:
        store, project, harness, chat, adapter, runtime = await _setup(tmp_path)

        async def reply(connection: ScriptedConnection, prompt: str) -> str:
            del connection, prompt
            return "Ready."

        adapter.script = reply
        parent_chat, _, turn = await _prepare(runtime, project, harness, "Start.")
        await (await runtime.start_chat_turn(turn.id))
        turn = await store.get(HarnessTurn, turn.id)
        turn = await store.update(
            HarnessTurn,
            turn.id,
            {"status": HarnessTurnStatus.FAILED},
            expected_revision=turn.revision,
        )
        parent_chat = await store.get(ChatSession, parent_chat.id)
        # The operator switched the chat to a provider model afterwards.
        switched = await store.update(
            ChatSession,
            parent_chat.id,
            {
                "backend": ChatBackend.PROVIDER,
                "provider_profile_id": "provider",
                "harness_profile_id": None,
                "harness_session_id": None,
                "model": "model-a",
            },
            expected_revision=parent_chat.revision,
        )
        with pytest.raises(HarnessStateError, match="provider model"):
            await runtime.retry_turn(turn.id)
        after = await store.get(ChatSession, parent_chat.id)
        assert after.backend == ChatBackend.PROVIDER
        assert after.provider_profile_id == "provider"
        assert after.revision == switched.revision
        await chat.shutdown()

    (await scenario())


async def _mission_waiting_for_its_subagent(tmp_path):
    """A harness Mission whose supervisor answered while its child still works."""

    store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
    child = chat.provider_factory(await store.get(ProviderProfile, "provider"))
    child.answers = ["Route count complete."]
    child.gate = asyncio.Event()

    async def script(connection: ScriptedConnection, prompt: str) -> str:
        if "All delegated work has settled" in prompt:
            return "Final Mission result."
        _payload(
            await connection.call(
                "subagent.start",
                task="Count routes",
                name="Counter",
                capabilities={"tool_names": []},
            )
        )
        return "Started a subagent."

    adapter.script = script
    service = DelegatedMissionService(store, chat, runtime)
    run = await service.start(
        engagement_id=project.id,
        name="Harness route review",
        objective="Review routes",
        backend=RunBackend.HARNESS,
        provider_id=None,
        harness_profile_id=harness.id,
        harness_session_id=None,
        model=harness.default_model,
        subagent_provider_id="provider",
        subagent_model="model-a",
        mcp_server_ids=[],
        stages=[],
        budget=RunBudget(max_concurrency=2),
        tools_enabled=False,
        allow_cloud_tool_results=False,
    )
    await _until_saved(
        store,
        ChatTurn,
        run.metadata["supervisor_chat_turn_id"],
        lambda saved: saved.status == ChatTurnStatus.COMPLETE,
    )
    await _until(lambda: bool(child.requests))
    await _until_saved(
        store, AgentRun, run.id, lambda saved: saved.metadata["total_tasks"] == 2
    )
    return store, chat, adapter, runtime, service, child, run


async def _mission_end(store, run_id: str) -> tuple[AgentRun, dict[str, TaskStatus]]:
    await _until_saved(
        store,
        AgentRun,
        run_id,
        lambda saved: saved.status != RunStatus.RUNNING,
        timeout=10,
    )
    tasks = await store.find_entities(Task, {"run_id": run_id})
    return (
        await store.get(AgentRun, run_id),
        {task.specialist_role: task.status for task in tasks},
    )


@pytest.mark.parametrize("tool", ["subagent.start", "subagent.message"])
async def test_the_final_turn_of_a_mission_starts_no_subagent_work(tmp_path, tool):
    (
        store,
        chat,
        adapter,
        runtime,
        service,
        child,
        run,
    ) = await _mission_waiting_for_its_subagent(tmp_path)
    (record,) = await store.list_entities(ChatSubagent)
    refusals: list[dict] = []

    async def script(connection: ScriptedConnection, prompt: str) -> str:
        assert "All delegated work has settled" in prompt
        child.answers = ["Never reported."]
        arguments = (
            {"task": "Verify", "name": "Verifier", "capabilities": {"tool_names": []}}
            if tool == "subagent.start"
            else {"subagent_id": record.id, "message": "Verify it"}
        )
        result = await connection.call(tool, **arguments)
        assert result["isError"] is True
        refusals.append(result["structuredContent"])
        return "Final Mission result."

    adapter.script = script
    for connection in adapter.connections:
        connection.script = script
    child.gate.set()
    final, tasks = await _mission_end(store, run.id)

    assert final.status == RunStatus.COMPLETE, final.metadata
    (refused,) = refusals
    assert refused["error_code"] == "subagents.final_turn"
    assert "final turn" in refused["problem"]
    assert refused["side_effects"] == "none"
    # Refused by design, so Butler has nothing to recover.
    async with store.database.session() as session:
        assert not (
            await session.scalars(
                select(OperationEventRow.id).where(
                    OperationEventRow.event_type == "agent.subagent_start_failed"
                )
            )
        ).all()
    assert tasks == {
        "supervisor": TaskStatus.COMPLETE,
        "subagent": TaskStatus.COMPLETE,
    }
    assert len(await store.list_entities(ChatSubagent)) == 1
    # The chat keeps its setting: the operator may delegate again in it.
    session_id = run.metadata["supervisor_chat_session_id"]
    session = await store.get(ChatSession, session_id)
    assert session.metadata["provider_subagent"]["model"] == "model-a"
    for part in (service, chat, runtime):
        await part.shutdown()


async def _restart_core(tmp_path, store, adapter, child):
    """A new Core on the same store, starting its services in Core's order."""

    chat = ChatService(store, provider_factory=lambda _: child, worker_id="restarted")
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: adapter,
    )
    adapter.runtime = runtime
    runtime.bind_provider_subagents(chat.subagents)
    chat.subagents.bind_harness_runtime(runtime)
    service = DelegatedMissionService(store, chat, runtime)
    await chat.startup()
    await runtime.startup()
    await chat.resume_turns_stopped_by_core()
    await chat.subagents.reconcile_after_restart()
    await service.startup()
    return chat, runtime, service


async def test_restart_keeps_a_harness_mission_waiting_for_its_subagents(tmp_path):
    (
        store,
        chat,
        adapter,
        runtime,
        service,
        child,
        run,
    ) = await _mission_waiting_for_its_subagent(tmp_path)
    for part in (service, chat, runtime):
        await part.shutdown()
    child.gate = None
    chat, runtime, service = await _restart_core(tmp_path, store, adapter, child)

    final, tasks = await _mission_end(store, run.id)

    assert final.status == RunStatus.COMPLETE, final.metadata
    assert final.metadata["final_summary"] == "Final Mission result."
    assert tasks == {
        "supervisor": TaskStatus.COMPLETE,
        "subagent": TaskStatus.COMPLETE,
    }
    for part in (service, chat, runtime):
        await part.shutdown()


async def test_restart_settles_the_tasks_of_a_harness_mission_core_interrupted(
    tmp_path,
):
    """An earlier Core ended the run at startup; Retry starts it afresh."""

    (
        store,
        chat,
        adapter,
        runtime,
        service,
        child,
        run,
    ) = await _mission_waiting_for_its_subagent(tmp_path)
    await service.shutdown()
    saved = await store.get(AgentRun, run.id)
    await store.update(
        AgentRun,
        run.id,
        {
            "status": RunStatus.INTERRUPTED,
            "metadata": {**saved.metadata, "recovery_detail": "Core restarted"},
        },
        expected_revision=saved.revision,
    )
    child.gate.set()
    (record,) = await store.list_entities(ChatSubagent)
    await _until_saved(
        store,
        ChatSubagent,
        record.id,
        lambda saved: saved.status == ChatSubagentStatus.COMPLETED,
    )
    for part in (chat, runtime):
        await part.shutdown()
    child.gate = None
    chat, runtime, service = await _restart_core(tmp_path, store, adapter, child)

    prior, tasks = await _mission_end(store, run.id)

    assert prior.status == RunStatus.INTERRUPTED
    assert tasks == {
        "supervisor": TaskStatus.BLOCKED,
        "subagent": TaskStatus.COMPLETE,
    }
    # What the retry route passes for such a Mission.
    child.answers = ["Route count complete."]
    again = await service.start(
        engagement_id=prior.engagement_id,
        name="Harness route review",
        objective=prior.objective,
        backend=prior.backend,
        provider_id=prior.supervisor_provider_id,
        harness_profile_id=prior.harness_profile_id,
        harness_session_id=prior.harness_session_id,
        model=prior.supervisor_model,
        subagent_provider_id=prior.runtime_snapshot["subagent_provider_id"],
        subagent_model=prior.runtime_snapshot["subagent_model"],
        mcp_server_ids=[],
        stages=[],
        budget=prior.budget,
        tools_enabled=False,
        allow_cloud_tool_results=False,
        retry_of_run_id=prior.id,
    )
    final, tasks = await _mission_end(store, again.id)
    assert final.status == RunStatus.COMPLETE, final.metadata
    assert set(tasks.values()) == {TaskStatus.COMPLETE}
    for part in (service, chat, runtime):
        await part.shutdown()


async def test_stopping_a_mission_that_waits_for_its_subagents_ends_every_task(
    tmp_path,
):
    store, chat, _, runtime, service, _, run = await _mission_waiting_for_its_subagent(
        tmp_path
    )

    await service.stop(run.id, reason="Stopped by operator")

    final, tasks = await _mission_end(store, run.id)
    assert final.status == RunStatus.CANCELLED
    assert tasks == {
        "supervisor": TaskStatus.CANCELLED,
        "subagent": TaskStatus.CANCELLED,
    }
    for part in (service, chat, runtime):
        await part.shutdown()


async def test_restart_finishes_a_saved_stop_of_a_harness_mission(tmp_path):
    """Core died after saving the stop and before it stopped the child."""

    (
        store,
        chat,
        adapter,
        runtime,
        service,
        child,
        run,
    ) = await _mission_waiting_for_its_subagent(tmp_path)
    await service.shutdown()
    saved = await store.get(AgentRun, run.id)
    stop = {"reason": "Mission token limit reached", "status": "failed"}
    await store.update(
        AgentRun,
        run.id,
        {"metadata": {**saved.metadata, "stop_request": stop}},
        expected_revision=saved.revision,
    )
    for part in (chat, runtime):
        await part.shutdown()
    chat, runtime, service = await _restart_core(tmp_path, store, adapter, child)

    final, tasks = await _mission_end(store, run.id)

    assert final.status == RunStatus.FAILED
    assert final.metadata["final_summary"] == "Mission token limit reached"
    (record,) = await store.list_entities(ChatSubagent)
    assert record.status == ChatSubagentStatus.STOPPED
    assert tasks == {
        "supervisor": TaskStatus.FAILED,
        "subagent": TaskStatus.CANCELLED,
    }
    for part in (service, chat, runtime):
        await part.shutdown()


async def test_harness_message_to_a_just_finished_subagent_returns_its_unread_report(
    tmp_path,
):
    store, project, harness, chat, adapter, runtime = await _setup(tmp_path)
    seen: dict = {}

    async def cannot_steer(_session_id: str, _text: str) -> bool:
        return False

    # Like Grok: the report waits for the harness's next Nebula call.
    chat.subagents.harness_steer = cannot_steer

    async def script(connection: ScriptedConnection, prompt: str) -> str:
        if "Count route files" in prompt:
            return "ROUND-ONE: three routes."
        if "after your last report" in prompt:
            return "ROUND-TWO: four routes."
        started = _payload(
            await connection.call(
                "subagent.start", task="Count route files", name="Routes"
            )
        )
        while (
            await store.get(ChatSubagent, started["subagent_id"])
        ).status != ChatSubagentStatus.COMPLETED:
            await asyncio.sleep(0.01)
        seen["message"] = _payload(
            await connection.call(
                "subagent.message",
                subagent_id=started["subagent_id"],
                message="Count again.",
            )
        )
        seen["wait"] = _payload(await connection.call("subagent.wait"))
        return "Counted twice."

    adapter.script = script
    _, _, turn = await _prepare(
        runtime,
        project,
        harness,
        "Delegate the work.",
        setting={"harness_profile_id": harness.id, "model": "gpt-test"},
    )
    await asyncio.wait_for(await runtime.start_chat_turn(turn.id), 20)

    assert seen["message"]["delivery"] == "new_round"
    (update,) = seen["message"]["updates"]
    assert "ROUND-ONE" in update["messages"][0]["content"]
    assert "ROUND-ONE" not in str(seen["wait"])
    assert seen["wait"]["subagents"][0]["report"] == "ROUND-TWO: four routes."
