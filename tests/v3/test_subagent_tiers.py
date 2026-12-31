"""Subagent tiers: bulk and deep runtimes per Goal models row, and the bulk check-in."""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

from datetime import datetime, timezone
from pathlib import Path

import pytest

from nebula.v3 import goal_runtime_routing as routing
from nebula.v3.butler_goal_models import (
    GOAL_MODELS_ID,
    GoalModelsUpdate,
    apply_saved_goal_models,
    expand_goal_models,
    goal_models_snapshot,
    save_goal_models,
)
from nebula.v3.butler_monitors import goal_events
from nebula.v3.chat_subagents import SubagentNotStarted
from nebula.v3.domain import (
    ButlerGoalModels,
    ChatSubagent,
    ChatSubagentMessage,
    ChatSubagentMessageDirection,
    ChatSubagentStatus,
    ChatTurn,
    ChatTurnStatus,
    GoalModelRow,
    RiskClass,
    ToolCall,
)
from nebula.v3.tools import ToolCallOrigin, ToolInvocation
from tests.v3.test_chat_subagent_lifecycle import _child, _session, _turn
from tests.v3.test_chat_subagents import RoutedProvider, _setup
from tests.v3.test_goal_runtime_routing import (
    BULK_MODEL,
    HARNESS_MODEL,
    _env,
    _provider_goal,
    _stage,
)

HARNESS = {"backend": "harness", "profile_id": "claude", "model": HARNESS_MODEL}
BULK = {"backend": "provider", "profile_id": "bulk", "model": BULK_MODEL}


@pytest.fixture(autouse=True)
def _no_environment_policy(monkeypatch):
    monkeypatch.delenv(routing.ENABLED_ENV, raising=False)
    monkeypatch.delenv(routing.CONFIG_ENV, raising=False)


async def _save_apply(env, tmp_path, stages, **extra):
    revision = (await goal_models_snapshot(env.store, tmp_path))["revision"]
    await save_goal_models(
        env.store,
        tmp_path,
        GoalModelsUpdate.model_validate(
            {"default": None, "stages": stages, "expected_revision": revision, **extra}
        ),
    )
    await apply_saved_goal_models(env.store)


def test_rows_saved_before_tiers_keep_subagents_as_the_bulk_tier():
    row = GoalModelRow.model_validate({"stage": "Recon", "main": BULK, "subagents": BULK})
    assert row.subagents is not None and row.deep_subagents is None


async def test_deep_tier_follows_the_goal_route_and_a_pin_keeps_it(tmp_path):
    env = await _env(tmp_path)
    try:
        session = await _provider_goal(env)
        await _stage(env, session, "recon")
        await _save_apply(
            env,
            tmp_path,
            [{"stage": "Recon", "main": BULK, "subagents": BULK, "deep_subagents": HARNESS}],
            bulk_check_in_tool_calls=40,
        )
        deep, _source = await routing.deep_subagent_runtime(env.store, session)
        assert deep == {"harness_profile_id": "claude", "model": HARNESS_MODEL}
        view = await goal_models_snapshot(env.store, tmp_path)
        assert view["bulk_check_in_tool_calls"] == 40
        assert "deep subagents Claude fixture" in view["preview"]
        assert "resolve every branch" in await expand_goal_models(
            env.store, "{{nebula.goal_models}}"
        )

        await routing.route_goal_runtime(
            env.store, session.id, route="release", reason="Pin", actor="operator"
        )
        # The operator drops the deep tier: the pinned goal keeps its own.
        await _save_apply(env, tmp_path, [{"stage": "Recon", "main": BULK}])
        pinned = await env.store.get(type(session), session.id)
        deep, source = await routing.deep_subagent_runtime(env.store, pinned)
        assert deep == {"harness_profile_id": "claude", "model": HARNESS_MODEL}
        assert source == "kept by the goal's pin"

        # Unpinned, it follows the row again, which now has no deep tier.
        await routing.route_goal_runtime(
            env.store, session.id, route="auto", reason="Unpin", actor="operator"
        )
        unpinned = await env.store.get(type(session), session.id)
        assert (await routing.deep_subagent_runtime(env.store, unpinned))[0] is None
    finally:
        await env.close()


def _invocation(parent, tmp_path: Path, key: str) -> ToolInvocation:
    return ToolInvocation(
        engagement_id="project",
        run_id=parent.id,
        origin=ToolCallOrigin.CHAT,
        chat_session_id=parent.session_id,
        chat_turn_id=parent.id,
        tool_name="start_subagent",
        workspace=tmp_path,
        idempotency_key=key,
    )


async def test_deep_tier_start_runs_on_the_deep_runtime_or_says_it_used_bulk(tmp_path):
    store, _, _, chat = await _setup(tmp_path, RoutedProvider([], []))
    parent_session = await _session(store)
    parent = await _turn(
        store,
        parent_session,
        status=ChatTurnStatus.ROUTING,
        request_snapshot={"allow_subagents": True},
    )
    captured: list = []

    async def capture(request):
        captured.append(request)
        raise RuntimeError("stop before the provider")

    chat.prepare_async = capture  # type: ignore[method-assign]
    with pytest.raises(Exception, match="tier must be bulk or deep"):
        await chat.subagents.start(
            _invocation(parent, tmp_path, "bad"), task="t", name=None, context=None, tier="max"
        )

    async def deep_tier(_session):
        return {"provider_profile_id": "provider", "model": "model-deep"}, "route recon"

    chat.subagents._deep_tier = deep_tier  # type: ignore[method-assign]
    with pytest.raises(SubagentNotStarted):
        await chat.subagents.start(
            _invocation(parent, tmp_path, "deep"),
            task="Prove the branch.",
            name=None,
            context=None,
            tier="deep",
        )
    assert captured[-1].model == "model-deep"

    record = ChatSubagent(
        engagement_id="project",
        parent_session_id=parent_session.id,
        parent_turn_id=parent.id,
        child_session_id="child",
        provider_profile_id="provider",
        model="model-a",
        name="Proof",
        task="Prove the branch.",
        parent_request={"tier": "deep", "tier_note": "No deep tier applies"},
    )
    output = chat.subagents.start_output(record, harness=False)
    assert (output["tier"], output["tier_note"]) == ("deep", "No deep tier applies")
    await chat.shutdown()


async def test_a_harness_subagent_starts_at_its_max_effort(tmp_path):
    store, _, _, chat = await _setup(tmp_path, RoutedProvider([], []))
    parent = await _turn(
        store,
        await _session(store),
        status=ChatTurnStatus.ROUTING,
        request_snapshot={
            "allow_subagents": True,
            "provider_subagent": {
                "harness_profile_id": "codex",
                "model": "small",
                "reasoning_effort": "max",
            },
        },
    )
    started: list = []

    class Runtime:
        async def create_session(self, **values):
            started.append(values)
            raise RuntimeError("stop before the harness")

    async def allowed(*_args):
        return {}

    chat.subagents.harness_runtime = Runtime()  # type: ignore[assignment]
    chat.subagents.validate_harness_setting = allowed  # type: ignore[method-assign]
    with pytest.raises(Exception):
        await chat.subagents.start(
            _invocation(parent, tmp_path, "max"), task="Map it.", name=None, context=None
        )
    assert (started[0]["model"], started[0]["reasoning_effort"]) == ("small", "max")
    await chat.shutdown()


async def test_bulk_check_in_signals_once_and_never_stops_the_subagent(tmp_path):
    store, _, _, chat = await _setup(tmp_path, RoutedProvider([], []))
    await store.create(ButlerGoalModels(id=GOAL_MODELS_ID, bulk_check_in_tool_calls=3))
    parent_session = await _session(store)
    parent = await _turn(store, parent_session, status=ChatTurnStatus.ROUTING)
    record = await _child(store, parent_session, parent, parent_request={"tier": "bulk"})
    child_turn = await store.get(ChatTurn, record.child_turn_id)

    async def calls(count: int) -> None:
        for _ in range(count):
            await store.create(
                ToolCall(
                    engagement_id="project",
                    run_id=child_turn.id,
                    origin=ToolCallOrigin.CHAT,
                    chat_session_id=record.child_session_id,
                    chat_turn_id=child_turn.id,
                    tool_name="files.read",
                    risk_class=RiskClass.LOCAL_READ,
                )
            )

    await calls(2)
    assert await chat.subagents.check_bulk_progress(child_turn) is None
    # A message to the parent restarts the count.
    await store.create(
        ChatSubagentMessage(
            engagement_id="project",
            subagent_id=record.id,
            parent_session_id=parent_session.id,
            direction=ChatSubagentMessageDirection.TO_PARENT,
            content="Halfway: two binaries mapped.",
        )
    )
    await calls(2)
    assert await chat.subagents.check_bulk_progress(child_turn) is None
    await calls(1)
    signal = await chat.subagents.check_bulk_progress(child_turn)
    assert signal is not None and signal["tool_calls"] == 3
    saved = await store.get(ChatSubagent, record.id)
    assert saved.status == ChatSubagentStatus.RUNNING
    assert saved.parent_request["bulk_check_in"]["child_turn_id"] == child_turn.id
    events = await store.list_operation_events("project")
    assert [event.event_type for event in events].count("chat.subagent.bulk_check_in") == 1
    # Once per round.
    await calls(5)
    assert await chat.subagents.check_bulk_progress(child_turn) is None
    await chat.shutdown()


def test_a_bulk_check_in_wakes_monitors_that_watch_stalls():
    now = datetime.now(timezone.utc)
    before = {"stalled": False}
    signalled = {"stalled": False, "quiet_subagent": ["child:turn"]}
    # A mark saved before the event existed offers nothing by itself.
    assert goal_events(before, {"stalled": False, "quiet_subagent": []}, ["stalled"], reply_interval_minutes=10, now=now)[0] == []
    assert goal_events(
        {**before, "quiet_subagent": []}, signalled, ["stalled"], reply_interval_minutes=10, now=now
    )[0] == ["quiet_subagent"]
    assert goal_events(
        {**before, "quiet_subagent": []}, signalled, ["status"], reply_interval_minutes=10, now=now
    )[0] == []
