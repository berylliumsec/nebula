"""A stage that opens as a goal of its own, against a real Core app."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.butler_goal_models import (
    apply_saved_goal_models,
    policy_from_rows,
    render_goal_models_block,
    save_goal_models,
    GoalModelsError,
    GoalModelsUpdate,
    validate_rows,
)
from nebula.v3.butler_independent_review import STAGE_HANDOFFS_KEY
from nebula.v3.butler_stage_handoff import ButlerStageHandoff
from nebula.v3.butler_supervisor_policy import load_policy
from nebula.v3.chat_goals import ChatGoalService, GoalConversationCreate
from nebula.v3.domain import (
    ChatGoal,
    ChatSession,
    Engagement,
    GoalModelRow,
    GoalModelRuntime,
    HarnessCapabilities,
    HarnessKind,
    HarnessModelOptions,
    HarnessProfile,
    HarnessRuntimeOption,
    ProviderProfile,
    WorkItem,
    WorkStage,
)
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_butler_supervisor_powers import _FakeProvider, _env as _policy_env

STRONG = {
    "backend": "harness",
    "profile_id": "one",
    "model": "strong",
    "effort": "high",
}
ROW = {
    "stage": "Build",
    "main": STRONG,
    "alternatives": [{**STRONG, "profile_id": "two"}],
    "subagents": {**STRONG, "effort": "low"},
    "handoff": {
        "entry_check": "The design is shown to work.",
        "completion_criteria": ["The build passes"],
    },
}


async def _setup(tmp_path, verdict, row=ROW):
    store = NebulaStore(tmp_path / "core.db")
    await store.create(
        Engagement(
            id="p1",
            name="Project",
            work_stages=[
                WorkStage(key="design", label="Design"),
                WorkStage(key="build", label="Build"),
            ],
        )
    )
    for profile_id in ("one", "two"):
        await store.create(
            HarnessProfile(
                id=profile_id,
                name=profile_id,
                kind=HarnessKind.CLAUDE_AGENT_SDK,
                executable="/bin/true",
                default_model="strong",
                privacy={"local_only": True, "permits_sensitive_data": True},
                capabilities=HarnessCapabilities(
                    models=["strong"],
                    model_options=[
                        HarnessModelOptions(
                            model="strong",
                            reasoning_efforts=[
                                HarnessRuntimeOption(id=item, label=item)
                                for item in ("low", "high")
                            ],
                        )
                    ],
                    authentication_state="verified",
                    session_state="verified",
                    turn_state="verified",
                ),
            )
        )
    await store.create(
        ProviderProfile(
            id="anthropic-1",
            name="Reviewer",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["claude-opus-5-5", "cheap"],
            capabilities={"streaming": True, "tool_calling": True},
        )
    )
    app = create_app(
        store, auth_token="t", artifact_store=ArtifactStore(tmp_path / "artifacts")
    )
    work = app.state.control_assistant_work
    created = await ChatGoalService(store).create_conversation(
        GoalConversationCreate(
            engagement_id="p1",
            provider_id="anthropic-1",
            model="cheap",
            objective="Design things",
            completion_criteria=["Designs exist"],
            allow_subagents=True,
        )
    )
    item = await store.create(
        WorkItem(
            engagement_id="p1",
            title="Bridge",
            status="in_progress",
            stage="design",
            assignee_session_id=created.session.id,
        )
    )
    await save_goal_models(
        store,
        tmp_path,
        GoalModelsUpdate.model_validate({"stages": [row], "expected_revision": 0}),
    )
    await apply_saved_goal_models(store)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "a.md").write_text("the design holds under load\n")
    env = _policy_env(
        tmp_path,
        NEBULA_BUTLER_REVIEW_PROVIDER_ID="anthropic-1",
        NEBULA_BUTLER_REVIEW_EVIDENCE_ROOTS=str(evidence),
    )
    reviewer = _FakeProvider(json.dumps(verdict))
    starts = []
    real_action = work.goal_action

    async def goal_action(project_id, arguments):
        # The harness here is inert: record the start instead of running it.
        if arguments["action"] == "start":
            starts.append(arguments["session_id"])
            return {}
        return await real_action(project_id, arguments)

    work.goal_action = goal_action
    handoff = ButlerStageHandoff(
        store,
        work,
        "p1",
        policy_loader=lambda: load_policy(env),
        provider_factory=lambda _profile: reviewer,
    )
    arguments = {
        "session_id": created.session.id,
        "item_id": item.id,
        "stage": "build",
        "objective": "Build the bridge",
        "evidence_paths": [str(evidence / "a.md")],
    }
    return SimpleNamespace(
        store=store,
        work=work,
        handoff=handoff,
        reviewer=reviewer,
        starts=starts,
        source=created.session.id,
        item=item.id,
        arguments=arguments,
    )


async def test_confirmed_item_continues_in_one_goal_on_the_rows_models(tmp_path):
    env = await _setup(tmp_path, {"verdict": "ACCEPT", "summary": "it holds"})
    result = await env.handoff.request(env.arguments)
    assert result["opened"] is True and "note_error" not in result
    [request] = env.reviewer.requests
    packet = json.loads(request.messages[0].content)
    assert packet["entry_check"] == "The design is shown to work."
    assert packet["work_item"]["title"] == "Bridge"
    assert "holds under load" in packet["evidence_files"][0]["content"]

    session = await env.store.get(ChatSession, result["session_id"])
    assert (session.harness_profile_id, session.model) == ("one", "strong")
    assert session.metadata["harness_runtime_options"]["reasoning_effort"] == "high"
    assert session.metadata["provider_subagent"]["reasoning_effort"] == "low"
    goal = await ChatGoalService(env.store).get(session.id)
    assert goal.completion_criteria == ["The build passes"]
    assert goal.completion_requires_review and "it holds" in goal.objective
    item = await env.store.get(WorkItem, env.item)
    assert (item.assignee_session_id, item.stage) == (session.id, "build")
    source = await ChatGoalService(env.store).get(env.source)
    assert source.metadata[STAGE_HANDOFFS_KEY][0]["session_id"] == session.id
    assert session.id in source.supervisor_notes[-1].text
    assert env.starts == [session.id]

    # A repeated call joins the goal: no second review, no second goal.
    again = await env.handoff.request(env.arguments)
    assert again["already_exists"] and again["session_id"] == session.id
    assert len(env.reviewer.requests) == 1
    assert len(await env.store.list_entities(ChatGoal, engagement_id="p1")) == 2
    # Nor does it pull back an item the new goal has moved on.
    await env.store.update(
        WorkItem, item.id, {"stage": "design"}, expected_revision=item.revision
    )
    await env.handoff.request(env.arguments)
    assert (await env.store.get(WorkItem, item.id)).stage == "design"


async def test_first_turn_already_has_the_rows_own_subagents(tmp_path):
    cheap = {"backend": "provider", "profile_id": "anthropic-1", "model": "cheap"}
    env = await _setup(
        tmp_path,
        {"verdict": "ACCEPT", "summary": "ok"},
        row={**ROW, "alternatives": [], "subagents": cheap},
    )
    result = await env.handoff.request(env.arguments)
    session = await env.store.get(ChatSession, result["session_id"])
    subagents = session.metadata["provider_subagent"]
    assert session.harness_profile_id == "one"
    assert subagents["provider_profile_id"] == "anthropic-1"
    assert subagents["model"] == "cheap"


async def test_a_retry_finishes_what_an_interrupted_call_left(tmp_path):
    env = await _setup(tmp_path, {"verdict": "ACCEPT", "summary": "it holds"})
    create, move = env.work.create_goal_conversation, env.work.update_work_item

    async def crash(*_args, **_kwargs):
        raise RuntimeError("Core stopped")

    # Cut short before the goal exists, then again before the item moves.
    env.work.create_goal_conversation = crash
    with pytest.raises(RuntimeError):
        await env.handoff.request(env.arguments)
    env.work.create_goal_conversation, env.work.update_work_item = create, crash
    with pytest.raises(RuntimeError):
        await env.handoff.request(env.arguments)
    env.work.update_work_item = move
    result = await env.handoff.request(env.arguments)
    assert result["already_exists"] and result["review"]["summary"] == "it holds"
    assert len(env.reviewer.requests) == 1
    item = await env.store.get(WorkItem, env.item)
    assert item.assignee_session_id == result["session_id"]
    source = await ChatGoalService(env.store).get(env.source)
    [entry] = source.metadata[STAGE_HANDOFFS_KEY]
    assert entry["session_id"] == result["session_id"] and entry["told"]
    assert len(source.supervisor_notes) == 1


async def test_an_item_given_back_needs_a_new_goal_and_a_new_review(tmp_path):
    env = await _setup(tmp_path, {"verdict": "ACCEPT", "summary": "it holds"})
    create = env.work.create_goal_conversation

    async def crash(*_args, **_kwargs):
        raise RuntimeError("Core stopped")

    async def give_back():
        item = await env.store.get(WorkItem, env.item)
        await env.store.update(
            WorkItem,
            item.id,
            {"assignee_session_id": env.source, "stage": "design"},
            expected_revision=item.revision,
        )

    # An approval that opened nothing, then the item opens unproven instead.
    env.work.create_goal_conversation = crash
    with pytest.raises(RuntimeError):
        await env.handoff.request(env.arguments)
    env.work.create_goal_conversation = create
    first = await env.handoff.request({**env.arguments, "unproven_reason": "refused"})
    await give_back()
    with pytest.raises(ValueError, match="still open in conversation"):
        await env.handoff.request(env.arguments)
    item = await env.store.get(WorkItem, env.item)
    assert item.assignee_session_id == env.source

    goal = await ChatGoalService(env.store).get(first["session_id"])
    await env.store.update(
        ChatGoal, goal.id, {"status": "cancelled"}, expected_revision=goal.revision
    )
    second = await env.handoff.request(env.arguments)
    assert second["session_id"] != first["session_id"]
    assert second["review"]["verdict"] == "ACCEPT"
    assert second["unproven_reason"] is None and len(env.reviewer.requests) == 2
    source = await ChatGoalService(env.store).get(env.source)
    assert second["session_id"] in source.supervisor_notes[-1].text


async def test_the_new_goal_keeps_exclusions_and_every_open_point(tmp_path):
    points = [f"point {index} " + "x" * 880 for index in range(8)]
    env = await _setup(
        tmp_path,
        {
            "verdict": "ACCEPT_WITH_RESIDUALS",
            "summary": "s" * 3_000,
            "must_do": points,
        },
    )
    source = await env.store.get(ChatSession, env.source)
    await env.store.update(
        ChatSession,
        source.id,
        {"metadata": {**source.metadata, "excluded_mcp_server_ids": ["m1"]}},
        expected_revision=source.revision,
    )
    result = await env.handoff.request({**env.arguments, "objective": "o" * 6_000})
    session = await env.store.get(ChatSession, result["session_id"])
    assert session.metadata["excluded_mcp_server_ids"] == ["m1"]
    goal = await ChatGoalService(env.store).get(session.id)
    assert all(f"point {index} " in goal.objective for index in range(8))
    assert "a.md" in goal.objective


async def test_concurrent_calls_both_succeed_with_one_goal(tmp_path):
    env = await _setup(tmp_path, {"verdict": "ACCEPT", "summary": "it holds"})
    first, second = await asyncio.gather(
        env.handoff.request(env.arguments), env.handoff.request(env.arguments)
    )
    assert first["session_id"] == second["session_id"]
    assert len(await env.store.list_entities(ChatGoal, engagement_id="p1")) == 2


async def test_an_item_changed_during_the_review_is_not_handed_off(tmp_path):
    env = await _setup(tmp_path, {"verdict": "ACCEPT", "summary": "it holds"})
    complete = env.reviewer.complete

    async def change_then_answer(request):
        item = await env.store.get(WorkItem, env.item)
        await env.store.update(
            WorkItem, item.id, {"title": "Tunnel"}, expected_revision=item.revision
        )
        return await complete(request)

    env.reviewer.complete = change_then_answer
    with pytest.raises(ValueError, match="changed while it was reviewed"):
        await env.handoff.request(env.arguments)
    assert len(await env.store.list_entities(ChatGoal, engagement_id="p1")) == 1


async def test_the_saved_runtime_is_used_exactly(tmp_path):
    env = await _setup(tmp_path, {"verdict": "ACCEPT", "summary": "ok"})
    profile = await env.store.get(HarnessProfile, "one")
    await env.store.update(
        HarnessProfile,
        "one",
        {"kind": HarnessKind.CODEX_APP_SERVER},
        expected_revision=profile.revision,
    )
    main = GoalModelRuntime.model_validate(
        {**STRONG, "cyber_access_program": "daybreakBlue"}
    )
    body = await env.work._goal_conversation_body(
        "p1", {"objective": "x", "completion_criteria": ["y"]}, main=main
    )
    assert (body.model, body.harness_reasoning_effort) == ("strong", "high")
    assert body.harness_cyber_access_program == "daybreakBlue"
    provider = GoalModelRuntime(
        backend="provider", profile_id="anthropic-1", model="cheap", effort="low"
    )
    body = await env.work._goal_conversation_body(
        "p1", {"objective": "x", "completion_criteria": ["y"]}, main=provider
    )
    assert body.reasoning_effort == "low" and not body.reasoning_effort_pinned


async def test_a_subagent_effort_subagents_cannot_run_is_refused(tmp_path):
    env = await _setup(tmp_path, {"verdict": "ACCEPT", "summary": "unused"})
    profile = await env.store.get(HarnessProfile, "one")
    capabilities = profile.capabilities.model_copy(deep=True)
    capabilities.model_options[0].reasoning_efforts.append(
        HarnessRuntimeOption(id="max", label="max")
    )
    await env.store.update(
        HarnessProfile,
        "one",
        {"capabilities": capabilities},
        expected_revision=profile.revision,
    )
    row = {**ROW, "subagents": {**STRONG, "effort": "max"}}
    with pytest.raises(GoalModelsError, match="cannot run at 'max'"):
        await validate_rows(env.store, None, [GoalModelRow.model_validate(row)])


async def test_unconfirmed_item_stays_and_gets_the_must_dos(tmp_path):
    env = await _setup(
        tmp_path,
        {
            "verdict": "NOT_READY",
            "summary": "Do not proceed to Build; STOP: no load test",
            "must_do": ["test load"],
        },
    )
    result = await env.handoff.request(env.arguments)
    assert result["opened"] is False and "note_error" not in result
    item = await env.store.get(WorkItem, env.item)
    assert (item.assignee_session_id, item.stage) == (env.source, "design")
    source = await ChatGoalService(env.store).get(env.source)
    assert "test load" in source.supervisor_notes[-1].text
    assert len(await env.store.list_entities(ChatGoal, engagement_id="p1")) == 1


async def test_refused_work_opens_unproven_and_must_show_the_condition(tmp_path):
    env = await _setup(tmp_path, {"verdict": "ACCEPT", "summary": "unused"})
    result = await env.handoff.request(
        {**env.arguments, "evidence_paths": [], "unproven_reason": "model refused"}
    )
    assert result["opened"] is True and env.reviewer.requests == []
    goal = await ChatGoalService(env.store).get(result["session_id"])
    assert "entry condition is shown" in goal.completion_criteria[0]
    assert "No reviewer confirmed" in goal.objective


async def test_off_by_default(tmp_path):
    env = await _setup(
        tmp_path,
        {"verdict": "ACCEPT", "summary": "unused"},
        row={key: value for key, value in ROW.items() if key != "handoff"},
    )
    with pytest.raises(ValueError, match="does not open goals of its own"):
        await env.handoff.request(env.arguments)
    assert "hand_off_stage" not in await render_goal_models_block(env.store)
    assert env.reviewer.requests == []


def test_subagents_keep_their_effort_and_follow_the_goals_account():
    policy = policy_from_rows(None, [GoalModelRow.model_validate(ROW)])
    subagents = {
        route.main.harness_profile_id: route.subagents for route in policy.routes
    }
    assert {key: value.harness_profile_id for key, value in subagents.items()} == {
        "one": "one",
        "two": "two",
    }
    assert {value.reasoning_effort for value in subagents.values()} == {"low"}
    # Subagents that only follow the main agent are not forced to its effort.
    plain = GoalModelRow.model_validate({"stage": "Build", "main": STRONG})
    assert policy_from_rows(None, [plain]).routes[0].subagents.reasoning_effort is None
