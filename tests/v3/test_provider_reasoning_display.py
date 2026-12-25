"""Each adapter reports its thinking-token count and what kind of thought it read.

``ModelUsage.reasoning_tokens`` is the part of ``output_tokens`` the model
spent thinking. ``ModelResponse.reasoning_visibility`` says whether
``reasoning`` holds a vendor summary, raw thought, or nothing readable though
the model reasoned.
"""

from tests.v3.async_test_support import anyio_backend as anyio_backend

import json
from typing import Any

import httpx
import pytest

from nebula.v3 import providers
from nebula.v3.providers import (
    AnthropicProvider,
    BedrockProvider,
    GeminiProvider,
    ModelCapabilities,
    ModelMessage,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    OpenAICompatibleProvider,
    OpenAIResponsesProvider,
    ProviderConfig,
    ProviderFlavor,
    ProviderHealth,
    ProviderKind,
    StreamEventType,
    _anthropic_usage,
    _openai_usage,
    _responses_usage,
    usage_cost_usd,
)

pytestmark = pytest.mark.anyio

KEY_ENV = "NEBULA_REASONING_DISPLAY_TEST_KEY"
REQUEST = ModelRequest(messages=[ModelMessage(role="user", content="Hi.")])


@pytest.fixture(autouse=True)
def _api_key(monkeypatch):
    monkeypatch.setenv(KEY_ENV, "secret")


def _config(kind: ProviderKind, flavor: ProviderFlavor, model: str) -> ProviderConfig:
    return ProviderConfig(
        id="provider",
        kind=kind,
        flavor=flavor,
        base_url="https://provider.invalid",
        default_model=model,
        model_allowlist=[model],
        api_key_env=KEY_ENV,
        capabilities=ModelCapabilities(streaming=True, tools=True, strict_tools=True),
    )


def _transport(reply: dict[str, Any] | httpx.Response) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        del request
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    return httpx.MockTransport(handle)


# Usage parsers


def test_chat_completions_usage_reads_completion_reasoning_tokens():
    usage = _openai_usage(
        {
            "prompt_tokens": 10,
            "completion_tokens": 40,
            "total_tokens": 50,
            "completion_tokens_details": {"reasoning_tokens": 30},
        }
    )
    assert (usage.output_tokens, usage.total_tokens, usage.reasoning_tokens) == (
        40,
        50,
        30,
    )
    assert _openai_usage({"prompt_tokens": 1}).reasoning_tokens == 0
    assert (
        _openai_usage(
            {"completion_tokens_details": {"reasoning_tokens": None}}
        ).reasoning_tokens
        == 0
    )


def test_responses_usage_reads_output_reasoning_tokens():
    usage = _responses_usage(
        {
            "input_tokens": 5,
            "output_tokens": 20,
            "output_tokens_details": {"reasoning_tokens": 12},
        }
    )
    assert (usage.total_tokens, usage.reasoning_tokens) == (25, 12)


def test_anthropic_usage_reads_thinking_tokens_when_present():
    usage = _anthropic_usage(
        {
            "input_tokens": 3,
            "output_tokens": 9,
            "output_tokens_details": {"thinking_tokens": 4},
        }
    )
    assert (usage.total_tokens, usage.reasoning_tokens) == (12, 4)
    assert _anthropic_usage({"input_tokens": 3}).reasoning_tokens == 0


# OpenAI-compatible / OpenRouter / DeepSeek


def _completion(message: dict[str, Any], usage: dict[str, Any] | None = None):
    return {
        "id": "gen-1",
        "model": "model-a",
        "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        "usage": usage
        or {"prompt_tokens": 2, "completion_tokens": 8, "total_tokens": 10},
    }


async def _complete_openai(
    message: dict[str, Any],
    *,
    flavor: ProviderFlavor = ProviderFlavor.OPENROUTER,
    usage: dict[str, Any] | None = None,
) -> ModelResponse:
    provider = OpenAICompatibleProvider(
        _config(ProviderKind.OPENAI_COMPATIBLE, flavor, "model-a"),
        transport=_transport(_completion(message, usage)),
    )
    return await provider.complete(REQUEST)


@pytest.mark.parametrize(
    ("message", "visibility"),
    [
        ({"role": "assistant", "content": "Done."}, None),
        (
            {
                "role": "assistant",
                "content": "Done.",
                "reasoning_content": "Raw thought.",
            },
            "raw",
        ),
        (
            {
                "role": "assistant",
                "content": "Done.",
                "reasoning": "A summary.",
                "reasoning_details": [
                    {"type": "reasoning.summary", "summary": "A summary."}
                ],
            },
            "summary",
        ),
        (
            {
                "role": "assistant",
                "content": "Done.",
                "reasoning": "Raw.",
                "reasoning_details": [{"type": "reasoning.text", "text": "Raw."}],
            },
            "raw",
        ),
        (
            {
                "role": "assistant",
                "content": "Done.",
                "reasoning_details": [
                    {"type": "reasoning.summary", "summary": "S."},
                    {"type": "reasoning.text", "text": "R."},
                ],
            },
            "raw",
        ),
        (
            {
                "role": "assistant",
                "content": "Done.",
                "reasoning_details": [{"type": "reasoning.encrypted", "data": "ENC"}],
            },
            "hidden",
        ),
        (
            {"role": "assistant", "content": "<think>Inline.</think>Done."},
            "raw",
        ),
    ],
)
async def test_chat_completions_visibility(message, visibility):
    response = await _complete_openai(message)
    assert response.reasoning_visibility == visibility


async def test_chat_completions_tokens_without_text_are_hidden():
    response = await _complete_openai(
        {"role": "assistant", "content": "Done."},
        flavor=ProviderFlavor.DEEPSEEK,
        usage={
            "prompt_tokens": 2,
            "completion_tokens": 8,
            "total_tokens": 10,
            "completion_tokens_details": {"reasoning_tokens": 6},
        },
    )
    assert response.usage.reasoning_tokens == 6
    assert response.usage.output_tokens == 8
    assert response.reasoning_visibility == "hidden"


async def _stream_openai(
    deltas: list[dict[str, Any]], usage: dict[str, Any] | None = None
) -> ModelResponse:
    frames: list[dict[str, Any]] = [
        {"id": "gen-1", "model": "model-a", "choices": [{"index": 0, "delta": delta}]}
        for delta in deltas
    ]
    frames.append(
        {
            "id": "gen-1",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
    )
    if usage is not None:
        frames.append({"id": "gen-1", "choices": [], "usage": usage})
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
    provider = OpenAICompatibleProvider(
        _config(ProviderKind.OPENAI_COMPATIBLE, ProviderFlavor.OPENROUTER, "model-a"),
        transport=_transport(
            httpx.Response(
                200,
                text=body + "data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            )
        ),
    )
    async for event in provider.stream(REQUEST):
        if event.type == StreamEventType.COMPLETED and event.response is not None:
            return event.response
    raise AssertionError("no completed response")


async def test_streamed_summary_details_and_reasoning_tokens_survive():
    response = await _stream_openai(
        [
            {
                "reasoning": "Sum",
                "reasoning_details": [{"type": "reasoning.summary", "summary": "Sum"}],
            },
            {
                "reasoning": "mary.",
                "reasoning_details": [
                    {"type": "reasoning.summary", "summary": "mary."}
                ],
            },
            {"content": "Done."},
        ],
        usage={
            "prompt_tokens": 2,
            "completion_tokens": 9,
            "total_tokens": 11,
            "completion_tokens_details": {"reasoning_tokens": 5},
        },
    )
    assert response.reasoning == "Summary."
    assert response.reasoning_visibility == "summary"
    assert (response.usage.reasoning_tokens, response.usage.total_tokens) == (5, 11)


async def test_streamed_deepseek_reasoning_content_is_raw():
    response = await _stream_openai(
        [{"reasoning_content": "Thinking."}, {"content": "Done."}]
    )
    assert response.reasoning_visibility == "raw"


async def test_streamed_inline_think_is_raw():
    response = await _stream_openai(
        [{"content": "<think>Hmm.</think>"}, {"content": "Done."}]
    )
    assert response.reasoning == "Hmm."
    assert response.reasoning_visibility == "raw"


async def test_streamed_encrypted_only_is_hidden():
    response = await _stream_openai(
        [
            {"reasoning_details": [{"type": "reasoning.encrypted", "data": "ENC"}]},
            {"content": "Done."},
        ]
    )
    assert response.reasoning == ""
    assert response.reasoning_visibility == "hidden"


async def test_streamed_reply_without_reasoning_has_no_visibility():
    response = await _stream_openai([{"content": "Done."}])
    assert response.reasoning_visibility is None


# OpenAI Responses


async def _responses(output: list[dict[str, Any]], usage: dict[str, Any]):
    provider = OpenAIResponsesProvider(
        _config(ProviderKind.OPENAI_RESPONSES, ProviderFlavor.OPENAI, "gpt-5"),
        transport=_transport(
            {
                "id": "resp-1",
                "model": "gpt-5",
                "status": "completed",
                "output": output,
                "usage": usage,
            }
        ),
    )
    return await provider.complete(REQUEST)


ANSWER_ITEM = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "Done."}],
}
RESPONSES_USAGE = {
    "input_tokens": 4,
    "output_tokens": 30,
    "total_tokens": 34,
    "output_tokens_details": {"reasoning_tokens": 20},
}


async def test_responses_summary_is_summary_and_tokens_are_read():
    response = await _responses(
        [
            {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [{"type": "summary_text", "text": "Plan."}],
                "encrypted_content": "ENC",
            },
            ANSWER_ITEM,
        ],
        RESPONSES_USAGE,
    )
    assert response.reasoning == "Plan."
    assert response.reasoning_visibility == "summary"
    assert response.usage.reasoning_tokens == 20


async def test_responses_reasoning_without_summary_is_hidden_despite_commentary():
    commentary = {
        "type": "message",
        "role": "assistant",
        "phase": "commentary",
        "content": [{"type": "output_text", "text": "Looking now."}],
    }
    response = await _responses(
        [
            {"type": "reasoning", "id": "rs_1", "summary": []},
            commentary,
            ANSWER_ITEM,
        ],
        RESPONSES_USAGE,
    )
    # Commentary still reads as reasoning; it does not make a summary.
    assert response.reasoning == "Looking now."
    assert response.reasoning_visibility == "hidden"


async def test_responses_without_reasoning_has_no_visibility():
    response = await _responses(
        [ANSWER_ITEM], {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7}
    )
    assert response.reasoning_visibility is None
    assert response.usage.reasoning_tokens == 0


# Anthropic


async def _anthropic(content: list[dict[str, Any]], model: str = "claude-sonnet-4-5"):
    provider = AnthropicProvider(
        _config(ProviderKind.ANTHROPIC, ProviderFlavor.ANTHROPIC, model),
        transport=_transport(
            {
                "id": "msg-1",
                "model": model,
                "content": content,
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 3, "output_tokens": 9},
            }
        ),
    )
    return await provider.complete(REQUEST)


TEXT_BLOCK = {"type": "text", "text": "Done."}


async def test_anthropic_thinking_is_summary_on_claude_4():
    response = await _anthropic(
        [{"type": "thinking", "thinking": "Sum.", "signature": "s"}, TEXT_BLOCK]
    )
    assert response.reasoning_visibility == "summary"


async def test_anthropic_thinking_is_raw_on_claude_3_7():
    response = await _anthropic(
        [{"type": "thinking", "thinking": "Full.", "signature": "s"}, TEXT_BLOCK],
        model="claude-3-7-sonnet-20250219",
    )
    assert response.reasoning_visibility == "raw"


@pytest.mark.parametrize(
    "block",
    [
        {"type": "redacted_thinking", "data": "ENC"},
        {"type": "thinking", "thinking": "", "signature": "s"},
    ],
)
async def test_anthropic_redacted_or_omitted_thinking_is_hidden(block):
    response = await _anthropic([block, TEXT_BLOCK])
    assert response.reasoning == ""
    assert response.reasoning_visibility == "hidden"


async def test_anthropic_without_thinking_has_no_visibility():
    response = await _anthropic([TEXT_BLOCK])
    assert response.reasoning_visibility is None


# Gemini


async def _gemini(parts: list[dict[str, Any]], usage: dict[str, Any] | None = None):
    model = "gemini-2.5-pro"
    provider = GeminiProvider(
        _config(ProviderKind.GEMINI, ProviderFlavor.GEMINI, model),
        transport=_transport(
            {
                "responseId": "r-1",
                "candidates": [
                    {
                        "content": {"role": "model", "parts": parts},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": usage
                or {
                    "promptTokenCount": 2,
                    "candidatesTokenCount": 3,
                    "totalTokenCount": 5,
                },
            }
        ),
    )
    return await provider.complete(REQUEST)


async def test_gemini_thought_parts_are_summary_and_thought_tokens_are_read():
    response = await _gemini(
        [{"text": "Considering.", "thought": True}, {"text": "Done."}],
        {
            "promptTokenCount": 2,
            "candidatesTokenCount": 3,
            "thoughtsTokenCount": 7,
            "totalTokenCount": 12,
        },
    )
    assert response.reasoning_visibility == "summary"
    assert response.usage.reasoning_tokens == 7
    # Thinking is billed as output, on top of the candidates' tokens.
    assert response.usage.output_tokens == 10
    assert response.usage.total_tokens == 12
    config = _config(ProviderKind.GEMINI, ProviderFlavor.GEMINI, "gemini-2.5-pro")
    config.options = {"input_cost_per_million": 1.0, "output_cost_per_million": 10.0}
    assert usage_cost_usd(config, None, response.usage) == pytest.approx(102e-6)


async def test_gemini_signature_without_thought_text_is_hidden():
    response = await _gemini([{"text": "Done.", "thoughtSignature": "SIG"}])
    assert response.reasoning_visibility == "hidden"


async def test_gemini_without_thoughts_has_no_visibility():
    response = await _gemini([{"text": "Done."}])
    assert response.reasoning_visibility is None


# Bedrock


async def _bedrock(monkeypatch, model: str, content: list[dict[str, Any]]):
    reply = {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 2, "outputTokens": 1, "totalTokens": 3},
    }

    class Client:
        def converse(self, **kwargs):
            del kwargs
            return reply

    monkeypatch.setattr(providers.boto3, "client", lambda *args, **kwargs: Client())
    provider = BedrockProvider(
        _config(ProviderKind.BEDROCK, ProviderFlavor.BEDROCK, model)
    )
    return await provider.complete(REQUEST)


REASONING_TEXT = {"reasoningContent": {"reasoningText": {"text": "Thinking."}}}


async def test_bedrock_reasoning_text_is_raw_on_other_models(monkeypatch):
    response = await _bedrock(
        monkeypatch, "deepseek.r1-v1:0", [REASONING_TEXT, {"text": "Done."}]
    )
    assert response.reasoning_visibility == "raw"
    assert response.usage.reasoning_tokens == 0


async def test_bedrock_claude_reasoning_is_summary(monkeypatch):
    response = await _bedrock(
        monkeypatch,
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        [REASONING_TEXT, {"text": "Done."}],
    )
    assert response.reasoning_visibility == "summary"


async def test_bedrock_redacted_reasoning_is_hidden(monkeypatch):
    response = await _bedrock(
        monkeypatch,
        "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
        [{"reasoningContent": {"redactedContent": "RU5D"}}, {"text": "Done."}],
    )
    assert response.reasoning_visibility == "hidden"


# The base stream fallback


async def test_stream_fallback_passes_visibility_and_tokens_through():
    class Fixed(ModelProvider):
        async def complete(self, request: ModelRequest) -> ModelResponse:
            del request
            return ModelResponse(
                provider_id="provider",
                model="model-a",
                text="Done.",
                reasoning="Sum.",
                reasoning_visibility="summary",
                usage=ModelUsage(output_tokens=5, total_tokens=6, reasoning_tokens=3),
            )

        async def health(self) -> ProviderHealth:
            return ProviderHealth(provider_id="provider", healthy=True)

    provider = Fixed(
        _config(ProviderKind.OPENAI_COMPATIBLE, ProviderFlavor.VLLM, "model-a")
    )
    final = [event async for event in provider.stream(REQUEST)][-1]
    assert final.type == StreamEventType.COMPLETED
    assert final.response is not None
    assert final.response.reasoning_visibility == "summary"
    assert final.response.usage.reasoning_tokens == 3
    dumped = final.model_dump()["response"]
    assert dumped["reasoning_visibility"] == "summary"
    assert dumped["usage"]["reasoning_tokens"] == 3
