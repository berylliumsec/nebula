from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import inspect
import json
from pathlib import Path
from typing import Awaitable, Callable

from nebula.v3.artifacts import ArtifactStore
import pytest

from nebula.v3.chat import (
    ChatCompletionRequest,
    ChatService,
    ChatToolResultConsentRequired,
)
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalWrite
from nebula.v3.chat_planning import PlanSubmission
from nebula.v3.chat_subagents import (
    REQUESTED_STOP_NOTE,
    _capability_selection,
    _page_capabilities,
    subagent_specs,
)
from nebula.v3.chat_turn_ledger import turn_history
from nebula.v3.mission_delegation import DelegatedMissionService
from nebula.v3.missions import MissionService
from nebula.v3.domain import (
    Approval,
    ChatGoalUsageCharge,
    ChatMessage,
    ChatSession,
    ChatSubagent,
    ChatSubagentMessage,
    ChatSubagentMessageDirection,
    ChatSubagentMessageStatus,
    ChatSubagentStatus,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    McpCapabilitySnapshot,
    McpServerProfile,
    McpToolSnapshot,
    McpTransport,
    NativeHookExecution,
    ProviderCapabilityVerification,
    ProviderProfile,
    ProviderVerificationStatus,
    RiskClass,
    RunBackend,
    RunBudget,
    RunStatus,
    Task,
    TaskStatus,
    utc_now,
)
from nebula.v3.providers import (
    ModelCapabilities,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelUsage,
    ProviderConfig,
    ProviderHealth,
    ProviderKind,
    ToolCall,
    ToolChoice,
    StreamEventType,
)
from nebula.v3.storage import ConflictError, NebulaStore
from nebula.v3.tool_results import MAX_EXCERPT_BYTES, model_result_bytes

CHILD_MARKER = "You are a subagent."


def test_capability_summary_pages_every_long_list() -> None:
    catalog = {
        "tool_names": [f"capability.{index:04d}" for index in range(850)],
        "mcp_servers": [
            {"id": f"mcp-{index:03d}", "name": f"Server {index}", "selected": False}
            for index in range(45)
        ],
        "skills": [
            {"name": f"skill-{index}", "path": f"/skills/{index:03d}"}
            for index in range(35)
        ],
        "command_runtime": {
            "available": True,
            "selected": True,
            "tool_names": [f"command-{index:03d}" for index in range(40)],
        },
        "hooks": [
            {"id": f"hook-{index:03d}", "name": f"Hook {index}"} for index in range(30)
        ],
        "knowledge": {"ready": True, "selected": False},
        "subagents": {"available": True, "selected": True, "depth": 0},
    }
    assert model_result_bytes(catalog) > 15_772
    summary = _page_capabilities(catalog, category=None, cursor=None, limit=25)
    assert model_result_bytes(summary) <= MAX_EXCERPT_BYTES
    previews = {
        "tool_names": summary["tool_names"],
        "mcp_servers": summary["mcp_servers"],
        "skills": summary["skills"],
        "command_tools": summary["command_runtime"]["tool_names"],
        "hooks": summary["hooks"],
    }
    expected = {
        "tool_names": catalog["tool_names"],
        "mcp_servers": catalog["mcp_servers"],
        "skills": catalog["skills"],
        "command_tools": catalog["command_runtime"]["tool_names"],
        "hooks": catalog["hooks"],
    }
    for category, first in previews.items():
        collected = list(first)
        cursor = summary["continuations"].get(category)
        while cursor is not None:
            page = _page_capabilities(
                catalog, category=category, cursor=cursor, limit=25
            )
            assert model_result_bytes(page) <= MAX_EXCERPT_BYTES
            collected.extend(page["items"])
            cursor = page["continuation_cursor"]
        assert collected == expected[category]


async def test_graceful_core_update_resumes_safe_child_before_reporting_to_parent(
    tmp_path,
):
    class WaitingProvider(RoutedProvider):
        async def stream(self, request: ModelRequest):
            del request
            yield ModelStreamEvent(type=StreamEventType.STARTED)
            await asyncio.Event().wait()

    async def scenario() -> None:
        store = NebulaStore(tmp_path / "child-core-update.db")
        engagement = await store.create(Engagement(name="Child recovery"))
        profile = await store.create(
            ProviderProfile(
                name="Local provider",
                provider_type="vllm",
                is_local=True,
                model_allowlist=["model-a"],
                metadata={"default_model": "model-a"},
            )
        )
        parent_session = await store.create(
            ChatSession(
                engagement_id=engagement.id,
                title="Supervisor",
                provider_profile_id=profile.id,
                model="model-a",
            )
        )
        parent = await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=parent_session.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.WAITING_CALLBACK,
            )
        )
        child_session = await store.create(
            ChatSession(
                engagement_id=engagement.id,
                title="Subagent",
                provider_profile_id=profile.id,
                model="model-a",
                parent_session_id=parent_session.id,
            )
        )
        reason = "Core stopped before this response completed. Review and resume it."
        child = await store.create(
            ChatTurn(
                engagement_id=engagement.id,
                session_id=child_session.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.INTERRUPTED,
                error=reason,
                reasoning="I should check the assigned item.",
                request_snapshot={
                    "subagent_child": True,
                    "model_request": ModelRequest(
                        model="model-a",
                        messages=[{"role": "user", "content": "Investigate."}],
                    ).model_dump(mode="json"),
                    "context_usage": {},
                    "recovery": {
                        "required": True,
                        "unknown_tool_call_ids": [],
                        "unknown_hook_execution_ids": [],
                    },
                },
            )
        )
        record = await store.create(
            ChatSubagent(
                engagement_id=engagement.id,
                parent_session_id=parent_session.id,
                parent_turn_id=parent.id,
                child_session_id=child_session.id,
                child_turn_id=child.id,
                provider_profile_id=profile.id,
                model="model-a",
                name="Investigator",
                task="Investigate the assigned item.",
            )
        )
        provider = WaitingProvider([], [])
        service = ChatService(store, provider_factory=lambda _: provider)
        await service.startup()
        assert (
            await store.get(ChatSubagent, record.id)
        ).status == ChatSubagentStatus.RUNNING
        assert (await service.resume_turns_stopped_by_core()) == [child.id]
        await service.subagents.reconcile_after_restart()
        assert (
            await store.get(ChatSubagent, record.id)
        ).status == ChatSubagentStatus.RUNNING
        assert (
            await store.get(ChatTurn, parent.id)
        ).status == ChatTurnStatus.WAITING_CALLBACK
        assert service.has_active_provider_turn(child.id)
        await service.shutdown()

    (await scenario())


def _response(*, calls: list[ToolCall] | None = None, text: str = "") -> ModelResponse:
    return ModelResponse(
        provider_id="provider",
        model="model-a",
        text=text,
        tool_calls=calls or [],
        usage=ModelUsage(input_tokens=2, output_tokens=1, total_tokens=3),
        finish_reason="tool_calls" if calls else "stop",
    )


def _call(call_id: str, tool: str, **arguments) -> ModelResponse:
    return _response(calls=[ToolCall(id=call_id, name=tool, arguments=arguments)])


def _met(call_id: str) -> ModelResponse:
    return _call(
        call_id,
        "report_goal_outcome",
        outcome="met",
        summary="Done.",
        evidence=["Listed in the report"],
    )


def _finish(call_id: str) -> ModelResponse:
    return _call(call_id, "finish_response")


Scripted = ModelResponse | Callable[[ModelRequest], Awaitable[ModelResponse]]


class RoutedProvider(ModelProvider):
    """Serve parent and subagent requests from separate scripts.

    A script entry is a response, or an async function of the request that
    returns one, for a step that must wait on or inspect what happened.
    """

    def __init__(self, parent: list[Scripted], child: list[Scripted]) -> None:
        super().__init__(
            ProviderConfig(
                id="provider",
                kind=ProviderKind.OPENAI_COMPATIBLE,
                base_url="http://127.0.0.1:8000/v1",
                default_model="model-a",
                model_allowlist=["model-a"],
                local=True,
                capabilities=ModelCapabilities(
                    streaming=True, tools=True, strict_tools=True
                ),
            )
        )
        self.parent = list(parent)
        self.child = list(child)
        self.parent_requests: list[ModelRequest] = []
        self.child_requests: list[ModelRequest] = []
        self.child_gate: asyncio.Event | None = None

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if request.metadata.get("operation") == "conversation_naming":
            return _response(text="Named")
        if CHILD_MARKER in (request.instructions or ""):
            self.child_requests.append(request)
            if self.child_gate is not None:
                await self.child_gate.wait()
            if not self.child:
                raise AssertionError("child script was exhausted")
            upcoming = self.child[0]
            if (
                request.tool_choice != ToolChoice.NONE
                and isinstance(upcoming, ModelResponse)
                and not upcoming.tool_calls
            ):
                # Every subagent routes tools, so a scripted answer first
                # finishes routing. The synthesis keeps its tools declared
                # with calling off.
                return _finish(f"child-finish-{len(self.child_requests)}")
            return await _play(self.child.pop(0), request)
        self.parent_requests.append(request)
        if not self.parent:
            raise AssertionError("parent script was exhausted")
        return await _play(self.parent.pop(0), request)

    async def health(self) -> ProviderHealth:
        return ProviderHealth(provider_id="provider", healthy=True, models=["model-a"])


async def _play(entry: Scripted, request: ModelRequest) -> ModelResponse:
    return entry if isinstance(entry, ModelResponse) else await entry(request)


async def _setup(tmp_path: Path, provider: RoutedProvider):
    store = NebulaStore(tmp_path / "subagents.db")
    project = await store.create(Engagement(id="project", name="Subagents"))
    profile = await store.create(
        ProviderProfile(
            id="provider",
            name="Provider",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
            metadata={"options": {"context_window": 32768}},
            capabilities={"streaming": True, "tool_calling": True},
            capability_verifications={
                "model-a": ProviderCapabilityVerification(
                    model="model-a", status=ProviderVerificationStatus.VERIFIED
                )
            },
        )
    )
    chat = ChatService(store, provider_factory=lambda _: provider, worker_id="worker")
    return store, project, profile, chat


def _request(
    project: Engagement, *, content: str, session_id: str | None = None, **flags
):
    return ChatCompletionRequest(
        provider_id="provider",
        engagement_id=project.id,
        session_id=session_id,
        model="model-a",
        messages=[{"role": "user", "content": content}],
        include_knowledge=False,
        stream=True,
        **flags,
    )


async def _drain(chat: ChatService, turn_id: str) -> list[str]:
    return [event async for event, _ in chat.follow_provider_turn(turn_id)]


async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout

    async def reached() -> bool:
        result = predicate()
        return bool(await result if inspect.isawaitable(result) else result)

    while not await reached():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition was not reached in time")
        await asyncio.sleep(0.01)


async def test_main_agent_plan_is_handed_to_child_without_child_planning_gate(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "start",
                    "start_subagent",
                    task="Inspect auth routes.",
                    name="Auth",
                    context=None,
                ),
                _finish("finish"),
                _response(text="Delegated."),
            ],
            child=[_response(text="Auth routes checked.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(
            _request(
                project,
                content="Inspect the auth routes with a subagent.",
                planning_enabled=True,
                allow_subagents=True,
            )
        )
        assert prepared.turn is not None
        parent_session = prepared.session or prepared.pending_session
        assert parent_session is not None
        plan = await chat.plans.ensure(prepared.turn, parent_session)
        assert plan is not None
        (
            await chat.plans.submit(
                plan,
                PlanSubmission(
                    steps=[
                        {
                            "action": "Inspect auth routes",
                            "expected_outcome": "List reachable auth paths",
                        }
                    ],
                    tool_names=["start_subagent", "finish_response"],
                    native_categories=["isolated_workspace_read"],
                    no_file_work=True,
                    unresolved_dependencies=["Confirm the route owner"],
                ),
                available_tools={"start_subagent", "finish_response"},
                native_categories={"isolated_workspace_read"},
                workspace=tmp_path,
            )
        )
        await _drain(chat, (await chat.start_provider_turn(prepared)))
        await _until(lambda: bool(provider.child_requests))
        (record,) = await store.list_entities(ChatSubagent)
        child_session = await store.get(ChatSession, record.child_session_id)
        assert record.parent_request["planning_enabled"] is True
        assert child_session.metadata["planning_enabled"] is True
        child_prompt = provider.child_requests[0].messages[-1].content
        assert "Main agent's shared task plan:" in child_prompt
        assert '"action": "Inspect auth routes"' in child_prompt
        assert '"expected_outcome": "List reachable auth paths"' in child_prompt
        assert '"tool_names": ["start_subagent", "finish_response"]' in child_prompt
        assert '"native_categories": ["isolated_workspace_read"]' in child_prompt
        assert '"unresolved_dependencies": ["Confirm the route owner"]' in child_prompt
        child_turn = await store.get(ChatTurn, record.child_turn_id)
        assert child_turn.request_snapshot["planning_enabled"] is True
        assert (await chat.plans.required(child_turn, child_session)) is False
        assert (await chat.plans.for_turn(child_turn.id)).phase == "discovery"
        async with asyncio.timeout(5):
            while (await store.get(ChatSubagent, record.id)).result_message_id is None:
                await asyncio.sleep(0.01)
        direct_child = await chat.prepare_async(
            _request(
                project,
                content="Check one more route.",
                session_id=child_session.id,
                planning_enabled=True,
            )
        )
        assert direct_child.source_request is not None
        assert direct_child.source_request.planning_enabled is True
        await chat.shutdown()

    (await scenario())


async def _messages(store: NebulaStore, session_id: str) -> list[ChatMessage]:
    return sorted(
        (
            item
            for item in (await store.list_entities(ChatMessage, limit=1_000))
            if item.session_id == session_id
        ),
        key=lambda item: item.sequence,
    )


async def test_child_approval_is_delivered_to_its_active_supervisor(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider([], [])
        store, project, profile, chat = await _setup(tmp_path, provider)
        parent_session = await store.create(
            ChatSession(
                engagement_id=project.id,
                title="Supervisor",
                provider_profile_id=profile.id,
                model="model-a",
            )
        )
        parent_turn = await store.create(
            ChatTurn(
                engagement_id=project.id,
                session_id=parent_session.id,
                provider_profile_id=profile.id,
                model="model-a",
            )
        )
        child_session = await store.create(
            ChatSession(
                engagement_id=project.id,
                title="Subagent",
                provider_profile_id=profile.id,
                model="model-a",
                parent_session_id=parent_session.id,
                metadata={"subagent_id": "child-record"},
            )
        )
        approval = await store.create(
            Approval(
                engagement_id=project.id,
                run_id="child-turn",
                risk_class=RiskClass.LOCAL_READ,
                exact_request={
                    "tool_name": "safe_read",
                    "arguments": {"path": "/tmp/item"},
                },
                policy_rationale="approval boundary",
                requested_by="chat-assistant",
            )
        )
        child_turn = await store.create(
            ChatTurn(
                id="child-turn",
                engagement_id=project.id,
                session_id=child_session.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.WAITING_APPROVAL,
                approval_id=approval.id,
                tool_history=[
                    {
                        "name": "safe_read",
                        "arguments": {"path": "/tmp/item"},
                        "status": "waiting_approval",
                    }
                ],
            )
        )
        record = await store.create(
            ChatSubagent(
                id="child-record",
                engagement_id=project.id,
                parent_session_id=parent_session.id,
                parent_turn_id=parent_turn.id,
                child_session_id=child_session.id,
                child_turn_id=child_turn.id,
                provider_profile_id=profile.id,
                model="model-a",
                name="Reader",
                task="Read the item.",
            )
        )

        await chat.subagents.turn_settled(child_turn.id)

        (notice,) = await store.list_entities(ChatSubagentMessage)
        assert notice.subagent_id == record.id
        assert "You own the child lifecycle" in notice.content
        assert "stop_subagent" in notice.content
        assert (
            await store.get(ChatTurn, child_turn.id)
        ).status == ChatTurnStatus.WAITING_APPROVAL
        assert (
            await store.get(ChatSubagent, record.id)
        ).status == ChatSubagentStatus.RUNNING

        active_parent = await store.get(ChatTurn, parent_turn.id)
        (
            await store.update(
                ChatTurn,
                active_parent.id,
                {"status": ChatTurnStatus.COMPLETE},
                expected_revision=active_parent.revision,
            )
        )
        await chat.subagents.turn_settled(child_turn.id)

        assert (
            await store.get(ChatTurn, child_turn.id)
        ).status == ChatTurnStatus.CANCELLED
        assert (
            await store.get(ChatSubagent, record.id)
        ).status == ChatSubagentStatus.STOPPED
        posted = await _messages(store, parent_session.id)
        assert any("You own the child lifecycle" in item.content for item in posted)
        assert any(item.metadata.get("subagent_status") == "stopped" for item in posted)
        await chat.shutdown()

    (await scenario())


async def test_subagent_tools_require_opt_in(tmp_path: Path) -> None:
    async def scenario() -> None:
        provider = RoutedProvider([_response(text="plain")], [])
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(_request(project, content="Hello"))
        assert (await chat.subagents.available_capabilities(prepared.turn.id))[
            "subagents"
        ]["selected"] is False
        assert "start_subagent" not in (
            prepared.tool_components.specs if prepared.tool_components else {}
        )
        opted_in = await chat.prepare_async(
            _request(project, content="Hello", allow_subagents=True)
        )
        assert opted_in.tools_enabled is True
        assert {
            "start_subagent",
            "list_subagent_capabilities",
            "wait_subagents",
            "list_subagents",
            "message_subagent",
            "stop_subagent",
            # Every turn with tools can also keep working notes.
            "notes.write",
        } <= set(opted_in.tool_components.specs)
        assert opted_in.turn.request_snapshot["allow_subagents"] is True
        assert (await chat.subagents.available_capabilities(opted_in.turn.id))[
            "subagents"
        ]["selected"] is True
        await chat.shutdown()

    (await scenario())


async def test_supervisor_assigns_named_tools_and_a_skill_to_one_child(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        skill_path = tmp_path / ".agents" / "skills" / "route-review" / "SKILL.md"
        skill_path.parent.mkdir(parents=True)
        skill_path.write_text("Route review instruction marker.\n")
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Review routes",
                    name="Routes",
                    context=None,
                    reasoning_effort=None,
                    capabilities={
                        "tool_names": ["notes.write"],
                        "mcp_server_ids": [],
                        "skills": [{"name": "route-review", "path": str(skill_path)}],
                    },
                ),
                _finish("p2"),
                _response(text="Delegated."),
            ],
            child=[_response(text="Reviewed.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        chat.workspace_resolver = lambda _: tmp_path
        (
            await store.create(
                McpServerProfile(
                    id="on-demand",
                    name="on-demand",
                    transport=McpTransport.STDIO,
                    command="/bin/true",
                    enabled=True,
                    trusted_stdio=True,
                    capabilities=McpCapabilitySnapshot(
                        checked_at=utc_now(), tools=[McpToolSnapshot(name="read")]
                    ),
                )
            )
        )
        prepared = await chat.prepare_async(
            _request(project, content="Delegate route review", allow_subagents=True)
        )
        available = await chat.subagents.available_capabilities(prepared.turn.id)
        assert "notes.write" in available["tool_names"]
        assert available["mcp_servers"] == [
            {"id": "on-demand", "name": "on-demand", "selected": False}
        ]
        assert {"name": "route-review", "path": str(skill_path)} in available["skills"]
        await _drain(chat, (await chat.start_provider_turn(prepared)))
        await _until(lambda: bool(provider.child_requests))
        child_request = provider.child_requests[0]
        names = {tool.name for tool in child_request.tools or []}
        assert "notes.write" in names
        assert {"message_parent", "read_parent_messages"} <= names
        assert "start_subagent" not in names
        assert "Route review instruction marker." in child_request.instructions
        (record,) = await store.list_entities(ChatSubagent)
        child_turn = await store.get(ChatTurn, record.child_turn_id)
        assert child_turn.request_snapshot["allowed_tool_names"] == ["notes.write"]
        assert child_turn.request_snapshot["mcp_catalog_snapshot"] == []
        assert record.parent_request["capabilities"]["skills"][0]["path"] == str(
            skill_path
        )
        await chat.shutdown()

    (await scenario())


async def test_supervisor_discovers_and_assigns_a_lifecycle_hook_to_one_child(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        hook_dir = tmp_path / ".agents" / "hooks" / "child-audit"
        hook_dir.mkdir(parents=True)
        executable = hook_dir / "run.sh"
        executable.write_text("#!/bin/sh\ncat >/dev/null\n", encoding="utf-8")
        executable.chmod(0o700)
        (hook_dir / "hook.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "name": "Child audit",
                    "events": ["chat.turn.started", "chat.turn.completed"],
                    "command": ["run.sh"],
                    "side_effects": "none",
                    "failure_policy": "block",
                }
            ),
            encoding="utf-8",
        )
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Check the route",
                    name="Route audit",
                    capabilities={
                        "hook_ids": ["child-audit"],
                        "include_knowledge": True,
                        "command_runtime": False,
                    },
                ),
                _finish("p2"),
                _response(text="Delegated."),
            ],
            child=[_response(text="Checked.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        chat.workspace_resolver = lambda _: tmp_path
        prepared = await chat.prepare_async(
            _request(project, content="Audit a route", allow_subagents=True)
        )
        available = await chat.subagents.available_capabilities(prepared.turn.id)
        assert available["hooks"] == [
            {
                "id": "child-audit",
                "name": "Child audit",
                "events": ["chat.turn.started", "chat.turn.completed"],
                "side_effects": "none",
                "failure_policy": "block",
            }
        ]
        assert available["knowledge"] == {"ready": False, "selected": False}
        assert available["command_runtime"] == {
            "available": False,
            "selected": False,
            "tool_names": [],
        }
        await _drain(chat, (await chat.start_provider_turn(prepared)))

        async def _check_750():
            return any(
                item.child_turn_id for item in await store.list_entities(ChatSubagent)
            )

        await _until(_check_750)
        (record,) = await store.list_entities(ChatSubagent)

        async def _check_756():
            return (
                len(
                    [
                        item
                        for item in await store.list_entities(NativeHookExecution)
                        if item.chat_turn_id == record.child_turn_id
                        and item.status != "running"
                    ]
                )
                == 2
            )

        await _until(_check_756)
        executions = [
            item
            for item in (await store.list_entities(NativeHookExecution))
            if item.chat_turn_id == record.child_turn_id
        ]
        assert {item.event_name for item in executions} == {
            "chat.turn.started",
            "chat.turn.completed",
        }
        assert all(item.status == "complete" for item in executions)
        assert record.parent_request["capabilities"]["hook_ids"] == ["child-audit"]
        assert record.parent_request["include_knowledge"] is True
        assert record.parent_request["tools_enabled"] is False
        child = await store.get(ChatTurn, record.child_turn_id)
        assert child.request_snapshot["knowledge_enabled"] is True
        await chat.shutdown()

    (await scenario())


def test_capability_selection_refuses_unselected_mcp_and_keeps_launch_optional() -> (
    None
):
    from nebula.v3.tools import InvalidToolArguments

    schema = subagent_specs()["start_subagent"].input_schema
    assert "capabilities" not in schema["required"]
    assert _capability_selection(None, ["selected"]) is None
    assert _capability_selection({"mcp_server_ids": []}, ["selected"]) == {
        "mcp_server_ids": []
    }
    assert _capability_selection(
        {"mcp_server_ids": ["on-demand"]}, ["selected", "on-demand"]
    ) == {"mcp_server_ids": ["on-demand"]}
    with pytest.raises(InvalidToolArguments, match="not enabled and probed"):
        _capability_selection({"mcp_server_ids": ["other"]}, ["selected"])
    assert _capability_selection({"hook_ids": ["audit"]}, []) == {"hook_ids": ["audit"]}
    assert _capability_selection(
        {"include_knowledge": True, "command_runtime": False}, []
    ) == {"include_knowledge": True, "command_runtime": False}
    with pytest.raises(InvalidToolArguments, match="invalid command_runtime"):
        _capability_selection({"command_runtime": "true"}, [])
    assert _capability_selection(
        {"allow_subagents": True, "max_active_subagents": 2}, []
    ) == {"allow_subagents": True, "max_active_subagents": 2}


async def test_conversation_child_can_discover_and_delegate_to_its_own_child(
    tmp_path: Path,
) -> None:
    class NestedProvider(RoutedProvider):
        def __init__(self) -> None:
            super().__init__(
                parent=[
                    _call(
                        "root-start",
                        "start_subagent",
                        task="Review routes.",
                        name="Reviewer",
                        context=None,
                        capabilities={
                            "allow_subagents": True,
                            "max_active_subagents": 2,
                            "tool_names": [],
                        },
                    ),
                    _call("root-wait", "wait_subagents", subagent_ids=None, mode=None),
                    _finish("root-finish"),
                    _response(text="Review complete."),
                ],
                child=[],
            )
            self.store: NebulaStore | None = None
            self.grandchild_requests: list[ModelRequest] = []
            self.reviewer_script: list[Scripted] = [
                _call("reviewer-catalog", "list_subagent_capabilities"),
                _call(
                    "reviewer-start",
                    "start_subagent",
                    task="Count route files.",
                    name="Counter",
                    context=None,
                    capabilities={"tool_names": []},
                ),
                _call("reviewer-wait", "wait_subagents", subagent_ids=None, mode=None),
                _finish("reviewer-finish"),
                _response(text="I found three routes."),
            ]
            self.counter_script: list[Scripted] = [
                _response(text="Counted three files.")
            ]

        async def complete(self, request: ModelRequest) -> ModelResponse:
            if request.metadata.get("operation") == "conversation_naming":
                return _response(text="Named")
            session_id = request.metadata.get("chat_session_id")
            if isinstance(session_id, str) and self.store is not None:
                session = await self.store.get(ChatSession, session_id)
                if session.parent_session_id:
                    parent = await self.store.get(
                        ChatSession, session.parent_session_id
                    )
                    if parent.parent_session_id:
                        self.grandchild_requests.append(request)
                        script = self.counter_script
                    else:
                        self.child_requests.append(request)
                        script = self.reviewer_script
                    if not script:
                        raise AssertionError("nested provider script was exhausted")
                    upcoming = script[0]
                    if (
                        request.tool_choice != ToolChoice.NONE
                        and isinstance(upcoming, ModelResponse)
                        and not upcoming.tool_calls
                    ):
                        return _finish(f"nested-finish-{len(self.child_requests)}")
                    return await _play(script.pop(0), request)
            return await super().complete(request)

    async def scenario() -> None:
        provider = NestedProvider()
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.store = store
        prepared = await chat.prepare_async(
            _request(project, content="Review routes.", allow_subagents=True)
        )
        await _drain(chat, (await chat.start_provider_turn(prepared)))

        async def _check_896():
            return len(await store.list_entities(ChatSubagent)) == 2

        await _until(_check_896)

        async def _check_898():
            return all(
                record.status == ChatSubagentStatus.COMPLETED
                for record in await store.list_entities(ChatSubagent)
            )

        await _until(_check_898)
        reviewer, counter = sorted(
            (await store.list_entities(ChatSubagent)),
            key=lambda record: record.started_at,
        )
        assert reviewer.parent_request["allow_subagents"] is True
        assert reviewer.parent_request["max_active_subagents"] == 2
        assert counter.parent_session_id == reviewer.child_session_id
        assert provider.child_requests and provider.grandchild_requests
        reviewer_turn = await store.get(ChatTurn, reviewer.child_turn_id)
        assert reviewer_turn.request_snapshot["allow_subagents"] is True
        assert "list_subagent_capabilities" in {
            step["name"] for step in (await _history(store, reviewer_turn))
        }
        assert (await chat.subagents.available_capabilities(reviewer_turn.id))[
            "subagents"
        ]["depth"] == 1
        assert (
            await ChatGoalService(store).has_working_subagents(
                reviewer.parent_session_id
            )
        ) is False

        async def _check_925():
            return any(
                "Nested subagent Counter" in message.content
                for message in await store.list_entities(ChatSubagentMessage)
            )

        await _until(_check_925)
        await chat.shutdown()

    (await scenario())


async def test_provider_mission_supervisor_creates_child_and_records_result(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "mission-start",
                    "start_subagent",
                    task="Inspect routes.",
                    name="Routes",
                    context=None,
                    capabilities={"tool_names": []},
                ),
                _call("mission-wait", "wait_subagents", subagent_ids=None, mode=None),
                _finish("mission-finish"),
                _response(text="First supervisor answer."),
                _finish("synthesis-finish"),
                _response(text="Final Mission result."),
            ],
            child=[_response(text="Routes inspected.")],
        )
        store, project, profile, chat = await _setup(tmp_path, provider)
        delegated = DelegatedMissionService(store, chat, None)  # type: ignore[arg-type]
        run = await delegated.start(
            engagement_id=project.id,
            name="Route review",
            objective="Review the routes",
            backend=RunBackend.NATIVE,
            provider_id=profile.id,
            harness_profile_id=None,
            harness_session_id=None,
            model="model-a",
            subagent_provider_id=None,
            subagent_model=None,
            mcp_server_ids=[],
            stages=[],
            budget=RunBudget(max_concurrency=2),
            tools_enabled=False,
            allow_cloud_tool_results=False,
        )

        async def _check_977():
            return (await store.get(type(run), run.id)).status in {
                RunStatus.COMPLETE,
                RunStatus.FAILED,
            }

        await _until(_check_977)
        final = await store.get(type(run), run.id)
        assert final.status == RunStatus.COMPLETE, final.metadata.get("final_summary")
        assert final.metadata["final_summary"] == "Final Mission result."
        assert final.metadata["completed_tasks"] == 2
        assert final.metadata["total_tasks"] == 2
        tasks = await store.find_entities(Task, {"run_id": run.id})
        assert {task.title for task in tasks} == {"Mission supervisor", "Routes"}
        assert {task.status for task in tasks} == {TaskStatus.COMPLETE}
        # The last turn ends the Mission, so it can start no work: a message to a
        # finished subagent is another round. Otherwise it has the first one's
        # tools, the same in each of its requests, and the chat its settings.
        first = provider.parent_requests[0]
        *_, routing, last = provider.parent_requests
        assert {tool.name for tool in first.tools} - {
            tool.name for tool in last.tools
        } == {"start_subagent", "message_subagent"}
        assert {tool.name for tool in routing.tools} == {
            tool.name for tool in last.tools
        }
        assert "start_subagent delegates" not in (routing.instructions or "")
        session = await store.get(
            ChatSession, run.metadata["supervisor_chat_session_id"]
        )
        assert session.metadata["allow_subagents"] is True
        assert session.metadata["max_active_subagents"] == 2
        await delegated.shutdown()
        await chat.shutdown()

    (await scenario())


async def test_fixed_plan_recovery_leaves_live_delegated_mission_with_its_chat_owner(
    tmp_path: Path,
) -> None:
    class PausedProvider(RoutedProvider):
        def __init__(self) -> None:
            super().__init__(
                parent=[_finish("done"), _response(text="Done.")], child=[]
            )
            self.gate = asyncio.Event()

        async def complete(self, request: ModelRequest) -> ModelResponse:
            if request.metadata.get("operation") != "conversation_naming":
                await self.gate.wait()
            return await super().complete(request)

    async def scenario() -> None:
        provider = PausedProvider()
        store, project, profile, chat = await _setup(tmp_path, provider)
        delegated = DelegatedMissionService(store, chat, None)  # type: ignore[arg-type]
        run = await delegated.start(
            engagement_id=project.id,
            name="Recovery",
            objective="Check scope",
            backend=RunBackend.NATIVE,
            provider_id=profile.id,
            harness_profile_id=None,
            harness_session_id=None,
            model="model-a",
            subagent_provider_id=None,
            subagent_model=None,
            mcp_server_ids=[],
            stages=[],
            budget=RunBudget(),
            tools_enabled=False,
            allow_cloud_tool_results=False,
        )
        fixed = MissionService(store, checkpoint_path=tmp_path / "checkpoints.db")
        await fixed.startup()
        assert (await store.get(type(run), run.id)).status == RunStatus.RUNNING
        assert not fixed.active_run_ids
        await fixed.shutdown()
        provider.gate.set()

        async def _check_1038():
            return (await store.get(type(run), run.id)).status == RunStatus.COMPLETE

        await _until(_check_1038)
        await delegated.shutdown()
        await chat.shutdown()

    (await scenario())


async def test_stopping_delegated_mission_stops_supervisor_turn(tmp_path: Path) -> None:
    class PausedProvider(RoutedProvider):
        def __init__(self) -> None:
            super().__init__(
                parent=[_finish("done"), _response(text="Done.")], child=[]
            )
            self.gate = asyncio.Event()

        async def complete(self, request: ModelRequest) -> ModelResponse:
            if request.metadata.get("operation") != "conversation_naming":
                await self.gate.wait()
            return await super().complete(request)

    async def scenario() -> None:
        provider = PausedProvider()
        store, project, profile, chat = await _setup(tmp_path, provider)
        delegated = DelegatedMissionService(store, chat, None)  # type: ignore[arg-type]
        run = await delegated.start(
            engagement_id=project.id,
            name="Stop review",
            objective="Check scope",
            backend=RunBackend.NATIVE,
            provider_id=profile.id,
            harness_profile_id=None,
            harness_session_id=None,
            model="model-a",
            subagent_provider_id=None,
            subagent_model=None,
            mcp_server_ids=[],
            stages=[],
            budget=RunBudget(),
            tools_enabled=False,
            allow_cloud_tool_results=False,
        )
        await delegated.stop(run.id, reason="Operator stopped the Mission")
        stopped = await store.get(type(run), run.id)
        assert stopped.status == RunStatus.CANCELLED
        turn = await store.get(
            ChatTurn, str(stopped.metadata["supervisor_chat_turn_id"])
        )
        assert turn.status == ChatTurnStatus.CANCELLED
        assert (
            await store.get(Task, f"supervisor-{run.id}")
        ).status == TaskStatus.CANCELLED
        assert (await store.replay_events(run.id))[-1].event_type == "run.cancelled"
        provider.gate.set()
        await delegated.shutdown()
        await chat.shutdown()

    (await scenario())


async def test_restart_finishes_a_saved_delegated_mission_stop_once(
    tmp_path: Path,
) -> None:
    """Core died after saving the operator's stop, with the child still running."""

    provider = RoutedProvider(
        parent=[
            _call(
                "mission-start",
                "start_subagent",
                task="Inspect routes.",
                name="Routes",
                context=None,
                capabilities={"tool_names": []},
            ),
            _finish("mission-finish"),
            _response(text="Started a subagent."),
            _finish("synthesis-finish"),
            _response(text="Final Mission result."),
        ],
        child=[_response(text="Routes inspected.")],
    )
    provider.child_gate = asyncio.Event()
    store, project, profile, chat = await _setup(tmp_path, provider)
    delegated = DelegatedMissionService(store, chat, None)  # type: ignore[arg-type]
    run = await delegated.start(
        engagement_id=project.id,
        name="Stop review",
        objective="Review the routes",
        backend=RunBackend.NATIVE,
        provider_id=profile.id,
        harness_profile_id=None,
        harness_session_id=None,
        model="model-a",
        subagent_provider_id=None,
        subagent_model=None,
        mcp_server_ids=[],
        stages=[],
        budget=RunBudget(max_concurrency=2),
        tools_enabled=False,
        allow_cloud_tool_results=False,
    )

    async def supervisor_answered():
        turn = await store.get(ChatTurn, run.metadata["supervisor_chat_turn_id"])
        return turn.status == ChatTurnStatus.COMPLETE

    await _until(supervisor_answered)
    await delegated.shutdown()
    saved = await store.get(type(run), run.id)
    await store.update(
        type(run),
        run.id,
        {
            "metadata": {
                **saved.metadata,
                "stop_request": {"reason": "Wrong target", "status": "cancelled"},
            }
        },
        expected_revision=saved.revision,
    )
    await chat.shutdown()

    chat = ChatService(store, provider_factory=lambda _: provider, worker_id="again")
    await chat.startup()
    await chat.resume_turns_stopped_by_core()
    await chat.subagents.reconcile_after_restart()
    delegated = DelegatedMissionService(store, chat, None)  # type: ignore[arg-type]
    await delegated.startup()

    async def ended():
        return (await store.get(type(run), run.id)).status != RunStatus.RUNNING

    await _until(ended)
    final = await store.get(type(run), run.id)
    assert final.status == RunStatus.CANCELLED
    assert final.metadata["final_summary"] == "Wrong target"
    (child,) = await store.list_entities(ChatSubagent)
    assert child.status == ChatSubagentStatus.STOPPED
    tasks = await store.find_entities(Task, {"run_id": run.id})
    assert [task.status for task in tasks] == [TaskStatus.CANCELLED] * 2

    # Another start, or the operator's own second Stop, changes nothing.
    await delegated.startup()
    await delegated.stop(run.id, reason="Stopped again")
    assert await store.get(type(run), run.id) == final
    assert await store.get(ChatSubagent, child.id) == child
    assert await store.find_entities(Task, {"run_id": run.id}) == tasks
    events = [event.event_type for event in await store.replay_events(run.id)]
    assert events.count("run.cancelled") == 1
    await delegated.shutdown()
    await chat.shutdown()


async def test_root_goal_sees_running_grandchild_below_completed_child(
    tmp_path: Path,
) -> None:
    store, project, profile, chat = await _setup(tmp_path, RoutedProvider([], []))
    root = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Root",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    first = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="First",
            provider_profile_id=profile.id,
            model="model-a",
            parent_session_id=root.id,
            metadata={"subagent_id": "first-record"},
        )
    )
    second = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Second",
            provider_profile_id=profile.id,
            model="model-a",
            parent_session_id=first.id,
            metadata={"subagent_id": "second-record"},
        )
    )
    root_turn = await store.create(
        ChatTurn(
            engagement_id=project.id,
            session_id=root.id,
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    first_turn = await store.create(
        ChatTurn(
            engagement_id=project.id,
            session_id=first.id,
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    (
        await store.create(
            ChatSubagent(
                id="first-record",
                engagement_id=project.id,
                parent_session_id=root.id,
                parent_turn_id=root_turn.id,
                child_session_id=first.id,
                child_turn_id=first_turn.id,
                provider_profile_id=profile.id,
                model="model-a",
                name="First",
                task="Delegate.",
                status=ChatSubagentStatus.COMPLETED,
                finished_at=utc_now(),
            )
        )
    )
    grandchild = await store.create(
        ChatSubagent(
            id="second-record",
            engagement_id=project.id,
            parent_session_id=first.id,
            parent_turn_id=first_turn.id,
            child_session_id=second.id,
            provider_profile_id=profile.id,
            model="model-a",
            name="Second",
            task="Count.",
        )
    )
    goals = ChatGoalService(store)
    from sqlalchemy import event

    subagent_reads = []

    def record(_conn, _cursor, statement, parameters, *_args):
        if "chat_subagents" in parameters and statement.lstrip().startswith("SELECT"):
            subagent_reads.append((statement, parameters))

    engine = store.database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert await goals.has_working_subagents(root.id)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(subagent_reads) == 2
    for (statement, parameters), parent in zip(subagent_reads, (root.id, first.id)):
        assert any("parent_session_id" in str(value) for value in parameters)
        assert parent in parameters
        assert any("child_session_id" in str(value) for value in parameters)
        assert "entities.payload AS entities_payload" not in statement
    assert [
        item.id for item in (await chat.subagents.descendants_for_session(root.id))
    ] == [
        "first-record",
        "second-record",
    ]
    (
        await store.update(
            ChatSubagent,
            grandchild.id,
            {"status": ChatSubagentStatus.COMPLETED, "finished_at": utc_now()},
            expected_revision=grandchild.revision,
        )
    )
    for index in range(64):
        (
            await store.create(
                ChatSubagent(
                    engagement_id=project.id,
                    parent_session_id="unrelated-root",
                    parent_turn_id=root_turn.id,
                    child_session_id=f"settled-sibling-{index}",
                    name=f"Settled {index}",
                    task="Previously finished.",
                    status=ChatSubagentStatus.COMPLETED,
                    finished_at=utc_now(),
                )
            )
        )
    assert not await goals.has_working_subagents(root.id)


async def test_supervisor_can_enable_ready_command_runtime_for_one_child(
    tmp_path: Path,
) -> None:
    from nebula.v3.domain import ScopePolicy
    from nebula.v3.runtime_platform import RuntimeToolComponents
    from nebula.v3.tools import ToolSpec

    class ReadyRuntime:
        async def chat_components(self, *, engagement_id: str, extra_components=None):
            assert extra_components is None
            return RuntimeToolComponents(
                broker=object(),
                scope=ScopePolicy(engagement_id=engagement_id),
                workspace=tmp_path,
                specs={
                    "run_command": ToolSpec(
                        name="run_command",
                        description="Run a project command.",
                        input_schema={"type": "object"},
                        output_schema={"type": "object"},
                        risk_class=RiskClass.LOCAL_READ,
                    )
                },
                runtime_digest="test-ready-runtime",
            )

    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "start",
                    "start_subagent",
                    task="Check runtime.",
                    name="Runner",
                    context=None,
                    capabilities={"command_runtime": True},
                ),
                _finish("finish"),
                _response(text="Delegated."),
            ],
            child=[_response(text="Runtime is available.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        chat.automation_tool_platform = ReadyRuntime()
        profile = await store.get(ProviderProfile, "provider")
        (
            await store.update(
                ProviderProfile,
                profile.id,
                {"metadata": {"options": {"context_window": 32768}}},
                expected_revision=profile.revision,
            )
        )
        prepared = await chat.prepare_async(
            _request(project, content="Delegate runtime check.", allow_subagents=True)
        )
        assert prepared.turn is not None
        catalog = await chat.subagents.available_capabilities(prepared.turn.id)
        assert catalog["command_runtime"] == {
            "available": True,
            "selected": False,
            "tool_names": ["run_command"],
        }
        assert "run_command" in catalog["tool_names"]
        await _drain(chat, (await chat.start_provider_turn(prepared)))

        async def _check_1289():
            return any(
                record.child_turn_id
                for record in await store.list_entities(ChatSubagent)
            )

        await _until(_check_1289)
        (record,) = await store.list_entities(ChatSubagent)
        child = await store.get(ChatTurn, record.child_turn_id)
        assert record.parent_request["tools_enabled"] is True
        assert child.request_snapshot["include_oci_tools"] is True
        assert "run_command" in child.request_snapshot["available_tool_names"]
        await chat.shutdown()

    (await scenario())


async def test_child_catalog_says_why_command_tools_are_unavailable(
    tmp_path: Path,
) -> None:
    from nebula.v3.automation_runtime import AutomationRuntimeUnavailable

    detail = "Command tools (run_command, process_io) are unavailable in this session: no runtime."

    class UnpreparedRuntime:
        async def chat_components(self, *, engagement_id: str, extra_components=None):
            del engagement_id, extra_components
            raise AutomationRuntimeUnavailable("prepare the runtime")

        async def command_runtime_unavailable_detail(self, engagement_id, error=None):
            assert isinstance(error, AutomationRuntimeUnavailable)
            del engagement_id
            return detail

    async def scenario() -> None:
        provider = RoutedProvider(parent=[_response(text="Done.")], child=[])
        store, project, _, chat = await _setup(tmp_path, provider)
        chat.automation_tool_platform = UnpreparedRuntime()
        prepared = await chat.prepare_async(
            _request(project, content="What can children use?", allow_subagents=True)
        )
        assert prepared.turn is not None
        catalog = await chat.subagents.available_capabilities(prepared.turn.id)
        assert catalog["command_runtime"] == {
            "available": False,
            "selected": False,
            "tool_names": [],
            "unavailable_reason": detail,
        }
        assert "run_command" not in catalog["tool_names"]
        await chat.shutdown()

    (await scenario())


async def test_assigned_tool_names_are_enforced_by_the_execution_broker(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from nebula.v3.domain import ScopePolicy
    from nebula.v3.runtime_platform import (
        RuntimeToolComponents,
        restrict_tool_components,
    )
    from nebula.v3.tools import InvalidToolArguments

    class Broker:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def execute(self, invocation, scope, *, approval=None):
            self.calls.append(invocation.tool_name)
            return invocation.tool_name

    async def scenario() -> None:
        broker = Broker()
        scope = ScopePolicy(engagement_id="project")
        components = RuntimeToolComponents(
            broker=broker,
            scope=scope,
            workspace=tmp_path,
            specs={"allowed": object(), "blocked": object()},
        )
        narrowed = restrict_tool_components(components, ["allowed"])
        assert set(narrowed.specs) == {"allowed"}
        with pytest.raises(InvalidToolArguments, match="not assigned"):
            await narrowed.broker.execute(SimpleNamespace(tool_name="blocked"), scope)
        assert broker.calls == []
        assert (
            await narrowed.broker.execute(SimpleNamespace(tool_name="allowed"), scope)
            == "allowed"
        )
        assert broker.calls == ["allowed"]

    (await scenario())


async def test_cloud_subagent_turn_asks_for_tool_result_consent_before_acceptance(
    tmp_path: Path,
) -> None:
    """Subagent tools send their results to the model, so a cloud turn asks.

    The composer used to leave Subagents out of its consent decision; Core then
    refused the send. The refusal is typed and comes before acceptance, so the
    client can ask the operator and send the same request again.
    """

    async def scenario() -> None:
        provider = RoutedProvider([_response(text="plain")], [])
        provider.config = provider.config.model_copy(update={"local": False})
        store = NebulaStore(tmp_path / "cloud-subagents.db")
        project = await store.create(
            Engagement(
                id="project",
                name="Subagents",
                work_enabled=False,
                assistant_defaults={"allow_agent_messaging": False},
            )
        )
        (
            await store.create(
                ProviderProfile(
                    id="provider",
                    name="Cloud provider",
                    provider_type="custom",
                    endpoint="https://provider.invalid/v1",
                    is_local=False,
                    model_allowlist=["model-a"],
                    capabilities={"streaming": True, "tool_calling": True},
                    capability_verifications={
                        "model-a": ProviderCapabilityVerification(
                            model="model-a", status=ProviderVerificationStatus.VERIFIED
                        )
                    },
                    privacy={"permits_sensitive_data": True},
                )
            )
        )
        chat = ChatService(store, provider_factory=lambda _: provider)

        with pytest.raises(ChatToolResultConsentRequired) as refused:
            await chat.prepare_async(
                _request(project, content="Split the work.", allow_subagents=True)
            )
        assert refused.value.code == "tool_result_consent_required"
        assert refused.value.families == ("subagents",)
        assert "Cloud provider" in refused.value._nebula_diagnostic_operator_detail
        assert (await store.list_entities(ChatSession, include_temporary=True)) == []
        assert (await store.list_entities(ChatTurn)) == []

        prepared = await chat.prepare_async(
            _request(
                project,
                content="Split the work.",
                allow_subagents=True,
                allow_cloud_tool_results=True,
            )
        )
        assert prepared.tools_enabled is True
        assert prepared.tool_components is not None
        assert "start_subagent" in prepared.tool_components.specs
        # Without Subagents the same cloud chat carries no tools and needs no consent.
        plain = await chat.prepare_async(_request(project, content="Just answer."))
        assert plain.tools_enabled is False
        await chat.shutdown()

    (await scenario())


async def test_wait_resumes_parent_with_report_and_posts_result(tmp_path: Path) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Count the route files.",
                    name="Count routes",
                    context=None,
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
                _finish("p3"),
                _response(text="There are three route files."),
            ],
            child=[_response(text="Found 3 route files.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        # Hold the child until the parent is paused so the wait path is exercised.
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Split the work.", allow_subagents=True)
        )
        assert prepared.tool_components is not None
        assert (
            prepared.tool_components.specs["wait_subagents"].display_name
            == "Collect delegated reports"
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        events = await _drain(chat, parent_turn_id)
        assert "callback_required" in events
        paused = await store.get(ChatTurn, parent_turn_id)
        assert paused.status == ChatTurnStatus.WAITING_CALLBACK
        assert (await _history(store, paused))[-1]["subagent_wait"]["mode"] == "all"
        assert (await _history(store, paused))[-1][
            "result_summary"
        ] == "Waiting for delegated work."

        provider.child_gate.set()

        async def _check_1458():
            return (
                await store.get(ChatTurn, parent_turn_id)
            ).status == ChatTurnStatus.COMPLETE

        await _until(_check_1458)

        parent = await store.get(ChatTurn, parent_turn_id)
        wait_entry = (await _history(store, parent))[1]
        assert wait_entry["name"] == "wait_subagents"
        assert wait_entry["status"] == "complete"
        assert "Found 3 route files." in wait_entry["provider_result"]
        (record,) = await store.list_entities(ChatSubagent)
        assert record.status == ChatSubagentStatus.COMPLETED
        assert record.result == "Found 3 route files."
        assert record.name == "Count routes"
        child_session = await store.get(ChatSession, record.child_session_id)
        assert child_session.parent_session_id == parent.session_id
        # Approval mode is the project's automation policy; the child runs in the
        # parent's project, so it inherits always/on-boundary/never unchanged.
        assert child_session.engagement_id == parent.engagement_id
        assert (
            await store.get(ChatTurn, record.child_turn_id)
        ).engagement_id == parent.engagement_id
        # Children never receive the delegation tools and are told they are subagents.
        for request in provider.child_requests:
            assert not any(
                tool.name.endswith("subagent") or tool.name == "wait_subagents"
                for tool in request.tools
            )

        async def _check_1487():
            return (
                await store.get(ChatSubagent, record.id)
            ).result_message_id is not None

        await _until(_check_1487)
        messages = await _messages(store, parent.session_id)
        assert [item.metadata.get("kind") for item in messages][-1] == "subagent_result"
        assert messages[-1].content.startswith("Subagent finished: Count routes")
        assert messages[-2].content == "There are three route files."
        await chat.shutdown()

    (await scenario())


async def test_late_report_is_posted_after_parent_reply(tmp_path: Path) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Review the auth module.",
                    name=None,
                    context="Focus on session cookies.",
                ),
                _finish("p2"),
                _response(text="Started a review; it will report back."),
            ],
            child=[_response(text="Cookies lack SameSite.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Review auth.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        parent = await store.get(ChatTurn, parent_turn_id)
        assert parent.status == ChatTurnStatus.COMPLETE
        (record,) = await store.list_entities(ChatSubagent)
        assert record.status == ChatSubagentStatus.RUNNING
        await _until(lambda: bool(provider.child_requests))
        assert (
            "Focus on session cookies."
            in provider.child_requests[0].messages[-1].content
        )

        provider.child_gate.set()

        async def _check_1533():
            return (
                await store.get(ChatSubagent, record.id)
            ).result_message_id is not None

        await _until(_check_1533)
        messages = await _messages(store, parent.session_id)
        assert messages[-2].content == "Started a review; it will report back."
        assert messages[-1].metadata["subagent_status"] == "completed"
        assert "Cookies lack SameSite." in messages[-1].content
        session = await store.get(ChatSession, parent.session_id)
        assert session.metadata["last_sequence"] == messages[-1].sequence
        await chat.shutdown()

    (await scenario())


async def test_subagents_stop_together_and_report_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = RoutedProvider(
        parent=[
            *(
                _call(
                    f"p{index}",
                    "start_subagent",
                    task="Long task.",
                    name=f"Slow {index}",
                    context=None,
                )
                for index in range(4)
            ),
            _finish("finish"),
            _response(text="Started them."),
        ],
        child=[],
    )
    store, project, _, chat = await _setup(tmp_path, provider)
    provider.child_gate = asyncio.Event()
    prepared = await chat.prepare_async(
        _request(project, content="Go.", allow_subagents=True)
    )
    parent_turn_id = await chat.start_provider_turn(prepared)
    await _drain(chat, parent_turn_id)
    session_id = (await store.get(ChatTurn, parent_turn_id)).session_id
    records = await chat.subagents.for_session(session_id)
    assert len(records) == 4
    await _until(lambda: len(provider.child_requests) == 4)
    # The parent's own turn delivers once as it ends; that is not counted here.
    await chat._active_provider_turns[parent_turn_id].task

    # Every stop must be under way before any may finish, and one fails.
    stop_turn, deliver = chat.stop_provider_turn, chat.subagents.deliver_pending
    stopping: list[str] = []
    together = asyncio.Event()
    delivered: list[str] = []

    async def stop_together(turn_id: str):
        stopping.append(turn_id)
        if len(stopping) == 4:
            together.set()
        await asyncio.wait_for(together.wait(), 5)
        if turn_id == records[0].child_turn_id:
            raise RuntimeError("stop refused")
        return await stop_turn(turn_id)

    async def count_delivery(parent_session_id: str) -> None:
        delivered.append(parent_session_id)
        await deliver(parent_session_id)

    monkeypatch.setattr(chat, "stop_provider_turn", stop_together)
    monkeypatch.setattr(chat.subagents, "deliver_pending", count_delivery)
    failures = await chat.subagents.stop_many(records, reason=REQUESTED_STOP_NOTE)

    assert [str(item) for item in failures] == ["stop refused"]
    assert delivered.count(session_id) == 1
    refused, *stopped = [await store.get(ChatSubagent, item.id) for item in records]
    assert refused.status == ChatSubagentStatus.RUNNING
    assert {item.status for item in stopped} == {ChatSubagentStatus.STOPPED}
    assert {item.error for item in stopped} == {REQUESTED_STOP_NOTE}
    posted = [
        item
        for item in await _messages(store, session_id)
        if item.metadata.get("subagent_status") == "stopped"
    ]
    assert len(posted) == 3
    monkeypatch.undo()
    await chat.shutdown()


async def test_stopping_parent_stops_its_subagents(tmp_path: Path) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1", "start_subagent", task="Long task.", name="Slow", context=None
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode="any"),
            ],
            child=[],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Go.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        (record,) = await store.list_entities(ChatSubagent)
        await _until(lambda: bool(provider.child_requests))

        await chat.stop_provider_turn(parent_turn_id)

        assert (
            await store.get(ChatTurn, parent_turn_id)
        ).status == ChatTurnStatus.CANCELLED
        stopped = await store.get(ChatSubagent, record.id)
        assert stopped.status == ChatSubagentStatus.STOPPED
        assert (
            await store.get(ChatTurn, stopped.child_turn_id)
        ).status == ChatTurnStatus.CANCELLED
        messages = await _messages(
            store, (await store.get(ChatTurn, parent_turn_id)).session_id
        )
        assert messages[-1].metadata["subagent_status"] == "stopped"
        await chat.shutdown()

    (await scenario())


async def _fan_out(
    tmp_path: Path, count: int, **flags
) -> tuple[NebulaStore, ChatTurn, RoutedProvider]:
    """Start ``count`` subagents in one response while every child is held."""

    async def scenario() -> tuple[NebulaStore, ChatTurn, RoutedProvider]:
        starts = [
            _call(
                f"p{index}",
                "start_subagent",
                task=f"Task {index}.",
                name=None,
                context=None,
            )
            for index in range(count)
        ]
        provider = RoutedProvider(
            parent=[*starts, _finish("done"), _response(text="Fanned out.")],
            child=[],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Fan out.", allow_subagents=True, **flags)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        parent = await store.get(ChatTurn, parent_turn_id)
        for record in await store.list_entities(ChatSubagent):
            await chat.subagents.stop(record.id)
        assert {item.status for item in (await store.list_entities(ChatSubagent))} == {
            ChatSubagentStatus.STOPPED
        }
        await chat.shutdown()
        return store, parent, provider

    return await scenario()


async def test_subagents_are_unlimited_unless_the_operator_sets_a_limit(
    tmp_path: Path,
) -> None:
    # More than the three-at-once and six-per-response caps that used to apply.
    store, parent, provider = await _fan_out(tmp_path, 8)

    assert [entry["status"] for entry in (await _history(store, parent))] == [
        "complete"
    ] * 8
    assert len((await store.list_entities(ChatSubagent))) == 8
    assert parent.request_snapshot["max_active_subagents"] is None
    assert "running at once" not in (provider.parent_requests[0].instructions or "")


async def test_operator_subagent_limit_is_reported_to_the_model(tmp_path: Path) -> None:
    store, parent, provider = await _fan_out(tmp_path, 3, max_active_subagents=2)

    statuses = [entry["status"] for entry in (await _history(store, parent))]
    assert statuses == ["complete", "complete", "failed"]
    # A tool failure carries no exception text (docs/TOOL_FAILURE_CONTRACT.md):
    # a capacity refusal carries the limit as Core's numbers, and the
    # instructions state it too, asserted below.
    refused = json.loads((await _history(store, parent))[-1]["provider_result"])
    assert refused["schema"] == "nebula.tool-failure/v1"
    assert refused["tool"] == "start_subagent"
    assert refused["category"] == "capacity_reached"
    assert refused["side_effects"] == "none"
    assert refused["retry_safe"] is True
    assert refused["limit"] == {
        "resource": "running_subagents",
        "maximum": 2,
        "current": 2,
    }
    assert len((await store.list_entities(ChatSubagent))) == 2
    assert parent.request_snapshot["max_active_subagents"] == 2
    assert "at most 2 running at once" in (
        provider.parent_requests[0].instructions or ""
    )
    session = await store.get(ChatSession, parent.session_id)
    assert session.metadata["max_active_subagents"] == 2


async def test_restart_keeps_recoverable_subagent_round_live(tmp_path: Path) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1", "start_subagent", task="Long task.", name="Slow", context=None
                ),
                _finish("p2"),
                _response(text="Delegated."),
            ],
            child=[],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Go.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        (record,) = await store.list_entities(ChatSubagent)
        await _until(lambda: bool(provider.child_requests))

        restarted = ChatService(
            store, provider_factory=lambda _: provider, worker_id="worker-2"
        )
        # The replacement Core parks the child while the previous worker is
        # still alive. Its later unwind must not close the recoverable round.
        await restarted.startup()
        old_tasks = [
            runtime.task
            for runtime in chat._active_provider_turns.values()
            if runtime.task is not None
        ]
        for task in old_tasks:
            task.cancel()
        await asyncio.gather(*old_tasks, return_exceptions=True)

        interrupted = await store.get(ChatSubagent, record.id)
        assert interrupted.status == ChatSubagentStatus.RUNNING
        assert interrupted.result_message_id is None
        child = await store.get(ChatTurn, record.child_turn_id)
        assert child.status == ChatTurnStatus.INTERRUPTED
        assert child.request_snapshot["recovery"]["required"] is True
        assert (await restarted.subagents.view(interrupted))["status"] == "recovering"
        assert (await restarted.resume_turns_stopped_by_core()) == [child.id]
        assert restarted.has_active_provider_turn(child.id)
        assert (await store.get(ChatTurn, child.id)).request_snapshot["recovery"][
            "required"
        ] is False
        assert (await restarted.subagents.view(interrupted))["status"] == "running"
        await restarted.shutdown()
        await chat.shutdown()

    (await scenario())


async def test_restart_repairs_a_late_terminal_child_write_from_the_old_core(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1", "start_subagent", task="Long task.", name="Slow", context=None
                ),
                _finish("p2"),
                _response(text="Delegated."),
            ],
            child=[_response(text="Recovered report.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Go.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        (record,) = await store.list_entities(ChatSubagent)
        await _until(lambda: bool(provider.child_requests))

        restarted = ChatService(
            store, provider_factory=lambda _: provider, worker_id="worker-2"
        )
        await restarted.startup()
        old_tasks = [
            runtime.task
            for runtime in chat._active_provider_turns.values()
            if runtime.task is not None
        ]
        for task in old_tasks:
            task.cancel()
        await asyncio.gather(*old_tasks, return_exceptions=True)

        # Reproduce the write made by a previous binary after the replacement
        # Core had already marked the child turn recoverable.
        stale = await store.get(ChatSubagent, record.id)
        stale = await store.update(
            ChatSubagent,
            stale.id,
            {
                "status": ChatSubagentStatus.INTERRUPTED,
                "finished_at": utc_now(),
                "error": "Core shut down while this subagent was running.",
            },
            expected_revision=stale.revision,
        )
        await chat.subagents._deliver(stale)
        stale = await store.get(ChatSubagent, record.id)
        false_result_id = stale.result_message_id
        assert false_result_id is not None
        assert (await restarted.subagents.view(stale))["status"] == "recovering"
        assert (await restarted.subagents.view(stale))["finished_at"] is None

        child = await store.get(ChatTurn, record.child_turn_id)
        assert (await restarted.resume_turns_stopped_by_core()) == [child.id]
        fenced = await store.get(ChatSubagent, record.id)
        assert fenced.status == ChatSubagentStatus.RUNNING
        assert fenced.finished_at is None
        assert fenced.result_message_id is None
        marker = fenced.parent_request["_core_restart_recovery"]
        assert marker["generation"] == 1
        assert marker["superseded_result_message_ids"] == [false_result_id]

        worker = restarted._active_provider_turns[child.id].task
        provider.child_gate.set()
        await _drain(restarted, child.id)
        # The follower's terminal frame precedes async receipt settlement.
        assert worker is not None
        await asyncio.wait_for(worker, 5)
        completed = await store.get(ChatSubagent, record.id)
        assert completed.status == ChatSubagentStatus.COMPLETED
        assert completed.result == "Recovered report."
        assert completed.result_message_id != false_result_id
        result_messages = [
            message
            for message in (await _messages(store, record.parent_session_id))
            if message.metadata.get("kind") == "subagent_result"
        ]
        assert [message.metadata["subagent_status"] for message in result_messages] == [
            "interrupted",
            "completed",
        ]
        assert result_messages[-1].metadata["recovered_after_core_restart"] is True
        assert result_messages[-1].content.startswith("Subagent recovered and finished")
        await restarted.shutdown()
        await chat.shutdown()

    (await scenario())


async def test_deleting_parent_removes_finished_subagent_conversations(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Quick task.",
                    name="Quick",
                    context=None,
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
                _finish("p3"),
                _response(text="Done."),
            ],
            child=[_response(text="Quick report.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(
            _request(project, content="Go.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)

        async def _check_1842():
            return (
                await store.get(ChatTurn, parent_turn_id)
            ).status == ChatTurnStatus.COMPLETE

        await _until(_check_1842)
        (record,) = await store.list_entities(ChatSubagent)

        async def _check_1848():
            return (
                await store.get(ChatSubagent, record.id)
            ).result_message_id is not None

        await _until(_check_1848)
        parent_session_id = (await store.get(ChatTurn, parent_turn_id)).session_id

        (await store.delete_chat_session(parent_session_id))

        assert (await store.list_entities(ChatSubagent)) == []
        assert (await store.list_entities(ChatSession)) == []
        assert (await store.list_entities(ChatTurn)) == []
        await chat.shutdown()

    (await scenario())


async def test_parent_with_running_subagent_cannot_be_deleted(tmp_path: Path) -> None:
    store = NebulaStore(tmp_path / "subagents.db")
    project = await store.create(Engagement(id="project", name="Subagents"))
    parent = await store.create(
        ChatSession(
            id="parent",
            engagement_id=project.id,
            title="Parent",
            provider_profile_id="provider",
            model="model-a",
        )
    )
    child = await store.create(
        ChatSession(
            id="child",
            engagement_id=project.id,
            title="Child",
            provider_profile_id="provider",
            model="model-a",
            parent_session_id=parent.id,
            metadata={"subagent_id": "sub"},
        )
    )
    (
        await store.create(
            ChatSubagent(
                id="sub",
                engagement_id=project.id,
                parent_session_id=parent.id,
                parent_turn_id="turn",
                child_session_id=child.id,
                name="Running",
                task="Work.",
            )
        )
    )
    try:
        (await store.delete_chat_session(parent.id))
    except ConflictError as exc:
        assert "subagent is running" in str(exc)
    else:
        raise AssertionError("deleting a parent with a running subagent must fail")


async def test_core_shutdown_preserves_safely_interrupted_subagents_for_restart(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1", "start_subagent", task="Long task.", name="Slow", context=None
                ),
                _finish("p2"),
                _response(text="Delegated."),
            ],
            child=[],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Go.", allow_subagents=True)
        )
        await _drain(chat, (await chat.start_provider_turn(prepared)))
        await _until(lambda: bool(provider.child_requests))

        await chat.shutdown()

        (record,) = await store.list_entities(ChatSubagent)
        assert record.status == ChatSubagentStatus.RUNNING
        assert (
            await store.get(ChatTurn, record.child_turn_id)
        ).status == ChatTurnStatus.INTERRUPTED

    (await scenario())


async def test_restart_resumes_a_parent_waiting_on_an_interrupted_subagent(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Count the route files.",
                    name="Count routes",
                    context=None,
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
                _finish("p3"),
                _response(text="The subagent was interrupted by a restart."),
            ],
            child=[],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Split the work.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        events = await _drain(chat, parent_turn_id)
        assert "callback_required" in events
        assert (
            await store.get(ChatTurn, parent_turn_id)
        ).status == ChatTurnStatus.WAITING_CALLBACK
        (record,) = await store.list_entities(ChatSubagent)
        await _until(lambda: bool(provider.child_requests))
        # Join the old workers before restoring the synthetic crash state.
        # An unjoined cancel races these writes as an operator stop.
        await chat.shutdown()
        (
            await store.update(
                ChatSubagent,
                record.id,
                {
                    "status": ChatSubagentStatus.RUNNING,
                    "finished_at": None,
                    "result_message_id": None,
                },
                expected_revision=(await store.get(ChatSubagent, record.id)).revision,
            )
        )
        child_turn = await store.get(ChatTurn, record.child_turn_id)
        (
            await store.update(
                ChatTurn,
                child_turn.id,
                {"status": ChatTurnStatus.ROUTING, "error": None},
                expected_revision=child_turn.revision,
            )
        )

        restarted = ChatService(
            store, provider_factory=lambda _: provider, worker_id="worker-2"
        )
        await restarted.startup()

        assert (
            await store.get(ChatSubagent, record.id)
        ).status == ChatSubagentStatus.RUNNING
        # The parent keeps waiting for the same recoverable child instead of
        # receiving a contradictory terminal interruption report.
        assert (
            await store.get(ChatTurn, parent_turn_id)
        ).status == ChatTurnStatus.WAITING_CALLBACK
        await restarted.shutdown()
        await chat.shutdown()

    (await scenario())


async def test_failed_parent_resume_fails_the_turn_and_posts_reports(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Count the route files.",
                    name="Count routes",
                    context=None,
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
            ],
            child=[_response(text="Found 3 route files.")],
        )
        store, project, profile, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Split the work.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        assert (
            await store.get(ChatTurn, parent_turn_id)
        ).status == ChatTurnStatus.WAITING_CALLBACK
        (record,) = await store.list_entities(ChatSubagent)
        await _until(lambda: bool(provider.child_requests))
        # The provider is disabled while the parent waits, so the automatic
        # resume cannot rebuild the turn when the child reports back.
        latest_profile = await store.get(ProviderProfile, profile.id)
        (
            await store.update(
                ProviderProfile,
                latest_profile.id,
                {"enabled": False},
                expected_revision=latest_profile.revision,
            )
        )
        provider.child_gate.set()

        async def _check_2058():
            # The failure is written before the held reports post.
            return (
                await store.get(ChatTurn, parent_turn_id)
            ).status == ChatTurnStatus.FAILED and (
                await store.get(ChatSubagent, record.id)
            ).result_message_id is not None

        await _until(_check_2058)

        parent = await store.get(ChatTurn, parent_turn_id)
        assert "provider is disabled" in (parent.error or "")
        assert parent.execution_claim_id is None
        # The conversation is free again and the report was not withheld.
        assert (await chat.pending_turn(parent.session_id)) is None
        finished = await store.get(ChatSubagent, record.id)
        assert finished.status == ChatSubagentStatus.COMPLETED
        assert finished.result_message_id is not None
        messages = await _messages(store, parent.session_id)
        assert messages[-1].metadata.get("kind") == "subagent_result"
        assert "Found 3 route files." in messages[-1].content
        await chat.shutdown()

    (await scenario())


async def test_stopping_an_interrupted_parent_posts_finished_reports(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1", "start_subagent", task="Long task.", name="Slow", context=None
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
            ],
            child=[_response(text="Child report.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Go.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        (record,) = await store.list_entities(ChatSubagent)
        await _until(lambda: bool(provider.child_requests))
        # A restart interrupted the waiting parent (recovery pending), so the
        # finishing child cannot resume it and its report stays undelivered.
        parent = await store.get(ChatTurn, parent_turn_id)
        (
            await store.update(
                ChatTurn,
                parent.id,
                {
                    "status": ChatTurnStatus.INTERRUPTED,
                    "error": "Core restarted before this response completed.",
                    "request_snapshot": {
                        **parent.request_snapshot,
                        "recovery": {
                            "required": True,
                            "unknown_tool_call_ids": [],
                            "unknown_hook_execution_ids": [],
                        },
                    },
                },
                expected_revision=parent.revision,
            )
        )
        provider.child_gate.set()

        async def _check_2123():
            return (
                await store.get(ChatSubagent, record.id)
            ).status == ChatSubagentStatus.COMPLETED

        await _until(_check_2123)
        assert (await store.get(ChatSubagent, record.id)).result_message_id is None

        await chat.stop_provider_turn(parent_turn_id)

        assert (
            await store.get(ChatTurn, parent_turn_id)
        ).status == ChatTurnStatus.CANCELLED
        delivered = await store.get(ChatSubagent, record.id)
        assert delivered.result_message_id is not None
        messages = await _messages(store, parent.session_id)
        assert messages[-1].metadata.get("kind") == "subagent_result"
        assert messages[-1].metadata["subagent_status"] == "completed"
        assert "Child report." in messages[-1].content
        await chat.shutdown()

    (await scenario())


async def test_core_shutdown_interrupts_an_inflight_parent_tool_turn(
    tmp_path: Path,
) -> None:
    class GatedParentProvider(RoutedProvider):
        """Hold the parent's second routing step so Core stops mid tool loop."""

        def __init__(self, parent, child) -> None:
            super().__init__(parent, child)
            self.parent_gate = asyncio.Event()
            self.parent_blocked = asyncio.Event()

        async def complete(self, request: ModelRequest) -> ModelResponse:
            if (
                CHILD_MARKER not in (request.instructions or "")
                and request.metadata.get("operation") != "conversation_naming"
                and self.parent_requests
            ):
                self.parent_blocked.set()
                await self.parent_gate.wait()
            return await super().complete(request)

    async def scenario() -> None:
        provider = GatedParentProvider(
            parent=[
                _call(
                    "p1", "start_subagent", task="Long task.", name="Slow", context=None
                )
            ],
            child=[],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Go.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await asyncio.wait_for(provider.parent_blocked.wait(), 5)
        (record,) = await store.list_entities(ChatSubagent)
        await _until(lambda: bool(provider.child_requests))

        await chat.shutdown()

        parent = await store.get(ChatTurn, parent_turn_id)
        assert parent.status == ChatTurnStatus.INTERRUPTED
        assert parent.error == (
            "Core stopped before this response completed. Core will resume it automatically."
        )
        assert parent.request_snapshot["recovery"]["required"] is True
        assert parent.execution_claim_id is None
        assert (await _history(store, parent))[0]["name"] == "start_subagent"
        interrupted = await store.get(ChatSubagent, record.id)
        assert interrupted.status == ChatSubagentStatus.RUNNING
        assert interrupted.error is None
        assert (
            await store.get(ChatTurn, record.child_turn_id)
        ).status == ChatTurnStatus.INTERRUPTED
        # The next boot offers the parent for resume instead of a dead end.
        restarted = ChatService(
            store, provider_factory=lambda _: provider, worker_id="worker-2"
        )
        await restarted.startup()
        assert (
            await store.get(ChatTurn, parent_turn_id)
        ).status == ChatTurnStatus.INTERRUPTED
        pending = await restarted.pending_turn(parent.session_id)
        assert pending is not None and pending.id == parent_turn_id
        resumed = await restarted.resume_turns_stopped_by_core()
        assert set(resumed) == {parent_turn_id, record.child_turn_id}
        assert restarted.has_active_provider_turn(parent_turn_id)
        assert restarted.has_active_provider_turn(record.child_turn_id)
        assert (
            await store.get(ChatSubagent, record.id)
        ).status == ChatSubagentStatus.RUNNING
        await restarted.shutdown()

    (await scenario())


async def test_subagent_start_failure_leaves_no_child_conversation_or_duplicate_report(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Review auth.",
                    name="Auth review",
                    context=None,
                ),
                _finish("p2"),
                _response(text="Delegation failed; reviewing inline."),
            ],
            child=[],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(
            _request(project, content="Review auth.", allow_subagents=True)
        )
        parent_session_id = prepared.session.id
        original = chat.prepare_async

        async def child_prepare_fails(request):
            if request.session_id != parent_session_id:
                raise RuntimeError("child provider offline")
            return await original(request)

        chat.prepare_async = child_prepare_fails
        parent_turn_id = await chat.start_provider_turn(prepared)
        producer = chat._active_provider_turns[parent_turn_id].task
        await _drain(chat, parent_turn_id)
        await producer

        parent = await store.get(ChatTurn, parent_turn_id)
        assert parent.status == ChatTurnStatus.COMPLETE
        step = (await _history(store, parent))[0]
        assert step["name"] == "start_subagent"
        assert step["status"] == "failed"
        # The model gets the failure contract's envelope, never the exception.
        # Core could not start it: no argument to correct.
        failure = json.loads(step["provider_result"])
        assert failure["schema"] == "nebula.tool-failure/v1"
        assert failure["tool"] == "start_subagent"
        assert failure["category"] == "execution_failed"
        assert "child provider offline" not in json.dumps(step)
        # No phantom child conversation, no failed record to re-report.
        assert (await store.list_entities(ChatSubagent)) == []
        assert [
            item.id
            for item in (await store.list_entities(ChatSession, include_temporary=True))
        ] == [parent_session_id]
        messages = await _messages(store, parent_session_id)
        assert [item for item in messages if item.metadata.get("kind")] == []
        assert messages[-1].content == "Delegation failed; reviewing inline."
        await chat.shutdown()

    (await scenario())


async def test_subagents_use_the_models_choice_or_provider_default_without_an_override(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Map the API routes.",
                    name="Routes",
                    context=None,
                    reasoning_effort=None,
                ),
                _call(
                    "p2",
                    "start_subagent",
                    task="List the config files.",
                    name="Config",
                    context=None,
                    reasoning_effort="high",
                ),
                _call(
                    "p3",
                    "start_subagent",
                    task="Guess.",
                    name="Bad level",
                    context=None,
                    reasoning_effort="extreme",
                ),
                _call("p4", "wait_subagents", subagent_ids=None, mode=None),
                _finish("p5"),
                _response(text="Both reported."),
            ],
            child=[_response(text="Done."), _response(text="Done.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(
            _request(
                project,
                content="Split the work.",
                allow_subagents=True,
                reasoning_effort="high",
            )
        )
        parent_turn_id = await chat.start_provider_turn(prepared)

        async def _check_2333():
            return (
                await store.get(ChatTurn, parent_turn_id)
            ).status == ChatTurnStatus.COMPLETE

        await _until(_check_2333)

        child_efforts = {
            request.messages[-1].content: request.reasoning_effort
            for request in provider.child_requests
        }
        assert child_efforts == {
            "Map the API routes.": None,
            "List the config files.": "high",
        }
        records = {
            item.name: item for item in (await store.list_entities(ChatSubagent))
        }
        assert {name: item.reasoning_effort for name, item in records.items()} == {
            "Routes": None,
            "Config": "high",
        }
        assert (await chat.subagents.view(records["Routes"]))[
            "reasoning_effort"
        ] is None
        parent = await store.get(ChatTurn, parent_turn_id)
        assert [
            entry["status"]
            for entry in (await _entries(store, parent, "start_subagent"))
        ] == [
            "complete",
            "complete",
            "failed",
        ]
        # The delegating model is told which level each child got.
        started = json.loads((await _history(store, parent))[0]["provider_result"])
        assert started["reasoning_effort"] == "model default"
        assert "reasoning_effort on start_subagent" in (
            provider.parent_requests[0].instructions or ""
        )
        await chat.shutdown()

    (await scenario())


async def test_operator_effort_overrides_the_supervisors_subagent_choice(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Map the API routes.",
                    name="Routes",
                    context=None,
                    reasoning_effort="high",
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
                _finish("p3"),
                _response(text="Done."),
            ],
            child=[_response(text="Mapped.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(
            _request(
                project,
                content="Split the work.",
                allow_subagents=True,
                subagent_reasoning_effort="medium",
            )
        )
        parent_turn_id = await chat.start_provider_turn(prepared)

        async def _check_2407():
            return (
                await store.get(ChatTurn, parent_turn_id)
            ).status == ChatTurnStatus.COMPLETE

        await _until(_check_2407)
        assert (await store.get(ChatTurn, parent_turn_id)).request_snapshot[
            "subagent_reasoning_effort"
        ] == "medium"
        assert provider.child_requests[0].reasoning_effort == "medium"
        assert (await store.list_entities(ChatSubagent))[0].reasoning_effort == "medium"
        await chat.shutdown()

    (await scenario())


async def test_goal_picking_up_late_reports_keeps_the_conversation_reasoning_level(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Review the auth module.",
                    name="Auth",
                    context=None,
                ),
                _finish("p2"),
                _response(text="Started a review."),
                _finish("p3"),
                _response(text="Folded the review into the goal."),
            ],
            child=[_response(text="Cookies lack SameSite.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        # Goal turns with tools publish a dashboard.
        chat.artifact_store = ArtifactStore(tmp_path / "artifacts")
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Review auth.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        (record,) = await store.list_entities(ChatSubagent)
        assert record.status == ChatSubagentStatus.RUNNING

        # The reply belonged to a goal that is still running, and the operator
        # raised the conversation's level after it.
        goals = ChatGoalService(store)
        draft = await goals.create(
            prepared.session.id,
            GoalCreate(
                objective="Review auth",
                completion_criteria=["Findings are reported"],
                step_budget=1,
            ),
        )
        goal = await goals.write(
            prepared.session.id,
            GoalWrite(expected_revision=draft.revision, action="start"),
        )
        parent = await store.get(ChatTurn, parent_turn_id)
        (
            await store.update(
                ChatTurn,
                parent.id,
                {"goal_id": goal.id},
                expected_revision=parent.revision,
            )
        )
        session = await store.get(ChatSession, prepared.session.id)
        (
            await store.update(
                ChatSession,
                session.id,
                {"metadata": {**session.metadata, "reasoning_effort": "high"}},
                expected_revision=session.revision,
            )
        )

        provider.child_gate.set()
        await _until(
            lambda: any(
                "Subagent reports are ready" in str(request.messages[-1].content)
                for request in provider.parent_requests
            )
        )
        continued = next(
            request
            for request in provider.parent_requests
            if "Subagent reports are ready" in str(request.messages[-1].content)
        )
        assert continued.reasoning_effort == "high"

        async def _check_2501():
            return (
                await store.get(ChatSubagent, record.id)
            ).status == ChatSubagentStatus.COMPLETED

        await _until(_check_2501)

        async def _check_2506():
            return len(await store.list_entities(ChatGoalUsageCharge)) == 1

        await _until(_check_2506)

        # The goal turn that picks up the reports charges its own steps.
        async def _goal_turns_settled():
            return all(
                turn.status == ChatTurnStatus.COMPLETE
                for turn in await store.list_entities(ChatTurn)
            )

        await _until(_goal_turns_settled)
        charged_usage = (await store.get(type(goal), goal.id)).usage
        # Startup may revisit terminal children after either the settlement,
        # charge, or delivery write. The deterministic charge prevents a
        # second debit while the delivery repair remains safe to repeat.
        await chat.subagents.reconcile_after_restart()
        await chat.subagents.reconcile_after_restart()
        assert len((await store.list_entities(ChatGoalUsageCharge))) == 1
        assert (await store.get(type(goal), goal.id)).usage == charged_usage
        await chat.shutdown()

    (await scenario())


async def test_running_goal_waits_for_its_subagents_instead_of_polling_them(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _response(text="Ready."),
                _response(
                    calls=[
                        ToolCall(
                            id="p1",
                            name="start_subagent",
                            arguments={
                                "task": "Review the auth module.",
                                "name": "Auth",
                                "context": None,
                                "goal": {
                                    "objective": "Review it",
                                    "completion_criteria": ["Findings listed"],
                                },
                            },
                        ),
                        ToolCall(
                            id="p2",
                            name="start_subagent",
                            arguments={
                                "task": "Review the session module.",
                                "name": "Sessions",
                                "context": None,
                                "goal": {
                                    "objective": "Review it",
                                    "completion_criteria": ["Findings listed"],
                                },
                            },
                        ),
                    ]
                ),
                _finish("p3"),
                _response(text="Started two reviews."),
                _finish("p4"),
                _response(text="Folded both reviews into the goal."),
            ],
            child=[
                _met("c1"),
                _met("c2"),
                _response(text="Cookies lack SameSite."),
                _response(text="Sessions never expire."),
            ],
        )
        store, project, profile, chat = await _setup(tmp_path, provider)
        # Room for the whole exchange, so no compaction adds a request.
        await store.update(
            ProviderProfile,
            profile.id,
            {"metadata": {"options": {"context_window": 65536}}},
        )
        chat.artifact_store = ArtifactStore(tmp_path / "artifacts")
        first = await chat.prepare_async(_request(project, content="Hello."))
        await _drain(chat, await chat.start_provider_turn(first))
        session_id = first.session.id

        goals = ChatGoalService(store)
        draft = await goals.create(
            session_id,
            GoalCreate(
                objective="Review auth and sessions",
                completion_criteria=["Findings are reported"],
                # The delegating turn and the one that reads the reports.
                step_budget=2,
            ),
        )
        goal = await goals.write(
            session_id, GoalWrite(expected_revision=draft.revision, action="start")
        )
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(
                project,
                content="Delegate the reviews.",
                session_id=session_id,
                goal_id=goal.id,
                allow_subagents=True,
            )
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)

        async def _both_running():
            records = await store.list_entities(ChatSubagent)
            return len(records) == 2 and all(
                item.status == ChatSubagentStatus.RUNNING for item in records
            )

        await _until(_both_running)
        assert (await store.get(ChatTurn, parent_turn_id)).status == (
            ChatTurnStatus.COMPLETE
        )
        # The goal turn ended with its subagents still working: no turn starts
        # just to poll them, and the goal stays running for their reports.
        await asyncio.sleep(0.2)
        assert await chat.pending_turn(session_id) is None
        assert len(provider.parent_requests) == 4
        assert (await goals.get(session_id)).status.value == "running"

        # Both subagents finish at once; their reports continue the goal once.
        provider.child_gate.set()

        async def _reports_read():
            return any(
                "Subagent reports are ready" in str(request.messages[-1].content)
                for request in provider.parent_requests
            )

        await _until(_reports_read)

        async def _settled():
            return await chat.pending_turn(session_id) is None and all(
                turn.status == ChatTurnStatus.COMPLETE
                for turn in await store.list_entities(ChatTurn)
                if turn.session_id == session_id
            )

        await _until(_settled)
        await asyncio.sleep(0.2)
        await _until(_settled)
        # Each turn opens with one routing request; its synthesis repeats the
        # same last message with tool calling off.
        openers = [
            str(request.messages[-1].content)
            for request in provider.parent_requests
            if request.tool_choice != ToolChoice.NONE
        ]
        assert sum("Subagent reports are ready" in item for item in openers) == 1
        assert not any(
            "Review the active conversation goal" in item for item in openers
        )
        goal_turns = [
            turn
            for turn in await store.list_entities(ChatTurn)
            if turn.goal_id == goal.id
        ]
        assert len(goal_turns) == 2
        # With nothing left working, the next continuation met the step budget.
        assert (await goals.get(session_id)).status.value == "paused"
        await chat.shutdown()

    (await scenario())


async def test_restart_replays_only_subagents_with_unfinished_delivery(
    tmp_path, monkeypatch
):
    async def scenario() -> None:
        store, project, _, chat = await _setup(tmp_path, RoutedProvider([], []))
        settled = []
        for index in range(64):
            settled.append(
                (
                    await store.create(
                        ChatSubagent(
                            engagement_id=project.id,
                            parent_session_id=f"parent-{index}",
                            parent_turn_id="parent-turn",
                            child_session_id=f"child-{index}",
                            name=f"Child {index}",
                            task="Previously completed work.",
                            status=ChatSubagentStatus.COMPLETED,
                            finished_at=utc_now(),
                            result_message_id=f"posted-{index}",
                        )
                    )
                )
            )

        async def unfinished(index: int, **changes):
            return await store.create(
                ChatSubagent(
                    engagement_id=project.id,
                    parent_session_id=changes.pop(
                        "parent_session_id", f"parent-{index}"
                    ),
                    parent_turn_id="parent-turn",
                    child_session_id=f"child-{index}",
                    name=f"Child {index}",
                    task="Work requiring restart repair.",
                    status=changes.pop("status", ChatSubagentStatus.COMPLETED),
                    finished_at=utc_now(),
                    result_message_id=changes.pop(
                        "result_message_id", f"posted-{index}"
                    ),
                    **changes,
                )
            )

        async def turn(turn_id: str, session_id: str, status, recovery=None):
            return await store.create(
                ChatTurn(
                    id=turn_id,
                    engagement_id=project.id,
                    session_id=session_id,
                    provider_profile_id="provider",
                    model="model-a",
                    status=status,
                    error="Core restarted during this response.",
                    request_snapshot={"recovery": recovery} if recovery else {},
                )
            )

        unposted = await unfinished(64, result_message_id=None)
        uncharged = await unfinished(65, pending_goal_charge_turn_id="child-turn")
        nested = await unfinished(66, parent_session_id=settled[0].child_session_id)
        # An interrupted child whose report is posted to an idle parent and
        # whose turn owns no restart recovery has nothing left to repair.
        (await turn("idle-child-turn", "child-67", ChatTurnStatus.INTERRUPTED))
        await unfinished(
            67,
            status=ChatSubagentStatus.INTERRUPTED,
            child_turn_id="idle-child-turn",
        )
        (
            await turn(
                "recovering-child-turn",
                "child-101",
                ChatTurnStatus.INTERRUPTED,
                {"required": True, "cause": "core_restarted"},
            )
        )
        restorable = await unfinished(
            101,
            status=ChatSubagentStatus.INTERRUPTED,
            child_turn_id="recovering-child-turn",
        )
        # A parent with an unfinished turn is delivered to once.
        (await turn("busy-parent-turn", "parent-102", ChatTurnStatus.WAITING_CALLBACK))
        busy_parent = await unfinished(102, status=ChatSubagentStatus.INTERRUPTED)
        (
            await unfinished(
                103,
                status=ChatSubagentStatus.INTERRUPTED,
                parent_session_id="parent-102",
            )
        )
        pending_message = await unfinished(68)
        (
            await store.create(
                ChatSubagentMessage(
                    engagement_id=project.id,
                    subagent_id=pending_message.id,
                    parent_session_id=pending_message.parent_session_id,
                    direction=ChatSubagentMessageDirection.TO_PARENT,
                    content="A question not yet delivered.",
                )
            )
        )
        for index in range(32):
            (
                await unfinished(
                    69 + index,
                    parent_session_id=pending_message.parent_session_id,
                )
            )

        repaired = []

        async def record_repair(record, *, deliver=True):
            repaired.append(record.id)

        monkeypatch.setattr(
            chat.subagents, "_repair_settled_after_restart", record_repair
        )
        await chat.subagents.reconcile_after_restart()
        assert sorted(repaired) == sorted(
            [
                unposted.id,
                uncharged.id,
                nested.id,
                restorable.id,
                busy_parent.id,
                pending_message.id,
            ]
        )
        # A second pass in the same process skips what the first repaired;
        # the parent with a pending message is delivered to again.
        repaired.clear()
        await chat.subagents.reconcile_after_restart()
        assert [(await store.get(ChatSubagent, i)).name for i in repaired] == [
            "Child 68"
        ]

    (await scenario())


async def _sent(store: NebulaStore, direction: str) -> list[ChatSubagentMessage]:
    return [
        item
        for item in (await store.list_entities(ChatSubagentMessage, limit=100))
        if item.direction == direction
    ]


async def _history(store: NebulaStore, turn: ChatTurn) -> list[dict]:
    """The turn's provider-visible steps, folded from its ledger."""

    return await turn_history(store.database, turn)


async def _entries(store: NebulaStore, turn: ChatTurn, name: str) -> list[dict]:
    return [item for item in (await _history(store, turn)) if item["name"] == name]


def _result(entry: dict) -> dict:
    return json.loads(entry["provider_result"])


async def test_parent_and_subagent_message_each_other_while_both_work(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store: NebulaStore

        async def instruct_child(request: ModelRequest) -> ModelResponse:
            await _until(lambda: _sent(store, "to_parent"))
            (record,) = await store.list_entities(ChatSubagent)
            return _call(
                "p2",
                "message_subagent",
                subagent_id=record.id,
                message="Also check port 8443.",
            )

        async def wait_for_report(request: ModelRequest) -> ModelResponse:
            async def _check_2650():
                return (await store.list_entities(ChatSubagent))[
                    0
                ].status == ChatSubagentStatus.COMPLETED

            await _until(_check_2650)
            return _finish("p3")

        async def note_progress(request: ModelRequest) -> ModelResponse:
            await _until(lambda: _sent(store, "to_child"))
            return _call(
                "c2", "message_parent", message="Still scanning.", wait_for_reply=None
            )

        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Scan the host.",
                    name="Scan",
                    context=None,
                ),
                instruct_child,
                wait_for_report,
                _response(text="The admin panel is exposed on 8443."),
            ],
            child=[
                _call(
                    "c1",
                    "message_parent",
                    message="Found an open admin panel.",
                    wait_for_reply=None,
                ),
                note_progress,
                _response(text="Port 8443 serves the admin panel."),
            ],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(
            _request(project, content="Scan it.", allow_subagents=True)
        )
        # Every subagent can message its parent, even with no other tools.
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        (record,) = await store.list_entities(ChatSubagent)

        async def _check_2696():
            return (
                await store.get(ChatSubagent, record.id)
            ).result_message_id is not None

        await _until(_check_2696)

        # The parent heard from the child before a later step, without asking.
        parent = await store.get(ChatTurn, parent_turn_id)
        delivered = [
            item
            for item in (await _entries(store, parent, "list_subagents"))
            if item.get("delivered_by_core")
        ]
        assert delivered
        assert "Found an open admin panel." in delivered[0]["provider_result"]
        # Core's step spends no tool budget.
        assert parent.artifact_queries == len((await _history(store, parent))) - len(
            delivered
        )

        # The child read the parent's message before its next step.
        child = await store.get(ChatTurn, record.child_turn_id)
        inbox = [
            item
            for item in (await _entries(store, child, "read_parent_messages"))
            if item.get("delivered_by_core")
        ]
        assert "Also check port 8443." in inbox[0]["provider_result"]
        assert {tool.name for tool in provider.child_requests[0].tools} >= {
            "message_parent",
            "read_parent_messages",
        }

        async def _check_2726():
            return all(
                item.status == ChatSubagentMessageStatus.DELIVERED
                for item in await store.list_entities(ChatSubagentMessage)
            )

        await _until(_check_2726)
        assert (await store.get(ChatSubagent, record.id)).reported_at is not None
        await chat.shutdown()

    (await scenario())


async def test_subagent_question_pauses_it_until_the_waiting_parent_answers(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        store: NebulaStore
        seen: dict = {}

        async def answer(request: ModelRequest) -> ModelResponse:
            waited = request.tool_results[-1]
            seen["waited"] = waited
            (record,) = await store.list_entities(ChatSubagent)
            return _call(
                "p3", "message_subagent", subagent_id=record.id, message="Use staging."
            )

        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Check the deploy.",
                    name="Deploy",
                    context=None,
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
                answer,
                _call("p4", "wait_subagents", subagent_ids=None, mode=None),
                _finish("p5"),
                _response(text="Staging is healthy."),
            ],
            child=[
                _call(
                    "c1",
                    "message_parent",
                    message="Staging or production?",
                    wait_for_reply=True,
                ),
                _response(text="Checked staging: healthy."),
            ],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(
            _request(project, content="Check the deploy.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)

        async def _check_2783():
            return (
                await store.get(ChatTurn, parent_turn_id)
            ).status == ChatTurnStatus.COMPLETE

        await _until(_check_2783)
        (record,) = await store.list_entities(ChatSubagent)

        # The wait ended on the question, which says the child is paused.
        waited = seen["waited"]
        assert waited.name == "wait_subagents"
        assert record.id in str(waited.output)
        assert "awaiting_your_reply" in str(waited.output)
        assert "Staging or production?" in str(waited.output)

        parent = await store.get(ChatTurn, parent_turn_id)
        answered = _result((await _entries(store, parent, "message_subagent"))[0])
        assert answered["delivery"] == "answered"
        final_wait = (await _entries(store, parent, "wait_subagents"))[-1]
        assert "Checked staging: healthy." in final_wait["provider_result"]

        # The child resumed with the answer as its tool result.
        child = await store.get(ChatTurn, record.child_turn_id)
        (asked,) = await _entries(store, child, "message_parent")
        assert asked["status"] == "complete"
        assert "Use staging." in asked["provider_result"]
        (question,) = await _sent(store, "to_parent")
        assert question.expects_reply and not question.awaiting_reply
        assert question.status == ChatSubagentMessageStatus.DELIVERED
        await chat.shutdown()

    (await scenario())


async def test_idle_parent_releases_a_question_and_it_is_posted(tmp_path: Path) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Rotate the keys.",
                    name="Keys",
                    context=None,
                ),
                _finish("p2"),
                _response(text="Started a key rotation."),
            ],
            child=[
                _call(
                    "c1",
                    "message_parent",
                    message="Which account should I use?",
                    wait_for_reply=True,
                ),
                _response(text="Rotated with the default account."),
            ],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Rotate keys.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, parent_turn_id)
        assert (
            await store.get(ChatTurn, parent_turn_id)
        ).status == ChatTurnStatus.COMPLETE

        provider.child_gate.set()
        (record,) = await store.list_entities(ChatSubagent)

        async def _check_2853():
            return (
                await store.get(ChatSubagent, record.id)
            ).result_message_id is not None

        await _until(_check_2853)
        # Nobody was working to answer, so the child went on and said so.
        child = await store.get(ChatTurn, record.child_turn_id)
        (asked,) = await _entries(store, child, "message_parent")
        assert "not working right now" in asked["provider_result"]
        (question,) = await _sent(store, "to_parent")
        assert not question.awaiting_reply
        # The question is in the parent conversation for its next turn.
        messages = await _messages(store, prepared.session.id)
        posted = [
            item for item in messages if item.metadata.get("kind") == "subagent_message"
        ]
        assert posted[0].content.startswith("Question from subagent Keys:")
        assert "Which account should I use?" in posted[0].content
        assert "continued without your answer" in posted[0].content
        assert question.status == ChatSubagentMessageStatus.DELIVERED
        assert messages[-1].metadata["kind"] == "subagent_result"
        await chat.shutdown()

    (await scenario())


async def test_message_to_a_finished_subagent_starts_another_round(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Check the certificates.",
                    name="Certs",
                    context=None,
                    capabilities={"tool_names": ["notes.write"], "mcp_server_ids": []},
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
                _finish("p3"),
                _response(text="Certificates are valid."),
            ],
            child=[
                _response(text="All certificates are valid."),
                _response(text="Backups are encrypted."),
            ],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(
            _request(project, content="Check certs.", allow_subagents=True)
        )
        first_turn_id = await chat.start_provider_turn(prepared)
        await _drain(chat, first_turn_id)
        (record,) = await store.list_entities(ChatSubagent)

        async def _check_2907():
            return (
                await store.get(ChatSubagent, record.id)
            ).result_message_id is not None

        await _until(_check_2907)
        first_post = (await store.get(ChatSubagent, record.id)).result_message_id
        # Older child records inherited a planning flag. A later message must
        # execute the delegated task without starting a second planner.
        record = await store.get(ChatSubagent, record.id)
        (
            await store.update(
                ChatSubagent,
                record.id,
                {"parent_request": {**record.parent_request, "planning_enabled": True}},
                expected_revision=record.revision,
            )
        )

        provider.parent.extend(
            [
                _call(
                    "p5",
                    "message_subagent",
                    subagent_id=record.id,
                    message="Now check the backups.",
                ),
                _call("p6", "wait_subagents", subagent_ids=[record.id], mode=None),
                _finish("p7"),
                _response(text="Backups are encrypted too."),
            ]
        )
        follow_up = await chat.prepare_async(
            _request(
                project,
                content="And the backups?",
                session_id=prepared.session.id,
                allow_subagents=True,
            )
        )
        second_turn_id = await chat.start_provider_turn(follow_up)

        async def _check_2945():
            return (
                await store.get(ChatTurn, second_turn_id)
            ).status == ChatTurnStatus.COMPLETE

        await _until(_check_2945)
        second = await store.get(ChatTurn, second_turn_id)
        sent = _result((await _entries(store, second, "message_subagent"))[0])
        assert sent["delivery"] == "new_round"
        assert sent["round"] == 2
        report = _result((await _entries(store, second, "wait_subagents"))[0])[
            "subagents"
        ][0]
        assert report["report"] == "Backups are encrypted."
        assert report["round"] == 2
        assert len(provider.child_requests) >= 2
        assert all(
            "notes.write" in {tool.name for tool in request.tools or []}
            and "start_subagent" not in {tool.name for tool in request.tools or []}
            for request in provider.child_requests
        )

        record = await store.get(ChatSubagent, record.id)
        assert record.rounds == 2
        assert (await store.get(ChatTurn, record.child_turn_id)).request_snapshot[
            "planning_enabled"
        ] is False
        # The new round follows the parent's current turn.
        assert record.parent_turn_id == second_turn_id
        child_messages = await _messages(store, record.child_session_id)
        assert "Now check the backups." in child_messages[-2].content

        async def _check_2975():
            return (await store.get(ChatSubagent, record.id)).result_message_id not in {
                None,
                first_post,
            }

        await _until(_check_2975)
        await chat.shutdown()

    (await scenario())


async def test_failed_subagent_reports_its_error_and_failed_steps(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        async def upstream_down(request: ModelRequest) -> ModelResponse:
            raise RuntimeError("upstream returned 503")

        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Fetch the logs.",
                    name="Logs",
                    context=None,
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
                _finish("p3"),
                _response(text="The subagent failed."),
            ],
            child=[
                _call("c1", "message_parent", message="   ", wait_for_reply=None),
                upstream_down,
            ],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        prepared = await chat.prepare_async(
            _request(project, content="Get the logs.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)

        async def _check_3016():
            return (
                await store.get(ChatTurn, parent_turn_id)
            ).status == ChatTurnStatus.COMPLETE

        await _until(_check_3016)
        parent = await store.get(ChatTurn, parent_turn_id)
        (report,) = _result((await _entries(store, parent, "wait_subagents"))[0])[
            "subagents"
        ]
        assert report["status"] == "failed"
        assert "upstream returned 503" in report["error"]
        (failure,) = report["tool_failures"]
        assert failure["tool"] == "message_parent"
        assert failure["status"] == "failed"
        # The failure contract's summary, not the handler's exception text.
        assert failure["error"] == "Invalid input."
        assert report["last_step"]["tool"] == "message_parent"

        (record,) = await store.list_entities(ChatSubagent)

        async def _check_3035():
            return (
                await store.get(ChatSubagent, record.id)
            ).result_message_id is not None

        await _until(_check_3035)
        posted = (await _messages(store, prepared.session.id))[-1]
        assert posted.content.startswith("Subagent failed: Logs")
        assert "upstream returned 503" in posted.content
        assert "Failed step 0: message_parent" in posted.content
        await chat.shutdown()

    (await scenario())


async def test_core_bookkeeping_failure_fails_the_subagent_with_its_cause(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Map the routes.",
                    name="Routes",
                    context=None,
                ),
                _call("p2", "wait_subagents", subagent_ids=None, mode=None),
                _finish("p3"),
                _response(text="Recording the routes failed."),
            ],
            child=[_response(text="Found 3 routes.")],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        settle = chat.subagents._child_settled

        async def broken(record: ChatSubagent, turn: ChatTurn) -> None:
            if turn.status == ChatTurnStatus.COMPLETE:
                raise RuntimeError("store unavailable")
            await settle(record, turn)

        chat.subagents._child_settled = broken  # type: ignore[method-assign]
        prepared = await chat.prepare_async(
            _request(project, content="Map routes.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)

        async def _check_3079():
            return (
                await store.get(ChatTurn, parent_turn_id)
            ).status == ChatTurnStatus.COMPLETE

        await _until(_check_3079)
        (record,) = await store.list_entities(ChatSubagent)
        assert record.status == ChatSubagentStatus.FAILED
        assert record.error == (
            "Nebula could not record this subagent's result (RuntimeError): "
            "store unavailable"
        )
        parent = await store.get(ChatTurn, parent_turn_id)
        assert (
            "store unavailable"
            in (await _entries(store, parent, "wait_subagents"))[0]["provider_result"]
        )
        await chat.shutdown()

    (await scenario())


async def test_stopped_subagent_reports_messages_it_never_read(tmp_path: Path) -> None:
    async def scenario() -> None:
        store: NebulaStore
        provider: RoutedProvider

        async def instruct(request: ModelRequest) -> ModelResponse:
            await _until(lambda: bool(provider.child_requests))
            (record,) = await store.list_entities(ChatSubagent)
            return _call(
                "p2",
                "message_subagent",
                subagent_id=record.id,
                message="Check the logs too.",
            )

        async def stop(request: ModelRequest) -> ModelResponse:
            (record,) = await store.list_entities(ChatSubagent)
            return _call("p3", "stop_subagent", subagent_id=record.id)

        async def wait(request: ModelRequest) -> ModelResponse:
            (record,) = await store.list_entities(ChatSubagent)
            return _call("p4", "wait_subagents", subagent_ids=[record.id], mode=None)

        provider = RoutedProvider(
            parent=[
                _call(
                    "p1",
                    "start_subagent",
                    task="Audit the host.",
                    name="Audit",
                    context=None,
                ),
                instruct,
                stop,
                wait,
                _finish("p5"),
                _response(text="Stopped the audit."),
            ],
            child=[],
        )
        store, project, _, chat = await _setup(tmp_path, provider)
        provider.child_gate = asyncio.Event()
        prepared = await chat.prepare_async(
            _request(project, content="Audit it.", allow_subagents=True)
        )
        parent_turn_id = await chat.start_provider_turn(prepared)

        async def _check_3146():
            return (
                await store.get(ChatTurn, parent_turn_id)
            ).status == ChatTurnStatus.COMPLETE

        await _until(_check_3146)
        parent = await store.get(ChatTurn, parent_turn_id)
        queued = _result((await _entries(store, parent, "message_subagent"))[0])
        assert queued["delivery"] == "queued"
        # The report reaches the parent once, in whichever subagent result
        # comes first after the stop (here the update Core adds before the
        # next step); the wait that follows does not send it again.
        (report,) = [
            view
            for entry in (await _history(store, parent))
            if entry["name"] in {"list_subagents", "wait_subagents"}
            and entry.get("provider_result")
            for view in _result(entry).get("subagents", [])
            if "report" in view
        ]
        assert report["status"] == "stopped"
        (unread,) = report["undelivered_messages"]
        assert unread["content"] == "Check the logs too."
        assert unread["note"] == "The subagent stopped before reading it."
        (waited,) = _result((await _entries(store, parent, "wait_subagents"))[0])[
            "subagents"
        ]
        assert waited["status"] == "stopped"
        assert waited["report_received_earlier"] is True
        assert "report" not in waited
        (message,) = await _sent(store, "to_child")
        assert message.status == ChatSubagentMessageStatus.UNDELIVERED
        await chat.shutdown()

    (await scenario())


pytestmark = pytest.mark.anyio


async def test_message_to_a_just_finished_subagent_keeps_its_unread_report(
    tmp_path: Path,
) -> None:
    """The child finishes while the parent's model writes its message."""

    async def message_after_child_finished(_request) -> ModelResponse:
        async def finished() -> bool:
            records = await store.list_entities(ChatSubagent)
            return bool(records) and records[0].status == ChatSubagentStatus.COMPLETED

        await _until(finished)
        (record,) = await store.list_entities(ChatSubagent)
        assert record.reported_at is None
        return _call(
            "p2",
            "message_subagent",
            subagent_id=record.id,
            message="Also check the backups.",
        )

    provider = RoutedProvider(
        parent=[
            _call(
                "p1",
                "start_subagent",
                task="Check the certificates.",
                name="Certs",
                context=None,
            ),
            message_after_child_finished,
            _call("p3", "wait_subagents", subagent_ids=None, mode=None),
            _finish("p4"),
            _response(text="Done."),
        ],
        child=[
            _response(text="ROUND-ONE: the certificate expired."),
            _response(text="ROUND-TWO: backups are fine."),
        ],
    )
    store, project, _, chat = await _setup(tmp_path, provider)
    prepared = await chat.prepare_async(
        _request(project, content="Check certs.", allow_subagents=True)
    )
    turn_id = await chat.start_provider_turn(prepared)

    async def answered() -> bool:
        return (await store.get(ChatTurn, turn_id)).status == ChatTurnStatus.COMPLETE

    await _until(answered)

    turn = await store.get(ChatTurn, turn_id)
    results = [
        json.dumps(_result(entry))
        for name in ("message_subagent", "wait_subagents", "list_subagents")
        for entry in await _entries(store, turn, name)
    ]
    for report in ("ROUND-ONE", "ROUND-TWO"):
        assert sum(result.count(report) for result in results) == 1, report
    (carried,) = [
        item
        for item in await store.list_entities(ChatSubagentMessage)
        if item.direction == ChatSubagentMessageDirection.TO_PARENT
    ]
    assert carried.content.startswith("Report for round 1 ")
    assert carried.status == ChatSubagentMessageStatus.DELIVERED
    await chat.shutdown()
