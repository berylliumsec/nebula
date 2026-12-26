"""Tools may declare a refusal recoverable; Core keeps the goal running.

These pin the protocol (strict parsing from Core-captured results only), the
required scope and verifier, the stall, hook-denial and self-block paths, the
pull path, real progress and the repeat limit, the command limits, and that
nothing changes while the feature is off.
"""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import json
import os
import sys
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

import nebula.v3.chat as chat_module
from nebula.v3 import recoverable_refusal as rr
from nebula.v3.butler_oversight import project_stream_id
from nebula.v3.chat import ChatService, _repeated_hook_denial
from nebula.v3.domain import (
    Approval,
    ApprovalStatus,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    RiskClass,
    utc_now,
)
from nebula.v3.storage import NebulaStore

pytestmark = pytest.mark.anyio

SIGNAL = {
    "schema": "nebula.recoverable_refusal.v1",
    "gate": "example-gate",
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
PASS = [sys.executable, "-c", "raise SystemExit(0)"]
REJECT = [sys.executable, "-c", "raise SystemExit(1)"]


def _on(**extra) -> dict:
    """A valid enabled setting: scope and verifier are both required."""

    return {"enabled": True, "scope": "project", "verifier": PASS, **extra}


def _hook_denial(stderr: str) -> str:
    return json.dumps(
        {
            "status": "denied",
            "tool": "run_command",
            "policy_rule": "project_native_hook",
            "hook_output": {"hook_id": "guard", "stdout": "", "stderr": stderr},
        }
    )


def _marked(signal: dict = SIGNAL) -> str:
    return _hook_denial("refused\nNEBULA_RECOVERABLE_REFUSAL " + json.dumps(signal))


MARKED = _marked()


async def _fixture(tmp_path, settings: dict | None = None, session: dict | None = None):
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
            metadata={"recoverable_refusal": session} if session else {},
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


async def _captured(
    service: ChatService, turn: ChatTurn, result: str, status: str = "denied"
) -> dict:
    entry = {"status": status, "budget_class": "execution", "provider_result": result}
    await service._capture_recoverable_refusals(turn, entry)
    return entry


async def _stall(service: ChatService, turn: ChatTurn):
    prepared = type("Prepared", (), {"turn": turn})()
    return await service._retry_or_remedy(prepared, STALL_ATTEMPTS)


async def _goal(store) -> ChatGoal:
    return await store.get(ChatGoal, "goal-1")


async def _assert_normal_block(store) -> None:
    goal = await _goal(store)
    assert goal.status == ChatGoalStatus.BLOCKED
    assert "no answer" in (goal.blocked_reason or "")


async def _events(store) -> list[dict]:
    return [
        e.payload["metrics"]
        for e in await store.replay_operation_events(project_stream_id("project"))
        if e.event_type == rr.EVENT_TYPE
    ]


# --- protocol --------------------------------------------------------------


def test_signal_parsing_is_strict():
    assert rr.parse_signal(SIGNAL) is not None
    # One stderr marker line, or a structured object anywhere in the result.
    assert [s.gate for s in rr.extract_signals(MARKED)] == ["example-gate"]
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
        assert rr.extract_signals(_marked(broken)) == []
    assert rr.extract_signals("NEBULA_RECOVERABLE_REFUSAL {not json") == []
    # What the model wrote into the call is never a source.
    assert rr.extract_signals({"arguments": {"note": SIGNAL}}) == []


def test_placeholders_fill_in_one_pass():
    values = {"scope": "{goal_id}", "goal_id": "goal-1", "signal_json": "{scope}"}
    assert rr.fill_template(["{scope}", "{signal_json}", "x{goal_id}y"], values) == [
        "{goal_id}",
        "{scope}",
        "xgoal-1y",
    ]


async def test_the_verifier_reads_the_same_signal_in_argv_and_stdin(tmp_path):
    # Placeholder text inside the signal is not expanded again.
    tricky = {**SIGNAL, "unit": "unit-{scope}-{goal_id}"}
    check = "import sys; raise SystemExit(0 if sys.stdin.read() == sys.argv[1] else 1)"
    store, _goal_, turn = await _fixture(
        tmp_path,
        _on(verifier=[sys.executable, "-c", check, "{signal_json}"]),
    )
    entry = await _captured(ChatService(store), turn, _marked(tricky))
    assert rr.RESULT_NOTICE_KEY in entry["provider_result"]


async def test_capture_reads_only_the_recorded_tool_result(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _on())
    service = ChatService(store)
    # The same signal in the model's own call arguments is ignored.
    entry = {
        "status": "complete",
        "budget_class": "execution",
        "arguments": {"text": "NEBULA_RECOVERABLE_REFUSAL " + json.dumps(SIGNAL)},
        "provider_result": json.dumps({"stdout": "ok"}),
    }
    await service._capture_recoverable_refusals(turn, entry)
    assert rr.RESULT_NOTICE_KEY not in entry["provider_result"]
    entry = await _captured(service, turn, MARKED)
    assert entry[rr.TURN_SNAPSHOT_KEY][0]["signal"]["gate"] == "example-gate"
    notice = json.loads(entry["provider_result"])[rr.RESULT_NOTICE_KEY]
    assert "tool issue open --unit unit-7" in notice["instruction"]
    assert (await _goal(store)).metadata[rr.GOAL_STATE_KEY]["entries"]
    assert [(m["stage"], m["origin"]) for m in await _events(store)] == [
        ("captured", "capture")
    ]


# --- settings --------------------------------------------------------------


async def test_off_by_default_changes_nothing(tmp_path):
    store, goal, turn = await _fixture(tmp_path)
    service = ChatService(store)
    entry = await _captured(service, turn, MARKED)
    assert entry["provider_result"] == MARKED
    assert rr.TURN_SNAPSHOT_KEY not in entry
    assert rr.GOAL_STATE_KEY not in (await _goal(store)).metadata
    assert await rr.self_block_refusal(store, goal) is None
    assert (await _stall(service, turn))[:2] == (False, 0.0)
    await _assert_normal_block(store)


async def test_without_the_project_setting_no_conversation_is_read(
    tmp_path, monkeypatch
):
    store, _goal_, _turn = await _fixture(tmp_path, session=_on())
    reads: list[str] = []
    original = store.get

    async def counted(model, entity_id):
        reads.append(model.__name__)
        return await original(model, entity_id)

    monkeypatch.setattr(store, "get", counted)
    assert await rr.load_settings(store, "project", "session") is rr.DISABLED
    assert reads == ["Engagement"]


@pytest.mark.parametrize(
    "settings",
    [
        {"enabled": True, "scope": "project"},
        {"enabled": True, "verifier": PASS},
    ],
)
async def test_enabled_without_scope_and_verifier_is_off(tmp_path, settings):
    store, _goal_, turn = await _fixture(tmp_path, settings)
    service = ChatService(store)
    # Text a model had a command print looks exactly like a tool's signal.
    echoed = json.dumps(
        {"stdout": "NEBULA_RECOVERABLE_REFUSAL " + json.dumps(SIGNAL), "exit_code": 0}
    )
    entry = await _captured(service, turn, echoed, status="complete")
    assert entry["provider_result"] == echoed
    await _stall(service, turn)
    await _assert_normal_block(store)


async def test_a_conversation_cannot_enable_the_feature(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, session=_on())
    service = ChatService(store)
    entry = await _captured(service, turn, MARKED)
    assert entry["provider_result"] == MARKED
    await _stall(service, turn)
    await _assert_normal_block(store)


def test_a_conversation_may_only_make_settings_stricter():
    project = _on(repeat_limit=5, self_block_lookback_turns=3, refuse_self_block=False)
    looser = rr.merge_settings(
        project,
        {
            "enabled": False,
            "repeat_limit": 50,
            "self_block_lookback_turns": 40,
            "verifier_timeout_seconds": 60,
            "refuse_self_block": True,
            "max_no_block_decisions": 500,
            "verifier": REJECT,
            "scope": "other",
        },
    )
    assert looser == rr.merge_settings(project, None)
    assert looser.refuse_self_block is False and looser.verifier == PASS
    stricter = rr.merge_settings(
        _on(),
        {
            "repeat_limit": 2,
            "self_block_lookback_turns": 1,
            "verifier_timeout_seconds": 3,
            "refuse_self_block": False,
            "max_no_block_decisions": 4,
        },
    )
    assert (
        stricter.repeat_limit,
        stricter.self_block_lookback_turns,
        stricter.verifier_timeout_seconds,
        stricter.refuse_self_block,
        stricter.max_no_block_decisions,
        stricter.enabled,
    ) == (2, 1, 3.0, False, 4, True)


# --- stall path ------------------------------------------------------------


async def test_stall_with_a_recoverable_refusal_keeps_the_goal_running(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _on())
    service = ChatService(store)
    await _captured(service, turn, MARKED)
    allowed, _delay, remedy = await _stall(service, turn)
    assert allowed is False and "Do not block the goal" in (remedy or "")
    # The remedy is handed over once and never left behind.
    assert service._recoverable_stall_remedies == {}
    goal = await _goal(store)
    assert goal.status == ChatGoalStatus.RUNNING
    assert goal.consecutive_stalls == 0
    assert "tool issue open --unit unit-7" in goal.guidance_changes[-1].summary


async def test_stall_without_a_signal_still_blocks(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _on())
    service = ChatService(store)
    await _captured(service, turn, _hook_denial("refused, nothing recoverable"))
    await _stall(service, turn)
    await _assert_normal_block(store)


async def test_a_stall_block_survives_a_concurrent_revision_bump(tmp_path, monkeypatch):
    store, _goal_, turn = await _fixture(tmp_path)
    original = store.update
    bumped: list[int] = []

    async def racing(model, entity_id, changes, **kwargs):
        if (
            model is ChatGoal
            and changes.get("status") == ChatGoalStatus.BLOCKED
            and not bumped
        ):
            # A usage charge lands between Core's read and its block write.
            current = await store.get(ChatGoal, entity_id)
            await original(
                ChatGoal,
                entity_id,
                {"metadata": {**current.metadata, "charged": True}},
                expected_revision=current.revision,
            )
            bumped.append(current.revision)
        return await original(model, entity_id, changes, **kwargs)

    monkeypatch.setattr(store, "update", racing)
    await _stall(ChatService(store), turn)
    assert bumped
    await _assert_normal_block(store)


async def test_a_failing_verifier_means_the_old_behaviour(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _on(verifier=REJECT))
    service = ChatService(store)
    entry = await _captured(service, turn, MARKED)
    assert entry["provider_result"] == MARKED
    await _stall(service, turn)
    await _assert_normal_block(store)


async def test_a_confirming_verifier_gets_core_scope_and_goal(tmp_path):
    check = (
        "import json,sys; s=json.load(sys.stdin); "
        "ok = s == json.loads(sys.argv[1]) and sys.argv[2:] == ['project', 'goal-1']; "
        "raise SystemExit(0 if ok else 1)"
    )
    store, _goal_, turn = await _fixture(
        tmp_path,
        _on(
            verifier=[
                sys.executable,
                "-c",
                check,
                "{signal_json}",
                "{scope}",
                "{goal_id}",
            ]
        ),
    )
    entry = await _captured(ChatService(store), turn, MARKED)
    assert rr.RESULT_NOTICE_KEY in entry["provider_result"]


async def test_a_signal_for_another_scope_never_counts(tmp_path):
    # The verifier would pass anything; the scope check still refuses it.
    store, _goal_, turn = await _fixture(tmp_path, _on(scope="other-project"))
    service = ChatService(store)
    entry = await _captured(service, turn, MARKED)
    assert entry["provider_result"] == MARKED
    await _stall(service, turn)
    await _assert_normal_block(store)


async def test_each_no_block_decision_verifies_again(tmp_path):
    flag = tmp_path / "recorded"
    flag.write_text("yes")
    check = f"import os; raise SystemExit(0 if os.path.exists({str(flag)!r}) else 1)"
    store, goal, turn = await _fixture(
        tmp_path, _on(verifier=[sys.executable, "-c", check])
    )
    service = ChatService(store)
    entry = await _captured(service, turn, MARKED)
    assert rr.RESULT_NOTICE_KEY in entry["provider_result"]
    # The pass from capture is not reused; the rejection only means the
    # signal does not count now. It clears nothing.
    flag.unlink()
    assert await rr.self_block_refusal(store, await _goal(store)) is None
    (saved,) = (await _goal(store)).metadata[rr.GOAL_STATE_KEY]["entries"].values()
    assert saved["repeats"] == 1
    await _stall(service, turn)
    await _assert_normal_block(store)


# --- self-block ------------------------------------------------------------


async def test_self_block_is_refused_with_the_remedy(tmp_path):
    store, goal, turn = await _fixture(tmp_path, _on())
    await _captured(ChatService(store), turn, MARKED)
    refused = await rr.self_block_refusal(store, await _goal(store))
    assert refused is not None and "tool issue open --unit unit-7" in refused

    # The project can turn the refusal off.
    project = await store.get(Engagement, "project")
    await store.update(
        Engagement,
        project.id,
        {"metadata": {"recoverable_refusal": _on(refuse_self_block=False)}},
        expected_revision=project.revision,
    )
    assert await rr.self_block_refusal(store, await _goal(store)) is None


async def test_an_operator_wait_block_is_never_refused(tmp_path):
    from nebula.v3.goal_operator_requests import OwnTurnGoalBlocker

    store, goal, turn = await _fixture(tmp_path, _on())
    await _captured(ChatService(store), turn, MARKED)
    current = await _goal(store)
    await store.update(
        ChatGoal,
        goal.id,
        {
            "execution_owner_id": "worker-1",
            "execution_claim_id": turn.id,
            "execution_claimed_at": utc_now(),
        },
        expected_revision=current.revision,
    )
    await OwnTurnGoalBlocker(store, turn.id).goal_action(
        "project",
        {"session_id": "session", "action": "block", "reason": "Waiting on operator"},
    )
    blocked = await _goal(store)
    assert blocked.status == ChatGoalStatus.BLOCKED
    assert blocked.blocked_reason == "Waiting on operator"


# --- hook denials, progress and the repeat limit ---------------------------


async def test_hook_denials_with_a_recoverable_refusal_do_not_end_the_turn(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _on(repeat_limit=5))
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
    store, _goal_, turn = await _fixture(tmp_path, _on(repeat_limit=2))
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
    assert await rr.self_block_refusal(store, await _goal(store)) is None
    await _stall(service, turn)
    goal = await _goal(store)
    assert goal.status == ChatGoalStatus.BLOCKED
    assert goal.blocked_reason == "recoverable refusal not acted on: example-gate"
    assert [m["stage"] for m in await _events(store)] == ["captured", "not_acted_on"]


async def test_unrelated_successful_calls_are_not_progress(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _on(repeat_limit=2))
    service = ChatService(store)
    listing = json.dumps({"stdout": "a.txt\nb.txt", "exit_code": 0})
    for _ in range(3):
        entry = await _captured(service, turn, MARKED)
        # refused -> ls -> refused ...: a listing resolves nothing.
        await _captured(service, turn, listing, status="complete")
    assert rr.RESULT_NOTICE_KEY not in entry["provider_result"]
    (saved,) = (await _goal(store)).metadata[rr.GOAL_STATE_KEY]["entries"].values()
    assert saved["repeats"] == 3
    await _stall(service, turn)
    goal = await _goal(store)
    assert goal.blocked_reason == "recoverable refusal not acted on: example-gate"


async def test_a_covered_refusal_is_progress_and_resets_the_count(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _on(repeat_limit=2))
    service = ChatService(store)
    for _ in range(2):
        await _captured(service, turn, MARKED)
    # The tool reports the remedy applied for the same gate and unit.
    await _captured(
        service, turn, _marked({**SIGNAL, "covered_by": "record-1"}), "complete"
    )
    assert (await _goal(store)).metadata[rr.GOAL_STATE_KEY]["entries"] == {}
    entry = await _captured(service, turn, MARKED)
    assert rr.RESULT_NOTICE_KEY in entry["provider_result"]
    (saved,) = (await _goal(store)).metadata[rr.GOAL_STATE_KEY]["entries"].values()
    assert saved["repeats"] == 1


# --- harness ---------------------------------------------------------------


async def test_a_harness_goal_block_is_refused_while_a_refusal_is_recoverable(
    tmp_path,
):
    from nebula.v3.chat_goals import ChatGoalService, GoalWrite
    from tests.v3 import test_harness_chat_goals as hcg

    store, engagement, _profile, _mcp, adapter, runtime = await hcg._runtime(tmp_path)
    await store.update(
        Engagement,
        engagement.id,
        {
            "metadata": {
                **engagement.metadata,
                "recoverable_refusal": _on(scope="project"),
            }
        },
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


# --- pulled signals --------------------------------------------------------

_SOURCE = (
    "import json,sys; "
    "assert sys.argv[1:3] == ['project', 'goal-1'] and sys.argv[3].endswith('Z'); "
    "print(open(sys.argv[4]).read())"
)


def _source_settings(tmp_path, signals, *, verifier=PASS, **extra) -> dict:
    listing = tmp_path / "refusals.json"
    listing.write_text(json.dumps(signals))
    return _on(
        source=[
            sys.executable,
            "-c",
            _SOURCE,
            "{scope}",
            "{goal_id}",
            "{since}",
            str(listing),
        ],
        verifier=verifier,
        **extra,
    )


async def test_a_verified_pulled_signal_keeps_a_stalled_goal_running(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _source_settings(tmp_path, [SIGNAL]))
    assert (await _stall(ChatService(store), turn))[:2] == (False, 0.0)
    goal = await _goal(store)
    assert goal.status == ChatGoalStatus.RUNNING
    assert "tool issue open --unit unit-7" in goal.guidance_changes[-1].summary
    (entry,) = goal.metadata[rr.GOAL_STATE_KEY]["entries"].values()
    assert entry["origin"] == "source"
    assert [(m["stage"], m["origin"]) for m in await _events(store)] == [
        ("pulled", "source")
    ]


async def test_a_pulled_signal_for_another_scope_is_ignored(tmp_path):
    other = {**SIGNAL, "scope": "other-project"}
    store, _goal_, turn = await _fixture(tmp_path, _source_settings(tmp_path, [other]))
    await _stall(ChatService(store), turn)
    await _assert_normal_block(store)


async def test_a_failing_source_means_the_old_behaviour(tmp_path):
    settings = _source_settings(tmp_path, [SIGNAL])
    settings["source"] = [sys.executable, "-c", "raise SystemExit(2)"]
    store, _goal_, turn = await _fixture(tmp_path, settings)
    await _stall(ChatService(store), turn)
    await _assert_normal_block(store)


async def test_a_pulled_signal_the_verifier_rejects_has_no_effect(tmp_path):
    store, goal, turn = await _fixture(
        tmp_path, _source_settings(tmp_path, [SIGNAL], verifier=REJECT)
    )
    assert await rr.self_block_refusal(store, goal) is None
    await _stall(ChatService(store), turn)
    await _assert_normal_block(store)
    assert not (await _goal(store)).metadata.get(rr.GOAL_STATE_KEY, {}).get("entries")


async def test_pulled_signals_reach_the_repeat_limit(tmp_path):
    store, _goal_, turn = await _fixture(
        tmp_path, _source_settings(tmp_path, [SIGNAL], repeat_limit=2)
    )
    service = ChatService(store)
    for _ in range(2):
        await _stall(service, turn)
        assert (await _goal(store)).status == ChatGoalStatus.RUNNING
    await _stall(service, turn)
    goal = await _goal(store)
    assert goal.status == ChatGoalStatus.BLOCKED
    assert goal.blocked_reason == "recoverable refusal not acted on: example-gate"


async def test_a_source_that_briefly_lists_nothing_does_not_reset(tmp_path):
    store, _goal_, turn = await _fixture(
        tmp_path, _source_settings(tmp_path, [SIGNAL], repeat_limit=5)
    )
    service = ChatService(store)
    await _stall(service, turn)
    (tmp_path / "refusals.json").write_text("[]")
    assert await rr.self_block_refusal(store, await _goal(store)) is None
    (tmp_path / "refusals.json").write_text(json.dumps([SIGNAL]))
    await _stall(service, turn)
    (saved,) = (await _goal(store)).metadata[rr.GOAL_STATE_KEY]["entries"].values()
    assert saved["repeats"] == 2


async def test_a_pulled_signal_refuses_the_self_block(tmp_path):
    store, goal, _turn = await _fixture(tmp_path, _source_settings(tmp_path, [SIGNAL]))
    refused = await rr.self_block_refusal(store, goal)
    assert refused is not None and "tool issue open --unit unit-7" in refused


async def test_a_pulled_signal_keeps_repeated_hook_denials_routing(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _source_settings(tmp_path, [SIGNAL]))
    service = ChatService(store)
    denials = {"guard": 3}
    assert await service._hook_denial_recoverable(turn, "guard", denials) is True
    assert denials == {"guard": 2}


# --- command limits --------------------------------------------------------


async def test_one_decision_shares_one_time_budget(tmp_path):
    slow = [sys.executable, "-c", "import time; time.sleep(5)"]
    signals = [{**SIGNAL, "unit": f"unit-{n}"} for n in range(5)]
    store, goal, turn = await _fixture(
        tmp_path,
        _source_settings(tmp_path, signals, verifier=slow, decision_budget_seconds=1),
    )
    started = time.monotonic()
    assert await rr.self_block_refusal(store, goal) is None
    # Five slow verifiers at 10 s each would take 50 s; the decision stops at 1 s.
    assert time.monotonic() - started < 4


async def test_source_output_is_capped_while_it_is_read(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "_SOURCE_OUTPUT_BYTES", 100_000)
    endless = [
        sys.executable,
        "-c",
        "import sys\nwhile True: sys.stdout.write('x' * 65536); sys.stdout.flush()",
    ]
    settings = rr.merge_settings(_on(source=endless), None)
    started = time.monotonic()
    pulled = await rr.pull_signals(
        settings,
        goal_id="goal-1",
        since=utc_now() - timedelta(minutes=5),
        budget=rr.DecisionBudget(30),
    )
    assert pulled is None
    assert time.monotonic() - started < 5


async def test_a_cancelled_decision_kills_its_command(tmp_path):
    pid_file = tmp_path / "pid"
    sleeper = [
        sys.executable,
        "-c",
        "import os,sys,time; open(sys.argv[1],'w').write(str(os.getpid())); "
        "time.sleep(60)",
        str(pid_file),
    ]
    task = asyncio.ensure_future(
        rr._run(
            sleeper,
            stdin=b"",
            timeout=30,
            max_output=1_000,
            event_code="test.run",
            message="test",
        )
    )
    for _ in range(500):
        if pid_file.exists() and pid_file.read_text():
            break
        await asyncio.sleep(0.01)
    pid = int(pid_file.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


# --- resets and the lifetime cap -------------------------------------------

# Passes only the tool's own record: the real remedy, and no covered_by
# unless the tool recorded one ("record-1").
_RECORD_CHECK = (
    "import json,sys; s=json.load(sys.stdin); "
    "ok = s['remedy']['kind'] == 'issue' and s['covered_by'] in (None, 'record-1'); "
    "raise SystemExit(0 if ok else 1)"
)
RECORD_VERIFIER = [sys.executable, "-c", _RECORD_CHECK]
FORGED = {**SIGNAL, "remedy": {**SIGNAL["remedy"], "kind": "forged"}}


async def test_forged_rejected_signals_never_reset_the_count(tmp_path):
    store, _goal_, turn = await _fixture(
        tmp_path, _on(verifier=RECORD_VERIFIER, repeat_limit=2)
    )
    service = ChatService(store)
    for _ in range(10):
        # The real refusal, then the model echoes a forged one for the same
        # gate and unit, with and without a claimed cover.
        await _captured(service, turn, MARKED)
        await _captured(service, turn, _marked(FORGED), "complete")
        await _captured(
            service,
            turn,
            _marked({**FORGED, "covered_by": "forged-record"}),
            "complete",
        )
    (saved,) = (await _goal(store)).metadata[rr.GOAL_STATE_KEY]["entries"].values()
    assert saved["repeats"] == 10
    await _stall(service, turn)
    goal = await _goal(store)
    assert goal.status == ChatGoalStatus.BLOCKED
    assert goal.blocked_reason == "recoverable refusal not acted on: example-gate"


async def test_a_flaky_verifier_does_not_reset_the_count(tmp_path):
    flag = tmp_path / "up"
    flag.write_text("yes")
    check = f"import os; raise SystemExit(0 if os.path.exists({str(flag)!r}) else 1)"
    store, _goal_, turn = await _fixture(
        tmp_path, _on(verifier=[sys.executable, "-c", check])
    )
    service = ChatService(store)
    await _captured(service, turn, MARKED)
    flag.unlink()
    # Rejected now: no decision, and nothing cleared.
    assert await rr.self_block_refusal(store, await _goal(store)) is None
    await _captured(service, turn, MARKED)
    flag.write_text("yes")
    await _captured(service, turn, MARKED)
    (saved,) = (await _goal(store)).metadata[rr.GOAL_STATE_KEY]["entries"].values()
    assert saved["repeats"] == 2


async def test_a_verified_cover_resets_the_count(tmp_path):
    store, _goal_, turn = await _fixture(
        tmp_path, _on(verifier=RECORD_VERIFIER, repeat_limit=2)
    )
    service = ChatService(store)
    for _ in range(3):
        await _captured(service, turn, MARKED)
    await _captured(
        service, turn, _marked({**SIGNAL, "covered_by": "record-1"}), "complete"
    )
    assert (await _goal(store)).metadata[rr.GOAL_STATE_KEY]["entries"] == {}
    entry = await _captured(service, turn, MARKED)
    assert rr.RESULT_NOTICE_KEY in entry["provider_result"]


async def test_the_lifetime_cap_blocks_the_goal(tmp_path):
    store, _goal_, turn = await _fixture(
        tmp_path, _on(repeat_limit=100, max_no_block_decisions=2)
    )
    service = ChatService(store)
    notices = []
    for _ in range(3):
        entry = await _captured(service, turn, MARKED)
        notices.append(rr.RESULT_NOTICE_KEY in entry["provider_result"])
    assert notices == [True, True, False]
    # A covered refusal clears its entry but never the lifetime count.
    await _captured(
        service, turn, _marked({**SIGNAL, "covered_by": "record-1"}), "complete"
    )
    await _captured(service, turn, MARKED)
    await _stall(service, turn)
    goal = await _goal(store)
    assert goal.status == ChatGoalStatus.BLOCKED
    assert goal.blocked_reason == "recoverable refusal budget exhausted"
    assert goal.metadata[rr.GOAL_STATE_KEY]["no_block_decisions"] == 2


async def test_a_stall_block_retries_through_repeated_conflicts(tmp_path, monkeypatch):
    store, _goal_, turn = await _fixture(tmp_path)
    original = store.update
    bumps: list[int] = []

    async def racing(model, entity_id, changes, **kwargs):
        if (
            model is ChatGoal
            and changes.get("status") == ChatGoalStatus.BLOCKED
            and len(bumps) < 3
        ):
            current = await store.get(ChatGoal, entity_id)
            await original(
                ChatGoal,
                entity_id,
                {"metadata": {**current.metadata, "charged": len(bumps)}},
                expected_revision=current.revision,
            )
            bumps.append(current.revision)
        return await original(model, entity_id, changes, **kwargs)

    monkeypatch.setattr(store, "update", racing)
    await _stall(ChatService(store), turn)
    assert len(bumps) == 3
    await _assert_normal_block(store)


# --- scope prefixes --------------------------------------------------------

SUB = {**SIGNAL, "scope": "project:alpha"}


async def test_a_signal_under_the_scope_prefix_counts(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _on(scope="project:*"))
    entry = await _captured(ChatService(store), turn, _marked(SUB))
    assert rr.RESULT_NOTICE_KEY in entry["provider_result"]


async def test_a_signal_outside_the_scope_prefix_is_ignored(tmp_path):
    store, _goal_, turn = await _fixture(tmp_path, _on(scope="project:*"))
    service = ChatService(store)
    for outside in ("other:alpha", "project", "projectx:alpha"):
        signal = {**SIGNAL, "scope": outside}
        entry = await _captured(service, turn, _marked(signal))
        assert rr.RESULT_NOTICE_KEY not in entry["provider_result"], outside
    await _stall(service, turn)
    await _assert_normal_block(store)


@pytest.mark.parametrize("scope", ["*", " *"])
def test_a_bare_scope_prefix_is_invalid(scope):
    assert rr.merge_settings(_on(scope=scope), None) is rr.DISABLED


async def test_the_verifier_receives_the_signal_scope_and_the_setting(tmp_path):
    check = (
        "import sys; "
        "raise SystemExit(0 if sys.argv[1:] == ['project:alpha', 'project:*'] else 1)"
    )
    store, _goal_, turn = await _fixture(
        tmp_path,
        _on(
            scope="project:*",
            verifier=[sys.executable, "-c", check, "{scope}", "{scope_setting}"],
        ),
    )
    entry = await _captured(ChatService(store), turn, _marked(SUB))
    assert rr.RESULT_NOTICE_KEY in entry["provider_result"]


async def test_the_source_receives_the_scope_prefix(tmp_path):
    listing = tmp_path / "refusals.json"
    listing.write_text(json.dumps([SUB]))
    source = (
        "import sys; assert sys.argv[1:3] == ['project:', 'project:*']; "
        "print(open(sys.argv[3]).read())"
    )
    store, _goal_, turn = await _fixture(
        tmp_path,
        _on(
            scope="project:*",
            source=[
                sys.executable,
                "-c",
                source,
                "{scope}",
                "{scope_setting}",
                str(listing),
            ],
        ),
    )
    assert (await _stall(ChatService(store), turn))[:2] == (False, 0.0)
    assert (await _goal(store)).status == ChatGoalStatus.RUNNING


# --- results that arrive after a wait --------------------------------------


@pytest.mark.parametrize("path", ["approval", "background command"])
async def test_a_result_that_followed_a_wait_is_captured_once(tmp_path, path):
    store, _goal_, turn = await _fixture(tmp_path, _on())
    service = ChatService(store)
    output = {"stderr": "NEBULA_RECOVERABLE_REFUSAL " + json.dumps(SIGNAL)}
    entry = {
        "step": 0,
        "tool_call_id": "call-1",
        "name": "run_command",
        "arguments": {},
        "budget_class": "execution",
        "provider_result": "",
    }
    if path == "approval":
        approval = await store.create(
            Approval(
                engagement_id="project",
                run_id=turn.id,
                exact_request={},
                risk_class=RiskClass.LOCAL_READ,
                policy_rationale="Operator approval",
                requested_by="chat-assistant",
                status=ApprovalStatus.APPROVED,
                decided_by="operator",
                decided_at=utc_now(),
            )
        )
        turn = await service._save_tool_step(
            turn,
            {**entry, "status": "waiting_approval"},
            status=ChatTurnStatus.WAITING_APPROVAL,
            approval_id=approval.id,
        )
        result = SimpleNamespace(
            receipt=None,
            exit_code=0,
            execution={},
            output={},
            evidence_ids=[],
            result_artifact_id=None,
            model_result=lambda: dict(output),
        )

        async def invoke(*_args, **_kwargs):
            return result

        service._invoke_tool_broker = invoke
        components = SimpleNamespace(
            broker=None,
            scope=None,
            workspace=tmp_path,
            specs={"run_command": SimpleNamespace(risk_class=RiskClass.LOCAL_READ)},
        )
        prepared = SimpleNamespace(
            tool_manifest=None, tool_source_profiles=None, turn=turn
        )

        async def finish():
            async for _ in service._resume_pending_call(prepared, turn, components):
                pass
    else:
        waiting = {**entry, "status": "waiting_callback", "process_id": "process-1"}
        turn = await service._save_tool_step(
            turn, waiting, status=ChatTurnStatus.WAITING_CALLBACK
        )

        async def posted(*_args, **_kwargs):
            return {**output, "summary": "refused"}, True

        service._finalize_callback_tool_call = posted

        async def finish():
            await service._materialize_callback_result(
                turn, waiting, None, callback_received=True
            )

    # Two wakes of the same wait read the same result.
    await asyncio.gather(*(finish() for _ in range(2 if path != "approval" else 1)))

    turn = await store.get(ChatTurn, turn.id)
    (saved,) = await service._turn_history(turn)
    notice = json.loads(saved["provider_result"])[rr.RESULT_NOTICE_KEY]
    assert "tool issue open --unit unit-7" in notice["instruction"]
    # Reading it again, as after a restart before the step was saved, too.
    await rr.capture(store, turn, output, tool_call_id="call-1")
    state = (await _goal(store)).metadata[rr.GOAL_STATE_KEY]
    (counted,) = state["entries"].values()
    assert counted["repeats"] == 1
    assert state["no_block_decisions"] == 1
    assert [m["stage"] for m in await _events(store)] == ["captured"]
    # Another call with the same refusal is a repeat.
    await rr.capture(store, turn, output, tool_call_id="call-2")
    state = (await _goal(store)).metadata[rr.GOAL_STATE_KEY]
    assert next(iter(state["entries"].values()))["repeats"] == 2
