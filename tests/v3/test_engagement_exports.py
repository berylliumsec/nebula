from tests.v3.async_test_support import (
    AsyncTestClient,
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import json
import zipfile

import pytest

from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import (
    ChatSnapshotPart,
    Engagement,
    EngagementExport,
    EngagementExportStatus,
    Evidence,
)
from nebula.v3.engagement_exports import EngagementExportService
from nebula.v3.exporter import ExportSpaceError, export_engagement
from nebula.v3.storage import NebulaStore

pytestmark = pytest.mark.anyio


async def _project(tmp_path, evidence: int = 3):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Large project"))
    artifact = await store.create(
        artifacts.put_bytes(b"proof", engagement_id=engagement.id, filename="p.txt")
    )
    await store.create_many(
        [
            Evidence(
                engagement_id=engagement.id,
                evidence_type="note",
                title=f"Evidence {index}",
                artifact_id=artifact.id,
                sha256=artifact.sha256,
            )
            for index in range(evidence)
        ]
    )
    await store.create(
        ChatSnapshotPart(
            engagement_id=engagement.id,
            session_id="session",
            sha256="c" * 64,
            value={"request": "internal"},
        )
    )
    return store, artifacts, engagement, artifact


async def test_keyset_pages_read_every_record_once_in_order(tmp_path):
    store, _artifacts, engagement, _artifact = await _project(tmp_path, evidence=7)

    pages = [
        page
        async for page in store.iter_project_entity_pages(
            Evidence, engagement.id, page_size=2, id_page_size=3
        )
    ]

    ids = [entity.id for page in pages for entity in page]
    assert len(ids) == len(set(ids)) == 7
    listed = await store.list_entities(Evidence, engagement_id=engagement.id)
    assert ids == [entity.id for entity in listed]


async def test_bundle_leaves_out_request_snapshots_and_optionally_files(tmp_path):
    store, artifacts, engagement, artifact = await _project(tmp_path)
    destination = tmp_path / "slim.nebula.zip"

    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
        include_artifact_files=False,
    )

    assert "chat_snapshot_parts" in manifest.excluded_entity_kinds
    assert "chat_snapshot_parts" not in manifest.entity_counts
    assert manifest.entity_counts["evidence"] == 3
    assert manifest.artifact_files_included is False
    with zipfile.ZipFile(destination) as archive:
        names = archive.namelist()
        assert "entities/chat_snapshot_parts.json" not in names
        assert f"blobs/sha256/{artifact.sha256}" not in names
        assert len(json.loads(archive.read("entities/evidence.json"))) == 3
        assert len(json.loads(archive.read("entities/artifacts.json"))) == 1


async def test_export_stops_before_the_disk_floor_and_leaves_no_file(tmp_path):
    store, artifacts, engagement, _artifact = await _project(tmp_path)
    destination = tmp_path / "full.nebula.zip"

    with pytest.raises(ExportSpaceError, match="running out of disk space"):
        await export_engagement(
            engagement_id=engagement.id,
            destination=destination,
            store=store,
            artifact_store=artifacts,
            free_space_floor=1 << 62,
        )

    assert list(tmp_path.glob("*.nebula.zip*")) == []
    assert list(tmp_path.glob(".full.nebula.zip.*")) == []


async def _settled(store, export_id, timeout=60.0) -> EngagementExport:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        export = await store.get(EngagementExport, export_id)
        if export.status not in {
            EngagementExportStatus.QUEUED,
            EngagementExportStatus.EXPORTING,
        }:
            return export
        assert asyncio.get_running_loop().time() < deadline, export
        await asyncio.sleep(0.1)


async def test_next_worker_restarts_an_export_its_stopped_owner_left(tmp_path):
    store, artifacts, engagement, _artifact = await _project(tmp_path)
    # The stopped worker had started the export and left a half-written file.
    left = await store.create(
        EngagementExport(
            engagement_id=engagement.id,
            status=EngagementExportStatus.EXPORTING,
            attempts=1,
        )
    )
    exports_root = tmp_path / "exports"
    partial = exports_root / engagement.id / f".{left.id}-1.nebula.zip.x.tmp"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"partial")
    service = EngagementExportService(
        store=store, artifact_store=artifacts, exports_root=exports_root
    )

    await service.startup()
    try:
        ready = await _settled(store, left.id)
    finally:
        await service.shutdown()

    assert ready.status == EngagementExportStatus.READY, ready.error_detail
    assert ready.attempts == 2
    assert not partial.exists()
    _export, path = await service.file(engagement.id, ready.id)
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        assert ready.size_bytes == path.stat().st_size

    # A newer bundle replaces the older file; one bundle per project stays.
    service = EngagementExportService(
        store=store, artifact_store=artifacts, exports_root=exports_root
    )
    newer = await service.request(engagement.id, include_artifact_files=True)
    try:
        newer = await _settled(store, newer.id)
    finally:
        await service.shutdown()
    assert newer.status == EngagementExportStatus.READY
    replaced = await store.get(EngagementExport, ready.id)
    assert replaced.status == EngagementExportStatus.REPLACED
    assert not path.exists()


async def test_cancel_stops_the_helper_and_removes_its_file(tmp_path):
    store, artifacts, engagement, _artifact = await _project(tmp_path)
    exports_root = tmp_path / "exports"
    # A helper that never finishes stands in for a very large project.
    service = EngagementExportService(
        store=store,
        artifact_store=artifacts,
        exports_root=exports_root,
        command=["/bin/sh", "-c", "sleep 600", "helper"],
    )
    started = await service.request(engagement.id, include_artifact_files=True)
    # A second request joins the running export instead of starting another.
    joined = await service.request(engagement.id, include_artifact_files=False)
    assert joined.id == started.id

    cancelled = await service.cancel(engagement.id, started.id)
    await service.shutdown()

    assert cancelled.status == EngagementExportStatus.CANCELLED
    assert not service._tasks
    assert [path for path in exports_root.rglob("*") if path.is_file()] == []


async def test_an_export_whose_folder_cannot_be_created_fails(tmp_path):
    store, artifacts, engagement, _artifact = await _project(tmp_path)
    exports_root = tmp_path / "exports"
    exports_root.write_text("a file where the folder belongs")
    service = EngagementExportService(
        store=store, artifact_store=artifacts, exports_root=exports_root
    )
    started = await service.request(engagement.id, include_artifact_files=False)
    failed = await _settled(store, started.id)
    assert failed.status == EngagementExportStatus.FAILED
    assert str(exports_root) in failed.error_detail

    # Exporting again starts a new export instead of joining the failed one.
    exports_root.unlink()
    again = await service.request(engagement.id, include_artifact_files=False)
    try:
        assert again.id != started.id
        ready = await _settled(store, again.id)
        assert ready.status == EngagementExportStatus.READY, ready.error_detail
    finally:
        await service.shutdown()


async def test_deleting_a_project_stops_its_export_and_keeps_its_bundle(tmp_path):
    store, artifacts, engagement, _artifact = await _project(tmp_path)
    other = await store.create(Engagement(name="Other"))
    # A helper that never finishes, so one export is still running.
    exports = EngagementExportService(
        store=store,
        artifact_store=artifacts,
        exports_root=tmp_path / "exports",
        command=["sleep", "600"],
    )
    client = AsyncTestClient(
        create_app(
            store,
            artifact_store=artifacts,
            auth_token="test-token",
            engagement_export_service=exports,
        )
    )
    headers = {"Authorization": "Bearer test-token"}
    for project_id in (engagement.id, other.id):
        directory = tmp_path / "exports" / project_id
        directory.mkdir(parents=True)
        (directory / "saved-1.nebula.zip").write_bytes(b"bundle")
    await exports.request(engagement.id, include_artifact_files=False)
    task = next(iter(exports._tasks.values()))
    archived = await store.update(Engagement, engagement.id, {"status": "archived"})

    deleted = await client.delete(
        f"/api/v1/engagements/{engagement.id}",
        headers={**headers, "If-Match": str(archived.revision)},
    )

    assert deleted.status_code == 204, deleted.text
    assert task.done() and not exports._tasks
    for project_id in (engagement.id, other.id):
        directory = tmp_path / "exports" / project_id
        assert [path.name for path in directory.iterdir()] == ["saved-1.nebula.zip"]
