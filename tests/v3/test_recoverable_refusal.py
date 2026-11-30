"""Tools may declare a refusal recoverable; Core keeps the goal running.

These pin the protocol (strict parsing from Core-captured results only), the
stall, hook-denial and self-block paths, the optional verifier, the repeat
limit, and that nothing changes while the feature is off.
"""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import json
import sys
from types import SimpleNamespace

import pytest

import nebula.v3.chat as chat_module
from nebula.v3 import recoverable_refusal as rr
from nebula.v3.butler_oversight import project_stream_id
from nebula.v3.chat import ChatService, _repeated_hook_denial
from nebula.v3.domain import (
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatTurn,
    Engagement,
    RiskClass,
)
from nebula.v3.storage import NebulaStore

pytestmark = pytest.mark.anyio

SIGNAL = {
    "schema": "nebula.recoverable_refusal.v1",
    "gate": "lane-gate",
    "scope": "project",
    "unit": "unit-7",
    "class": "process",
    "remedy": {
        "kind": "issue",
        "open": "tool issue open --unit unit-7",
        "continue": "tool run --unit unit-7",
    },
    "covered_by": None,
}
STALL_ATTEMPTS = (
    chat_module._FINAL_ANSWER_RETRY_LIMIT + chat_module._GOAL_FINAL_ANSWER_STALL_LIMIT
)


def _hook_denial(stderr: str) -> str:
    return json.dumps(
        {
            "status": "denied",
            "tool": "run_command",
            "policy_rule": "project_native_hook",
            "hook_output": {"hook_id": "guard", "stdout": "", "stderr": stderr},
        }
    )


MARKED = _hook_denial("refused\nNEBULA_RECOVERABLE_REFUSAL " + json.dumps(SIGNAL))


async def _fixture(tmp_path, settings: dict | None = None):
    store = NebulaStore(tmp_path / "refusal.db")
    await store.create(
        Engagement(
            id="project",
            name="Project",
            metadata={"recoverable_refusal": settings} if settings else {},
        )
    )
    await store.create(
        ChatSession(
            id="session",
            engagement_id="project",
            title="Goal chat",
            provider_profile_id="provider-a",
            model="model-a",
        )
    )
    goal = await store.create(
        ChatGoal(
            id="goal-1",
            engagement_id="project",
            session_id="session",
            objective="Finish the work",
            completion_criteria=["Done"],
            status=ChatGoalStatus.RUNNING,
        )
    )
    turn = await store.create(
        ChatTurn(
            id="turn-1",
            engagement_id="project",
            session_id="session",
            provider_profile_id="provider-a",
            model="model-a",
            goal_id=goal.id,
        )
    )
    return store, goal, turn


async def _captured(service: ChatService, turn: ChatTurn, result: str) -> dict:
    entry = {"status": "denied", "budget_class": "execution", "provider_result": result}
    await service._capture_recoverable_refusals(turn, entry)
    return entry


async def _stall(service: ChatService, turn: ChatTurn):
    prepared = type("Prepared", (), {"turn": turn})()
    return await service._may_retry_final_answer(prepared, STALL_ATTEMPTS)


def test_signal_parsing_is_strict():
    assert rr.parse_signal(SIGNAL) is not None
    # One stderr marker line, or a structured object anywhere in the result.
    assert [s.gate for s in rr.extract_signals(MARKED)] == ["lane-gate"]
    assert len(rr.extract_signals({"result": {"refusal": SIGNAL}})) == 1
    for broken in (
        {**SIGNAL, "extra": 1},
        {k: v for k, v in SIGNAL.items() if k != "covered_by"},
        {**SIGNAL, "class": "model"},
        {**SIGNAL, "schema": "nebula.recoverable_refusal.v2"},
        {**SIGNAL, "remedy": {"kind": "issue", "open": "x"}},
        {**SIGNAL, "gate": 7},
    ):
        assert rr.parse_signal(broken) is None
        assert (
            rr.extract_signals(
                _hook_denial(f"NEBULA_RECOVERABLE_REFUSAL {json.dumps(broken)}")
            )
            == []
        )
    assert rr.extract_signals("NEBULA_RECOVERABLE_REFUSAL {not json") == []
    # What the model wrote into the call is never a source.
    assert rr.extract_signals({"arguments": {"note": SIGNAL}}) == []


async def test_capture_reads_only_the_recorded_tool_result(tmp_path):
    store, _goal, turn = await _fixture(tmp_path, {"enabled": True})
    service = ChatService(store)
    # The same signal in the model's own text and call arguments is ignored.
    entry = {
        "status": "complete",
        "budget_class": "execution",
        "arguments": {"text": "NEBULA_RECOVERABLE_REFUSAL " + json.dumps(SIGNAL)},
        "provider_result": json.dumps({"stdout": "ok"}),
    }
    await service._capture_recoverable_refusals(turn, entry)
    assert rr.RESULT_NOTICE_KEY not in entry["provider_result"]
    entry = await _captured(service, turn, MARKED)
    assert entry[rr.TURN_SNAPSHOT_KEY][0]["signal"]["gate"] == "lane-gate"
    notice = json.loads(entry["provider_result"])[rr.RESULT_NOTICE_KEY]
    assert "tool issue open --unit unit-7" in notice["instruction"]
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.metadata[rr.GOAL_STATE_KEY]["entries"]
    events = await store.replay_operation_events(project_stream_id("project"))
    assert [e.event_type for e in events if e.event_type == rr.EVENT_TYPE] == [
        rr.EVENT_TYPE
    ]


async def test_off_by_default_changes_nothing(tmp_path):
    store, _goal, turn = await _fixture(tmp_path)
    service = ChatService(store)
    entry = await _captured(service, turn, MARKED)
    assert entry["provider_result"] == MARKED
    assert rr.TURN_SNAPSHOT_KEY not in entry
    goal = await store.get(ChatGoal, "goal-1")
    assert rr.GOAL_STATE_KEY not in goal.metadata
    assert await rr.self_block_refusal(store, goal) is None
    assert await _stall(service, turn) == (False, 0.0)
    blocked = await store.get(ChatGoal, "goal-1")
    assert blocked.status == ChatGoalStatus.BLOCKED
    assert "no answer" in (blocked.blocked_reason or "")


async def test_stall_with_a_recoverable_refusal_keeps_the_goal_running(tmp_path):
    store, _goal, turn = await _fixture(tmp_path, {"enabled": True})
    service = ChatService(store)
    await _captured(service, turn, MARKED)
    assert await _stall(service, turn) == (False, 0.0)
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.status == ChatGoalStatus.RUNNING
    assert goal.consecutive_stalls == 0
    assert "tool issue open --unit unit-7" in goal.guidance_changes[-1].summary
    assert "Do not block the goal" in service._recoverable_stall_remedies[turn.id]


async def test_stall_without_a_signal_still_blocks(tmp_path):
    store, _goal, turn = await _fixture(tmp_path, {"enabled": True})
    service = ChatService(store)
    await _captured(service, turn, _hook_denial("refused, nothing recoverable"))
    await _stall(service, turn)
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.status == ChatGoalStatus.BLOCKED
    assert "no answer" in (goal.blocked_reason or "")


async def test_a_failing_verifier_means_the_old_behaviour(tmp_path):
    store, _goal, turn = await _fixture(
        tmp_path,
        {"enabled": True, "verifier": [sys.executable, "-c", "raise SystemExit(3)"]},
    )
    service = ChatService(store)
    entry = await _captured(service, turn, MARKED)
    assert entry["provider_result"] == MARKED
    await _stall(service, turn)
    assert (await store.get(ChatGoal, "goal-1")).status == ChatGoalStatus.BLOCKED


async def test_a_confirming_verifier_gets_core_scope_and_goal(tmp_path):
    check = (
        "import json,sys; s=json.load(sys.stdin); "
        "ok = s == json.loads(sys.argv[1]) and sys.argv[2:] == ['project', 'goal-1']; "
        "raise SystemExit(0 if ok else 1)"
    )
    store, _goal, turn = await _fixture(
        tmp_path,
        {
            "enabled": True,
            "scope": "project",
            "verifier": [
                sys.executable,
                "-c",
                check,
                "{signal_json}",
                "{scope}",
                "{goal_id}",
            ],
        },
    )
    entry = await _captured(ChatService(store), turn, MARKED)
    assert rr.RESULT_NOTICE_KEY in entry["provider_result"]


async def test_a_signal_for_another_scope_never_counts(tmp_path):
    # The verifier would pass anything; the scope check still refuses it.
    store, _goal, turn = await _fixture(
        tmp_path,
        {
            "enabled": True,
            "scope": "other-project",
            "verifier": [sys.executable, "-c", "raise SystemExit(0)", "{scope}"],
        },
    )
    service = ChatService(store)
    entry = await _captured(service, turn, MARKED)
    assert entry["provider_result"] == MARKED
    await _stall(service, turn)
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.status == ChatGoalStatus.BLOCKED
    assert "no answer" in (goal.blocked_reason or "")


async def test_a_verifier_needing_scope_without_one_configured_fails_safe(tmp_path):
    store, _goal, turn = await _fixture(
        tmp_path,
        {
            "enabled": True,
            "verifier": [sys.executable, "-c", "raise SystemExit(0)", "{scope}"],
        },
    )
    entry = await _captured(ChatService(store), turn, MARKED)
    assert entry["provider_result"] == MARKED


async def test_each_no_block_decision_verifies_again(tmp_path):
    flag = tmp_path / "recorded"
    flag.write_text("yes")
    check = f"import os; raise SystemExit(0 if os.path.exists({str(flag)!r}) else 1)"
    store, goal, turn = await _fixture(
        tmp_path,
        {"enabled": True, "verifier": [sys.executable, "-c", check]},
    )
    service = ChatService(store)
    entry = await _captured(service, turn, MARKED)
    assert rr.RESULT_NOTICE_KEY in entry["provider_result"]
    # The tool no longer confirms the record: the pass from capture is not reused.
    flag.unlink()
    assert (
        await rr.self_block_refusal(store, await store.get(ChatGoal, goal.id)) is None
    )
    await _stall(service, turn)
    blocked = await store.get(ChatGoal, goal.id)
    assert blocked.status == ChatGoalStatus.BLOCKED
    assert "no answer" in (blocked.blocked_reason or "")


async def test_self_block_is_refused_with_the_remedy(tmp_path):
    store, goal, turn = await _fixture(tmp_path, {"enabled": True})
    await _captured(ChatService(store), turn, MARKED)
    goal = await store.get(ChatGoal, goal.id)
    refused = await rr.self_block_refusal(store, goal)
    assert refused is not None and "tool issue open --unit unit-7" in refused

    # The project can turn the refusal off.
    project = await store.get(Engagement, "project")
    await store.update(
        Engagement,
        project.id,
        {
            "metadata": {
                "recoverable_refusal": {"enabled": True, "refuse_self_block": False}
            }
        },
        expected_revision=project.revision,
    )
    assert await rr.self_block_refusal(store, goal) is None


async def test_progress_resolves_the_refusal(tmp_path):
    store, goal, turn = await _fixture(tmp_path, {"enabled": True})
    service = ChatService(store)
    await _captured(service, turn, MARKED)
    await service._capture_recoverable_refusals(
        turn,
        {"status": "complete", "budget_class": "execution", "provider_result": "{}"},
    )
    goal = await store.get(ChatGoal, goal.id)
    assert await rr.self_block_refusal(store, goal) is None


async def test_hook_denials_with_a_recoverable_refusal_do_not_end_the_turn(tmp_path):
    store, _goal, turn = await _fixture(tmp_path, {"enabled": True, "repeat_limit": 5})
    service = ChatService(store)
    denials: dict[str, int] = {}
    refused: dict[str, list[str]] = {}
    for _ in range(5):
        entry = await _captured(service, turn, MARKED)
        assert _repeated_hook_denial(denials, entry["provider_result"], refused) is None
    assert len(refused["guard"]) == 5
    # Without the signal the same hook stops the turn at the usual limit.
    plain: dict[str, int] = {}
    stops = [_repeated_hook_denial(plain, _hook_denial("no"), None) for _ in range(3)]
    assert stops[-1] == "guard"


async def test_a_refusal_repeated_past_the_limit_falls_back_to_blocking(tmp_path):
    store, _goal, turn = await _fixture(tmp_path, {"enabled": True, "repeat_limit": 2})
    service = ChatService(store)
    denials: dict[str, int] = {}
    stopped = None
    for _ in range(6):
        entry = await _captured(service, turn, MARKED)
        stopped = (
            _repeated_hook_denial(denials, entry["provider_result"], None) or stopped
        )
    # Past the limit Core adds no remedy and denials count again.
    assert rr.RESULT_NOTICE_KEY not in entry["provider_result"]
    assert stopped == "guard"
    goal = await store.get(ChatGoal, "goal-1")
    assert await rr.self_block_refusal(store, goal) is None
    await _stall(service, turn)
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.status == ChatGoalStatus.BLOCKED
    assert goal.blocked_reason == "recoverable refusal not acted on: lane-gate"
    stages = [
        e.payload["metrics"]["stage"]
        for e in await store.replay_operation_events(project_stream_id("project"))
        if e.event_type == rr.EVENT_TYPE
    ]
    assert stages == ["captured", "not_acted_on"]


async def test_a_harness_goal_block_is_refused_while_a_refusal_is_recoverable(
    tmp_path,
):
    import asyncio

    from nebula.v3.chat_goals import ChatGoalService, GoalWrite
    from tests.v3 import test_harness_chat_goals as hcg

    store, engagement, _profile, _mcp, adapter, runtime = await hcg._runtime(tmp_path)
    await store.update(
        Engagement,
        engagement.id,
        {"metadata": {**engagement.metadata, "recoverable_refusal": {"enabled": True}}},
        expected_revision=engagement.revision,
    )
    goals = ChatGoalService(store, runtime)
    created = await hcg._new_goal(goals, step_budget=None)
    await goals.write(
        created.session.id,
        GoalWrite(expected_revision=created.goal.revision, action="start"),
    )
    observed: dict = {}

    class RefusedConnection(hcg.FakeConnection):
        async def run_turn(self, prompt: str, *, model: str, images=None):
            self.prompts.append(prompt)
            yield hcg.HarnessEvent(type="started", external_session_id="refused")
            goal = await goals.get(created.session.id)
            (chat_turn,) = await store.find_entities(
                ChatTurn, {"goal_id": goal.id}, session_id=goal.session_id
            )
            # What a Core gateway tool returned for this turn.
            await runtime._capture_recoverable_refusals(
                SimpleNamespace(
                    chat_turn_id=chat_turn.id, risk_class=RiskClass.LOCAL_READ
                ),
                result=json.loads(MARKED),
                error=None,
            )
            observed["blocked"] = await runtime._gateway_call(
                self.request.session, "goal.block", {"reason": "Tool refused"}
            )
            yield hcg.HarnessEvent(type="completed", message="Continuing")

    async def open_refused(request):
        connection = RefusedConnection(request)
        adapter.connections.append(connection)
        return connection

    adapter.open = open_refused
    try:
        assert await runtime.dispatch_running_goal(created.session.id, "Work")
        for _ in range(300):
            if "blocked" in observed and not runtime._chat_turn_tasks:
                break
            await asyncio.sleep(0.01)
        assert observed["blocked"]["isError"] is False
        assert observed["blocked"]["structuredContent"]["blocked"] is False
        assert (
            "tool issue open --unit unit-7" in observed["blocked"]["content"][0]["text"]
        )
        goal = await goals.get(created.session.id)
        assert goal.blocked_reason != "Tool refused"
    finally:
        await runtime.shutdown()


# ---------------------------------------------------------------------------
# Pulled signals: the project's source reports refusals Core never captured.
# ---------------------------------------------------------------------------

_SOURCE = (
    "import json,sys; "
    "assert sys.argv[1:3] == ['project', 'goal-1'] and sys.argv[3].endswith('Z'); "
    "print(open(sys.argv[4]).read())"
)


def _source_settings(tmp_path, signals, *, verifier_exit=0, **extra) -> dict:
    listing = tmp_path / "refusals.json"
    listing.write_text(json.dumps(signals))
    return {
        "enabled": True,
        "scope": "project",
        "source": [
            sys.executable,
            "-c",
            _SOURCE,
            "{scope}",
            "{goal_id}",
            "{since}",
            str(listing),
        ],
        "verifier": [
            sys.executable,
            "-c",
            f"raise SystemExit({verifier_exit})",
            "{scope}",
            "{signal_json}",
        ],
        **extra,
    }


PULLED = {**SIGNAL, "scope": "project"}


async def test_a_verified_pulled_signal_keeps_a_stalled_goal_running(tmp_path):
    store, _goal, turn = await _fixture(tmp_path, _source_settings(tmp_path, [PULLED]))
    service = ChatService(store)
    assert await _stall(service, turn) == (False, 0.0)
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.status == ChatGoalStatus.RUNNING
    assert "tool issue open --unit unit-7" in goal.guidance_changes[-1].summary
    (entry,) = goal.metadata[rr.GOAL_STATE_KEY]["entries"].values()
    assert entry["origin"] == "source"
    metrics = [
        e.payload["metrics"]
        for e in await store.replay_operation_events(project_stream_id("project"))
        if e.event_type == rr.EVENT_TYPE
    ]
    assert [(m["stage"], m["origin"]) for m in metrics] == [("pulled", "source")]


async def test_a_pulled_signal_for_another_scope_is_ignored(tmp_path):
    other = {**SIGNAL, "scope": "other-project"}
    store, _goal, turn = await _fixture(tmp_path, _source_settings(tmp_path, [other]))
    await _stall(ChatService(store), turn)
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.status == ChatGoalStatus.BLOCKED
    assert "no answer" in (goal.blocked_reason or "")


async def test_a_failing_source_means_the_old_behaviour(tmp_path):
    settings = _source_settings(tmp_path, [PULLED])
    settings["source"] = [sys.executable, "-c", "raise SystemExit(2)"]
    store, _goal, turn = await _fixture(tmp_path, settings)
    await _stall(ChatService(store), turn)
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.status == ChatGoalStatus.BLOCKED
    assert "no answer" in (goal.blocked_reason or "")


async def test_a_pulled_signal_the_verifier_rejects_has_no_effect(tmp_path):
    store, goal, turn = await _fixture(
        tmp_path, _source_settings(tmp_path, [PULLED], verifier_exit=1)
    )
    assert await rr.self_block_refusal(store, goal) is None
    await _stall(ChatService(store), turn)
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.status == ChatGoalStatus.BLOCKED
    assert rr.GOAL_STATE_KEY not in goal.metadata


async def test_pulled_signals_reach_the_repeat_limit(tmp_path):
    store, _goal, turn = await _fixture(
        tmp_path, _source_settings(tmp_path, [PULLED], repeat_limit=2)
    )
    service = ChatService(store)
    for _ in range(2):
        await _stall(service, turn)
        assert (await store.get(ChatGoal, "goal-1")).status == ChatGoalStatus.RUNNING
    await _stall(service, turn)
    goal = await store.get(ChatGoal, "goal-1")
    assert goal.status == ChatGoalStatus.BLOCKED
    assert goal.blocked_reason == "recoverable refusal not acted on: lane-gate"


async def test_a_pulled_signal_refuses_the_self_block(tmp_path):
    store, goal, _turn = await _fixture(tmp_path, _source_settings(tmp_path, [PULLED]))
    refused = await rr.self_block_refusal(store, goal)
    assert refused is not None and "tool issue open --unit unit-7" in refused


async def test_a_pulled_signal_keeps_repeated_hook_denials_routing(tmp_path):
    store, _goal, turn = await _fixture(tmp_path, _source_settings(tmp_path, [PULLED]))
    service = ChatService(store)
    denials = {"guard": 3}
    assert await service._hook_denial_recoverable(turn, "guard", denials) is True
    assert denials == {"guard": 2}
