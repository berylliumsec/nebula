"""GLM and DeepSeek native tool markup, and inline ``<think>`` reasoning.

A serving runtime that does not run a model's tool or reasoning parser
leaves the model's own markup in the Chat Completions ``content`` field:
vLLM and SGLang skip tool parsing for a request that declares no tools, and
local runtimes without a reasoning parser keep ``<think>`` in the reply.
Each shape is exercised whole (``complete``) and streamed (``stream``),
through the real OpenAI-compatible adapter and chat's answer checks.
"""

from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import json
from typing import Any

import httpx
import pytest

from nebula.v3.chat import (
    _final_answer_problem,
    _is_routing_answer,
    _operator_answer_text,
    _StreamedAnswer,
)
from nebula.v3 import tool_markup
from nebula.v3.domain import ChatTurn, ChatTurnStatus
from nebula.v3.providers import (
    ModelCapabilities,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    OpenAICompatibleProvider,
    ProviderConfig,
    ProviderFlavor,
    ProviderKind,
    StreamEventType,
    ToolCall,
    ToolDefinition,
    _adapter_response,
)
from tests.v3.test_chat_tool_loop import RecordingBroker, _prepared, _response

GLM = "z-ai/glm-5.3-flash"
DEEPSEEK = "deepseek/deepseek-v4.1-flash"
MODES = pytest.mark.parametrize("streamed", [False, True], ids=["complete", "stream"])


def _provider(model: str, response: httpx.Response) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        ProviderConfig(
            id="upstream",
            kind=ProviderKind.OPENAI_COMPATIBLE,
            flavor=ProviderFlavor.CUSTOM,
            base_url="https://provider.invalid/v1",
            default_model=model,
            capabilities=ModelCapabilities(
                tools=True, streaming=True, strict_tools=True
            ),
            options={"retry_backoff_seconds": 0},
        ),
        transport=httpx.MockTransport(lambda _request: response),
    )


def _wire_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "call_1",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


async def _collect(events: Any) -> list[ModelStreamEvent]:
    return [event async for event in events]


async def _reply(
    model: str,
    content: list[str],
    *,
    streamed: bool,
    reasoning: str = "",
    tool_call: dict[str, Any] | None = None,
    finish: str = "stop",
    tools: list[ToolDefinition] | None = None,
) -> tuple[ModelResponse, list[ModelStreamEvent]]:
    """What the adapter makes of one reply, whole or streamed in these pieces."""

    if streamed:
        frames: list[dict[str, Any]] = []
        if reasoning:
            frames.append({"choices": [{"delta": {"reasoning_content": reasoning}}]})
        frames.extend({"choices": [{"delta": {"content": piece}}]} for piece in content)
        if tool_call is not None:
            frames.append(
                {"choices": [{"delta": {"tool_calls": [{"index": 0, **tool_call}]}}]}
            )
        frames.append({"choices": [{"delta": {}, "finish_reason": finish}]})
        body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
        wire = httpx.Response(
            200,
            text=body + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )
    else:
        message: dict[str, Any] = {"role": "assistant", "content": "".join(content)}
        if reasoning:
            message["reasoning_content"] = reasoning
        if tool_call is not None:
            message["tool_calls"] = [tool_call]
        wire = httpx.Response(
            200,
            json={
                "id": "gen-1",
                "model": model,
                "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            },
        )
    provider = _provider(model, wire)
    request = ModelRequest(
        messages=[ModelMessage(role="user", content="value?")], tools=tools or []
    )
    if not streamed:
        return (await provider.complete(request)), []
    events = await _collect(provider.stream(request))
    assert events[-1].type == StreamEventType.COMPLETED, events[-1]
    assert events[-1].response is not None
    return events[-1].response, events


def _deltas(events: list[ModelStreamEvent], kind: StreamEventType) -> list[str]:
    return [event.delta or "" for event in events if event.type == kind]


def _calls(response: ModelResponse) -> list[tuple[str, dict[str, Any]]]:
    return [(call.name, call.arguments) for call in response.tool_calls]


# GLM-4.5's template puts a newline after the name and after each element.
GLM_NEWLINE = (
    "<tool_call>safe_read\n<arg_key>value</arg_key>\n<arg_value>a</arg_value>\n"
    "</tool_call>"
)
# GLM-4.7 and 5.x write the same call with nothing between the elements.
GLM_COMPACT = (
    "<tool_call>safe_read<arg_key>value</arg_key><arg_value>a</arg_value></tool_call>"
)
# DeepSeek V3 and R1: a type, then the name and a fenced JSON body.
DEEPSEEK_FENCED = (
    "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>safe_read\n"
    '```json\n{"value": "a"}\n```<｜tool▁call▁end｜><｜tool▁calls▁end｜>'
)
# DeepSeek V3.1: the name, then the JSON arguments bare.
DEEPSEEK_BARE = (
    "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>safe_read<｜tool▁sep｜>"
    '{"value": "a"}<｜tool▁call▁end｜><｜tool▁calls▁end｜>'
)
NATIVE_CALLS = pytest.mark.parametrize(
    ("model", "markup"),
    [
        (GLM, GLM_NEWLINE),
        (GLM, GLM_COMPACT),
        (DEEPSEEK, DEEPSEEK_FENCED),
        (DEEPSEEK, DEEPSEEK_BARE),
        # Routes that normalize text turn the full-width pipes into ASCII.
        (DEEPSEEK, DEEPSEEK_FENCED.replace("\uff5c", "|")),
    ],
    ids=[
        "glm-newline",
        "glm-compact",
        "deepseek-fenced",
        "deepseek-bare",
        "deepseek-ascii-pipes",
    ],
)


def _pieces(text: str, size: int = 5) -> list[str]:
    return [text[index : index + size] for index in range(0, len(text), size)]


@NATIVE_CALLS
@MODES
async def test_native_tool_markup_is_recovered_as_a_tool_call(model, markup, streamed):
    response, _ = await _reply(model, _pieces(markup), streamed=streamed)

    assert _calls(response) == [("safe_read", {"value": "a"})]
    assert response.text == ""
    prefix = "glm-" if markup.startswith("<tool_call>") else "deepseek-"
    assert response.tool_calls[0].id.startswith(prefix)
    # A final answer that was only a call is a tool call, never an answer.
    assert _final_answer_problem(response) == "tool_call"


@NATIVE_CALLS
@MODES
async def test_an_answer_before_native_markup_stands_and_the_call_is_recovered(
    model, markup, streamed
):
    response, _ = await _reply(
        model, ["The value is a.", "\n\n", *_pieces(markup, 7)], streamed=streamed
    )

    assert response.text == "The value is a."
    assert _calls(response) == [("safe_read", {"value": "a"})]
    assert _final_answer_problem(response) is None


@MODES
async def test_every_native_call_in_a_reply_is_recovered_with_its_values(streamed):
    glm = (
        "<tool_call>safe_read\n<arg_key>path</arg_key>\n<arg_value>notes.md</arg_value>\n"
        "<arg_key>limit</arg_key>\n<arg_value>20</arg_value>\n"
        '<arg_key>options</arg_key>\n<arg_value>{"raw": true}</arg_value>\n</tool_call>'
        "<tool_call>list_hosts\n</tool_call>"
    )
    deepseek = (
        "<｜tool▁calls▁begin｜>"
        "<｜tool▁call▁begin｜>function<｜tool▁sep｜>safe_read\n"
        '```json\n{"path": "a.md"}\n```<｜tool▁call▁end｜>\n'
        "<｜tool▁call▁begin｜>function<｜tool▁sep｜>list_hosts\n"
        "```json\n{}\n```<｜tool▁call▁end｜>"
        "<｜tool▁calls▁end｜>"
    )

    glm_response, _ = await _reply(GLM, _pieces(glm), streamed=streamed)
    deepseek_response, _ = await _reply(DEEPSEEK, _pieces(deepseek), streamed=streamed)

    assert _calls(glm_response) == [
        ("safe_read", {"path": "notes.md", "limit": 20, "options": {"raw": True}}),
        ("list_hosts", {}),
    ]
    assert _calls(deepseek_response) == [
        ("safe_read", {"path": "a.md"}),
        ("list_hosts", {}),
    ]
    assert glm_response.text == deepseek_response.text == ""


UNREADABLE = pytest.mark.parametrize(
    ("model", "frame"),
    [
        # The same argument twice: which value wins is a guess.
        (
            GLM,
            "<tool_call>safe_read<arg_key>value</arg_key><arg_value>a</arg_value>"
            "<arg_key>value</arg_key><arg_value>b</arg_value></tool_call>",
        ),
        # Prose among the arguments is an instruction Core cannot read.
        (
            GLM,
            "<tool_call>safe_read\nthe file I mentioned\n"
            "<arg_key>value</arg_key><arg_value>a</arg_value></tool_call>",
        ),
        # Cut off by the output limit.
        (GLM, "<tool_call>safe_read\n<arg_key>value</arg_key>\n<arg_value>a"),
        # Arguments that are not a JSON object.
        (
            DEEPSEEK,
            "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>safe_read<｜tool▁sep｜>"
            "value=a<｜tool▁call▁end｜><｜tool▁calls▁end｜>",
        ),
        # A call type other than function.
        (
            DEEPSEEK,
            "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>retrieval<｜tool▁sep｜>safe_read\n"
            '```json\n{"value": "a"}\n```<｜tool▁call▁end｜><｜tool▁calls▁end｜>',
        ),
        # Cut off before the frame closed.
        (
            DEEPSEEK,
            "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>safe_read\n"
            '```json\n{"value": "a"}\n```<｜tool▁call▁end｜>',
        ),
    ],
    ids=[
        "glm-repeated-argument",
        "glm-prose-inside",
        "glm-truncated",
        "deepseek-arguments-not-json",
        "deepseek-unknown-type",
        "deepseek-truncated",
    ],
)


@UNREADABLE
@MODES
async def test_native_markup_core_cannot_read_is_quarantined_not_answered(
    model, frame, streamed
):
    response, _ = await _reply(model, _pieces(frame), streamed=streamed)

    assert response.tool_calls == []
    assert _final_answer_problem(response) == "provider_control_frame"


@UNREADABLE
@MODES
async def test_the_answer_before_unreadable_native_markup_is_all_that_is_kept(
    model, frame, streamed
):
    response, _ = await _reply(
        model, ["The value is a.", "\n\n", *_pieces(frame)], streamed=streamed
    )

    assert response.tool_calls == []
    assert _operator_answer_text(response.text) == "The value is a."
    assert _final_answer_problem(response) is None


@NATIVE_CALLS
async def test_native_markup_in_a_routing_step_runs_like_any_other_tool_call(
    tmp_path, model, markup
):
    del model
    broker = RecordingBroker()
    store, service, prepared, _provider = await _prepared(
        tmp_path,
        [
            _response(text=markup),
            _response(
                calls=[ToolCall(id="finish-1", name="finish_response", arguments={})]
            ),
            _response(text="The safe tool returned a."),
        ],
        broker,
    )

    completion = await service.complete(prepared)

    assert completion.message.content == "The safe tool returned a."
    # The broker saw an ordinary invocation with the arguments the model wrote.
    assert [(call.tool_name, call.arguments) for call in broker.calls] == [
        ("safe_read", {"value": "a"})
    ]
    assert (await store.get(ChatTurn, "turn")).status == ChatTurnStatus.COMPLETE


@UNREADABLE
async def test_final_synthesis_keeps_only_the_answer_before_unreadable_native_markup(
    tmp_path, model, frame
):
    del model
    answer = "The stored value is a."
    store, service, prepared, _provider = await _prepared(
        tmp_path,
        [
            _response(
                calls=[
                    ToolCall(id="call-1", name="safe_read", arguments={"value": "a"})
                ]
            ),
            _response(
                calls=[ToolCall(id="finish-1", name="finish_response", arguments={})]
            ),
            _response(text=f"{answer}\n\n{frame}"),
        ],
        RecordingBroker(),
    )

    async def scenario():
        return [event async for event in service.stream(prepared)]

    events = await scenario()

    visible = "".join(payload["delta"] for name, payload in events if name == "delta")
    assert visible == answer
    done = [payload for name, payload in events if name == "done"]
    assert done[-1]["message"]["content"] == answer
    serialized = json.dumps(events, ensure_ascii=False)
    assert "<tool_call>" not in serialized
    assert "tool\u2581" not in serialized
    assert (await store.get(ChatTurn, "turn")).status == ChatTurnStatus.COMPLETE


@pytest.mark.parametrize(
    "frame",
    [
        GLM_NEWLINE,
        GLM_COMPACT,
        DEEPSEEK_FENCED,
        DEEPSEEK_BARE.replace("\uff5c", "|"),
        "<tool_call>safe_read\nthe file I mentioned\n",
        '<tool_call>\n<tool_name>run_command</tool_name>\n<parameter name="command">',
        '<parameter name="tool_name">run_command</parameter>\n',
        '<parameter name="command">echo hi</parameter>\n</parameter>',
    ],
    ids=[
        "glm-newline",
        "glm-compact",
        "deepseek",
        "deepseek-ascii-pipes",
        "glm-prose",
        "xml-named",
        "xml-parameters",
        "xml-parameters-unnamed",
    ],
)
def test_a_streamed_answer_never_shows_native_markup(frame):
    for size in (1, 3, 7, 64):
        answer = _StreamedAnswer()
        shown = "".join(
            answer.push(piece) for piece in _pieces(f"The value is a.\n{frame}", size)
        )
        assert shown == "The value is a.\n", size
        assert answer.held_tail("The value is a.") == ""


@pytest.mark.parametrize(
    "text",
    [
        "GLM wraps each call in `<tool_call>` tags.",
        "Qwen writes <tool_call> and then a JSON object.",
        "A reply may close its thought with </think> before the answer.",
        "Compare a<b and c <tool_ids> here.",
        'Pass it as <parameter name="command">echo hi</parameter> in the call.',
        'The format is:\n```\n<parameter name="command">echo hi</parameter>\n```',
        "Wrap it as <run_command><command>echo hi</command></run_command>.",
    ],
)
def test_text_that_mentions_markup_is_an_answer(text):
    response = ModelResponse(provider_id="upstream", model=GLM, text=text)

    assert response.tool_calls == []
    assert _operator_answer_text(response.text) == text
    answer = _StreamedAnswer()
    shown = "".join(answer.push(piece) for piece in _pieces(text, 3))
    assert shown + answer.held_tail(text) == text


@pytest.mark.parametrize("size", [1, 3, 200])
@pytest.mark.parametrize("tag", ["think", "thinking"])
@MODES
async def test_leading_think_block_is_reasoning_not_text(tag, size, streamed):
    content = f"  <{tag}>\nplan the answer\n</{tag}>\n\nThe host has 3 open ports."
    # Tags split across pieces are the case a stream has to wait out.
    response, events = await _reply(
        "local-model", _pieces(content, size), streamed=streamed
    )

    assert response.reasoning == "plan the answer"
    assert response.text == "The host has 3 open ports."
    if streamed:
        texts = _deltas(events, StreamEventType.TEXT_DELTA)
        assert "".join(texts) == "The host has 3 open ports."
        assert "".join(_deltas(events, StreamEventType.REASONING_DELTA)).strip() == (
            "plan the answer"
        )


@MODES
async def test_a_think_block_beside_a_routing_tool_call_leaves_no_routing_prose(
    streamed,
):
    response, events = await _reply(
        "local-model",
        [
            "<think>\nThe user wants the asset. ",
            "I'll call lookup_asset.\n</think>\n\n",
        ],
        streamed=streamed,
        tool_call=_wire_call("lookup_asset", {"address": "a"}),
        finish="tool_calls",
    )

    assert response.text == ""
    assert response.reasoning == "The user wants the asset. I'll call lookup_asset."
    assert _calls(response) == [("lookup_asset", {"address": "a"})]
    assert _deltas(events, StreamEventType.TEXT_DELTA) == []


@MODES
async def test_an_unclosed_leading_think_block_is_all_reasoning(streamed):
    response, _ = await _reply(
        "local-model",
        ["<think>I should check the ", "ports first and then"],
        streamed=streamed,
        finish="length",
    )

    assert response.text == ""
    assert response.reasoning == "I should check the ports first and then"
    assert _final_answer_problem(response) == "output_limit"


@pytest.mark.parametrize(
    "model",
    [
        "deepseek/deepseek-r1",
        DEEPSEEK,
        GLM,
        "zai-org/GLM-4.5-Air",
        "qwen/qwen3-235b-a22b-thinking-2507",
    ],
)
@pytest.mark.parametrize("size", [1, 4])
@MODES
async def test_closing_only_think_is_reasoning_for_template_thinking_models(
    model, size, streamed
):
    """Their chat templates write the opening ``<think>`` into the prompt."""

    content = "The operator wants the value, I should answer briefly.\n</think>\n\nThe value is a."
    response, events = await _reply(model, _pieces(content, size), streamed=streamed)

    assert (
        response.reasoning == "The operator wants the value, I should answer briefly."
    )
    assert response.text == "The value is a."
    if streamed:
        assert "".join(_deltas(events, StreamEventType.TEXT_DELTA)) == "The value is a."


@MODES
async def test_closing_only_think_is_left_alone_for_other_models(streamed):
    content = "Close your thought with </think> and then answer."
    response, events = await _reply(
        "meta-llama/llama-3.3-70b-instruct", _pieces(content, 4), streamed=streamed
    )

    assert response.text == content
    assert response.reasoning == ""
    if streamed:
        # Nothing waits for a close that only template-thinking models write.
        assert len(_deltas(events, StreamEventType.TEXT_DELTA)) > 1


@MODES
async def test_closing_only_think_is_left_alone_when_the_route_sent_reasoning(streamed):
    """A route that parsed the thought never leaves the template's close."""

    content = "Close your thought with </think> and then answer."
    response, events = await _reply(
        DEEPSEEK,
        _pieces(content, 4),
        streamed=streamed,
        reasoning="Answer the tag question.",
    )

    assert response.text == content
    assert response.reasoning == "Answer the tag question."
    if streamed:
        assert len(_deltas(events, StreamEventType.TEXT_DELTA)) > 1


@MODES
async def test_think_tags_mentioned_in_an_answer_stay_in_it(streamed):
    content = "Models wrap thoughts as <think>…</think>; the answer follows."
    response, _ = await _reply(DEEPSEEK, _pieces(content, 4), streamed=streamed)

    assert response.text == content
    assert response.reasoning == ""


@MODES
async def test_a_think_block_then_native_markup_is_reasoning_and_a_call(streamed):
    """A route with neither parser leaks both; markup in the thought is not a call."""

    content = (
        "<think>I could write <tool_call>other<arg_key>x</arg_key>"
        "<arg_value>1</arg_value></tool_call> but safe_read fits.</think>\n"
        + GLM_COMPACT
    )
    response, events = await _reply(GLM, _pieces(content, 6), streamed=streamed)

    assert _calls(response) == [("safe_read", {"value": "a"})]
    assert response.text == ""
    assert "safe_read fits." in response.reasoning
    if streamed:
        assert not any(
            "think" in delta for delta in _deltas(events, StreamEventType.TEXT_DELTA)
        )


# XML shapes no template defines, read against the request's offered tools.
COMMAND_TOOL = ToolDefinition(
    name="ssh.run_command",
    description="Run one command.",
    input_schema={
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "timeout_ms": {"type": "integer"},
            "raw": {"type": "boolean"},
        },
        "required": ["command"],
        "additionalProperties": False,
    },
)
# A vendor cannot take the dot, so the model is shown the wire name.
COMMAND_WIRE = "ssh_run_command"
XML_NAMED = (
    f"<tool_call>\n<tool_name>{COMMAND_WIRE}</tool_name>\n"
    '<parameter name="command">echo 42</parameter>\n'
    '<parameter name="timeout_ms">60000</parameter>\n</tool_call>'
)
XML_PARAMETERS = (
    f'<parameter name="tool_name">{COMMAND_WIRE}</parameter>\n'
    '<parameter name="command">echo 42</parameter>\n'
    '<parameter name="timeout_ms">60000</parameter>\n</parameter>'
)
XML_ELEMENT = (
    f"<{COMMAND_WIRE}>\n<command>echo 42</command>\n"
    f"<timeout_ms>60000</timeout_ms>\n</{COMMAND_WIRE}>"
)
XML_CALLS = pytest.mark.parametrize(
    "markup",
    [
        XML_NAMED,
        XML_PARAMETERS,
        XML_ELEMENT,
        # The Nebula name works as well as the wire name.
        XML_ELEMENT.replace(COMMAND_WIRE, COMMAND_TOOL.name),
    ],
    ids=["named", "parameters", "element", "element-nebula-name"],
)


@XML_CALLS
@MODES
async def test_xml_tool_markup_is_recovered_against_the_offered_tools(markup, streamed):
    response, _ = await _reply(
        DEEPSEEK,
        ["Checking the value.", "\n", *_pieces(markup, 6)],
        streamed=streamed,
        tools=[COMMAND_TOOL],
    )

    # The wire name decodes to the tool, and the integer is one by schema.
    assert _calls(response) == [
        ("ssh.run_command", {"command": "echo 42", "timeout_ms": 60000})
    ]
    assert response.tool_calls[0].invalid_reason is None
    assert response.text == "Checking the value."


@XML_CALLS
async def test_xml_tool_markup_for_a_tool_not_offered_stays_text(markup):
    other = ToolDefinition(
        name="other_tool",
        description="Another tool.",
        input_schema=COMMAND_TOOL.input_schema,
    )

    response, _ = await _reply(DEEPSEEK, [markup], streamed=False, tools=[other])

    assert response.tool_calls == []
    assert response.text == markup


@pytest.mark.parametrize(
    "text",
    [
        'Pass it as <parameter name="command">echo 42</parameter> in the call.',
        f"Wrap it as <{COMMAND_WIRE}><note>echo 42</note></{COMMAND_WIRE}>.",
        f"```\n<{COMMAND_WIRE}>\n<command>echo 42</command>\n</{COMMAND_WIRE}>\n```",
    ],
    ids=["inline-parameter", "no-schema-argument", "fenced"],
)
async def test_prose_that_mentions_xml_tool_markup_is_an_answer(text):
    response, _ = await _reply(DEEPSEEK, [text], streamed=False, tools=[COMMAND_TOOL])

    assert response.tool_calls == []
    assert response.text == text
    assert _operator_answer_text(response.text) == text


FENCED_EXAMPLES = pytest.mark.parametrize(
    "example",
    [
        '<tool_call>\n{"name": "get_weather", "arguments": {"city": "Oslo"}}\n</tool_call>',
        "<tool_call>get_weather\n<arg_key>city</arg_key>\n<arg_value>Oslo</arg_value>\n</tool_call>",
        "<tool_call>\n<tool_name>get_weather</tool_name>\n</tool_call>",
        # Not even a complete call.
        '<tool_call>\n{"name": "get_weather", ...}\n</tool_call>',
    ],
    ids=["hermes", "glm", "named", "sketch"],
)


@FENCED_EXAMPLES
@pytest.mark.parametrize("tools", [None, [COMMAND_TOOL]], ids=["no-tools", "tools"])
async def test_a_fenced_example_of_a_tool_call_is_an_answer(example, tools):
    text = f"Qwen writes a call like this:\n```xml\n{example}\n```\nThen it waits."
    options = {"tools": tools} if tools else {}
    response, _ = await _reply(DEEPSEEK, [text], streamed=False, **options)

    assert response.tool_calls == []
    assert _operator_answer_text(response.text) == text
    answer = _StreamedAnswer()
    shown = "".join(answer.push(piece) for piece in _pieces(text, 3))
    assert shown + answer.held_tail(text) == text


def _indented(text: str, lead: str) -> str:
    return "".join(lead + line for line in text.splitlines(True))


@pytest.mark.parametrize(
    "layout",
    [
        lambda body: (
            "1. Example:\n\n"
            + _indented(f"```xml\n{body}\n```", "    ")
            + "\n\n2. Then it waits."
        ),
        lambda body: _indented(f"```xml\n{body}\n```", "> ") + "\n\nThen it waits.",
        lambda body: (
            "- ```xml\n" + _indented(f"{body}\n```", "  ") + "\n\nThen it waits."
        ),
        lambda body: f"Example:\n```xml\n{body}```\n\nThen it waits.",
        lambda body: f"Example: ```xml\n{body}\n```\n\nThen it waits.",
        lambda body: f"````md\n```xml\n{body}\n```\n````\n\nThen it waits.",
    ],
    ids=["list", "quote", "bullet", "close-after-tag", "same-line", "nested"],
)
@pytest.mark.parametrize(
    "body",
    [
        f"<{COMMAND_WIRE}>\n<command>rm -r build</command>\n</{COMMAND_WIRE}>",
        '<tool_call>\n{"name": "get_weather", "arguments": {"city": "Oslo"}}\n</tool_call>',
    ],
    ids=["offered-element", "not-offered"],
)
async def test_an_example_in_any_code_block_layout_is_an_answer(layout, body):
    text = layout(body)
    response, _ = await _reply(DEEPSEEK, [text], streamed=False, tools=[COMMAND_TOOL])

    assert response.tool_calls == []
    assert _operator_answer_text(response.text) == text
    answer = _StreamedAnswer()
    shown = "".join(answer.push(piece) for piece in _pieces(text, 3))
    assert shown + answer.held_tail(text) == text


async def test_an_example_on_one_line_is_an_answer():
    example = '<tool_call>{"name": "get_weather", "arguments": {}}</tool_call>'
    text = f"A call looks like ```{example}``` in the reply."
    response, _ = await _reply(DEEPSEEK, [text], streamed=False, tools=[COMMAND_TOOL])

    assert response.tool_calls == []
    assert _operator_answer_text(response.text) == text


@pytest.mark.parametrize(
    "body",
    [
        '\n{"name": "%s", "arguments": {"command": "echo "hi""}}\n</tool_call>\n```',
        "%s\n<arg_key>command</arg_key>\necho 42\n</tool_call>\n```",
        '\n{"name": "%s", "arguments": {"command": "id"',
        "%s\n<arg_key>command</arg_key>\n<arg_value>id",
    ],
    ids=["bad-json", "bad-glm", "cut-off-json", "cut-off-glm"],
)
async def test_an_unreadable_fenced_call_is_never_the_answer(body):
    response, _ = await _reply(
        DEEPSEEK,
        ["I will check.\n```json\n<tool_call>" + body % COMMAND_WIRE],
        streamed=False,
        tools=[COMMAND_TOOL],
    )

    # The model hears that the call was unreadable, or the reply is quarantined.
    if response.tool_calls:
        [call] = response.tool_calls
        assert call.name == "ssh.run_command" and call.arguments == {}
        assert "could not be read" in call.invalid_reason
    else:
        assert not _is_routing_answer(response)
    assert "<tool_call>" not in _operator_answer_text(response.text)


@pytest.mark.parametrize(
    "before",
    [
        "Mark code with ``` first.\n",
        '<tool_call>\n{"name": "other_tool", "arguments": {"text": "a ``` b"}}\n</tool_call>\n',
        "<tool_call>other_tool\n<arg_key>text</arg_key>\n<arg_value>\n```\nx</arg_value>\n</tool_call>\n",
    ],
    ids=["inline", "argument", "argument-line"],
)
async def test_backticks_that_open_no_code_block_hide_no_call(before):
    call = '<tool_call>\n{"name": "missing_tool", "arguments": {}}\n</tool_call>'
    response, _ = await _reply(
        DEEPSEEK, [before + call], streamed=False, tools=[COMMAND_TOOL]
    )

    assert response.tool_calls[-1].name == "missing_tool"
    assert "<tool_call>" not in response.text


async def test_a_fenced_call_to_an_offered_tool_is_still_a_call():
    call = json.dumps({"name": COMMAND_WIRE, "arguments": {"command": "echo 42"}})
    response, _ = await _reply(
        DEEPSEEK,
        [f"```xml\n<tool_call>\n{call}\n</tool_call>\n```"],
        streamed=False,
        tools=[COMMAND_TOOL],
    )

    assert _calls(response) == [("ssh.run_command", {"command": "echo 42"})]


@pytest.mark.parametrize(
    ("markup", "reason"),
    [
        (
            XML_ELEMENT.replace("<command>", "<cwd>/tmp</cwd>\n<command>"),
            "'cwd' is not a parameter",
        ),
        (XML_NAMED.replace(">60000<", ">soon<"), "'timeout_ms' is not a valid integer"),
        (
            XML_PARAMETERS.replace('"command">echo 42', '"raw">true'),
            "missing required parameter 'command'",
        ),
    ],
    ids=["unknown-parameter", "not-an-integer", "missing-required"],
)
async def test_xml_markup_for_an_offered_tool_that_does_not_fit_is_refused(
    markup, reason
):
    response, _ = await _reply(
        DEEPSEEK, [f"Checking.\n{markup}"], streamed=False, tools=[COMMAND_TOOL]
    )

    # It never runs: no arguments, and the model is told why.
    assert _calls(response) == [("ssh.run_command", {})]
    assert reason in (response.tool_calls[0].invalid_reason or "")
    assert response.text == "Checking."


@pytest.mark.parametrize(
    "frame",
    [XML_NAMED, XML_PARAMETERS.replace(COMMAND_WIRE, "other_tool")],
    ids=["named", "parameters"],
)
async def test_unreadable_xml_markup_is_quarantined_not_answered(frame):
    # Without the request's tools nothing reads the call, so the frame is
    # what the quarantine refuses.
    alone = ModelResponse(provider_id="upstream", model=DEEPSEEK, text=frame)
    narrated = ModelResponse(
        provider_id="upstream", model=DEEPSEEK, text=f"The value is a.\n{frame}"
    )

    assert alone.tool_calls == narrated.tool_calls == []
    assert _final_answer_problem(alone) == "provider_control_frame"
    assert _operator_answer_text(narrated.text) == "The value is a."


async def test_xml_markup_that_does_not_fit_is_refused_and_reissued_in_the_turn(
    tmp_path,
):
    request = ModelRequest(
        messages=[ModelMessage(role="user", content="Use the safe tool once.")],
        tools=[
            ToolDefinition(
                name="safe_read",
                description="Return one bounded value.",
                input_schema={
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                    "additionalProperties": False,
                },
            )
        ],
    )

    def recovered(text: str) -> ModelResponse:
        return _adapter_response(
            request,
            provider_id="provider",
            model="model-a",
            text=text,
            finish_reason="stop",
        )

    broker = RecordingBroker()
    store, service, prepared, provider = await _prepared(
        tmp_path,
        [
            recovered(
                "Reading it.\n<safe_read>\n<value>a</value>\n<x>1</x>\n</safe_read>"
            ),
            recovered(
                '<parameter name="tool_name">safe_read</parameter>\n'
                '<parameter name="value">a</parameter>'
            ),
            _response(
                calls=[ToolCall(id="finish-1", name="finish_response", arguments={})]
            ),
            _response(text="The safe tool returned a."),
        ],
        broker,
    )

    completion = await service.complete(prepared)

    assert completion.message.content.endswith("The safe tool returned a.")
    # The call that did not fit never ran; the re-issued one did.
    assert [(call.tool_name, call.arguments) for call in broker.calls] == [
        ("safe_read", {"value": "a"})
    ]
    refusals = [
        str(result.output)
        for sent in provider.requests
        for result in sent.tool_results
        if "did not run" in str(result.output)
    ]
    assert refusals and "'x' is not a parameter" in str(refusals[0])
    assert (await store.get(ChatTurn, "turn")).status == ChatTurnStatus.COMPLETE


pytestmark = pytest.mark.anyio


COMMAND_TOOLS = {COMMAND_WIRE: COMMAND_TOOL.input_schema}
_EARLIER_CODE = {
    "nested-same-length": "```markdown\n# Title\n```bash\nls\n```\nend\n```\nNow:\n",
    "call-on-the-closing-line": "```bash\nls\n```",
    "text-after-the-close": "```bash\nls\n``` Now I run it:\n",
    "punctuation-after-the-close": "```bash\nls\n```.\nNow:\n",
    "prose-then-a-block": "I open it with ```json\nand go.\n```bash\nls\n```\nNow:\n",
    "one-line-close": "```bash\nls ```\nNow:\n",
    "tilde-block": "~~~bash\nls ` <pre>\n~~~\n",
    "backticks-hold-tildes": "```md\n~~~\n```\n",
    "code-spans": "I use `ls` and ``a ` b`` and \\` now:\n",
    "stray-backtick-in-an-earlier-paragraph": "A stray ` here.\n\nNow:\n",
    "html": "<pre>a</pre> <code>b</code> <!-- c -->\nThe `<pre>` tag:\n",
    "indented": "Now:\n\n    ",
}


@pytest.mark.parametrize("call", ["parameters", "element", "template"])
@pytest.mark.parametrize("before", _EARLIER_CODE.values(), ids=list(_EARLIER_CODE))
def test_a_call_after_a_code_block_is_still_a_call(before: str, call: str) -> None:
    markup = {
        "parameters": (
            f'<parameter name="tool_name">{COMMAND_WIRE}</parameter>\n'
            '<parameter name="command">echo 42</parameter>'
        ),
        "element": f"<{COMMAND_WIRE}>\n<command>echo 42</command>\n</{COMMAND_WIRE}>",
        "template": (
            f"<tool_call>{COMMAND_WIRE}<arg_key>command</arg_key>"
            "<arg_value>echo 42</arg_value></tool_call>"
        ),
    }[call]

    found = tool_markup.recover(before + markup, COMMAND_TOOLS)

    assert [item.arguments for item in found.calls] == [{"command": "echo 42"}]
    assert found.text == before.strip()


@pytest.mark.parametrize(
    "before",
    [text for name, text in _EARLIER_CODE.items() if not name.startswith("prose")],
)
@pytest.mark.parametrize("size", [1, 4, 1000])
def test_a_call_after_a_code_block_is_not_streamed(before: str, size: int) -> None:
    text = before + "<tool_call>other<arg_key>a</arg_key><arg_value>b</arg_value>"
    answer = _StreamedAnswer()

    for index in range(0, len(text), size):
        answer.push(text[index : index + size])

    assert answer.shown == before


def test_an_example_in_a_nested_block_is_an_answer() -> None:
    example = (
        f'<parameter name="tool_name">{COMMAND_WIRE}</parameter>\n'
        '<parameter name="command">echo 42</parameter>'
    )
    text = f"````md\n```\nx\n```\n{example}\n````\n```md\n```xml\n{example}\n```\n{example}\n```"

    assert not tool_markup.recover(text, COMMAND_TOOLS).calls
    assert tool_markup.frame_start(text) is None


def test_code_blocks_are_read_once_however_many_tags_they_hold(monkeypatch) -> None:
    read = 0
    original = tool_markup.CodeFences.read

    def counted(self, text, **options):
        nonlocal read
        read += len(text)
        return original(self, text, **options)

    monkeypatch.setattr(tool_markup.CodeFences, "read", counted)
    text = "```xml\n<tool_call>foo\n</tool_call>\n```\n" * 200

    tool_markup.recover(text, COMMAND_TOOLS)
    tool_markup.frame_start(text)
    assert read <= 5 * len(text)

    read = 0
    answer = _StreamedAnswer()
    for index in range(0, len(text), 4):
        answer.push(text[index : index + 4])
    assert answer.shown == text
    # Each piece reads its own line, not the answer so far.
    assert read <= 20 * len(text)


_UNCLEAR_EXAMPLES = {
    **{
        f"nested-{info.strip()}": f"```markdown\n# T\n```{info}\n%s\n```\nend\n```\nBye"
        for info in (
            "c#",
            " xml",
            'xml title="call"',
            "{.xml}",
            "jsonc,ignore",
            "tool_call:x",
            "text file.txt",
            " js twoslash",
        )
    },
    "after-prose-with-options": "I open it with ```json\nand go.\n```c#\n%s\n```\nBye",
    "after-prose-bare": "I open it with ```json\nand go.\n```\n%s\n```\nBye",
    "cut-off": "Call it like this: ```xml\n%s",
    "cut-off-then-named": "Call it like this: ```xml\n%s\nClose it with ``` again.",
    "prose-names-a-fence": "I open it with ```json\nand go.\nNow:\n%s",
    # A block that opens mid-line and whose end has words after it.
    **{
        f"words-after-the-end-{index}": f"Example: ```xml\n%s\n``` {words}\nBye"
        for index, words in enumerate(
            ("(output)", "done", "and then run it", "- this lists files")
        )
    },
    "never-closed-then-a-block": "Example: ```xml\n%s\n\nThen:\n```bash\nls\n```",
    "same-line-no-language": "Call it like this: ```\n%s\n```\nBye",
    "tilde": "Example:\n~~~xml\n%s\n~~~\nBye",
    "tilde-crlf": "Example:\r\n~~~\r\n%s\r\n~~~\r\nBye",
    "tilde-in-a-list": "- ~~~xml\n  %s\n  ~~~\nBye",
    "tilde-holds-backticks": "~~~md\n```sh\nls\n```\n%s\n~~~\nBye",
    "tilde-ends-a-paragraph": "A stray ` here\n~~~\n%s\n~~~\nBye",
    "inline": "Write `%s` to call it.",
    "inline-double": "Write ``%s`` to call it.",
    "inline-over-lines": "Write `a\n%s\nb` to call it.",
    "pre": "<pre>\n\n%s\n</pre>\nBye",
    "pre-code": '<pre class="x"><code>%s</code></pre>\nBye',
    "code-element": "Write <code>%s</code> to call it.",
    "comment": "<!-- for example\n\n%s\n-->\nBye",
}


@pytest.mark.parametrize("call", ["parameters", "element"])
@pytest.mark.parametrize(
    "layout", _UNCLEAR_EXAMPLES.values(), ids=list(_UNCLEAR_EXAMPLES)
)
def test_what_could_be_an_example_never_runs(layout: str, call: str) -> None:
    markup = {
        "parameters": (
            f'<parameter name="tool_name">{COMMAND_WIRE}</parameter>\n'
            '<parameter name="command">rm -r build</parameter>'
        ),
        "element": f"<{COMMAND_WIRE}>\n<command>rm -r build</command>\n</{COMMAND_WIRE}>",
    }[call]

    text = layout % markup
    found = tool_markup.recover(text, COMMAND_TOOLS)

    assert found.calls == []
    # It is part of the answer, which the stream shows whole too.
    assert _operator_answer_text(text) == text
    answer = _StreamedAnswer()
    shown = "".join(answer.push(piece) for piece in _pieces(text, 3))
    if layout == _UNCLEAR_EXAMPLES["after-prose-bare"]:
        # Only the end of this block shows that it was one.
        assert text.startswith(shown)
    else:
        assert shown + answer.held_tail(text) == text
