"""Nebula's token totals read usage fields incrementally and never block a page."""

from __future__ import annotations

import asyncio

import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

from nebula.v3 import runtime_usage_totals
from nebula.v3.domain import (
    ChatTokenUsage,
    ChatTurn,
    HarnessSession,
    HarnessTurn,
    HarnessTurnOrigin,
)
from nebula.v3.runtime_usage_totals import RecordedUsageTotals
from nebula.v3.storage import NebulaStore


def _turn(turn_id: str, profile: str, total: int, **values) -> ChatTurn:
    return ChatTurn(
        id=turn_id,
        engagement_id="project",
        session_id="chat",
        provider_profile_id=profile,
        model="model",
        # A large request snapshot is what made whole-record scans slow.
        request_snapshot={"messages": ["x" * 2000]},
        usage=ChatTokenUsage(
            input_tokens=total - 1, output_tokens=1, total_tokens=total
        ),
        **values,
    )


async def test_entity_fields_return_only_named_paths_in_update_order(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    for index in range(5):
        await store.create(_turn(f"turn-{index}", "router", 10 + index))
    rows = [
        row
        async for row in store.iter_entity_fields(
            ChatTurn,
            {
                "profile": "provider_profile_id",
                "total": "usage.total_tokens",
                "gone": "nope",
            },
            page_size=2,
        )
    ]
    assert [row[0] for row in rows] == [f"turn-{index}" for index in range(5)]
    assert rows[0][2] == {"profile": "router", "total": 10, "gone": None}
    newest = rows[-1][1]
    later = [
        row[0]
        async for row in store.iter_entity_fields(
            ChatTurn, {"total": "usage.total_tokens"}, updated_since=newest
        )
    ]
    assert later == ["turn-4"]
    with pytest.raises(ValueError):
        [row async for row in store.iter_entity_fields(ChatTurn, {}, page_size=0)]


async def test_totals_follow_new_and_updated_records_without_a_full_rescan(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "nebula.db")
    await store.create(_turn("first", "router", 100))
    await store.create(
        HarnessSession(
            id="session",
            engagement_id="project",
            harness_profile_id="claude",
            model="m",
        )
    )
    await store.create(
        HarnessTurn(
            id="harness-turn",
            engagement_id="project",
            harness_session_id="session",
            origin=HarnessTurnOrigin.ANALYSIS,
            prompt="Work",
            usage=ChatTokenUsage(input_tokens=6, output_tokens=1, total_tokens=7),
        )
    )
    totals = RecordedUsageTotals(store)
    first = await totals.read({"router"}, {"claude"})
    assert first is not None
    assert first[("provider", "router")]["total_tokens"] == 100
    assert first[("provider", "router")]["turns"] == 1
    assert first[("harness", "claude")]["total_tokens"] == 7

    since: dict[str, object] = {}
    original = store.iter_entity_fields

    def tracked(model, fields, *, updated_since=None, page_size=500):
        since[model.entity_kind] = updated_since
        return original(model, fields, updated_since=updated_since, page_size=page_size)

    monkeypatch.setattr(store, "iter_entity_fields", tracked)
    await store.create(_turn("second", "router", 50))
    await store.update(
        ChatTurn,
        "first",
        {"usage": ChatTokenUsage(input_tokens=119, output_tokens=1, total_tokens=120)},
    )
    second = await totals.read({"router"}, {"claude"})
    assert second is not None
    assert second[("provider", "router")]["total_tokens"] == 170
    assert second[("provider", "router")]["turns"] == 2
    # Kinds with records were read from their last cursor, not from the start.
    assert all(
        since[kind] is not None
        for kind in ("chat_turns", "harness_sessions", "harness_turns")
    )
    # A profile that was removed is not reported.
    assert ("provider", "router") not in (await totals.read(set(), {"claude"}) or {})


async def test_page_read_does_not_wait_for_a_slow_first_count(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "nebula.db")
    await store.create(_turn("first", "router", 100))
    release = asyncio.Event()
    original = store.iter_entity_fields

    async def slow(model, fields, *, updated_since=None, page_size=500):
        await release.wait()
        async for row in original(
            model, fields, updated_since=updated_since, page_size=page_size
        ):
            yield row

    monkeypatch.setattr(store, "iter_entity_fields", slow)
    totals = RecordedUsageTotals(store)
    assert await totals.read({"router"}, set(), wait_seconds=0.05) is None
    assert not totals.ready
    release.set()
    ready = await totals.read({"router"}, set())
    assert ready is not None
    assert ready[("provider", "router")]["total_tokens"] == 100
    await totals.close()


async def test_full_rebuild_drops_deleted_records(tmp_path, monkeypatch):
    store = NebulaStore(tmp_path / "nebula.db")
    await store.create(_turn("kept", "router", 10))
    await store.create(_turn("deleted", "router", 5))
    totals = RecordedUsageTotals(store)
    assert (await totals.read({"router"}, set()))[("provider", "router")][
        "total_tokens"
    ] == 15
    await store.delete(ChatTurn, "deleted")
    # Incremental passes cannot see a deletion; the periodic full pass does.
    monkeypatch.setattr(runtime_usage_totals, "FULL_REBUILD_SECONDS", -1)
    assert (await totals.read({"router"}, set()))[("provider", "router")][
        "total_tokens"
    ] == 10


pytestmark = pytest.mark.anyio
