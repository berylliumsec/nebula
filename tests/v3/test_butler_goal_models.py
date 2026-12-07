"""The operator's Goal models setting drives goal runtime routing."""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import pytest

from nebula.v3 import goal_runtime_routing as routing
from nebula.v3.butler_goal_models import (
    GoalModelsConflict,
    GoalModelsError,
    GoalModelsUpdate,
    apply_saved_goal_models,
    expand_goal_models,
    goal_models_snapshot,
    save_goal_models,
)
from nebula.v3.chat_assistant_config import chat_assistant_config
from nebula.v3.domain import ChatBackend, ChatSession
from tests.v3.test_goal_runtime_routing import (
    BULK_MODEL,
    HARNESS_MODEL,
    _env,
    _evaluate,
    _manual_harness,
    _provider_goal,
    _stage,
    _state,
)

HARNESS = {"backend": "harness", "profile_id": "claude", "model": HARNESS_MODEL}
PROVIDER = {"backend": "provider", "profile_id": "bulk", "model": BULK_MODEL, "effort": "high"}


def _update(revision: int = 0, **rows) -> GoalModelsUpdate:
    return GoalModelsUpdate.model_validate(
        {
            "default": {"main": PROVIDER},
            "stages": [{"stage": "Validation", "main": HARNESS}],
            "expected_revision": revision,
            **rows,
        }
    )


@pytest.fixture(autouse=True)
def _no_environment_policy(monkeypatch):
    monkeypatch.delenv(routing.ENABLED_ENV, raising=False)
    monkeypatch.delenv(routing.CONFIG_ENV, raising=False)


async def test_saved_models_apply_at_check_in_then_goals_follow_their_stage(tmp_path):
    env = await _env(tmp_path)
    try:
        session = await _provider_goal(env)
        await _stage(env, session, "validation")
        await save_goal_models(env.store, tmp_path, _update())
        # Saving alone routes nothing: Butler's next check-in applies it.
        assert await _evaluate(env, session) is None
        view = await goal_models_snapshot(env.store, tmp_path)
        assert view["pending_apply"] is True
        assert [(goal["stage"], goal["when"]) for goal in view["goals"]] == [
            ("Validation", "next_check_in")
        ]

        assert await apply_saved_goal_models(env.store) is not None
        assert await apply_saved_goal_models(env.store) is None
        switched = await env.chat.runtime_switcher.settle(session.id)
        assert switched is not None and switched.backend == ChatBackend.HARNESS
        assert switched.model == HARNESS_MODEL
        config = await chat_assistant_config(env.store, switched)
        assert config["mcp_server_ids"] == ["mcp-docs"]
        assert config["allow_subagents"] is True
        assert config["subagent_harness_profile_id"] == "claude"
        # The next boundary sees it in policy, not changed by hand.
        assert (await _evaluate(env, switched))["outcome"] == "in_policy"
        assert not _state(await env.store.get(ChatSession, session.id)).get("released")
        assert (await goal_models_snapshot(env.store, tmp_path))["goals"] == []
    finally:
        await env.close()


async def test_default_row_routes_unstaged_goals_and_a_hand_change_pins(tmp_path):
    env = await _env(tmp_path)
    try:
        session = await _provider_goal(env)
        await save_goal_models(
            env.store,
            tmp_path,
            _update(default={"main": HARNESS}, stages=[]),
        )
        await apply_saved_goal_models(env.store)
        switched = await env.chat.runtime_switcher.settle(session.id)
        assert switched is not None and switched.backend == ChatBackend.HARNESS
        assert "the default" in _state(switched)["events"][-1]["reason"]

        # A goal on the right model but another effort is brought to the row.
        await save_goal_models(
            env.store,
            tmp_path,
            _update(
                revision=(await goal_models_snapshot(env.store, tmp_path))["revision"],
                default={"main": PROVIDER},
                stages=[],
            ),
        )
        await apply_saved_goal_models(env.store)
        back = await env.chat.runtime_switcher.settle(session.id)
        assert back is not None and back.backend == ChatBackend.PROVIDER
        assert (await chat_assistant_config(env.store, back))["reasoning_effort"] == "high"

        # The operator moves it by hand: it stays pinned there.
        moved = await _manual_harness(env, back)
        assert (await _evaluate(env, moved))["outcome"] == "out_of_policy"
        pinned = await env.store.get(ChatSession, session.id)
        assert _state(pinned)["released"] is True
        assert (await _evaluate(env, pinned))["outcome"] == "released"
        view = await goal_models_snapshot(env.store, tmp_path)
        assert view["counts"]["pinned"] == 1
        assert view["goals"][0]["when"] == "pinned"

        # Unpinning hands it back to the setting.
        result = await routing.route_goal_runtime(
            env.store, session.id, route="auto", reason="Unpin", actor="operator"
        )
        assert result["would_switch"] is True
        assert (await env.store.get(ChatSession, session.id)).backend == ChatBackend.PROVIDER
    finally:
        await env.close()


async def test_rows_are_validated_and_revision_checked(tmp_path):
    env = await _env(tmp_path)
    try:
        with pytest.raises(GoalModelsError, match="does not offer"):
            await save_goal_models(
                env.store,
                tmp_path,
                _update(stages=[{"stage": "Validation", "main": {**HARNESS, "model": "nope"}}]),
            )
        with pytest.raises(GoalModelsError, match="listed twice"):
            await save_goal_models(
                env.store,
                tmp_path,
                _update(
                    stages=[
                        {"stage": "Validation", "main": HARNESS},
                        {"stage": " validation ", "main": PROVIDER},
                    ]
                ),
            )
        await save_goal_models(env.store, tmp_path, _update())
        with pytest.raises(GoalModelsConflict):
            await save_goal_models(env.store, tmp_path, _update())
        view = await goal_models_snapshot(env.store, tmp_path)
        assert [entry["label"] for entry in view["stage_catalog"]] == ["Recon", "Validation"]
    finally:
        await env.close()


async def test_butler_md_template_is_filled_from_applied_rows(tmp_path):
    env = await _env(tmp_path)
    try:
        text = "# Mandate\n\n{{ nebula.goal_models }}\n\nAct."
        assert "No goal models are applied yet" in await expand_goal_models(env.store, text)
        await save_goal_models(env.store, tmp_path, _update())
        await apply_saved_goal_models(env.store)
        filled = await expand_goal_models(env.store, text)
        assert "{{" not in filled
        assert "- Any stage (default, and new goals): Bulk provider / model-a, high effort" in filled
        assert f"- Validation: Claude fixture / {HARNESS_MODEL}" in filled
        assert filled.startswith("# Mandate") and filled.endswith("Act.")
        assert await expand_goal_models(env.store, "No template.") == "No template."
    finally:
        await env.close()
