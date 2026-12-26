"""Claude's thinking goes back only behind what it was produced after.

The fakes enforce the published prefix check: a thinking block is refused when
``system``, ``tools``, an earlier message or the thinking block before it is
not what it was when the block was produced.
"""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

import httpx
import pytest
from botocore.exceptions import ClientError

import nebula.v3.providers as providers
from nebula.v3.chat import ChatService, _RetrievedChunk
from nebula.v3.domain import (
    AgentRun,
    ChatCitation,
    ChatTurn,
    ChatTurnStatus,
    Engagement,
    KnowledgeSource,
    ProviderCapabilityVerification,
    ProviderProfile,
    ProviderVerificationStatus,
    RunBackend,
    RunBudget,
    RunStatus,
)
from nebula.v3.mission_delegation import DelegatedMissionService
from nebula.v3.providers import (
    AnthropicProvider,
    BedrockProvider,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelToolResult,
    OpenAICompatibleProvider,
    ProviderConfig,
    ProviderError,
    ProviderFlavor,
    ProviderKind,
    ToolChoice,
    ToolDefinition,
)
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from tests.v3.test_in_turn_context_pruning import ScanBroker, _prepared

REFUSAL = (
    "messages.1.content.0: Invalid `signature` in `thinking` block. The block is "
    "bound to a different conversation. Remove the block, or set "
    '`thinking.block_binding.prefix_mismatch_behavior` to "drop_block".'
)
TOOL = ToolDefinition(
    name="run", description="Run.", input_schema={"type": "object"}, strict=False
)


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if k != "cache_control"}
    return [_plain(item) for item in value] if isinstance(value, list) else value


def _blocks(content: Any) -> list[dict[str, Any]]:
    return (
        [{"type": "text", "text": content}]
        if isinstance(content, str)
        else _plain(content or [])
    )


class Claude:
    """A Messages API that signs its thinking and checks it when it returns."""

    def __init__(self, *answers: list[dict[str, Any]], refuse: bool = True) -> None:
        self.answers = list(answers)
        self.refuse = refuse
        self.sent: list[dict[str, Any]] = []
        self.mismatched = 0
        self.bound: dict[str, tuple[Any, str | None]] = {}

    @staticmethod
    def signatures(payload: dict[str, Any]) -> list[str]:
        return [
            block["signature"]
            for message in payload["messages"]
            for block in _blocks(message["content"])
            if block["type"] == "thinking"
        ]

    def _check(self, payload: dict[str, Any]) -> tuple[int, Any, str | None]:
        fixed = [_blocks(payload.get("system")), _plain(payload.get("tools") or [])]
        seen: list[Any] = []
        last: str | None = None
        bad = 0
        for message in payload["messages"]:
            inside: list[Any] = []
            for block in _blocks(message["content"]):
                if block["type"] != "thinking":
                    inside.append(block)
                    continue
                here = [*fixed, copy.deepcopy(seen), copy.deepcopy(inside)]
                prefix, before = self.bound[block["signature"]]
                if prefix != here or (last is not None and before != last):
                    bad += 1
                last = block["signature"]
            seen.append([message["role"], inside])
        return bad, [*fixed, seen], last

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.sent.append(payload)
        bad, prefix, last = self._check(payload)
        self.mismatched += bad
        if bad and self.refuse:
            return _refused()
        content, inside = [], []
        for block in self.answer(payload):
            if block["type"] == "thinking":
                signature = f"sig-{len(self.bound) + 1}"
                self.bound[signature] = (
                    [*prefix, copy.deepcopy(inside)],
                    last,
                )
                last = signature
                block = {"type": "thinking", "thinking": "", "signature": signature}
            else:
                inside.append(block)
            content.append(block)
        return httpx.Response(
            200,
            json={
                "id": f"msg-{len(self.sent)}",
                "model": payload["model"],
                "content": content,
                "stop_reason": self.stop_reason(content),
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    def answer(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        return self.answers.pop(0)

    def stop_reason(self, content: list[dict[str, Any]]) -> str:
        kinds = {block["type"] for block in content}
        if kinds == {"thinking"}:
            return "max_tokens"
        return "tool_use" if "tool_use" in kinds else "end_turn"


def _refused() -> httpx.Response:
    return httpx.Response(
        400,
        json={
            "type": "error",
            "error": {"type": "invalid_request_error", "message": REFUSAL},
        },
    )


THINK = {"type": "thinking"}


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _call(call_id: str) -> dict[str, Any]:
    return {"type": "tool_use", "id": call_id, "name": "run", "input": {}}


def _anthropic(fake: Any, monkeypatch, model="claude-opus-5-6") -> AnthropicProvider:
    monkeypatch.setenv("FAKE_KEY", "x")
    return AnthropicProvider(
        ProviderConfig(
            id="claude",
            kind=ProviderKind.ANTHROPIC,
            base_url="https://claude.invalid",
            default_model=model,
            api_key_env="FAKE_KEY",
            capabilities=ModelCapabilities(
                streaming=True, tools=True, strict_tools=True
            ),
            options={"retry_backoff_seconds": 0},
        ),
        transport=httpx.MockTransport(fake),
    )


def _request(results: list[ModelToolResult], **update: Any) -> ModelRequest:
    return ModelRequest(
        messages=[ModelMessage(role="user", content="Scan it.")],
        instructions="Route.",
        tools=[TOOL],
        tool_results=results,
        max_output_tokens=2_000,
    ).model_copy(update=update)


def _results(response: Any, output: str = "ok") -> list[ModelToolResult]:
    # As the turn ledger keeps them: the state survives a JSON round trip.
    return [
        ModelToolResult(
            call_id=call.id,
            name=call.name,
            arguments=call.arguments,
            output=output,
            response_group=str(response.provider_request_id),
            response_text=(response.text or None) if index == 0 else None,
            reasoning_state=(
                json.loads(json.dumps(response.reasoning_state)) if index == 0 else None
            ),
        )
        for index, call in enumerate(response.tool_calls)
    ]


class TurnClaude(Claude):
    """Calls ``safe_read`` ``calls`` times, then ends as asked."""

    def __init__(self, calls: int, ending: str, *, refuse: bool = True) -> None:
        super().__init__(refuse=refuse)
        self.calls, self.ending = calls, ending
        self.answered = 0

    def answer(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        self.answered += 1
        may_call = (payload.get("tool_choice") or {}).get("type") != "none"
        if may_call and self.answered <= self.calls:
            return [
                THINK,
                {
                    "type": "tool_use",
                    "id": f"toolu_{self.answered}",
                    "name": "safe_read",
                    "input": {"value": str(self.answered)},
                },
            ]
        if may_call and self.ending == "cut":
            return [THINK]
        return [THINK, _text("All done.")]


@pytest.mark.parametrize("refuse", [True, False], ids=["refuses", "accepts"])
@pytest.mark.parametrize(
    ("calls", "ending", "limit", "window"),
    [
        pytest.param(2, "cut", None, 200_000, id="cut-while-thinking"),
        pytest.param(9, "cap", 3, 200_000, id="tool-limit"),
        pytest.param(20, "text", None, 32_768, id="results-cleared"),
    ],
)
async def test_a_tool_turn_finishes_with_valid_thinking_only(
    tmp_path, monkeypatch, calls, ending, limit, window, refuse
):
    fake = TurnClaude(calls, ending, refuse=refuse)
    model = "claude-opus-5-6" if refuse else "claude-haiku-5-5"
    store, service, prepared, _ = await _prepared(
        tmp_path, [], ScanBroker(), max_tool_calls=limit
    )
    profile = await store.get(ProviderProfile, prepared.provider_profile.id)
    prepared.provider_profile = await store.update(
        ProviderProfile,
        profile.id,
        {
            "metadata": {
                **profile.metadata,
                "options": {"context_window": window},
            }
        },
        expected_revision=profile.revision,
    )
    prepared.resolved_model = model
    prepared.model_request = prepared.model_request.model_copy(update={"model": model})
    provider = _anthropic(fake, monkeypatch, model)
    provider.config = provider.config.model_copy(update={"id": profile.id})
    prepared.provider = provider

    completion = await service.complete(prepared)

    assert completion.message.content == "All done."
    assert (await store.get(ChatTurn, "turn")).status == ChatTurnStatus.COMPLETE
    # Nothing was refused, and no stale thinking slipped through either.
    assert fake.mismatched == 0
    if ending != "text":
        # The answer keeps the turn's thinking: only a message was added.
        first, last = fake.sent[0], fake.sent[-1]
        assert _plain(last["system"]) == _plain(first["system"])
        assert _plain(last["tools"]) == _plain(first["tools"])
        assert last["tool_choice"] == {"type": "none"}
        assert "Tool calling has" in last["messages"][-1]["content"][-1]["text"]
        assert len(fake.signatures(last)) == min(calls, limit or calls)


class MissionClaude(Claude):
    """A Mission supervisor that starts one subagent, and that subagent."""

    started = False

    def answer(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        if self.started or not any(
            tool["name"] == "start_subagent" for tool in payload.get("tools") or []
        ):
            return [THINK, _text("All done.")]
        self.started = True
        return [
            THINK,
            {
                "type": "tool_use",
                "id": "toolu_start",
                "name": "start_subagent",
                "input": {
                    "task": "Inspect routes.",
                    "name": "Routes",
                    "context": None,
                    "capabilities": {"tool_names": []},
                },
            },
        ]


async def test_a_cloud_mission_with_project_knowledge_gives_its_final_result(
    tmp_path, monkeypatch
):
    model = "claude-opus-5-6"
    fake = MissionClaude()
    provider = _anthropic(fake, monkeypatch, model)
    store = NebulaStore(tmp_path / "mission.db")
    project = await store.create(Engagement(name="Routes"))
    profile = await store.create(
        ProviderProfile(
            id="claude",
            name="Claude",
            provider_type="anthropic",
            model_allowlist=[model],
            privacy={"local_only": False, "permits_sensitive_data": True},
            capabilities={"streaming": True, "tool_calling": True},
            capability_verifications={
                model: ProviderCapabilityVerification(
                    model=model, status=ProviderVerificationStatus.VERIFIED
                )
            },
        )
    )
    source = await store.create(
        KnowledgeSource(
            engagement_id=project.id,
            name="Notes",
            source_type="text",
        )
    )
    chat = ChatService(store, provider_factory=lambda _: provider)

    async def retrieve(*_args, **_options):
        return [
            _RetrievedChunk(
                citation=ChatCitation(
                    source_id=source.id,
                    name="Notes",
                    chunk_id="chunk",
                    excerpt="/admin",
                ),
                text="The admin route is /admin.",
                local_only=False,
                score=1.0,
                ordinal=0,
            )
        ]

    monkeypatch.setattr(chat, "_retrieve", retrieve)
    missions = DelegatedMissionService(store, chat, None)
    run = await missions.start(
        engagement_id=project.id,
        name="Route review",
        objective="Review the routes",
        backend=RunBackend.NATIVE,
        provider_id=profile.id,
        harness_profile_id=None,
        harness_session_id=None,
        model=model,
        subagent_provider_id=None,
        subagent_model=None,
        mcp_server_ids=[],
        stages=[],
        budget=RunBudget(max_concurrency=2),
        tools_enabled=False,
        allow_cloud_tool_results=True,
    )
    for _ in range(800):
        final = await store.get(AgentRun, run.id)
        if final.status != RunStatus.RUNNING:
            break
        await asyncio.sleep(0.02)
    assert final.status == RunStatus.COMPLETE, final.metadata.get("final_summary")
    assert final.metadata["synthesis_started"] is True
    assert final.metadata["final_summary"] == "All done."
    assert fake.mismatched == 0
    await missions.shutdown()
    await chat.shutdown()


async def test_thinking_goes_back_in_its_place_between_text(monkeypatch):
    fake = Claude(
        [THINK, _text("First look."), THINK, _text(" Then run."), _call("a")],
        [THINK, _text("Done.")],
    )
    provider = _anthropic(fake, monkeypatch)
    first = await provider.complete(_request([]))
    second = await provider.complete(_request(_results(first)))
    assert second.text == "Done."
    assert [block["type"] for block in fake.sent[1]["messages"][1]["content"]] == [
        "thinking",
        "text",
        "thinking",
        "text",
        "tool_use",
    ]
    assert len(fake.sent) == 2


async def test_only_thinking_after_a_rewrite_is_left_out(monkeypatch):
    """The run stays unbroken: what is kept is the oldest part or the newest."""

    fake = Claude(*([THINK, _call(name)] for name in "abcd"), [_text("Done.")])
    provider = _anthropic(fake, monkeypatch)
    history: list[ModelToolResult] = []
    for step in range(4):
        response = await provider.complete(_request(history))
        history = [*history, *_results(response)]
        if step == 2:
            history[1] = history[1].model_copy(update={"output": "[cleared]"})
    # c followed the result that was cleared; d was produced after the rewrite.
    assert fake.signatures(fake.sent[3]) == ["sig-1", "sig-2"]
    await provider.complete(_request(history))
    assert fake.signatures(fake.sent[4]) == ["sig-1", "sig-2", "sig-4"]
    assert fake.mismatched == 0


class Stale(Claude):
    """Refuses replayed thinking for a change Core cannot see."""

    def __init__(self, *answers: Any, always: bool = False) -> None:
        super().__init__(*answers)
        self.always = always

    def _check(self, payload):
        _bad, prefix, last = super()._check(payload)
        stale = "sig-1" in self.signatures(payload)
        return int(stale or self.always), prefix, last


async def test_a_refused_replay_is_sent_once_without_thinking_and_stays_so(
    monkeypatch,
):
    logged = []
    monkeypatch.setattr(
        providers, "record_diagnostic", lambda *a, **k: logged.append((a[0], a[2]))
    )
    # The step after the refusal thinks no more, so nothing but the record of
    # the choice keeps the old thinking out.
    fake = Stale([THINK, _call("a")], [_call("b")], [THINK, _text("Done.")])
    provider = _anthropic(fake, monkeypatch)
    history = _results(await provider.complete(_request([])))
    history += _results(await provider.complete(_request(history)))
    answer = await provider.complete(_request(history))
    assert answer.text == "Done."
    assert [len(fake.signatures(payload)) for payload in fake.sent] == [0, 1, 0, 0]
    assert ("warning", "providers.thinking.binding_refused") in logged


async def test_a_second_refusal_is_an_error(monkeypatch):
    fake = Stale([THINK, _call("a")], [THINK, _call("b")])
    provider = _anthropic(fake, monkeypatch)
    history = _results(await provider.complete(_request([])))
    fake.always = True
    with pytest.raises(ProviderError, match="bound to a different conversation"):
        await provider.complete(_request(history))
    assert len(fake.sent) == 3
    # The same words with no thinking to take out are not resent at all.
    with pytest.raises(ProviderError, match="bound to a different conversation"):
        await provider.complete(_request([]))
    assert len(fake.sent) == 4


async def test_bedrock_keeps_order_drops_stale_thinking_and_recovers(monkeypatch):
    sent: list[dict[str, Any]] = []
    refusals: list[bool] = []
    signed = iter(range(1, 9))

    class Runtime:
        def converse(self, **kwargs: Any) -> dict[str, Any]:
            sent.append(copy.deepcopy(kwargs))
            if refusals and refusals.pop():
                raise ClientError(
                    {"Error": {"Code": "ValidationException", "Message": REFUSAL}},
                    "Converse",
                )
            number = next(signed)
            return {
                "ResponseMetadata": {"RequestId": f"r{number}"},
                "output": {
                    "message": {
                        "content": [
                            _reasoning(f"s{number}a"),
                            {"text": "Look."},
                            {"reasoningContent": {"redactedContent": b"r%d" % number}},
                            {
                                "toolUse": {
                                    "toolUseId": f"c{number}",
                                    "name": "run",
                                    "input": {},
                                }
                            },
                        ]
                    }
                },
                "stopReason": "tool_use",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
            }

    def _reasoning(signature: str) -> dict[str, Any]:
        return {
            "reasoningContent": {"reasoningText": {"text": "", "signature": signature}}
        }

    def thinking(payload: dict[str, Any]) -> int:
        return sum(
            "reasoningContent" in block
            for message in payload["messages"]
            for block in message["content"]
        )

    monkeypatch.setattr(providers.boto3, "client", lambda *a, **k: Runtime())
    provider = BedrockProvider(
        ProviderConfig(
            id="bedrock",
            kind=ProviderKind.BEDROCK,
            base_url="https://bedrock.invalid",
            default_model="global.anthropic.claude-opus-5-6",
            options={"region": "us-east-1", "retry_backoff_seconds": 0},
            capabilities=ModelCapabilities(streaming=True, tools=True),
        )
    )
    first = _results(await provider.complete(_request([])))
    closing = _request(
        first, closing_instructions="Answer now.", tool_choice=ToolChoice.NONE
    )
    await provider.complete(closing)
    assert [next(iter(b)) for b in sent[1]["messages"][1]["content"]] == [
        "reasoningContent",
        "text",
        "reasoningContent",
        "toolUse",
    ]
    assert sent[1]["messages"][1]["content"][2] == {
        "reasoningContent": {"redactedContent": b"r1"}
    }
    # Roles alternate, so the closing words share the results' message.
    assert [next(iter(b)) for b in sent[1]["messages"][2]["content"]][0] == "toolResult"
    assert {"text": "Answer now."} in sent[1]["messages"][2]["content"]
    # Other instructions: the thinking bound to the first ones stays home.
    await provider.complete(_request(first, instructions="Other."))
    assert thinking(sent[2]) == 0
    refusals.append(True)
    recovered = await provider.complete(_request(first))
    assert [thinking(payload) for payload in sent[3:]] == [2, 0]
    await provider.complete(_request([*first, *_results(recovered)]))
    assert thinking(sent[5]) == 2


@pytest.mark.parametrize("streamed", [True, False], ids=["stream", "complete"])
async def test_openrouter_recovers_from_a_relayed_refusal(monkeypatch, streamed):
    sent: list[dict[str, Any]] = []

    def details(payload: dict[str, Any]) -> int:
        return sum("reasoning_details" in message for message in payload["messages"])

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        sent.append(payload)
        if len(sent) == 2:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "message": "Provider returned error",
                        "metadata": {
                            "raw": json.dumps({"error": {"message": REFUSAL}})
                        },
                    }
                },
            )
        number = len(sent)
        message = {
            "role": "assistant",
            "content": "",
            "reasoning_details": [
                {
                    "type": "reasoning.text",
                    "text": "",
                    "signature": f"s{number}",
                    "format": "anthropic-claude-v1",
                }
            ],
            "tool_calls": [
                {
                    "index": 0,
                    "id": f"c{number}",
                    "type": "function",
                    "function": {"name": "run", "arguments": "{}"},
                }
            ],
        }
        body = {"id": f"g{number}", "model": payload["model"]}
        if payload.get("stream"):
            frames = [
                {**body, "choices": [{"delta": message, "finish_reason": None}]},
                {**body, "choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            ]
            text = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
            return httpx.Response(
                200,
                text=text + "data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                **body,
                "choices": [{"message": message, "finish_reason": "tool_calls"}],
            },
        )

    monkeypatch.setenv("FAKE_KEY", "x")
    provider = OpenAICompatibleProvider(
        ProviderConfig(
            id="router",
            kind=ProviderKind.OPENAI_COMPATIBLE,
            flavor=ProviderFlavor.OPENROUTER,
            base_url="https://router.invalid",
            default_model="anthropic/claude-opus-5.6",
            api_key_env="FAKE_KEY",
            capabilities=ModelCapabilities(streaming=True, tools=True),
        ),
        transport=httpx.MockTransport(handler),
    )

    async def ask(request: ModelRequest) -> Any:
        if not streamed:
            return await provider.complete(request)
        events = [event async for event in provider.stream(request)]
        assert events[-1].response is not None, events[-1].error
        return events[-1].response

    first = _results(await ask(_request([])))
    second = _results(await ask(_request(first)))
    assert [details(payload) for payload in sent] == [0, 1, 0]
    # The new thinking goes back; what was refused does not.
    await ask(_request([*first, *second]))
    assert details(sent[3]) == 1
    # A changed system text leaves it out before the route has to refuse it.
    await ask(_request([*first, *second], instructions="Other."))
    assert details(sent[4]) == 0
    await ask(_request([*first, *second], closing_instructions="Answer now."))
    assert details(sent[5]) == 1
    assert sent[5]["messages"][-1]["role"] == "user"
    assert "Answer now." in json.dumps(sent[5]["messages"][-1])


@pytest.mark.parametrize("model", ["google/gemini-3-pro", "anthropic/claude-opus-5.6"])
@pytest.mark.parametrize(
    "details", [[], [{"type": "reasoning.text", "text": "unsigned"}]]
)
def test_openrouter_gets_an_empty_details_list_back(monkeypatch, model, details):
    monkeypatch.setenv("FAKE_KEY", "x")
    provider = OpenAICompatibleProvider(
        ProviderConfig(
            id="router",
            kind=ProviderKind.OPENAI_COMPATIBLE,
            flavor=ProviderFlavor.OPENROUTER,
            base_url="https://router.invalid",
            default_model=model,
            api_key_env="FAKE_KEY",
            capabilities=ModelCapabilities(streaming=True, tools=True),
        )
    )
    state = {"provider_id": "router", "model": model, "reasoning_details": details}
    result = ModelToolResult(
        call_id="1",
        name="run",
        arguments={},
        output="ok",
        response_group="r1",
        reasoning_state=state,
    )
    payload, _ = provider._bound_payload(_request([result]), model)
    (replayed,) = [m for m in payload["messages"] if m.get("tool_calls")]
    assert replayed["reasoning_details"] == []


def test_a_latest_alias_follows_the_rules_of_the_newest_release():
    assert providers.thinks_with_bound_prefix("~anthropic/claude-opus-latest")
    assert providers._claude_rejects_sampling("anthropic/claude-haiku-latest")
    assert not providers.thinks_with_bound_prefix("claude-3-7-sonnet-latest")


@pytest.mark.parametrize(
    "error",
    [
        {"code": 402, "message": "Insufficient credits"},
        {"type": "billing_error", "message": "Check your payment details."},
    ],
)
def test_spent_credit_inside_a_200_is_quota(error):
    failure = providers._stream_error_frame({"error": error})
    assert isinstance(failure, providers.ProviderQuotaError)
