"""Butler side chats: full Butler branches of a Butler thread."""

import pytest

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.async_test_support import AsyncTestClient as TestClient

from nebula.v3.api import create_app
from nebula.v3.chat_naming import own_messages
from nebula.v3.domain import (
    ChatBackend,
    ChatMessage,
    ChatRole,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    HarnessProfile,
    HarnessSession,
    HarnessSessionStatus,
    ProviderProfile,
)
from nebula.v3.storage import NebulaStore

AUTH = {"Authorization": "Bearer test-token"}


async def _thread(store, *, busy: bool):
    project = await store.create(Engagement(name="Butler side chats"))
    profile = await store.create(
        ProviderProfile(
            name="Local provider",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
            privacy={"local_only": True},
        )
    )
    thread = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Why did the goal stall?",
            backend=ChatBackend.PROVIDER,
            provider_profile_id=profile.id,
            model="model-a",
            metadata={
                "control_assistant": True,
                "butler_thread": True,
                "initial_title_state": "generated",
                "tools_enabled": True,
                "pending_runtime_switch": {"status": "waiting_for_idle"},
            },
        )
    )
    roles = [ChatRole.USER, ChatRole.ASSISTANT, ChatRole.USER]
    messages = [
        await store.create(
            ChatMessage(
                engagement_id=project.id,
                session_id=thread.id,
                sequence=sequence,
                role=role,
                content=f"{role.value} {sequence}",
            )
        )
        for sequence, role in enumerate(roles, start=1)
    ]
    if busy:
        await store.create(
            ChatTurn(
                engagement_id=project.id,
                session_id=thread.id,
                provider_profile_id=profile.id,
                model="model-a",
                status=ChatTurnStatus.ROUTING,
            )
        )
    return thread, messages


@pytest.mark.anyio
async def test_butler_side_chat_branches_a_busy_thread_after_butlers_reply(tmp_path):
    store = NebulaStore(tmp_path / "butler-side.db")
    thread, messages = await _thread(store, busy=True)
    client = TestClient(create_app(store, auth_token="test-token"))
    endpoint = f"/api/v1/chat/sessions/{thread.id}/fork"

    side = await client.post(
        endpoint, headers=AUTH, json={"through_latest": True, "butler_side_chat": True}
    )
    assert side.status_code == 201, side.text
    metadata = side.json()["metadata"]
    assert metadata["control_assistant"] is True
    assert metadata["butler_thread"] is True
    assert metadata["butler_side_of"] == thread.id
    assert metadata["side_chat"] is False
    assert metadata["tools_enabled"] is True
    # The thread's own pending runtime switch stays with the thread.
    assert "pending_runtime_switch" not in metadata
    assert metadata["initial_title_state"] == "pending"
    assert side.json()["title"] == "Side chat"
    # The thread is still answering its third message: the branch starts
    # after Butler's latest reply, not inside that turn.
    assert metadata["forked_from_message_id"] == messages[1].id
    assert metadata["inherited_message_count"] == 2

    # A side chat of the side chat belongs to the same thread.
    nested = await client.post(
        f"/api/v1/chat/sessions/{side.json()['id']}/fork",
        headers=AUTH,
        json={"through_message_id": messages[1].id, "butler_side_chat": True},
    )
    # The copy's message ids differ from the thread's; branch on its own copy.
    assert nested.status_code == 409
    copied = await client.get(
        f"/api/v1/chat/sessions/{side.json()['id']}/messages", headers=AUTH
    )
    nested = await client.post(
        f"/api/v1/chat/sessions/{side.json()['id']}/fork",
        headers=AUTH,
        json={"through_message_id": copied.json()[0]["id"], "butler_side_chat": True},
    )
    assert nested.status_code == 201, nested.text
    assert nested.json()["metadata"]["butler_side_of"] == thread.id

    listed = await client.get("/api/v1/butler/threads", headers=AUTH)
    assert listed.status_code == 200, listed.text
    items = {item["session_id"]: item for item in listed.json()["items"]}
    assert items[thread.id]["side_of"] is None
    assert items[side.json()["id"]]["side_of"] == thread.id
    assert items[side.json()["id"]]["forked_from_message_id"] == messages[1].id
    assert items[side.json()["id"]]["inherited_message_count"] == 2


@pytest.mark.anyio
async def test_butler_side_chat_is_only_for_butler_threads(tmp_path):
    store = NebulaStore(tmp_path / "butler-side-refused.db")
    thread, messages = await _thread(store, busy=False)
    client = TestClient(create_app(store, auth_token="test-token"))
    await store.update(
        ChatSession, thread.id, {"metadata": {"control_assistant": True}}
    )
    refused = await client.post(
        f"/api/v1/chat/sessions/{thread.id}/fork",
        headers=AUTH,
        json={"through_message_id": messages[1].id, "butler_side_chat": True},
    )
    assert refused.status_code == 422
    both = await client.post(
        f"/api/v1/chat/sessions/{thread.id}/fork",
        headers=AUTH,
        json={"through_latest": True, "butler_side_chat": True, "side_chat": True},
    )
    assert both.status_code == 422


def test_branch_is_named_from_its_own_messages():
    session = ChatSession(
        engagement_id="p",
        title="t",
        model="m",
        provider_profile_id="x",
        metadata={"inherited_message_count": 2},
    )
    assert own_messages(session, ["a", "b", "c"]) == ["c"]
    assert own_messages(
        ChatSession(engagement_id="p", title="t", model="m", provider_profile_id="x"),
        ["a"],
    ) == ["a"]


@pytest.mark.anyio
async def test_harness_butler_side_chat_gets_its_own_butler_session(tmp_path):
    store = NebulaStore(tmp_path / "butler-side-harness.db")
    project = await store.create(Engagement(name="Harness Butler"))
    await store.create(
        HarnessProfile(
            id="harness-1",
            name="Harness",
            kind="codex_app_server",
            executable="/bin/true",
            default_model="model-a",
        )
    )
    vendor = await store.create(
        HarnessSession(
            engagement_id=project.id,
            harness_profile_id="harness-1",
            model="model-a",
            status=HarnessSessionStatus.RUNNING,
            mcp_server_ids=[],
            metadata={"control_assistant": True, "tools_enabled": True},
        )
    )
    thread = await store.create(
        ChatSession(
            engagement_id=project.id,
            title="Harness thread",
            backend=ChatBackend.HARNESS,
            harness_profile_id="harness-1",
            harness_session_id=vendor.id,
            model="model-a",
            metadata={"control_assistant": True, "butler_thread": True},
        )
    )
    for sequence, role in enumerate((ChatRole.USER, ChatRole.ASSISTANT), start=1):
        await store.create(
            ChatMessage(
                engagement_id=project.id,
                session_id=thread.id,
                sequence=sequence,
                role=role,
                content=f"{role.value} {sequence}",
            )
        )
    await store.create(
        ChatTurn(
            engagement_id=project.id,
            session_id=thread.id,
            backend=ChatBackend.HARNESS,
            model="model-a",
            status=ChatTurnStatus.ROUTING,
        )
    )
    client = TestClient(create_app(store, auth_token="test-token"))
    side = await client.post(
        f"/api/v1/chat/sessions/{thread.id}/fork",
        headers=AUTH,
        json={"through_latest": True, "butler_side_chat": True},
    )
    assert side.status_code == 201, side.text
    child = await store.get(HarnessSession, side.json()["harness_session_id"])
    assert child.id != vendor.id
    assert child.metadata.get("control_assistant") is True
    assert child.metadata.get("tools_enabled") is True
    assert side.json()["metadata"]["harness_context_handoff_pending"] is True
    assert (await store.get(HarnessSession, vendor.id)).status == (
        HarnessSessionStatus.RUNNING
    )


@pytest.mark.anyio
async def test_a_side_chat_before_butlers_first_reply_says_to_wait(tmp_path):
    store = NebulaStore(tmp_path / "butler-side.db")
    thread, messages = await _thread(store, busy=True)
    for message in messages[1:]:
        await store.delete(ChatMessage, message.id)
    client = TestClient(create_app(store, auth_token="test-token"))

    refused = await client.post(
        f"/api/v1/chat/sessions/{thread.id}/fork",
        headers=AUTH,
        json={"through_latest": True, "butler_side_chat": True},
    )

    assert refused.status_code == 409
    assert "after its first reply" in refused.json()["detail"]
