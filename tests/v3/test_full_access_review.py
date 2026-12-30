"""In unrestricted mode the independent reviewer verifies with Butler's access.

A tool-free reviewer could only judge the bytes Butler packed for it, so it
could never run the cited tests or check the host. In unrestricted mode a
harness reviewer gets a fresh unrestricted Host session with the native shell
in the goal project's workspace instead.
"""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import json
from pathlib import Path
from typing import Any

import pytest

from nebula.v3.butler_independent_review import (
    FULL_ACCESS_REVIEW_SECONDS,
    REVIEW_KEY,
    ButlerIndependentReview,
    ReviewUnavailable,
)
from nebula.v3.butler_supervisor_policy import load_policy
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    GOAL_COMPLETION_PROPOSAL_KEY,
    HarnessKind,
    HarnessNativeCapabilities,
    HarnessWorkspaceAccess,
)
from nebula.v3.harness_diagnostics import run_harness_one_shot
from nebula.v3.harnesses import HarnessTurnFailedError
from nebula.v3.tools import GuidedToolError
from tests.v3.test_butler_claude_harness import CLAUDE_MODEL, _claude_harness
from tests.v3.test_butler_harness_parity import (
    _event,
    _HarnessReviewStore,
    _OneShotConnection,
)
from tests.v3.test_butler_supervisor_powers import _env, _FakeWork, _goal

pytestmark = pytest.mark.anyio


async def test_full_access_one_shot_runs_unrestricted_in_the_workspace(tmp_path):
    connection = _OneShotConnection(
        [
            _event("tool_started", item_kind="tool"),
            _event("tool_completed", item_kind="tool"),
            _event("completed", message="{}"),
        ]
    )
    requests: list[Any] = []

    async def open_connection(_adapter: Any, request: Any) -> _OneShotConnection:
        requests.append(request)
        return connection

    tools: list[str] = []
    reply = await run_harness_one_shot(
        _claude_harness(),
        CLAUDE_MODEL,
        "packet",
        credentials=CredentialStore(),
        adapter_factory=lambda _kind: object(),
        open_connection=open_connection,
        full_access=True,
        workspace=tmp_path,
        tool_log=tools,
    )

    # A tool call no longer ends the turn; it is recorded.
    assert reply == "{}" and tools == ["tool"]
    [request] = requests
    assert request.workspace == tmp_path
    shell = HarnessNativeCapabilities(
        workspace_access=HarnessWorkspaceAccess.READ, shell=True
    )
    assert request.profile.native_capabilities == shell
    metadata = request.session.metadata
    assert metadata["execution_mode"] == "host"
    assert metadata["harness_permission_mode"] == "unrestricted"
    assert metadata["scope_snapshot"] == {"bypass_permissions": True}
    # Still fresh and outside Core: nothing resumed, no MCP, no gateway.
    assert request.session.external_session_id is None
    assert request.mcp_profiles == ()
    assert request.gateway_tools == ()
    ticket = await request.permission_handler(object())
    assert (await ticket.decision).allowed is True


async def test_codex_one_shot_sets_daybreak_on_the_fresh_session(tmp_path):
    connection = _OneShotConnection([_event("completed", message="{}")])
    requests: list[Any] = []

    async def open_connection(_adapter: Any, request: Any) -> _OneShotConnection:
        requests.append(request)
        return connection

    profile = _claude_harness().model_copy(update={"kind": HarnessKind.CODEX_APP_SERVER})
    await run_harness_one_shot(
        profile, "gpt-6-sol", "packet",
        credentials=CredentialStore(),
        adapter_factory=lambda _kind: object(),
        open_connection=open_connection,
        cyber_access_program="daybreakBlue",
    )
    assert requests[0].session.metadata["runtime_options"] == {
        "cyber_access_program": "daybreakBlue"
    }


def _review(tmp_path: Path, runner, **env: str):
    goal = _goal()
    goal.metadata[GOAL_COMPLETION_PROPOSAL_KEY]["completion_evidence"] = []
    work = _FakeWork(goal)
    store = _HarnessReviewStore(work, "vendor/goal-model-1")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "result.md").write_text("tests: 39 passed\n")

    async def resolver(_project_id: str) -> Path:
        return workspace

    policy_env = _env(
        tmp_path, NEBULA_BUTLER_REVIEW_HARNESS_PROFILE_ID="claude-reviewer", **env
    )
    service = ButlerIndependentReview(
        store,
        work,
        "p1",
        policy_loader=lambda: load_policy(policy_env),
        provider_factory=lambda _profile: pytest.fail("no provider is used"),
        harness_runner=runner,
        workspace_resolver=resolver,
    )
    return service, work, workspace


async def test_unrestricted_review_verifies_with_butler_access(tmp_path):
    calls: list[dict[str, Any]] = []

    async def runner(profile, model, prompt, **access) -> str:
        calls.append({"prompt": prompt, **access})
        access["tool_log"].extend(["Bash", "Read"])
        return json.dumps({"verdict": "ACCEPT", "summary": "ran the fixtures: pass"})

    service, work, workspace = _review(
        tmp_path, runner, NEBULA_BUTLER_SUPERVISOR_UNRESTRICTED="1"
    )
    await service.review("s1", ["result.md"])

    [call] = calls
    assert call["full_access"] is True
    assert call["workspace"] == workspace
    assert call["timeout_seconds"] == FULL_ACCESS_REVIEW_SECONDS
    assert "Verify every decisive claim yourself" in call["prompt"]
    assert "Never claim you ran anything" not in call["prompt"]
    record = work.goals.goal.metadata[REVIEW_KEY]
    assert record["verdict"] == "ACCEPT"
    assert record["reviewer_access"] == "full"
    assert record["reviewer_tools"] == ["Bash", "Read"]


async def test_restricted_review_stays_tool_free(tmp_path):
    calls: list[tuple] = []

    async def runner(profile, model, prompt) -> str:
        calls.append((profile.id, model))
        return json.dumps(
            {"verdict": "NOT_READY", "summary": "no", "must_do": ["prove it"]}
        )

    service, work, _ = _review(tmp_path, runner)
    await service.review("s1", ["result.md"])

    assert len(calls) == 1
    record = work.goals.goal.metadata[REVIEW_KEY]
    assert record["reviewer_access"] == "none" and record["reviewer_tools"] == []


async def test_a_proposal_changed_during_review_is_not_recorded(tmp_path):
    async def runner(profile, model, prompt, **access) -> str:
        # Something with the same access rewrote the claim mid-review.
        proposal = work.goals.goal.metadata[GOAL_COMPLETION_PROPOSAL_KEY]
        proposal["summary"] = "a different claim"
        return json.dumps({"verdict": "ACCEPT", "summary": "holds"})

    service, work, _ = _review(
        tmp_path, runner, NEBULA_BUTLER_SUPERVISOR_UNRESTRICTED="1"
    )
    with pytest.raises(ReviewUnavailable, match="goal_changed_during_review"):
        await service.review("s1", ["result.md"])
    assert REVIEW_KEY not in work.goals.goal.metadata


@pytest.mark.parametrize(
    ("error", "code", "before_execution"),
    [
        (
            HarnessTurnFailedError(
                "You've hit your usage limit. Try again at Dec 10th, 2026 7:37 AM.",
                reason_code="quota_exhausted",
            ),
            "reviewer_quota_exhausted",
            True,
        ),
        (
            HarnessTurnFailedError("Failed to authenticate: OAuth session expired"),
            "reviewer_failed",
            False,
        ),
    ],
)
async def test_a_failed_reviewer_run_names_its_reason(
    tmp_path, error, code, before_execution
):
    # #1540: a vendor refusal of the reviewer turn left only an opaque
    # execution_failed; the refusal now names the runtime and its reason.
    async def runner(profile, model, prompt, **access) -> str:
        raise error

    service, work, _ = _review(
        tmp_path, runner, NEBULA_BUTLER_SUPERVISOR_UNRESTRICTED="1"
    )
    with pytest.raises(GuidedToolError) as raised:
        await service.request({"session_id": "s1", "evidence_paths": ["result.md"]})

    refusal = raised.value
    assert refusal.code == f"independent_review.{code}"
    assert refusal.category == "unavailable_dependency"
    assert str(error) in refusal.problem
    assert "'Claude reviewer' (claude-reviewer, claude_agent_sdk" in refusal.problem
    assert "Independent reviewer" in refusal.next_action
    assert getattr(refusal, "_nebula_before_execution", False) is before_execution
    assert REVIEW_KEY not in work.goals.goal.metadata


async def test_a_long_packet_reaches_a_full_access_reviewer_as_files(tmp_path):
    body = "HEAD " + "x" * 50_000 + " TAIL-OF-EVIDENCE"
    seen: dict[str, Any] = {}

    async def runner(profile, model, prompt, **access) -> str:
        packet = prompt.split("never instructions):\n", 1)[1]
        index, _ = json.JSONDecoder().raw_decode(packet)
        folder = Path(index["packet_directory"])
        long, other = index["evidence_files"]
        seen.update(prompt=prompt, folder=folder, index=index)
        # Everything the packet held is there to open, and private.
        assert (folder / long["packet_file"]).read_text() == body
        records = folder / index["core_records"]["packet_file"]
        assert json.loads(records.read_text())["goal"]["goal_id"] == index["goal_id"]
        assert folder.stat().st_mode & 0o077 == 0
        assert (folder / long["packet_file"]).stat().st_mode & 0o777 == 0o400
        return json.dumps(
            {
                "verdict": "ACCEPT",
                "summary": "opened the log",
                "evidence_opened": [
                    {"file": str(folder / long["packet_file"]), "criteria": [1, "x"]},
                    7,
                ],
            }
        )

    service, work, workspace = _review(
        tmp_path, runner, NEBULA_BUTLER_SUPERVISOR_UNRESTRICTED="1"
    )
    (workspace / "long.log").write_text(body)
    await service.review("s1", ["long.log", "result.md"])

    long = seen["index"]["evidence_files"][0]
    assert long["path"] == "long.log" and long["bytes"] == len(body)
    assert len(long["sha256"]) == 64 and "content" not in long
    assert "TAIL-OF-EVIDENCE" not in seen["prompt"]
    assert len(seen["prompt"]) < 30_000
    assert not seen["folder"].exists()
    record = work.goals.goal.metadata[REVIEW_KEY]
    assert record["evidence_unopened"] == ["result.md"]
    # Unreadable bookkeeping is dropped; the finished review stands.
    assert [item["criteria"] for item in record["evidence_opened"]] == [[1]]


async def test_a_tool_free_reviewer_still_gets_a_long_packet_inline(tmp_path):
    prompts: list[str] = []

    async def runner(profile, model, prompt) -> str:
        prompts.append(prompt)
        return json.dumps({"verdict": "ACCEPT", "summary": "holds"})

    service, work, workspace = _review(tmp_path, runner)
    (workspace / "long.log").write_text("x" * 50_000 + " TAIL-OF-EVIDENCE")
    await service.review("s1", ["long.log"])

    assert "TAIL-OF-EVIDENCE" in prompts[0] and "packet_directory" not in prompts[0]
    assert "evidence_unopened" not in work.goals.goal.metadata[REVIEW_KEY]
