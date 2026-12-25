from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest

from nebula.v3.chat import (
    ChatCompletionRequest,
    ChatError,
    ChatHistoryConflict,
    ChatService,
    ChatToolResultConsentRequired,
    _stored_model_text,
)
from nebula.v3.chat_agent_messages import (
    AgentMessageService,
    agent_message_components,
    resolve_agent_messaging_choice,
)
from nebula.v3.chat_queue import (
    MESSAGE_WAKE_KEY_PREFIX,
    ChatQueue,
    _received_message_wakes,
)
from nebula.v3.chat_goals import ChatGoalService, GoalConversationCreate
from nebula.v3.credentials import CredentialStore
from nebula.v3.domain import (
    ChatAgentMessage,
    ChatAgentMessageStatus,
    ChatGoal,
    ChatGoalStatus,
    ChatMessage,
    ChatRole,
    ChatSession,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    HarnessKind,
    HarnessProfile,
    HarnessSession,
    HarnessTurn,
    HarnessTurnStatus,
    ProviderProfile,
    ProviderCapabilityVerification,
    ProviderVerificationStatus,
    ScopePolicy,
    ToolCallOrigin,
)
from nebula.v3.harnesses import HarnessRuntimeService
from nebula.v3.harnesses import HarnessConfigurationError
from nebula.v3.goal_coordination import (
    CoordinationSelection,
    clear_coordination,
    set_coordination,
)
from nebula.v3.storage import ConflictError, NebulaStore
from nebula.v3.work import work_components, work_roster_components
from nebula.v3.tools import InvalidToolArguments, ToolInvocation, ToolNotPermitted
from tests.v3.test_chat import FakeProvider


async def _session(
    store: NebulaStore, engagement_id: str, title: str, **metadata
) -> ChatSession:
    profiles = await store.list_entities(ProviderProfile, limit=1)
    profile = (
        profiles[0]
        if profiles
        else (
            await store.create(
                ProviderProfile(
                    id="agent-message-provider",
                    name="Agent message provider",
                    provider_type="vllm",
                    is_local=True,
                    model_allowlist=["model-a"],
                    metadata={"default_model": "model-a"},
                )
            )
        )
    )
    return await store.create(
        ChatSession(
            engagement_id=engagement_id,
            title=title,
            provider_profile_id=profile.id,
            model="model-a",
            metadata={"allow_agent_messaging": True, **metadata},
        )
    )


def _invocation(
    session: ChatSession, tmp_path, *, key: str = "call-1"
) -> ToolInvocation:
    return ToolInvocation(
        engagement_id=session.engagement_id,
        run_id="turn-1",
        origin=ToolCallOrigin.CHAT,
        chat_session_id=session.id,
        chat_turn_id="turn-1",
        tool_name="send_agent_message",
        arguments={},
        workspace=tmp_path,
        idempotency_key=key,
    )


async def test_peer_discovery_is_opted_in_main_agent_and_project_scoped(tmp_path):
    store = NebulaStore(tmp_path / "peers.db")
    project = await store.create(Engagement(name="Project"))
    other_project = await store.create(Engagement(name="Other"))
    sender = await _session(store, project.id, "Coordinator")
    active = await _session(store, project.id, "Active peer")
    (await _session(store, project.id, "Disabled", allow_agent_messaging=False))
    (await _session(store, project.id, "Archived", archived_at="2026-09-22T10:00:00Z"))
    (await _session(store, project.id, "Temporary", temporary_assistant=True))
    (await _session(store, project.id, "Side chat", side_chat=True))
    settings = await _session(
        store, project.id, "Settings assistant", control_assistant=True
    )
    (
        await store.create(
            ChatSession(
                engagement_id=project.id,
                title="Subagent",
                provider_profile_id=sender.provider_profile_id,
                model="model-a",
                parent_session_id=sender.id,
                metadata={"allow_agent_messaging": True, "subagent_id": "child-1"},
            )
        )
    )
    (await _session(store, other_project.id, "Foreign"))
    (
        await store.create(
            ChatTurn(
                engagement_id=project.id,
                session_id=active.id,
                provider_profile_id=active.provider_profile_id,
                model="model-a",
                status=ChatTurnStatus.ROUTING,
            )
        )
    )

    output = await AgentMessageService(store).list_output(_invocation(sender, tmp_path))

    assert output["agents"] == [
        {
            "session_id": active.id,
            "title": "Active peer",
            "backend": "provider",
            "model": "model-a",
            "state": "routing",
        },
        {
            "session_id": settings.id,
            "title": "Settings assistant",
            "backend": "provider",
            "model": "model-a",
            "state": "idle",
        },
    ]


async def test_new_choice_uses_project_default_and_existing_choice_is_authoritative(
    tmp_path,
):
    store = NebulaStore(tmp_path / "defaults.db")
    project = await store.create(Engagement(name="Project"))
    assert (await resolve_agent_messaging_choice(store, project.id, None, None)) is True
    assert (
        await resolve_agent_messaging_choice(store, project.id, None, False)
    ) is False
    assert (
        await resolve_agent_messaging_choice(
            store, project.id, None, None, control_assistant=True
        )
    ) is True
    disabled = await _session(store, project.id, "Old off", allow_agent_messaging=False)
    enabled = await _session(store, project.id, "Old on")
    assert (
        await resolve_agent_messaging_choice(store, project.id, disabled, None)
    ) is False
    assert (
        await resolve_agent_messaging_choice(store, project.id, enabled, None)
    ) is True
    assert (
        await resolve_agent_messaging_choice(store, project.id, enabled, False)
    ) is False
    assert (
        await resolve_agent_messaging_choice(
            store,
            project.id,
            (await _session(store, project.id, "Side", side_chat=True)),
            True,
        )
    ) is False


async def test_new_goal_conversation_uses_default_and_explicit_off(tmp_path):
    store = NebulaStore(tmp_path / "goal-default.db")
    project = await store.create(Engagement(name="Project"))
    provider = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
        )
    )
    service = ChatGoalService(store)
    body = GoalConversationCreate(
        engagement_id=project.id,
        provider_id=provider.id,
        model="model-a",
        objective="Coordinate review",
        completion_criteria=["Reviewed"],
    )
    assert (await service.create_conversation(body)).session.metadata[
        "allow_agent_messaging"
    ] is True
    assert (
        await service.create_conversation(
            body.model_copy(update={"allow_agent_messaging": False})
        )
    ).session.metadata["allow_agent_messaging"] is False


async def test_provider_offers_peer_tools_on_first_verified_turn_and_keeps_text_chat_usable(
    tmp_path,
):
    async def scenario() -> None:
        store = NebulaStore(tmp_path / "provider-default.db")
        project = await store.create(Engagement(name="Project"))
        profile = await store.create(
            ProviderProfile(
                name="Local",
                provider_type="vllm",
                is_local=True,
                model_allowlist=["model-a", "model-plain"],
                capability_verifications={
                    "model-a": ProviderCapabilityVerification(
                        model="model-a", status=ProviderVerificationStatus.VERIFIED
                    )
                },
                privacy={"local_only": True},
            )
        )
        provider = FakeProvider(profile.id, local=True)
        provider.config.model_allowlist.append("model-plain")
        service = ChatService(store, provider_factory=lambda _: provider)

        def request(model: str, choice: bool | None = None) -> ChatCompletionRequest:
            return ChatCompletionRequest(
                engagement_id=project.id,
                provider_id=profile.id,
                model=model,
                messages=[{"role": "user", "content": "Coordinate"}],
                include_knowledge=False,
                allow_agent_messaging=choice,
            )

        enabled = await service.prepare_async(request("model-a"))
        assert enabled.tool_components is not None
        assert {"list_agents", "send_agent_message", "read_agent_messages"} <= {
            *enabled.tool_components.specs
        }
        await service.complete(enabled)
        assert any(
            "Peer agents:" in (sent.instructions or "") for sent in provider.requests
        )
        assert any(
            "list_agents" in {tool.name for tool in sent.tools}
            for sent in provider.requests
        )
        assert enabled.source_request.allow_agent_messaging is True
        disabled = await service.prepare_async(request("model-a", False))
        assert (
            disabled.tool_components is None
            or "list_agents" not in disabled.tool_components.specs
        )
        plain = await service.prepare_async(request("model-plain"))
        assert plain.tools_enabled is False
        assert plain.source_request.allow_agent_messaging is True
        await service.complete(plain)
        await service.shutdown()

    (await scenario())


async def test_forks_inherit_the_source_choice_and_side_chats_cannot_message(tmp_path):
    store = NebulaStore(tmp_path / "fork-choice.db")
    project = await store.create(Engagement(name="Project"))
    service = ChatService(store)
    for enabled in (False, True):
        source = await _session(
            store, project.id, f"Source {enabled}", allow_agent_messaging=enabled
        )
        message = await store.create(
            ChatMessage(
                engagement_id=project.id,
                session_id=source.id,
                sequence=1,
                role=ChatRole.USER,
                content="Review this",
            )
        )
        fork = await service.fork_session(source.id, through_message_id=message.id)
        assert fork.metadata["allow_agent_messaging"] is enabled
        side = await service.fork_session(
            source.id, through_latest=True, side_chat=True
        )
        assert (
            await resolve_agent_messaging_choice(store, project.id, side, True)
        ) is False


async def test_cloud_provider_messaging_needs_consent_and_explicit_off_recovers(
    tmp_path,
):
    async def scenario() -> None:
        store = NebulaStore(tmp_path / "provider-cloud-consent.db")
        project = await store.create(Engagement(name="Project", work_enabled=False))
        profile = await store.create(
            ProviderProfile(
                name="Cloud",
                provider_type="custom",
                endpoint="https://provider.invalid/v1",
                is_local=False,
                model_allowlist=["model-a"],
                capability_verifications={
                    "model-a": ProviderCapabilityVerification(
                        model="model-a", status=ProviderVerificationStatus.VERIFIED
                    )
                },
                privacy={"permits_sensitive_data": True},
            )
        )
        provider = FakeProvider(profile.id, local=False)
        service = ChatService(store, provider_factory=lambda _: provider)
        request = ChatCompletionRequest(
            engagement_id=project.id,
            provider_id=profile.id,
            model="model-a",
            messages=[{"role": "user", "content": "Coordinate"}],
            include_knowledge=False,
        )

        with pytest.raises(ChatToolResultConsentRequired) as refusal:
            await service.prepare_async(request)
        assert refusal.value.families == ("agent messaging",)
        assert (await store.list_entities(ChatSession)) == []
        assert (await store.list_entities(ChatTurn)) == []

        plain = await service.prepare_async(
            request.model_copy(update={"allow_agent_messaging": False})
        )
        assert plain.tools_enabled is False
        await service.complete(plain)
        consented = await service.prepare_async(
            request.model_copy(
                update={
                    "allow_agent_messaging": False,
                    "allow_cloud_tool_results": True,
                }
            )
        )
        assert consented.tool_components is not None
        assert "work_agents" in consented.tool_components.specs
        assert "list_agents" not in consented.tool_components.specs
        await service.complete(consented)
        await service.shutdown()

    (await scenario())


async def test_harness_capability_and_cloud_consent_gate_default_messaging(tmp_path):
    store = NebulaStore(tmp_path / "harness-capability.db")
    project = await store.create(Engagement(name="Project"))
    no_mcp = await store.create(
        HarnessProfile(
            name="Text harness",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="model-a",
            capabilities={"mcp": False},
            privacy={"local_only": True, "permits_sensitive_data": True},
        )
    )
    cloud = await store.create(
        HarnessProfile(
            name="Cloud harness",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/bin/true",
            default_model="model-a",
            privacy={"permits_sensitive_data": True},
        )
    )
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: None,
    )
    runtime.bind_agent_messages(AgentMessageService(store))

    async def prepare(profile_id: str, choice: bool | None = None):
        return await runtime.prepare_chat(
            engagement_id=project.id,
            profile_id=profile_id,
            model=None,
            prompt="Continue text chat",
            chat_session_id=None,
            harness_session_id=None,
            mcp_server_ids=[],
            allow_agent_messaging=choice,
        )

    chat, _turn, harness_turn = await prepare(no_mcp.id)
    assert chat.metadata["allow_agent_messaging"] is True
    assert harness_turn.metadata["allow_agent_messaging"] is False
    session = await store.get(HarnessSession, harness_turn.harness_session_id)
    assert "agent.send" not in {
        item["name"] for item in (await runtime._gateway_catalog(session))["tools"]
    }
    with pytest.raises(
        HarnessConfigurationError, match="explicit operator confirmation"
    ):
        (await prepare(cloud.id))
    off, _turn, _harness_turn = await prepare(cloud.id, False)
    assert off.metadata["allow_agent_messaging"] is False


async def test_send_is_durable_visible_idempotent_and_rejects_invalid_targets(tmp_path):
    store = NebulaStore(tmp_path / "send.db")
    project = await store.create(Engagement(name="Project"))
    other_project = await store.create(Engagement(name="Other"))
    sender = await _session(store, project.id, "Coordinator")
    recipient = await _session(store, project.id, "Reviewer")
    disabled = await _session(
        store, project.id, "Disabled", allow_agent_messaging=False
    )
    foreign = await _session(store, other_project.id, "Foreign")
    service = AgentMessageService(store)
    invocation = _invocation(sender, tmp_path)

    first = await service.send(invocation, recipient.id, "Check the retry path.")
    second = await service.send(invocation, recipient.id, "Check the retry path.")

    assert first["message_id"] == second["message_id"]
    messages = await store.list_entities(ChatAgentMessage, engagement_id=project.id)
    assert len(messages) == 1
    assert messages[0].status == ChatAgentMessageStatus.PENDING
    transcript = await store.list_session_entities(ChatMessage, recipient.id)
    assert len(transcript) == 1
    assert transcript[0].role == ChatRole.SYSTEM
    assert transcript[0].content == "Check the retry path."
    assert transcript[0].metadata == {
        "kind": "agent_message",
        "agent_message_id": messages[0].id,
        "sender_session_id": sender.id,
        "sender_title": "Coordinator",
    }
    assert _stored_model_text(transcript[0]).startswith(
        f"Peer agent message from Coordinator ({sender.id}):"
    )

    for target in (sender, disabled, foreign):
        with pytest.raises(InvalidToolArguments, match="unknown peer agent"):
            (
                await service.send(
                    _invocation(sender, tmp_path, key=f"invalid-{target.id}"),
                    target.id,
                    "This must not cross the boundary.",
                )
            )

    (await store.delete_chat_session(sender.id))
    assert (await service.inbox(recipient.id, mark=False))["messages"][0][
        "sender_title"
    ] == ("Deleted conversation")
    (await store.delete_chat_session(recipient.id))
    assert (await store.list_entities(ChatAgentMessage, engagement_id=project.id)) == []


async def test_delivery_marks_only_the_exact_provider_or_harness_snapshot(tmp_path):
    store = NebulaStore(tmp_path / "delivery.db")
    project = await store.create(Engagement(name="Project"))
    sender = await _session(store, project.id, "Coordinator")
    recipient = await _session(store, project.id, "Reviewer")
    service = AgentMessageService(store)
    first = await service.send(
        _invocation(sender, tmp_path, key="first"), recipient.id, "First"
    )
    second = await service.send(
        _invocation(sender, tmp_path, key="second"), recipient.id, "Second"
    )
    records = {item.id: item for item in (await store.list_entities(ChatAgentMessage))}

    carried = await service.unread_in_history(
        recipient.id, {records[first["message_id"]].transcript_message_id}
    )
    async with store.transaction(immediate=True) as transaction:
        await service.stage_delivered(transaction, carried)

    assert (
        await store.get(ChatAgentMessage, first["message_id"])
    ).status == ChatAgentMessageStatus.DELIVERED
    assert (
        await store.get(ChatAgentMessage, second["message_id"])
    ).status == ChatAgentMessageStatus.PENDING
    (await service.mark_message_ids_delivered([second["message_id"]]))
    assert (
        await store.get(ChatAgentMessage, second["message_id"])
    ).status == ChatAgentMessageStatus.DELIVERED


async def _wake_and_status(store, project_id, message_id):
    queue = ChatQueue(
        engagement_id=project_id,
        session_id="unused",
        items=[
            {
                "id": "wake",
                "key": MESSAGE_WAKE_KEY_PREFIX + message_id,
                "status": "queued",
            }
        ],
    )
    message = await store.get(ChatAgentMessage, message_id)
    return message.status, await _received_message_wakes(store, queue)


def _send(session, text="Continue", *, stream=True, blocks=None):
    message = {"role": "user", "content": text}
    if blocks:
        message["content_blocks"] = blocks
    return ChatCompletionRequest(
        engagement_id=session.engagement_id,
        session_id=session.id,
        provider_id=session.provider_profile_id,
        model="model-a",
        messages=[message],
        include_knowledge=False,
        stream=stream,
    )


@pytest.mark.parametrize("stream", [True, False])
async def test_only_a_saved_exchange_receives_the_peer_messages_it_carries(
    tmp_path, stream
):
    store = NebulaStore(tmp_path / "refused.db")
    project = await store.create(Engagement(name="Project"))
    sender = await _session(store, project.id, "Goal chat")
    recipient = await _session(store, project.id, "Butler")
    service = ChatService(
        store, provider_factory=lambda profile: FakeProvider(profile.id, local=True)
    )
    sent = await service.agent_messages.send(
        _invocation(sender, tmp_path), recipient.id, "Blocked: please decide"
    )
    image = {"type": "image", "artifact_id": "img", "media_type": "image/png"}

    with pytest.raises(ChatError):
        await service.prepare_async(
            _send(
                recipient,
                "look",
                stream=stream,
                blocks=[{"type": "text", "text": "look"}, image],
            )
        )

    # Nothing acted on the message, so its queued Butler wake must survive.
    assert await _wake_and_status(store, project.id, sent["message_id"]) == (
        ChatAgentMessageStatus.PENDING,
        set(),
    )

    prepared = await service.prepare_async(_send(recipient, stream=stream))
    assert "Blocked: please decide" in prepared.model_request.model_dump_json()
    if not stream:
        # No turn is saved for this request; its saved answer receives it.
        assert prepared.turn is None
        assert (await _wake_and_status(store, project.id, sent["message_id"]))[
            0
        ] == ChatAgentMessageStatus.PENDING
        await service.complete(prepared)
    assert await _wake_and_status(store, project.id, sent["message_id"]) == (
        ChatAgentMessageStatus.DELIVERED,
        {"wake"},
    )


async def test_a_losing_concurrent_send_does_not_receive_a_peer_message(tmp_path):
    store = NebulaStore(tmp_path / "concurrent.db")
    project = await store.create(Engagement(name="Project"))
    sender = await _session(store, project.id, "Goal chat")
    recipient = await _session(store, project.id, "Butler")
    service = ChatService(
        store, provider_factory=lambda profile: FakeProvider(profile.id, local=True)
    )
    save = service._persist_turn_inputs
    loaded, release = asyncio.Event(), asyncio.Event()
    saves = 0

    async def ordered_save(prepared):
        nonlocal saves
        saves += 1
        if saves == 1:
            loaded.set()
            await release.wait()
        else:
            release.set()
            await first
        await save(prepared)

    service._persist_turn_inputs = ordered_save
    first = asyncio.create_task(service.prepare_async(_send(recipient, "First")))
    await asyncio.wait_for(loaded.wait(), 10)
    sent = await service.agent_messages.send(
        _invocation(sender, tmp_path), recipient.id, "Blocked: please decide"
    )

    # The second send read the message, but the first turn, without it, wins.
    with pytest.raises(ChatHistoryConflict, match="active response"):
        await service.prepare_async(_send(recipient, "Second"))

    assert "Blocked" not in (await first).model_request.model_dump_json()
    assert await _wake_and_status(store, project.id, sent["message_id"]) == (
        ChatAgentMessageStatus.PENDING,
        set(),
    )


async def test_sender_must_still_be_an_opted_in_main_agent(tmp_path):
    store = NebulaStore(tmp_path / "sender.db")
    project = await store.create(Engagement(name="Project"))
    sender = await _session(
        store, project.id, "Coordinator", allow_agent_messaging=False
    )
    (await _session(store, project.id, "Reviewer"))

    # A setting refuses the call, not its arguments: the model reads
    # permission_denied and does not repeat it.
    with pytest.raises(ToolNotPermitted, match="turned off"):
        (await AgentMessageService(store).list_output(_invocation(sender, tmp_path)))


@pytest.mark.parametrize(
    "coordinated", [False, True], ids=["existing-messaging", "group-grant"]
)
async def test_harness_catalog_send_and_next_turn_delivery(tmp_path, coordinated):
    async def scenario() -> None:
        store = NebulaStore(tmp_path / "harness.db")
        project = await store.create(Engagement(name="Project"))
        profile = await store.create(
            HarnessProfile(
                name="Harness",
                kind=HarnessKind.CODEX_APP_SERVER,
                executable="/bin/true",
                default_model="model-a",
                privacy={"local_only": True, "permits_sensitive_data": True},
            )
        )
        runtime = HarnessRuntimeService(
            store,
            credential_store=CredentialStore(),
            workspace_resolver=lambda _: tmp_path,
            adapter_factory=lambda _: None,
        )
        service = AgentMessageService(store)
        runtime.bind_agent_messages(service)
        peer = await _session(store, project.id, "Peer reviewer")
        member = None
        if coordinated:
            member, setup_turn, setup_harness_turn = await runtime.prepare_chat(
                engagement_id=project.id,
                profile_id=profile.id,
                model=None,
                prompt="Set up the review",
                chat_session_id=None,
                harness_session_id=None,
                mcp_server_ids=[],
                allow_agent_messaging=False,
            )
            await store.update(
                ChatTurn, setup_turn.id, {"status": ChatTurnStatus.COMPLETE}
            )
            await store.update(
                HarnessTurn,
                setup_harness_turn.id,
                {"status": HarnessTurnStatus.COMPLETE},
            )
            for candidate in (member, peer):
                await store.create(
                    ChatGoal(
                        engagement_id=project.id,
                        session_id=candidate.id,
                        objective=f"Finish {candidate.title}",
                        completion_criteria=["Done"],
                        status=ChatGoalStatus.RUNNING,
                    )
                )
            await set_coordination(
                store,
                project.id,
                CoordinationSelection(
                    session_ids=[member.id, peer.id],
                ),
            )
        chat, chat_turn, harness_turn = await runtime.prepare_chat(
            engagement_id=project.id,
            profile_id=profile.id,
            model=None,
            prompt="Coordinate the review",
            chat_session_id=member.id if member is not None else None,
            harness_session_id=None,
            mcp_server_ids=[],
        )
        assert chat.metadata["allow_agent_messaging"] is not coordinated
        session = await store.get(HarnessSession, harness_turn.harness_session_id)
        names = {
            item["name"] for item in (await runtime._gateway_catalog(session))["tools"]
        }
        assert {"agent.list", "agent.send", "agent.read"} <= names

        sent = await runtime._gateway_agent_message(
            session,
            harness_turn,
            "agent.send",
            {"session_id": peer.id, "message": "Please verify the retry boundary."},
        )
        assert sent["isError"] is False
        assert (await store.list_session_entities(ChatMessage, peer.id))[0].metadata[
            "kind"
        ] == "agent_message"

        incoming = await service.send(
            _invocation(peer, tmp_path, key="peer-reply"),
            chat.id,
            "The retry boundary is idempotent.",
        )
        (
            await store.update(
                ChatTurn, chat_turn.id, {"status": ChatTurnStatus.COMPLETE}
            )
        )
        (
            await store.update(
                HarnessTurn, harness_turn.id, {"status": HarnessTurnStatus.COMPLETE}
            )
        )
        if coordinated:
            goals = await store.list_session_entities(ChatGoal, chat.id)
            await store.update(
                ChatGoal,
                goals[0].id,
                {
                    "execution_owner_id": None,
                    "execution_claim_id": None,
                    "execution_claimed_at": None,
                },
            )
        _updated, _owner, next_turn = await runtime.prepare_chat(
            engagement_id=project.id,
            profile_id=profile.id,
            model=None,
            prompt="Continue",
            chat_session_id=chat.id,
            harness_session_id=None,
            mcp_server_ids=[],
        )
        assert next_turn.metadata["agent_messages_delivered"] == [
            incoming["message_id"]
        ]
        # In the prompt, but received only once the vendor accepts it.
        assert (
            await store.get(ChatAgentMessage, incoming["message_id"])
        ).status == ChatAgentMessageStatus.PENDING
        (await runtime._mark_prompt_context_delivered(next_turn))
        assert (
            await store.get(ChatAgentMessage, incoming["message_id"])
        ).status == ChatAgentMessageStatus.DELIVERED

    (await scenario())


async def test_harness_read_waits_for_a_reply_instead_of_returning_empty(tmp_path):
    store = NebulaStore(tmp_path / "wait.db")
    project = await store.create(Engagement(name="Project"))
    profile = await store.create(
        HarnessProfile(
            name="Harness",
            kind=HarnessKind.CLAUDE_AGENT_SDK,
            executable="/bin/true",
            default_model="model-a",
            privacy={"local_only": True, "permits_sensitive_data": True},
        )
    )
    runtime = HarnessRuntimeService(
        store,
        credential_store=CredentialStore(),
        workspace_resolver=lambda _: tmp_path,
        adapter_factory=lambda _: None,
    )
    service = AgentMessageService(store)
    runtime.bind_agent_messages(service)
    peer = await _session(store, project.id, "Peer reviewer")
    chat, _chat_turn, turn = await runtime.prepare_chat(
        engagement_id=project.id,
        profile_id=profile.id,
        model=None,
        prompt="Ask for the review",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
        allow_agent_messaging=True,
    )
    session = await store.get(HarnessSession, turn.harness_session_id)
    steered: list[str] = []

    async def steer(text: str) -> None:
        steered.append(text)

    runtime._active[session.id] = SimpleNamespace(
        turn_id=turn.id, connection=SimpleNamespace(steer=steer)
    )

    async def read(**arguments):
        result = await runtime._gateway_agent_message(
            session, turn, "agent.read", arguments
        )
        return result["structuredContent"]

    async def waiting(**arguments):
        task = asyncio.create_task(read(**arguments))
        while not service._inbox_waits.get(chat.id):
            assert not task.done()
            await asyncio.sleep(0.01)
        return task

    # A plain read waits, and the reply reaches it once: not also as guidance.
    task = await waiting()
    sent = await service.send(_invocation(peer, tmp_path), chat.id, "Reviewed.")
    output = await asyncio.wait_for(task, 5)
    assert sent["delivery"] == "read" and steered == []
    assert [item["content"] for item in output["messages"]] == ["Reviewed."]
    assert await service.pending(chat.id) == []

    # Other input for the turn ends the wait, so the agent can read it.
    task = await waiting(wait_seconds=600)
    await runtime.steer_turn(turn.id, "Stop waiting.", actor_id="operator")
    output = await asyncio.wait_for(task, 5)
    assert output["messages"] == [] and "new input was added" in output["note"]

    # So does input that arrived just before the wait began, once.
    await runtime.steer_turn(turn.id, "Check the notes.", actor_id="operator")
    output = await asyncio.wait_for(read(wait_seconds=600), 5)
    assert "new input was added" in output["note"]

    # A message that arrives as the turn ends stays unread for the next turn.
    task = await waiting(wait_seconds=600)
    runtime._active.pop(session.id)
    await service.send(
        _invocation(peer, tmp_path, key="late"), chat.id, "One more thing."
    )
    await asyncio.wait_for(task, 5)
    assert len(await service.pending(chat.id)) == 1


async def test_input_for_an_ended_turn_does_not_end_a_later_turns_wait(tmp_path):
    store = NebulaStore(tmp_path / "later.db")
    project = await store.create(Engagement(name="Project"))
    chat = await _session(store, project.id, "Goal")
    service = AgentMessageService(store)

    async def read(turn_id: str):
        invocation = _invocation(chat, tmp_path).model_copy(
            update={"chat_turn_id": turn_id}
        )
        return await service.wait_output(invocation, 0.05, still_waiting=lambda: True)

    service.input_added(chat.id, "turn-1")
    assert "longer wait_seconds" in (await read("turn-2"))["note"]
    service.input_added(chat.id, "turn-2")
    assert "new input was added" in (await read("turn-2"))["note"]


async def test_harness_read_wait_is_bounded(tmp_path):
    store = NebulaStore(tmp_path / "bounded.db")
    project = await store.create(Engagement(name="Project"))
    chat = await _session(store, project.id, "Goal")
    service = AgentMessageService(store)
    output = await asyncio.wait_for(
        service.wait_output(
            _invocation(chat, tmp_path), 0.05, still_waiting=lambda: True
        ),
        2,
    )
    assert output["messages"] == [] and "longer wait_seconds" in output["note"]
    assert service._inbox_waits == {}


pytestmark = pytest.mark.anyio


async def _verified_local_chat(tmp_path, *, stored_scope, work_enabled=True):
    store = NebulaStore(tmp_path / "project-scope.db")
    project = await store.create(Engagement(name="Project", work_enabled=work_enabled))
    scope = None
    if stored_scope:
        scope = await store.create(
            ScopePolicy(id=f"scope:{project.id}", engagement_id=project.id)
        )
        project = await store.update(
            Engagement,
            project.id,
            {"scope_policy_id": scope.id},
            expected_revision=project.revision,
        )
    profile = await store.create(
        ProviderProfile(
            name="Local",
            provider_type="vllm",
            is_local=True,
            model_allowlist=["model-a"],
            capability_verifications={
                "model-a": ProviderCapabilityVerification(
                    model="model-a", status=ProviderVerificationStatus.VERIFIED
                )
            },
            privacy={"local_only": True},
        )
    )
    provider = FakeProvider(profile.id, local=True)
    return store, project, scope, profile, provider


@pytest.mark.parametrize(
    ("first_family", "options", "work_enabled", "expected_tool"),
    [
        ("agent messages", {}, True, "list_agents"),
        ("Work", {"allow_agent_messaging": False}, True, "work_list"),
        ("Work roster", {"allow_agent_messaging": False}, False, "work_agents"),
        (
            "subagents",
            {"allow_agent_messaging": False, "allow_subagents": True},
            False,
            None,
        ),
    ],
)
async def test_core_owned_tool_families_carry_the_projects_stored_scope(
    tmp_path, first_family, options, work_enabled, expected_tool
):
    """Regression: a verified local model with only Core-owned tool families.

    Whichever Core-owned family starts the component chain when no runtime
    supplies the scope must use the project's stored ScopePolicy: a
    placeholder id made every such turn fail with "project scope changed".
    """
    store, project, scope, profile, provider = await _verified_local_chat(
        tmp_path, stored_scope=True, work_enabled=work_enabled
    )
    service = ChatService(store, provider_factory=lambda _: provider)
    request = ChatCompletionRequest(
        engagement_id=project.id,
        provider_id=profile.id,
        model="model-a",
        messages=[{"role": "user", "content": "Coordinate"}],
        include_knowledge=False,
        **options,
    )
    prepared = await service.prepare_async(request)
    assert prepared.tool_components is not None, first_family
    assert prepared.tool_components.scope.id == scope.id
    if expected_tool is not None:
        assert expected_tool in prepared.tool_components.specs
    restarted = ChatService(store, provider_factory=lambda _: provider)
    resumed = await restarted.prepare_resume(prepared.turn.id)
    assert resumed.tool_components is not None
    assert resumed.tool_components.scope.id == scope.id
    await restarted.complete(resumed)
    await service.shutdown()
    await restarted.shutdown()


async def test_projects_without_a_stored_scope_keep_their_placeholder_scope(tmp_path):
    """Turns in scope-less projects keep the id they were persisted with, so
    turns queued before an upgrade still resume afterwards."""
    store, project, _scope, profile, provider = await _verified_local_chat(
        tmp_path, stored_scope=False
    )
    service = ChatService(store, provider_factory=lambda _: provider)
    prepared = await service.prepare_async(
        ChatCompletionRequest(
            engagement_id=project.id,
            provider_id=profile.id,
            model="model-a",
            messages=[{"role": "user", "content": "Coordinate"}],
            include_knowledge=False,
        )
    )
    placeholder = str(uuid5(NAMESPACE_URL, f"nebula:skill-scope:{project.id}"))
    assert prepared.tool_components is not None
    assert prepared.tool_components.scope.id == placeholder
    restarted = ChatService(store, provider_factory=lambda _: provider)
    resumed = await restarted.prepare_resume(prepared.turn.id)
    assert resumed.tool_components is not None
    assert resumed.tool_components.scope.id == placeholder
    await restarted.complete(resumed)
    await service.shutdown()
    await restarted.shutdown()


@pytest.mark.parametrize(
    "build",
    [
        lambda: agent_message_components(
            None, engagement_id="project", workspace=Path("/tmp")
        ),
        lambda: work_components(None, "project", Path("/tmp")),
        lambda: work_roster_components(None, "project", Path("/tmp")),
    ],
    ids=["agent-messages", "work", "work-roster"],
)
def test_core_owned_tool_families_refuse_a_missing_scope(build):
    with pytest.raises(ValueError, match="require the project's scope policy"):
        build()


async def test_coordination_grants_only_group_peers_and_revokes_independently(tmp_path):
    store = NebulaStore(tmp_path / "coordination.db")
    project = await store.create(Engagement(name="Release"))
    sender = await _session(store, project.id, "Copy", allow_agent_messaging=False)
    peer = await _session(store, project.id, "Keyboard")
    outsider = await _session(store, project.id, "Support")
    for session in (sender, peer, outsider):
        await store.create(
            ChatGoal(
                engagement_id=project.id,
                session_id=session.id,
                objective=f"Finish {session.title}",
                completion_criteria=["Done"],
                status=ChatGoalStatus.RUNNING,
            )
        )
    selection = CoordinationSelection(session_ids=[sender.id, peer.id])
    group = await set_coordination(store, project.id, selection)
    assert await set_coordination(store, project.id, selection) == group
    with pytest.raises(ConflictError):
        await set_coordination(
            store,
            project.id,
            CoordinationSelection(
                session_ids=[sender.id, outsider.id],
            ),
        )

    profile = await store.get(ProviderProfile, sender.provider_profile_id)
    await store.update(
        ProviderProfile,
        profile.id,
        {
            "capability_verifications": {
                "model-a": ProviderCapabilityVerification(
                    model="model-a", status=ProviderVerificationStatus.VERIFIED
                )
            }
        },
        expected_revision=profile.revision,
    )
    chat = ChatService(
        store, provider_factory=lambda _: FakeProvider(profile.id, local=True)
    )
    request = ChatCompletionRequest(
        engagement_id=project.id,
        provider_id=profile.id,
        model="model-a",
        session_id=sender.id,
        messages=[{"role": "user", "content": "Review the welcome flow"}],
        include_knowledge=False,
        allow_agent_messaging=False,
    )
    prepared = await chat.prepare_async(request)
    assert prepared.tool_components is not None
    assert "list_agents" in prepared.tool_components.specs
    assert prepared.source_request.allow_agent_messaging is False
    await chat.complete(prepared)
    await chat.shutdown()

    service = AgentMessageService(store)
    invocation = _invocation(sender, tmp_path)
    output = await service.list_output(invocation)
    assert [agent["session_id"] for agent in output["agents"]] == [peer.id]
    assert {goal["objective"] for goal in output["coordination_group"]} == {
        "Finish Copy",
        "Finish Keyboard",
    }
    with pytest.raises(InvalidToolArguments):
        await service.send(invocation, outsider.id, "Out of group")
    await service.send(invocation, peer.id, "The labels are ready for review.")

    await clear_coordination(store, project.id, group.id)
    with pytest.raises(ToolNotPermitted):
        await service.send(
            _invocation(sender, tmp_path, key="after"), peer.id, "Revoked"
        )
    assert [agent["session_id"] for agent in await service.peers(peer)] == [outsider.id]
    assert (await store.get(ChatSession, sender.id)).metadata[
        "allow_agent_messaging"
    ] is False
    assert (await store.get(ChatSession, peer.id)).metadata[
        "allow_agent_messaging"
    ] is True
