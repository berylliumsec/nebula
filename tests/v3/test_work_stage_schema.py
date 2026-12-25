"""Operator-defined Work schema: item kinds, parents, outcomes, derived stage."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

from pydantic import ValidationError
import pytest

from nebula.v3.domain import (
    Engagement,
    ScopePolicy,
    WorkKind,
    WorkOutcome,
    WorkStage,
    WorkUpdate,
)
from nebula.v3.storage import ConflictError, NebulaStore
from nebula.v3.tool_results import MAX_EXCERPT_BYTES, model_result_bytes
from nebula.v3.tools import ToolInvocation
from nebula.v3.work import (
    WorkCheckIn,
    WorkCreate,
    WorkImportBatch,
    WorkPatch,
    WorkRuleError,
    WorkService,
    WorkStagesPatch,
    work_components,
)

STAGES = [
    WorkStage(key="sourcing", label="Sourcing", criteria="Supplier named."),
    WorkStage(key="screening", label="Screening"),
    WorkStage(key="shortlist", label="Shortlist"),
    WorkStage(key="trial", label="Trial", criteria="Sample order placed."),
    WorkStage(key="contract", label="Contract"),
]
KINDS = [
    WorkKind(key="track", label="Track", last_stage="shortlist"),
    WorkKind(
        key="candidate", label="Candidate", parent_kind="track", first_stage="shortlist"
    ),
]
OUTCOMES = [
    WorkOutcome(key="signed", label="Signed", tone="green"),
    WorkOutcome(key="rejected", label="Rejected", tone="red"),
    WorkOutcome(key="paused", label="Paused", final=False, tone="orange"),
]


async def _project(store: NebulaStore, service: WorkService) -> Engagement:
    project = await store.create(Engagement(name="Supplier search"))
    return await service.set_stages(project.id, STAGES, kinds=KINDS, outcomes=OUTCOMES)


async def test_schema_is_validated_and_stage_only_saves_keep_kinds(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    project = await _project(store, service)
    assert [kind.key for kind in project.work_kinds] == ["track", "candidate"]
    kept = await service.set_stages(project.id, STAGES[:4])
    assert [outcome.key for outcome in kept.work_outcomes] == [
        "signed",
        "rejected",
        "paused",
    ]
    with pytest.raises(ValidationError, match="unknown stage"):
        WorkStagesPatch(
            stages=STAGES, kinds=[WorkKind(key="x", label="X", first_stage="nope")]
        )
    with pytest.raises(ValidationError, match="own ancestor"):
        WorkStagesPatch(
            stages=STAGES,
            kinds=[
                WorkKind(key="a", label="A", parent_kind="b"),
                WorkKind(key="b", label="B", parent_kind="a"),
            ],
        )
    with pytest.raises(ValidationError, match="starts after"):
        WorkStagesPatch(
            stages=STAGES,
            kinds=[
                WorkKind(key="a", label="A", first_stage="trial", last_stage="sourcing")
            ],
        )
    # Removing a stage a kind still names is refused, not silently broken.
    with pytest.raises(ValueError, match="unknown stage"):
        await service.set_stages(project.id, STAGES[:2])
    cleared = await service.set_stages(project.id, [])
    assert (cleared.work_stages, cleared.work_kinds, cleared.work_outcomes) == (
        [],
        [],
        [],
    )


async def test_items_refuse_unknown_keys_and_stages_outside_their_kind(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    project = await _project(store, service)
    with pytest.raises(WorkRuleError, match="Unknown Work stage 'draft'"):
        await service.create(
            project.id, WorkCreate(title="Boxes", stage="draft"), actor_id="op"
        )
    with pytest.raises(WorkRuleError, match="Unknown Work kind"):
        await service.create(
            project.id, WorkCreate(title="Boxes", kind="lead"), actor_id="op"
        )
    with pytest.raises(WorkRuleError, match="outside that range"):
        await service.create(
            project.id,
            WorkCreate(title="Packaging", kind="track", stage="trial"),
            actor_id="op",
        )
    track = await service.create(
        project.id,
        WorkCreate(title="Packaging", kind="track", stage="shortlist"),
        actor_id="op",
    )
    with pytest.raises(WorkRuleError, match="parent must be a Track"):
        other = await service.create(
            project.id,
            WorkCreate(title="Acme", kind="candidate", stage="trial"),
            actor_id="op",
        )
        await service.create(
            project.id,
            WorkCreate(
                title="Nested", kind="candidate", stage="trial", parent_item_id=other.id
            ),
            actor_id="op",
        )
    candidate = await service.create(
        project.id,
        WorkCreate(
            title="Acme Boxes", kind="candidate", stage="trial", parent_item_id=track.id
        ),
        actor_id="op",
    )
    assert (candidate.kind, candidate.parent_item_id) == ("candidate", track.id)
    with pytest.raises(WorkRuleError, match="own parent"):
        await service.patch(project.id, track.id, WorkPatch(parent_item_id=track.id))


async def test_final_outcome_closes_at_its_stage_with_history_and_reopens(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    project = await _project(store, service)
    item = await service.create(
        project.id,
        WorkCreate(title="Globex Films", stage="trial", status="in_progress"),
        actor_id="op",
    )
    with pytest.raises(WorkRuleError, match="needs a reason"):
        await service.patch(project.id, item.id, WorkPatch(outcome="rejected"))
    closed = await service.patch(
        project.id,
        item.id,
        WorkPatch(outcome="rejected", outcome_reason="Seal failed the drop test."),
        actor_id="op",
    )
    assert (closed.status, closed.stage, closed.outcome) == (
        "done",
        "trial",
        "rejected",
    )
    history = await store.find_entities(WorkUpdate, {"item_id": item.id})
    assert [entry.summary for entry in history] == [
        "Outcome: Rejected — Seal failed the drop test."
    ]
    assert (history[0].previous_outcome, history[0].outcome) == (None, "rejected")
    update = await service.check_in(
        project.id,
        item.id,
        WorkCheckIn(summary="New samples arrived.", reopen=True),
        actor_kind="agent",
        actor_id="chat-1",
    )
    assert (update.previous_outcome, update.outcome) == ("rejected", None)
    reopened = await service.get(project.id, item.id)
    assert (reopened.status, reopened.stage, reopened.outcome) == (
        "in_progress",
        "trial",
        None,
    )
    paused = await service.check_in(
        project.id,
        item.id,
        WorkCheckIn(summary="Supplier away.", outcome="paused"),
        actor_kind="agent",
        actor_id="chat-1",
    )
    assert paused.status == "in_progress" and paused.outcome == "paused"


async def test_a_retried_edit_keeps_a_status_set_in_the_meantime(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    project = await _project(store, service)
    item = await service.create(project.id, WorkCreate(title="Globex"), actor_id="op")
    await service.patch(
        project.id, item.id, WorkPatch(outcome="rejected", outcome_reason="Too slow.")
    )
    checked = service._checked
    raced = False

    async def agent_checks_in_first(*arguments):
        nonlocal raced
        state = await checked(*arguments)
        if not raced:
            raced = True
            await WorkService(store).check_in(
                project.id,
                item.id,
                WorkCheckIn(summary="Reopened.", blocker="No API key", reopen=True),
                actor_kind="agent",
                actor_id="chat-1",
            )
        return state

    monkeypatch.setattr(service, "_checked", agent_checks_in_first)
    saved = await service.patch(project.id, item.id, WorkPatch(outcome=None))

    assert raced
    assert (saved.status, saved.outcome) == ("blocked", None)


async def test_a_parent_stays_open_while_a_child_is_open(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    project = await _project(store, service)
    track = await service.create(
        project.id,
        WorkCreate(title="Packaging", kind="track", stage="shortlist"),
        actor_id="op",
    )
    child = await service.create(
        project.id,
        WorkCreate(
            title="Acme Boxes", kind="candidate", stage="trial", parent_item_id=track.id
        ),
        actor_id="op",
    )
    with pytest.raises(ConflictError, match="'Acme Boxes'"):
        await service.patch(
            project.id,
            track.id,
            WorkPatch(outcome="rejected", outcome_reason="Nothing fits."),
        )
    with pytest.raises(ConflictError, match="parent stays open"):
        await service.check_in(
            project.id,
            track.id,
            WorkCheckIn(summary="Done here", status="done"),
            actor_kind="operator",
            actor_id="op",
        )
    # A non-final outcome keeps the parent open, so it is allowed.
    await service.patch(project.id, track.id, WorkPatch(outcome="paused"))
    await service.patch(
        project.id,
        child.id,
        WorkPatch(outcome="signed", outcome_reason="Contract countersigned."),
    )
    closed = await service.patch(
        project.id,
        track.id,
        WorkPatch(outcome="signed", outcome_reason="Supplier chosen."),
    )
    assert closed.status == "done"
    with pytest.raises(WorkRuleError, match="is closed. Reopen it first"):
        await service.create(
            project.id,
            WorkCreate(
                title="Late entry",
                kind="candidate",
                stage="shortlist",
                parent_item_id=track.id,
            ),
            actor_id="op",
        )


async def test_project_stage_is_the_most_advanced_open_item(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    project = await _project(store, service)
    child_project = await store.create(
        Engagement(name="Region north", parent_engagement_id=project.id)
    )
    empty = await service.stage_rollup(project.id)
    assert (empty.stage, empty.finished) == (None, False)
    track = await service.create(
        project.id,
        WorkCreate(title="Packaging", kind="track", stage="shortlist"),
        actor_id="op",
    )
    await service.create(
        project.id,
        WorkCreate(title="Logistics", kind="track", stage="sourcing"),
        actor_id="op",
    )
    lead = await service.create(
        child_project.id,
        WorkCreate(title="Acme Boxes", stage="trial", status="in_progress"),
        actor_id="op",
    )
    rejected = await service.create(
        project.id,
        WorkCreate(
            title="Globex",
            kind="candidate",
            stage="contract",
            parent_item_id=track.id,
        ),
        actor_id="op",
    )
    await service.patch(
        project.id,
        rejected.id,
        WorkPatch(outcome="rejected", outcome_reason="Terms refused."),
    )
    rollup = await service.stage_rollup(project.id)
    # The closed item at Contract does not count; the sub-project's open
    # item at Trial does.
    assert rollup.stage == "trial"
    assert [item.id for item in rollup.leads] == [lead.id]
    assert (rollup.open_items, rollup.closed_items, rollup.finished) == (3, 1, False)
    counts = {(c.stage, c.kind): (c.open, c.closed) for c in rollup.counts}
    assert counts[("contract", "candidate")] == (0, 1)
    assert counts[("sourcing", "track")] == (1, 0)
    await service.patch(
        child_project.id,
        lead.id,
        WorkPatch(outcome="signed", outcome_reason="Signed."),
    )
    assert (await service.stage_rollup(project.id)).stage == "shortlist"


async def test_import_links_parents_by_external_id_and_resyncs_outcomes(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    project = await _project(store, service)

    def batch(outcome: dict[str, str] | None = None) -> WorkImportBatch:
        return WorkImportBatch.model_validate(
            {
                "source": "tracker",
                "projects": [
                    {
                        "external_id": "p1",
                        "name": "Supplier search",
                        "engagement_id": project.id,
                        "items": [
                            {
                                "external_id": "t1",
                                "title": "Packaging",
                                "kind": "track",
                                "stage": "shortlist",
                            },
                            {
                                "external_id": "c1",
                                "title": "Acme Boxes",
                                "kind": "candidate",
                                "stage": "trial",
                                "parent_external_id": "t1",
                                **(outcome or {}),
                            },
                        ],
                    }
                ],
            }
        )

    first = await service.import_batch(batch())
    track_id, candidate_id = (item.item_id for item in first.projects[0].items)
    candidate = await service.get(project.id, candidate_id)
    assert candidate.parent_item_id == track_id
    await service.import_batch(
        batch({"outcome": "rejected", "outcome_reason": "Failed trial."})
    )
    candidate = await service.get(project.id, candidate_id)
    assert (candidate.outcome, candidate.status, candidate.stage) == (
        "rejected",
        "done",
        "trial",
    )
    history = await store.find_entities(WorkUpdate, {"item_id": candidate_id})
    assert [(entry.actor_kind, entry.actor_id) for entry in history] == [
        ("import", "import:tracker")
    ]


async def test_agent_tools_read_the_schema_and_record_outcomes(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    project = await _project(store, service)
    item = await service.create(
        project.id,
        WorkCreate(title="Acme Boxes", stage="trial", status="in_progress"),
        actor_id="op",
    )
    components = work_components(
        service,
        project.id,
        tmp_path,
        ScopePolicy(id=f"scope:{project.id}", engagement_id=project.id),
    )
    check_in_schema = components.specs["work_check_in"].input_schema["properties"]
    assert {"outcome", "outcome_reason", "reopen"} <= set(check_in_schema)
    assert {"kind", "parent_item_id"} <= set(
        components.specs["work_create"].input_schema["properties"]
    )

    def invocation(name: str, arguments: dict[str, object]) -> ToolInvocation:
        return ToolInvocation(
            tool_name=name,
            arguments=arguments,
            engagement_id=project.id,
            run_id="run-1",
            workspace=tmp_path,
        )

    listed = await components.broker.execute(
        invocation("work_list", {}), components.scope
    )
    assert listed.output["stages"][3] == {
        "key": "trial",
        "label": "Trial",
        "criteria": "Sample order placed.",
    }
    assert [kind["key"] for kind in listed.output["kinds"]] == ["track", "candidate"]
    assert listed.output["outcomes"][2] == {
        "key": "paused",
        "label": "Paused",
        "final": False,
    }
    await components.broker.execute(
        invocation(
            "work_check_in",
            {
                "item_id": item.id,
                "summary": "Drop test failed.",
                "outcome": "rejected",
                "outcome_reason": "Seal failed in 3 of 3 samples.",
            },
        ),
        components.scope,
    )
    saved = await service.get(project.id, item.id)
    assert (saved.outcome, saved.status, saved.stage) == ("rejected", "done", "trial")

    # A later check-in that repeats the outcome keeps its recorded reason.
    await components.broker.execute(
        invocation(
            "work_check_in",
            {"item_id": item.id, "summary": "Filed.", "outcome": "rejected"},
        ),
        components.scope,
    )
    saved = await service.get(project.id, item.id)
    assert saved.outcome_reason == "Seal failed in 3 of 3 samples."


@pytest.mark.parametrize("letter", ["a", "\u754c"])
@pytest.mark.parametrize("item_count", [0, 3])
async def test_work_list_shortens_a_schema_at_its_documented_limits(
    tmp_path, letter, item_count
):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    project = await store.create(Engagement(name="Supplier search"))
    stages = [
        WorkStage(key=f"stage-{i}", label=letter * 60, criteria=letter * 500)
        for i in range(12)
    ]
    kinds = [
        WorkKind(key=f"kind-{i}", label=letter * 60, description=letter * 500)
        for i in range(12)
    ]
    outcomes = [WorkOutcome(key=f"end-{i}", label=letter * 60) for i in range(16)]
    await service.set_stages(project.id, stages, kinds=kinds, outcomes=outcomes)
    for i in range(item_count):
        await service.create(project.id, WorkCreate(title=f"Item {i}"), actor_id="op")
    components = work_components(
        service, project.id, tmp_path, ScopePolicy(engagement_id=project.id)
    )
    titles: list[str] = []
    offset: int | None = 0
    while offset is not None:
        listed = await components.broker.execute(
            ToolInvocation(
                tool_name="work_list",
                arguments={"offset": offset},
                engagement_id=project.id,
                run_id="run-1",
                workspace=tmp_path,
            ),
            components.scope,
        )
        assert model_result_bytes(listed.output) <= MAX_EXCERPT_BYTES
        assert listed.output["schema_truncated"] is True
        for name, entries in (
            ("stages", stages),
            ("kinds", kinds),
            ("outcomes", outcomes),
        ):
            assert [row["key"] for row in listed.output[name]] == [
                entry.key for entry in entries
            ]
        titles += [row["title"] for row in listed.output["items"]]
        offset = listed.output["next_offset"]
    assert sorted(titles) == [f"Item {i}" for i in range(item_count)]


def test_harness_gateway_work_tools_accept_stage_and_outcome():
    from nebula.v3.harnesses import _GATEWAY_WORK_SCHEMAS

    create = _GATEWAY_WORK_SCHEMAS["work.create"][1]["properties"]
    check_in = _GATEWAY_WORK_SCHEMAS["work.check_in"][1]["properties"]
    assert {"stage", "kind", "parent_item_id", "outcome", "outcome_reason"} <= set(
        create
    )
    assert {"stage", "outcome", "outcome_reason", "reopen"} <= set(check_in)
