from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import pytest
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError
from tests.v3.test_chat import FakeProvider, _profile
from nebula.v3.chat import ChatService, ChatCompletionRequest, ChatRuntimeSwitchRequest
from nebula.v3.chat_queue import (
    MAX_UNDISPATCHED_RETRIES,
    ChatQueueService,
    QueueWrite,
    link_queue_turn,
)
from nebula.v3.domain import (
    Engagement,
    ChatSession,
    ChatQueue,
    ChatTurn,
    ChatMessage,
    ProviderProfile,
)
from nebula.v3.storage import NebulaStore, ConflictError
from tests.v3.test_runtime_coordination import location as location


async def setup_queue(tmp_path):
    store = NebulaStore(tmp_path / "queue.db")
    (await store.create(Engagement(id="p", name="Project")))
    profile = await store.create(_profile(local=True))
    (
        await store.create(
            ChatSession(
                id="s",
                engagement_id="p",
                provider_profile_id=profile.id,
                model="model-a",
                title="Queued work",
            )
        )
    )
    provider = FakeProvider(profile.id, local=True)
    chat = ChatService(store, provider_factory=lambda _: provider)
    service = ChatQueueService(store, chat, None)
    request = ChatCompletionRequest(
        provider_id=profile.id,
        engagement_id="p",
        session_id="s",
        model="model-a",
        messages=[{"role": "user", "content": "First queued task"}],
        include_knowledge=False,
        tools_enabled=False,
    )
    return store, service, request


async def enqueue(
    service: ChatQueueService, request, revision=0, key="first", **options
):
    return await service.write(
        "s",
        QueueWrite(
            action="enqueue",
            expected_revision=revision,
            idempotency_key=key,
            request=request,
            **options,
        ),
    )


async def test_revision_idempotency_order_and_import(tmp_path):
    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request, paused=True)
    assert (await enqueue(service, request)).revision == queue.revision
    with pytest.raises(ConflictError):
        (await enqueue(service, request.model_copy(update={"include_knowledge": True})))
    with pytest.raises(ConflictError):
        (await enqueue(service, request, key="stale"))
    queue = await enqueue(
        service, request, queue.revision, "second", imported_uncertain=True
    )
    assert queue.paused and queue.items[-1]["status"] == "needs_review"
    queue = await service.write(
        "s",
        QueueWrite(
            action="reorder",
            expected_revision=queue.revision,
            order=[item["id"] for item in reversed(queue.items)],
        ),
    )
    assert queue.items[0]["key"] == "second"
    (await store.delete_chat_session("s"))
    assert (await store.count(ChatQueue)) == 0


async def test_enqueue_refuses_project_relink_before_queue_admission(tmp_path):
    store, service, request = await setup_queue(tmp_path)
    project = await store.get(Engagement, "p")
    new = tmp_path / "relinked"
    new.mkdir()
    original_get = store.get

    async def read_then_relink(model, entity_id):
        value = await original_get(model, entity_id)
        if model is Engagement:
            store.get = original_get
            (
                await store.relink_project_workspace(
                    project.id, str(new), expected_revision=project.revision
                )
            )
        return value

    store.get = read_then_relink
    with pytest.raises(ConflictError, match="Project workspace changed"):
        (await enqueue(service, request))
    assert (await store.count(ChatQueue)) == 0
    assert (await store.get(Engagement, project.id)).workspace_path == str(new)


async def test_claim_is_transactional_and_stale_pause_rolls_back(tmp_path):
    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request)
    items = queue.items
    items[0]["status"] = "claiming"
    queue = await store.update(
        ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
    )
    claim = (queue.id, queue.revision, items[0]["id"])
    (
        await service.write(
            "s", QueueWrite(action="pause", expected_revision=queue.revision)
        )
    )
    with pytest.raises(ConflictError):
        async with store.transaction() as tx:
            (
                await tx.add(
                    ChatTurn(
                        id="uncommitted",
                        engagement_id="p",
                        session_id="s",
                        model="model-a",
                        provider_profile_id="provider-a",
                    )
                )
            )
            (await link_queue_turn(tx, claim, "uncommitted"))
    assert (await store.count(ChatTurn)) == 0


async def test_core_dispatches_sequentially_without_any_browser(tmp_path):
    store, service, request = await setup_queue(tmp_path)

    async def run():
        queue = await enqueue(service, request)
        (await enqueue(service, request, queue.revision, "second"))
        for _ in range(100):
            await service.step((await service.get("s")))
            if all(
                item["status"] == "complete" for item in (await service.get("s")).items
            ):
                break
            await asyncio.sleep(0.01)
        queue = await service.get("s")
        assert [item["status"] for item in queue.items] == ["complete", "complete"], (
            queue.items
        )
        assert len({item["turn_id"] for item in queue.items}) == 2
        assert (await store.count(ChatTurn)) == 2
        assert (await store.count(ChatMessage)) == 4
        await service.chat.shutdown()

    (await run())


async def test_follow_up_runs_on_the_model_and_effort_picked_after_it_was_queued(
    tmp_path,
):
    store, service, request = await setup_queue(tmp_path)
    profile = await store.get(ProviderProfile, request.provider_id)
    profile = await store.update(
        ProviderProfile,
        profile.id,
        {"model_allowlist": ["model-a", "model-b"]},
        expected_revision=profile.revision,
    )
    provider = service.chat.provider_factory(profile)
    provider.config.model_allowlist.append("model-b")

    async def run():
        (
            await enqueue(
                service, request.model_copy(update={"reasoning_effort": "high"})
            )
        )
        # The operator switches while the follow-up waits; it is the next turn.
        session = await store.get(ChatSession, "s")
        await service.chat.apply_runtime_switch(
            "s",
            ChatRuntimeSwitchRequest(
                provider_id=profile.id,
                model="model-b",
                expected_session_revision=session.revision,
            ),
        )
        session = await store.get(ChatSession, "s")
        (
            await store.update(
                ChatSession,
                session.id,
                {"metadata": {**session.metadata, "reasoning_effort": "low"}},
                expected_revision=session.revision,
            )
        )
        for _ in range(100):
            await service.step((await service.get("s")))
            if (await service.get("s")).items[0]["status"] == "complete":
                break
            await asyncio.sleep(0.01)
        item = (await service.get("s")).items[0]
        assert item["status"] == "complete", item
        assert (await store.get(ChatTurn, item["turn_id"])).model == "model-b"
        answered = [r for r in provider.requests if not r.metadata.get("operation")]
        assert [(r.model, r.reasoning_effort) for r in answered] == [("model-b", "low")]
        await service.chat.shutdown()

    (await run())


async def test_follow_up_is_reviewed_when_the_conversation_moves_provider(tmp_path):
    store, service, request = await setup_queue(tmp_path)
    other = await store.create(
        _profile(local=True).model_copy(update={"id": "provider-b", "name": "B"})
    )

    async def run():
        (await enqueue(service, request))
        session = await store.get(ChatSession, "s")
        (
            await store.update(
                ChatSession,
                session.id,
                {"provider_profile_id": other.id},
                expected_revision=session.revision,
            )
        )
        await service.step((await service.get("s")))
        queue = await service.get("s")
        assert queue.paused
        assert queue.items[0]["status"] == "needs_review"
        assert "another provider" in queue.items[0]["detail"]
        assert (await store.count(ChatTurn)) == 0

    (await run())


async def _claimed_by_an_earlier_core(store, service, request):
    queue = await enqueue(service, request)
    items = queue.items
    items[0]["status"] = "claiming"
    return await store.update(
        ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
    )


@pytest.mark.parametrize("held", [False, True])
async def test_restart_sends_an_unlinked_claim_exactly_once(tmp_path, held):
    """A claim holds no response: the response and its link end it together."""
    store, service, request = await setup_queue(tmp_path)
    queue = await _claimed_by_an_earlier_core(store, service, request)
    # A project hold at startup leaves the claim to the ordinary worker pass.
    await service.step(queue, recovering=not held)
    queue = await service.get("s")
    assert queue.items[0]["status"] == "queued" and not queue.paused
    assert (await store.count(ChatTurn)) == 0

    await service.step(queue)
    queue = await service.get("s")
    turn_id = queue.items[0]["turn_id"]
    assert queue.items[0]["status"] == "sending" and turn_id
    # The stalled dispatcher of the earlier Core cannot link a second response.
    with pytest.raises(ConflictError):
        async with store.transaction(immediate=True) as transaction:
            await link_queue_turn(
                transaction, (queue.id, queue.revision, queue.items[0]["id"]), "other"
            )

    # With its response saved, a further restart never queues it again.
    restarted = ChatQueueService(store, service.chat, None)
    await restarted.step(await restarted.get("s"), recovering=True)
    for _ in range(3):
        await restarted.step(await restarted.get("s"))
    assert (await store.count(ChatTurn)) == 1
    assert all(item["status"] != "queued" for item in (await restarted.get("s")).items)


async def test_capability_change_after_a_restart_is_reviewed_not_sent(tmp_path):
    store, service, request = await setup_queue(tmp_path)
    queue = await _claimed_by_an_earlier_core(store, service, request)
    await service.step(queue, recovering=True)
    profile = await store.get(ProviderProfile, request.provider_id)
    await store.update(
        ProviderProfile,
        profile.id,
        {"enabled": False},
        expected_revision=profile.revision,
    )
    await service.step(await service.get("s"))
    queue = await service.get("s")
    assert queue.items[-1]["status"] == "needs_review" and queue.paused
    assert (await store.count(ChatTurn)) == 0


async def test_two_devices_cannot_overwrite_same_revision(tmp_path):

    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request, paused=True)

    async def update(key):
        try:
            return await enqueue(service, request, queue.revision, key)
        except ConflictError:
            return None

    results = list(
        (await asyncio.gather(*(update(_item) for _item in ["device-a", "device-b"])))
    )
    assert sum(result is not None for result in results) == 1
    assert len((await service.get("s")).items) == 2


async def test_pending_approval_failure_and_revocation_pause_dispatch(tmp_path):
    from datetime import timedelta
    from nebula.v3.domain import PairedDeviceSession, utc_now

    store, service, request = await setup_queue(tmp_path)

    async def run():
        queue = await enqueue(service, request)
        turn = await store.create(
            ChatTurn(
                engagement_id="p",
                session_id="s",
                model="model-a",
                provider_profile_id="provider-a",
                status="waiting_approval",
            )
        )
        await service.step(queue)
        assert (await service.get("s")).items[0]["status"] == "queued"
        (
            await store.update(
                ChatTurn, turn.id, {"status": "failed"}, expected_revision=turn.revision
            )
        )
        await service.step((await service.get("s")))
        assert (await service.get("s")).paused
        queue = await service.get("s")
        queue = await service.write(
            "s", QueueWrite(action="clear", expected_revision=queue.revision)
        )
        device = await store.create(
            PairedDeviceSession(
                name="Revoked phone",
                token_sha256="0" * 64,
                csrf_sha256="1" * 64,
                idle_expires_at=utc_now() + timedelta(days=1),
                absolute_expires_at=utc_now() + timedelta(days=2),
                revoked_at=utc_now(),
            )
        )
        queue = await service.write(
            "s",
            QueueWrite(
                action="enqueue",
                expected_revision=queue.revision,
                idempotency_key="revoked",
                request=request,
            ),
            device.id,
        )
        queue = await service.write(
            "s", QueueWrite(action="resume", expected_revision=queue.revision)
        )
        await service.step(queue)
        assert (await service.get("s")).items[-1]["status"] == "needs_review"
        assert (await store.count(ChatTurn)) == 1

    (await run())


@pytest.mark.parametrize(
    "status,expected",
    [
        ("routing", "needs_review"),
        ("waiting_callback", "sending"),
        ("complete", "complete"),
        ("cancelled", "cancelled"),
        ("interrupted", "needs_review"),
    ],
)
async def test_restart_after_durable_turn_creation_reconciles_without_replay(
    tmp_path, status, expected
):
    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request)
    turn = await store.create(
        ChatTurn(
            engagement_id="p",
            session_id="s",
            provider_profile_id="provider-a",
            model="model-a",
            status=status,
        )
    )
    items = queue.items
    items[0].update(status="sending", turn_id=turn.id)
    queue = await store.update(
        ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
    )
    (await service.step(queue, recovering=True))
    assert (await service.get("s")).items[0]["status"] == expected
    if status == "cancelled":
        assert (await service.get("s")).paused
        (await service.step((await service.get("s"))))
        assert (await service.get("s")).items[0]["status"] == "cancelled"
    if status == "waiting_callback":
        # The background command's results webhook finishes this same turn later.
        assert not (await service.get("s")).paused
        (
            await store.update(
                ChatTurn,
                turn.id,
                {"status": "complete"},
                expected_revision=turn.revision,
            )
        )
        (await service.step((await service.get("s"))))
        assert (await service.get("s")).items[0]["status"] == "complete"
    assert (await store.count(ChatTurn)) == 1


async def test_core_update_reclaimed_provider_turn_keeps_linked_follow_up_running(
    tmp_path,
):
    from nebula.v3.providers import ModelRequest, ModelStreamEvent, StreamEventType

    class WaitingProvider(FakeProvider):
        async def stream(self, request):
            del request
            yield ModelStreamEvent(type=StreamEventType.STARTED)
            await asyncio.Event().wait()

    async def scenario():
        store, service, request = await setup_queue(tmp_path)
        profile = await store.get(ProviderProfile, request.provider_id)
        service.chat.provider_factory = lambda _: WaitingProvider(
            profile.id, local=True
        )
        queue = await enqueue(service, request)
        reason = "Core stopped before this response completed. Review and resume it."
        turn = await store.create(
            ChatTurn(
                engagement_id="p",
                session_id="s",
                provider_profile_id=profile.id,
                model="model-a",
                status="interrupted",
                error=reason,
                request_snapshot={
                    "model_request": ModelRequest(
                        model="model-a",
                        messages=[{"role": "user", "content": "Continue."}],
                    ).model_dump(mode="json"),
                    "context_usage": {},
                    "recovery": {
                        "required": True,
                        "cause": "core_shutdown",
                        "unknown_tool_call_ids": [],
                        "unknown_hook_execution_ids": [],
                    },
                },
            )
        )
        items = queue.items
        items[0].update(status="sending", turn_id=turn.id)
        (
            await store.update(
                ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
            )
        )

        await service.chat.startup()
        assert await service.chat.resume_turns_stopped_by_core() == [turn.id]
        await service.startup()
        linked = await service.get("s")
        assert linked.items[0]["status"] == "sending"
        assert not linked.paused
        assert service.chat.has_active_provider_turn(turn.id)

        # The reclaimed turn runs in the background and may still be recording
        # its admission and claim, so end it at whatever revision it reached.
        for _ in range(100):
            current = await store.get(ChatTurn, turn.id)
            try:
                await store.update(
                    ChatTurn,
                    turn.id,
                    {"status": "complete"},
                    expected_revision=current.revision,
                )
                break
            except ConflictError:
                await asyncio.sleep(0.01)
        else:
            raise AssertionError("the reclaimed turn never settled")
        # Core's own queue loop (started above) may settle the item before
        # this step does; a step from a stale read then loses the race.
        for _ in range(100):
            settled = await service.get("s")
            if settled.items[0]["status"] != "sending":
                break
            try:
                await service.step(settled)
            except ConflictError:
                await asyncio.sleep(0.01)
        settled = await service.get("s")
        assert settled.items[0]["status"] == "complete"
        assert not settled.paused
        assert (await store.count(ChatTurn)) == 1
        await service.shutdown()
        await service.chat.shutdown()

    (await scenario())


async def test_harness_queue_uses_durable_turn_and_selected_context(tmp_path):
    import hashlib
    from tests.v3.test_harnesses import _runtime
    from nebula.v3.domain import HarnessTurn

    async def run():
        store, project, profile, _, _, runtime = await _runtime(tmp_path)
        chat, _, first = await runtime.prepare_chat(
            engagement_id=project.id,
            profile_id=profile.id,
            model=None,
            prompt="Hello",
            chat_session_id=None,
            harness_session_id=None,
            mcp_server_ids=[],
        )
        await (await runtime.start_chat_turn(first.id))
        service = ChatQueueService(store, None, runtime)
        selected = "Exact selected queue context"
        request = ChatCompletionRequest(
            backend="harness",
            harness_profile_id=profile.id,
            engagement_id=project.id,
            session_id=chat.id,
            model=chat.model,
            messages=[{"role": "user", "content": "Use this context"}],
            context_attachments=[
                {
                    "source_kind": "assistant_message",
                    "source_id": "source",
                    "source_label": "Selection",
                    "text": selected,
                    "sha256": hashlib.sha256(selected.encode()).hexdigest(),
                }
            ],
            include_knowledge=False,
        )
        queue = await service.write(
            chat.id,
            QueueWrite(
                action="enqueue",
                expected_revision=0,
                idempotency_key="harness",
                request=request,
            ),
        )
        await service.step(queue)
        for _ in range(100):
            await service.step((await service.get(chat.id)))
            if (await service.get(chat.id)).items[0]["status"] == "complete":
                break
            await asyncio.sleep(0.01)
        item = (await service.get(chat.id)).items[0]
        assert item["status"] == "complete", item
        assert (
            selected in (await store.get(HarnessTurn, item["harness_turn_id"])).prompt
        )
        assert (await store.get(ChatTurn, item["turn_id"])).harness_turn_id == item[
            "harness_turn_id"
        ]
        await runtime.shutdown()

    (await run())


async def test_queued_butler_follow_up_dispatches_after_worker_reconnect(tmp_path):
    from tests.v3.test_harnesses import _runtime
    from nebula.v3.domain import HarnessSession, HarnessTurn

    async def run():
        store, project, profile, _, _, runtime = await _runtime(tmp_path)
        chat, _, first = await runtime.prepare_chat(
            engagement_id=project.id,
            profile_id=profile.id,
            model=None,
            prompt="First Butler question",
            chat_session_id=None,
            harness_session_id=None,
            mcp_server_ids=[],
            control_assistant=True,
        )
        await (await runtime.start_chat_turn(first.id))
        service = ChatQueueService(store, None, runtime)
        queued = await service.write(
            chat.id,
            QueueWrite(
                action="enqueue",
                expected_revision=0,
                idempotency_key="butler-follow-up",
                request=ChatCompletionRequest(
                    backend="harness",
                    control_assistant=True,
                    harness_profile_id=profile.id,
                    engagement_id=project.id,
                    session_id=chat.id,
                    model=chat.model,
                    messages=[{"role": "user", "content": "Second Butler question"}],
                    include_knowledge=False,
                ),
            ),
        )
        assert queued.items[0]["status"] == "queued"
        # A new drainer must be able to use the saved request without browser state.
        reconnected = ChatQueueService(store, None, runtime)
        for _ in range(100):
            await reconnected.step((await reconnected.get(chat.id)))
            if (await reconnected.get(chat.id)).items[0]["status"] == "complete":
                break
            await asyncio.sleep(0.01)
        item = (await reconnected.get(chat.id)).items[0]
        assert item["status"] == "complete", item
        assert not (await reconnected.get(chat.id)).paused
        turn = await store.get(HarnessTurn, item["harness_turn_id"])
        assert (
            "You are Butler, the second-in-command"
            in turn.metadata["standing_instructions"]["text"]
        )
        assert (await store.get(HarnessSession, turn.harness_session_id)).metadata[
            "control_assistant"
        ] is True
        assert (await store.get(ChatTurn, item["turn_id"])).status.value == "complete"
        assert len((await store.find_entities(ChatTurn, {"session_id": chat.id}))) == 2
        await runtime.shutdown()

    (await run())


async def test_butler_queue_rejects_ordinary_follow_up_at_enqueue(tmp_path):
    from tests.v3.test_harnesses import _runtime

    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    chat, _, _ = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="First Butler question",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        control_assistant=True,
    )
    service = ChatQueueService(store, None, runtime)
    with pytest.raises(HTTPException, match="Butler conversation"):
        (
            await service.write(
                chat.id,
                QueueWrite(
                    action="enqueue",
                    expected_revision=0,
                    idempotency_key="wrong-assistant",
                    request=ChatCompletionRequest(
                        backend="harness",
                        harness_profile_id=profile.id,
                        engagement_id=project.id,
                        session_id=chat.id,
                        model=chat.model,
                        messages=[{"role": "user", "content": "Wrong assistant mode"}],
                    ),
                ),
            )
        )
    assert (await service.get(chat.id)).items == []


async def test_harness_follow_up_can_carry_a_newly_picked_model(tmp_path):
    from tests.v3.test_harnesses import _runtime

    async def run():
        store, project, profile, _, _, runtime = await _runtime(tmp_path)
        chat, _, first = await runtime.prepare_chat(
            engagement_id=project.id,
            profile_id=profile.id,
            model=None,
            prompt="Hello",
            chat_session_id=None,
            harness_session_id=None,
            mcp_server_ids=[],
        )
        await (await runtime.start_chat_turn(first.id))
        service = ChatQueueService(store, None, runtime)
        # Picked while the first turn ran; the harness moves to a new session.
        queue = await service.write(
            chat.id,
            QueueWrite(
                action="enqueue",
                expected_revision=0,
                idempotency_key="harness-model",
                request=ChatCompletionRequest(
                    backend="harness",
                    harness_profile_id=profile.id,
                    engagement_id=project.id,
                    session_id=chat.id,
                    model="test-model-2",
                    messages=[{"role": "user", "content": "Continue"}],
                    include_knowledge=False,
                ),
            ),
        )
        for _ in range(100):
            await service.step((await service.get(chat.id)))
            if (await service.get(chat.id)).items[0]["status"] == "complete":
                break
            await asyncio.sleep(0.01)
        assert queue.items[0]["status"] == "queued"
        item = (await service.get(chat.id)).items[0]
        assert item["status"] == "complete", item
        assert (await store.get(ChatSession, chat.id)).model == "test-model-2"
        await runtime.shutdown()

    (await run())


async def test_saved_cancelled_review_is_reconciled_without_replay(tmp_path):
    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request)
    turn = await store.create(
        ChatTurn(
            engagement_id="p",
            session_id="s",
            provider_profile_id="provider-a",
            model="model-a",
            status="cancelled",
        )
    )
    items = queue.items
    items[0].update(status="needs_review", turn_id=turn.id)
    queue = await store.update(
        ChatQueue,
        queue.id,
        {"items": items, "paused": True},
        expected_revision=queue.revision,
    )
    (await service.step(queue, recovering=True))
    assert (await service.get("s")).items[0]["status"] == "cancelled"
    assert (await service.get("s")).paused
    assert (await store.count(ChatTurn)) == 1


async def test_saved_uncertain_review_is_reconciled_when_its_turn_completes(tmp_path):
    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request)
    turn = await store.create(
        ChatTurn(
            engagement_id="p",
            session_id="s",
            provider_profile_id="provider-a",
            model="model-a",
            status="waiting_callback",
        )
    )
    items = queue.items
    items[0].update(
        status="needs_review",
        turn_id=turn.id,
        detail="Core restarted with a response in progress. Delivery is uncertain; inspect the conversation",
    )
    queue = await store.update(
        ChatQueue,
        queue.id,
        {"items": items, "paused": True},
        expected_revision=queue.revision,
    )
    (await service.step(queue))
    assert (await service.get("s")).items[0]["status"] == "needs_review"
    (
        await store.update(
            ChatTurn, turn.id, {"status": "complete"}, expected_revision=turn.revision
        )
    )
    (await service.step((await service.get("s"))))
    item = (await service.get("s")).items[0]
    assert item["status"] == "complete", item
    assert "uncertain" not in (item.get("detail") or "")
    assert (await store.count(ChatTurn)) == 1


async def test_follow_up_losing_a_race_to_a_direct_send_waits_instead_of_parking(
    tmp_path,
):
    store, service, request = await setup_queue(tmp_path)

    async def run():
        queue = await enqueue(service, request)
        real_prepare = service.chat.prepare_async
        direct = {}

        async def prepare_after_direct_send(request):
            # The operator's direct Send persists its turn while the drainer prepares.
            if not direct:
                direct["turn"] = await store.create(
                    ChatTurn(
                        engagement_id="p",
                        session_id="s",
                        provider_profile_id="provider-a",
                        model="model-a",
                        status="routing",
                    )
                )
            return await real_prepare(request)

        service.chat.prepare_async = prepare_after_direct_send
        await service.step(queue)
        queue = await service.get("s")
        assert queue.items[0]["status"] == "queued", queue.items
        assert not queue.paused
        assert (await store.count(ChatTurn)) == 1
        await service.step(queue)
        assert (await service.get("s")).items[0]["status"] == "queued"
        turn = direct["turn"]
        (
            await store.update(
                ChatTurn,
                turn.id,
                {"status": "complete"},
                expected_revision=turn.revision,
            )
        )
        for _ in range(100):
            await service.step((await service.get("s")))
            if (await service.get("s")).items[0]["status"] == "complete":
                break
            await asyncio.sleep(0.01)
        item = (await service.get("s")).items[0]
        assert item["status"] == "complete", item
        assert item["turn_id"] != turn.id
        assert (await store.count(ChatTurn)) == 2
        await service.chat.shutdown()

    (await run())


async def test_orphaned_claim_is_reviewed_on_the_next_poll_without_a_restart(tmp_path):
    store, service, request = await setup_queue(tmp_path)

    async def run():
        queue = await enqueue(service, request)

        async def explode(request):
            raise RuntimeError("provider unavailable")

        service.chat.prepare_async = explode
        real_review = service.review
        lost = []

        async def review_losing_once(queue, item_id, detail, **options):
            if not lost:
                lost.append(item_id)
                raise ConflictError("Queue changed on another device")
            return await real_review(queue, item_id, detail, **options)

        service.review = review_losing_once
        with pytest.raises(ConflictError):
            await service.step(queue)
        assert (await service.get("s")).items[0]["status"] == "claiming"
        for _ in range(3):
            await service.step((await service.get("s")))
        queue = await service.get("s")
        assert queue.items[0]["status"] == "needs_review", queue.items
        assert queue.paused
        assert (await store.count(ChatTurn)) == 0

    (await run())


async def test_stuck_claim_can_be_removed_or_cleared_but_not_while_dispatching(
    tmp_path,
):
    store, service, request = await setup_queue(tmp_path)

    async def run():
        queue = await enqueue(service, request)
        items = queue.items
        items[0]["status"] = "claiming"
        queue = await store.update(
            ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
        )
        queue = await service.write(
            "s",
            QueueWrite(
                action="remove",
                item_id=items[0]["id"],
                expected_revision=queue.revision,
            ),
        )
        assert queue.items[0]["status"] == "cancelled"
        queue = await enqueue(service, request, queue.revision, "second")
        items = queue.items
        items[-1]["status"] = "claiming"
        queue = await store.update(
            ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
        )
        queue = await service.write(
            "s", QueueWrite(action="clear", expected_revision=queue.revision)
        )
        assert [item["status"] for item in queue.items] == ["cancelled", "cancelled"]

        queue = await enqueue(service, request, queue.revision, "third")
        gate = asyncio.Event()
        real_prepare = service.chat.prepare_async

        async def prepare_when_released(request):
            await gate.wait()
            return await real_prepare(request)

        service.chat.prepare_async = prepare_when_released
        dispatch = asyncio.create_task(service.step(queue))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if (await service.get("s")).items[-1]["status"] == "claiming":
                break
        queue = await service.get("s")
        assert queue.items[-1]["status"] == "claiming"
        with pytest.raises(ConflictError):
            (
                await service.write(
                    "s",
                    QueueWrite(
                        action="remove",
                        item_id=queue.items[-1]["id"],
                        expected_revision=queue.revision,
                    ),
                )
            )
        gate.set()
        await dispatch
        for _ in range(100):
            await service.step((await service.get("s")))
            if (await service.get("s")).items[-1]["status"] == "complete":
                break
            await asyncio.sleep(0.01)
        assert (await service.get("s")).items[-1]["status"] == "complete"
        await service.chat.shutdown()

    (await run())


pytestmark = pytest.mark.anyio


async def _settle(service, done):
    for _ in range(100):
        await service.step((await service.get("s")))
        if done(await service.get("s")):
            return await service.get("s")
        await asyncio.sleep(0.01)
    return await service.get("s")


async def test_interrupting_follow_up_runs_next_after_the_stopped_response(tmp_path):
    store, service, request = await setup_queue(tmp_path)

    async def run():
        queue = await enqueue(service, request, key="later")
        running = await store.create(
            ChatTurn(
                engagement_id="p",
                session_id="s",
                model="model-a",
                provider_profile_id="provider-a",
                status="routing",
            )
        )
        queue = await enqueue(service, request, queue.revision, "now", interrupt=True)
        assert [item["key"] for item in queue.items] == ["now", "later"]
        assert not queue.paused and queue.resume_after_turn_id == running.id
        # Nothing is sent while the stopped response is still ending.
        await service.step(queue)
        assert (await store.count(ChatTurn)) == 1
        (
            await store.update(
                ChatTurn,
                running.id,
                {"status": "cancelled"},
                expected_revision=running.revision,
            )
        )
        queue = await _settle(
            service, lambda q: q.items and q.items[0]["status"] == "complete"
        )
        assert queue.items[0]["key"] == "now" and queue.items[0]["status"] == "complete"
        assert not queue.paused
        await service.chat.shutdown()

    (await run())


async def test_stopping_a_queued_response_to_send_now_keeps_the_queue_moving(
    tmp_path,
):
    store, service, request = await setup_queue(tmp_path)

    async def run():
        queue = await enqueue(service, request, key="sending")
        running = await store.create(
            ChatTurn(
                engagement_id="p",
                session_id="s",
                model="model-a",
                provider_profile_id="provider-a",
                status="routing",
            )
        )
        items = [dict(item) for item in queue.items]
        items[0].update(status="sending", turn_id=running.id)
        queue = await store.update(
            ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
        )
        queue = await enqueue(service, request, queue.revision, "now", interrupt=True)
        (
            await store.update(
                ChatTurn,
                running.id,
                {"status": "cancelled"},
                expected_revision=running.revision,
            )
        )
        await service.step((await service.get("s")))
        queue = await service.get("s")
        assert not queue.paused
        assert {item["key"]: item["status"] for item in queue.items}["sending"] == (
            "cancelled"
        )
        queue = await _settle(
            service,
            lambda q: any(
                item["key"] == "now" and item["status"] == "complete"
                for item in q.items
            ),
        )
        assert any(
            item["key"] == "now" and item["status"] == "complete"
            for item in queue.items
        ), queue.items
        await service.chat.shutdown()

    (await run())


async def test_ordinary_stop_still_holds_the_queue_for_review(tmp_path):
    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request, key="sending")
    running = await store.create(
        ChatTurn(
            engagement_id="p",
            session_id="s",
            model="model-a",
            provider_profile_id="provider-a",
            status="routing",
        )
    )
    queue = await enqueue(service, request, queue.revision, "next")
    items = [dict(item) for item in queue.items]
    items[0].update(status="sending", turn_id=running.id)
    queue = await store.update(
        ChatQueue, queue.id, {"items": items}, expected_revision=queue.revision
    )
    (
        await store.update(
            ChatTurn,
            running.id,
            {"status": "cancelled"},
            expected_revision=running.revision,
        )
    )
    await service.step(queue)
    assert (await service.get("s")).paused


async def test_send_now_moves_a_waiting_follow_up_first_and_resumes(tmp_path):
    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request, key="first", paused=True)
    queue = await enqueue(service, request, queue.revision, "second")
    running = await store.create(
        ChatTurn(
            engagement_id="p",
            session_id="s",
            model="model-a",
            provider_profile_id="provider-a",
            status="routing",
        )
    )
    second = queue.items[1]["id"]
    queue = await service.write(
        "s",
        QueueWrite(
            action="interrupt", expected_revision=queue.revision, item_id=second
        ),
    )
    assert [item["key"] for item in queue.items] == ["second", "first"]
    assert not queue.paused and queue.resume_after_turn_id == running.id
    assert (await service.get("s")).send_now_item_id == second
    with pytest.raises(ConflictError):
        (
            await service.write(
                "s",
                QueueWrite(
                    action="interrupt",
                    expected_revision=queue.revision,
                    item_id="missing",
                ),
            )
        )


async def test_postgres_follow_up_scan_reads_only_actionable_queue_revisions(location):
    from sqlalchemy import event, insert, text

    from nebula.v3.database import Database, EntityRow
    from nebula.v3.database_pool import PoolSettings
    from nebula.v3.execution_scope import READ_ONLY_OPTION
    from nebula.v3.runtime_coordination import RuntimeCoordination

    options = PoolSettings(5, 12, 2, 5)
    host = Database(location, pool_settings=options)
    if host.engine.dialect.name != "postgresql":
        await host.dispose()
        pytest.skip("PostgreSQL actionable-queue index")
    worker = Database(
        location, bootstrap=False, pool_settings=options, execution_runtime_id="worker"
    )
    store = NebulaStore(worker)
    host_store = NebulaStore(host)
    try:
        await host_store.create(Engagement(id="p", name="Follow-up project"))
        coordinator = RuntimeCoordination(host)
        await coordinator.register_runtime("worker", "fixture")
        await coordinator.claim_project("p", "worker")

        def queue(key, statuses, *, paused=False):
            return ChatQueue(
                id=key,
                session_id=key,
                engagement_id="p",
                items=statuses,
                paused=paused,
            )

        queued = {"status": "queued"}
        review = {"status": "needs_review"}
        queues = [
            queue(f"settled-{i}", [{"status": "complete"}]) for i in range(1300)
        ] + [
            queue("paused", [queued], paused=True),
            queue("review-first", [review, queued]),
            queue("ready", [queued, review]),
            queue("escaped-text", [{**queued, "request": {"content": "\x00"}}]),
            queue("linked-review", [{**review, "turn_id": "turn"}], paused=True),
            queue("claiming", [{"status": "claiming"}], paused=True),
            queue("sending", [{"status": "sending"}], paused=True),
        ]
        # Old writers know only the normal entity envelope.
        async with host.session() as session:
            await session.execute(
                insert(EntityRow.__table__),
                [
                    dict(
                        id=item.id,
                        engagement_id=item.engagement_id,
                        kind=item.entity_kind,
                        payload=item.model_dump(mode="json"),
                        revision=item.revision,
                        created_at=item.created_at,
                        updated_at=item.updated_at,
                    )
                    for item in queues
                ],
            )
            await session.execute(text("ANALYZE entities"))

        await worker.initialize()
        scanned = []

        def observe(connection, _cursor, statement, parameters, _context, _many):
            if "nebula_chat_queue_has_work" in statement:
                assert connection.get_execution_options()[READ_ONLY_OPTION] is True
                scanned.append((statement, parameters))

        event.listen(worker.engine.sync_engine, "before_cursor_execute", observe)
        service = ChatQueueService(store, None, None)
        found = await service.queues(skip_dormant=True)
        assert {item.id for item in found} == {
            "claiming",
            "escaped-text",
            "linked-review",
            "ready",
            "sending",
        }

        # A parked entry is skipped until an older writer bumps its revision.
        service._parked["ready"] = (1, "ready")
        assert "ready" not in {
            item.id for item in await service.queues(skip_dormant=True)
        }
        await host_store.update(
            ChatQueue, "ready", {"items": [queued]}, expected_revision=1
        )
        assert "ready" in {item.id for item in await service.queues(skip_dormant=True)}

        async with host.connection() as connection:
            statement, parameters = scanned[0]
            plan = await connection.exec_driver_sql("EXPLAIN " + statement, parameters)
            assert "ix_entities_chat_queues_actionable" in "\n".join(plan.scalars())
    finally:
        await store.event_history.close()
        await host_store.event_history.close()
        await worker.dispose()
        await host.dispose()


async def _queued_harness_chat(tmp_path):
    """A harness chat whose first answer is still to run, and its queue."""

    from tests.v3.test_harnesses import _runtime

    store, project, profile, _, adapter, runtime = await _runtime(tmp_path)
    chat, _, first = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="Hello",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    service = ChatQueueService(store, None, runtime)

    async def dispatch(**fields):
        """Queue one message, let the first answer end, then dispatch it."""

        queue = await service.write(
            chat.id,
            QueueWrite(
                action="enqueue",
                expected_revision=0,
                idempotency_key="follow-up",
                request=ChatCompletionRequest(
                    backend="harness",
                    harness_profile_id=profile.id,
                    engagement_id=project.id,
                    session_id=chat.id,
                    model=chat.model,
                    messages=[{"role": "user", "content": "Next"}],
                    include_knowledge=False,
                    **fields,
                ),
            ),
        )
        await (await runtime.start_chat_turn(first.id))
        await service.step(queue)
        return await service.get(chat.id)

    return store, project, profile, chat, adapter, runtime, dispatch


@pytest.mark.parametrize("case", ["butler", "operator", "subagents", "other_account"])
async def test_waiting_settings_apply_before_butlers_message(
    tmp_path, monkeypatch, case
):
    from nebula.v3 import runtime_switching
    from nebula.v3.chat_assistant_config import (
        ChatAssistantConfigPatch,
        update_chat_assistant_config,
    )

    store, project, profile, chat, _, runtime, _ = await _queued_harness_chat(tmp_path)
    profile = await store.get(type(profile), profile.id)
    models = ["test-model", "test-model-2"]
    await store.update(
        type(profile),
        profile.id,
        {"capabilities": profile.capabilities.model_copy(update={"models": models})},
        expected_revision=profile.revision,
    )
    target = await store.get(type(profile), profile.id)
    if case == "other_account":
        target = await store.create(
            target.model_copy(update={"id": "other-account", "name": "Other"})
        )
    chats = ChatService(store, provider_factory=lambda _: None)
    chats.runtime_switcher.harness_runtime = runtime
    # The background activation can lose this race; the queue must not need it.
    monkeypatch.setattr(chats.runtime_switcher, "schedule", lambda _: None)
    service = ChatQueueService(store, chats, runtime)
    chat = await store.get(ChatSession, chat.id)
    old_model = chat.model
    waiting = await update_chat_assistant_config(
        store,
        chat,
        ChatAssistantConfigPatch(
            backend="harness",
            profile_id=target.id,
            model="test-model-2",
            mcp_server_ids=["mcp-a"],
        ),
        expected_revision=chat.revision,
    )
    assert waiting.metadata["pending_runtime_switch"]["status"] == "waiting_for_idle"
    # Queued while the response runs, so it still carries the old settings.
    queue = await service.write(
        chat.id,
        QueueWrite(
            action="enqueue",
            expected_revision=0,
            idempotency_key="next",
            request=ChatCompletionRequest(
                backend="harness",
                harness_profile_id=profile.id,
                engagement_id=project.id,
                session_id=chat.id,
                model=old_model,
                messages=[{"role": "user", "content": "Next"}],
                include_knowledge=False,
            ),
        ),
        follows_chat_settings=case != "operator",
    )
    if case in {"subagents", "other_account"}:

        async def running(*_):
            return True

        monkeypatch.setattr(
            runtime_switching, "has_running_subagent_descendant", running
        )
    first = await service.latest_turn(chat.id)
    turn = await store.get(ChatTurn, first.id)
    await (await runtime.start_chat_turn(turn.harness_turn_id))
    for _ in range(5):
        await service.step(await service.get(queue.session_id))
        if (await service.get(chat.id)).items[0].get("turn_id"):
            break

    item = (await service.get(chat.id)).items[0]
    sent = await store.get(ChatTurn, item["turn_id"])
    saved = await store.get(ChatSession, chat.id)
    # Running subagents hold only a move to another account.
    applied = case in {"butler", "subagents"}
    assert sent.model == saved.model == ("test-model-2" if applied else old_model)
    assert sent.request_snapshot["mcp_server_ids"] == (["mcp-a"] if applied else [])
    # A switch that must still wait stays saved; the message is sent either way.
    assert ("pending_runtime_switch" in saved.metadata) is not applied
    await chats.runtime_switcher.shutdown()
    await chats.shutdown()
    await runtime.shutdown()


@pytest.mark.parametrize("own_choice", [False, True])
async def test_editing_butlers_message_keeps_it_on_the_chats_settings(
    tmp_path, own_choice
):
    store, service, request = await setup_queue(tmp_path)
    queue = await service.write(
        "s",
        QueueWrite(
            action="enqueue",
            expected_revision=0,
            idempotency_key="butler",
            request=request,
            paused=True,
        ),
        follows_chat_settings=True,
    )
    saved = dict(queue.items[0]["request"])
    saved["messages"] = [{**saved["messages"][0], "content": "Edited"}]
    if own_choice:
        saved["planning_enabled"] = not saved["planning_enabled"]
    edited = await service.write(
        "s",
        QueueWrite(
            action="edit",
            expected_revision=queue.revision,
            item_id=queue.items[0]["id"],
            request=ChatCompletionRequest.model_validate(saved),
        ),
    )
    assert edited.items[0]["request"]["messages"][0]["content"] == "Edited"
    assert edited.items[0]["follows_chat_settings"] is not own_choice


@pytest.mark.parametrize("listing_fails", [False, True])
async def test_queued_codex_skill_survives_the_answer_it_waited_for(
    tmp_path, listing_fails
):
    """A finished turn revises the profile, which retires the skill catalog."""

    from nebula.v3.domain import HarnessProfile, HarnessTurn
    from nebula.v3.harnesses import (
        CodexAppServerAdapter,
        HarnessSkillSummary,
        HarnessTransportError,
    )

    (
        store,
        project,
        profile,
        _,
        fixture,
        runtime,
        dispatch,
    ) = await _queued_harness_chat(tmp_path)
    # Only Codex's own listing knows this skill; no skill folder holds it.
    skill = {"name": "plugin-skill", "path": str(tmp_path / "plugin" / "SKILL.md")}
    profile = await store.update(
        HarnessProfile,
        profile.id,
        {
            "native_capabilities": profile.native_capabilities.model_copy(
                update={"skills": True}
            ),
            "capabilities": profile.capabilities.model_copy(
                update={"skill_invocation": True}
            ),
        },
        expected_revision=profile.revision,
    )
    listings = []

    class Adapter(CodexAppServerAdapter):
        async def list_available_skills(self, *_):
            listings.append(True)
            if listing_fails and len(listings) > 1:
                raise HarnessTransportError("Codex did not list its skills")
            return [HarnessSkillSummary(**skill, source="installed")]

        async def open(self, *args, **kwargs):
            return await fixture.open(*args, **kwargs)

    adapter = Adapter()
    runtime.adapter_factory = lambda _kind: adapter
    # The composer listed the skills when the operator picked one.
    await runtime.refresh_available_skills(
        engagement_id=project.id, profile_id=profile.id
    )

    queue = await dispatch(harness_skill=skill)

    item = queue.items[0]
    assert len(listings) == 2
    if listing_fails:
        assert item["status"] == "needs_review"
        assert "Codex did not list its skills. Inspect" in item["detail"]
    else:
        assert item["status"] == "sending", item
        turn = await store.get(HarnessTurn, item["harness_turn_id"])
        assert turn.metadata["harness_skill"] == skill
    await runtime.shutdown()


@pytest.mark.parametrize("browser", ["open", "closed", "two"])
async def test_queued_harness_message_attaches_its_browser(tmp_path, browser):
    import hashlib

    from nebula.v3.domain import BrowserIdentity, BrowserSession, HarnessTurn

    store, project, _, chat, _, runtime, dispatch = await _queued_harness_chat(tmp_path)
    identity = await store.create(
        BrowserIdentity(engagement_id=project.id, name="Browser")
    )
    sessions = [
        await store.create(
            BrowserSession(
                engagement_id=project.id,
                identity_id=identity.id,
                name="Browser",
                status="closed" if browser == "closed" else "active",
                metadata={"browser_companion_version": 1, "assistant_paused": False},
            )
        )
        for _ in range(2 if browser == "two" else 1)
    ]

    queue = await dispatch(
        context_attachments=[
            {
                "source_kind": "browser_companion",
                "source_id": item.id,
                "source_label": "Page",
                "text": "Page text",
                "sha256": hashlib.sha256(b"Page text").hexdigest(),
            }
            for item in sessions
        ]
    )

    item = queue.items[0]
    if browser == "open":
        turn = await store.get(HarnessTurn, item["harness_turn_id"])
        assert turn.metadata["browser_companion_session_id"] == sessions[0].id
        saved = await store.get(BrowserSession, sessions[0].id)
        assert saved.metadata["conversation_id"] == chat.id
    else:
        reason = "closed" if browser == "closed" else "Attach one browser session"
        assert item["status"] == "needs_review"
        assert reason in item["detail"]
        # Only the first answer exists: no turn waits without a driver.
        assert await store.count(ChatTurn) == 1
    await runtime.shutdown()


@pytest.mark.parametrize("carried", [True, False])
async def test_queued_harness_message_keeps_its_own_tool_choices(tmp_path, carried):
    from nebula.v3.domain import ChatSession

    store, _, _, chat, _, runtime, dispatch = await _queued_harness_chat(tmp_path)
    saved = await store.get(ChatSession, chat.id)
    choices = {
        "allowed_tool_names": ["run_command"],
        "allow_mcp_catalog": True,
        "ssh_environment_ids": [],
        "skill_selections": [],
    }
    await store.update(
        ChatSession,
        chat.id,
        {"metadata": {**saved.metadata, "core_tool_selection": choices}},
        expected_revision=saved.revision,
    )
    prepare, passed = runtime.prepare_chat, {}

    async def recorded(**fields):
        passed.update(fields)
        return await prepare(**fields)

    runtime.prepare_chat = recorded
    fields = (
        {"allowed_tool_names": [], "allow_mcp_catalog": False, "hook_ids": []}
        if carried
        else {}
    )

    queue = await dispatch(**fields)

    turn = await store.get(ChatTurn, queue.items[0]["turn_id"])
    assert turn.request_snapshot["allowed_tool_names"] == (
        [] if carried else ["run_command"]
    )
    assert turn.request_snapshot["allow_mcp_catalog"] is not carried
    # An explicit empty choice clears the chat's hooks; none leaves them.
    assert passed["hook_ids"] == ([] if carried else None)
    assert passed["skill_selections"] is None
    await runtime.shutdown()


async def _hold_running_response(tmp_path, *, own):
    """A follow-up behind a running response, in a project just put on hold."""
    from nebula.v3.project_holds import HoldPlace, ProjectHoldService

    store, service, request = await setup_queue(tmp_path)
    await store.create(
        ChatTurn(
            id="running",
            engagement_id="p",
            session_id="s",
            model="model-a",
            provider_profile_id=request.provider_id,
            status="routing",
        )
    )
    queue = await enqueue(service, request)
    if own:  # the running response was itself a follow-up
        sent = {**queue.items[0], "id": "sent", "key": "sent"}
        sent.update(status="sending", turn_id="running")
        await store.update(
            ChatQueue,
            queue.id,
            {"items": [sent, *queue.items]},
            expected_revision=queue.revision,
        )
    holds = ProjectHoldService(
        store,
        stop_provider_turn=service.chat.stop_provider_turn,
        stop_harness_turn=None,
        wake_queues=service.wake_after_hold,
    )
    hold = await holds.place("p", HoldPlace(reason="Core deployment", grace_seconds=0))
    return store, service, holds, hold


async def _release_and_drain(service, holds, hold):
    from nebula.v3.project_holds import HoldRelease

    await holds.release("p", hold.id, HoldRelease(reason="deployed"))
    for _ in range(100):
        await service.reconcile()
        queue = await service.get("s")
        if queue.paused or queue.items[-1]["status"] == "complete":
            break
        await asyncio.sleep(0.02)
    return queue


@pytest.mark.parametrize("own", [False, True])
async def test_hold_release_sends_follow_ups_behind_a_response_it_stopped(
    tmp_path, own
):
    store, service, holds, hold = await _hold_running_response(tmp_path, own=own)
    await holds.tick("p")
    assert (await store.get(ChatTurn, "running")).status == "cancelled"
    queue = await _release_and_drain(service, holds, hold)
    assert not queue.paused
    assert queue.items[-1]["status"] == "complete", queue.items


@pytest.mark.parametrize("operator", ["paused", "stopped", "stopped after a failure"])
async def test_hold_release_keeps_the_operators_own_pause_or_stop(tmp_path, operator):
    store, service, holds, hold = await _hold_running_response(tmp_path, own=False)
    if operator == "paused":
        await service.write(
            "s",
            QueueWrite(
                action="pause", expected_revision=(await service.get("s")).revision
            ),
        )
    elif operator == "stopped after a failure":

        async def failed_stop(turn_id):
            raise RuntimeError("stop did not reach the turn")

        holds.stop_provider_turn = failed_stop
        await holds.tick("p")
    if operator != "paused":
        await service.chat.stop_provider_turn("running")
    await holds.tick("p")
    queue = await _release_and_drain(service, holds, hold)
    assert queue.paused
    assert queue.items[-1]["status"] in {"queued", "needs_review"}
    turns = await store.list_session_entities(ChatTurn, "s")
    assert [turn.id for turn in turns] == ["running"]


async def test_hold_release_sends_a_harness_follow_up(tmp_path):
    from nebula.v3.project_holds import HoldPlace, HoldRelease, ProjectHoldService
    from tests.v3.test_harnesses import _runtime

    store, project, profile, _, _, runtime = await _runtime(tmp_path)
    chat, _, first = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="Hello",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    service = ChatQueueService(store, None, runtime)
    await service.write(
        chat.id,
        QueueWrite(
            action="enqueue",
            expected_revision=0,
            idempotency_key="harness",
            request=ChatCompletionRequest(
                backend="harness",
                harness_profile_id=profile.id,
                engagement_id=project.id,
                session_id=chat.id,
                model=chat.model,
                messages=[{"role": "user", "content": "Next"}],
                include_knowledge=False,
            ),
        ),
    )

    async def stop_harness_turn(harness_turn_id, reason):
        await runtime.cancel_turn(harness_turn_id, reason=reason)

    holds = ProjectHoldService(
        store,
        stop_provider_turn=None,
        stop_harness_turn=stop_harness_turn,
        wake_queues=service.wake_after_hold,
    )
    hold = await holds.place(
        project.id, HoldPlace(reason="Core deployment", grace_seconds=0)
    )
    await holds.tick(project.id)
    assert (await store.get(ChatTurn, first.chat_turn_id)).status == "cancelled"
    await holds.release(project.id, hold.id, HoldRelease(reason="deployed"))
    for _ in range(100):
        await service.reconcile()
        queue = await service.get(chat.id)
        if queue.paused or queue.items[0]["status"] == "complete":
            break
        await asyncio.sleep(0.02)
    assert not queue.paused
    assert queue.items[0]["status"] == "complete", queue.items
    await runtime.shutdown()


async def test_failed_monitor_check_does_not_hold_the_operators_next_message(tmp_path):
    from nebula.v3.chat_queue import MONITOR_WAKE_KEY_PREFIX

    store, service, request = await setup_queue(tmp_path)
    queue = await enqueue(service, request)
    await store.create(
        ChatTurn(
            id="check",
            engagement_id="p",
            session_id="s",
            model="model-a",
            provider_profile_id=request.provider_id,
            status="failed",
            error="503",
        )
    )
    check = {**queue.items[0], "id": "check", "key": MONITOR_WAKE_KEY_PREFIX + "x"}
    check.update(status="sending", turn_id="check")
    await store.update(
        ChatQueue,
        queue.id,
        {"items": [check, *queue.items]},
        expected_revision=queue.revision,
    )
    for _ in range(100):
        await service.reconcile()
        queue = await service.get("s")
        if queue.paused or queue.items[-1]["status"] == "complete":
            break
        await asyncio.sleep(0.02)
    assert not queue.paused
    assert queue.items[0]["dispatch_failed"]
    assert queue.items[-1]["status"] == "complete", queue.items


def _lost_database():
    return OperationalError("SELECT 1", {}, ConnectionError("server closed"))


async def _until_settled(service):
    for _ in range(200):
        try:
            await service.reconcile()
        except OperationalError:
            continue
        queue = await service.get("s")
        if queue.paused or queue.items[-1]["status"] == "complete":
            return queue
        await asyncio.sleep(0.02)
    return queue


@pytest.mark.parametrize("requeue_fails", [False, True])
async def test_a_follow_up_survives_a_database_outage_before_its_turn(
    tmp_path, monkeypatch, requeue_fails
):
    store, service, request = await setup_queue(tmp_path)
    await enqueue(service, request)
    requeue = service._requeue_claim
    failures = [_lost_database()]
    away = [_lost_database()] if requeue_fails else []

    async def prepare(*args, **kwargs):
        if failures:
            raise failures.pop()
        return await original(*args, **kwargs)

    async def claim(*args):
        if away:
            raise away.pop()
        return await requeue(*args)

    original = service.chat.prepare_async
    monkeypatch.setattr(service.chat, "prepare_async", prepare)
    monkeypatch.setattr(service, "_requeue_claim", claim)

    queue = await _until_settled(service)

    assert not failures and not away
    assert not queue.paused and queue.items[-1]["status"] == "complete", queue.items
    turns = await store.list_entities(ChatTurn, engagement_id="p")
    assert len(turns) == 1


async def test_a_follow_up_that_never_reaches_the_database_goes_to_review(
    tmp_path, monkeypatch
):
    store, service, request = await setup_queue(tmp_path)
    await enqueue(service, request)
    attempts = []

    async def prepare(*args, **kwargs):
        attempts.append(1)
        raise _lost_database()

    monkeypatch.setattr(service.chat, "prepare_async", prepare)

    queue = await _until_settled(service)

    assert queue.paused and queue.items[0]["status"] == "needs_review"
    assert len(attempts) == MAX_UNDISPATCHED_RETRIES + 1


async def _dispatch_attempts(service, monkeypatch, fail):
    attempts = []

    async def prepare(*args, **kwargs):
        attempts.append(1)
        fail()

    monkeypatch.setattr(service.chat, "prepare_async", prepare)
    queue = await _until_settled(service)
    assert queue.paused and queue.items[0]["status"] == "needs_review"
    return len(attempts)


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError, TimeoutError])
async def test_a_failure_outside_the_database_is_reviewed_at_once(
    tmp_path, monkeypatch, error
):
    store, service, request = await setup_queue(tmp_path)
    await enqueue(service, request)

    def fail():
        raise error("harness executable is missing")

    assert await _dispatch_attempts(service, monkeypatch, fail) == 1


async def test_a_socket_error_inside_the_database_driver_is_still_an_outage(
    tmp_path, monkeypatch
):
    store, service, request = await setup_queue(tmp_path)
    await enqueue(service, request)
    driver = {"__name__": "psycopg.connection_async"}
    exec("def connect():\n    raise ConnectionRefusedError('refused')", driver)

    assert (
        await _dispatch_attempts(service, monkeypatch, driver["connect"])
        == MAX_UNDISPATCHED_RETRIES + 1
    )
