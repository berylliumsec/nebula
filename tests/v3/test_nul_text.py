"""NUL characters are stored as U+FFFD on SQLite and PostgreSQL alike."""

import asyncio

import pytest
from sqlalchemy import insert, select, update

from nebula.v3.api import create_app
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.database import BootstrapStateRow, Database
from nebula.v3.database_pool import PoolSettings
from nebula.v3.domain import (
    ChatMessage,
    ChatSession,
    Engagement,
    Finding,
    Observation,
    Report,
    ToolCall,
)
from nebula.v3.importer import LegacyEngagementImporter
from nebula.v3.nul_text import dump_json
from nebula.v3.storage import ConflictError, NebulaStore
from tests.v3.async_test_support import AsyncTestClient
from tests.v3.test_runtime_coordination import (
    anyio_backend as anyio_backend,
    location as location,
)

pytestmark = pytest.mark.anyio
NUL, SAFE = "a\x00b", "a\ufffdb"


@pytest.fixture
async def store(location):
    store = NebulaStore(Database(location, pool_settings=PoolSettings(5, 12, 2, 5)))
    try:
        yield store
    finally:
        await store.event_history.close()
        await store.database.dispose()


def test_only_the_nul_escape_is_replaced():
    # A backslash followed by "u0000" is ordinary text, not a NUL.
    assert dump_json(["\\u0000", "\\\x00", NUL]) == (
        r'["\\u0000", "\\\ufffd", "a\ufffdb"]'
    )
    assert dump_json({NUL: 1}) == r'{"a\ufffdb": 1}'


async def test_records_with_nul_are_saved_and_stay_queryable(store):
    project = await store.create(Engagement(name=NUL))
    chat = await store.create(
        ChatSession(
            engagement_id=project.id, title=NUL, model="m", provider_profile_id="p"
        )
    )
    records = [
        Observation(
            engagement_id=project.id, observation_type="note", title="t", body=NUL
        ),
        Finding(engagement_id=project.id, title="t", description=NUL),
        Report(engagement_id=project.id, title=NUL),
        ChatMessage(
            engagement_id=project.id,
            session_id=chat.id,
            sequence=1,
            role="user",
            content=NUL,
        ),
        ToolCall(
            engagement_id=project.id,
            run_id="run",
            tool_name="x",
            risk_class="local_read",
            result={"stdout": NUL},
        ),
    ]
    for record in records:
        await store.create(record)

    assert (await store.get(Engagement, project.id)).name == SAFE
    assert (await store.get(ChatSession, chat.id)).title == SAFE
    for model, field, value in (
        (Observation, "body", SAFE),
        (Finding, "description", SAFE),
        (Report, "title", SAFE),
        (ChatMessage, "content", SAFE),
        (ToolCall, "result", {"stdout": SAFE}),
    ):
        # A filter on any field makes PostgreSQL read inside the JSON value.
        [saved] = await store.find_entities(
            model, {"engagement_id": project.id}, engagement_id=project.id
        )
        assert getattr(saved, field) == value

    renamed = await store.update(ChatSession, chat.id, {"title": f"new {NUL}"})
    assert (await store.get(ChatSession, renamed.id)).title == f"new {SAFE}"
    await store.delete_chat_session(chat.id)


async def test_many_rows_saved_in_one_statement_are_cleaned(store):
    rows = [{"key": f"synthetic-{n}", "status": NUL} for n in range(3)]
    async with store.database.session() as session:
        # RETURNING makes SQLAlchemy fold the rows into one INSERT.
        saved = await session.scalars(
            insert(BootstrapStateRow).returning(BootstrapStateRow.status), rows
        )
        assert list(saved) == [SAFE] * 3
        await session.commit()
    async with store.database.session() as session:
        await session.execute(
            update(BootstrapStateRow),
            [{"key": row["key"], "status": f"{NUL}2"} for row in rows],
        )
        await session.commit()
        found = await session.scalars(
            select(BootstrapStateRow.status).where(
                BootstrapStateRow.key.startswith("synthetic-")
            )
        )
        assert list(found) == [f"{SAFE}2"] * 3


async def test_an_event_with_nul_is_idempotent(store):
    project = await store.create(Engagement(name="Events"))

    async def append(text):
        return await store.append_operation_event(
            "operation",
            "execution",
            project.id,
            "output",
            {"text": text},
            idempotency_key="once",
        )

    first = await append(NUL)
    assert (await append(NUL)).id == first.id
    with pytest.raises(ConflictError, match="idempotency key"):
        await append("different")


async def test_notes_and_projects_with_nul_work_through_the_api(store, tmp_path):
    headers = {"Authorization": "Bearer t"}
    app = create_app(
        store, auth_token="t", mission_checkpoint_path=tmp_path / "checkpoints.db"
    )
    async with AsyncTestClient(app) as client:
        project = await client.post(
            "/api/v1/engagements", headers=headers, json={"name": NUL}
        )
        assert project.status_code == 201, project.text
        note = await client.post(
            "/api/v1/observations",
            headers=headers,
            json={
                "engagement_id": project.json()["id"],
                "observation_type": "note",
                "title": "Findable",
                "body": NUL,
            },
        )
        assert note.status_code == 201, note.text
        saved = await client.get(
            f"/api/v1/observations/{note.json()['id']}", headers=headers
        )
        assert saved.json()["body"] == SAFE
        # The search index catches up in bounded steps, one per request.
        for _ in range(50):
            found = await client.get(
                "/api/v1/search",
                headers=headers,
                params={"query": "Findable", "active_project": project.json()["id"]},
            )
            assert found.status_code == 200, found.text
            if not found.json()["partial_index"]:
                break
            await asyncio.sleep(0.1)
        assert note.json()["id"] in found.text


async def test_legacy_history_with_nul_is_imported(store, tmp_path):
    source = tmp_path / "legacy"
    source.mkdir()
    (source / "engagement_details.json").write_text('{"engagement_name": "L"}')
    (source / "history.txt").write_bytes(b"cat /proc/x\x00y\n")

    report = await LegacyEngagementImporter(
        store, ArtifactStore(tmp_path / "artifacts")
    ).import_engagement(source)

    assert report.status == "completed", report.errors
    [history] = await store.list_entities(Observation)
    assert history.body == "cat /proc/x\ufffdy"
