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
        assert view["goals"][0]["locked"] is False

        # The operator's own Pin locks it.
        await routing.route_goal_runtime(
            env.store, session.id, route="release", reason="Pin", actor="operator"
        )
        view = await goal_models_snapshot(env.store, tmp_path)
        goal = view["goals"][0]
        assert (goal["when"], goal["locked"], goal["pinned_by"]) == ("locked", True, "operator")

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


BULK_ANY_EFFORT = {"backend": "provider", "profile_id": "bulk", "model": BULK_MODEL}


async def _manual_provider(env, session: ChatSession) -> ChatSession:
    from nebula.v3.chat_assistant_config import (
        ChatAssistantConfigPatch,
        update_chat_assistant_config,
    )

    return await update_chat_assistant_config(
        env.store,
        session,
        ChatAssistantConfigPatch(
            backend=ChatBackend.PROVIDER, profile_id="bulk", model=BULK_MODEL
        ),
        expected_revision=session.revision,
        workspace_resolver=lambda _: env.tmp_path,
    )


async def _save_apply(env, tmp_path, stages):
    revision = (await goal_models_snapshot(env.store, tmp_path))["revision"]
    await save_goal_models(
        env.store,
        tmp_path,
        GoalModelsUpdate.model_validate(
            {"default": None, "stages": stages, "expected_revision": revision}
        ),
    )
    await apply_saved_goal_models(env.store)


async def test_a_stage_with_several_models_leaves_goals_on_any_of_them(tmp_path):
    env = await _env(tmp_path)
    try:
        session = await _provider_goal(env)
        await _stage(env, session, "validation")
        await _save_apply(
            env,
            tmp_path,
            [{"stage": "Validation", "main": HARNESS, "alternatives": [BULK_ANY_EFFORT]}],
        )
        # The goal is on the second listed model: it stays there.
        assert (await _evaluate(env, session))["outcome"] == "in_policy"
        assert (await env.store.get(ChatSession, session.id)).backend == ChatBackend.PROVIDER
        view = await goal_models_snapshot(env.store, tmp_path)
        assert view["goals"] == []
        assert view["stage_catalog"][1]["on_models"] == [
            {"label": f"Bulk provider / {BULK_MODEL}", "goals": 1}
        ]

        # Butler moves it to the first model for quota: still in policy, not pinned.
        moved = await _manual_harness(env, await env.store.get(ChatSession, session.id))
        assert (await _evaluate(env, moved))["outcome"] == "in_policy"
        assert not _state(await env.store.get(ChatSession, session.id)).get("released")

        # A model the stage no longer lists pins the goal ...
        await _save_apply(env, tmp_path, [{"stage": "Validation", "main": HARNESS}])
        off = await _manual_provider(env, await env.store.get(ChatSession, session.id))
        assert (await _evaluate(env, off))["outcome"] == "out_of_policy"
        assert _state(await env.store.get(ChatSession, session.id))["released"] is True
        assert (await _evaluate(env, off))["outcome"] == "released"
        # ... until it is back on a listed model, which unpins it.
        back = await _manual_harness(env, await env.store.get(ChatSession, session.id))
        assert (await _evaluate(env, back))["outcome"] == "in_policy"
        state = _state(await env.store.get(ChatSession, session.id))
        assert not state.get("released") and state["owned"] is True

        # The operator's own pin never lifts by itself.
        await routing.route_goal_runtime(
            env.store, session.id, route="release", reason="Pin", actor="operator"
        )
        assert (await _evaluate(env, back))["outcome"] == "released"
    finally:
        await env.close()


async def test_a_goal_on_none_of_the_listed_models_moves_to_the_first(tmp_path):
    env = await _env(tmp_path)
    try:
        session = await _provider_goal(env)
        await _stage(env, session, "validation")
        await _save_apply(
            env,
            tmp_path,
            [{"stage": "Validation", "main": HARNESS, "alternatives": [HARNESS]}],
        )
    except GoalModelsError as exc:
        assert "listed twice" in str(exc)
    else:
        raise AssertionError("a model listed twice in one row was saved")
    try:
        view = await goal_models_snapshot(env.store, tmp_path)
        await save_goal_models(
            env.store,
            tmp_path,
            GoalModelsUpdate.model_validate(
                {
                    "default": None,
                    "stages": [{"stage": "Validation", "main": HARNESS, "alternatives": [PROVIDER]}],
                    "expected_revision": view["revision"],
                }
            ),
        )
        await apply_saved_goal_models(env.store)
        # The goal's provider effort differs from the listed one: first model.
        switched = await env.chat.runtime_switcher.settle(session.id)
        assert switched is not None and switched.backend == ChatBackend.HARNESS
        filled = await expand_goal_models(env.store, "{{nebula.goal_models}}")
        assert f"- Validation: Claude fixture / {HARNESS_MODEL}, or Bulk provider / {BULK_MODEL}, high effort" in filled
    finally:
        await env.close()


async def test_a_goal_models_switch_confirms_the_compaction_it_needs(tmp_path, monkeypatch):
    from types import SimpleNamespace

    env = await _env(tmp_path)
    try:
        session = await _manual_harness(env, await _provider_goal(env))
        await _stage(env, session, "validation")

        async def too_long(*args, **kwargs):
            return SimpleNamespace(
                compatible=True,
                requires_compaction_confirmation=True,
                confirmation_token="compact-context",
            )

        monkeypatch.setattr(env.chat, "runtime_switch_preflight", too_long)
        # The goal is on a harness; the setting sends every stage to a
        # provider whose window needs the context compacted first.
        await _save_apply(env, tmp_path, [])
        revision = (await goal_models_snapshot(env.store, tmp_path))["revision"]
        await save_goal_models(
            env.store,
            tmp_path,
            GoalModelsUpdate.model_validate(
                {"default": {"main": PROVIDER}, "stages": [], "expected_revision": revision}
            ),
        )
        await apply_saved_goal_models(env.store)
        switched = await env.chat.runtime_switcher.settle(session.id)
        assert switched is not None and switched.backend == ChatBackend.PROVIDER
        assert _state(switched)["status"] in {"routed", "pending"}
        assert not [
            event
            for event in _state(switched)["events"]
            if event["action"] == "switch_failed"
        ]
    finally:
        await env.close()


async def test_a_provider_with_no_allowlist_takes_goal_subagents_too(tmp_path):
    from nebula.v3.domain import ProviderProfile

    env = await _env(tmp_path)
    try:
        provider = await env.store.get(ProviderProfile, "bulk")
        await env.store.update(
            ProviderProfile, "bulk", {"model_allowlist": []}, expected_revision=provider.revision
        )
        session = await _provider_goal(env)
        await save_goal_models(env.store, tmp_path, _update(default={"main": HARNESS}, stages=[]))
        await apply_saved_goal_models(env.store)
        on_harness = await env.chat.runtime_switcher.settle(session.id)
        assert on_harness is not None and on_harness.backend == ChatBackend.HARNESS
        assert (await chat_assistant_config(env.store, on_harness))["allow_subagents"] is True

        # Back to the provider: an empty allowlist allows any model, subagents included.
        revision = (await goal_models_snapshot(env.store, tmp_path))["revision"]
        await save_goal_models(
            env.store, tmp_path, _update(revision=revision, default={"main": PROVIDER}, stages=[])
        )
        await apply_saved_goal_models(env.store)
        back = await env.chat.runtime_switcher.settle(session.id)
        assert back is not None and back.backend == ChatBackend.PROVIDER
        config = await chat_assistant_config(env.store, back)
        assert config["subagent_provider_id"] == "bulk"
        assert config["subagent_model"] == BULK_MODEL
    finally:
        await env.close()


async def test_unpinning_on_a_listed_model_ignores_an_unavailable_first_model(tmp_path):
    from nebula.v3.domain import HarnessProfile

    env = await _env(tmp_path)
    try:
        session = await _provider_goal(env)
        await _stage(env, session, "validation")
        await _save_apply(
            env,
            tmp_path,
            [{"stage": "Validation", "main": HARNESS, "alternatives": [BULK_ANY_EFFORT]}],
        )
        await _evaluate(env, session)
        await routing.route_goal_runtime(
            env.store, session.id, route="release", reason="Pin", actor="operator"
        )
        profile = await env.store.get(HarnessProfile, "claude")
        await env.store.update(
            HarnessProfile, "claude", {"enabled": False}, expected_revision=profile.revision
        )
        result = await routing.route_goal_runtime(
            env.store, session.id, route="auto", reason="Unpin", actor="operator"
        )
        assert result["outcome"] == "in_policy"
        saved = await env.store.get(ChatSession, session.id)
        assert not routing.runtime_pinned(_state(saved))
        assert saved.backend == ChatBackend.PROVIDER
        # A switch still needs the route's runtime.
        await _save_apply(env, tmp_path, [{"stage": "Validation", "main": HARNESS}])
        with pytest.raises(routing.RoutingRefused, match="disabled"):
            await routing.route_goal_runtime(
                env.store, session.id, route="auto", reason="follow", actor="operator"
            )
    finally:
        await env.close()


def _on(profile_id: str) -> dict:
    return {**HARNESS, "profile_id": profile_id}


ACCOUNTS_ROW = {
    "stage": "Validation",
    "main": HARNESS,
    "alternatives": [_on("claude-2"), _on("claude-3")],
}


async def _accounts(env) -> None:
    """Two more Claude accounts beside the fixture's ``claude``."""

    from nebula.v3.domain import HarnessProfile

    first = await env.store.get(HarnessProfile, "claude")
    for name in ("claude-2", "claude-3"):
        await env.store.create(
            HarnessProfile.model_validate(
                {**first.model_dump(exclude={"revision"}), "id": name, "name": name}
            )
        )


async def _fail_turn_state(env, profile_id: str, reason: str) -> None:
    from nebula.v3.domain import HarnessProfile

    profile = await env.store.get(HarnessProfile, profile_id)
    await env.store.update(
        HarnessProfile,
        profile_id,
        {
            "capabilities": profile.capabilities.model_copy(
                update={"turn_state": "failed", "last_turn_failure_reason": reason}
            )
        },
        expected_revision=profile.revision,
    )


async def _claude_window(env, *, remaining: float, resets_in: int) -> None:
    from datetime import timedelta

    from nebula.v3.domain import HarnessQuotaObservation, utc_now

    await env.store.create(
        HarnessQuotaObservation(
            engagement_id="project",
            harness_profile_id="claude",
            window_id="seven_day",
            window_label="Weekly limit",
            source="claude.RateLimitEvent",
            used_percent=100 - remaining,
            remaining_percent=remaining,
            observed_at=utc_now(),
            resets_at=utc_now() + timedelta(minutes=resets_in),
        )
    )


async def test_a_goal_leaves_a_spent_account_for_another_listed_one(tmp_path):
    env = await _env(tmp_path)
    try:
        await _accounts(env)
        session = await _manual_harness(env, await _provider_goal(env))
        await _stage(env, session, "validation")
        await _save_apply(env, tmp_path, [ACCOUNTS_ROW])
        await _evaluate(env, session)
        # Another failure moves nothing.
        await _fail_turn_state(env, "claude", "timeout")
        assert (await _evaluate(env, session))["outcome"] == "in_policy"
        assert (await env.store.get(ChatSession, session.id)).harness_profile_id == "claude"

        await _fail_turn_state(env, "claude", "quota_exhausted")
        await _fail_turn_state(env, "claude-2", "quota_exhausted")
        await env.chat.runtime_switcher.settle(session.id)
        moved = await env.store.get(ChatSession, session.id)
        assert moved.harness_profile_id == "claude-3"
        assert moved.model == HARNESS_MODEL
        assert (await _evaluate(env, moved))["outcome"] == "in_policy"
    finally:
        await env.close()


async def test_unpinning_skips_a_spent_first_account_but_a_pin_stays(tmp_path):
    env = await _env(tmp_path)
    try:
        await _accounts(env)
        session = await _manual_harness(env, await _provider_goal(env))
        await _stage(env, session, "validation")
        await _save_apply(env, tmp_path, [ACCOUNTS_ROW])
        await routing.route_goal_runtime(
            env.store, session.id, route="release", reason="Pin", actor="operator"
        )
        await _fail_turn_state(env, "claude", "quota_exhausted")
        assert (await _evaluate(env, session))["outcome"] == "released"
        assert (await env.store.get(ChatSession, session.id)).harness_profile_id == "claude"
        await routing.route_goal_runtime(
            env.store, session.id, route="auto", reason="Unpin", actor="operator"
        )
        await env.chat.runtime_switcher.settle(session.id)
        moved = await env.store.get(ChatSession, session.id)
        assert moved.harness_profile_id == "claude-2"
        assert not routing.runtime_pinned(_state(moved))
    finally:
        await env.close()


@pytest.mark.parametrize(("resets_in", "spent"), [(60, True), (-1, False)])
async def test_a_spent_account_is_offered_again_after_its_reset(tmp_path, resets_in, spent):
    env = await _env(tmp_path)
    try:
        await _fail_turn_state(env, "claude", "quota_exhausted")
        assert await routing.account_spent(env.store, "claude")
        await _claude_window(env, remaining=0, resets_in=resets_in)
        assert await routing.account_spent(env.store, "claude") is spent
    finally:
        await env.close()


async def test_a_limited_turn_continues_on_each_listed_account_once(tmp_path):
    from nebula.v3.chat_goals import GoalWrite
    from nebula.v3.harnesses import HarnessTurnFailedError

    env = await _env(tmp_path)
    try:
        await _accounts(env)
        session = await _provider_goal(env, mcp=False, step_budget=6)
        await _stage(env, session, "validation")
        session = await _manual_harness(env, session)
        await _save_apply(env, tmp_path, [ACCOUNTS_ROW])
        await _evaluate(env, session)
        for _ in range(3):
            env.adapter.failures.append(
                HarnessTurnFailedError(
                    "Claude AI usage limit reached",
                    vendor_error_info={"subtype": "error", "api_error_status": 429},
                )
            )
        goal = await env.goals.get(session.id)
        await env.goals.write(
            session.id, GoalWrite(expected_revision=goal.revision, action="start")
        )
        assert await env.runtime.dispatch_running_goal(session.id, "Begin validation")
        await env.settled()
        state = _state(await env.store.get(ChatSession, session.id))
        moves = [
            event["new_runtime"]["profile_id"]
            for event in state["events"]
            if event["action"] == "rate_limit_fallback"
        ]
        # Every account once, then it stops: no bounce back to a spent one.
        assert moves == ["claude-2", "claude-3"]
        assert set(state[routing.LIMITED_KEY]) >= {"claude", "claude-2"}
    finally:
        await env.close()


async def test_every_account_on_every_stage_loads_as_a_policy():
    from nebula.v3.butler_goal_models import GoalModelRow, policy_from_rows

    accounts = [_on(f"claude-{index}") for index in range(16)]
    row = {"main": accounts[0], "alternatives": accounts[1:], "fallback": PROVIDER}
    policy = policy_from_rows(
        GoalModelRow.model_validate(row),
        [GoalModelRow.model_validate({**row, "stage": f"Stage {n}"}) for n in range(64)],
    )
    assert len(policy.routes) == 65 * 17


def test_a_listed_model_runs_its_own_subagents_and_the_others_keep_the_rows():
    from nebula.v3.butler_goal_models import GoalModelRow, policy_from_rows

    own = {**_on("codex"), "model": "small", "effort": "max"}
    row = GoalModelRow.model_validate(
        {
            "stage": "Validation",
            "main": _on("claude-1"),
            "alternatives": [{**_on("codex"), "model": "big", "subagents": own}],
            "subagents": {**_on("claude-1"), "model": "bulk"},
            "deep_subagents": {**_on("claude-1"), "model": "deep"},
        }
    )
    first, second = policy_from_rows(None, [row]).routes[-2:]
    assert (first.subagents.model, first.deep_subagents.model) == ("bulk", "deep")
    for tier in (second.subagents, second.deep_subagents):
        assert (tier.harness_profile_id, tier.model, tier.reasoning_effort) == (
            "codex",
            "small",
            "max",
        )
    # Unset is not written: a Core from before the field still reads the row.
    dumped = row.model_dump(mode="json")
    assert "subagents" not in dumped["main"]
    assert GoalModelRow.model_validate(dumped) == row


async def test_max_subagent_effort_is_for_a_harness_only(tmp_path):
    env = await _env(tmp_path)
    try:
        for part in (
            {"subagents": {**PROVIDER, "effort": "max"}},
            {"main": {**HARNESS, "subagents": {**PROVIDER, "effort": "max"}}},
        ):
            with pytest.raises(GoalModelsError, match="effort"):
                await save_goal_models(
                    env.store,
                    tmp_path,
                    _update(stages=[{"stage": "Validation", "main": HARNESS, **part}]),
                )
        own = {**HARNESS, "effort": "max"}
        view = await save_goal_models(
            env.store,
            tmp_path,
            _update(stages=[{"stage": "Validation", "main": {**HARNESS, "subagents": own}}]),
        )
        assert view["stages"][0]["main"]["subagents"]["effort"] == "max"
        assert "(its subagents " in view["preview"]
        # The goal's settings and the subagent it starts take the effort.
        session = await _provider_goal(env)
        await _stage(env, session, "validation")
        await apply_saved_goal_models(env.store)
        moved = await env.chat.runtime_switcher.settle(session.id)
        assert moved is not None
        assert moved.metadata["provider_subagent"]["reasoning_effort"] == "max"
    finally:
        await env.close()
