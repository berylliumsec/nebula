"""The observe-only state auditor proves claims from durable, indexed records.

A synthetic Core owns one project on a live execution worker. Its worker
reports ``prepared`` while the process row says ``ready``; one routing turn has
an active provider stream and another has none; a tool call still runs on a
turn that settled. The auditor must call each of these what it is, keep its
grace across a revision bump, and clear an observation only when the proof
inputs change.
"""

import pytest
from sqlalchemy import select

from nebula.v3.database import (
    RuntimeResourceRow,
    StateAuditObservationRow,
    StateAuditWorkerRow,
)
from nebula.v3.domain import (
    ChatBackend,
    ChatGoal,
    ChatGoalStatus,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    ProjectHold,
    RiskClass,
    ToolCall,
    ToolCallOrigin,
    ToolCallStatus,
)
from nebula.v3.state_auditor import PROVEN, UNKNOWN, VIOLATION, StateAuditor
from tests.v3.test_deployment_lifecycle import host as host
from tests.v3.test_deployment_lifecycle import worker
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _turn(turn_id, status, backend=ChatBackend.PROVIDER):
    return ChatTurn(
        id=turn_id,
        engagement_id="one",
        session_id="chat",
        model="synthetic-model",
        backend=backend,
        provider_profile_id="synthetic-provider"
        if backend == ChatBackend.PROVIDER
        else None,
        status=status,
    )


def _call(call_id, turn_id, tool_name="workspace.read"):
    return ToolCall(
        id=call_id,
        engagement_id="one",
        run_id="chat-run",
        origin=ToolCallOrigin.CHAT,
        chat_session_id="chat",
        chat_turn_id=turn_id,
        tool_name=tool_name,
        status=ToolCallStatus.RUNNING,
        risk_class=RiskClass.LOCAL_READ,
    )


def _resource(runtime_id, fencing_token, turn_id):
    return RuntimeResourceRow(
        id="provider-turn:" + turn_id,
        project_id="one",
        runtime_id=runtime_id,
        fencing_token=fencing_token,
        kind="provider_turn",
        state="active",
        restoration="durable",
        detail="Synthetic provider stream",
        checkpoint={"turn_id": turn_id, "segment": "s"},
        updated_at_ms=0,
    )


async def test_auditor_proves_and_records_claims_without_repairing(host):
    coordinator, store = host
    runtime_id = await worker(host, "v1")
    lease = await coordinator.coordination.claim_project("one", runtime_id)
    await store.create(
        ChatSession(
            id="chat",
            engagement_id="one",
            title="Synthetic chat",
            model="synthetic-model",
            provider_profile_id="synthetic-provider",
        )
    )
    for turn in (
        _turn("streaming", ChatTurnStatus.ROUTING),
        _turn("silent", ChatTurnStatus.ROUTING),
        _turn("vendor", ChatTurnStatus.ROUTING, ChatBackend.HARNESS),
        _turn("settled", ChatTurnStatus.COMPLETE),
    ):
        await store.create(turn)
    await store.create(_call("orphan-call", "settled"))
    await store.create(_call("command-call", "settled", tool_name="run_command"))
    async with coordinator.database.session() as session:
        session.add(_resource(runtime_id, lease.fencing_token, "streaming"))

    answers = {runtime_id: {"state": "prepared", "activation_started": True}}

    async def worker_status(identity, _timeout):
        return answers[identity]

    auditor = StateAuditor(
        coordinator.database, worker_status=worker_status, grace_seconds=0
    )
    first = await auditor.run_pass()
    verdicts = {(claim.kind, claim.entity_id): claim.outcome for claim in first.claims}
    assert verdicts == {
        ("project_execution", runtime_id): VIOLATION,
        ("provider_turn", "streaming"): PROVEN,
        ("provider_turn", "silent"): VIOLATION,
        ("chat_turn", "vendor"): UNKNOWN,
        ("tool_call", "orphan-call"): VIOLATION,
        ("tool_call", "command-call"): UNKNOWN,
    }
    assert first.counts["provider_turn"] == {
        "checked": 2,
        PROVEN: 1,
        UNKNOWN: 0,
        VIOLATION: 1,
    }
    assert "goal" not in first.pending
    assert {(c.kind, c.entity_id) for c in first.reported} == {
        ("project_execution", runtime_id),
        ("provider_turn", "silent"),
        ("tool_call", "orphan-call"),
    }
    async with coordinator.database.session() as session:
        observed = {
            (row.claim_kind, row.entity_id): row
            for row in await session.scalars(select(StateAuditObservationRow))
        }
        workers = list(await session.scalars(select(StateAuditWorkerRow)))
    # Only violations are kept: a pending proof is not an entity observation.
    assert set(observed) == {
        ("project_execution", runtime_id),
        ("provider_turn", "silent"),
        ("tool_call", "orphan-call"),
    }
    first_seen = observed[("provider_turn", "silent")].first_seen_at_ms
    assert [
        (row.runtime_id, row.execution_state, row.unproven, row.unknown)
        for row in workers
    ] == [(runtime_id, "prepared", 3, 2)]
    # Observe only: nothing the auditor read was changed.
    assert (await store.get(ChatTurn, "silent")).status == ChatTurnStatus.ROUTING
    assert (await store.get(ToolCall, "orphan-call")).status == ToolCallStatus.RUNNING

    # A revision bump keeps the grace; it is not a change of proof inputs.
    silent = await store.get(ChatTurn, "silent")
    await store.update(
        ChatTurn,
        "silent",
        {"content": "still thinking"},
        expected_revision=silent.revision,
    )
    answers[runtime_id] = {"state": "ready"}
    second = await auditor.run_pass()
    assert second.reported == []
    async with coordinator.database.session() as session:
        kept = await session.get(StateAuditObservationRow, ("provider_turn", "silent"))
        assert kept is not None and kept.first_seen_at_ms == first_seen
        assert kept.reported_at_ms is not None
        # The worker finished activating: its observation is cleared.
        assert (
            await session.get(
                StateAuditObservationRow, ("project_execution", runtime_id)
            )
            is None
        )

    # New proof (an active stream) clears the observation.
    async with coordinator.database.session() as session:
        session.add(_resource(runtime_id, lease.fencing_token, "silent"))
    third = await auditor.run_pass()
    assert ("provider_turn", "silent", PROVEN) in {
        (c.kind, c.entity_id, c.outcome) for c in third.claims
    }
    async with coordinator.database.session() as session:
        assert (
            await session.get(StateAuditObservationRow, ("provider_turn", "silent"))
            is None
        )


async def test_an_unanswered_worker_is_unknown_never_a_violation(host):
    coordinator, _store = host
    runtime_id = await worker(host, "v1")
    await coordinator.coordination.claim_project("one", runtime_id)

    async def silent_worker(_identity, _timeout):
        raise TimeoutError

    auditor = StateAuditor(
        coordinator.database, worker_status=silent_worker, grace_seconds=0
    )
    report = await auditor.run_pass()
    assert [(c.kind, c.outcome) for c in report.claims] == [
        ("project_execution", UNKNOWN)
    ]
    assert report.reported == []


async def test_a_running_goal_needs_live_work_unless_its_project_is_held(host):
    coordinator, store = host
    runtime_id = await worker(host, "v1")
    lease = await coordinator.coordination.claim_project("one", runtime_id)
    for chat in ("chat", "idle"):
        await store.create(
            ChatSession(
                id=chat,
                engagement_id="one",
                title="Synthetic " + chat,
                model="synthetic-model",
                provider_profile_id="synthetic-provider",
            )
        )
    await store.create(_turn("streaming", ChatTurnStatus.ROUTING))
    async with coordinator.database.session() as session:
        session.add(_resource(runtime_id, lease.fencing_token, "streaming"))
    for goal_id, chat in (("busy-goal", "chat"), ("stalled-goal", "idle")):
        await store.create(
            ChatGoal(
                id=goal_id,
                engagement_id="one",
                session_id=chat,
                objective="Synthetic objective",
                completion_criteria=["Synthetic evidence is saved"],
                status=ChatGoalStatus.RUNNING,
            )
        )

    async def worker_status(_identity, _timeout):
        return {"state": "ready"}

    auditor = StateAuditor(
        coordinator.database, worker_status=worker_status, grace_seconds=0
    )
    report = await auditor.run_pass()
    goals = {c.entity_id: c.outcome for c in report.claims if c.kind == "goal"}
    assert goals == {"busy-goal": PROVEN, "stalled-goal": VIOLATION}

    # A project hold pauses its goals: none is a claim, and the stalled
    # goal's observation is cleared rather than reported again.
    await store.create(
        ProjectHold(engagement_id="one", reason="Synthetic deployment hold")
    )
    held = await auditor.run_pass()
    assert [c for c in held.claims if c.kind == "goal"] == []
    async with coordinator.database.session() as session:
        assert (
            await session.get(StateAuditObservationRow, ("goal", "stalled-goal"))
            is None
        )


async def test_many_violations_log_one_error_line_per_kind_and_project(
    host, monkeypatch
):
    coordinator, store = host
    runtime_id = await worker(host, "v1")
    await coordinator.coordination.claim_project("one", runtime_id)
    await store.create(
        ChatSession(
            id="chat",
            engagement_id="one",
            title="Synthetic chat",
            model="synthetic-model",
            provider_profile_id="synthetic-provider",
        )
    )
    await store.create(_turn("settled", ChatTurnStatus.COMPLETE))
    for index in range(7):
        await store.create(_call(f"orphan-{index}", "settled"))
    lines = []

    def record(level, _feature, code, _message, **fields):
        lines.append((level, code, fields.get("metadata") or {}))

    monkeypatch.setattr("nebula.v3.state_auditor.record_diagnostic", record)

    async def worker_status(_identity, _timeout):
        return {"state": "ready"}

    auditor = StateAuditor(
        coordinator.database, worker_status=worker_status, grace_seconds=0
    )
    report = await auditor.run_pass()
    assert len(report.reported) == 7
    errors = [meta for level, _code, meta in lines if level == "error"]
    assert [(meta["claim_kind"], meta["violations"]) for meta in errors] == [
        ("tool_call", 7)
    ]
    assert len(errors[0]["sample_entity_ids"]) == 5
    assert {code for level, code, _meta in lines if level == "debug"} == {
        "runtime.state_audit.violation_entity"
    }
    async with coordinator.database.session() as session:
        rows = list(await session.scalars(select(StateAuditObservationRow)))
    assert len(rows) == 7 and all(row.reported_at_ms is not None for row in rows)

    # Already reported: a later pass, even by a restarted auditor, logs nothing.
    lines.clear()
    again = await StateAuditor(
        coordinator.database, worker_status=worker_status, grace_seconds=0
    ).run_pass()
    assert again.reported == []
    assert [line for line in lines if line[0] in {"error", "debug"}] == []
