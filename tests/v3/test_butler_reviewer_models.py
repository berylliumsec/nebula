"""The operator's Independent reviewer setting: several reviewers, tried in order."""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import json
from typing import Any

import pytest

from nebula.v3 import goal_runtime_routing as routing
from nebula.v3.butler_goal_models import expand_goal_models
from nebula.v3.butler_independent_review import REVIEW_KEY
from nebula.v3.butler_reviewer_models import (
    ReviewerModelsConflict,
    ReviewerModelsError,
    ReviewerModelsUpdate,
    goal_stage,
    read_reviewer_models,
    recent_reviews,
    reviewer_models_snapshot,
    reviewers_for_stage,
    save_reviewer_models,
)
from nebula.v3.domain import HarnessKind, HarnessModelOptions, ReviewerRuntime
from nebula.v3.harnesses import HarnessTurnFailedError
from nebula.v3.tools import GuidedToolError
from tests.v3.test_butler_claude_harness import CLAUDE_MODEL
from tests.v3.test_full_access_review import _review
from tests.v3.test_goal_runtime_routing import (
    BULK_MODEL,
    HARNESS_MODEL,
    _env,
    _provider_goal,
    _stage,
)

pytestmark = pytest.mark.anyio

HARNESS = {"backend": "harness", "profile_id": "claude", "model": HARNESS_MODEL}
PROVIDER = {"backend": "provider", "profile_id": "bulk", "model": BULK_MODEL}
SECOND_MODEL = "sonnet"
QUOTA = HarnessTurnFailedError(
    "You've hit your usage limit. Try again later.", reason_code="quota_exhausted"
)


@pytest.fixture(autouse=True)
def _no_environment_policy(monkeypatch):
    monkeypatch.delenv(routing.ENABLED_ENV, raising=False)
    monkeypatch.delenv(routing.CONFIG_ENV, raising=False)


def _listed(tmp_path, runner, stage: str | None = "Validation"):
    service, work, _workspace = _review(tmp_path, runner)
    service.store.harness.capabilities.models = [CLAUDE_MODEL, SECOND_MODEL]
    reviewers = [
        ReviewerRuntime(backend="harness", profile_id="claude-reviewer", model=model)
        for model in (CLAUDE_MODEL, SECOND_MODEL)
    ]

    async def saved(_session) -> tuple[str | None, list[ReviewerRuntime]]:
        return stage, reviewers

    service._saved_reviewers = saved
    return service, work


async def test_a_reviewer_out_of_usage_is_skipped_for_the_next_one(tmp_path):
    calls: list[str] = []

    async def runner(profile, model, prompt, **access) -> str:
        calls.append(model)
        if model == CLAUDE_MODEL:
            raise QUOTA
        return json.dumps({"verdict": "ACCEPT", "summary": "evidence holds"})

    service, work = _listed(tmp_path, runner)
    result = await service.review("s1", ["result.md"])

    assert calls == [CLAUDE_MODEL, SECOND_MODEL]
    record = work.goals.goal.metadata[REVIEW_KEY]
    assert record["verdict"] == "ACCEPT"
    assert record["reviewer_model"] == SECOND_MODEL
    assert record["reviewer_source"] == "settings"
    [skip] = record["skipped_reviewers"]
    assert skip["code"] == "reviewer_quota_exhausted"
    assert skip["reviewer"]["model"] == CLAUDE_MODEL
    assert result["review"]["id"] == record["id"]
    recent = recent_reviews(service._policy_loader().audit_log)
    assert recent["last"]["verdict"] == "ACCEPT"
    assert recent["last"]["stage"] == "Validation"
    assert recent["last"]["reviewer"]["model"] == SECOND_MODEL
    assert [item["code"] for item in recent["last"]["skipped"]] == [
        "reviewer_quota_exhausted"
    ]
    [stats] = recent["stages"]
    assert stats["reviews"] == 1 and stats["skipped"] == 1


async def test_codex_reviewer_passes_advertised_daybreak_to_its_fresh_turn(tmp_path):
    calls: list[dict[str, Any]] = []

    async def runner(_profile, _model, _prompt, **access) -> str:
        calls.append(access)
        return json.dumps({"verdict": "ACCEPT", "summary": "evidence holds"})

    service, work = _listed(tmp_path, runner)
    service.store.harness = service.store.harness.model_copy(update={
        "kind": HarnessKind.CODEX_APP_SERVER,
        "capabilities": service.store.harness.capabilities.model_copy(update={
            "models": ["gpt-6-sol"],
            "model_options": [
                HarnessModelOptions(model="gpt-6-sol", cyber_access_programs=["standard", "daybreakBlue"])
            ],
        }),
    })

    async def saved(_session):
        return "Validation", [
            ReviewerRuntime(
                backend="harness",
                profile_id="claude-reviewer",
                model="gpt-6-sol",
                cyber_access_program="daybreakBlue",
            )
        ]

    service._saved_reviewers = saved
    await service.review("s1", ["result.md"])
    assert calls == [{"cyber_access_program": "daybreakBlue"}]
    assert work.goals.goal.metadata[REVIEW_KEY]["verdict"] == "ACCEPT"


async def test_a_verdict_is_final_and_the_next_reviewer_is_not_asked(tmp_path):
    calls: list[str] = []

    async def runner(profile, model, prompt, **access) -> str:
        calls.append(model)
        return json.dumps(
            {"verdict": "REJECT", "summary": "missing proof", "must_do": ["prove it"]}
        )

    service, work = _listed(tmp_path, runner)
    await service.review("s1", ["result.md"])

    assert calls == [CLAUDE_MODEL]
    assert work.goals.goal.metadata[REVIEW_KEY]["verdict"] == "REJECT"


async def test_when_every_reviewer_fails_the_goal_stays_open_and_each_is_named(
    tmp_path,
):
    async def runner(profile, model, prompt, **access) -> str:
        raise QUOTA

    service, work = _listed(tmp_path, runner)
    with pytest.raises(GuidedToolError) as raised:
        await service.request({"session_id": "s1", "evidence_paths": ["result.md"]})

    assert raised.value.code == "independent_review.reviewer_quota_exhausted"
    assert "all 2 reviewers failed" in raised.value.problem
    assert CLAUDE_MODEL in raised.value.problem and SECOND_MODEL in raised.value.problem
    assert REVIEW_KEY not in work.goals.goal.metadata
    recent = recent_reviews(service._policy_loader().audit_log)
    assert recent["last"]["verdict"] is None
    assert len(recent["last"]["skipped"]) == 2
    assert recent["stages"][0]["unavailable"] == 1


async def test_with_nothing_saved_the_environment_reviewer_is_used(tmp_path):
    calls: list[str] = []

    async def runner(profile, model, prompt, **access) -> str:
        calls.append(model)
        return json.dumps({"verdict": "ACCEPT", "summary": "ok"})

    service, work, _workspace = _review(tmp_path, runner)
    await service.review("s1", ["result.md"])

    assert calls == [CLAUDE_MODEL]
    assert work.goals.goal.metadata[REVIEW_KEY]["reviewer_source"] == "environment"


async def test_saved_reviewers_follow_the_goals_stage_without_a_restart(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NEBULA_BUTLER_SUPERVISOR_AUDIT_LOG", str(tmp_path / "audit"))
    env = await _env(tmp_path)
    try:
        session = await _provider_goal(env)
        await _stage(env, session, "validation")
        view = await reviewer_models_snapshot(env.store)
        assert view["source"] in {"environment", "none"}
        assert view["revision"] == 0

        saved = await save_reviewer_models(
            env.store,
            ReviewerModelsUpdate.model_validate(
                {
                    "default": {"reviewers": [PROVIDER]},
                    "stages": [
                        {"stage": " Validation ", "reviewers": [HARNESS, PROVIDER]},
                        {"stage": "Recon", "reviewers": []},
                    ],
                    "expected_revision": 0,
                }
            ),
        )
        assert saved["source"] == "settings"
        # An empty stage row is dropped: that stage follows Any stage.
        assert [row["stage"] for row in saved["stages"]] == ["Validation"]
        assert [item["label"] for item in saved["stage_catalog"]] == [
            "Recon",
            "Validation",
        ]

        models = await read_reviewer_models(env.store)
        stage = await goal_stage(env.store, session)
        assert stage == "Validation"
        assert [item.model for item in reviewers_for_stage(models, stage)] == [
            HARNESS_MODEL,
            BULK_MODEL,
        ]
        assert [item.model for item in reviewers_for_stage(models, "Recon")] == [
            BULK_MODEL
        ]

        block = await expand_goal_models(env.store, "{{nebula.goal_models}}")
        assert "Independent reviewers" in block
        assert (
            f"- Validation: Claude fixture / {HARNESS_MODEL}, then "
            f"Bulk provider / {BULK_MODEL}" in block
        )

        with pytest.raises(ReviewerModelsConflict):
            await save_reviewer_models(
                env.store, ReviewerModelsUpdate(default=None, expected_revision=0)
            )
        with pytest.raises(ReviewerModelsError, match="does not offer"):
            await save_reviewer_models(
                env.store,
                ReviewerModelsUpdate.model_validate(
                    {
                        "default": {"reviewers": [{**HARNESS, "model": "missing"}]},
                        "expected_revision": saved["revision"],
                    }
                ),
            )
        with pytest.raises(ReviewerModelsError, match="listed twice"):
            await save_reviewer_models(
                env.store,
                ReviewerModelsUpdate.model_validate(
                    {
                        "default": {"reviewers": [HARNESS, HARNESS]},
                        "expected_revision": saved["revision"],
                    }
                ),
            )
    finally:
        await env.close()


def test_recent_reviews_count_only_the_past_day(tmp_path):
    log = tmp_path / "audit.jsonl"
    rows: list[dict[str, Any]] = [
        {"tool": "independent_review", "at": "2026-12-01T00:00:00+00:00", "verdict": "ACCEPT"},
        {"tool": "shell", "at": "2026-12-07T10:00:00+00:00"},
        {
            "tool": "independent_review",
            "at": "2026-12-07T11:00:00+00:00",
            "stage": "Recon",
            "verdict": "REJECT",
            "skipped": [{"code": "reviewer_failed"}],
        },
    ]
    log.write_text("torn line\n" + "\n".join(json.dumps(row) for row in rows) + "\n")
    from datetime import UTC, datetime

    recent = recent_reviews(log, now=datetime(2026, 12, 7, 12, tzinfo=UTC))
    assert recent["last"]["verdict"] == "REJECT"
    assert recent["stages"] == [
        {"stage": "Recon", "reviews": 1, "verdicts": {"REJECT": 1}, "unavailable": 0, "skipped": 1}
    ]
    assert recent_reviews(tmp_path / "missing.jsonl") == {"last": None, "stages": []}
