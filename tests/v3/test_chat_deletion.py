"""A long conversation is deleted at once and cleared in short transactions."""

import asyncio
import threading

import pytest
from sqlalchemy import func, insert, select

from nebula.v3 import chat_deletion
from nebula.v3.chat_deletion import CHAT_RECORD_BATCH, clear_deleted_chats
from nebula.v3.database import EntityRow
from nebula.v3.domain import (
    ChatDeletion,
    ChatMessage,
    ChatSession,
    utc_now,
)
from nebula.v3.execution_scope import execution_context
from nebula.v3.storage import NotFoundError
from tests.v3.test_execution_scope import (
    anyio_backend as anyio_backend,
    execution as execution,
)
from tests.v3.test_runtime_coordination import location as location

pytestmark = pytest.mark.anyio

LONG = CHAT_RECORD_BATCH * 2 + 1


async def _chat(store, chat_id, records):
    await store.create(
        ChatSession(
            id=chat_id,
            engagement_id="mine",
            title=chat_id,
            model="inert",
            provider_profile_id="provider",
        )
    )
    await store.create(
        ChatMessage(
            id=f"{chat_id}-message",
            engagement_id="mine",
            session_id=chat_id,
            sequence=1,
            role="user",
            content="Inert fixture",
        )
    )
    stamp = utc_now()
    rows = [
        (f"{chat_id}-call-{index}", "tool_calls", "complete")
        for index in range(records)
    ]
    rows += [
        (f"{chat_id}-open-call", "tool_calls", "running"),
        (f"{chat_id}-hook", "native_hook_executions", None),
    ]
    async with store.database.session() as session:
        await session.execute(
            insert(EntityRow),
            [
                {
                    "id": row_id,
                    "kind": kind,
                    "engagement_id": "mine",
                    "chat_session_id": chat_id,
                    "tool_call_status": status,
                    "revision": 1,
                    "payload": {},
                    "created_at": stamp,
                    "updated_at": stamp,
                }
                for row_id, kind, status in rows
            ],
        )


async def _owned(store, chat_id):
    async with store.database.session() as session:
        return await session.scalar(
            select(func.count())
            .select_from(EntityRow)
            .where(EntityRow.chat_session_id == chat_id)
        )


async def test_a_long_chat_goes_at_once_and_its_records_follow(execution, monkeypatch):
    control, runtime, _, lease = execution
    await _chat(control, "long", LONG)
    await _chat(control, "kept", 3)
    started, release = asyncio.Event(), asyncio.Event()
    clear = chat_deletion.clear_deleted_chats

    async def gated(*args, **kwargs):
        started.set()
        await asyncio.wait_for(release.wait(), 20)
        return await clear(*args, **kwargs)

    monkeypatch.setattr(chat_deletion, "clear_deleted_chats", gated)
    with execution_context(lease):
        await runtime.delete_chat_session("long")
        await asyncio.wait_for(started.wait(), 20)
        for model, record in ((ChatSession, "long"), (ChatMessage, "long-message")):
            with pytest.raises(NotFoundError):
                await control.get(model, record)
        # The finished calls and the hook run wait; the open call does not.
        assert await _owned(control, "long") == LONG + 1
        (pending,) = await control.list_entities(ChatDeletion, limit=10)
        assert pending.session_ids == ["long"]

        release.set()
        assert await runtime.event_history.wait_idle(30)
    assert await _owned(control, "long") == 0
    assert await control.count(ChatDeletion) == 0
    assert runtime.event_history.chats_unfinished is False
    assert await _owned(control, "kept") == 6


async def test_an_interrupted_clearing_resumes(execution, monkeypatch):
    control, runtime, _, lease = execution
    await _chat(control, "long", LONG)
    monkeypatch.setattr(runtime.event_history, "clear_chats", lambda: None)
    stop = threading.Event()
    with execution_context(lease):
        await runtime.delete_chat_session("long")
        removed = await clear_deleted_chats(runtime.database, pause=stop.set, stop=stop)
        assert removed == CHAT_RECORD_BATCH
        assert await control.count(ChatDeletion) == 1
        assert await clear_deleted_chats(runtime.database) == LONG + 1 - removed
    assert await _owned(control, "long") == 0
    assert await control.count(ChatDeletion) == 0


async def test_a_restored_chat_keeps_its_records(execution):
    control, runtime, _, lease = execution
    await _chat(control, "back", 3)
    await control.create(ChatDeletion(engagement_id="mine", session_ids=["back"]))
    with execution_context(lease):
        assert await clear_deleted_chats(runtime.database) == 0
    assert await _owned(control, "back") == 6
    assert await control.count(ChatDeletion) == 0


async def test_a_short_chat_goes_in_one_transaction(execution):
    control, runtime, _, lease = execution
    await _chat(control, "short", 3)
    with execution_context(lease):
        await runtime.delete_chat_session("short")
    assert await _owned(control, "short") == 0
    assert await control.count(ChatDeletion) == 0
