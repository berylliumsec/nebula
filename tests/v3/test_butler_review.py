"""Focused semantic-review selection, evidence, and replay contracts."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from tests.v3.async_test_support import AsyncTestClient as TestClient

import nebula.v3.butler_oversight as oversight
import nebula.v3.butler_review as semantic_review
from nebula.v3.butler_oversight import (
    ButlerEvidenceRef,
    ButlerOversightService,
    GoalAttentionReport,
    GoalProgressReport,
    butler_router,
    ingest_agent_report,
    project_stream_id,
)
from nebula.v3.butler_review import (
    MEANINGFUL_EVENTS,
    ButlerReviewOutput,
    ButlerReviewResult,
    ProviderButlerReviewer,
    build_review_packet,
    decision_id,
    is_meaningful_event,
    review_pending,
)
from nebula.v3.butler_memory import ButlerMemoryService
from nebula.v3.butler_authority import policy_id
from nebula.v3.butler_precedent import read_precedents
from nebula.v3.butler_recovery import ButlerRecoveryService
from nebula.v3.chat_goals import ChatGoalService, GoalCreate, GoalUpdate, GoalWrite
from nebula.v3.domain import (
    ButlerAuthorityPolicy,
    ButlerDecision,
    ButlerIncident,
    ButlerProjectState,
    ButlerRecoveryCase,
    ChatBackend,
    ChatGoal,
    ChatMessage,
    ChatRole,
    ChatSession,
    ChatTokenUsage,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    HarnessKind,
    HarnessProfile,
    ProviderPrivacy,
    ProviderProfile,
    utc_now,
)
from nebula.v3.providers import ModelResponse, ModelUsage
from nebula.v3.storage import NebulaStore
from tests.v3.test_chat import FakeProvider


async def test_completed_turn_has_precedent_query_before_semantic_review():
    class Memory:
        async def list(self, project_id, *, limit, scope):
            assert (project_id, limit, scope) == ("project", 2, "global_preference")
            return SimpleNamespace(items=[])

        async def search(self, project_id, query, *, limit):
            assert project_id == "project" and limit == 3
            assert "completed investigation" in query
            return SimpleNamespace(
                items=[], index_status=SimpleNamespace(state="lexical_fallback")
            )

    snapshot = await read_precedents(Memory(), "project", "agent.turn_completed")
    assert snapshot.index_state == "lexical_fallback" and snapshot.items == []


@pytest.mark.parametrize(
    "signal",
    [
        "review.agent_requested",
        "review.approval_requested",
        "review.question_requested",
        "review.queue_requested",
        "a.signal_without_its_own_query",
    ],
)
async def test_every_butler_check_signal_reads_precedent(signal):
    from nebula.v3.butler_recovery import IMMEDIATE_EVENTS, PERIODIC_EVENTS

    queries = []

    class Memory:
        async def list(self, project_id, *, limit, scope):
            return SimpleNamespace(items=[])

        async def search(self, project_id, query, *, limit):
            queries.append(query)
            return SimpleNamespace(
                items=[], index_status=SimpleNamespace(state="lexical_fallback")
            )

    snapshot = await read_precedents(Memory(), "project", signal)
    assert snapshot.items == [] and queries and queries[0].strip()
    for event in (IMMEDIATE_EVENTS | PERIODIC_EVENTS) - {
        "butler.global_periodic_check"
    }:
        await read_precedents(Memory(), "project", event)


async def _setup(tmp_path, *, child_budget=None):
    path = tmp_path / "semantic-review.db"
    store = NebulaStore(path)
    (await store.create(Engagement(id="project", name="Project")))
    (
        await store.create(
            ProviderProfile(
                id="provider",
                name="Local provider",
                provider_type="openai-compatible",
                is_local=True,
                model_allowlist=["model-a"],
            )
        )
    )
    (
        await store.create(
            ChatSession(
                id="session",
                engagement_id="project",
                title="Research goal",
                provider_profile_id="provider",
                model="model-a",
            )
        )
    )
    goals = ChatGoalService(store)
    draft = await goals.create(
        "session",
        GoalCreate(
            objective="Investigate the observed response",
            completion_criteria=["Reproduce the response with evidence"],
            plan=["Probe the candidate input"],
            child_budget=child_budget,
        ),
    )
    goal = await goals.write(
        "session", GoalWrite(expected_revision=draft.revision, action="start")
    )
    worker = ButlerOversightService(store)
    assert await worker.replay_project("project")
    return path, store, goals, goal, worker


async def _events(store):
    return await store.replay_operation_events(project_stream_id("project"))


async def _plan_edit(goals, goal):
    return await goals.update(
        goal.session_id,
        GoalUpdate(
            expected_revision=goal.revision,
            objective=goal.objective,
            completion_criteria=goal.completion_criteria,
            plan=["Probe the candidate input", "Compare with a control"],
            token_budget=goal.token_budget,
            time_budget_seconds=goal.time_budget_seconds,
            step_budget=goal.step_budget,
            child_budget=goal.child_budget,
        ),
    )


class CitingReviewer:
    def __init__(self, *, choice="observe", invalid_citation=False):
        self.calls = []
        self.choice = choice
        self.invalid_citation = invalid_citation

    async def review(self, packet):
        self.calls.append(packet)
        refs = packet.evidence_refs[:1]
        if self.invalid_citation:
            refs = [ButlerEvidenceRef(kind="goal", id="other", project_id="elsewhere")]
        return ButlerReviewResult(
            output=ButlerReviewOutput(
                choice=self.choice,
                summary="The revised plan has a concrete control comparison.",
                reason="The saved goal plan now includes a discriminating control step.",
                impact="The next result can separate two explanations.",
                next_action="Continue watching the next checkpoint.",
                why_now="The next step could change the investigation direction."
                if self.choice == "escalate"
                else "",
                evidence_refs=refs,
            ),
            provider_id="provider",
            model="model-a",
            input_tokens=40,
            output_tokens=15,
        )


def test_meaningful_event_filter_is_narrow():
    assert MEANINGFUL_EVENTS == {
        "agent.progress_reported",
        "agent.attention_reported",
        "agent.plan_changed",
        "goal.plan_changed",
        "goal.blocked",
        "goal.completion_review_requested",
        "goal.completed",
        "goal.read_only_tool_failures_repeated",
    }
    assert is_meaningful_event(type("Event", (), {"event_type": "goal.blocked"})())
    assert not is_meaningful_event(
        type("Event", (), {"event_type": "resource.openrouter_balance_observed"})()
    )


async def test_plan_change_event_is_atomic_and_skips_budget_only_edit(
    tmp_path, monkeypatch
):
    _, store, goals, goal, _ = await _setup(tmp_path)
    before = len((await _events(store)))
    changed = await _plan_edit(goals, goal)
    event = (await _events(store))[-1]
    assert len((await _events(store))) == before + 1
    assert event.event_type == "goal.plan_changed"
    assert event.payload["metrics"]["plan_changed"] is True

    same_plan = await goals.update(
        changed.session_id,
        GoalUpdate(
            expected_revision=changed.revision,
            objective=changed.objective,
            completion_criteria=changed.completion_criteria,
            plan=changed.plan,
            token_budget=1000,
        ),
    )
    assert same_plan.token_budget == 1000
    assert len((await _events(store))) == before + 1

    def fail(*_args, **_kwargs):
        raise RuntimeError("event unavailable")

    monkeypatch.setattr(oversight, "_append_project_event", fail)
    with pytest.raises(RuntimeError, match="event unavailable"):
        (
            await goals.update(
                same_plan.session_id,
                GoalUpdate(
                    expected_revision=same_plan.revision,
                    objective=same_plan.objective,
                    completion_criteria=same_plan.completion_criteria,
                    plan=[*same_plan.plan, "A third step"],
                    token_budget=1000,
                ),
            )
        )
    assert (await store.get(ChatGoal, same_plan.id)).plan == same_plan.plan


async def test_review_packet_is_bounded_and_contains_core_citations(tmp_path):
    _, store, goals, goal, _ = await _setup(tmp_path)
    await _plan_edit(goals, goal)
    event = (await _events(store))[-1]
    packet = await build_review_packet(store, "project", event)
    assert packet.event_type == "goal.plan_changed"
    assert packet.objective == goal.objective
    assert packet.source_verification_state == "core_observed"
    assert packet.evidence_refs == [
        ButlerEvidenceRef(kind="goal", id=goal.id, project_id="project")
    ]
    assert len(packet.model_dump_json().encode()) <= 16_000
    with pytest.raises(Exception, match="another project"):
        (await build_review_packet(store, "other", event))


async def test_precedent_packet_is_bounded_and_excludes_foreign_project_memory(
    tmp_path,
):
    memory = ButlerMemoryService(tmp_path / "precedent.db")
    preference = await memory.capture_operator_preference(
        "other-project",
        "Always ask the parent before changing a goal.",
        source_ref="other-project-private-source",
    )
    foreign = await memory.capture_verified_lesson(
        "other-project",
        "Record the other project's private checkpoint before continuing.",
        source_ref="other-project-private-result",
        verification_state="verified",
    )
    assert preference is not None
    snapshot = await read_precedents(memory, "project", "goal.blocked")
    assert [item.id for item in snapshot.items] == [preference.id]
    assert foreign.id not in [item.id for item in snapshot.items]
    assert "other-project-private-source" not in snapshot.model_dump_json()
    assert "other-project-private-result" not in snapshot.model_dump_json()
    assert len(snapshot.items) <= 4


async def test_review_decision_survives_restart_without_duplicate_model_call(tmp_path):
    path, store, goals, goal, worker = await _setup(tmp_path)
    await _plan_edit(goals, goal)
    candidate = (await _events(store))[-1]
    reviewer = CitingReviewer(choice="steer")
    saved = await review_pending(store, "project", worker.worker_id, reviewer)
    assert saved is not None
    assert saved.id == decision_id("project", candidate.id)
    assert saved.choice == "steer"
    assert saved.status == "reviewed"
    assert saved.evidence_refs == [
        {"kind": "goal", "id": goal.id, "project_id": "project"}
    ]
    assert saved.input_tokens == 40
    assert len(reviewer.calls) == 1
    assert (await review_pending(store, "project", worker.worker_id, reviewer)) is None
    assert len(reviewer.calls) == 1
    assert [item.event_type for item in (await _events(store))].count(
        "butler.decision_recorded"
    ) == 1

    restarted = NebulaStore(path)
    (
        await restarted.update(
            ButlerProjectState,
            oversight.project_state_id("project"),
            {"lease_expires_at": utc_now() - timedelta(seconds=1)},
        )
    )
    second = ButlerOversightService(restarted)
    assert await second.replay_project("project")
    assert (
        await review_pending(restarted, "project", second.worker_id, reviewer)
    ) is None
    assert len(reviewer.calls) == 1
    assert (
        await restarted.get(ButlerDecision, saved.id)
    ).source_event_id == candidate.id


async def test_escalation_opens_one_project_incident_with_cited_evidence_and_replays_cleanly(
    tmp_path,
):
    path, store, goals, goal, worker = await _setup(tmp_path)
    (await store.create(Engagement(id="other-project", name="Other Project")))
    await _plan_edit(goals, goal)
    reviewer = CitingReviewer(choice="escalate")

    first = await review_pending(store, "project", worker.worker_id, reviewer)
    assert first is not None and first.choice == "escalate"
    incidents = await store.find_entities(ButlerIncident, {}, engagement_id="project")
    assert len(incidents) == 1
    incident = incidents[0]
    assert incident.source == "semantic_review"
    assert incident.verification_state == "model_assessed"
    assert incident.status == "open"
    assert incident.goal_ids == [goal.id]
    assert incident.session_ids == [goal.session_id]
    assert {
        (ref["kind"], ref["id"], ref["project_id"]) for ref in incident.evidence_refs
    } == {
        ("decision", first.id, "project"),
        ("goal", goal.id, "project"),
    }
    assert any("saved goal plan" in item for item in incident.evidence_summary)
    assert any("Why now" in item for item in incident.evidence_summary)
    assert (await store.count_entities(ChatMessage, engagement_id="project")) == 0

    app = FastAPI()
    app.include_router(butler_router(worker), prefix="/api/v1")
    client = TestClient(app)
    project_overview = (
        await client.get("/api/v1/engagements/project/butler/overview")
    ).json()
    other_overview = (
        await client.get("/api/v1/engagements/other-project/butler/overview")
    ).json()
    assert project_overview["summary"]["open_incidents"] == 1
    assert project_overview["incidents"][0]["id"] == incident.id
    assert other_overview["summary"]["open_incidents"] == 0
    assert other_overview["incidents"] == []
    assert (
        await store.count_entities(ButlerIncident, engagement_id="other-project")
    ) == 0

    restarted = NebulaStore(path)
    (
        await restarted.update(
            ButlerProjectState,
            oversight.project_state_id("project"),
            {"lease_expires_at": utc_now() - timedelta(seconds=1)},
        )
    )
    second_worker = ButlerOversightService(restarted)
    assert await second_worker.replay_project("project")
    assert (
        await review_pending(restarted, "project", second_worker.worker_id, reviewer)
    ) is None
    assert len(reviewer.calls) == 1
    assert (
        await restarted.count_entities(ButlerIncident, engagement_id="project")
    ) == 1
    assert [item.event_type for item in (await _events(restarted))].count(
        "incident.opened"
    ) == 1


async def test_saved_agent_reply_does_not_wake_butler(tmp_path):
    """A reply asking for review in prose is not a Watch event or a check case."""
    _, store, _, goal, worker = await _setup(tmp_path)
    policy = await store.create(
        ButlerAuthorityPolicy(
            id=policy_id("project"), engagement_id="project", authority="act"
        )
    )
    turn = await store.create(
        ChatTurn(
            engagement_id="project",
            session_id=goal.session_id,
            goal_id=goal.id,
            provider_profile_id="provider",
            model="model-a",
        )
    )
    message = await store.create(
        ChatMessage(
            engagement_id="project",
            session_id=goal.session_id,
            sequence=1,
            role=ChatRole.ASSISTANT,
            content="Please review this evidence and decide whether I should continue.",
        )
    )
    (
        await store.update(
            ChatTurn,
            turn.id,
            {"status": ChatTurnStatus.COMPLETE, "final_message_id": message.id},
            expected_revision=turn.revision,
        )
    )

    reviewer = CitingReviewer(choice="escalate")
    assert await review_pending(store, "project", worker.worker_id, reviewer) is None
    assert reviewer.calls == []
    recovery = ButlerRecoveryService(store)
    await recovery.capture_events("project", worker.worker_id)
    assert (
        await store.find_entities(ButlerRecoveryCase, {}, engagement_id="project") == []
    )
    assert policy.authority == "act"


async def test_repeated_escalation_updates_existing_concern_without_duplicate(tmp_path):
    _, store, goals, goal, worker = await _setup(tmp_path)
    reviewer = CitingReviewer(choice="escalate")
    first_plan = await _plan_edit(goals, goal)
    first = await review_pending(store, "project", worker.worker_id, reviewer)
    assert first is not None
    (
        await store.update(
            ButlerProjectState,
            oversight.project_state_id("project"),
            {"last_review_requested_at": utc_now() - timedelta(minutes=1)},
        )
    )
    (
        await goals.update(
            first_plan.session_id,
            GoalUpdate(
                expected_revision=first_plan.revision,
                objective=first_plan.objective,
                completion_criteria=first_plan.completion_criteria,
                plan=[*first_plan.plan, "Check an independent sample"],
            ),
        )
    )
    second = await review_pending(store, "project", worker.worker_id, reviewer)
    assert second is not None and second.id != first.id
    incidents = await store.find_entities(ButlerIncident, {}, engagement_id="project")
    assert len(incidents) == 1
    assert {
        ref["id"] for ref in incidents[0].evidence_refs if ref["kind"] == "decision"
    } == {
        first.id,
        second.id,
    }
    event_types = [item.event_type for item in (await _events(store))]
    assert event_types.count("incident.opened") == 1
    assert event_types.count("incident.updated") == 1


async def test_slow_review_runs_beside_oversight_and_keeps_its_lease(
    tmp_path, monkeypatch
):
    import anyio

    # A review that outlasts the oversight lease must neither stall the
    # project loop nor lose the lease its decision is written under.
    monkeypatch.setattr(oversight, "LEASE_DURATION", timedelta(seconds=1.5))
    monkeypatch.setattr(oversight, "PROJECT_RECHECK_SECONDS", 0.05)
    _, store, goals, goal, worker = await _setup(tmp_path)
    await _plan_edit(goals, goal)
    started = anyio.Event()
    release = anyio.Event()
    finished = anyio.Event()

    class SlowReviewer(CitingReviewer):
        async def review(self, packet):
            started.set()
            await release.wait()
            try:
                return await super().review(packet)
            finally:
                finished.set()

    class CountingAuthority:
        passes = 0

        async def process_project(self, project_id, worker_id):
            CountingAuthority.passes += 1

    worker.reviewer = SlowReviewer(choice="steer")
    worker.authority_service = CountingAuthority()
    await worker.startup()
    try:
        with anyio.fail_after(5):
            await started.wait()
        passes_at_start = CountingAuthority.passes
        await anyio.sleep(3.0)
        assert CountingAuthority.passes > passes_at_start
        release.set()
        with anyio.fail_after(5):
            while not await store.count_entities(
                ButlerDecision, engagement_id="project"
            ):
                await anyio.sleep(0.05)
    finally:
        release.set()
        if started.is_set():
            # Let the review settle so shutdown never cancels it mid-write.
            with anyio.fail_after(5):
                await finished.wait()
            await anyio.sleep(0.2)
        await worker.shutdown()
    [saved] = [
        item
        async for item in store.iter_readable_entities(ButlerDecision)
        if item.engagement_id == "project"
    ]
    assert saved.choice == "steer"
    assert len(worker.reviewer.calls) == 1


async def test_expired_review_lease_cannot_record_escalation(tmp_path):
    _, store, goals, goal, worker = await _setup(tmp_path)
    await _plan_edit(goals, goal)

    class ExpiringReviewer(CitingReviewer):
        async def review(self, packet):
            result = await super().review(packet)
            (
                await store.update(
                    ButlerProjectState,
                    oversight.project_state_id("project"),
                    {"lease_expires_at": utc_now() - timedelta(seconds=1)},
                )
            )
            return result

    saved = await review_pending(
        store, "project", worker.worker_id, ExpiringReviewer(choice="escalate")
    )
    assert saved is None
    assert (await store.count_entities(ButlerDecision, engagement_id="project")) == 0
    assert (await store.count_entities(ButlerIncident, engagement_id="project")) == 0
    assert [item.event_type for item in (await _events(store))].count(
        "butler.decision_recorded"
    ) == 0


async def test_incident_write_failure_rolls_back_decision_and_review_cursor(
    tmp_path, monkeypatch
):
    _, store, goals, goal, worker = await _setup(tmp_path)
    await _plan_edit(goals, goal)
    original = semantic_review._append_project_event

    def fail_on_incident(*args, **kwargs):
        if kwargs["event_type"] == "incident.opened":
            raise RuntimeError("incident event unavailable")
        return original(*args, **kwargs)

    monkeypatch.setattr(semantic_review, "_append_project_event", fail_on_incident)
    with pytest.raises(RuntimeError, match="incident event unavailable"):
        (
            await review_pending(
                store, "project", worker.worker_id, CitingReviewer(choice="escalate")
            )
        )
    assert (await store.count_entities(ButlerDecision, engagement_id="project")) == 0
    assert (await store.count_entities(ButlerIncident, engagement_id="project")) == 0
    assert (
        await store.get(ButlerProjectState, oversight.project_state_id("project"))
    ).last_review_sequence == 0
    assert [item.event_type for item in (await _events(store))].count(
        "butler.decision_recorded"
    ) == 0

    monkeypatch.setattr(semantic_review, "_append_project_event", original)
    saved = await review_pending(
        store, "project", worker.worker_id, CitingReviewer(choice="escalate")
    )
    assert saved is not None and saved.choice == "escalate"
    assert (await store.count_entities(ButlerIncident, engagement_id="project")) == 1


async def test_same_goal_plan_burst_is_coalesced_into_one_review(tmp_path):
    _, store, goals, goal, worker = await _setup(tmp_path)
    first = await _plan_edit(goals, goal)
    second = await goals.update(
        first.session_id,
        GoalUpdate(
            expected_revision=first.revision,
            objective=first.objective,
            completion_criteria=first.completion_criteria,
            plan=[*first.plan, "Check the alternate path"],
        ),
    )
    candidate = (await _events(store))[-1]
    reviewer = CitingReviewer()
    saved = await review_pending(store, "project", worker.worker_id, reviewer)
    assert saved is not None
    assert saved.source_event_id == candidate.id
    assert reviewer.calls[0].current_plan[-1] == "Check the alternate path"
    assert (
        await store.get(ButlerProjectState, oversight.project_state_id("project"))
    ).last_review_sequence == candidate.sequence
    assert (await store.get(ChatGoal, second.id)).plan == second.plan


@pytest.mark.parametrize("attention_first", [True, False])
async def test_attention_report_is_review_boundary_even_with_adjacent_plan_change(
    tmp_path, attention_first
):
    _, store, goals, goal, worker = await _setup(tmp_path)
    turn = await store.create(
        ChatTurn(
            id="attention-turn",
            engagement_id="project",
            session_id=goal.session_id,
            goal_id=goal.id,
            provider_profile_id="provider",
            model="model-a",
            status=ChatTurnStatus.ROUTING,
            tools_enabled=True,
        )
    )

    async def report_attention():
        (
            await ingest_agent_report(
                store,
                turn_id=turn.id,
                idempotency_key="urgent-machine",
                body=GoalAttentionReport(
                    condition="machine_unreachable",
                    machine="target.example",
                    symptom="The connection timed out.",
                    impact="The check cannot continue.",
                    evidence=["Three attempts timed out."],
                    attempted_recovery="Retried once.",
                    urgency="urgent",
                    help_requested="Check whether the machine is available.",
                ),
                source="provider_tool",
            )
        )

    if attention_first:
        (await report_attention())
        await _plan_edit(goals, goal)
    else:
        await _plan_edit(goals, goal)
        (await report_attention())
    attention_event = next(
        event
        for event in (await _events(store))
        if event.event_type == "agent.attention_reported"
    )
    reviewer = CitingReviewer(choice="steer")
    saved = await review_pending(store, "project", worker.worker_id, reviewer)
    assert saved is not None
    assert saved.source_event_id == attention_event.id
    assert saved.source_event_type == "agent.attention_reported"
    assert reviewer.calls[0].source_verification_state == "agent_reported"


async def test_overview_exposes_project_decision_and_pages_history(tmp_path):
    _, store, goals, goal, worker = await _setup(tmp_path)
    await _plan_edit(goals, goal)
    saved = await review_pending(store, "project", worker.worker_id, CitingReviewer())
    app = FastAPI()
    app.include_router(butler_router(worker), prefix="/api/v1")
    client = TestClient(app)
    route = "/api/v1/engagements/project/butler/overview"
    first = (await client.get(route)).json()
    assert first["summary"]["decisions"] == 1
    assert first["decisions"][0]["id"] == saved.id
    assert first["decisions"][0]["evidence_refs"][0]["project_id"] == "project"
    assert first["next_decision_offset"] is None
    second = (await client.get(route, params={"decision_offset": 1})).json()
    assert second["decisions"] == []
    assert second["summary"]["decisions"] == 1


async def test_child_review_records_observation_without_messaging_child(tmp_path):
    _, store, goals, parent, worker = await _setup(tmp_path, child_budget=1)
    child = await goals.start_child(
        parent.session_id,
        GoalCreate(objective="Check one hypothesis", completion_criteria=["Result"]),
    )
    child = await goals.write(
        child.session_id, GoalWrite(expected_revision=child.revision, action="start")
    )
    assert await worker.replay_project("project")
    await _plan_edit(goals, child)
    review = CitingReviewer(choice="ask")
    saved = await review_pending(store, "project", worker.worker_id, review)
    assert saved is not None
    assert saved.actor_role == "subagent"
    assert review.calls[0].actor_role == "subagent"
    assert (await store.count_entities(ChatMessage, engagement_id="project")) == 0
    assert (await store.count_entities(ButlerDecision, engagement_id="project")) == 1


async def test_invalid_model_citation_becomes_unavailable_without_foreign_evidence(
    tmp_path,
):
    _, store, goals, goal, worker = await _setup(tmp_path)
    await _plan_edit(goals, goal)
    saved = await review_pending(
        store,
        "project",
        worker.worker_id,
        CitingReviewer(invalid_citation=True),
    )
    assert saved is not None
    assert saved.status == "unavailable"
    assert saved.reason == "invalid_evidence_citation"
    assert all(ref["project_id"] == "project" for ref in saved.evidence_refs)
    assert (await store.count_entities(ButlerIncident, engagement_id="project")) == 0


async def test_provider_reviewer_uses_goal_runtime_without_chat_mutation(tmp_path):
    _, store, goals, goal, worker = await _setup(tmp_path)
    await _plan_edit(goals, goal)
    chat_before = await store.get(ChatSession, goal.session_id)

    class ReviewProvider(FakeProvider):
        async def complete(self, request):
            self.requests.append(request)
            payload = {
                "choice": "observe",
                "summary": "The new control is useful.",
                "reason": "The plan compares the candidate with a control.",
                "impact": "",
                "next_action": "Watch the next checkpoint.",
                "why_now": "",
                "evidence_refs": [
                    {"kind": "goal", "id": goal.id, "project_id": "project"}
                ],
            }
            return ModelResponse(
                provider_id="provider",
                model="model-a",
                text=json.dumps(payload),
                usage=ModelUsage(input_tokens=30, output_tokens=12, total_tokens=42),
            )

    provider = ReviewProvider("provider", local=True)
    reviewer = ProviderButlerReviewer(store, lambda _profile: provider)
    saved = await review_pending(store, "project", worker.worker_id, reviewer)
    assert saved is not None and saved.choice == "observe"
    assert provider.requests[0].metadata["operation"] == "butler_semantic_review"
    assert provider.requests[0].tools == []
    assert (
        await store.get(ChatSession, goal.session_id)
    ).revision == chat_before.revision
    assert (await store.count_entities(ChatTurn, engagement_id="project")) == 0


@pytest.mark.parametrize("foreign_citation", [False, True])
async def test_harness_reviewer_uses_project_scoped_tool_free_analysis_and_checks_citations(
    tmp_path, foreign_citation
):
    _, store, goals, goal, worker = await _setup(tmp_path)
    (
        await store.create(
            HarnessProfile(
                id="codex",
                name="Codex",
                kind=HarnessKind.CODEX_APP_SERVER,
                executable="/usr/bin/codex",
                default_model="model-a",
                privacy=ProviderPrivacy(local_only=True),
            )
        )
    )
    (
        await store.update(
            ChatSession,
            goal.session_id,
            {
                "backend": ChatBackend.HARNESS,
                "provider_profile_id": None,
                "harness_profile_id": "codex",
                "harness_session_id": "existing-codex-session",
            },
        )
    )
    await _plan_edit(goals, goal)
    chat_before = await store.get(ChatSession, goal.session_id)

    class FakeHarnessRuntime:
        def __init__(self):
            self.requests = []

        async def analyze_structured(self, **request):
            self.requests.append(request)
            packet = json.loads(request["files"]["review-packet.json"])
            payload = {
                "choice": "steer",
                "summary": "The plan needs a control.",
                "reason": "The saved plan lacks a control comparison.",
                "evidence_refs": [
                    {
                        "kind": "goal",
                        "id": goal.id,
                        "project_id": "other-project"
                        if foreign_citation
                        else "project",
                    }
                ],
            }
            return SimpleNamespace(
                engagement_id=packet["project_id"],
                response=json.dumps(payload),
                usage=ChatTokenUsage(input_tokens=25, output_tokens=10),
            )

    runtime = FakeHarnessRuntime()
    reviewer = ProviderButlerReviewer(store, lambda _profile: None, runtime)
    saved = await review_pending(store, "project", worker.worker_id, reviewer)
    assert saved is not None
    assert saved.status == ("unavailable" if foreign_citation else "reviewed")
    assert saved.reason == (
        "invalid_evidence_citation"
        if foreign_citation
        else "The saved plan lacks a control comparison."
    )
    assert runtime.requests[0]["engagement_id"] == "project"
    assert runtime.requests[0]["profile_id"] == "codex"
    assert runtime.requests[0]["nebula_tools"] is False
    assert "Return exactly one JSON object" in runtime.requests[0]["prompt"]
    assert f'"id":"{goal.id}"' in runtime.requests[0]["prompt"]
    assert '"project_id":"project"' in runtime.requests[0]["prompt"]
    assert (
        await store.get(ChatSession, goal.session_id)
    ).revision == chat_before.revision
    assert (await store.count_entities(ChatTurn, engagement_id="project")) == 0


async def test_progress_report_packet_keeps_agent_claims_unverified(tmp_path):
    _, store, _, goal, worker = await _setup(tmp_path)
    turn = await store.create(
        ChatTurn(
            id="turn",
            engagement_id="project",
            session_id=goal.session_id,
            goal_id=goal.id,
            provider_profile_id="provider",
            model="model-a",
            status=ChatTurnStatus.ROUTING,
            tools_enabled=True,
        )
    )
    (
        await ingest_agent_report(
            store,
            turn_id=turn.id,
            idempotency_key="checkpoint",
            body=GoalProgressReport(
                what_changed="The first probe completed.",
                evidence_gained=["The response differed."],
                criterion_advanced="Reproduction",
                next_step="Run a control.",
            ),
            source="provider_tool",
        )
    )
    event = (await _events(store))[-1]
    packet = await build_review_packet(store, "project", event)
    assert packet.source_verification_state == "agent_reported"
    assert (
        packet.recent_reports[0]["claims"]["what_changed"]
        == "The first probe completed."
    )
    assert any(ref.kind == "agent_report" for ref in packet.evidence_refs)
    assert (
        await review_pending(store, "project", worker.worker_id, None)
    ).status == "unavailable"


pytestmark = pytest.mark.anyio


async def test_unavailable_completion_review_opens_one_follow_up(tmp_path):
    from nebula.v3 import work_priority
    from nebula.v3.butler_global_capabilities import ButlerGlobalActions
    from nebula.v3.butler_goal_checklist import HOLD_MARKER
    from nebula.v3.chat_goal_tools import (
        GoalCompletionProposal,
        agent_completion_changes,
    )

    _, store, _, goal, worker = await _setup(tmp_path)
    assert not goal.completion_requires_review
    completed = await store.update(
        ChatGoal,
        goal.id,
        agent_completion_changes(
            goal,
            GoalCompletionProposal(
                completion_summary="The expected report was saved.",
                completion_evidence=["report.md"],
            ),
            turn_id="completed-turn",
            now=utc_now(),
        ),
        expected_revision=goal.revision,
    )
    assert completed.status == "completed"

    class UnavailableReviewer(CitingReviewer):
        async def review(self, packet):
            self.calls.append(packet)
            raise semantic_review.ReviewUnavailable("invalid_model_output")

    reviewer = UnavailableReviewer()
    saved = await review_pending(store, "project", worker.worker_id, reviewer)
    assert saved.source_event_type == "goal.completed"
    assert saved.status == "unavailable"
    assert saved.reason == "invalid_model_output"
    assert await worker.replay_project("project")
    assert await review_pending(store, "project", worker.worker_id, reviewer) is None

    app = FastAPI()
    app.include_router(butler_router(worker), prefix="/api/v1")
    client = TestClient(app)
    overview = (await client.get("/api/v1/engagements/project/butler/overview")).json()
    assert overview["summary"]["open_incidents"] == 1
    [incident] = overview["incidents"]
    assert incident["goal_ids"] == [goal.id]
    assert incident["verification_state"] == "core_observed"
    assert "Completion review unavailable" in incident["summary"]
    assert await store.get(ChatGoal, goal.id) == completed
    assert len(reviewer.calls) == 1

    await store.update(Engagement, "project", {"work_enabled": True})
    await store.create(
        ButlerAuthorityPolicy(
            id=policy_id("project"), engagement_id="project", authority="act"
        )
    )
    # The roster read freezes its goal list on the scheduled check's own case.
    check = await store.create(
        ButlerRecoveryCase(
            engagement_id="project",
            trigger="periodic",
            signal="butler.global_periodic_check",
            source_event_id="scheduled-check",
            source_event_sequence=1,
            authority_revision=1,
            status="investigating",
            summary="Check active goals",
        )
    )
    roster = await ButlerGlobalActions(
        store, None, tmp_path, check.id, runtime_local=True
    ).roster()
    [project] = roster["act_projects"]
    assert project["goals"] == []
    assert project["recent_unavailable_completion_reviews"] == [
        {
            "goal_id": goal.id,
            "session_id": goal.session_id,
            "incident_id": incident["id"],
        }
    ]

    # The rules that keep an open goal off the checklist hold for this one too.
    async def listed():
        work_priority.forget()
        roster = await ButlerGlobalActions(
            store, None, tmp_path, check.id, runtime_local=True
        ).roster()
        return [
            item["goal_id"]
            for item in roster["act_projects"][0].get(
                "recent_unavailable_completion_reviews", []
            )
        ]

    check = await store.get(ButlerRecoveryCase, check.id)
    check = await store.update(
        ButlerRecoveryCase,
        check.id,
        {"unprioritized_goal_count": 1},
        expected_revision=check.revision,
    )
    assert await listed() == []
    session = await store.get(ChatSession, goal.session_id)
    await store.update(
        ChatSession,
        session.id,
        {"metadata": {**session.metadata, "priority": "high"}},
        expected_revision=session.revision,
    )
    assert await listed() == [goal.id]
    await store.update(
        ChatGoal,
        goal.id,
        {"metadata": {**completed.metadata, HOLD_MARKER: "hold"}},
        expected_revision=completed.revision,
    )
    assert await listed() == []
