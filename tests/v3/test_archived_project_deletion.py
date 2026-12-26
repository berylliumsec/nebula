"""Archived deletion: atomic ownership cleanup without any filesystem removal."""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import pytest
from tests.v3.async_test_support import AsyncTestClient as TestClient
from sqlalchemy import insert, select, func
from nebula.v3 import execution_kernel
from nebula.v3.api import create_app
from nebula.v3.butler_memory import ButlerMemoryService
from nebula.v3.domain import Engagement, Asset, AgentRun, ChatQueue, RunStatus
from nebula.v3.storage import NebulaStore, NotFoundError
from nebula.v3.database import EntityRow, SearchDocumentRow
from nebula.v3.application_model.persistence import graphs, edits


async def setup(tmp_path, **services):
    store = NebulaStore(tmp_path / "core.db")
    folder = tmp_path / "host"
    folder.mkdir()
    (folder / "keep.txt").write_text("host data")
    project = await store.create(
        Engagement(name="Delete archive", status="archived", workspace_path=str(folder))
    )
    client = TestClient(create_app(store, auth_token="test-token", **services))
    return store, project, client, folder


async def remove(client, project, revision=None):
    return await client.delete(
        f"/api/v1/engagements/{project.id}",
        headers={
            "Authorization": "Bearer test-token",
            "If-Match": str(revision or project.revision),
        },
    )


async def test_archive_deletion_cleans_owned_records_and_preserves_folder_and_other_project(
    tmp_path,
):
    store, project, client, folder = await setup(tmp_path)
    asset = await store.create(Asset(engagement_id=project.id, name="Owned"))
    other = await store.create(Engagement(name="Unrelated", workspace_path=str(folder)))
    other_asset = await store.create(Asset(engagement_id=other.id, name="Keep"))
    run = await store.create(
        AgentRun(
            engagement_id=project.id,
            objective="Fixture only",
            status=RunStatus.COMPLETE,
        )
    )
    (await store.append_event(run.id, "run.completed", {}))
    async with store.database.session() as session:
        for owner in (project.id, other.id):
            (
                await session.execute(
                    insert(graphs).values(project_id=owner, revision=1, payload={})
                )
            )
            (
                await session.execute(
                    insert(edits).values(
                        project_id=owner,
                        revision=1,
                        idempotency_key="fixture",
                        digest="fixture",
                        payload={},
                    )
                )
            )
    assert (await remove(client, project)).status_code == 204
    for model, id in ((Engagement, project.id), (Asset, asset.id), (AgentRun, run.id)):
        with pytest.raises(NotFoundError):
            (await store.get(model, id))
    assert (await store.get(Asset, other_asset.id)).name == "Keep"
    assert (folder / "keep.txt").read_text() == "host data"
    assert await store.event_history.wait_idle(10)
    assert (await store.replay_events(run.id)) == []
    async with store.database.session() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(EntityRow)
                .where(EntityRow.engagement_id == project.id)
            )
        ) == 0
        assert (
            await session.scalar(
                select(func.count())
                .select_from(SearchDocumentRow)
                .where(SearchDocumentRow.project_id == project.id)
            )
        ) == 0
        for table in (graphs, edits):
            assert list((await session.scalars(select(table.c.project_id)))) == [
                other.id
            ]
    assert (await remove(client, project)).status_code == 404


@pytest.mark.parametrize(
    "mode", ["revision", "restored", "missing_revision", "running", "queue"]
)
async def test_archive_deletion_rejects_stale_or_busy_requests_without_partial_cleanup(
    tmp_path, mode
):
    store, project, client, folder = await setup(tmp_path)
    asset = await store.create(Asset(engagement_id=project.id, name="Keep until safe"))
    if mode == "restored":
        (
            await store.update(
                Engagement,
                project.id,
                {"status": "active"},
                expected_revision=project.revision,
            )
        )
    if mode == "running":
        (
            await store.create(
                AgentRun(
                    engagement_id=project.id,
                    objective="Fixture only",
                    status=RunStatus.RUNNING,
                )
            )
        )
    if mode == "queue":
        (
            await store.create(
                ChatQueue(
                    engagement_id=project.id,
                    session_id="fixture",
                    items=[{"status": "queued"}],
                )
            )
        )
    response = (
        (
            await client.delete(
                f"/api/v1/engagements/{project.id}",
                headers={"Authorization": "Bearer test-token"},
            )
        )
        if mode == "missing_revision"
        else await remove(client, project, 99 if mode == "revision" else None)
    )
    assert response.status_code == 409
    assert (await store.get(Asset, asset.id)).name == "Keep until safe"
    assert (folder / "keep.txt").read_text() == "host data"


@pytest.mark.parametrize("status", ["starting", "running", "waiting_approval"])
async def test_session_envelope_without_live_turn_does_not_block_archive_deletion(
    tmp_path, status
):
    from nebula.v3.domain import HarnessSession

    store, project, client, folder = await setup(tmp_path)
    session = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id="fixture",
            model="fixture",
            status=status,
        )
    )
    assert (await remove(client, project)).status_code == 204
    with pytest.raises(NotFoundError):
        (await store.get(HarnessSession, session.id))
    assert (folder / "keep.txt").read_text() == "host data"


@pytest.mark.parametrize("status", ["queued", "running", "waiting_approval"])
async def test_actual_harness_turn_still_blocks_archive_deletion(tmp_path, status):
    from nebula.v3.domain import HarnessSession, HarnessTurn

    store, project, client, folder = await setup(tmp_path)
    session = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id="fixture",
            model="fixture",
            status="idle",
        )
    )
    turn = await store.create(
        HarnessTurn(
            engagement_id=project.id,
            harness_session_id=session.id,
            origin="analysis",
            prompt="Fixture only; never execute",
            status=status,
        )
    )
    response = await remove(client, project)
    assert response.status_code == 409
    assert "unfinished harness turns" in response.json()["detail"]
    assert (await store.get(HarnessTurn, turn.id)).status == status
    assert (folder / "keep.txt").read_text() == "host data"


pytestmark = pytest.mark.anyio


async def _lesson(memory, project_id, content, scope="project_lesson"):
    return await memory._save(
        source_project_id=project_id,
        scope=scope,
        content=content,
        source_kind="verified_core_result",
        source_label="Synthetic result",
        source_ref=None,
    )


async def _memories(memory):
    async with memory._connect() as connection:
        rows = await (
            await connection.execute(
                "SELECT content FROM butler_memories UNION ALL "
                "SELECT project_id FROM butler_memory_event_cursors"
            )
        ).fetchall()
    return {row[0] for row in rows}


@pytest.mark.parametrize("archived", [True, False])
async def test_deleting_a_project_deletes_its_butler_lessons(tmp_path, archived):
    memory = ButlerMemoryService(tmp_path / "butler-memory.sqlite3")
    store, project, client, _folder = await setup(
        tmp_path, butler_memory_service=memory
    )
    if not archived:
        project = await store.update(Engagement, project.id, {"status": "active"})
    other = await store.create(Engagement(name="Unrelated"))
    await _lesson(memory, project.id, "The deleted client's own private lesson.")
    await _lesson(memory, project.id, "A lesson for every project.", "global_lesson")
    await _lesson(memory, other.id, "The other project's own lesson.")
    await memory._advance_event_cursor(project.id, 4)
    await memory._advance_event_cursor(other.id, 5)

    assert (await remove(client, project)).status_code == 204
    assert await _memories(memory) == {
        "A lesson for every project.",
        "The other project's own lesson.",
        other.id,
    }


async def test_starting_core_keeps_lessons_of_projects_its_database_lacks(tmp_path):
    # Two databases use one memory file: a copy, and the original in which a
    # project was created afterwards. The copy cannot tell that from a deletion.
    copied = NebulaStore(tmp_path / "copy.db")
    known = await copied.create(Engagement(name="In both databases"))
    memory = ButlerMemoryService(tmp_path / "butler-memory.sqlite3")
    await _lesson(memory, known.id, "The first project's own lesson.")
    await _lesson(memory, "created-after-the-copy", "The second project's own lesson.")
    await memory._advance_event_cursor("created-after-the-copy", 4)
    before = await _memories(memory)

    async with TestClient(
        create_app(copied, auth_token="test-token", butler_memory_service=memory)
    ):
        pass
    assert await _memories(memory) == before


async def test_failed_lesson_removal_keeps_them_and_says_so(tmp_path, monkeypatch):
    memory = ButlerMemoryService(tmp_path / "butler-memory.sqlite3")
    store, project, client, _folder = await setup(
        tmp_path, butler_memory_service=memory
    )
    await _lesson(memory, project.id, "The deleted client's own private lesson.")
    reported = []
    monkeypatch.setattr(
        execution_kernel,
        "record_caught_exception",
        lambda feature, code, message, *args, **kwargs: reported.append(
            (code, message)
        ),
    )

    async def unavailable():
        raise OSError("synthetic memory outage")

    monkeypatch.setattr(memory, "_ensure_ready", unavailable)
    assert (await remove(client, project)).status_code == 204
    with pytest.raises(NotFoundError):
        await store.get(Engagement, project.id)
    assert await _memories(memory) == {"The deleted client's own private lesson."}
    assert reported == [
        (
            "butler.memory_project_delete_failed",
            "A deleted project's Butler lessons could not be removed and remain stored.",
        )
    ]
