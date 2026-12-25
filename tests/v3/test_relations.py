from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import (
    Asset,
    Engagement,
    Evidence,
    Finding,
    KnowledgeSource,
    Observation,
    RelationPredicate,
    Report,
    ReportStatus,
    ResourceKind,
    ResourceRef,
    ResourceRelationCreate,
    ResourceRelationSet,
    utc_now,
)
from nebula.v3.api_crud import _observation_dependencies
from nebula.v3.api_validation import ApiEntityValidator
from nebula.v3.execution_scope import execution_context
from nebula.v3.relations import ResourceRelationService
from nebula.v3.runtime_coordination import RuntimeCoordination
from nebula.v3.storage import ConflictError, NebulaStore, NotFoundError
from sqlalchemy import func, select
from nebula.v3.database import Database, ResourceRelationRow
from nebula.v3.database_pool import PoolSettings
from tests.v3.test_runtime_coordination import location as location


def _ref(project_id: str, kind: ResourceKind, entity) -> ResourceRef:
    return ResourceRef(
        project_id=project_id, kind=kind, id=entity.id, revision=entity.revision
    )


async def test_relations_are_typed_reciprocal_unique_and_revision_guarded(tmp_path):
    store = NebulaStore(tmp_path / "relations.db")
    project = await store.create(Engagement(name="Relations"))
    asset = await store.create(Asset(engagement_id=project.id, name="Gateway"))
    finding = await store.create(Finding(engagement_id=project.id, title="Issue"))
    service = ResourceRelationService(store)
    request = ResourceRelationCreate(
        source=_ref(project.id, ResourceKind.FINDING, finding),
        predicate=RelationPredicate.AFFECTS,
        target=_ref(project.id, ResourceKind.ASSET, asset),
        attribution="operator-1",
    )

    relation = await service.create(project.id, request)
    reciprocal = await service.list_relations(
        project.id, resource=_ref(project.id, ResourceKind.ASSET, asset)
    )
    assert [item.id for item in reciprocal] == [relation.id]
    with pytest.raises(ConflictError, match="already exists"):
        (await service.create(project.id, request))
    with pytest.raises(ConflictError, match="revision conflict"):
        (await service.delete(project.id, relation.id, expected_revision=2))


async def test_relations_reject_cross_project_dangling_and_invalid_predicate(tmp_path):
    store = NebulaStore(tmp_path / "invalid-relations.db")
    first = await store.create(Engagement(name="First"))
    second = await store.create(Engagement(name="Second"))
    finding = await store.create(Finding(engagement_id=first.id, title="Issue"))
    other_asset = await store.create(Asset(engagement_id=second.id, name="Other"))
    service = ResourceRelationService(store)

    with pytest.raises(ValueError, match="another project"):
        (
            await service.create(
                first.id,
                ResourceRelationCreate(
                    source=_ref(first.id, ResourceKind.FINDING, finding),
                    predicate=RelationPredicate.AFFECTS,
                    target=ResourceRef(
                        project_id=first.id,
                        kind=ResourceKind.ASSET,
                        id=other_asset.id,
                    ),
                ),
            )
        )
    with pytest.raises(NotFoundError, match="not found"):
        (
            await service.create(
                first.id,
                ResourceRelationCreate(
                    source=_ref(first.id, ResourceKind.FINDING, finding),
                    predicate=RelationPredicate.AFFECTS,
                    target=ResourceRef(
                        project_id=first.id, kind=ResourceKind.ASSET, id="missing"
                    ),
                ),
            )
        )
    with pytest.raises(ValueError, match="does not accept"):
        (
            await service.create(
                first.id,
                ResourceRelationCreate(
                    source=_ref(first.id, ResourceKind.FINDING, finding),
                    predicate=RelationPredicate.SUPPORTS,
                    target=ResourceRef(
                        project_id=first.id,
                        kind=ResourceKind.ASSET,
                        id=other_asset.id,
                    ),
                ),
            )
        )


async def test_reconcile_is_atomic_and_final_report_edges_are_retained(tmp_path):
    store = NebulaStore(tmp_path / "reconcile.db")
    project = await store.create(Engagement(name="Report relations"))
    finding = await store.create(Finding(engagement_id=project.id, title="Issue"))
    report = await store.create(Report(engagement_id=project.id, title="Report"))
    service = ResourceRelationService(store)
    relation = (
        await service.reconcile(
            ResourceRelationSet(
                project_id=project.id,
                source=_ref(project.id, ResourceKind.REPORT, report),
                predicate=RelationPredicate.INCLUDES,
                targets=[_ref(project.id, ResourceKind.FINDING, finding)],
                expected_source_revision=report.revision,
            )
        )
    )[0]
    report = await store.update(
        Report,
        report.id,
        {
            "status": ReportStatus.FINAL,
            "signed_off_by": "operator-1",
            "signed_off_at": utc_now(),
        },
        expected_revision=report.revision,
    )

    with pytest.raises(ConflictError, match="retained"):
        (
            await service.delete(
                project.id, relation.id, expected_revision=relation.revision
            )
        )
    with pytest.raises(ConflictError, match="retained"):
        (
            await service.reconcile(
                ResourceRelationSet(
                    project_id=project.id,
                    source=_ref(project.id, ResourceKind.REPORT, report),
                    predicate=RelationPredicate.INCLUDES,
                    targets=[],
                    expected_source_revision=report.revision,
                )
            )
        )


async def test_legacy_api_arrays_are_atomic_edge_projections(tmp_path):
    store = NebulaStore(tmp_path / "relation-api.db")
    project = await store.create(Engagement(name="API relations"))
    asset = await store.create(Asset(engagement_id=project.id, name="Gateway"))
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="relation-token",
        )
    )
    headers = {"Authorization": "Bearer relation-token"}

    created = await client.post(
        "/api/v1/findings",
        headers=headers,
        json={
            "engagement_id": project.id,
            "title": "Issue",
            "asset_ids": [asset.id],
        },
    )
    assert created.status_code == 201
    finding = created.json()
    edges = await client.get(
        f"/api/v1/projects/{project.id}/relations",
        headers=headers,
        params={"resource_kind": "finding", "resource_id": finding["id"]},
    )
    assert edges.status_code == 200
    assert [(item["predicate"], item["target"]["id"]) for item in edges.json()] == [
        ("affects", asset.id)
    ]

    relation = edges.json()[0]
    deleted = await client.delete(
        f"/api/v1/projects/{project.id}/relations/{relation['id']}",
        headers=headers,
        params={"expected_revision": relation["revision"]},
    )
    assert deleted.status_code == 204
    projected = await client.get(f"/api/v1/findings/{finding['id']}", headers=headers)
    assert projected.status_code == 200
    assert projected.json()["asset_ids"] == []


async def test_browser_exchange_is_a_resolvable_relation_endpoint(tmp_path):
    # The endpoint map named a kind no entity declares, so every exchange edge
    # was refused as "not found" although the exchange row existed.
    from nebula.v3.domain import ENTITY_MODEL_BY_KIND, BrowserTrafficExchange, Evidence
    from nebula.v3.relations import RESOURCE_ENTITY_KINDS

    assert set(RESOURCE_ENTITY_KINDS.values()) <= set(ENTITY_MODEL_BY_KIND)

    store = NebulaStore(tmp_path / "exchange-relations.db")
    project = await store.create(Engagement(name="Exchanges"))
    evidence = await store.create(
        Evidence(engagement_id=project.id, evidence_type="http", title="Proof")
    )
    exchange = await store.create(
        BrowserTrafficExchange(
            engagement_id=project.id,
            session_id="session-1",
            tab_id="tab-1",
            identity_id="identity-1",
            method="GET",
            url="https://target.example/login",
            scope_state="in_scope",
            scope_policy_id="scope-1",
            scope_policy_revision=1,
        )
    )
    service = ResourceRelationService(store)

    relation = await service.create(
        project.id,
        ResourceRelationCreate(
            source=_ref(project.id, ResourceKind.EVIDENCE, evidence),
            predicate=RelationPredicate.PRODUCED_BY,
            target=_ref(project.id, ResourceKind.BROWSER_EXCHANGE, exchange),
        ),
    )

    assert relation.target.kind is ResourceKind.BROWSER_EXCHANGE
    assert relation.target.id == exchange.id


async def _edge_ids(
    client: TestClient, headers, project_id: str, kind: str, entity_id: str
):
    response = await client.get(
        f"/api/v1/projects/{project_id}/relations",
        headers=headers,
        params={"resource_kind": kind, "resource_id": entity_id},
    )
    assert response.status_code == 200
    return {
        (item["predicate"], item["source"]["id"], item["target"]["id"]): item["id"]
        for item in response.json()
    }


def _relation_client(store: NebulaStore, tmp_path) -> tuple[TestClient, dict[str, str]]:
    client = TestClient(
        create_app(
            store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
            auth_token="relation-token",
        )
    )
    return client, {"Authorization": "Bearer relation-token"}


async def test_duplicate_legacy_array_ids_are_rejected_before_any_write(tmp_path):
    store = NebulaStore(tmp_path / "relation-duplicates.db")
    project = await store.create(Engagement(name="Duplicate relations"))
    asset = await store.create(Asset(engagement_id=project.id, name="Gateway"))
    client, headers = _relation_client(store, tmp_path)

    duplicate = await client.post(
        "/api/v1/findings",
        headers=headers,
        json={
            "engagement_id": project.id,
            "title": "Issue",
            "asset_ids": [asset.id, asset.id],
        },
    )
    assert duplicate.status_code == 422
    assert "asset_ids" in duplicate.json()["detail"]
    assert asset.id in duplicate.json()["detail"]
    assert (await store.count(Finding)) == 0

    finding = (
        await client.post(
            "/api/v1/findings",
            headers=headers,
            json={
                "engagement_id": project.id,
                "title": "Issue",
                "asset_ids": [asset.id],
            },
        )
    ).json()
    patched = await client.patch(
        f"/api/v1/findings/{finding['id']}",
        headers=headers,
        json={"expected_revision": 1, "changes": {"asset_ids": [asset.id, asset.id]}},
    )
    assert patched.status_code == 422
    assert "asset_ids" in patched.json()["detail"]
    stored = await store.get(Finding, finding["id"])
    assert stored.revision == 1
    assert stored.asset_ids == [asset.id]
    assert set(
        (await _edge_ids(client, headers, project.id, "finding", finding["id"]))
    ) == {("affects", finding["id"], asset.id)}

    report = (
        await client.post(
            "/api/v1/reports",
            headers=headers,
            json={
                "engagement_id": project.id,
                "title": "Report",
                "finding_ids": [finding["id"]],
            },
        )
    ).json()
    body = dict(report)
    body["finding_ids"] = [finding["id"], finding["id"]]
    replaced = await client.put(
        f"/api/v1/reports/{report['id']}", headers=headers, json=body
    )
    assert replaced.status_code == 422
    assert "finding_ids" in replaced.json()["detail"]
    assert (await store.get(Report, report["id"])).revision == 1


async def test_legacy_edits_only_sync_the_arrays_the_request_changed(tmp_path):
    store = NebulaStore(tmp_path / "relation-delta.db")
    project = await store.create(Engagement(name="Delta relations"))
    asset = await store.create(Asset(engagement_id=project.id, name="Gateway"))
    other_asset = await store.create(Asset(engagement_id=project.id, name="Bastion"))
    evidence = await store.create(
        Evidence(engagement_id=project.id, evidence_type="capture", title="Proof")
    )
    client, headers = _relation_client(store, tmp_path)
    finding = (
        await client.post(
            "/api/v1/findings",
            headers=headers,
            json={
                "engagement_id": project.id,
                "title": "Issue",
                "asset_ids": [asset.id],
            },
        )
    ).json()
    linked = await client.post(
        f"/api/v1/projects/{project.id}/relations",
        headers=headers,
        json={
            "source": {"project_id": project.id, "kind": "evidence", "id": evidence.id},
            "predicate": "supports",
            "target": {
                "project_id": project.id,
                "kind": "finding",
                "id": finding["id"],
            },
        },
    )
    assert linked.status_code == 201
    affects = ("affects", finding["id"], asset.id)
    supports = ("supports", evidence.id, finding["id"])
    before = await _edge_ids(client, headers, project.id, "finding", finding["id"])
    assert set(before) == {affects, supports}

    # A title-only patch must leave both edges untouched: same rows, same ids.
    renamed = await client.patch(
        f"/api/v1/findings/{finding['id']}",
        headers=headers,
        json={"changes": {"title": "Renamed"}},
    )
    assert renamed.status_code == 200
    assert renamed.json()["asset_ids"] == [asset.id]
    assert renamed.json()["evidence_ids"] == [evidence.id]
    assert (
        await _edge_ids(client, headers, project.id, "finding", finding["id"])
    ) == before

    # Patching one array reconciles only that array's edges.
    reassigned = await client.patch(
        f"/api/v1/findings/{finding['id']}",
        headers=headers,
        json={"changes": {"asset_ids": [other_asset.id]}},
    )
    assert reassigned.status_code == 200
    moved = ("affects", finding["id"], other_asset.id)
    after = await _edge_ids(client, headers, project.id, "finding", finding["id"])
    assert set(after) == {moved, supports}
    assert after[supports] == before[supports]

    # An edge deleted through the relations API stays deleted after the next edit.
    revision = next(
        item["revision"]
        for item in (
            await client.get(
                f"/api/v1/projects/{project.id}/relations",
                headers=headers,
                params={"resource_kind": "finding", "resource_id": finding["id"]},
            )
        ).json()
        if item["id"] == after[supports]
    )
    deleted = await client.delete(
        f"/api/v1/projects/{project.id}/relations/{after[supports]}",
        headers=headers,
        params={"expected_revision": revision},
    )
    assert deleted.status_code == 204
    renamed = await client.patch(
        f"/api/v1/findings/{finding['id']}",
        headers=headers,
        json={"changes": {"title": "Renamed twice"}},
    )
    assert renamed.status_code == 200
    assert renamed.json()["evidence_ids"] == []
    assert (await _edge_ids(client, headers, project.id, "finding", finding["id"])) == {
        moved: after[moved]
    }

    # A GET -> PUT round trip with a title change keeps the edge rows as well.
    body = (
        await client.get(f"/api/v1/findings/{finding['id']}", headers=headers)
    ).json()
    body["title"] = "Replaced"
    replaced = await client.put(
        f"/api/v1/findings/{finding['id']}", headers=headers, json=body
    )
    assert replaced.status_code == 200
    assert replaced.json()["asset_ids"] == [other_asset.id]
    assert replaced.json()["evidence_ids"] == []
    assert (await _edge_ids(client, headers, project.id, "finding", finding["id"])) == {
        moved: after[moved]
    }


async def test_legacy_projection_pages_past_the_relation_list_cap(tmp_path):
    store = NebulaStore(tmp_path / "relation-paging.db")
    project = await store.create(Engagement(name="Large report"))
    finding_ids = [
        (
            await store.create(
                Finding(engagement_id=project.id, title=f"Finding {index}")
            )
        ).id
        for index in range(505)
    ]
    client, headers = _relation_client(store, tmp_path)
    created = await client.post(
        "/api/v1/reports",
        headers=headers,
        json={
            "engagement_id": project.id,
            "title": "Everything",
            "finding_ids": finding_ids,
        },
    )
    assert created.status_code == 201
    report = created.json()

    loaded = await client.get(f"/api/v1/reports/{report['id']}", headers=headers)
    assert loaded.status_code == 200
    assert sorted(loaded.json()["finding_ids"]) == sorted(finding_ids)
    listed = await client.get(
        f"/api/v1/reports?engagement_id={project.id}", headers=headers
    )
    assert listed.status_code == 200
    assert sorted(listed.json()[0]["finding_ids"]) == sorted(finding_ids)

    # A GET -> PUT round trip must not shed the inclusions past the list cap.
    body = dict(loaded.json())
    body["title"] = "Everything, retitled"
    replaced = await client.put(
        f"/api/v1/reports/{report['id']}", headers=headers, json=body
    )
    assert replaced.status_code == 200
    assert sorted(replaced.json()["finding_ids"]) == sorted(finding_ids)
    async with store.database.session() as session:
        edge_count = await session.scalar(
            select(func.count())
            .select_from(ResourceRelationRow)
            .where(ResourceRelationRow.source_id == report["id"])
        )
    assert edge_count == 505
    reloaded = await client.get(f"/api/v1/reports/{report['id']}", headers=headers)
    assert sorted(reloaded.json()["finding_ids"]) == sorted(finding_ids)


async def test_note_edits_keep_source_references_the_arrays_do_not_carry(tmp_path):
    store = NebulaStore(tmp_path / "relation-note.db")
    project = await store.create(Engagement(name="Note relations"))
    evidence = await store.create(
        Evidence(engagement_id=project.id, evidence_type="capture", title="Proof")
    )
    source = await store.create(
        KnowledgeSource(engagement_id=project.id, name="RoE", source_type="pdf")
    )
    client, headers = _relation_client(store, tmp_path)
    note = (
        await client.post(
            "/api/v1/observations",
            headers=headers,
            json={
                "engagement_id": project.id,
                "observation_type": "note",
                "title": "Note",
                "evidence_ids": [evidence.id],
            },
        )
    ).json()
    referenced = await client.post(
        f"/api/v1/projects/{project.id}/relations",
        headers=headers,
        json={
            "source": {"project_id": project.id, "kind": "note", "id": note["id"]},
            "predicate": "references",
            "target": {"project_id": project.id, "kind": "source", "id": source.id},
        },
    )
    assert referenced.status_code == 201
    before = await _edge_ids(client, headers, project.id, "note", note["id"])
    assert set(before) == {
        ("references", note["id"], evidence.id),
        ("references", note["id"], source.id),
    }

    renamed = await client.patch(
        f"/api/v1/observations/{note['id']}",
        headers=headers,
        json={"changes": {"evidence_ids": []}},
    )
    assert renamed.status_code == 200
    assert renamed.json()["evidence_ids"] == []
    assert (await _edge_ids(client, headers, project.id, "note", note["id"])) == {
        ("references", note["id"], source.id): before[
            ("references", note["id"], source.id)
        ]
    }


pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("kind", ["asset", "finding", "note"])
async def test_a_target_linked_only_by_a_relation_cannot_be_deleted(tmp_path, kind):
    store = NebulaStore(tmp_path / "relation-guard.db")
    project = await store.create(Engagement(name="Guarded relations"))
    client, headers = _relation_client(store, tmp_path)

    async def make(resource, **fields):
        response = await client.post(
            f"/api/v1/{resource}",
            headers=headers,
            json={"engagement_id": project.id, **fields},
        )
        assert response.status_code == 201
        return response.json()

    target_path, target, holder_path, holder, source, predicate, field = {
        "asset": lambda: (
            "assets",
            {"name": "Gateway"},
            "findings",
            {"title": "Issue"},
            "finding",
            "affects",
            "asset_ids",
        ),
        "finding": lambda: (
            "findings",
            {"title": "Issue"},
            "reports",
            {"title": "Report"},
            "report",
            "includes",
            "finding_ids",
        ),
        "note": lambda: (
            "observations",
            {"title": "Note", "observation_type": "note"},
            "reports",
            {"title": "Report"},
            "report",
            "includes",
            "observation_ids",
        ),
    }[kind]()
    target = await make(target_path, **target)
    holder = await make(holder_path, **holder)
    linked = await client.post(
        f"/api/v1/projects/{project.id}/relations",
        headers=headers,
        json={
            "source": {"project_id": project.id, "kind": source, "id": holder["id"]},
            "predicate": predicate,
            "target": {"project_id": project.id, "kind": kind, "id": target["id"]},
        },
    )
    assert linked.status_code == 201

    blocked = await client.delete(
        f"/api/v1/{target_path}/{target['id']}", headers=headers
    )
    assert blocked.status_code == 409
    assert (
        "Remove this note from report “Report”"
        if kind == "note"
        else f"{holder_path}.{field}"
    ) in blocked.json()["detail"]

    # Deleting the holder leaves nothing that references the target.
    for path, entity in ((holder_path, holder), (target_path, target)):
        deleted = await client.delete(f"/api/v1/{path}/{entity['id']}", headers=headers)
        assert deleted.status_code == 204


@pytest.mark.parametrize("through", ["delete", "set"])
async def test_a_link_removed_through_relations_stops_blocking_the_delete(
    tmp_path, through
):
    store = NebulaStore(tmp_path / "relation-unlinked.db")
    project = await store.create(Engagement(name="Unlinked relations"))
    asset, other, kept = [
        await store.create(Asset(engagement_id=project.id, name=name))
        for name in ("Gateway", "Other", "Kept")
    ]
    client, headers = _relation_client(store, tmp_path)
    finding = (
        await client.post(
            "/api/v1/findings",
            headers=headers,
            json={
                "engagement_id": project.id,
                "title": "Issue",
                "asset_ids": [asset.id, other.id, kept.id],
            },
        )
    ).json()
    url = f"/api/v1/projects/{project.id}/relations"
    if through == "delete":
        edges = await _edge_ids(client, headers, project.id, "finding", finding["id"])
        for item in (asset, other):
            edge = edges[("affects", finding["id"], item.id)]
            removed = await client.delete(
                f"{url}/{edge}", headers=headers, params={"expected_revision": 1}
            )
            assert removed.status_code == 204
    else:
        ref = {"project_id": project.id}
        removed = await client.put(
            f"{url}/set",
            headers=headers,
            json={
                "project_id": project.id,
                "source": {**ref, "kind": "finding", "id": finding["id"]},
                "predicate": "affects",
                "targets": [{**ref, "kind": "asset", "id": kept.id}],
            },
        )
        assert removed.status_code == 200

    blocked = await client.delete(f"/api/v1/assets/{kept.id}", headers=headers)
    assert blocked.status_code == 409
    for item in (asset, other):
        deleted = await client.delete(f"/api/v1/assets/{item.id}", headers=headers)
        assert deleted.status_code == 204, deleted.text
    stored = await store.get(Finding, finding["id"])
    assert (stored.asset_ids, stored.revision) == ([kept.id], finding["revision"])


async def test_unlinking_the_last_evidence_keeps_a_confirmed_finding_readable(tmp_path):
    store = NebulaStore(tmp_path / "relation-confirmed.db")
    project = await store.create(Engagement(name="Confirmed finding"))
    evidence = await store.create(
        Evidence(engagement_id=project.id, title="Capture", evidence_type="note")
    )
    service = ResourceRelationService(store)
    finding = await service.create_legacy_entity(
        Finding(
            engagement_id=project.id,
            title="Issue",
            status="confirmed",
            evidence_ids=[evidence.id],
            verifier_id="operator-1",
            verified_at=utc_now(),
        )
    )
    [edge] = await service.list_relations(project.id)

    await service.delete(project.id, edge.id, edge.revision)

    # A confirmed finding must name evidence, or it could not be read again.
    assert (await store.get(Finding, finding.id)).evidence_ids == [evidence.id]


async def test_unlinking_a_note_drops_its_rewritten_report_section(tmp_path):
    store = NebulaStore(tmp_path / "relation-transform.db")
    project = await store.create(Engagement(name="Rewritten section"))
    note = await store.create(
        Observation(engagement_id=project.id, observation_type="note", title="Note")
    )
    service = ResourceRelationService(store)
    report = await service.create_legacy_entity(
        Report(
            engagement_id=project.id,
            title="Draft",
            observation_ids=[note.id],
            note_transforms=[
                {
                    "observation_id": note.id,
                    "source_revision": 1,
                    "title": "Section",
                    "body": "Rewritten",
                    "provenance": {
                        "provider_profile_id": "provider-1",
                        "model": "model-1",
                        "prompt_version": "1",
                        "source_sha256": "0" * 64,
                        "instruction": "Shorten it",
                    },
                }
            ],
        )
    )
    [edge] = await service.list_relations(project.id)

    await service.delete(project.id, edge.id, edge.revision)

    stored = await store.get(Report, report.id)
    assert (stored.observation_ids, stored.note_transforms) == ([], [])


async def test_note_dependencies_name_a_report_linked_only_by_a_relation(tmp_path):
    store = NebulaStore(tmp_path / "relation-dependencies.db")
    project = await store.create(Engagement(name="Note dependencies"))
    note = await store.create(
        Observation(engagement_id=project.id, observation_type="note", title="Note")
    )
    report = await store.create(Report(engagement_id=project.id, title="Draft"))
    client, headers = _relation_client(store, tmp_path)
    linked = await client.post(
        f"/api/v1/projects/{project.id}/relations",
        headers=headers,
        json={
            "source": {"project_id": project.id, "kind": "report", "id": report.id},
            "predicate": "includes",
            "target": {"project_id": project.id, "kind": "note", "id": note.id},
        },
    )
    assert linked.status_code == 201
    url = f"/api/v1/observations/{note.id}"

    dependencies = (await client.get(f"{url}/dependencies", headers=headers)).json()
    refused = await client.delete(url, headers=headers)

    assert dependencies == {
        "observation_id": note.id,
        "deletable": False,
        "reports": [{"id": report.id, "title": "Draft", "status": "draft"}],
    }
    assert refused.status_code == 409
    assert refused.json()["code"] == "note_referenced_by_report"


async def test_an_edge_that_already_dangles_does_not_block_edits(tmp_path):
    store = NebulaStore(tmp_path / "relation-dangling.db")
    project = await store.create(Engagement(name="Dangling relations"))
    gone = await store.create(Asset(engagement_id=project.id, name="Gone"))
    kept = await store.create(Asset(engagement_id=project.id, name="Kept"))
    client, headers = _relation_client(store, tmp_path)
    finding = (
        await client.post(
            "/api/v1/findings",
            headers=headers,
            json={
                "engagement_id": project.id,
                "title": "Issue",
                "asset_ids": [gone.id, kept.id],
            },
        )
    ).json()
    # What an earlier release left behind: the asset went, its edge stayed.
    await store.delete(Asset, gone.id)
    url = f"/api/v1/findings/{finding['id']}"

    assert (await client.get(url, headers=headers)).json()["asset_ids"] == [kept.id]
    renamed = await client.patch(
        url, headers=headers, json={"changes": {"title": "Renamed"}}
    )

    assert renamed.status_code == 200
    assert renamed.json()["asset_ids"] == [kept.id]
    edges = await _edge_ids(client, headers, project.id, "finding", finding["id"])
    assert set(edges) == {("affects", finding["id"], kept.id)}


async def test_a_signed_report_keeps_a_deleted_finding_it_included(tmp_path):
    store = NebulaStore(tmp_path / "relation-signed.db")
    project = await store.create(Engagement(name="Signed report"))
    finding = await store.create(Finding(engagement_id=project.id, title="Issue"))
    service = ResourceRelationService(store)
    reports = [
        await service.create_legacy_entity(
            Report(
                engagement_id=project.id,
                title=status.value,
                status=status,
                finding_ids=[finding.id],
                signed_off_by="operator-1",
                signed_off_at=utc_now(),
            )
            if status == ReportStatus.FINAL
            else Report(
                engagement_id=project.id, title="Draft", finding_ids=[finding.id]
            )
        )
        for status in (ReportStatus.FINAL, ReportStatus.DRAFT)
    ]
    await store.delete(Finding, finding.id)

    signed, draft = await service.project_legacy_many(reports)

    assert signed.finding_ids == [finding.id]
    assert draft.finding_ids == []


async def test_relation_checks_run_inside_an_execution_worker(location):
    """A worker adds its project criteria to every statement it runs."""

    pool = PoolSettings(5, 12, 2, 5)
    control = NebulaStore(Database(location, pool_settings=pool))
    worker = None
    try:
        project = await control.create(Engagement(name="Worker relations"))
        kept = await control.create(Asset(engagement_id=project.id, name="Kept"))
        gone = await control.create(Asset(engagement_id=project.id, name="Gone"))
        free = await control.create(Asset(engagement_id=project.id, name="Free"))
        service = ResourceRelationService(control)
        finding = await service.create_legacy_entity(
            Finding(
                engagement_id=project.id, title="Issue", asset_ids=[kept.id, gone.id]
            )
        )
        signed = await service.create_legacy_entity(
            Report(
                engagement_id=project.id,
                title="Signed",
                status=ReportStatus.FINAL,
                finding_ids=[finding.id],
                signed_off_by="operator-1",
                signed_off_at=utc_now(),
            )
        )
        await control.delete(Asset, gone.id)
        note = await control.create(
            Observation(engagement_id=project.id, observation_type="note", title="Note")
        )
        draft = await control.create(Report(engagement_id=project.id, title="Draft"))
        coordinator = RuntimeCoordination(control.database)
        await coordinator.register_runtime("runtime", "fixture")
        lease = await coordinator.claim_project(project.id, "runtime")
        worker = NebulaStore(
            Database(
                location,
                bootstrap=False,
                execution_runtime_id="runtime",
                pool_settings=pool,
            )
        )
        service = ResourceRelationService(worker)

        with execution_context(lease):
            assert await service.referencing_field(kept) == "findings.asset_ids"
            assert await service.referencing_field(finding) == "reports.finding_ids"
            assert await service.referencing_field(free) is None
            with pytest.raises(ConflictError, match="findings.asset_ids"):
                await ApiEntityValidator(worker).validate_delete(kept)
            await ApiEntityValidator(worker).validate_delete(free)
            [listed] = await service.project_legacy_many([finding])
            [report] = await service.project_legacy_many([signed])
            await service.create(
                project.id,
                ResourceRelationCreate(
                    source=_ref(project.id, ResourceKind.REPORT, draft),
                    predicate=RelationPredicate.INCLUDES,
                    target=_ref(project.id, ResourceKind.NOTE, note),
                    attribution="operator-1",
                ),
            )
            linked = await _observation_dependencies(worker, note.id)
            for edge in await service.list_relations(
                project.id, resource=_ref(project.id, ResourceKind.ASSET, kept)
            ):
                await service.delete(project.id, edge.id, edge.revision)
            await ApiEntityValidator(worker).validate_delete(kept)

        assert [item.id for item in linked.reports] == [draft.id]
        assert listed.asset_ids == [kept.id]
        assert report.finding_ids == [finding.id]
    finally:
        for store in filter(None, (worker, control)):
            await store.event_history.close()
            await store.database.dispose()
