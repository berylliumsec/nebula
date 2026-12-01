"""A harness chat turn keeps its MCP snapshots out of the row it rewrites."""

import pytest

from nebula.v3.chat_snapshot_parts import SNAPSHOT_PARTS_KEY, resolve_request_snapshot
from nebula.v3.domain import (
    ChatTurn,
    McpCapabilitySnapshot,
    McpServerProfile,
    McpToolSnapshot,
    utc_now,
)
from tests.v3.async_test_support import anyio_backend as anyio_backend
from tests.v3.test_harnesses import _runtime

pytestmark = pytest.mark.anyio


async def test_harness_turn_stores_its_mcp_snapshots_as_parts(tmp_path):
    store, engagement, profile, mcp, _, runtime = await _runtime(tmp_path)
    try:
        await _assert_snapshot_parts(store, engagement, profile, mcp, runtime)
    finally:
        await runtime.shutdown()
        await store.event_history.close()
        await store.database.dispose()


async def _assert_snapshot_parts(store, engagement, profile, mcp, runtime):
    tools = [
        McpToolSnapshot(
            name=f"tool_{index}",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
            credentialed=False,
            annotations_complete=True,
        )
        for index in range(40)
    ]
    mcp = await store.update(
        McpServerProfile,
        mcp.id,
        {"capabilities": McpCapabilitySnapshot(checked_at=utc_now(), tools=tools)},
        expected_revision=mcp.revision,
    )
    chat, chat_turn, _ = await runtime.prepare_chat(
        engagement_id=engagement.id,
        profile_id=profile.id,
        model=None,
        prompt="Read the workspace.",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[mcp.id],
    )
    stored = (await store.get(ChatTurn, chat_turn.id)).request_snapshot
    # The row Core rewrites on every step no longer carries the snapshot...
    assert "mcp_snapshot" not in stored
    assert "mcp_snapshot" in stored[SNAPSHOT_PARTS_KEY]
    # ...and every reader that resolves parts sees it unchanged.
    resolved = await resolve_request_snapshot(store, stored, session_id=chat.id)
    assert [item["id"] for item in resolved["mcp_snapshot"]] == [mcp.id]
    assert len(resolved["mcp_snapshot"][0]["capabilities"]["tools"]) == 40
