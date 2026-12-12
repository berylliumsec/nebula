"""A reply saved after another message keeps every transcript slot unique."""

import pytest

import nebula.v3.chat as chat_module
from nebula.v3.chat import ChatCompletionRequest, ChatService
from nebula.v3.domain import ChatMessage, ChatRole, ChatSession, Engagement
from nebula.v3.storage import NebulaStore
from tests.v3.test_chat import FakeProvider, _profile

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_a_message_saved_after_the_sequence_read_is_not_overwritten(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "chat-sequence.db")
    engagement = await store.create(Engagement(id="eng-seq", name="Sequence"))
    profile = await store.create(_profile(local=True))
    provider = FakeProvider(profile.id, local=True)
    monkeypatch.setattr(chat_module, "provider_from_profile", lambda _: provider)
    service = ChatService(store)

    def request(text, session_id=None):
        return ChatCompletionRequest(
            provider_id=profile.id,
            engagement_id=engagement.id,
            session_id=session_id,
            messages=[{"role": "user", "content": text}],
            include_knowledge=False,
        )

    first = await service.complete(await service.prepare(request("First.")))
    session_id = first.session_id
    original = service._next_sequence

    async def read_then_another_writer_saves(session):
        start = await original(session)
        # After this read, another writer saves a message and moves the
        # session's cursor, as a concurrent note or subagent report would.
        # It is another task's ordinary write, not part of this read.
        with store.database.writing():
            await another_writer_saves(start)
        return start

    async def another_writer_saves(start):
        latest = await store.get(ChatSession, session_id)
        await store.create(
            ChatMessage(
                engagement_id=engagement.id,
                session_id=session_id,
                sequence=start,
                role=ChatRole.ASSISTANT,
                content="Saved by another writer.",
                metadata={"kind": "note"},
            )
        )
        await store.update(
            ChatSession,
            session_id,
            {"metadata": {**latest.metadata, "last_sequence": start}},
            expected_revision=latest.revision,
        )

    monkeypatch.setattr(service, "_next_sequence", read_then_another_writer_saves)
    await service.complete(
        await service.prepare(request("Second.", session_id=session_id))
    )
    messages = await service.session_messages(session_id)
    sequences = [message.sequence for message in messages]
    assert len(sequences) == len(set(sequences))
    assert "Saved by another writer." in [message.content for message in messages]
    session = await store.get(ChatSession, session_id)
    assert session.metadata["last_sequence"] == max(sequences)
    await service.shutdown()
    await store.database.dispose()
