"""A Claude profile checked under an older build gets this build's lists.

In production a Claude profile last checked before per-model efforts existed
refused every explicit effort ("reasoning effort 'medium' is not advertised"),
and no stored Claude profile offered claude-sonnet-5-5, the failover target.
"""

from __future__ import annotations

from nebula.v3.claude_catalog import CLAUDE_ADVERTISED_MODELS, CLAUDE_REASONING_EFFORTS
from nebula.v3.domain import HarnessKind, HarnessProfile

EFFORTS = {effort for effort, _label, _description in CLAUDE_REASONING_EFFORTS}


def _stored(kind: HarnessKind, capabilities: dict) -> HarnessProfile:
    return HarnessProfile.model_validate(
        {"name": "Claude", "kind": kind, "default_model": "opus", "capabilities": capabilities}
    )


def test_a_claude_profile_checked_before_efforts_existed_offers_them():
    # The 2026-11-25 snapshot: models only, no per-model options.
    profile = _stored(
        HarnessKind.CLAUDE_AGENT_SDK,
        {"models": ["opus", "claude-opus-5-5", "sonnet"], "model_options": []},
    )
    models = profile.capabilities.models
    assert models[:3] == ["opus", "claude-opus-5-5", "sonnet"]
    assert set(CLAUDE_ADVERTISED_MODELS) <= set(models)
    options = {item.model: item for item in profile.capabilities.model_options}
    for model in ("claude-opus-5-5", "claude-sonnet-5-5"):
        assert {item.id for item in options[model].reasoning_efforts} == EFFORTS


def test_current_options_are_kept_and_only_gaps_are_filled():
    profile = _stored(
        HarnessKind.CLAUDE_AGENT_SDK,
        {
            "models": ["claude-opus-5-5"],
            "model_options": [
                {
                    "model": "claude-opus-5-5",
                    "reasoning_efforts": [{"id": "high", "label": "High"}],
                    "default_reasoning_effort": "high",
                }
            ],
        },
    )
    opus = next(
        item for item in profile.capabilities.model_options if item.model == "claude-opus-5-5"
    )
    assert opus.default_reasoning_effort == "high"
    assert opus.reasoning_efforts[0].id == "high"
    assert {item.id for item in opus.reasoning_efforts} == EFFORTS
    # Loading again changes nothing.
    again = HarnessProfile.model_validate(profile.model_dump(mode="json"))
    assert again.capabilities == profile.capabilities


def test_a_failed_probe_and_other_harness_kinds_are_left_alone():
    failed = _stored(HarnessKind.CLAUDE_AGENT_SDK, {"models": [], "model_options": []})
    assert failed.capabilities.models == []
    assert failed.capabilities.model_options == []
    codex = HarnessProfile.model_validate(
        {
            "name": "Codex",
            "kind": HarnessKind.CODEX_APP_SERVER,
            "executable": "/usr/bin/codex",
            "capabilities": {"models": ["gpt-6"], "model_options": []},
        }
    )
    assert codex.capabilities.models == ["gpt-6"]
    assert codex.capabilities.model_options == []
