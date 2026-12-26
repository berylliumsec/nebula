"""Template reports: snapshots, readiness, goal context and proposed edits."""

from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3 import report_workspace
from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.butler_capabilities import ButlerCapabilities
from nebula.v3.domain import (
    ButlerAgentReport,
    ChatGoal,
    ChatSession,
    Engagement,
    OperatorProfile,
    ProviderProfile,
    Report,
    ReportStatus,
    ReportTemplate,
    ReportTemplateSpec,
)
from nebula.v3.storage import ConflictError, NebulaStore

# A made-up program: Nebula ships no real program's form.
SPEC = {
    "format": "nebula-report-template/v1",
    "name": "Example Bounty",
    "version": "2",
    "fields": [
        {
            "key": "surface",
            "label": "Surface",
            "kind": "radio",
            "required": True,
            "options": [
                {"value": "app", "label": "Application"},
                {"value": "web", "label": "Web"},
            ],
        },
        {
            "key": "area",
            "label": "Area",
            "kind": "select",
            "required": True,
            "options_by": {
                "field": "surface",
                "map": {
                    "app": [{"value": "a1", "label": "Parser"}],
                    "web": [{"value": "w1", "label": "Login", "group": "Auth"}],
                },
            },
        },
        {
            "key": "headline",
            "label": "Headline",
            "kind": "text",
            "required": True,
            "min_length": 6,
            "max_length": 40,
        },
        {
            "key": "signature",
            "label": "Signature",
            "kind": "text",
            "locked": True,
            "default": "Example Team",
        },
        {
            "key": "body",
            "label": "Body",
            "kind": "textarea",
            "required": True,
            "min_length": 20,
            "max_length": 400,
            "assembled_from_sections": True,
        },
    ],
    "sections": [
        {
            "key": "summary",
            "heading": "Summary",
            "required": True,
            "target_field": "body",
        },
        {
            "key": "steps",
            "heading": "Steps",
            "scaffold": "1. \n2. ",
            "target_field": "body",
        },
        {"key": "notes", "heading": "Private notes"},
    ],
    "assembly": {
        "body": {"sections": ["summary", "steps"], "heading_style": "markdown"}
    },
}


def test_template_spec_rejects_broken_references():
    assert ReportTemplateSpec.model_validate(SPEC).name == "Example Bounty"
    broken = {**SPEC, "fields": [*SPEC["fields"][:1], *SPEC["fields"][2:]]}
    with pytest.raises(ValidationError, match="unknown field|unknown"):
        ReportTemplateSpec.model_validate(
            {
                **broken,
                "fields": [
                    *broken["fields"],
                    {
                        "key": "area",
                        "label": "Area",
                        "kind": "select",
                        "options_by": {"field": "missing", "map": {}},
                    },
                ],
            }
        )
    with pytest.raises(ValidationError, match="unknown sections"):
        ReportTemplateSpec.model_validate(
            {**SPEC, "assembly": {"body": {"sections": ["nope"]}}}
        )
    with pytest.raises(ValidationError, match="locked field needs a default"):
        ReportTemplateSpec.model_validate(
            {
                **SPEC,
                "fields": [{"key": "x", "label": "X", "kind": "text", "locked": True}],
                "sections": [],
                "assembly": {},
            }
        )


def test_readiness_follows_dependent_options_and_assembly():
    template = ReportTemplate(engagement_id="p", spec=SPEC)
    report = Report(
        engagement_id="p",
        title="Draft",
        **report_workspace.template_report_fields(template),
    )
    assert [section.body for section in report.sections] == ["", "1. \n2. ", ""]
    assert report.field_values == {"signature": "Example Team"}
    failing = {item.key for item in report_workspace.blocking_items(report)}
    assert {"surface", "area", "headline", "summary"} <= failing
    ready = Report.model_validate(
        report.model_dump()
        | {
            "field_values": {
                "surface": "web",
                "area": "a1",
                "headline": "Login bypass",
            },
            "sections": [
                {"key": "summary", "heading": "Summary", "body": "A login bypass."},
                {"key": "steps", "heading": "Steps", "body": "1. Open\n2. Submit"},
                {"key": "notes", "heading": "Private notes", "body": "not sent"},
            ],
        }
    )
    blocking = report_workspace.blocking_items(ready)
    assert [item.key for item in blocking] == ["area"]
    assert report_workspace.assemble(ready)["body"] == (
        "# Summary\n\nA login bypass.\n\n# Steps\n\n1. Open\n2. Submit"
    )
    fixed = Report.model_validate(
        ready.model_dump() | {"field_values": {**ready.field_values, "area": "w1"}}
    )
    assert report_workspace.blocking_items(fixed) == []


def test_limit_enforcement_is_configurable_per_template_and_report():
    def report_with(spec: dict, **extra) -> Report:
        template = ReportTemplate(engagement_id="p", spec=spec)
        return Report(
            engagement_id="p",
            title="Draft",
            **report_workspace.template_report_fields(template),
            **extra,
        )

    # The default applies limits at sign-off only; nothing in the template is
    # program-specific, so a template without the key gets the same behaviour.
    default = report_with(SPEC)
    assert report_workspace.limit_enforcement(default) == "sign_off"
    assert report_workspace.blocking_items(default)

    advisory = report_with(SPEC | {"limit_enforcement": "advisory"})
    assert report_workspace.readiness(advisory)
    assert report_workspace.blocking_items(advisory) == []

    # A report's own choice overrides its template copy.
    overridden = report_with(SPEC, limit_enforcement="advisory")
    assert report_workspace.blocking_items(overridden) == []

    strict = report_with(SPEC | {"limit_enforcement": "strict"})
    report_workspace.check_strict_limits(strict)  # minimums wait for sign-off
    too_long = Report.model_validate(
        strict.model_dump()
        | {"field_values": {**strict.field_values, "headline": "x" * 41}}
    )
    assert report_workspace.over_maximum(too_long) == [
        "Headline is 41 characters; the limit is 40"
    ]
    with pytest.raises(ValueError, match="strictly"):
        report_workspace.check_strict_limits(too_long)
    # The same text is only reported when the report is not strict.
    relaxed = Report.model_validate(
        too_long.model_dump() | {"limit_enforcement": "sign_off"}
    )
    report_workspace.check_strict_limits(relaxed)
    with pytest.raises(ValidationError):
        ReportTemplateSpec.model_validate(SPEC | {"limit_enforcement": "always"})


async def test_template_report_api_goal_context_and_proposed_edits(tmp_path: Path):
    store = NebulaStore(tmp_path / "core.db")
    project = await store.create(Engagement(name="Selected"))
    foreign = await store.create(Engagement(name="Foreign"))
    await store.create(
        ProviderProfile(
            id="provider", name="Inert", provider_type="vllm", enabled=False
        )
    )
    chat = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Hunt",
            provider_profile_id="provider",
            model="inert",
        )
    )
    foreign_chat = await store.create(
        ChatSession(
            engagement_id=foreign.id,
            title="Other",
            provider_profile_id="provider",
            model="inert",
        )
    )
    goal = await store.create(
        ChatGoal(
            engagement_id=project.id,
            session_id=chat.id,
            objective="Find the login bypass",
            completion_criteria=["Reproduced twice"],
            completion_summary="Bypass reproduced on build 7",
        )
    )
    await store.create(
        ButlerAgentReport(
            engagement_id=project.id,
            goal_id=goal.id,
            session_id=chat.id,
            turn_id="turn-1",
            report_type="progress",
            source="provider_tool",
            actor_role="subagent",
            idempotency_key="k1",
            details={"summary": "Token accepted after logout"},
        )
    )
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        )
    )
    auth = {"Authorization": "Bearer test-token"}
    created = await client.post(
        "/api/v1/report-templates",
        headers=auth,
        json={"engagement_id": project.id, "is_default": True, "spec": SPEC},
    )
    assert created.status_code == 201, created.text
    template_id = created.json()["id"]

    capabilities = await ButlerCapabilities.create(
        store, ArtifactStore(tmp_path / "artifacts"), project.id
    )

    async def invoke(name, arguments=None, *, change=False):
        return await capabilities.invoke(
            {"operation": f"nebula.reports.{name}", "arguments": arguments or {}},
            change=change,
        )

    listed = await invoke("templates")
    assert listed["templates"][0]["template_id"] == template_id
    action = (
        await invoke(
            "create",
            {
                "title": "Login bypass",
                "template_id": template_id,
                "goal_session_ids": [chat.id],
            },
            change=True,
        )
    )["client_action"]
    assert action["finding_ids"] == []
    response = await client.post(
        "/api/v1/reports/butler-drafts",
        headers=auth,
        json={
            "report_id": action["report_id"],
            "engagement_id": project.id,
            "title": action["title"],
            "template_id": template_id,
            "goal_session_ids": [foreign_chat.id],
        },
    )
    assert response.status_code in {400, 404, 409, 422}, response.text
    response = await client.post(
        "/api/v1/reports/butler-drafts",
        headers=auth,
        json={
            "report_id": action["report_id"],
            "engagement_id": project.id,
            "title": action["title"],
            "template_id": template_id,
            "goal_session_ids": [chat.id],
        },
    )
    assert response.status_code == 201, response.text
    report_id = response.json()["id"]
    assert response.json()["template_snapshot"]["name"] == "Example Bounty"

    context = await invoke("goal_context", {"report_id": report_id})
    assert context["goals"][0]["goal"]["completion_summary"].startswith("Bypass")
    assert context["goals"][0]["agent_reports"][0]["details"]["summary"].startswith(
        "Token"
    )

    report = await store.get(Report, report_id)
    with pytest.raises(ValueError, match="no longer in that part"):
        await invoke(
            "propose_edit",
            {
                "report_id": report_id,
                "expected_revision": report.revision,
                "section_key": "steps",
                "original": "missing text",
                "proposed": "x",
            },
            change=True,
        )
    proposal = await invoke(
        "propose_edit",
        {
            "report_id": report_id,
            "expected_revision": report.revision,
            "section_key": "steps",
            "original": "2. ",
            "proposed": "2. Log out and replay the token",
            "request": "add the replay step",
            "sources": ["goal outcome"],
        },
        change=True,
    )
    assert proposal["state"] == "proposed"
    report = await store.get(Report, report_id)
    assert report.sections[1].body == "1. \n2. "  # unchanged until accepted

    # The generic edit route cannot touch proposals or the template copy.
    for change in (
        {"proposed_edits": []},
        {"template_snapshot": {**SPEC, "name": "Swapped"}},
    ):
        refused = await client.patch(
            f"/api/v1/reports/{report_id}",
            headers=auth,
            json={"expected_revision": report.revision, "changes": change},
        )
        assert refused.status_code in {400, 409, 422}, refused.text

    stale = await client.post(
        f"/api/v1/reports/{report_id}/proposed-edits/{proposal['edit_id']}/resolve",
        headers=auth,
        json={"accept": True, "expected_revision": report.revision - 1},
    )
    assert stale.status_code == 409, stale.text
    accepted = await client.post(
        f"/api/v1/reports/{report_id}/proposed-edits/{proposal['edit_id']}/resolve",
        headers=auth,
        json={"accept": True, "expected_revision": report.revision},
    )
    assert accepted.status_code == 200, accepted.text
    body = accepted.json()
    assert body["proposed_edits"] == []
    assert body["sections"][1]["body"] == "1. \n2. Log out and replay the token"

    readiness = await client.get(f"/api/v1/reports/{report_id}/readiness", headers=auth)
    assert readiness.status_code == 200, readiness.text
    assert "# Steps" in readiness.json()["assembled"]["body"]["text"]
    assert not all(item["ok"] for item in readiness.json()["items"])

    # Sign-off refuses a report that does not meet its template.
    moved = await client.patch(
        f"/api/v1/reports/{report_id}",
        headers=auth,
        json={"expected_revision": body["revision"], "changes": {"status": "review"}},
    )
    assert moved.status_code == 200, moved.text
    operator = await store.create(OperatorProfile(display_name="Operator"))
    signoff = await client.post(
        f"/api/v1/reports/{report_id}/sign-off",
        headers=auth,
        json={
            "expected_revision": moved.json()["revision"],
            "operator_id": operator.id,
        },
    )
    assert signoff.status_code == 409, signoff.text
    assert "template" in signoff.text
    assert (await store.get(Report, report_id)).status == ReportStatus.REVIEW

    # A report switched to strict refuses any save that leaves text over a
    # maximum, and Butler cannot propose one either.
    current = await store.get(Report, report_id)
    strict = await client.patch(
        f"/api/v1/reports/{report_id}",
        headers=auth,
        json={
            "expected_revision": current.revision,
            "changes": {"limit_enforcement": "strict"},
        },
    )
    assert strict.status_code == 200, strict.text
    readiness = await client.get(f"/api/v1/reports/{report_id}/readiness", headers=auth)
    assert readiness.json()["limit_enforcement"] == "strict"
    over = await client.patch(
        f"/api/v1/reports/{report_id}",
        headers=auth,
        json={
            "expected_revision": strict.json()["revision"],
            "changes": {
                "field_values": {**strict.json()["field_values"], "headline": "x" * 41}
            },
        },
    )
    assert over.status_code in {400, 422}, over.text
    assert "limit is 40" in over.text
    with pytest.raises(ValueError, match="strictly"):
        await report_workspace.propose_edit(
            store,
            report_id,
            engagement_id=current.engagement_id,
            section_key=None,
            field_key="headline",
            original="",
            proposed="y" * 41,
            request="make it longer",
            sources=[],
            created_by="butler",
        )


async def _summary_report(tmp_path: Path, body: str):
    store = NebulaStore(tmp_path / "core.db")
    project = await store.create(Engagement(name="Selected"))
    report = await store.create(
        Report(
            engagement_id=project.id,
            title="Bypass",
            template_snapshot=ReportTemplateSpec.model_validate(SPEC),
            sections=[{"key": "summary", "heading": "Summary", "body": body}],
        )
    )

    async def propose(original: str, proposed: str):
        return await report_workspace.propose_edit(
            store,
            report.id,
            engagement_id=project.id,
            section_key="summary",
            field_key=None,
            original=original,
            proposed=proposed,
        )

    async def write(body: str):
        current = await store.get(Report, report.id)
        sections = [{"key": "summary", "heading": "Summary", "body": body}]
        return await store.update(
            Report,
            report.id,
            {"sections": sections},
            expected_revision=current.revision,
        )

    return store, propose, write


async def test_a_proposed_edit_of_repeated_text_needs_one_place(tmp_path: Path):
    text = "Device: [Not provided]\nBuild: [Not provided]"
    store, propose, write = await _summary_report(tmp_path, text)
    with pytest.raises(ValueError, match="surrounding text"):
        await propose("[Not provided]", "23A345")
    report, build = await propose("Build: [Not provided]", "Build: 23A345")
    report, device = await propose("Device: [Not provided]", "Device: Phone")
    assert [edit.id for edit in report.proposed_edits] == [build.id, device.id]
    report = await report_workspace.resolve_edit(
        store, report.id, build.id, accept=True, expected_revision=report.revision
    )
    assert report.sections[0].body == "Device: [Not provided]\nBuild: 23A345"

    # A place that was unique when proposed can repeat by the time it is accepted.
    report = await write(f"{text}\n{text}")
    with pytest.raises(ConflictError, match="more than once"):
        await report_workspace.resolve_edit(
            store, report.id, device.id, accept=True, expected_revision=report.revision
        )


async def test_a_whole_section_edit_keeps_text_written_after_it(tmp_path: Path):
    store, propose, write = await _summary_report(tmp_path, "")
    _report, edit = await propose("", "Butler draft")
    report = await write("Written by the operator")
    with pytest.raises(ConflictError, match="changed after"):
        await report_workspace.resolve_edit(
            store, report.id, edit.id, accept=True, expected_revision=report.revision
        )
    assert (await store.get(Report, report.id)).sections[
        0
    ].body == "Written by the operator"

    # A proposal saved before fingerprints existed is still accepted.
    legacy = edit.model_dump(mode="json")
    del legacy["target_sha256"]
    report = await store.update(
        Report,
        report.id,
        {"proposed_edits": [legacy]},
        expected_revision=report.revision,
    )
    report = await report_workspace.resolve_edit(
        store, report.id, edit.id, accept=True, expected_revision=report.revision
    )
    assert report.sections[0].body == "Butler draft"


async def _default_client(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    project = await store.create(Engagement(name="Project"))
    other = await store.create(Engagement(name="Other"))
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="test-token",
        ),
        headers={"Authorization": "Bearer test-token"},
    )

    async def add(engagement_id, is_default):
        answer = await client.post(
            "/api/v1/report-templates",
            json={
                "engagement_id": engagement_id,
                "is_default": is_default,
                "spec": SPEC,
            },
        )
        assert answer.status_code == 201, answer.text
        return answer.json()

    async def defaults(engagement_id=project.id):
        rows = await store.list_entities(ReportTemplate, engagement_id=engagement_id)
        return [row.id for row in rows if row.is_default]

    return client, project, other, add, defaults


def _choose(client, template, revision=None):
    return client.patch(
        f"/api/v1/report-templates/{template['id']}",
        json={
            "expected_revision": revision or template["revision"],
            "changes": {"is_default": True},
        },
    )


async def test_making_a_template_the_default_replaces_the_old_one(tmp_path):
    client, project, other, add, defaults = await _default_client(tmp_path)
    foreign = await add(other.id, True)
    old = await add(project.id, True)
    new = await add(project.id, False)

    stale = await _choose(client, new, revision=9)
    assert stale.status_code == 409
    assert await defaults() == [old["id"]]

    assert (await _choose(client, new)).status_code == 200
    assert await defaults() == [new["id"]]
    imported = await add(project.id, True)
    assert await defaults() == [imported["id"]]
    assert await defaults(other.id) == [foreign["id"]]


async def test_two_browsers_choosing_a_default_leave_exactly_one(tmp_path):
    client, project, _, add, defaults = await _default_client(tmp_path)
    await add(project.id, True)
    first, second = await add(project.id, False), await add(project.id, False)
    answers = await asyncio.gather(_choose(client, first), _choose(client, second))
    assert 200 in [answer.status_code for answer in answers]
    assert len(await defaults()) == 1
