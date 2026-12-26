from __future__ import annotations
import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import base64

from tests.v3.async_test_support import AsyncTestClient as TestClient
from tests.v3.test_postgresql_core import (
    postgresql_store as postgresql_store,
    postgresql_url as postgresql_url,
)
from sqlalchemy import select, update

from nebula.v3.api import create_app
from nebula.v3.database import EntityRow, SearchDocumentRow
from nebula.v3.domain import (
    Asset,
    BrowserSession,
    BrowserTabState,
    ChatSession,
    CommandExecution,
    Engagement,
    Observation,
    ProviderProfile,
)
from nebula.v3.storage import NebulaStore


def _auth() -> dict[str, str]:
    return {"Authorization": "Bearer test-token"}


async def test_search_is_active_project_first_and_paginates(tmp_path):
    store = NebulaStore(tmp_path / "search.db")
    first = Engagement(name="Alpha")
    second = Engagement(name="Beta")
    (await store.create_many([first, second]))
    (
        await store.create(
            Asset(engagement_id=first.id, name="Shared gateway", hostname="alpha.test")
        )
    )
    (
        await store.create(
            Asset(engagement_id=second.id, name="Shared gateway", hostname="beta.test")
        )
    )
    client = TestClient(create_app(store, auth_token="test-token"))

    active = await client.get(
        "/api/v1/search",
        params={"query": "gateway", "active_project": first.id, "limit": 1},
        headers=_auth(),
    )
    assert active.status_code == 200
    assert len(active.json()["items"]) == 1
    assert active.json()["items"][0]["ref"]["project_id"] == first.id
    all_projects = (
        await client.get(
            "/api/v1/search",
            params={
                "query": "gateway",
                "active_project": first.id,
                "scope": "all",
                "limit": 1,
            },
            headers=_auth(),
        )
    ).json()
    assert all_projects["items"][0]["project"] == "Alpha"
    assert all_projects["next_cursor"]
    second_page = (
        await client.get(
            "/api/v1/search",
            params={
                "query": "gateway",
                "active_project": first.id,
                "scope": "all",
                "limit": 1,
                "cursor": all_projects["next_cursor"],
            },
            headers=_auth(),
        )
    ).json()
    assert second_page["items"][0]["project"] == "Beta"
    assert any(action["id"] == "open" for action in all_projects["items"][0]["actions"])


async def _assert_non_ascii_names_are_found(store: NebulaStore) -> None:
    names = ["\u00dcbersicht", "\u00c9TUDE r\u00e9seau", "Stra\u00dfe", "Plain Name"]
    await store.create_many([Engagement(name=name) for name in names])
    client = TestClient(create_app(store, auth_token="test-token"))
    for query, name in [
        *((name, name) for name in names),
        ("\u00c9TUDE", "\u00c9TUDE r\u00e9seau"),
        ("STRA\u00dfE", "Stra\u00dfe"),
        ("PLAIN", "Plain Name"),
    ]:
        found = await client.get(
            "/api/v1/search",
            params={"query": query, "scope": "all"},
            headers=_auth(),
        )
        assert [item["label"] for item in found.json()["items"]] == [name], query


async def test_search_finds_non_ascii_names(tmp_path):
    await _assert_non_ascii_names_are_found(NebulaStore(tmp_path / "search.db"))


async def test_search_finds_non_ascii_names_on_postgresql(postgresql_store):
    await _assert_non_ascii_names_are_found(postgresql_store)


async def test_search_projection_excludes_secrets_outputs_and_url_queries(tmp_path):
    store = NebulaStore(tmp_path / "privacy.db")
    project = Engagement(name="Privacy")
    (await store.create(project))
    command = CommandExecution(
        engagement_id=project.id,
        session_id="session",
        process_id="process",
        command="curl example.test",
        command_sha256="a" * 64,
        runtime_digest="sha256:" + "b" * 64,
        policy_revision=1,
        error="SECRET_OUTPUT_MUST_NOT_BE_INDEXED",
    )
    browser = BrowserSession(
        engagement_id=project.id,
        name="Browser",
        identity_id="identity",
        tabs=[
            BrowserTabState(
                id="tab",
                title="Portal",
                url="https://example.test/path?token=SECRET_QUERY#private",
            )
        ],
    )
    note = Observation(
        engagement_id=project.id,
        observation_type="note",
        title="Explicit note",
        body="operator saved durable note",
    )
    (await store.create_many([command, browser, note]))
    async with store.database.session() as session:
        documents = {
            row.id: row for row in (await session.scalars(select(SearchDocumentRow)))
        }
    command_text = f"{documents[command.id].label} {documents[command.id].description} {documents[command.id].content}"
    browser_text = f"{documents[browser.id].label} {documents[browser.id].description} {documents[browser.id].content}"
    assert "SECRET_OUTPUT" not in command_text
    assert "SECRET_QUERY" not in browser_text
    assert "token=" not in browser_text
    browser_tab = next(
        row for row in documents.values() if row.resource_kind == "browser_tab"
    )
    assert browser_tab.resource_id == f"{browser.id}/tab"
    assert browser_tab.description == "https://example.test/path"
    assert "operator saved durable note" in documents[note.id].description


async def test_search_repairs_a_stale_projection(tmp_path):
    store = NebulaStore(tmp_path / "stale.db")
    project = Engagement(name="Before")
    (await store.create(project))
    async with store.database.session() as session:
        (
            await session.execute(
                update(EntityRow)
                .where(EntityRow.id == project.id)
                .values(
                    revision=2,
                    payload={
                        **project.model_dump(mode="json"),
                        "name": "After",
                        "revision": 2,
                    },
                )
            )
        )
    client = TestClient(create_app(store, auth_token="test-token"))
    response = await client.get(
        "/api/v1/search",
        params={"query": "After", "active_project": project.id},
        headers=_auth(),
    )
    assert response.status_code == 200
    assert response.json()["partial_index"] is True
    assert response.json()["items"][0]["label"] == "After"


async def test_temporary_conversations_do_not_keep_the_projection_stale(tmp_path):
    store = NebulaStore(tmp_path / "popup.db")
    project = await store.create(Engagement(name="Popup project"))
    provider = await store.create(
        ProviderProfile(name="Local", provider_type="vllm", is_local=True)
    )
    (
        await store.create(
            ChatSession(
                engagement_id=project.id,
                title="Durable conversation",
                provider_profile_id=provider.id,
                model="model-a",
            )
        )
    )
    (
        await store.create(
            ChatSession(
                engagement_id=project.id,
                title="Ask Nebula popup",
                provider_profile_id=provider.id,
                model="model-a",
                metadata={"temporary_assistant": True},
            )
        )
    )
    client = TestClient(create_app(store, auth_token="test-token"))

    # The popup session is deliberately never projected, so its presence must
    # not read as a stale index on every search.
    for _ in range(2):
        response = await client.get(
            "/api/v1/search",
            params={"query": "conversation", "active_project": project.id},
            headers=_auth(),
        )
        assert response.status_code == 200
        assert response.json()["partial_index"] is False
        labels = [item["label"] for item in response.json()["items"]]
        assert labels == ["Durable conversation"]


def _cursor(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


async def test_search_does_not_blame_the_cursor_for_a_stale_projection_kind(tmp_path):
    store = NebulaStore(tmp_path / "stale-kind.db")
    project = await store.create(Engagement(name="Stale kind"))
    async with store.database.session() as session:
        (
            await session.execute(
                update(SearchDocumentRow)
                .where(SearchDocumentRow.id == project.id)
                .values(resource_kind="retired_kind")
            )
        )
    client = TestClient(create_app(store, auth_token="test-token"))

    response = await client.get(
        "/api/v1/search",
        params={"query": "Stale", "active_project": project.id},
        headers=_auth(),
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] != "invalid search cursor"
    assert "retired_kind" in response.json()["detail"]


async def test_search_rejects_a_cursor_that_is_not_a_page_offset(tmp_path):
    store = NebulaStore(tmp_path / "cursor.db")
    project = await store.create(Engagement(name="Cursor"))
    client = TestClient(create_app(store, auth_token="test-token"))

    for cursor in (_cursor("-1"), _cursor("abc"), "%%%"):
        response = await client.get(
            "/api/v1/search",
            params={"query": "Cursor", "active_project": project.id, "cursor": cursor},
            headers=_auth(),
        )
        assert response.status_code == 422, (cursor, response.text)
        assert response.json()["detail"] == "invalid search cursor"


pytestmark = pytest.mark.anyio


async def _assert_words_match_literally(store: NebulaStore) -> None:
    project = await store.create(Engagement(name="Lab"))
    await store.create_many(
        [
            Asset(engagement_id=project.id, name=name)
            for name in ("CORP\\admin", "db_01", "dbx01", "100% load", "1001 load")
        ]
    )
    client = TestClient(create_app(store, auth_token="test-token"))
    for query, name in [
        ("corp\\admin", "CORP\\admin"),
        ("db_01", "db_01"),
        ("100%", "100% load"),
    ]:
        found = await client.get(
            "/api/v1/search",
            params={"query": query, "scope": "all"},
            headers=_auth(),
        )
        assert [item["label"] for item in found.json()["items"]] == [name], query


async def test_search_words_are_not_patterns(tmp_path):
    await _assert_words_match_literally(NebulaStore(tmp_path / "search.db"))


async def test_search_words_are_not_patterns_on_postgresql(postgresql_store):
    await _assert_words_match_literally(postgresql_store)


async def test_the_exact_name_is_found_among_thousands_of_matches(tmp_path):
    store = NebulaStore(tmp_path / "search.db")
    project = await store.create(Engagement(name="Lab"))
    for start in range(0, 2100, 300):
        await store.create_many(
            [
                Asset(engagement_id=project.id, name=f"gateway-{start + index}.test")
                for index in range(300)
            ]
        )
    await store.create(Asset(engagement_id=project.id, name="Gateway"))
    client = TestClient(create_app(store, auth_token="test-token"))
    found = await client.get(
        "/api/v1/search",
        params={"query": "gateway", "scope": "all", "limit": 3},
        headers=_auth(),
    )
    assert found.json()["items"][0]["label"] == "Gateway"


async def _assert_the_bound_keeps_the_best(store, monkeypatch):
    monkeypatch.setattr("nebula.v3.search.MAX_SEARCH_CANDIDATES", 5)
    here = await store.create(Engagement(name="Here"))
    there = await store.create(Engagement(name="There"))
    for project, text, name in [
        (there, "", "gateway named"),
        (here, "gateway", "here old"),
        (here, "gateway", "here new"),
        *((there, "gateway", f"there {index}") for index in range(4)),
    ]:
        await store.create(
            Observation(
                engagement_id=project.id,
                observation_type="note",
                title=name,
                body=text or "other",
                source="operator",
            )
        )
    client = TestClient(create_app(store, auth_token="test-token"))
    found = await client.get(
        "/api/v1/search",
        params={
            "query": "gateway",
            "scope": "all",
            "active_project": here.id,
            "limit": 20,
        },
        headers=_auth(),
    )
    # A name first, then the active project, then the newest of the others.
    assert {item["label"] for item in found.json()["items"]} == {
        "gateway named",
        "here old",
        "here new",
        "there 3",
        "there 2",
    }


async def test_the_search_bound_keeps_the_best_matches(tmp_path, monkeypatch):
    await _assert_the_bound_keeps_the_best(
        NebulaStore(tmp_path / "search.db"), monkeypatch
    )


async def test_postgresql_search_bound_keeps_the_best_matches(
    postgresql_store, monkeypatch
):
    await _assert_the_bound_keeps_the_best(postgresql_store, monkeypatch)
