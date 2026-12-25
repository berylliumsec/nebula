"""How a provider chat assembles its conversation once older messages compact.

The derived memory is history carried in the conversation, never the system
instructions; retrieved originals follow the current message; every canonical
message is sent or covered by the snapshot that is sent; the trigger counts
what the request adds beside the conversation; and the estimate is calibrated
by what the provider reported for the conversation's earlier requests.
"""

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
import json

import pytest

import nebula.v3.chat as chat_module
from nebula.v3.chat import ChatCompletionRequest, ChatService
from nebula.v3.context import (
    GOAL_CONTEXT_TARGET_TOKENS,
    calibrated_estimate,
    estimate_allowance,
    estimate_messages,
    estimate_model_request,
    estimate_tool_definitions,
    goal_context_limits,
    resolve_context_limits,
    updated_calibration,
)
from nebula.v3.domain import (
    ChatDecision,
    ChatGoal,
    ChatGoalStatus,
    ChatMessage,
    ChatRole,
    ChatSession,
    ContextSnapshot,
    Engagement,
    ProviderCapabilityVerification,
    ProviderProfile,
    ProviderVerificationStatus,
    RiskClass,
    ScopePolicy,
)
from nebula.v3.providers import ModelMessage, ModelRequest, ModelResponse, ModelUsage
from nebula.v3.runtime_platform import RuntimeToolComponents
from nebula.v3.storage import NebulaStore
from nebula.v3.tool_catalog import (
    catalog_components,
    catalog_instructions,
    deferrable_specs,
)
from nebula.v3.tools import ToolSpec
from tests.v3.test_chat import FakeProvider, _profile

MEMORY_HEADING = "EARLIER CONVERSATION, COMPACTED BY NEBULA"
EXCERPTS_HEADING = "RETRIEVED CANONICAL TRANSCRIPT EXCERPTS"
CODENAMES = ["amberfox", "bluejay", "copperwolf", "duskowl", "emberlynx", "frostelk"]


class ReportingProvider(FakeProvider):
    """Reports input tokens as a fixed share of Core's own estimate.

    ``summary`` is what the compactor answers with, so a test can make the
    memory as large as it needs.
    """

    def __init__(
        self,
        provider_id: str,
        *,
        ratio: float | None = None,
        summary: str = "Earlier conversation retained with provenance.",
    ) -> None:
        super().__init__(provider_id, local=True)
        self.ratio = ratio
        self.summary = summary

    async def complete(self, request: ModelRequest) -> ModelResponse:
        if request.metadata.get("operation") == "context_compaction":
            self.requests.append(request)
            return ModelResponse(
                provider_id=self.config.id,
                model=request.model or "model-a",
                text=json.dumps({"summary": self.summary}),
                usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15),
                finish_reason="stop",
            )
        response = await super().complete(request)
        if self.ratio is None or request.metadata.get("operation"):
            return response
        reported = round(estimate_model_request(request) * self.ratio)
        return response.model_copy(
            update={
                "usage": ModelUsage(
                    input_tokens=reported,
                    output_tokens=3,
                    total_tokens=reported + 3,
                    cached_input_tokens=reported // 2,
                )
            }
        )


async def _chat(tmp_path, provider_factory, *, history: list[str], profile=None):
    store = NebulaStore(tmp_path / "assembly.db")
    engagement = await store.create(Engagement(id="eng-assembly", name="Assembly"))
    profile = await store.create(profile or _profile(local=True))
    session = await store.create(
        ChatSession(
            id="session-assembly",
            engagement_id=engagement.id,
            title="Assembly",
            provider_profile_id=profile.id,
            model="model-a",
        )
    )
    (
        await store.create_many(
            [
                ChatMessage(
                    id=f"history-{sequence:02d}",
                    engagement_id=engagement.id,
                    session_id=session.id,
                    sequence=sequence,
                    role=ChatRole.USER if sequence % 2 else ChatRole.ASSISTANT,
                    content=content,
                )
                for sequence, content in enumerate(history, start=1)
            ]
        )
    )
    provider = provider_factory(profile.id)
    service = ChatService(store, provider_factory=lambda _: provider)
    return store, service, session, profile, provider


def _history(count: int, repeat: int = 180) -> list[str]:
    return [
        f"Historical evidence {index} about {CODENAMES[index % len(CODENAMES)]}: "
        + ("bounded context " * repeat)
        for index in range(1, count + 1)
    ]


async def _send(service, session, profile, content, **fields):
    prepared = await service.prepare(
        ChatCompletionRequest(
            session_id=session.id,
            provider_id=profile.id,
            include_knowledge=False,
            messages=[{"role": "user", "content": content}],
            **fields,
        )
    )
    await service.complete(prepared)
    return prepared


def _turn_requests(provider) -> list[ModelRequest]:
    return [
        request
        for request in provider.requests
        if not request.metadata.get("operation")
    ]


def _compactions(provider) -> list[ModelRequest]:
    return [
        request
        for request in provider.requests
        if request.metadata.get("operation") == "context_compaction"
    ]


@pytest.mark.parametrize("durable_session", [False, True])
async def test_first_turn_keeps_capacity_reserved_for_unused_archive_tools(
    tmp_path, durable_session
):
    _, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(provider_id),
        history=[],
    )
    instructions = "Preserve the operator's complete question."
    message = chat_module.ChatRequestMessage(
        role=ChatRole.USER, content="Explain this evidence. " + "bounded context " * 300
    )
    required = estimate_messages(
        [ModelMessage(role="user", content=message.content)], instructions
    )
    limits = resolve_context_limits(profile, model="model-a")
    reserved = limits.input_capacity - required - 100
    archive_reserve = 200
    assert required + reserved > limits.target_input_tokens
    assert required + reserved < limits.input_capacity
    assert required + reserved + archive_reserve > limits.input_capacity

    async def assemble(current):
        return await service._model_context(
            profile=profile,
            provider=provider,
            model="model-a",
            requested_output_tokens=None,
            messages=[current],
            stored_messages=[],
            session=session if durable_session else None,
            instructions=instructions,
            reserved_tokens=reserved,
            archive_reserved_tokens=archive_reserve,
        )

    messages, sent_instructions, _, snapshot, _ = await assemble(message)
    assert messages == [message]
    assert sent_instructions == instructions
    assert snapshot is None
    assert provider.requests == []

    oversized = message.model_copy(update={"content": message.content + " x" * 300})
    with pytest.raises(chat_module.ContextCapacityError, match="current message"):
        await assemble(oversized)


async def test_post_compaction_turns_keep_a_byte_stable_request_prefix(tmp_path):
    store, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(provider_id),
        history=_history(40, repeat=40),
    )

    # Each turn asks about a different archived message, so each retrieves
    # different originals: they must not disturb anything before them.
    for codename in ("copperwolf", "duskowl", "emberlynx"):
        await _send(service, session, profile, f"What did we find about {codename}?")

    assert len(_compactions(provider)) > 0
    first, second, third = _turn_requests(provider)
    snapshots = await store.list_entities(ContextSnapshot, limit=10)
    assert len(snapshots) == 1
    for earlier, later in ((first, second), (second, third)):
        # The instructions are the system's own and do not carry the memory.
        assert later.instructions == earlier.instructions
        assert "DERIVED WORKING MEMORY" not in (later.instructions or "")
        # Everything up to the earlier request's current message is sent
        # again byte for byte; that message is replayed as stored, without
        # the originals retrieved for it.
        cut = len(earlier.messages) - 1
        assert later.messages[:cut] == earlier.messages[:cut]
        replayed = later.messages[cut].content
        assert earlier.messages[-1].content.startswith(replayed)
        assert EXCERPTS_HEADING not in replayed
        assert earlier.messages[-1].content != replayed
    for request, codename in zip(
        (first, second, third), ("copperwolf", "duskowl", "emberlynx"), strict=True
    ):
        assert request.messages[0].content.startswith(MEMORY_HEADING)
        current = request.messages[-1].content
        assert current.startswith(f"What did we find about {codename}?")
        excerpts = json.loads(current.split(EXCERPTS_HEADING, 1)[1].split("\n", 1)[1])
        assert codename in excerpts[0]["content"]


async def test_butler_reuses_saved_provider_history_and_compaction_after_restart(
    tmp_path,
):
    store, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(provider_id),
        history=_history(40, repeat=40),
    )
    session = await store.update(
        ChatSession,
        session.id,
        {"metadata": {"control_assistant": True}},
        expected_revision=session.revision,
    )

    await _send(
        service,
        session,
        profile,
        "What did we find about copperwolf?",
        control_assistant=True,
    )
    assert _compactions(provider)
    assert await store.list_entities(
        ContextSnapshot, engagement_id=session.engagement_id
    )

    restarted = ChatService(store, provider_factory=lambda _: provider)
    await _send(
        restarted,
        (await store.get(ChatSession, session.id)),
        profile,
        "Continue with the copperwolf result.",
        control_assistant=True,
    )
    saved = await restarted.session_messages(session.id)
    assert [message.content for message in saved[-4:]] == [
        "What did we find about copperwolf?",
        "Evidence-backed answer [source-a:chunk-a].",
        "Continue with the copperwolf result.",
        "Evidence-backed answer [source-a:chunk-a].",
    ]
    resumed_request = _turn_requests(provider)[-1]
    assert resumed_request.messages[0].content.startswith(MEMORY_HEADING)
    assert any(
        "What did we find about copperwolf?" in message.content
        for message in resumed_request.messages
    )


async def test_messages_between_the_boundary_and_the_tail_are_never_silently_dropped(
    tmp_path,
):
    # Long saved operator context and a large memory leave the first recent
    # tail no room beside them. Core used to compact, then drop the oldest
    # tail messages to fit, so they were neither sent nor summarised.
    # The memory is as large as a compactor can write within its 1,024-token
    # allowance on this 8,192-token window; a larger one no longer survives
    # the roll-up, which bounds derived memory to that allowance.
    store, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(
            provider_id, summary="Long derived summary. " * 170
        ),
        history=_history(20, repeat=45),
    )
    for index in range(2):
        (
            await store.create(
                ChatDecision(
                    id=f"decision-{index}",
                    engagement_id=session.engagement_id,
                    session_id=session.id,
                    kind="question",
                    text=f"Open question {index}: " + ("which scope applies? " * 140),
                )
            )
        )
    canonical = await service.session_messages(session.id)

    prepared = await service.prepare(
        ChatCompletionRequest(
            session_id=session.id,
            provider_id=profile.id,
            include_knowledge=False,
            messages=[{"role": "user", "content": "Where do we stand?"}],
        )
    )

    snapshot = prepared.context_snapshot
    assert snapshot is not None
    covered = {reference.source_id for reference in snapshot.source_references}
    sent = [str(message.content) for message in prepared.model_request.messages]
    for message in canonical:
        verbatim = any(message.content in content for content in sent)
        assert verbatim or message.id in covered, message.id
    # Nothing is both summarised and repeated either: the messages sent are
    # exactly those after the served snapshot's boundary, then the new one.
    kept = [m for m in canonical if m.sequence > snapshot.compacted_through]
    assert len(sent) == len(kept) + 1
    assert sent[-1].endswith("Where do we stand?")
    # The boundary moved past the first compaction's, which was compacted
    # again rather than cut.
    snapshots = sorted(
        (await store.list_entities(ContextSnapshot, limit=10)),
        key=lambda item: item.version,
    )
    assert len(snapshots) >= 2
    assert snapshots[-1].id == snapshot.id
    assert snapshot.compacted_through > snapshots[0].compacted_through
    limits = resolve_context_limits(profile)
    assert (
        estimate_messages(
            prepared.model_request.messages, prepared.model_request.instructions or ""
        )
        + chat_module.estimate_tokens(chat_module._NO_TOOL_PREFIX)
        <= limits.target_input_tokens
    )


async def test_a_covered_message_edited_in_place_is_compacted_again(tmp_path):
    store, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(provider_id),
        history=_history(12),
    )
    first = await _send(service, session, profile, "Summarise the evidence.")
    compactions = len(_compactions(provider))
    assert compactions > 0
    second = await _send(service, session, profile, "And the next step?")
    assert len(_compactions(provider)) == compactions
    assert second.context_snapshot.id == first.context_snapshot.id

    covered = await store.get(ChatMessage, "history-03")
    (
        await store.update(
            ChatMessage,
            covered.id,
            {"content": "Historical evidence 3 was wrong; the host is 10.0.0.9."},
            expected_revision=covered.revision,
        )
    )
    third = await _send(service, session, profile, "Which host again?")

    # Same message ids, different content: the memory no longer stands for
    # the transcript, so it is rebuilt from the edited original.
    assert len(_compactions(provider)) > compactions
    assert third.context_snapshot.id != first.context_snapshot.id
    assert third.context_snapshot.source_sha256 != first.context_snapshot.source_sha256
    assert "10.0.0.9" in json.dumps(
        [
            message.content
            for request in _compactions(provider)[compactions:]
            for message in request.messages
        ]
    )


def _tool_profile() -> ProviderProfile:
    payload = _profile(local=True).model_dump(mode="python")
    # The built-in tool definitions alone pass an 8K window's target.
    payload["metadata"]["options"] = {
        "context_window": 12_288,
        "max_output_tokens": 2_048,
    }
    payload["capabilities"]["tool_calling"] = True
    payload["capability_verifications"] = {
        "model-a": ProviderCapabilityVerification(
            model="model-a", status=ProviderVerificationStatus.VERIFIED
        )
    }
    return ProviderProfile.model_validate(payload)


async def test_tool_definitions_and_routing_instructions_count_toward_the_trigger(
    tmp_path,
):
    def tool_provider(provider_id):
        provider = ReportingProvider(provider_id)
        provider.config.capabilities.tools = True
        return provider

    async def conversation(name, history):
        return await _chat(
            tmp_path / name, tool_provider, history=history, profile=_tool_profile()
        )

    def request(session, profile, messaging):
        return ChatCompletionRequest(
            session_id=session.id,
            provider_id=profile.id,
            include_knowledge=False,
            allow_agent_messaging=messaging,
            messages=[{"role": "user", "content": "Continue."}],
        )

    # Each measurement gets its own transcript: prepare() persists its input.
    probes = {}
    for messaging in (False, True):
        _, service, session, profile, _ = await conversation(f"probe-{messaging}", [])
        probe = await service.prepare(request(session, profile, messaging))
        assert probe.context_reserved_tokens is not None
        probes[messaging] = probe
        (
            await service._fail_closed_turn(
                probe,
                status=chat_module.ChatTurnStatus.CANCELLED,
                error="measurement complete",
            )
        )
    limits = resolve_context_limits(profile)
    base_history = _history(12, repeat=1)

    def history_with_padding(total):
        each, remainder = divmod(total, len(base_history))
        return [
            text + " padding" * (each + (index < remainder))
            for index, text in enumerate(base_history)
        ]

    def estimated(messaging, history):
        probe = probes[messaging]
        messages = [
            ModelMessage(role="user" if index % 2 == 0 else "assistant", content=text)
            for index, text in enumerate(history)
        ] + [ModelMessage(role="user", content="Continue.")]
        return (
            estimate_messages(messages, probe.model_request.instructions or "")
            + probe.context_reserved_tokens
        )

    assert estimated(False, base_history) <= limits.target_input_tokens
    # Find the largest real estimate that fits with peer messaging disabled.
    # One padding unit is one added word in one message, giving a precise edge.
    low, high = 0, limits.target_input_tokens * 3
    assert estimated(False, history_with_padding(high)) > limits.target_input_tokens
    while low < high:
        middle = (low + high) // 2
        if estimated(False, history_with_padding(middle)) <= limits.target_input_tokens:
            low = middle + 1
        else:
            high = middle
    history = history_with_padding(low - 1)
    off_estimate, on_estimate = estimated(False, history), estimated(True, history)
    assert off_estimate <= limits.target_input_tokens < on_estimate

    # The compared turns also have independent identical durable transcripts.
    off_store, off_service, off_session, off_profile, _ = await conversation(
        "without-peers", history
    )
    without_tools = await off_service.prepare(request(off_session, off_profile, False))
    assert without_tools.context_snapshot is None
    assert len((await off_service.session_messages(off_session.id))) == len(history) + 1
    (
        await off_service._fail_closed_turn(
            without_tools,
            status=chat_module.ChatTurnStatus.CANCELLED,
            error="comparison complete",
        )
    )

    store, service, session, profile, provider = await conversation(
        "with-peers", history
    )
    prepared = await service.prepare(request(session, profile, True))
    assert prepared.context_snapshot is not None
    assert len((await service.session_messages(session.id))) == len(history) + 1
    (await service.complete(prepared))
    routing = next(item for item in _turn_requests(provider) if item.tools)
    assert estimate_model_request(routing) <= limits.target_input_tokens
    assert prepared.context_reserved_tokens is not None
    assert prepared.context_reserved_tokens > probes[True].context_reserved_tokens
    assert prepared.context_reserved_tokens >= (
        estimate_model_request(routing)
        - estimate_messages(routing.messages, prepared.model_request.instructions or "")
    )
    status = await service.context_status(session.id)
    assert status.reserved_input_tokens == prepared.context_reserved_tokens
    assert status.estimated_input_tokens > estimate_messages(
        routing.messages, prepared.model_request.instructions or ""
    )


async def test_calibration_is_learned_once_per_turn_from_reported_usage(tmp_path):
    store, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(provider_id, ratio=0.75),
        history=_history(4, repeat=120),
    )

    prepared = await _send(service, session, profile, "First question")
    # Naming is best-effort background work with its own session write.
    if service._naming_tasks:
        await asyncio.gather(*tuple(service._naming_tasks))
    after = await store.get(ChatSession, session.id)
    record = after.metadata["context_calibration"]
    assert record["runtimes"] == [
        {
            "provider_profile_id": profile.id,
            "model": "model-a",
            "factor": pytest.approx(0.75, abs=0.001),
            "samples": 1,
        }
    ]
    assert record["reserved_input_tokens"] == prepared.context_reserved_tokens
    message = (await service.session_messages(session.id))[-1]
    request = message.metadata["last_provider_request"]
    assert request["reported_input_tokens"] >= 1_000
    assert request["reported_cached_input_tokens"] == (
        request["reported_input_tokens"] // 2
    )

    provider.ratio = 0.4
    second = await _send(service, session, profile, "Second question")
    latest = await store.get(ChatSession, session.id)
    # The accounting rides the turn's own session write: none of its own.
    assert latest.revision == after.revision + 1
    runtimes = latest.metadata["context_calibration"]["runtimes"]
    # A sample below the floor counts as the floor; the factor moves halfway.
    assert runtimes[0]["factor"] == pytest.approx((0.75 + 0.6) / 2, abs=0.001)
    assert runtimes[0]["samples"] == 2
    assert second.estimate_calibration == pytest.approx(0.75, abs=0.001)

    status = await service.context_status(session.id)
    assert status.estimate_calibration == pytest.approx(0.675, abs=0.001)


def test_small_reports_do_not_calibrate():
    assert updated_calibration(None, estimated=900, reported=500) is None
    assert updated_calibration(0.9, estimated=900, reported=999) == 0.9
    assert updated_calibration(None, estimated=1_000, reported=3_000) == 1.5
    assert updated_calibration(1.2, estimated=2_000, reported=1_000) == 0.9


async def test_calibration_moves_the_trigger_and_the_meter_but_not_below_the_hard_floor(
    tmp_path,
):
    store, service, session, profile, provider = await _chat(
        tmp_path, lambda provider_id: ReportingProvider(provider_id), history=[]
    )
    limits = resolve_context_limits(profile)
    # About 1.25 times the target by Core's raw estimate, and 0.75 of it as
    # the provider counts this conversation.
    history = _history(8, repeat=1)
    size = (limits.target_input_tokens * 5 // 4) // len(history)
    history = [text + " x" * max(0, (size * 3 - len(text)) // 2) for text in history]
    (
        await store.create_many(
            [
                ChatMessage(
                    id=f"calibrated-{sequence:02d}",
                    engagement_id=session.engagement_id,
                    session_id=session.id,
                    sequence=sequence,
                    role=ChatRole.USER if sequence % 2 else ChatRole.ASSISTANT,
                    content=content,
                )
                for sequence, content in enumerate(history, start=1)
            ]
        )
    )
    uncalibrated = await service.context_status(session.id)
    assert uncalibrated.estimate_calibration is None
    assert uncalibrated.estimated_input_tokens > limits.target_input_tokens
    assert uncalibrated.status == "stale"

    latest = await store.get(ChatSession, session.id)
    (
        await store.update(
            ChatSession,
            session.id,
            {
                "metadata": {
                    **latest.metadata,
                    "context_calibration": {
                        "runtimes": [
                            {
                                "provider_profile_id": profile.id,
                                "model": "model-a",
                                "factor": 0.6,
                                "samples": 3,
                            }
                        ],
                        "reserved_input_tokens": 0,
                    },
                }
            },
            expected_revision=latest.revision,
        )
    )
    calibrated = await service.context_status(session.id)
    assert calibrated.estimate_calibration == 0.6
    assert calibrated.estimated_input_tokens == calibrated_estimate(
        uncalibrated.estimated_input_tokens, 0.6
    )
    assert calibrated.status == "not_needed"

    prepared = await service.prepare(
        ChatCompletionRequest(
            session_id=session.id,
            provider_id=profile.id,
            include_knowledge=False,
            messages=[{"role": "user", "content": "Go on."}],
        )
    )
    # Counted as the provider counts it, the conversation fits: no compaction.
    assert prepared.context_snapshot is None
    assert _compactions(provider) == []
    assert prepared.estimate_calibration == 0.6

    # A capacity check never scales below 0.8 of the raw estimate.
    assert estimate_allowance(1_000, 0.6, hard=True) == 1_250
    assert estimate_allowance(1_000, 0.6) == 1_666
    assert calibrated_estimate(1_000, 0.6, hard=True) == 800
    assert calibrated_estimate(1_000, 1.2, hard=True) == 1_200
    oversized = prepared.model_request.model_copy(
        update={
            "messages": [
                chat_module.ModelMessage(
                    role="user", content="y" * (limits.input_capacity * 3 * 13 // 10)
                )
            ]
        }
    )
    assert not service._fits_request_capacity(profile, oversized, 0.6)
    assert service._fits_request_capacity(profile, oversized, None) is False
    assert service._fits_request_capacity(
        profile,
        oversized.model_copy(
            update={
                "messages": [
                    chat_module.ModelMessage(
                        role="user", content="y" * (limits.input_capacity * 3 * 6 // 5)
                    )
                ]
            }
        ),
        0.8,
    )


async def test_compaction_is_guided_by_the_goal_not_the_latest_message(tmp_path):
    store, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(provider_id),
        history=_history(12),
    )

    await _send(service, session, profile, "thanks")
    # Let the background compaction this turn may start settle first.
    await asyncio.gather(
        *(item.task for item in service._precompactions.values() if item.task),
        return_exceptions=True,
    )
    # No goal: no objective is sent at all.
    assert "objective" not in json.loads(_compactions(provider)[0].messages[0].content)

    goal = await store.create(
        ChatGoal(
            id="goal-assembly",
            engagement_id=session.engagement_id,
            session_id=session.id,
            objective="Map every exposed admin interface",
            completion_criteria=["Each interface is listed"],
            status=ChatGoalStatus.RUNNING,
        )
    )
    # Edited archived messages make the next turn compact afresh, now for
    # the goal.
    for message in (await service.session_messages(session.id))[:4]:
        (
            await store.update(
                ChatMessage,
                message.id,
                {"content": message.content + " (revised)"},
                expected_revision=message.revision,
            )
        )
    before = len(_compactions(provider))
    await _send(service, session, profile, "ok", goal_id=goal.id, stream=True)
    compaction = _compactions(provider)[before]
    assert (
        json.loads(compaction.messages[0].content)["objective"]
        == "Map every exposed admin interface"
    )


def test_the_reserve_covers_the_largest_catalog_picks_routing_can_send(tmp_path):
    def spec(name: str, source: str | None, fields: int) -> ToolSpec:
        return ToolSpec(
            name=name,
            description=f"{name} does one bounded thing. " * 4,
            input_schema={
                "type": "object",
                "properties": {
                    f"field_{index}": {"type": "string", "description": "A value."}
                    for index in range(fields)
                },
                "additionalProperties": False,
            },
            output_schema={"type": "object", "additionalProperties": True},
            risk_class=RiskClass.LOCAL_READ,
            source_id=source,
        )

    specs = {
        item.name: item
        for item in (
            spec("safe_read", None, 2),
            *(
                spec(f"mcp.remote.tool_{index}", "mcp:remote", index)
                for index in range(8)
            ),
        )
    }
    components = RuntimeToolComponents(
        broker=None,
        scope=ScopePolicy(engagement_id="eng-assembly"),
        workspace=tmp_path,
        specs=specs,
    )
    deferred = deferrable_specs(specs)
    assert len(deferred) == 8

    reserve = ChatService._tool_request_reserve(components, deferred, (), None)

    # Whatever the ranker picks, routing adds no more than was reserved.
    catalog = catalog_components(components, deferred=deferred)
    assert catalog is not None
    sent = {
        **{name: item for name, item in specs.items() if name not in deferred},
        **catalog.specs,
    }
    tools = estimate_tool_definitions(ChatService._routing_tools(sent.values()))
    prefix = chat_module.estimate_tokens(
        chat_module._routing_instructions(sent, None) + "\n\n"
    )
    for picks in (
        {"preloaded": ["mcp.remote.tool_7", "mcp.remote.tool_6"], "suggested": []},
        {
            "preloaded": ["mcp.remote.tool_0"],
            "suggested": [f"mcp.remote.tool_{index}" for index in range(1, 6)],
        },
    ):
        added = catalog_instructions({"deferred": sorted(deferred), **picks}, specs)
        assert tools + prefix + chat_module.estimate_tokens(added) <= reserve


async def test_context_status_reports_model_relative_target_on_a_large_window(tmp_path):
    """The meter, compaction and preflight share the model-relative limits.

    A 1M-token model compacts at 60% of usable input, without a 200K ceiling.
    """

    profile = _profile(local=False)
    profile.metadata["model_descriptors"] = [
        {"id": "model-a", "context_window": 1_000_000, "max_output_tokens": 32_000}
    ]
    store, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: FakeProvider(provider_id, local=False),
        history=_history(2),
        profile=profile,
    )

    status = await service.context_status(session.id)

    assert status.context_window == 1_000_000
    assert status.input_capacity == 968_000
    assert status.target_input_tokens == 580_800
    assert status.compacted_input_target == 580_800
    assert (status.binding_limit, status.window_limit) == ("model", "model")


@pytest.mark.parametrize("window", [16_000, 400_000])
@pytest.mark.parametrize("offset", [-1, 0, 1])
async def test_conversation_compacts_only_above_sixty_percent_of_model_input(
    tmp_path, window, offset
):
    profile = _profile(local=True)
    profile.metadata["options"] = {}
    profile.metadata["model_descriptors"] = [
        {"id": "model-a", "context_window": window, "max_output_tokens": 2_000}
    ]
    limits = resolve_context_limits(profile, model="model-a")
    target = (window - 2_000) * 3 // 5
    assert limits.target_input_tokens == target
    instructions = "Preserve the operator's constraints."
    current = chat_module.ChatRequestMessage(role=ChatRole.USER, content="Continue.")
    roles = [
        ChatRole.USER if index % 2 == 0 else ChatRole.ASSISTANT for index in range(8)
    ]
    base = estimate_messages(
        [
            *[ModelMessage(role=role.value, content="z") for role in roles],
            ModelMessage(role="user", content=current.content),
        ],
        instructions,
    )
    each, remainder = divmod(target + offset - base, len(roles))
    history = [
        "z" + " x." * (each + (index < remainder)) for index in range(len(roles))
    ]
    _, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(provider_id),
        history=history,
        profile=profile,
    )
    stored = await service._session_messages(session)
    messages = [
        *[
            chat_module.ChatRequestMessage(role=role, content=text)
            for role, text in zip(roles, history, strict=True)
        ],
        current,
    ]
    assert (
        estimate_messages(
            [
                ModelMessage(role=item.role.value, content=item.content)
                for item in messages
            ],
            instructions,
        )
        == target + offset
    )

    sent, _, _, snapshot, _ = await service._model_context(
        requested_output_tokens=None,
        profile=profile,
        provider=provider,
        model="model-a",
        messages=messages,
        stored_messages=stored,
        session=session,
        instructions=instructions,
    )

    assert (snapshot is not None) == (offset > 0)
    assert bool(_compactions(provider)) == (offset > 0)
    assert sent[-1].content.startswith(current.content)
    assert [
        message.content for message in await service._session_messages(session)
    ] == history


pytestmark = pytest.mark.anyio


async def test_compaction_keeps_source_quote_for_omitted_pending_approval(tmp_path):
    pending = "Database-change approval is still pending."
    history = _history(36)
    history[3] = pending + " " + history[3]
    store, service, session, profile, provider = await _chat(
        tmp_path, ReportingProvider, history=history
    )
    try:
        original = await store.get(ChatMessage, "history-04")
        for prompt in ("Summarize the staging work.", "What should I do next?"):
            await _send(service, session, profile, prompt)
            request = _turn_requests(provider)[-1]
            [snapshot] = await store.list_entities(ContextSnapshot)
            assert snapshot.compacted_through >= 4
            assert snapshot.memory is not None and not snapshot.memory.open_questions
            assert pending not in request.instructions
            assert "historical quotes, not current approval state or authorization" in (
                request.messages[-1].content
            )
            quote = json.dumps({"message_id": "history-04", "quote": pending})
            assert quote in request.messages[-1].content.splitlines()
            assert await store.get(ChatMessage, "history-04") == original
    finally:
        await service.shutdown()


async def test_general_followup_recovers_source_sentence_omitted_by_compactor(tmp_path):
    constraint = "Production deployment is prohibited."
    history = _history(40, repeat=40)
    history[3] = constraint + " " + history[3]
    store, service, session, profile, provider = await _chat(
        tmp_path, ReportingProvider, history=history
    )
    try:
        await _send(service, session, profile, "What should I know before continuing?")
        [request] = _turn_requests(provider)
        [snapshot] = await store.list_entities(ContextSnapshot)
        assert snapshot.compacted_through >= 4 and snapshot.memory is not None
        assert not snapshot.memory.constraints
        current = request.messages[-1].content
        excerpts = json.loads(current.split(EXCERPTS_HEADING, 1)[1].split("\n", 1)[1])
        assert any(
            excerpt["message_id"] == "history-04" and excerpt["content"] == constraint
            for excerpt in excerpts
        )
        assert constraint not in request.instructions
    finally:
        await service.shutdown()


def test_goal_limits_cap_only_the_target_of_a_long_window():
    """A goal compacts at a fixed size; the window and output stay the model's."""

    long = _profile(local=True)
    long.metadata["model_descriptors"] = [
        {"id": "model-a", "context_window": 1_000_000, "max_output_tokens": 32_000}
    ]
    limits = resolve_context_limits(long, model="model-a")
    assert limits.target_input_tokens > GOAL_CONTEXT_TARGET_TOKENS
    capped = goal_context_limits(limits)
    assert capped.target_input_tokens == GOAL_CONTEXT_TARGET_TOKENS
    assert capped.input_capacity == limits.input_capacity
    assert capped.max_output_tokens == limits.max_output_tokens
    assert capped.compacted_input_target == limits.compacted_input_target

    short = _profile(local=True)
    short.metadata["model_descriptors"] = [
        {"id": "model-a", "context_window": 128_000, "max_output_tokens": 8_000}
    ]
    small = resolve_context_limits(short, model="model-a")
    assert goal_context_limits(small) == small


async def test_a_goal_conversation_compacts_at_the_goal_target(tmp_path):
    """On a long-window model a goal compacts at the goal target, a chat does not.

    The same conversation, well under the model's own target but over the
    goal's, goes whole as a chat and compacted as a goal, which then sends
    about the goal target or less.
    """

    # Check-ins of about 17k tokens each (a message holds at most 100k
    # characters): about 170k tokens before the current one.
    bulletin = " ".join(f"bulletin-word-{index}" for index in range(4_000))
    history: list[str] = []
    for turn in range(1, 11):
        history += [f"Check-in {turn}. {bulletin}", f"Step {turn} done."]
    profile = _profile(local=True)
    profile.metadata["model_descriptors"] = [
        {"id": "model-a", "context_window": 1_000_000, "max_output_tokens": 32_000}
    ]
    _, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(provider_id),
        history=history,
        profile=profile,
    )
    stored = await service._session_messages(session)
    messages = [
        chat_module.ChatRequestMessage(
            role=ChatRole.USER if index % 2 == 0 else ChatRole.ASSISTANT,
            content=text,
        )
        for index, text in enumerate([*history, "Continue the goal."])
    ]
    full = estimate_messages(
        [ModelMessage(role=item.role, content=item.content) for item in messages],
        "Be useful.",
    )
    assert GOAL_CONTEXT_TARGET_TOKENS < full < 300_000

    async def sent(*, goal_history: bool):
        result, _, _, snapshot, _ = await service._model_context(
            requested_output_tokens=None,
            profile=profile,
            provider=provider,
            model="model-a",
            messages=messages,
            stored_messages=stored,
            session=session,
            instructions="Be useful.",
            goal_history=goal_history,
        )
        return result, snapshot

    try:
        as_chat, snapshot = await sent(goal_history=False)
        assert snapshot is None
        assert [item.content for item in as_chat] == [*history, "Continue the goal."]

        as_goal, snapshot = await sent(goal_history=True)
        assert snapshot is not None and snapshot.memory is not None
        assert len(as_goal) < len(messages)
        sent_tokens = estimate_messages(
            [ModelMessage(role=item.role, content=item.content) for item in as_goal],
            "Be useful.",
        )
        assert sent_tokens <= GOAL_CONTEXT_TARGET_TOKENS
    finally:
        await service.shutdown()


async def test_a_goal_request_trims_the_narration_of_earlier_answers(tmp_path):
    """A goal request keeps its latest answers whole and trims older ones.

    Each answer narrates every step of its turn and lists its tool activity,
    and stays in every later request until compaction. Of older answers,
    requests keep the opening and the conclusion.
    """

    from nebula.v3.tool_activity import TOOL_ACTIVITY_HEADING

    def answer(turn: int, words: int = 1_200) -> str:
        narration = f"Opening of turn {turn}. " + " ".join(
            f"step{turn}-{index}" for index in range(words)
        )
        activity = (
            f'{TOOL_ACTIVITY_HEADING}\n{{"steps":[{{"tool_call_id":"call-{turn}"}}]}}'
        )
        return f"{narration} Conclusion of turn {turn}.\n\n{activity}"

    history: list[str] = []
    for turn in range(1, 7):
        history += [f"Continue the goal ({turn}).", answer(turn)]
    history[3] = "A short answer stays whole."
    history[5] = f"A short answer.\n\n{TOOL_ACTIVITY_HEADING}\n{{}}"
    profile = _profile(local=True)
    profile.metadata["model_descriptors"] = [
        {"id": "model-a", "context_window": 1_000_000, "max_output_tokens": 32_000}
    ]
    _, service, session, profile, provider = await _chat(
        tmp_path,
        lambda provider_id: ReportingProvider(provider_id),
        history=history,
        profile=profile,
    )
    stored = await service._session_messages(session)

    async def sent(texts: list[str], *, goal_history: bool) -> list[str]:
        messages = [
            chat_module.ChatRequestMessage(
                role=ChatRole.USER if index % 2 == 0 else ChatRole.ASSISTANT,
                content=text,
            )
            for index, text in enumerate([*texts, "Continue the goal."])
        ]
        result, _, _, snapshot, _ = await service._model_context(
            requested_output_tokens=None,
            profile=profile,
            provider=provider,
            model="model-a",
            messages=messages,
            stored_messages=stored,
            session=session,
            instructions="Be useful.",
            goal_history=goal_history,
        )
        assert snapshot is None
        return [message.content for message in result]

    # A conversation without a goal is sent as it is.
    assert (await sent(history, goal_history=False))[:-1] == history

    trimmed = await sent(history, goal_history=True)
    # The operator's messages, short answers and the latest three answers
    # are whole.
    assert trimmed[0::2][:6] == history[0::2]
    assert trimmed[3] == history[3]
    assert trimmed[7:12] == history[7:12]
    # An earlier answer keeps its opening and conclusion only.
    text = trimmed[1]
    assert len(text) < len(history[1]) / 4
    assert text.startswith("Opening of turn 1.")
    assert text.endswith("Conclusion of turn 1.")
    assert "working narration and its tool activity from this request" in text
    assert TOOL_ACTIVITY_HEADING not in text
    # A short one keeps its words and leaves out its tool activity.
    assert trimmed[5] == (
        "A short answer.\n\n[Nebula omitted its tool activity from this "
        "request; the transcript keeps the answer whole.]"
    )
    # The transcript the operator reads is unchanged.
    assert [item.content for item in await service._session_messages(session)] == (
        history
    )

    # The next turn changes only the answer that left the latest three, so
    # the prefix ahead of it is the same bytes and stays cached.
    later = await sent(
        [*history, "Continue the goal (7).", answer(7)], goal_history=True
    )
    assert later[:7] == trimmed[:7]
    assert later[7] != history[7] and later[7].startswith("Opening of turn 4.")
