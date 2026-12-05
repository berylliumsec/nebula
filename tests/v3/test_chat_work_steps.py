"""Each model response in a provider turn is saved as one work step.

The transcript rebuilds its work timeline from these steps: which thought and
progress prose each response wrote, how long it took, how many thinking tokens
it spent and what its thinking text is (summary, raw or hidden), and which
tool calls it made. Text is not copied; the steps count UTF-16 code units of
the turn's saved thinking and progress prose.
"""

from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

from typing import Any

from nebula.v3.chat import ChatService
from nebula.v3.domain import ChatRole, ChatTurn
from nebula.v3.providers import ModelUsage, ToolCall
from nebula.v3.turn_timing_reads import chat_turn_timing
from tests.v3.test_chat_tool_loop import RecordingBroker, _prepared, _response

FIRST_THOUGHT = "Read the value first. 🔎"
UPDATE = "Reading the value."
SECOND_THOUGHT = "It returned a, so answer."


async def _stream(
    service: ChatService, prepared: Any
) -> list[tuple[str, dict[str, Any]]]:
    return [item async for item in service.stream(prepared)]


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


async def test_routing_steps_are_saved_in_order_with_their_tool_calls(tmp_path):
    first = _response(
        text=UPDATE,
        reasoning=FIRST_THOUGHT,
        calls=[ToolCall(id="call-1", name="safe_read", arguments={"value": "a"})],
    )
    first = first.model_copy(
        update={
            "usage": ModelUsage(
                input_tokens=2, output_tokens=40, total_tokens=42, reasoning_tokens=30
            ),
            "reasoning_visibility": "raw",
        }
    )
    hidden = _response(
        calls=[ToolCall(id="call-2", name="safe_read", arguments={"value": "b"})]
    ).model_copy(
        update={
            "usage": ModelUsage(
                input_tokens=2, output_tokens=20, total_tokens=22, reasoning_tokens=18
            ),
        }
    )
    answer = _response(text="The safe tool returned a.", reasoning=SECOND_THOUGHT)
    store, service, prepared, _ = await _prepared(
        tmp_path, [first, hidden, answer], RecordingBroker()
    )

    events = await _stream(service, prepared)

    [completed] = [payload for name, payload in events if name == "done"]
    [stored] = [
        item
        for item in (await service.session_messages("session"))
        if item.role == ChatRole.ASSISTANT
    ]
    turn = await store.get(ChatTurn, "turn")
    assert turn.usage.reasoning_tokens == 48
    assert completed["usage"]["reasoning_tokens"] == 48
    # Steps name the durable tool call IDs the transcript's tool cards use.
    first_call, second_call = stored.metadata["tool_call_ids"]
    assert first_call != "call-1"
    for steps in (completed["work_steps"], stored.metadata["work_steps"]):
        assert [
            (
                step["thought_chars"],
                step["progress_chars"],
                step["tool_call_ids"],
                step.get("visibility"),
                step.get("reasoning_tokens"),
            )
            for step in steps
        ] == [
            (_utf16(FIRST_THOUGHT), _utf16(UPDATE), [first_call], "raw", 30),
            # Tokens but no text: the model reasoned privately.
            (0, 0, [second_call], "hidden", 18),
            (_utf16(SECOND_THOUGHT), 0, [], None, None),
        ]
        assert all("ended_at" in step for step in steps)
        # Every model response records when its request left.
        assert all("started_at" in step for step in steps)
        # Routing responses are not streamed, so none has a first output.
        assert not any("first_output_at" in step for step in steps)
    assert "requested_at" in stored.metadata["answer_timing"]
    timing = await chat_turn_timing(
        store,
        turn,
        tool_call_ids=stored.metadata["tool_call_ids"],
    )
    assert timing.complete
    assert timing.model_calls == 3
    # The recording broker saves no ToolCall records, so tool time is
    # covered by tests/v3/test_turn_timing.py instead.
    assert timing.first_token_ms is None
    parts = timing.parts
    assert (
        parts.queued + parts.model + parts.tools + parts.approval + parts.nebula
        == timing.total_ms
    )
    # The counts slice the saved texts exactly, blank line between pieces.
    assert stored.reasoning == f"{FIRST_THOUGHT}\n\n{SECOND_THOUGHT}"
    assert stored.content.startswith(UPDATE)
    assert stored.metadata["progress_prefix_utf16_length"] == _utf16(UPDATE)
