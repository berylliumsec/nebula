from __future__ import annotations
from tests.v3.butler_goal_route import butler_goal_codex, measured
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from types import SimpleNamespace

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.chat import (
    ChatCompletionRequest,
    ChatHistoryConflict,
    ChatRequestMessage,
)
from nebula.v3.butler_capabilities import BUTLER_TOOL_NAMES, ButlerCapabilities
from nebula.v3.control_assistant_work import (
    START_MISSION_SCHEMA,
    WORK_TOOLS,
    dispatch_work_tool,
)
from nebula.v3.domain import (
    AgentRun,
    Approval,
    ApprovalStatus,
    BrowserIdentity,
    BrowserSession,
    ChatBackend,
    ChatGoal,
    ChatMessage,
    ChatQueue,
    ChatRole,
    ChatSession,
    ChatSubagent,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    HarnessCapabilities,
    HarnessKind,
    HarnessModelOptions,
    HarnessProfile,
    HarnessRuntimeOption,
    HarnessSession,
    HarnessInteraction,
    HarnessInteractionKind,
    HarnessTurn,
    HarnessTurnOrigin,
    HarnessTurnStatus,
    ProviderProfile,
    RiskClass,
    ScopePolicy,
    WorkItem,
    WorkUpdate,
    Task,
)
from nebula.v3.runtime_platform import RuntimePlatform, _ControlAssistantScopeBroker
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.providers import (
    ModelCapabilities,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ProviderConfig,
    ProviderHealth,
    ProviderKind,
)
from nebula.v3.tools import GuidedToolError
from nebula.v3.storage import NebulaStore, NotFoundError
from nebula.v3.tool_results import MAX_EXCERPT_BYTES, model_result_bytes
from nebula.v3.tools import ToolInvocation
from nebula.v3.work import WorkCreate, WorkService
from tests.v3.test_harnesses import FakeAdapter


def _async(fn):
    """Wrap a synchronous stub for a method the product awaits."""

    async def wrapper(*args, **kwargs):
        return fn(*args, **kwargs)

    return wrapper


def _app(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    runtime = RuntimePlatform(
        store=store, artifact_store=artifacts, data_root=tmp_path / "runtime"
    )
    app = create_app(
        store, auth_token="test-token", artifact_store=artifacts, tool_platform=runtime
    )
    return store, app, runtime


async def test_work_tools_are_bound_to_control_assistant_and_not_ordinary_chat(
    tmp_path, monkeypatch,
):
    store, app, runtime = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    create = ButlerCapabilities.create
    built = []

    async def create_for_turn(*args, **kwargs):
        built.append(args[2])
        return await create(*args, **kwargs)

    monkeypatch.setattr(ButlerCapabilities, "create", create_for_turn)
    common = dict(
        engagement_id=project.id,
        turn_id="turn",
        provider=None,
        model="model-a",
        allow_empty=True,
    )
    ordinary = await runtime.chat_components(**common)
    control = await runtime.chat_components(**common, settings_assistant=True)
    expected = BUTLER_TOOL_NAMES
    assert not expected.intersection(ordinary.specs)
    assert expected.issubset(control.specs)
    assert "nebula.work.manage" not in control.specs
    assert built == []

    async def call(action, arguments):
        name = f"nebula.capabilities.{action}"
        broker = control.broker.broker
        return (
            await broker.registry.get(name).execute(
                ToolInvocation(
                    engagement_id=project.id,
                    run_id="turn",
                    workspace=control.workspace,
                    tool_name=name,
                    arguments=arguments,
                ),
                broker.runner,
            )
        ).output

    search, described = await asyncio.gather(
        call("search", {}),
        call("describe", {"operation": "nebula.help.project_context"}),
    )
    assert search["categories"]
    assert described["invoke_with"] == "nebula.capabilities.read"
    read = await call("read", {"operation": described["operation"], "arguments": {}})
    assert read["project_id"] == project.id
    assert read["project_name"] == "Selected"
    assert built == [project.id]
    assert (await app.state.control_assistant_work.catalog(project.id))[
        "scope"
    ].startswith("selected project")


async def test_managed_goal_tools_are_discoverable_without_advertising_every_schema(
    tmp_path,
):
    store, app, runtime = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    work = app.state.control_assistant_work
    names = {name for name, *_ in WORK_TOOLS}
    assert "nebula.work.manage" in names
    assert "nebula.work.goals" not in names
    descriptor = await dispatch_work_tool(
        work, project.id, "nebula.work.catalog", {"operation": "nebula.work.goals"}
    )
    assert descriptor["name"] == "nebula.work.goals"
    assert descriptor["read_only"] is True
    update = await dispatch_work_tool(
        work,
        project.id,
        "nebula.work.catalog",
        {"operation": "nebula.work.update_goal"},
    )
    assert "resume_instruction" in update["parameters"]["properties"]
    assert "resume instruction" in update["description"]
    assert (
        await dispatch_work_tool(
            work,
            project.id,
            "nebula.work.manage",
            {"operation": "nebula.work.goals", "arguments": {}},
        )
    ) == (await work.goals_overview(project.id, 0))
    with pytest.raises(ValueError, match="managed operation"):
        (
            await dispatch_work_tool(
                work,
                project.id,
                "nebula.work.manage",
                {"operation": "nebula.work.start_mission", "arguments": {}},
            )
        )


async def test_harness_control_session_advertises_work_tools_but_ordinary_chat_does_not(
    tmp_path,
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    profile = await store.create(
        HarnessProfile(
            name="Local fixture",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="model-a",
            capabilities=HarnessCapabilities(models=["model-a"]),
            privacy={"local_only": True, "permits_sensitive_data": True},
        )
    )
    harness = app.state.harness_runtime_service
    _, _, ordinary_turn = await harness.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="ordinary chat",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    _, _, control_turn = await harness.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="check project work",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        control_assistant=True,
    )
    expected = BUTLER_TOOL_NAMES
    ordinary = await harness._gateway_catalog(
        (await store.get(HarnessSession, ordinary_turn.harness_session_id)),
        turn=ordinary_turn,
    )
    control = await harness._gateway_catalog(
        (await store.get(HarnessSession, control_turn.harness_session_id)),
        turn=control_turn,
    )
    assert not expected.intersection(item["name"] for item in ordinary["tools"])
    assert expected.issubset(item["name"] for item in control["tools"])
    assert not any(item["name"].startswith("nebula.work.") for item in control["tools"])


async def test_work_roster_and_details_reject_another_project_or_control_chat(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    own = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Investigate",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    private = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Nebula assistant",
            provider_profile_id=profile.id,
            model="model-a",
            metadata={"control_assistant": True},
        )
    )
    foreign = await store.create(
        ChatSession(
            engagement_id=other.id,
            title="Other chat",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    run = await store.create(
        AgentRun(engagement_id=selected.id, objective="Check status")
    )
    foreign_run = await store.create(
        AgentRun(engagement_id=other.id, objective="Other work")
    )
    work = app.state.control_assistant_work
    overview = await work.overview(selected.id)
    assert [item["id"] for item in overview["chats"]] == [own.id]
    assert [item["id"] for item in overview["missions"]] == [run.id]
    assert overview["chats"][0]["url"].endswith(f"session={own.id}")
    assert overview["missions"][0]["url"].endswith(f"mission={run.id}")
    assert (await work.chat_detail(selected.id, own.id))["pending_turn"] is None
    assert (await work.mission_detail(selected.id, run.id))["status"] == "queued"
    for target in (private.id, foreign.id):
        with pytest.raises(ValueError, match="this project's work roster"):
            (await work.chat_detail(selected.id, target))
    with pytest.raises(ValueError, match="this project's work roster"):
        (await work.mission_detail(selected.id, foreign_run.id))


async def test_work_roster_separates_main_chats_subagents_and_goal_children(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    parent = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Main researcher",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    child = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Subagent · files",
            provider_profile_id=provider.id,
            model="model-a",
            parent_session_id=parent.id,
            metadata={"subagent_id": "child-1"},
        )
    )
    record = await store.create(
        ChatSubagent(
            id="child-1",
            engagement_id=project.id,
            parent_session_id=parent.id,
            parent_turn_id="parent-turn",
            child_session_id=child.id,
            name="Files",
            task="Inspect files",
        )
    )
    goal_child = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Goal child",
            provider_profile_id=provider.id,
            model="model-a",
            parent_session_id=parent.id,
            metadata={"delegated_from_goal_id": "parent-goal"},
        )
    )
    (
        await store.create(
            ChatGoal(
                id="parent-goal",
                engagement_id=project.id,
                session_id=parent.id,
                objective="Review project",
                completion_criteria=["Report ready"],
            )
        )
    )
    (
        await store.create(
            ChatGoal(
                engagement_id=project.id,
                session_id=goal_child.id,
                parent_goal_id="parent-goal",
                objective="Review child topic",
                completion_criteria=["Child report ready"],
            )
        )
    )
    work = app.state.control_assistant_work
    overview = await work.overview(project.id)
    assert [item["id"] for item in overview["chats"]] == [parent.id]
    assert overview["chats"][0]["goal"]["status"] == "draft"
    assert overview["subagents"][0]["id"] == record.id
    assert overview["subagents"][0]["parent_session_id"] == parent.id
    assert (await work.chat_detail(project.id, child.id))["kind"] == "subagent"
    assert (await work.chat_detail(project.id, goal_child.id))["kind"] == "goal_child"
    assert (await work.subagent_detail(project.id, record.id))["view"][
        "status"
    ] == "running"
    assert {
        item["kind"] for item in (await work.goals_overview(project.id))["goals"]
    } == {
        "main",
        "goal_child",
    }


async def test_butler_pages_and_rewinds_main_chat_with_core_readback(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    session = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Research",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    messages = [
        (
            await store.create(
                ChatMessage(
                    engagement_id=selected.id,
                    session_id=session.id,
                    sequence=index,
                    role=ChatRole.USER if index % 2 else ChatRole.ASSISTANT,
                    content=f"Message {index} " + ("x" * 520 if index == 5 else "body"),
                    metadata={"retracted_at": "2026-01-01T00:00:00Z"}
                    if index == 4
                    else {},
                )
            )
        )
        for index in range(1, 36)
    ]
    foreign = await store.create(
        ChatSession(
            engagement_id=other.id,
            title="Foreign",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    foreign_message = await store.create(
        ChatMessage(
            engagement_id=other.id,
            session_id=foreign.id,
            sequence=1,
            role=ChatRole.USER,
            content="Foreign text",
        )
    )
    child = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Delegated child",
            provider_profile_id=profile.id,
            model="model-a",
            parent_session_id=session.id,
            metadata={"delegated_from_goal_id": "parent-goal"},
        )
    )
    work = app.state.control_assistant_work
    assert (await work.catalog(selected.id, "nebula.work.chat_messages"))[
        "read_only"
    ] is True
    assert (await work.catalog(selected.id, "nebula.work.rewind_chat"))[
        "read_only"
    ] is False
    first = await work.chat_messages(selected.id, {"session_id": session.id})
    assert len(first["messages"]) == 30
    assert all(item["id"] != messages[3].id for item in first["messages"])
    second = await work.chat_messages(
        selected.id,
        {
            "session_id": session.id,
            "before_message_id": first["next_before_message_id"],
        },
    )
    assert [item["id"] for item in second["messages"]] == [
        item.id for item in messages[:5] if item.id != messages[3].id
    ]
    assert second["next_before_message_id"] is None
    assert (
        next(item for item in second["messages"] if item["id"] == messages[4].id)[
            "content_truncated"
        ]
        is True
    )
    with pytest.raises(ValueError, match="work roster"):
        (await work.chat_messages(selected.id, {"session_id": foreign.id}))
    with pytest.raises(ValueError, match="child goal chat"):
        (await work.chat_messages(selected.id, {"session_id": child.id}))
    with pytest.raises(ChatHistoryConflict, match="cursor does not belong"):
        (
            await work.chat_messages(
                selected.id,
                {"session_id": session.id, "before_message_id": foreign_message.id},
            )
        )

    async def rewind(arguments):
        return await dispatch_work_tool(
            work, selected.id, "nebula.work.rewind_chat", arguments
        )

    base = {
        "session_id": session.id,
        "expected_revision": first["revision"],
        "before_message_id": messages[4].id,
    }
    with pytest.raises(ValueError, match="active user message"):
        (await rewind({**base, "before_message_id": messages[5].id}))
    with pytest.raises(ValueError, match="active user message"):
        (await rewind({**base, "before_message_id": foreign_message.id}))
    with pytest.raises(ValueError, match="chat changed"):
        (await rewind({**base, "expected_revision": session.revision + 1}))
    with pytest.raises(ValueError, match="child goal chat"):
        (await rewind({**base, "session_id": child.id}))
    assert (
        len(
            (await work.chat_messages(selected.id, {"session_id": session.id}))[
                "messages"
            ]
        )
        == 30
    )

    changed = await rewind(base)
    assert changed["session_id"] == session.id
    assert changed["revision"] > session.revision
    assert changed["active_message_count"] == 3
    assert changed["retracted_message_count"] == 31
    assert changed["retracted_from_message_id"] == messages[4].id
    assert [item.id for item in (await work.chat.session_messages(session.id))] == [
        item.id for item in messages[:3]
    ]
    assert (await work.chat_detail(selected.id, session.id))["revision"] == changed[
        "revision"
    ]
    assert (await store.get(ChatMessage, messages[4].id)).metadata[
        "retracted_reason"
    ] == "operator_edit"
    with pytest.raises(ValueError, match="chat changed"):
        (await rewind(base))


async def test_chat_fork_and_delete_are_project_bound_and_revision_guarded(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    source = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Research",
            provider_profile_id=profile.id,
            model="model-a",
            metadata={"butler_initiated": True},
        )
    )
    message = await store.create(
        ChatMessage(
            engagement_id=selected.id,
            session_id=source.id,
            sequence=1,
            role=ChatRole.USER,
            content="Investigate the issue",
        )
    )
    deletable = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Old work",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    foreign = await store.create(
        ChatSession(
            engagement_id=other.id,
            title="Other work",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    work = app.state.control_assistant_work

    async def scenario():
        with pytest.raises(ValueError, match="this project's work roster"):
            await work.fork_chat(
                selected.id,
                {
                    "session_id": foreign.id,
                    "expected_revision": foreign.revision,
                    "through_message_id": message.id,
                },
            )
        with pytest.raises(ValueError, match="saved transcript"):
            await work.fork_chat(
                selected.id,
                {
                    "session_id": source.id,
                    "expected_revision": source.revision,
                    "through_message_id": "invented",
                },
            )
        fork = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.fork_chat",
            {
                "session_id": source.id,
                "expected_revision": source.revision,
                "through_message_id": message.id,
            },
        )
        assert fork["parent_session_id"] == source.id
        assert (await store.get(ChatSession, fork["session_id"])).metadata[
            "butler_initiated"
        ] is True
        ordinary_fork = await work.chat.fork_session(
            source.id, through_message_id=message.id
        )
        assert ordinary_fork.metadata.get("butler_initiated") is not True
        assert (await work.chat_detail(selected.id, fork["session_id"]))[
            "kind"
        ] == "main"
        assert (await work.chat_detail(selected.id, source.id))["recent_messages"][0][
            "id"
        ] == message.id
        with pytest.raises(ValueError, match="title changed"):
            await work.delete_chat(
                selected.id,
                {
                    "session_id": deletable.id,
                    "expected_revision": deletable.revision,
                    "confirm_title": "Wrong title",
                },
            )
        with pytest.raises(ValueError, match="chat changed"):
            await work.delete_chat(
                selected.id,
                {
                    "session_id": deletable.id,
                    "expected_revision": deletable.revision + 1,
                    "confirm_title": deletable.title,
                },
            )
        deleted = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.delete_chat",
            {
                "session_id": deletable.id,
                "expected_revision": deletable.revision,
                "confirm_title": deletable.title,
            },
        )
        assert deleted["deleted"] is True
        with pytest.raises(NotFoundError):
            (await store.get(ChatSession, deletable.id))

    (await scenario())


async def test_retry_chat_turn_reads_exact_target_and_reuses_saved_retry(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    source = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Failed chat",
            backend=ChatBackend.HARNESS,
            model="model-a",
            harness_profile_id="harness-profile",
            harness_session_id="harness-session",
        )
    )
    turn = await store.create(
        HarnessTurn(
            engagement_id=selected.id,
            harness_session_id="harness-session",
            origin=HarnessTurnOrigin.CHAT,
            chat_session_id=source.id,
            chat_turn_id="chat-turn",
            prompt="Try the task",
            status=HarnessTurnStatus.FAILED,
        )
    )
    work = app.state.control_assistant_work
    assert (await work.chat_detail(selected.id, source.id))["recent_harness_turns"][0][
        "id"
    ] == turn.id
    requests = []

    async def fake_request(method, path, body, **kwargs):
        requests.append((method, path, body))
        replacement = await store.create(
            HarnessTurn(
                engagement_id=selected.id,
                harness_session_id="harness-session",
                origin=HarnessTurnOrigin.CHAT,
                chat_session_id=source.id,
                chat_turn_id="retry-chat-turn",
                prompt="Try the task",
                status=HarnessTurnStatus.QUEUED,
                metadata={"retry_of_turn_id": turn.id},
            )
        )
        return {"id": replacement.id}

    monkeypatch.setattr(work, "_request", fake_request)

    async def scenario():
        with pytest.raises(ValueError, match="this project's work roster"):
            await work.retry_chat_turn(
                other.id,
                {
                    "session_id": source.id,
                    "turn_id": turn.id,
                    "expected_revision": turn.revision,
                },
            )
        with pytest.raises(ValueError, match="chat turn changed"):
            await work.retry_chat_turn(
                selected.id,
                {
                    "session_id": source.id,
                    "turn_id": turn.id,
                    "expected_revision": turn.revision + 1,
                },
            )
        started = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.retry_chat_turn",
            {
                "session_id": source.id,
                "turn_id": turn.id,
                "expected_revision": turn.revision,
            },
        )
        reused = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.retry_chat_turn",
            {
                "session_id": source.id,
                "turn_id": turn.id,
                "expected_revision": turn.revision,
            },
        )
        assert started["turn_id"] == reused["turn_id"]
        assert reused["retry_of_turn_id"] == turn.id
        assert reused["status"] == "queued"
        assert len(requests) == 1

    (await scenario())


async def test_goal_controls_read_core_state_and_reject_stale_or_foreign_targets(
    tmp_path,
):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Goal chat",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    foreign = await store.create(
        ChatSession(
            engagement_id=other.id,
            title="Foreign chat",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    work = app.state.control_assistant_work

    async def scenario():
        created = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.create_goal",
            {
                "session_id": chat.id,
                "objective": "Inspect code",
                "completion_criteria": ["Evidence retained"],
                "plan": ["Read", "Report"],
            },
        )
        stepped = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.update_goal",
            {
                "session_id": chat.id,
                "expected_revision": created["goal"]["revision"],
                "active_plan_index": 1,
            },
        )
        assert stepped["goal"]["active_plan_index"] == 1
        revision = stepped["goal"]["revision"]
        updated = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.update_goal",
            {
                "session_id": chat.id,
                "expected_revision": revision,
                "objective": "Inspect code and summarize",
                "resume_instruction": "Read the saved checkpoint and finish the proof.",
            },
        )
        assert updated["goal"]["completion_criteria"] == ["Evidence retained"]
        # A field the call leaves out keeps its value.
        assert updated["goal"]["active_plan_index"] == 1
        assert (
            updated["goal"]["resume_instruction"]
            == "Read the saved checkpoint and finish the proof."
        )
        with pytest.raises(ValueError, match="goal changed"):
            await dispatch_work_tool(
                work,
                selected.id,
                "nebula.work.goal_action",
                {
                    "session_id": chat.id,
                    "expected_revision": revision,
                    "action": "cancel",
                },
            )
        cancelled = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.goal_action",
            {
                "session_id": chat.id,
                "expected_revision": updated["goal"]["revision"],
                "action": "cancel",
            },
        )
        assert cancelled["goal"]["status"] == "cancelled"
        assert (await work.goals_overview(selected.id))["goals"][0][
            "status"
        ] == "cancelled"
        with pytest.raises(ValueError, match="this project's work roster"):
            await dispatch_work_tool(
                work,
                selected.id,
                "nebula.work.create_goal",
                {
                    "session_id": foreign.id,
                    "objective": "Wrong project",
                    "completion_criteria": ["No"],
                },
            )

    (await scenario())


async def test_new_goal_conversation_is_draft_until_explicit_start(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    # An account that defaults to another model, without Daybreak, is first
    # in the catalog; Butler goals must not land on it.
    default_codex = await store.create(
        HarnessProfile(
            name="A default Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="gpt-6.1",
            privacy={"local_only": True},
            capabilities=HarnessCapabilities(models=["gpt-6.1", "gpt-6-sol"]),
        )
    )
    work = app.state.control_assistant_work
    codex = await butler_goal_codex(store, work)

    async def scenario():
        # Codex without the pinned route is refused rather than run off it.
        with pytest.raises(ValueError, match="does not offer gpt-6-sol with Daybreak Blue"):
            await dispatch_work_tool(
                work,
                project.id,
                "nebula.work.create_goal_conversation",
                {
                    "backend": "harness",
                    "profile_id": default_codex.id,
                    "model": "gpt-6.1",
                    "objective": "Map the files",
                    "completion_criteria": ["Report saved"],
                },
            )
        # A Codex model Butler names is moved onto the pinned route.
        named = await dispatch_work_tool(
            work,
            project.id,
            "nebula.work.create_goal_conversation",
            {
                "backend": "harness",
                "profile_id": codex.id,
                "model": "gpt-6.1-sol",
                "objective": "Summarize the notes",
                "completion_criteria": ["Report saved"],
            },
        )
        named_chat = await store.get(ChatSession, named["session_id"])
        assert named_chat.model == "gpt-6-sol"
        options = (
            await store.get(HarnessSession, named_chat.harness_session_id)
        ).metadata["runtime_options"]
        assert (options["reasoning_effort"], options["cyber_access_program"]) == (
            "medium",
            "daybreakBlue",
        )
        created = await dispatch_work_tool(
            work,
            project.id,
            "nebula.work.create_goal_conversation",
            {
                "objective": "Map the files",
                "completion_criteria": ["Report saved"],
                "allow_subagents": True,
            },
        )
        assert created["kind"] == "main"
        assert created["goal"]["status"] == "draft"
        assert created["session_id"] in {
            chat["id"] for chat in (await work.overview(project.id))["chats"]
        }
        assert {
            goal["status"] for goal in (await work.goals_overview(project.id))["goals"]
        } == {"draft"}
        session = await store.get(ChatSession, created["session_id"])
        assert session.metadata["butler_initiated"] is True
        assert (session.harness_profile_id, session.model) == (codex.id, "gpt-6-sol")
        harness = await store.get(HarnessSession, session.harness_session_id)
        assert harness.metadata["runtime_options"]["reasoning_effort"] == "medium"
        assert (
            harness.metadata["runtime_options"]["cyber_access_program"]
            == "daybreakBlue"
        )
        assert session.metadata["provider_subagent"]["harness_profile_id"] == codex.id
        assert session.metadata["provider_subagent"]["model"] == "gpt-6-sol"
        # A goal is work: Butler omitting tools_enabled must not freeze the
        # goal's harness session without its command tools.
        assert session.metadata["tools_enabled"] is True
        assert harness.metadata["tools_enabled"] is True

    (await scenario())


async def test_butler_goal_on_another_runtime_keeps_it(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    work = app.state.control_assistant_work
    created = await dispatch_work_tool(
        work,
        project.id,
        "nebula.work.create_goal_conversation",
        {
            "backend": "provider",
            "profile_id": provider.id,
            "model": "model-a",
            "objective": "Map the files",
            "completion_criteria": ["Report saved"],
        },
    )
    session = await store.get(ChatSession, created["session_id"])
    assert (session.provider_profile_id, session.model) == (provider.id, "model-a")


async def test_pinned_goal_runtime_refuses_butler_settings_changes(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    work = app.state.control_assistant_work
    created = await dispatch_work_tool(
        work,
        project.id,
        "nebula.work.create_goal_conversation",
        {
            "backend": "provider",
            "profile_id": provider.id,
            "model": "model-a",
            "objective": "Map the files",
            "completion_criteria": ["Report saved"],
            "tools_enabled": False,
        },
    )
    chat = await store.get(ChatSession, created["session_id"])
    pin = {
        "released": True,
        "release_kind": "operator",
        "released_by": "operator",
        "status": "released",
    }
    await store.update(
        ChatSession,
        chat.id,
        {"metadata": {**chat.metadata, "goal_runtime_routing": pin}},
        expected_revision=chat.revision,
    )

    async def change(settings: dict) -> dict:
        return await work.set_chat_settings(
            project.id,
            {
                "session_id": chat.id,
                "expected_revision": (await store.get(ChatSession, chat.id)).revision,
                "settings": settings,
            },
        )

    for locked in ({"model": "model-c"}, {"reasoning_effort": "high"}):
        with pytest.raises(ValueError, match="pinned to its runtime"):
            await change(locked)
    # Other settings, and naming the runtime it already has, still save.
    assert (await change({"planning_enabled": True}))["settings"]["planning_enabled"]
    assert (await change({"model": "model-a"}))["settings"]["model"] == "model-a"
    # A hand move off the stage's models is not a pin.
    current = await store.get(ChatSession, chat.id)
    hand_move = {**pin, "release_kind": "hand", "released_by": None}
    await store.update(
        ChatSession,
        chat.id,
        {"metadata": {**current.metadata, "goal_runtime_routing": hand_move}},
        expected_revision=current.revision,
    )
    assert (await change({"reasoning_effort": "high"}))["settings"][
        "reasoning_effort"
    ] == "high"


async def test_butler_moving_a_goal_to_codex_pins_the_route(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    work = app.state.control_assistant_work
    codex = await butler_goal_codex(store, work)
    created = await dispatch_work_tool(
        work,
        project.id,
        "nebula.work.create_goal_conversation",
        {
            "backend": "provider",
            "profile_id": provider.id,
            "model": "model-a",
            "objective": "Map the files",
            "completion_criteria": ["Report saved"],
        },
    )
    chat = await store.get(ChatSession, created["session_id"])
    plain = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Plain chat",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    for target in (chat, plain):
        saved = await work.set_chat_settings(
            project.id,
            {
                "session_id": target.id,
                "expected_revision": (await store.get(ChatSession, target.id)).revision,
                "settings": {
                    "backend": "harness",
                    "profile_id": codex.id,
                    "model": "gpt-6.1-sol",
                },
            },
        )
        settings = saved["settings"]
        if target is chat:
            assert (
                settings["model"],
                settings["harness_reasoning_effort"],
                settings["harness_cyber_access_program"],
            ) == ("gpt-6-sol", "medium", "daybreakBlue")
        else:
            # Only goals are pinned; other chats keep the choice.
            assert settings["model"] == "gpt-6.1-sol"
    # The goal's effort is its own: a named effort is kept, and a later change
    # to another setting does not reset it to the default.
    for change, effort in (
        ({"harness_reasoning_effort": "max"}, "max"),
        ({"planning_enabled": True}, "max"),
    ):
        saved = await work.set_chat_settings(
            project.id,
            {
                "session_id": chat.id,
                "expected_revision": (await store.get(ChatSession, chat.id)).revision,
                "settings": change,
            },
        )
        assert (
            saved["settings"]["model"],
            saved["settings"]["harness_reasoning_effort"],
            saved["settings"]["harness_cyber_access_program"],
        ) == ("gpt-6-sol", effort, "daybreakBlue")


async def test_butler_goal_refuses_without_the_pinned_codex_route(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    (
        await store.create(
            ProviderProfile(
                name="Local",
                provider_type="ollama",
                is_local=True,
                model_allowlist=["model-a"],
            )
        )
    )
    work = app.state.control_assistant_work
    measured(work)
    with pytest.raises(ValueError, match="gpt-6-sol with medium effort and Daybreak Blue"):
        await dispatch_work_tool(
            work,
            project.id,
            "nebula.work.create_goal_conversation",
            {"objective": "Map the files", "completion_criteria": ["Report saved"]},
        )


async def test_butler_goal_starts_on_the_applied_goal_models_default(tmp_path):
    from nebula.v3.butler_goal_models import (
        GoalModelsUpdate,
        apply_saved_goal_models,
        save_goal_models,
    )

    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    await save_goal_models(
        store,
        None,
        GoalModelsUpdate(
            default={
                "main": {
                    "backend": "provider",
                    "profile_id": provider.id,
                    "model": "model-a",
                    "effort": "low",
                }
            },
            expected_revision=0,
        ),
    )
    await apply_saved_goal_models(store)
    work = app.state.control_assistant_work
    result = await dispatch_work_tool(
        work,
        project.id,
        "nebula.work.create_goal_conversation",
        {"objective": "Map the files", "completion_criteria": ["Report saved"]},
    )
    session = await store.get(ChatSession, result["session_id"])
    assert session.provider_profile_id == provider.id
    assert session.model == "model-a"
    assert session.metadata["reasoning_effort"] == "low"
    assert "reasoning_effort_pinned" not in session.metadata
    escalated = await dispatch_work_tool(
        work,
        project.id,
        "nebula.work.create_goal_conversation",
        {
            "objective": "Root-cause the crash",
            "completion_criteria": ["Cause proven"],
            "reasoning_effort": "high",
        },
    )
    session = await store.get(ChatSession, escalated["session_id"])
    assert session.metadata["reasoning_effort"] == "high"
    # Goal models routing keeps the effort Butler chose for this task.
    assert session.metadata["reasoning_effort_pinned"] is True


async def test_goal_child_creation_keeps_lineage_and_project_scope(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    parent = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Parent",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    (
        await store.create(
            ChatGoal(
                engagement_id=selected.id,
                session_id=parent.id,
                objective="Investigate",
                completion_criteria=["Report ready"],
                status="running",
                child_budget=1,
            )
        )
    )
    work = app.state.control_assistant_work

    async def scenario():
        with pytest.raises(ValueError, match="this project's work roster"):
            await dispatch_work_tool(
                work,
                other.id,
                "nebula.work.create_goal_child",
                {
                    "session_id": parent.id,
                    "objective": "Wrong project",
                    "completion_criteria": ["No"],
                },
            )
        created = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.create_goal_child",
            {
                "session_id": parent.id,
                "objective": "Review one component",
                "completion_criteria": ["Findings saved"],
            },
        )
        assert created["kind"] == "goal_child"
        assert created["goal"]["status"] == "draft"
        assert (
            await store.get(ChatSession, created["session_id"])
        ).parent_session_id == parent.id
        assert (await work.goal_detail(selected.id, parent.id))["children"][0][
            "session_id"
        ] == created["session_id"]
        assert (await work.overview(selected.id))["chats"][0]["id"] == parent.id

    (await scenario())


async def test_schedule_control_reads_saved_state_and_rejects_stale_or_foreign_targets(
    tmp_path,
):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Recurring review",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    foreign = await store.create(
        ChatSession(
            engagement_id=other.id,
            title="Foreign",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    work = app.state.control_assistant_work
    assert (await work.schedule_detail(selected.id, chat.id))["schedule"] is None

    async def scenario():
        created = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.create_schedule",
            {
                "session_id": chat.id,
                "interval_seconds": 3600,
            },
        )
        assert created["schedule"]["enabled"] is True
        assert created["schedule"]["next_run_at"]
        paused = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.set_schedule",
            {
                "session_id": chat.id,
                "expected_revision": created["schedule"]["revision"],
                "enabled": False,
            },
        )
        assert paused["schedule"]["enabled"] is False
        with pytest.raises(ValueError, match="schedule changed"):
            await dispatch_work_tool(
                work,
                selected.id,
                "nebula.work.set_schedule",
                {
                    "session_id": chat.id,
                    "expected_revision": created["schedule"]["revision"],
                    "enabled": True,
                },
            )
        with pytest.raises(ValueError, match="this project's work roster"):
            (await work.schedule_detail(selected.id, foreign.id))

    (await scenario())


async def test_subagent_stop_reads_back_and_rejects_another_project(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    parent = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Main",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    child = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Subagent · review",
            provider_profile_id=provider.id,
            model="model-a",
            parent_session_id=parent.id,
            metadata={"subagent_id": "sub-1"},
        )
    )
    record = await store.create(
        ChatSubagent(
            id="sub-1",
            engagement_id=selected.id,
            parent_session_id=parent.id,
            parent_turn_id="parent-turn",
            child_session_id=child.id,
            name="Review",
            task="Read the code",
        )
    )
    work = app.state.control_assistant_work

    async def scenario():
        with pytest.raises(ValueError, match="this project's work roster"):
            await work.stop_subagent(other.id, record.id)
        # A chat that never ran has nothing to give a subagent to; Core says so.
        with pytest.raises(ValueError, match="has not run a turn yet"):
            await dispatch_work_tool(
                work,
                selected.id,
                "nebula.work.start_subagent",
                {
                    "session_id": parent.id,
                    "task": "Read the code",
                    "goal": {"objective": "Read it", "completion_criteria": ["Read"]},
                    "request_id": "request-1",
                },
            )
        goal = {
            "subagent_id": record.id,
            "expected_goal_revision": 0,
            "objective": "Review the code",
            "completion_criteria": ["Every file is covered"],
        }
        with pytest.raises(ValueError, match="this project's work roster"):
            await dispatch_work_tool(
                work, other.id, "nebula.work.update_subagent_goal", goal
            )
        given = await dispatch_work_tool(
            work, selected.id, "nebula.work.update_subagent_goal", goal
        )
        assert given["goal"]["objective"] == "Review the code"
        assert given["goal"]["revision"] == 1
        with pytest.raises(GuidedToolError, match="goal changed"):
            await dispatch_work_tool(
                work, selected.id, "nebula.work.update_subagent_goal", goal
            )
        stopped = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.stop_subagent",
            {
                "subagent_id": record.id,
            },
        )
        assert stopped["status"] == "stopped"
        assert (await work.subagents_overview(selected.id, {}))["subagents"][0][
            "status"
        ] == "stopped"

    (await scenario())


async def test_queue_control_is_revision_guarded_and_keeps_project_boundary(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Queued chat",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    foreign = await store.create(
        ChatSession(
            engagement_id=other.id,
            title="Foreign chat",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    work = app.state.control_assistant_work
    request = ChatCompletionRequest(
        engagement_id=selected.id,
        session_id=chat.id,
        provider_id=provider.id,
        model="model-a",
        messages=[ChatRequestMessage(role="user", content="First wording")],
    )
    queue = await store.create(
        ChatQueue(
            id="chat-queue-" + chat.id,
            engagement_id=selected.id,
            session_id=chat.id,
            paused=True,
            items=[
                {
                    "id": "follow-up-1",
                    "key": "key-1",
                    "status": "queued",
                    "original_request": request.model_dump(mode="json"),
                    "request": request.model_dump(mode="json"),
                }
            ],
        )
    )
    assert (await work.queue_detail(selected.id, chat.id))["paused"] is True
    resumed = await work.queue_action(
        selected.id,
        {
            "session_id": chat.id,
            "expected_revision": queue.revision,
            "action": "resume",
        },
    )
    assert resumed["paused"] is False
    edited = await work.queue_action(
        selected.id,
        {
            "session_id": chat.id,
            "expected_revision": resumed["revision"],
            "action": "edit",
            "item_id": "follow-up-1",
            "text": "Revised wording",
        },
    )
    assert edited["items"][0]["text"] == "Revised wording"
    assert (await store.get(ChatQueue, queue.id)).items[0]["request"]["messages"][0][
        "content"
    ] == "Revised wording"
    with pytest.raises(ValueError, match="queue changed"):
        (
            await work.queue_action(
                selected.id,
                {
                    "session_id": chat.id,
                    "expected_revision": queue.revision,
                    "action": "pause",
                },
            )
        )
    with pytest.raises(ValueError, match="this project's work roster"):
        (await work.queue_detail(selected.id, foreign.id))


async def test_control_assistant_reviews_and_decides_exact_project_approval(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Working chat",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    turn = await store.create(
        ChatTurn(
            engagement_id=selected.id,
            session_id=chat.id,
            provider_profile_id=profile.id,
            model="model-a",
            status="waiting_approval",
        )
    )
    approval = await store.create(
        Approval(
            engagement_id=selected.id,
            run_id=turn.id,
            origin="chat",
            chat_session_id=chat.id,
            chat_turn_id=turn.id,
            risk_class=RiskClass.WORKSPACE_WRITE,
            exact_request={
                "tool_name": "write_file",
                "arguments": {"path": "report.md"},
            },
            target="report.md",
            expected_effects=["Write report.md"],
            policy_rationale="Workspace write requires a decision",
            requested_by="Working chat",
        )
    )
    foreign_run = await store.create(
        AgentRun(engagement_id=other.id, objective="Foreign mission")
    )
    foreign = await store.create(
        Approval(
            engagement_id=other.id,
            run_id=foreign_run.id,
            risk_class=RiskClass.NETWORK_ACTION,
            exact_request={"tool_name": "scan"},
            policy_rationale="Review scan",
            requested_by="Foreign mission",
        )
    )
    work = app.state.control_assistant_work
    attention = await work.attention(selected.id)
    assert [item["action_id"] for item in attention["items"]] == [approval.id]
    detail = await work.approval_detail(selected.id, approval.id)
    assert detail["tool_name"] == "write_file"
    assert detail["expected_effects"] == ["Write report.md"]
    assert detail["revision"] == approval.revision
    with pytest.raises(ValueError, match="this project's attention list"):
        (await work.approval_detail(selected.id, foreign.id))

    async def scenario():
        with pytest.raises(ValueError, match="approval changed"):
            await dispatch_work_tool(
                work,
                selected.id,
                "nebula.work.decide_approval",
                {
                    "action_id": approval.id,
                    "expected_revision": approval.revision + 1,
                    "decision": "approve",
                },
            )
        assert (await store.get(Approval, approval.id)).status == ApprovalStatus.PENDING
        return await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.decide_approval",
            {
                "action_id": approval.id,
                "expected_revision": detail["revision"],
                "decision": "approve",
                "reason": "Operator approved this exact file write",
            },
        )

    result = await scenario()
    assert result["status"] == "approved"
    assert result["decision_recorded"] is True
    assert "session=" + chat.id in result["url"]
    assert (await work.attention(selected.id))["count"] == 0
    assert (
        await store.get(Approval, approval.id)
    ).decision_note == "Operator approved this exact file write"


async def test_control_assistant_answers_pending_harness_question_without_leaking_secret(
    tmp_path,
):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    run = await store.create(
        AgentRun(engagement_id=selected.id, objective="Audit scope")
    )
    harness_session = await store.create(
        HarnessSession(
            engagement_id=selected.id, harness_profile_id="fixture", model="model-a"
        )
    )
    harness_turn = await store.create(
        HarnessTurn(
            engagement_id=selected.id,
            harness_session_id=harness_session.id,
            origin=HarnessTurnOrigin.MISSION,
            run_id=run.id,
            prompt="Audit scope",
        )
    )
    question = await store.create(
        HarnessInteraction(
            engagement_id=selected.id,
            harness_turn_id=harness_turn.id,
            harness_session_id=harness_session.id,
            origin=HarnessTurnOrigin.MISSION,
            kind=HarnessInteractionKind.USER_INPUT,
            run_id=run.id,
            vendor_request_id="question-1",
            prompt="Which area should I inspect?",
            questions=[{"id": "area", "header": "Area", "options": ["UI", "API"]}],
        )
    )
    secret = await store.create(
        HarnessInteraction(
            engagement_id=selected.id,
            harness_turn_id=harness_turn.id,
            harness_session_id=harness_session.id,
            origin=HarnessTurnOrigin.MISSION,
            kind=HarnessInteractionKind.MCP_ELICITATION,
            run_id=run.id,
            vendor_request_id="question-2",
            prompt="Enter a private token",
            contains_secret=True,
        )
    )
    work = app.state.control_assistant_work
    assert {
        item["action_id"] for item in (await work.attention(selected.id))["items"]
    } == {
        question.id,
        secret.id,
    }
    detail = await work.question_detail(selected.id, question.id)
    assert detail["prompt"] == "Which area should I inspect?"
    with pytest.raises(ValueError, match="this project's attention list"):
        (await work.question_detail(other.id, question.id))

    async def scenario():
        with pytest.raises(ValueError, match="contains a secret"):
            await work.answer_question(
                selected.id,
                {
                    "action_id": secret.id,
                    "expected_revision": secret.revision,
                    "action": "answer",
                    "response": {"token": "nope"},
                },
            )
        future = asyncio.get_running_loop().create_future()
        app.state.harness_runtime_service._interaction_futures[question.id] = future
        result = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.answer_question",
            {
                "action_id": question.id,
                "expected_revision": detail["revision"],
                "action": "answer",
                "response": {"area": "API"},
            },
        )
        secret_future = asyncio.get_running_loop().create_future()
        app.state.harness_runtime_service._interaction_futures[secret.id] = (
            secret_future
        )
        declined = await work.answer_question(
            selected.id,
            {
                "action_id": secret.id,
                "expected_revision": secret.revision,
                "action": "decline",
            },
        )
        return result, future.result(), declined, secret_future.result()

    result, delivered, declined, secret_delivery = await scenario()
    assert result["status"] == "answered"
    assert delivered == {"action": "answer", "response": {"area": "API"}}
    assert declined["status"] == "declined"
    assert secret_delivery == {"action": "decline", "response": {}}
    assert (await work.question_detail(selected.id, question.id))[
        "status"
    ] == "answered"


async def test_control_assistant_updates_chat_and_reuses_saved_mission_retry(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Old title",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    run = await store.create(
        AgentRun(engagement_id=selected.id, objective="Review scope", status="failed")
    )
    work = app.state.control_assistant_work

    async def update():
        return await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.update_chat",
            {
                "session_id": chat.id,
                "expected_revision": chat.revision,
                "title": "New title",
                "archived": True,
            },
        )

    changed = await update()
    assert changed["title"] == "New title"
    assert changed["archived"] is True
    assert (await work.chat_detail(selected.id, chat.id))["archived"] is True
    with pytest.raises(ValueError, match="chat changed"):
        (await update())
    with pytest.raises(ValueError, match="this project's work roster"):
        (
            await work.update_chat(
                other.id,
                {
                    "session_id": chat.id,
                    "expected_revision": changed["revision"],
                    "archived": False,
                },
            )
        )

    calls = []

    async def fake_retry(method, path, body):
        calls.append((method, path, body))
        saved = await store.create(
            AgentRun(
                engagement_id=selected.id,
                objective=run.objective,
                metadata={"retry_of_run_id": run.id},
            )
        )
        return {"id": saved.id}

    monkeypatch.setattr(work, "_request", fake_retry)
    retry = {"run_id": run.id, "expected_revision": run.revision}
    first = await work.retry_mission(selected.id, retry)
    second = await work.retry_mission(selected.id, retry)
    assert first["run_id"] == second["run_id"]
    assert len(calls) == 1
    assert calls[0][2] == {"allow_cloud_tool_results": False}
    assert second["result"] == "an existing retry is already saved in Core"

    # A busy project's newer missions do not hide the saved retry.
    for index in range(101):
        await store.create(
            AgentRun(engagement_id=selected.id, objective=f"Newer {index}")
        )
    third = await work.retry_mission(selected.id, retry)
    assert third["run_id"] == first["run_id"] and len(calls) == 1

    assert (await work.mission_detail(selected.id, run.id))["more_tasks"] is False
    for index in range(31):
        await store.create(
            Task(
                engagement_id=selected.id,
                run_id=run.id,
                specialist_role="scope-planning",
                title=f"Task {index}",
                instructions="Review",
            )
        )
    detail = await work.mission_detail(selected.id, run.id)
    assert (len(detail["tasks"]), detail["more_tasks"]) == (30, True)


async def test_butler_discovers_pages_and_saves_chat_priority(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    chats = [
        (
            await store.create(
                ChatSession(
                    engagement_id=project.id,
                    title=f"Chat {index}",
                    provider_profile_id=profile.id,
                    model="model-a",
                )
            )
        )
        for index in range(34)
    ]
    (
        await store.create(
            ChatSession(
                engagement_id=project.id,
                title="Butler",
                provider_profile_id=profile.id,
                model="model-a",
                metadata={"control_assistant": True},
            )
        )
    )
    for excluded_metadata in (
        {"side_chat": True},
        {"temporary_assistant": True},
        {"delegated_from_goal_id": "goal-1"},
    ):
        (
            await store.create(
                ChatSession(
                    engagement_id=project.id,
                    title="Excluded",
                    provider_profile_id=profile.id,
                    model="model-a",
                    metadata=excluded_metadata,
                )
            )
        )
    other_project = await store.create(Engagement(name="Other"))
    other_chat = await store.create(
        ChatSession(
            engagement_id=other_project.id,
            title="Other project's private chat",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    work = app.state.control_assistant_work
    descriptor = await work.catalog(project.id, "nebula.work.update_chat")
    assert {"pinned", "flag_color"}.issubset(descriptor["parameters"]["properties"])
    assert "pin" in descriptor["description"]

    async def page(offset):
        return await dispatch_work_tool(
            work,
            project.id,
            "nebula.work.manage",
            {"operation": "nebula.work.chats", "arguments": {"offset": offset}},
        )

    first = await page(0)
    second = await page(first["next_offset"])
    assert first["next_offset"] == 30
    assert second["next_offset"] is None
    assert {item["id"] for item in first["chats"] + second["chats"]} == {
        item.id for item in chats
    }
    with pytest.raises(ValueError, match="work roster"):
        (await work.chat_detail(project.id, other_chat.id))

    # A blocked chat is absent from the live roster, so Butler finds chats by
    # title. Any word matches, so several names fit in one lookup.
    named = [
        await store.create(
            ChatSession(
                engagement_id=project.id,
                title=title,
                provider_profile_id=profile.id,
                model="model-a",
            )
        )
        for title in (
            "Alpha parser — build 7",
            "Beta parser — build 7",
            "Gamma archive — build 7",
            "100%_done literal",
        )
    ]
    found = await dispatch_work_tool(
        work,
        project.id,
        "nebula.work.manage",
        {
            "operation": "nebula.work.chats",
            "arguments": {"query": "ALPHA beta gamma"},
        },
    )
    assert {item["id"] for item in found["chats"]} == {item.id for item in named[:3]}
    assert found["query_terms"] == ["alpha", "beta", "gamma"]
    assert found["next_offset"] is None
    # LIKE wildcards in a title word match literally.
    assert [
        item["id"] for item in (await work.chats(project.id, 0, "100%_"))["chats"]
    ] == [named[3].id]
    assert (await work.chats(project.id, 0, "1_0"))["chats"] == []
    assert (await work.chats(project.id, 0, "Excluded"))["chats"] == []
    assert (await work.chats(project.id, 0, "Other project's"))["chats"] == []
    with pytest.raises(ValueError, match="query must be text"):
        (await work.chats(project.id, 0, 7))
    for item in named:
        (await store.delete(ChatSession, item.id))

    target = chats[0]

    async def change(revision, **updates):
        return await dispatch_work_tool(
            work,
            project.id,
            "nebula.work.manage",
            {
                "operation": "nebula.work.update_chat",
                "arguments": {
                    "session_id": target.id,
                    "expected_revision": revision,
                    **updates,
                },
            },
        )

    pinned = await change(target.revision, pinned=True, flag_color="purple")
    assert (pinned["pinned"], pinned["flag_color"]) == (True, "purple")
    assert (
        (await work.chat_detail(project.id, target.id))["pinned"],
        (await work.chat_detail(project.id, target.id))["flag_color"],
    ) == (True, "purple")
    assert any(
        item["id"] == target.id and item["pinned"] and item["flag_color"] == "purple"
        for item in (await work.chats(project.id, 30))["chats"]
    )
    with pytest.raises(ValueError, match="chat changed"):
        (await change(target.revision, pinned=False))
    cleared = await change(pinned["revision"], pinned=False, flag_color=None)
    assert (cleared["pinned"], cleared["flag_color"]) == (False, None)
    assert "pinned" not in (await store.get(ChatSession, target.id)).metadata
    assert "flag_color" not in (await store.get(ChatSession, target.id)).metadata
    with pytest.raises(ValueError, match="pinned must be true or false"):
        (await change(cleared["revision"], pinned="yes"))
    with pytest.raises(ValueError, match="listed flag color"):
        (await change(cleared["revision"], flag_color="magenta"))


async def test_butler_manages_project_work_items_with_saved_revisions(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    assigned = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Assigned agent",
            provider_profile_id="local",
            model="model-a",
        )
    )
    other_agent = await store.create(
        ChatSession(
            engagement_id=other.id,
            title="Other agent",
            provider_profile_id="local",
            model="model-a",
        )
    )
    service = WorkService(store)
    seeded = [
        (
            await service.create(
                project.id,
                WorkCreate(title=f"Task {index}"),
                actor_id="operator",
            )
        )
        for index in range(32)
    ]
    private = await service.create(
        other.id, WorkCreate(title="Other project's task"), actor_id="operator"
    )
    work = app.state.control_assistant_work
    assert (
        "request_id"
        in (await work.catalog(project.id, "nebula.work.create_work_item"))[
            "parameters"
        ]["required"]
    )

    async def invoke(operation, arguments):
        return await dispatch_work_tool(
            work,
            project.id,
            "nebula.work.manage",
            {"operation": f"nebula.work.{operation}", "arguments": arguments},
        )

    async def scenario():
        first = await invoke("work_items", {"offset": 0})
        second = await invoke("work_items", {"offset": first["next_offset"]})
        assert model_result_bytes(first) <= MAX_EXCERPT_BYTES
        assert model_result_bytes(second) <= MAX_EXCERPT_BYTES
        assert {item["id"] for item in first["items"] + second["items"]} == {
            item.id for item in seeded
        }
        assert second["next_offset"] is None
        with pytest.raises(NotFoundError):
            await invoke("work_item", {"item_id": private.id})
        with pytest.raises(ValueError, match="invalid Work item arguments"):
            await invoke(
                "create_work_item",
                {
                    "title": "Forged import",
                    "request_id": "forged-import-1",
                    "source_kind": "import",
                },
            )
        created = await invoke(
            "create_work_item",
            {"title": "Butler task", "request_id": "butler-work-create-1"},
        )
        item_id = created["item"]["id"]
        assert created["item"]["status"] == "ready"
        assert created["url"].endswith(f"/work/{item_id}")
        repeated = await invoke(
            "create_work_item",
            {"title": "Butler task", "request_id": "butler-work-create-1"},
        )
        assert repeated["item"]["id"] == item_id
        with pytest.raises(NotFoundError):
            await invoke(
                "update_work_item",
                {
                    "item_id": private.id,
                    "expected_revision": private.revision,
                    "priority": "high",
                },
            )
        with pytest.raises(ValueError, match="Core rejected the work action"):
            await invoke(
                "update_work_item",
                {
                    "item_id": item_id,
                    "expected_revision": created["item"]["revision"],
                    "assignee_session_id": other_agent.id,
                },
            )
        changed = await invoke(
            "update_work_item",
            {
                "item_id": item_id,
                "expected_revision": created["item"]["revision"],
                "priority": "high",
                "assignee_session_id": assigned.id,
            },
        )
        assert changed["item"]["priority"] == "high"
        assert changed["item"]["assignee_session_id"] == assigned.id
        with pytest.raises(ValueError, match="work item changed"):
            await invoke(
                "update_work_item",
                {
                    "item_id": item_id,
                    "expected_revision": created["item"]["revision"],
                    "title": "Stale overwrite",
                },
            )
        checked = await invoke(
            "check_in_work_item",
            {
                "item_id": item_id,
                "expected_revision": changed["item"]["revision"],
                "summary": "Ready for review",
                "status": "review",
                "request_id": "butler-work-check-1",
            },
        )
        assert checked["status"] == "review"
        repeated_check = await invoke(
            "check_in_work_item",
            {
                "item_id": item_id,
                "expected_revision": changed["item"]["revision"],
                "summary": "Ready for review",
                "status": "review",
                "request_id": "butler-work-check-1",
            },
        )
        assert repeated_check["update_id"] == checked["update_id"]
        assert repeated_check["revision"] == checked["revision"]
        with pytest.raises(ValueError, match="Core rejected the work action"):
            await invoke(
                "check_in_work_item",
                {
                    "item_id": item_id,
                    "expected_revision": changed["item"]["revision"],
                    "summary": "Stale status",
                    "status": "done",
                    "request_id": "butler-work-check-2",
                },
            )
        assert (await store.get(WorkItem, item_id)).status == "review"

    (await scenario())

    long_description = "🔎" * 20_000
    long_item = await service.create(
        project.id,
        WorkCreate(title="Large Unicode description", description=long_description),
        actor_id="operator",
    )
    chunks = []
    offset = 0
    while True:
        detail = await work.work_item(
            project.id, {"item_id": long_item.id, "description_offset": offset}
        )
        assert model_result_bytes(detail) <= MAX_EXCERPT_BYTES
        chunks.append(detail["item"]["description"])
        offset = detail["next_description_offset"]
        if offset is None:
            break
    assert "".join(chunks) == long_description


async def test_butler_controls_work_agent_access_and_reads_complete_check_in_history(
    tmp_path,
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    service = WorkService(store)
    item = await service.create(
        project.id, WorkCreate(title="History"), actor_id="operator"
    )
    other_item = await service.create(
        other.id, WorkCreate(title="Private"), actor_id="operator"
    )
    long_summary = "🔎" * 4_000
    long_next_step = "🧭" * 2_000
    long_blocker = "⛔" * 2_000
    saved = [
        (
            await store.create(
                WorkUpdate(
                    engagement_id=project.id,
                    item_id=item.id,
                    summary=long_summary if index == 0 else f"Check-in {index}",
                    next_step=long_next_step if index == 0 else None,
                    blocker=long_blocker if index == 0 else None,
                    status="in_progress",
                    actor_kind="operator",
                    actor_id="seed",
                )
            )
        )
        for index in range(205)
    ]
    private = await store.create(
        WorkUpdate(
            engagement_id=other.id,
            item_id=other_item.id,
            summary="Private check-in",
            status="ready",
            actor_kind="operator",
            actor_id="seed",
        )
    )
    work = app.state.control_assistant_work
    for operation in (
        "work_setting",
        "set_work_setting",
        "work_updates",
        "work_update",
    ):
        assert (await work.catalog(project.id, f"nebula.work.{operation}"))[
            "name"
        ] == f"nebula.work.{operation}"

    async def invoke(operation, arguments):
        return await dispatch_work_tool(
            work,
            project.id,
            "nebula.work.manage",
            {"operation": f"nebula.work.{operation}", "arguments": arguments},
        )

    async def scenario():
        setting = await invoke("work_setting", {})
        assert setting["enabled"] is True
        with pytest.raises(ValueError, match="project Work setting changed"):
            await invoke(
                "set_work_setting",
                {"enabled": False, "expected_revision": setting["revision"] + 1},
            )
        assert (await store.get(Engagement, project.id)).work_enabled is True
        disabled = await invoke(
            "set_work_setting",
            {"enabled": False, "expected_revision": setting["revision"]},
        )
        assert disabled["saved"] is True
        assert disabled["enabled"] is False
        assert (await store.get(Engagement, project.id)).revision == disabled[
            "revision"
        ]
        with pytest.raises(ValueError, match="project Work setting changed"):
            await invoke(
                "set_work_setting",
                {"enabled": False, "expected_revision": setting["revision"]},
            )
        with pytest.raises(ValueError, match="invalid Work item arguments"):
            await invoke(
                "set_work_setting",
                {"enabled": "false", "expected_revision": disabled["revision"]},
            )
        assert (await service.get(project.id, item.id)).id == item.id

        ids = []
        offset = 0
        while True:
            page = await invoke("work_updates", {"item_id": item.id, "offset": offset})
            assert model_result_bytes(page) <= MAX_EXCERPT_BYTES
            ids.extend(update["id"] for update in page["updates"])
            next_offset = page["next_offset"]
            if next_offset is None:
                break
            assert next_offset > offset
            offset = next_offset
        assert len(ids) == 205
        assert set(ids) == {update.id for update in saved}
        with pytest.raises(NotFoundError):
            await invoke("work_updates", {"item_id": other_item.id})
        with pytest.raises(NotFoundError):
            await invoke("work_update", {"item_id": item.id, "update_id": private.id})
        with pytest.raises(NotFoundError):
            await invoke(
                "work_update", {"item_id": other_item.id, "update_id": saved[0].id}
            )
        for field, expected in (
            ("summary", long_summary),
            ("next_step", long_next_step),
            ("blocker", long_blocker),
        ):
            chunks = []
            offset = 0
            while True:
                detail = await invoke(
                    "work_update",
                    {
                        "item_id": item.id,
                        "update_id": saved[0].id,
                        "field": field,
                        "content_offset": offset,
                    },
                )
                assert model_result_bytes(detail) <= MAX_EXCERPT_BYTES
                chunks.append(detail["update"][field])
                offset = detail["next_content_offset"]
                if offset is None:
                    break
            assert "".join(chunks) == expected
        with pytest.raises(ValueError, match="outside this check-in field"):
            await invoke(
                "work_update",
                {"item_id": item.id, "update_id": saved[0].id, "content_offset": 4_001},
            )

    (await scenario())


async def test_chat_follow_up_is_durable_and_project_bound(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    session = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Investigate",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    work = app.state.control_assistant_work

    async def scenario():
        with pytest.raises(ValueError, match="this project's work roster"):
            await dispatch_work_tool(
                work,
                other.id,
                "nebula.work.message_chat",
                {"session_id": session.id, "text": "Continue"},
            )
        queued = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.message_chat",
            {"session_id": session.id, "text": "Check the latest result"},
        )
        assert queued["delivery"] == "queued"
        saved = await work.queue.get(session.id)
        assert saved.items[0]["id"] == queued["item_id"]
        assert (
            saved.items[0]["request"]["messages"][0]["content"]
            == "Check the latest result"
        )
        assert (await work.chat_detail(selected.id, session.id))["queued_follow_ups"][
            0
        ]["status"] == "queued"
        with pytest.raises(ValueError, match="active harness chat"):
            await work.message_chat(
                selected.id,
                {"session_id": session.id, "text": "Interrupt", "delivery": "steer"},
            )

    (await scenario())


async def test_immediate_parent_guidance_starts_idle_turn_without_replaying_paused_queue(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    session = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Main",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    (
        await store.create(
            ChatQueue(
                id="chat-queue-" + session.id,
                engagement_id=project.id,
                session_id=session.id,
                paused=True,
                items=[{"id": "old", "key": "old", "status": "queued"}],
            )
        )
    )
    work = app.state.control_assistant_work
    calls = []

    async def prepare(request):
        calls.append(request.messages[-1].content)
        return SimpleNamespace(turn=SimpleNamespace(id="new-turn"))

    monkeypatch.setattr(work.chat, "prepare_async", prepare)
    monkeypatch.setattr(
        work.chat,
        "start_provider_turn",
        _async(lambda prepared: calls.append(prepared.turn.id)),
    )
    result = await work.message_chat(
        project.id,
        {
            "session_id": session.id,
            "text": "Check the checkpoint",
            "delivery": "immediate",
        },
    )
    assert result == {
        "session_id": session.id,
        "delivery": "started",
        "turn_id": "new-turn",
    }
    assert calls == ["Check the checkpoint", "new-turn"]
    assert (await work.queue.get(session.id)).paused
    assert [item["id"] for item in (await work.queue.get(session.id)).items] == ["old"]


async def test_immediate_harness_guidance_preserves_saved_plan_mcp_and_subagent(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    old_profile = await store.create(
        HarnessProfile(
            name="Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="old-model",
            capabilities=HarnessCapabilities(models=["old-model"], mcp=True),
        )
    )
    grok = await store.create(
        HarnessProfile(
            name="Grok",
            kind=HarnessKind.GROK_ACP,
            executable="/bin/true",
            default_model="grok-model",
            capabilities=HarnessCapabilities(models=["grok-model"], mcp=True),
            # #939 requires a harness given MCP tools to permit project results.
            privacy={"local_only": True, "permits_sensitive_data": True},
        )
    )
    child = await store.create(
        ProviderProfile(
            name="DeepSeek",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["child-model"],
        )
    )
    old_session = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id=old_profile.id,
            model="old-model",
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Research",
            backend=ChatBackend.HARNESS,
            harness_profile_id=old_profile.id,
            harness_session_id=old_session.id,
            model="old-model",
        )
    )
    work = app.state.control_assistant_work
    mcp = await app.state.agent_security_tools.register_profile()
    before = await work.chat_settings(project.id, chat.id)
    saved = await work.set_chat_settings(
        project.id,
        {
            "session_id": chat.id,
            "expected_revision": before["revision"],
            "settings": {
                "backend": "harness",
                "profile_id": grok.id,
                "model": "grok-model",
                "planning_enabled": True,
                "mcp_server_ids": [mcp.id],
                "allow_subagents": True,
                "subagent_provider_id": child.id,
                "subagent_model": "child-model",
            },
        },
    )
    assert saved["settings"]["profile_id"] == grok.id
    prepared = []

    async def prepare_chat(**kwargs):
        prepared.append(kwargs)
        return None, SimpleNamespace(id="chat-turn"), SimpleNamespace(id="harness-turn")

    monkeypatch.setattr(work.harness, "prepare_chat", prepare_chat)
    monkeypatch.setattr(work.harness, "start_chat_turn", _async(lambda _: None))
    result = await work.message_chat(
        project.id,
        {
            "session_id": chat.id,
            "text": "Reload AGENTS.md before resuming",
            "delivery": "immediate",
        },
    )
    assert result["delivery"] == "started"
    assert len(prepared) == 1
    assert prepared[0]["profile_id"] == grok.id
    assert prepared[0]["planning_enabled"] is True
    assert prepared[0]["mcp_server_ids"] == [mcp.id]
    assert prepared[0]["provider_subagent"] == {
        "provider_profile_id": child.id,
        "model": "child-model",
    }


async def test_saved_harness_switch_binds_on_next_message_in_disposable_core(tmp_path):
    async def scenario() -> None:
        store, app, _ = _app(tmp_path)
        adapter = FakeAdapter()
        work = app.state.control_assistant_work
        work.harness.adapter_factory = lambda _: adapter
        # Turns wait for Core startup, which only the app lifespan finishes.
        work.harness.startup_complete.set()
        # Admission must not depend on this machine's own load.
        work.harness.host_load = None
        project = await store.create(Engagement(name="Disposable switch check"))
        old_profile = await store.create(
            HarnessProfile(
                name="Codex fixture",
                kind=HarnessKind.CODEX_APP_SERVER,
                executable="/bin/true",
                default_model="old-model",
                capabilities=HarnessCapabilities(models=["old-model"]),
                privacy={"local_only": True, "permits_sensitive_data": True},
            )
        )
        next_profile = await store.create(
            HarnessProfile(
                name="Grok fixture",
                kind=HarnessKind.GROK_ACP,
                executable="/bin/true",
                default_model="next-model",
                capabilities=HarnessCapabilities(models=["next-model"]),
                privacy={"local_only": True, "permits_sensitive_data": True},
            )
        )
        old_harness = await store.create(
            HarnessSession(
                engagement_id=project.id,
                harness_profile_id=old_profile.id,
                model="old-model",
            )
        )
        chat = await store.create(
            ChatSession(
                engagement_id=project.id,
                title="Disposable chat",
                backend=ChatBackend.HARNESS,
                harness_profile_id=old_profile.id,
                harness_session_id=old_harness.id,
                model="old-model",
            )
        )
        before = await work.chat_settings(project.id, chat.id)
        saved = await work.set_chat_settings(
            project.id,
            {
                "session_id": chat.id,
                "expected_revision": before["revision"],
                "settings": {
                    "backend": "harness",
                    "profile_id": next_profile.id,
                    "model": "next-model",
                },
            },
        )
        assert saved["settings"]["profile_id"] == next_profile.id
        # 7c1db8e binds an idle chat's saved harness switch at save time with a
        # fresh harness session; the next message runs in that session.
        switched = await store.get(ChatSession, chat.id)
        assert switched.harness_session_id != old_harness.id
        sent = await work.message_chat(
            project.id,
            {"session_id": chat.id, "text": "Continue here", "delivery": "immediate"},
        )
        assert sent["delivery"] == "started"
        rebound = await store.get(ChatSession, chat.id)
        assert rebound.id == chat.id
        assert rebound.harness_session_id == switched.harness_session_id
        assert rebound.harness_profile_id == next_profile.id
        assert rebound.model == "next-model"
        assert (await store.get(ChatTurn, sent["turn_id"])).session_id == chat.id
        for _ in range(300):
            if (
                await store.get(ChatTurn, sent["turn_id"])
            ).status == ChatTurnStatus.COMPLETE:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("disposable harness turn did not complete")
        assert adapter.connections[0].request.profile.id == next_profile.id
        await work.harness.shutdown()

    (await scenario())


async def test_immediate_guidance_steers_active_harness_and_holds_active_provider(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    harness = await store.create(
        HarnessProfile(
            name="Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
        )
    )
    harness_session = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id=harness.id,
            model="model-a",
        )
    )
    session = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Main",
            backend=ChatBackend.HARNESS,
            harness_profile_id=harness.id,
            harness_session_id=harness_session.id,
            model="model-a",
        )
    )
    harness_turn = await store.create(
        HarnessTurn(
            engagement_id=project.id,
            harness_session_id=harness_session.id,
            origin=HarnessTurnOrigin.CHAT,
            chat_session_id=session.id,
            chat_turn_id="turn",
            prompt="Check evidence",
        )
    )
    work = app.state.control_assistant_work
    monkeypatch.setattr(
        work.chat,
        "pending_turn",
        _async(lambda _: SimpleNamespace(id="turn", harness_turn_id=harness_turn.id)),
    )
    seen = []

    async def steer(turn_id, text, **kwargs):
        seen.append((turn_id, text, kwargs["title"]))

    monkeypatch.setattr(work.harness, "steer_turn", steer)
    steered = await work.message_chat(
        project.id,
        {
            "session_id": session.id,
            "text": "Focus on saved evidence",
            "delivery": "immediate",
        },
    )
    assert steered["delivery"] == "steered" and steered["turn_id"] == "turn"
    assert seen == [(harness_turn.id, "Focus on saved evidence", "Butler guidance")]
    assert (await work.queue.get(session.id)).items == []

    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    provider_session = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Provider",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    held = await work.message_chat(
        project.id,
        {
            "session_id": provider_session.id,
            "text": "Check evidence",
            "delivery": "immediate",
        },
    )
    assert held["delivery"] == "held" and held["reason"] == "active_turn_cannot_steer"
    assert (await work.queue.get(provider_session.id)).items == []


async def test_immediate_guidance_holds_busy_grok_without_attempting_steer_or_queue(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    profile = await store.create(
        HarnessProfile(
            name="Grok",
            kind=HarnessKind.GROK_ACP,
            executable="/bin/true",
        )
    )
    harness_session = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id=profile.id,
            model="grok-model",
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Research",
            backend=ChatBackend.HARNESS,
            harness_profile_id=profile.id,
            harness_session_id=harness_session.id,
            model="grok-model",
        )
    )
    harness_turn = await store.create(
        HarnessTurn(
            engagement_id=project.id,
            harness_session_id=harness_session.id,
            origin=HarnessTurnOrigin.CHAT,
            chat_session_id=chat.id,
            chat_turn_id="chat-turn",
            prompt="Read the current goal",
        )
    )
    work = app.state.control_assistant_work
    monkeypatch.setattr(
        work.chat,
        "pending_turn",
        _async(
            lambda _: SimpleNamespace(id="chat-turn", harness_turn_id=harness_turn.id)
        ),
    )

    async def unexpected_steer(*args, **kwargs):
        raise AssertionError("Grok must not receive a live steer")

    monkeypatch.setattr(work.harness, "steer_turn", unexpected_steer)
    for delivery in ("immediate", "steer"):
        held = await work.message_chat(
            project.id,
            {
                "session_id": chat.id,
                "text": "Reload AGENTS.md",
                "delivery": delivery,
            },
        )
        assert held == {
            "session_id": chat.id,
            "delivery": "held",
            "reason": "active_turn_cannot_steer",
            "turn_id": "chat-turn",
        }
    assert (await work.queue.get(chat.id)).items == []
    assert (await store.find_entities(ChatMessage, {"session_id": chat.id})) == []


async def test_start_chat_saves_a_separate_turn_for_core_owned_work(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    (
        await store.create(
            ProviderProfile(
                name="Local",
                provider_type="ollama",
                is_local=True,
                model_allowlist=["model-a"],
            )
        )
    )
    work = app.state.control_assistant_work

    class InertProvider(ModelProvider):
        def __init__(self, profile_id):
            super().__init__(
                ProviderConfig(
                    id=profile_id,
                    kind=ProviderKind.OPENAI_COMPATIBLE,
                    base_url="http://127.0.0.1:1/v1",
                    default_model="model-a",
                    model_allowlist=["model-a"],
                    local=True,
                    capabilities=ModelCapabilities(streaming=True),
                )
            )

        async def complete(self, request: ModelRequest) -> ModelResponse:
            raise AssertionError("This test prepares work; no provider request is made")

        async def health(self) -> ProviderHealth:
            return ProviderHealth(
                provider_id=self.config.id, healthy=True, models=["model-a"]
            )

    monkeypatch.setattr(
        work.chat, "provider_factory", lambda profile: InertProvider(profile.id)
    )
    starts = []
    monkeypatch.setattr(
        work.chat,
        "start_provider_turn",
        _async(lambda prepared: starts.append(prepared.turn.id)),
    )

    async def scenario():
        result = await work.start_chat(
            project.id, {"prompt": "Investigate the project state"}
        )
        assert result["status"] == "queued"
        assert result["url"].endswith(f"session={result['session_id']}")
        assert starts == [result["turn_id"]]
        saved = await store.get(ChatSession, result["session_id"])
        assert saved.engagement_id == project.id
        assert saved.metadata.get("control_assistant") is not True
        assert saved.metadata["butler_initiated"] is True
        assert (await work.chat_detail(project.id, saved.id))["pending_turn"][
            "id"
        ] == result["turn_id"]

    (await scenario())


async def test_start_remote_harness_chat_keeps_peer_messaging_off(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    profile = await store.create(
        HarnessProfile(
            name="Remote Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="model-a",
            capabilities=HarnessCapabilities(models=["model-a"], mcp=True),
            privacy={"local_only": False, "permits_sensitive_data": True},
        )
    )
    work = app.state.control_assistant_work
    started = []
    monkeypatch.setattr(
        work.harness, "start_chat_turn", _async(lambda turn_id: started.append(turn_id))
    )

    async def scenario():
        result = await work.start_chat(
            project.id,
            {
                "backend": "harness",
                "profile_id": profile.id,
                "prompt": "Reply with one line without tools",
            },
        )
        assert result["backend"] == "harness"
        assert started
        session = await store.get(ChatSession, result["session_id"])
        assert session.metadata.get("allow_agent_messaging") is False
        assert session.metadata.get("control_assistant") is not True
        assert session.metadata["butler_initiated"] is True

    (await scenario())


async def test_mission_start_uses_existing_core_route_and_reads_back(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    (
        await store.create(
            ProviderProfile(
                name="Local",
                provider_type="ollama",
                is_local=True,
                model_allowlist=["model-a"],
            )
        )
    )
    calls = []

    async def start_mission(**kwargs):
        calls.append(kwargs)
        return await store.create(
            AgentRun(
                engagement_id=kwargs["engagement_id"],
                objective=kwargs["objective"],
                metadata={"name": kwargs["name"]},
            )
        )

    monkeypatch.setattr(app.state.mission_service, "start_mission", start_mission)
    work = app.state.control_assistant_work

    async def scenario():
        result = await work.start_mission(
            selected.id, {"name": "Survey", "objective": "Inspect the saved project"}
        )
        assert result["status"] == "queued"
        assert result["run_id"]
        assert result["url"].endswith(f"mission={result['run_id']}")
        assert calls[0]["engagement_id"] == selected.id
        assert calls[0]["tool_names"] == []
        assert (await work.mission_detail(selected.id, result["run_id"]))[
            "name"
        ] == "Survey"

    (await scenario())


async def test_butler_discovers_project_browser_and_starts_scoped_mission(
    tmp_path, monkeypatch
):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    scope = await store.create(
        ScopePolicy(engagement_id=selected.id, allowed_domains=["example.test"])
    )
    (
        await store.update(
            Engagement,
            selected.id,
            {"scope_policy_id": scope.id},
            expected_revision=selected.revision,
        )
    )
    (
        await store.create(
            ProviderProfile(
                name="Local",
                provider_type="ollama",
                is_local=True,
                model_allowlist=["model-a"],
            )
        )
    )
    identity = await store.create(
        BrowserIdentity(engagement_id=selected.id, name="Research")
    )
    session = await store.create(
        BrowserSession(
            engagement_id=selected.id,
            identity_id=identity.id,
            name="Security browser",
            runtime_kind="agent_security",
        )
    )
    foreign_identity = await store.create(
        BrowserIdentity(engagement_id=other.id, name="Other identity")
    )
    foreign = await store.create(
        BrowserSession(
            engagement_id=other.id,
            identity_id=foreign_identity.id,
            name="Other browser",
            runtime_kind="agent_security",
        )
    )
    started = []

    async def start_mission(**kwargs):
        started.append(kwargs)
        saved_autonomy = kwargs["browser_autonomy"].model_dump(mode="json")
        if kwargs["name"] == "Mismatched lease":
            saved_autonomy["allowed_risk_classes"] = ["passive", "network_action"]
        return await store.create(
            AgentRun(
                engagement_id=kwargs["engagement_id"],
                objective=kwargs["objective"],
                metadata={
                    "name": kwargs["name"],
                    "browser_autonomy": saved_autonomy,
                },
            )
        )

    monkeypatch.setattr(app.state.mission_service, "start_mission", start_mission)
    work = app.state.control_assistant_work
    mission_requests = []
    original_request = work._request

    async def tracked_request(*args, **kwargs):
        mission_requests.append(args)
        return await original_request(*args, **kwargs)

    monkeypatch.setattr(work, "_request", tracked_request)
    request = {
        "name": "Bounded survey",
        "objective": "Inspect this test host",
        "browser_autonomy": {
            "session_id": session.id,
            "targets": ["https://example.test/"],
            "allowed_risk_classes": ["passive"],
            "duration_seconds": 60,
            "max_commands": 4,
            "max_requests": 10,
            "max_body_bytes": 4096,
        },
    }

    async def scenario():
        schema = START_MISSION_SCHEMA["properties"]["browser_autonomy"]
        assert set(schema["required"]) == set(request["browser_autonomy"])
        assert schema["properties"]["allowed_risk_classes"]["minItems"] == 1
        assert schema["properties"]["allowed_risk_classes"]["items"]["enum"] == [
            "passive"
        ]
        assert schema["properties"]["credential_refs"]["maxItems"] == 0
        assert (
            "local_read"
            not in schema["properties"]["allowed_risk_classes"]["items"]["enum"]
        )
        for missing in schema["required"]:
            invalid = {
                **request,
                "browser_autonomy": {
                    key: value
                    for key, value in request["browser_autonomy"].items()
                    if key != missing
                },
            }
            with pytest.raises(ValueError, match="requires explicit"):
                await work.start_mission(selected.id, invalid)
        for risks in (
            [],
            ["local_read"],
            ["network_action"],
            ["credential_use"],
            ["exploitation"],
            ["persistence"],
            ["destructive"],
            ["scope_change"],
            ["passive", "network_action"],
        ):
            invalid = {
                **request,
                "browser_autonomy": {
                    **request["browser_autonomy"],
                    "allowed_risk_classes": risks,
                },
            }
            with pytest.raises(ValueError, match="risk class"):
                await work.start_mission(selected.id, invalid)
        assert mission_requests == []
        assert started == []
        with pytest.raises(ValueError, match="credential grants"):
            await work.start_mission(
                selected.id,
                {
                    **request,
                    "browser_autonomy": {
                        **request["browser_autonomy"],
                        "credential_refs": ["session:unavailable-fixture"],
                    },
                },
            )
        assert mission_requests == []
        assert started == []
        descriptor = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.catalog",
            {"operation": "nebula.work.browser_sessions"},
        )
        assert descriptor["read_only"] is True
        assert await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.manage",
            {"operation": "nebula.work.browser_sessions", "arguments": {}},
        ) == (await work.browser_sessions(selected.id))
        listed = await work.browser_sessions(selected.id)
        assert [item["id"] for item in listed["sessions"]] == [session.id]
        assert listed["sessions"][0]["eligible_for_autonomy"] is True
        result = await work.start_mission(selected.id, request)
        assert result["browser_session_id"] == session.id
        assert result["status"] == "queued"
        assert (await work.mission_detail(selected.id, result["run_id"]))[
            "browser_session_id"
        ] == session.id
        assert started[0]["browser_autonomy"].targets == ["https://example.test/"]
        assert started[0]["browser_autonomy"].model_dump(mode="json") == {
            **request["browser_autonomy"],
            "credential_refs": [],
        }
        with pytest.raises(ValueError, match="outside the selected project"):
            await work.start_mission(
                selected.id,
                {
                    **request,
                    "browser_autonomy": {
                        **request["browser_autonomy"],
                        "session_id": foreign.id,
                    },
                },
            )
        with pytest.raises(ValueError, match="Core rejected.*409"):
            await work.start_mission(
                selected.id,
                {
                    **request,
                    "browser_autonomy": {
                        **request["browser_autonomy"],
                        "targets": ["https://outside.test/"],
                    },
                },
            )
        assert len(started) == 1
        with pytest.raises(ValueError, match="without the requested browser lease"):
            await work.start_mission(
                selected.id, {**request, "name": "Mismatched lease"}
            )
        (await store.delete(BrowserIdentity, identity.id))
        stale = (await work.browser_sessions(selected.id))["sessions"][0]
        assert stale["id"] == session.id
        assert stale["eligible_for_autonomy"] is False

    (await scenario())


async def test_selected_harness_chat_can_be_steered_and_stopped(tmp_path, monkeypatch):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        HarnessProfile(
            name="Codex", kind=HarnessKind.CODEX_APP_SERVER, executable="/bin/true"
        )
    )
    harness_session = await store.create(
        HarnessSession(
            engagement_id=selected.id,
            harness_profile_id=profile.id,
            model="model-a",
        )
    )
    session = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Running chat",
            backend=ChatBackend.HARNESS,
            harness_profile_id=profile.id,
            harness_session_id=harness_session.id,
            model="model-a",
        )
    )
    harness_turn = await store.create(
        HarnessTurn(
            engagement_id=selected.id,
            harness_session_id=harness_session.id,
            origin=HarnessTurnOrigin.CHAT,
            chat_session_id=session.id,
            chat_turn_id="chat-turn",
            prompt="Check status",
        )
    )
    work = app.state.control_assistant_work
    active = [SimpleNamespace(id="chat-turn", harness_turn_id=harness_turn.id)]
    calls = []
    monkeypatch.setattr(
        work.chat, "pending_turn", _async(lambda _id: active[0] if active else None)
    )

    async def steer(turn_id, text, *, actor_id):
        calls.append(("steer", turn_id, text, actor_id))

    async def cancel(turn_id, *, reason):
        calls.append(("stop", turn_id, reason))
        active.clear()

    monkeypatch.setattr(work.harness, "steer_turn", steer)
    monkeypatch.setattr(work.harness, "cancel_turn", cancel)

    async def scenario():
        with pytest.raises(ValueError, match="this project's work roster"):
            await work.message_chat(
                other.id,
                {"session_id": session.id, "text": "Pause", "delivery": "steer"},
            )
        guided = await work.message_chat(
            selected.id,
            {
                "session_id": session.id,
                "text": "Check only the summary",
                "delivery": "steer",
            },
        )
        assert guided == {
            "session_id": session.id,
            "delivery": "steered",
            "turn_id": "chat-turn",
        }
        assert calls[0] == (
            "steer",
            harness_turn.id,
            "Check only the summary",
            "control-assistant",
        )
        stopped = await work.stop_chat(selected.id, session.id)
        assert stopped["stopped"] is True
        assert calls[1][:2] == ("stop", harness_turn.id)

    (await scenario())


async def test_mission_interrupt_uses_core_route_and_rejects_foreign_target(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    run = await store.create(
        AgentRun(
            engagement_id=selected.id,
            objective="Inspect synthetic data",
            metadata={"origin": "api"},
        )
    )
    work = app.state.control_assistant_work

    async def scenario():
        with pytest.raises(ValueError, match="this project's work roster"):
            await work.stop_mission(other.id, run.id)
        with pytest.raises(ValueError, match="active harness missions only"):
            await work.steer_mission(
                selected.id, {"run_id": run.id, "text": "Focus on summary"}
            )
        stopped = await work.stop_mission(selected.id, run.id)
        assert stopped["run_id"] == run.id
        assert stopped["stopped"] is True
        assert (await work.mission_detail(selected.id, run.id))["status"] == "cancelled"

    (await scenario())


async def test_chat_settings_are_project_bound_revision_guarded_and_used_by_next_message(
    tmp_path,
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Research",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    work = app.state.control_assistant_work
    before = await work.chat_settings(project.id, chat.id)
    assert before["revision"] == chat.revision
    assert before["settings"]["model"] == "model-a"
    with pytest.raises(ValueError, match="work roster"):
        (await work.chat_settings(other.id, chat.id))
    with pytest.raises(ValueError, match="conversation changed"):
        (
            await work.set_chat_settings(
                project.id,
                {
                    "session_id": chat.id,
                    "expected_revision": chat.revision + 1,
                    "settings": {"reasoning_effort": "high"},
                },
            )
        )
    changed = await work.set_chat_settings(
        project.id,
        {
            "session_id": chat.id,
            "expected_revision": chat.revision,
            "settings": {
                "reasoning_effort": "high",
                "include_knowledge": False,
                "allow_agent_messaging": True,
            },
        },
    )
    assert changed["revision"] > chat.revision
    assert changed["settings"]["reasoning_effort"] == "high"
    assert (await store.get(ChatSession, chat.id)).metadata["assistant_config"][
        "include_knowledge"
    ] is False

    async def queue_next():
        await work.message_chat(
            project.id,
            {"session_id": chat.id, "text": "Continue with the new settings"},
        )

    (await queue_next())
    request = (await work.queue.get(chat.id)).items[0]["request"]
    assert request["reasoning_effort"] == "high"
    assert request["include_knowledge"] is False
    assert request["allow_agent_messaging"] is True


async def test_butler_can_discover_and_attach_browser_mcp_before_retrying_main_agent(
    tmp_path,
):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        HarnessProfile(
            name="Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="model-a",
            capabilities=HarnessCapabilities(models=["model-a"]),
            # #939 requires a harness given MCP tools to permit project results.
            privacy={"local_only": True, "permits_sensitive_data": True},
        )
    )
    harness = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id=profile.id,
            model="model-a",
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Research",
            backend=ChatBackend.HARNESS,
            harness_profile_id=profile.id,
            harness_session_id=harness.id,
            model="model-a",
        )
    )
    security = await app.state.agent_security_tools.register_profile()
    work = app.state.control_assistant_work
    before = await work.chat_settings(project.id, chat.id)
    offered = next(
        item for item in before["available"]["mcp_servers"] if item["id"] == security.id
    )
    assert "Headless Project security testing" in offered["description"]
    assert {tool["name"] for tool in offered["tool_details"]} >= {
        "navigate",
        "status",
    }
    assert offered["tools"] >= 2
    assert (
        "does not attach an MCP browser"
        in (
            (await work.catalog(project.id, "nebula.work.chat_settings"))["description"]
        )
    )
    assert (
        "does not rebind a harness chat to a provider"
        in (
            (await work.catalog(project.id, "nebula.work.set_chat_settings"))[
                "description"
            ]
        )
    )
    with pytest.raises(ValueError, match="work roster"):
        (await work.chat_settings(other.id, chat.id))

    saved = await work.set_chat_settings(
        project.id,
        {
            "session_id": chat.id,
            "expected_revision": before["revision"],
            "settings": {"mcp_server_ids": [security.id]},
        },
    )
    assert saved["settings"]["mcp_server_ids"] == [security.id]
    assert saved["settings"]["tools_enabled"] is False
    queued = await work.message_chat(
        project.id,
        {"session_id": chat.id, "text": "Use the browser tool to find the result"},
    )
    assert queued["delivery"] == "queued"
    item = (await work.queue.get(chat.id)).items[0]
    assert item["request"]["mcp_server_ids"] == [security.id]
    assert item["follows_chat_settings"] is True
    pending = await work.await_chat_result(
        project.id,
        {
            "session_id": chat.id,
            "item_id": queued["item_id"],
            "timeout_seconds": 0,
        },
    )
    assert pending["result"] == "still in progress"
    assert "saved_reply" not in pending
    queue = await work.queue.get(chat.id)
    (
        await store.update(
            ChatQueue,
            queue.id,
            {
                "items": [
                    {
                        **queue.items[0],
                        "status": "complete",
                        "turn_id": "retry-turn",
                        "harness_turn_id": "harness-retry-turn",
                    }
                ]
            },
            expected_revision=queue.revision,
        )
    )
    (
        await store.create(
            ChatMessage(
                engagement_id=project.id,
                session_id=chat.id,
                sequence=1,
                role=ChatRole.ASSISTANT,
                content="The search found a result with a source.",
                metadata={"harness_turn_id": "harness-retry-turn"},
            )
        )
    )
    completed = await work.await_chat_result(
        project.id,
        {
            "session_id": chat.id,
            "item_id": queued["item_id"],
            "timeout_seconds": 0,
        },
    )
    assert completed["queue_status"] == "complete"
    assert completed["saved_reply"] == "The search found a result with a source."
    with pytest.raises(ValueError, match="work roster"):
        (
            await work.await_chat_result(
                other.id,
                {
                    "session_id": chat.id,
                    "item_id": queued["item_id"],
                    "timeout_seconds": 0,
                },
            )
        )


async def test_await_chat_result_reads_exact_immediate_turn_reply(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    other = await store.create(Engagement(name="Other"))
    profile = await store.create(
        ProviderProfile(name="Local", provider_type="ollama", is_local=True)
    )
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Research agent",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    turn = await store.create(
        ChatTurn(
            engagement_id=project.id,
            session_id=chat.id,
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    work = app.state.control_assistant_work
    advertised = await work.catalog(project.id, "nebula.work.await_chat_result")
    assert "turn_id" in advertised["parameters"]["properties"]
    assert {"required": ["turn_id"]} in advertised["parameters"]["oneOf"]
    target = {"session_id": chat.id, "turn_id": turn.id, "timeout_seconds": 0}
    pending = await work.await_chat_result(project.id, target)
    assert pending["turn_status"] == "routing"
    assert "saved_reply" not in pending

    (
        await store.create(
            ChatMessage(
                engagement_id=project.id,
                session_id=chat.id,
                sequence=1,
                role=ChatRole.ASSISTANT,
                content="What evidence is still missing?",
                metadata={"chat_turn_id": turn.id, "kind": "turn_outcome"},
            )
        )
    )
    (
        await store.create(
            ChatMessage(
                engagement_id=project.id,
                session_id=chat.id,
                sequence=2,
                role=ChatRole.ASSISTANT,
                content="I need access to the saved trace to make progress.",
                metadata={"chat_turn_id": turn.id},
            )
        )
    )
    (
        await store.update(
            ChatTurn,
            turn.id,
            {"status": ChatTurnStatus.COMPLETE},
            expected_revision=turn.revision,
        )
    )
    answer = await work.await_chat_result(project.id, target)
    assert answer["turn_status"] == "complete"
    assert answer["saved_reply"] == "I need access to the saved trace to make progress."
    with pytest.raises(ValueError, match="work roster"):
        (await work.await_chat_result(other.id, target))
    with pytest.raises(ValueError, match="exactly one"):
        (await work.await_chat_result(project.id, {**target, "item_id": "queue-item"}))


async def test_nebula_can_change_its_own_advertised_harness_choices(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    profile = await store.create(
        HarnessProfile(
            name="Codex",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="model-a",
            capabilities=HarnessCapabilities(
                models=["model-a"],
                modes=["plan"],
                model_options=[
                    HarnessModelOptions(
                        model="model-a",
                        reasoning_efforts=[
                            HarnessRuntimeOption(id="high", label="High")
                        ],
                        service_tiers=[HarnessRuntimeOption(id="fast", label="Fast")],
                        cyber_access_programs=["standard"],
                    )
                ],
            ),
        )
    )
    harness = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id=profile.id,
            model="model-a",
        )
    )
    control = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Nebula assistant",
            backend=ChatBackend.HARNESS,
            harness_profile_id=profile.id,
            harness_session_id=harness.id,
            model="model-a",
            metadata={"control_assistant": True},
        )
    )
    work = app.state.control_assistant_work
    before = await work.chat_settings(project.id, "self")
    assert before["session_id"] == control.id
    assert before["available"]["harness_service_tiers"][0]["id"] == "fast"
    changed = await work.set_chat_settings(
        project.id,
        {
            "session_id": "self",
            "expected_revision": before["revision"],
            "settings": {
                "harness_reasoning_effort": "high",
                "harness_service_tier": "fast",
                "harness_mode": "plan",
                "harness_cyber_access_program": "standard",
            },
        },
    )
    assert changed["settings"]["harness_service_tier"] == "fast"
    assert changed["settings"]["harness_cyber_access_program"] == "standard"
    with pytest.raises(ValueError, match="does not advertise that speed"):
        (
            await work.set_chat_settings(
                project.id,
                {
                    "session_id": "self",
                    "expected_revision": changed["revision"],
                    "settings": {"harness_service_tier": "imaginary"},
                },
            )
        )


async def test_control_tool_scope_bypass_is_limited_to_product_control_names(tmp_path):
    project = Engagement(name="Selected")
    scope = ScopePolicy(engagement_id=project.id, bypass_permissions=False)
    observed = []

    class Recorder:
        async def execute(self, invocation, effective_scope, *, approval=None):
            observed.append((invocation.tool_name, effective_scope.bypass_permissions))
            return None

    broker = _ControlAssistantScopeBroker(Recorder(), {"nebula.work.chat_settings"})

    async def run():
        await broker.execute(
            SimpleNamespace(tool_name="nebula.work.chat_settings"), scope
        )
        await broker.execute(SimpleNamespace(tool_name="mcp.other.change"), scope)

    (await run())
    assert observed == [
        ("nebula.work.chat_settings", True),
        ("mcp.other.change", False),
    ]


async def test_chat_settings_api_reads_back_durable_next_turn_choice(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Research",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    client = TestClient(app)
    url = f"/api/v1/chat-sessions/{chat.id}/assistant-config"
    assert (await client.get(url)).status_code == 401
    headers = {"Authorization": "Bearer test-token"}
    before = await client.get(url, headers=headers)
    assert before.status_code == 200, before.text
    changed = await client.patch(
        url,
        headers=headers,
        json={
            "expected_revision": before.json()["revision"],
            "settings": {"reasoning_effort": "high", "include_knowledge": False},
        },
    )
    assert changed.status_code == 200, changed.text
    after = (await client.get(url, headers=headers)).json()
    assert after["settings"]["reasoning_effort"] == "high"
    assert after["settings"]["include_knowledge"] is False
    stale = await client.patch(
        url,
        headers=headers,
        json={
            "expected_revision": before.json()["revision"],
            "settings": {"reasoning_effort": "low"},
        },
    )
    assert stale.status_code in {400, 409, 422}


async def test_butler_settings_api_saves_advertised_max_effort(tmp_path):
    store, app, _ = _app(tmp_path)
    project = await store.create(Engagement(name="Selected"))
    profile = await store.create(
        HarnessProfile(
            name="Codex fixture",
            kind=HarnessKind.CODEX_APP_SERVER,
            default_model="test-model",
            executable="/bin/true",
            privacy={"local_only": True},
            capabilities=HarnessCapabilities(
                models=["test-model"],
                model_options=[
                    HarnessModelOptions(
                        model="test-model",
                        reasoning_efforts=[
                            HarnessRuntimeOption(id="low", label="Low"),
                            HarnessRuntimeOption(id="max", label="Max"),
                        ],
                    )
                ],
            ),
        )
    )
    harness = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id=profile.id,
            model="test-model",
            metadata={"runtime_options": {"reasoning_effort": "low"}},
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Butler",
            backend=ChatBackend.HARNESS,
            harness_profile_id=profile.id,
            harness_session_id=harness.id,
            model="test-model",
            metadata={"control_assistant": True},
        )
    )
    headers = {"Authorization": "Bearer test-token"}
    url = f"/api/v1/chat-sessions/{chat.id}/assistant-config"
    async with TestClient(app) as client:
        before = await client.get(url, headers=headers)
        assert before.status_code == 200
        assert before.json()["settings"]["harness_reasoning_effort"] == "low"
        concurrent = await client.patch(
            url,
            headers=headers,
            json={
                "expected_revision": before.json()["revision"],
                "settings": {"harness_reasoning_effort": "low"},
            },
        )
        assert concurrent.status_code == 200, concurrent.text
        stale = await client.patch(
            url,
            headers=headers,
            json={
                "expected_revision": before.json()["revision"],
                "settings": {"harness_reasoning_effort": "max"},
            },
        )
        assert stale.status_code in {400, 409, 422}
        changed = await client.patch(
            url,
            headers=headers,
            json={
                "expected_revision": (await client.get(url, headers=headers)).json()[
                    "revision"
                ],
                "settings": {"harness_reasoning_effort": "max"},
            },
        )
        assert changed.status_code == 200, changed.text
        assert (await client.get(url, headers=headers)).json()["settings"][
            "harness_reasoning_effort"
        ] == "max"
    assert (await store.get(HarnessSession, harness.id)).metadata["runtime_options"][
        "reasoning_effort"
    ] == "low"


pytestmark = pytest.mark.anyio


async def test_butler_adds_a_bounded_supervisor_note_to_a_listed_goal(tmp_path):
    store, app, _ = _app(tmp_path)
    selected = await store.create(Engagement(name="Selected"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="ollama",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=selected.id,
            title="Goal chat",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    work = app.state.control_assistant_work

    async def scenario():
        descriptor = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.catalog",
            {"operation": "nebula.work.add_goal_note"},
        )
        assert descriptor["read_only"] is False
        assert "next_step" in descriptor["description"]
        await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.create_goal",
            {
                "session_id": chat.id,
                "objective": "Inspect code",
                "completion_criteria": ["Evidence retained"],
            },
        )
        noted = await dispatch_work_tool(
            work,
            selected.id,
            "nebula.work.add_goal_note",
            {"session_id": chat.id, "text": "Focus on the parser. " + "x" * 900},
        )
        # Nothing runs a draft, so the note applies from its first turn.
        assert noted["delivery"] == "next_turn"
        assert noted["goal"]["supervisor_note_count"] == 1
        note = noted["goal"]["supervisor_notes"][0]
        assert note["id"] == noted["note_id"]
        assert note["author"] == "butler"
        assert len(note["text"]) == 600
        assert "guidance_changes" not in noted["goal"]
        saved = await store.find_entity(ChatGoal, "session_id", chat.id)
        assert saved is not None
        assert saved.supervisor_notes[0].text.startswith("Focus on the parser.")
        with pytest.raises(ValueError, match="blank"):
            await dispatch_work_tool(
                work,
                selected.id,
                "nebula.work.add_goal_note",
                {"session_id": chat.id, "text": "   "},
            )

    (await scenario())
