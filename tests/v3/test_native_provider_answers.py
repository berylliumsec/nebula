"""What the Anthropic, Gemini and Bedrock routes send, and odd answers they give."""

from __future__ import annotations

import base64
import io
import json
from typing import Any

import httpx
import pytest
from PIL import Image

import nebula.v3.providers as providers
from nebula.v3.artifacts import ArtifactStore
from nebula.v3.chat import ChatRequestMessage, resolve_chat_model_content
from nebula.v3.chat_media import MAX_MODEL_IMAGE_EDGE
from nebula.v3.domain import ChatRole, Engagement
from nebula.v3.providers import (
    AnthropicProvider,
    BedrockProvider,
    GeminiProvider,
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ProviderConfig,
    ProviderError,
    ProviderKind,
    ProviderMalformedToolCallError,
    ProviderOverloadedError,
    ProviderQuotaError,
    ProviderRefusalError,
    ProviderResponseError,
    ToolDefinition,
)
from nebula.v3.storage import NebulaStore
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

CLAUDE_OK = {
    "id": "m",
    "model": "claude",
    "content": [{"type": "text", "text": "fine"}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 1, "output_tokens": 1},
}
GEMINI_OK = {
    "candidates": [{"content": {"parts": [{"text": "fine"}]}, "finishReason": "STOP"}],
    "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
}


def _provider(cls: Any, kind: ProviderKind, handler: Any, monkeypatch, model: str):
    monkeypatch.setenv("FAKE_KEY", "x")
    return cls(
        ProviderConfig(
            id="fake",
            kind=kind,
            base_url="https://fake.invalid",
            default_model=model,
            api_key_env="FAKE_KEY",
            options={"retry_backoff_seconds": 0, "region": "us-east-1"},
            capabilities=ModelCapabilities(streaming=True, tools=True, vision=True),
        ),
        **({} if handler is None else {"transport": httpx.MockTransport(handler)}),
    )


def _ask(**update: Any) -> ModelRequest:
    return ModelRequest(
        messages=[ModelMessage(role="user", content="hi")], max_output_tokens=4_000
    ).model_copy(update=update)


def _replies(*answers: Any):
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        answer = answers[min(len(sent), len(answers)) - 1]
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, tuple):
            return httpx.Response(answer[0], json=answer[1])
        return httpx.Response(200, json=answer)

    return handler, sent


@pytest.mark.parametrize(
    ("model", "takes_it"),
    [
        ("claude-haiku-5-5", False),
        ("global.anthropic.claude-haiku-5-5", False),
        ("claude-haiku-6", False),
        ("claude-sonnet-5-6", False),
        ("claude-haiku-4-5-20251001", True),
        ("claude-opus-4-6", True),
    ],
)
async def test_newer_claude_is_sent_no_sampling_or_thinking_budget(
    monkeypatch, model, takes_it
):
    handler, sent = _replies(CLAUDE_OK)
    provider = _provider(
        AnthropicProvider, ProviderKind.ANTHROPIC, handler, monkeypatch, model
    )
    await provider.complete(_ask(temperature=0))
    await provider.complete(_ask(reasoning_effort="medium"))
    converse: list[dict[str, Any]] = []

    class Runtime:
        def converse(self, **kwargs: Any) -> dict[str, Any]:
            converse.append(kwargs)
            return {
                "output": {"message": {"content": [{"text": "fine"}]}},
                "stopReason": "end_turn",
            }

    monkeypatch.setattr(providers.boto3, "client", lambda *a, **k: Runtime())
    bedrock = _provider(BedrockProvider, ProviderKind.BEDROCK, None, monkeypatch, model)
    await bedrock.complete(_ask(temperature=0))
    assert ("temperature" in sent[0]) is takes_it
    assert ("temperature" in converse[0]["inferenceConfig"]) is takes_it
    if not takes_it:
        assert sent[1]["thinking"]["type"] == "adaptive"
        assert sent[1]["output_config"] == {"effort": "medium"}
    for payload in sent:
        assert not {"top_p", "top_k"} & payload.keys()
        assert payload["messages"][-1]["role"] == "user"


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (
            429,
            {
                "type": "rate_limit_error",
                "message": "Monthly spend limit reached.",
                "details": {"error_code": "enforced_spend_limit_reached"},
            },
        ),
        (402, {"type": "billing_error", "message": "Check your payment details."}),
    ],
)
async def test_a_spent_account_is_quota_and_is_not_retried(monkeypatch, status, error):
    handler, sent = _replies((status, {"type": "error", "error": error}))
    provider = _provider(
        AnthropicProvider, ProviderKind.ANTHROPIC, handler, monkeypatch, "claude-opus-5"
    )
    with pytest.raises(ProviderQuotaError, match=error["message"]):
        await provider.complete(_ask())
    assert len(sent) == 1


CUT = httpx.Response(
    200,
    text='{"id": "m", "content": [{"ty',
    headers={"content-type": "application/json"},
)
OVERLOADED = {"type": "error", "error": {"type": "overloaded_error", "message": "Busy"}}


@pytest.mark.parametrize(
    ("kind", "bad", "words"),
    [
        ("claude", {**CLAUDE_OK, "content": None}, "without its content"),
        ("claude", CUT, "cut off"),
        ("claude", OVERLOADED, "Busy"),
        ("claude", ["odd"], "not a JSON object"),
        ("gemini", CUT, "cut off"),
        ("gemini", ["odd"], "not a JSON object"),
        ("gemini", [{"error": {"code": 503, "message": "Busy"}}], "Busy"),
        ("gemini", {"candidates": [{"finishReason": "OTHER"}]}, "OTHER"),
    ],
)
async def test_an_unusable_answer_is_asked_for_again(monkeypatch, kind, bad, words):
    cls, vendor, model, good = {
        "claude": (
            AnthropicProvider,
            ProviderKind.ANTHROPIC,
            "claude-opus-5",
            CLAUDE_OK,
        ),
        "gemini": (GeminiProvider, ProviderKind.GEMINI, "gemini-3-pro", GEMINI_OK),
    }[kind]
    handler, sent = _replies(bad, good)
    provider = _provider(cls, vendor, handler, monkeypatch, model)
    assert (await provider.complete(_ask())).text == "fine"
    assert len(sent) == 2
    handler, sent = _replies(bad)
    provider = _provider(cls, vendor, handler, monkeypatch, model)
    with pytest.raises(ProviderOverloadedError, match=words):
        await provider.complete(_ask())


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (
            httpx.Response(200, html="<html>Sign in</html>"),
            ProviderResponseError,
        ),
        (
            {"candidates": [{"content": None, "finishReason": "IMAGE_SAFETY"}]},
            ProviderRefusalError,
        ),
        (
            {"candidates": [{"finishReason": "TOO_MANY_TOOL_CALLS"}]},
            ProviderMalformedToolCallError,
        ),
        (
            {"candidates": [{"finishReason": "MISSING_THOUGHT_SIGNATURE"}]},
            ProviderResponseError,
        ),
        (
            (429, [{"error": {"code": 429, "message": "Slow down, tester."}}]),
            ProviderOverloadedError,
        ),
    ],
)
async def test_gemini_failures_keep_their_reason(monkeypatch, body, error):
    handler, _sent = _replies(body)
    provider = _provider(
        GeminiProvider, ProviderKind.GEMINI, handler, monkeypatch, "gemini-3-pro"
    )
    tool = ToolDefinition(
        name="run", description="d", input_schema={"type": "object"}, strict=False
    )
    with pytest.raises(error) as caught:
        await provider.complete(_ask(tools=[tool]))
    assert isinstance(caught.value, ProviderError)
    if isinstance(body, tuple):
        assert "Slow down, tester." in str(caught.value)


async def test_gemini_nulls_do_not_cost_the_answer(monkeypatch):
    answer = {
        "candidates": [
            {
                "content": {"parts": [{"text": None}, {"text": "fine"}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {"promptTokenCount": None, "totalTokenCount": None},
    }
    handler, _ = _replies(answer, {"candidates": [{"content": {"parts": None}}]})
    provider = _provider(
        GeminiProvider, ProviderKind.GEMINI, handler, monkeypatch, "gemini-3-pro"
    )
    assert (await provider.complete(_ask())).text == "fine"
    assert (await provider.complete(_ask())).text == ""


async def test_an_older_large_preview_is_sent_scaled(tmp_path):
    """A preview stored at full size: another provider took it, Claude cannot."""

    page = io.BytesIO()
    Image.new("RGB", (1200, 12000), "white").save(page, format="JPEG")
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    await store.create(Engagement(id="project", name="Images"))
    original = await store.create(
        artifacts.put_bytes(
            page.getvalue(),
            engagement_id="project",
            filename="page.jpg",
            media_type="image/jpeg",
            source="chat-upload",
            metadata={"chat_image_original": True},
        )
    )
    preview = await store.create(
        artifacts.put_bytes(
            page.getvalue(),
            engagement_id="project",
            filename="preview.jpg",
            media_type="image/jpeg",
            source="chat-image-preview",
            parent_artifact_id=original.id,
            metadata={"chat_image_preview": True, "metadata_stripped": True},
        )
    )
    message = ChatRequestMessage.model_validate(
        {
            "role": ChatRole.USER,
            "content": "Look.",
            "content_blocks": [
                {
                    "type": "image",
                    "artifact_id": original.id,
                    "media_type": "image/jpeg",
                    "alt": "page",
                    "metadata": {"preview_artifact_id": preview.id},
                }
            ],
        }
    )
    parts = await resolve_chat_model_content(store, artifacts, message, "project")
    assert isinstance(parts, list)
    with Image.open(io.BytesIO(base64.b64decode(parts[1]["data"]))) as sent:
        assert max(sent.size) == MAX_MODEL_IMAGE_EDGE
    # What the operator uploaded is untouched.
    assert artifacts.read(original) == page.getvalue()
