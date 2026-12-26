"""The conversation snapshot can find Work saved in a child project."""

import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.domain import ChatSession, ChatTurn, ChatTurnStatus, Engagement
from nebula.v3.storage import NebulaStore
from nebula.v3.work import WorkCheckIn, WorkCreate, WorkService


async def test_recent_work_updates_filter_finds_parent_chat_in_child_project(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    parent = await store.create(Engagement(name="Portfolio"))
    child = await store.create(
        Engagement(name="Child project", parent_engagement_id=parent.id)
    )
    chat = await store.create(
        ChatSession(
            engagement_id=parent.id,
            title="Progress review",
            model="fixture",
            provider_profile_id="fixture-provider",
        )
    )
    unrelated = await store.create(
        ChatSession(
            engagement_id=parent.id,
            title="Other",
            model="fixture",
            provider_profile_id="fixture-provider",
        )
    )
    work = WorkService(store)
    item = await work.create(
        child.id,
        WorkCreate(title="Complete project task", source_kind="import"),
        actor_id="fixture",
    )
    update = await work.check_in(
        child.id,
        item.id,
        WorkCheckIn(summary="The current step is complete."),
        actor_kind="agent",
        actor_id=chat.id,
        source_session_id=chat.id,
        allow_parent_source_session=True,
    )
    client = TestClient(create_app(store, auth_token="test-token"))
    auth = {"Authorization": "Bearer test-token"}

    response = await client.get(
        "/api/v1/work/updates",
        params={"source_session_id": chat.id, "limit": 1},
        headers=auth,
    )
    assert response.status_code == 200, response.text
    assert [entry["id"] for entry in response.json()] == [update.id]
    assert response.json()[0]["engagement_id"] == child.id
    assert response.json()[0]["source_engagement_id"] == parent.id
    assert (
        await client.get(
            "/api/v1/work/updates",
            params={"source_session_id": unrelated.id},
            headers=auth,
        )
    ).json() == []


async def test_kernel_work_reads_keep_to_the_requested_project(tmp_path):
    store = NebulaStore(tmp_path / "core.db")
    service = WorkService(store)
    items, updates = {}, {}
    for name in ("First", "Second"):
        project = await store.create(Engagement(name=name, work_enabled=True))
        item = await service.create(
            project.id, WorkCreate(title=name), actor_id="operator"
        )
        items[project.id] = item.id
        updates[project.id] = (
            await service.check_in(
                project.id,
                item.id,
                WorkCheckIn(summary=name),
                actor_kind="operator",
                actor_id="operator",
            )
        ).id
        chat = await store.create(
            ChatSession(
                engagement_id=project.id,
                title=name,
                model="fixture",
                provider_profile_id="fixture-provider",
            )
        )
        await store.create(
            ChatTurn(
                engagement_id=project.id,
                session_id=chat.id,
                model="fixture",
                provider_profile_id="fixture-provider",
                status=ChatTurnStatus.ROUTING,
            )
        )
    first, second = items
    client = TestClient(create_app(store, auth_token="test-token"))
    auth = {"Authorization": "Bearer test-token"}

    async def rows(path, **params):
        response = await client.get(f"/api/v1/work/{path}", params=params, headers=auth)
        assert response.status_code == 200, response.text
        return response.json()

    for project_id in items:
        assert [row["id"] for row in await rows("items", engagement_id=project_id)] == [
            items[project_id]
        ]
        assert [
            row["id"] for row in await rows("updates", engagement_id=project_id)
        ] == [updates[project_id]]
        assert [
            row["engagement_id"]
            for row in await rows("agents", engagement_id=project_id)
        ] == [project_id]
    # Without a project the reads still cover every project.
    for path in ("items", "updates", "agents"):
        assert {row["engagement_id"] for row in await rows(path)} == {first, second}
        both = await client.get(
            f"/api/v1/work/{path}",
            params=[("engagement_id", first), ("engagement_id", second)],
            headers=auth,
        )
        assert both.status_code == 409


pytestmark = pytest.mark.anyio
