"""Claude thinking summaries reach the activity timeline like Grok's thoughts.

The real ``claude_agent_sdk.ClaudeSDKClient`` parses a scripted CLI stream, so
partial ``thinking_delta`` events and complete ``ThinkingBlock`` content take
the same route through the adapter as they do from the CLI subprocess.
"""

from __future__ import annotations
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import json
from pathlib import Path
from typing import Any

from nebula.v3.harnesses import HarnessEvent
from tests.v3.test_claude_harness_turns import (
    ScriptedCli,
    _connection,
    _stream_event,
    _turn,
    assistant,
    message_start,
    result,
    stream_text,
)


def thinking_stream(
    *deltas: str, index: int = 0, parent: str | None = None
) -> list[dict[str, Any]]:
    return [
        _stream_event(
            {
                "type": "content_block_start",
                "index": index,
                "content_block": {"type": "thinking", "thinking": ""},
            },
            parent=parent,
        ),
        *(
            _stream_event(
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "thinking_delta", "thinking": delta},
                },
                parent=parent,
            )
            for delta in deltas
        ),
        _stream_event(
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "signature_delta", "signature": "SECRET-SIG"},
            },
            parent=parent,
        ),
        _stream_event({"type": "content_block_stop", "index": index}, parent=parent),
    ]


def reasoning(events: list[HarnessEvent]) -> list[HarnessEvent]:
    return [event for event in events if event.item_kind == "reasoning"]


def serialized(events: list[HarnessEvent]) -> str:
    # The scripted CLI derives message UUIDs (item IDs) from block content.
    return json.dumps(
        [event.model_dump(mode="json", exclude={"item_id"}) for event in events]
    )


async def _run(tmp_path: Path, script: list[dict[str, Any]]) -> list[HarnessEvent]:
    connection = await _connection(ScriptedCli([script]), tmp_path)
    try:
        return await _turn(connection, "think")
    finally:
        await connection.close()


async def test_streamed_thinking_deltas_show_on_the_lifecycle_item(
    tmp_path: Path,
) -> None:
    events = await _run(
        tmp_path,
        [
            message_start("msg_1"),
            *thinking_stream("Checking the ", "config first."),
            assistant(
                [
                    {
                        "type": "thinking",
                        "thinking": "Checking the config first.",
                        "signature": "SECRET-SIG",
                    }
                ],
                message_id="msg_1",
            ),
            message_start("msg_2"),
            *stream_text("answer"),
            result(text="answer"),
        ],
    )

    items = reasoning(events)
    assert len({event.item_id for event in items}) == 1
    assert [(event.type, event.item_status) for event in items] == [
        ("item_upsert", "streaming"),
        ("output_delta", "streaming"),
        ("output_delta", "streaming"),
        ("item_upsert", "completed"),
    ]
    deltas = [event for event in items if event.type == "output_delta"]
    assert {event.stream for event in deltas} == {"reasoning_summary"}
    assert "".join(event.delta or "" for event in deltas) == (
        "Checking the config first."
    )
    assert items[0].payload == {"reasoning_summary_state": "pending"}
    assert items[-1].title == "Thinking"
    assert items[-1].summary is None
    assert items[-1].payload == {
        "reasoning_summary_state": "available",
        "reasoning_summary_text": "Checking the config first.",
        "reasoning_summary_source": "stream",
    }
    assert "SECRET-SIG" not in serialized(events)
    assert "hidden" not in serialized(events)
    assert not [event for event in events if event.type == "notice"]
    assert events[-1].message == "answer"


async def test_complete_thinking_block_corrects_the_streamed_text(
    tmp_path: Path,
) -> None:
    events = await _run(
        tmp_path,
        [
            message_start("msg_1"),
            *thinking_stream("Partial"),
            assistant(
                [
                    {
                        "type": "thinking",
                        "thinking": "Partial summary, complete.",
                        "signature": "SECRET-SIG",
                    }
                ],
                message_id="msg_1",
            ),
            result(text="done"),
        ],
    )

    items = reasoning(events)
    assert len({event.item_id for event in items}) == 1
    final = [event for event in items if event.item_status == "completed"]
    assert final[-1].payload["reasoning_summary_text"] == ("Partial summary, complete.")
    assert final[-1].payload["reasoning_summary_source"] == "completed_item"


async def test_unstreamed_thinking_block_is_one_completed_summary(
    tmp_path: Path,
) -> None:
    events = await _run(
        tmp_path,
        [
            assistant(
                [
                    {
                        "type": "thinking",
                        "thinking": "Whole summary.",
                        "signature": "SECRET-SIG",
                    }
                ]
            ),
            result(text="done"),
        ],
    )

    items = reasoning(events)
    assert len(items) == 1
    assert items[0].item_status == "completed"
    assert items[0].payload == {
        "reasoning_summary_state": "available",
        "reasoning_summary_text": "Whole summary.",
        "reasoning_summary_source": "completed_item",
    }
    assert "SECRET-SIG" not in serialized(events)


async def test_omitted_thinking_display_settles_as_not_provided(
    tmp_path: Path,
) -> None:
    events = await _run(
        tmp_path,
        [
            message_start("msg_1"),
            *thinking_stream(),
            assistant(
                [{"type": "thinking", "thinking": "", "signature": "SECRET-SIG"}],
                message_id="msg_1",
            ),
            assistant([{"type": "thinking", "thinking": "", "signature": "S2"}]),
            result(text="done"),
        ],
    )

    completed = [
        event
        for event in reasoning(events)
        if event.type == "item_upsert" and event.item_status == "completed"
    ]
    assert len(completed) == 2
    assert {json.dumps(event.payload) for event in completed} == {
        json.dumps({"reasoning_summary_state": "not_provided"})
    }
    assert not [event for event in reasoning(events) if event.type == "output_delta"]


async def test_redacted_thinking_is_a_reasoning_item_without_a_summary(
    tmp_path: Path,
) -> None:
    events = await _run(
        tmp_path,
        [
            message_start("msg_1"),
            _stream_event(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "redacted_thinking",
                        "data": "ENCRYPTED-BLOB",
                    },
                }
            ),
            _stream_event({"type": "content_block_stop", "index": 0}),
            result(text="done"),
        ],
    )

    items = reasoning(events)
    assert [event.item_status for event in items] == ["streaming", "completed"]
    assert items[-1].payload == {"reasoning_summary_state": "not_provided"}
    assert not [event for event in events if event.type == "notice"]
    assert "ENCRYPTED-BLOB" not in serialized(events)


async def test_subagent_thinking_is_shown_under_its_task(tmp_path: Path) -> None:
    events = await _run(
        tmp_path,
        [
            message_start("msg_1"),
            *thinking_stream("Subagent plan.", parent="toolu_task"),
            assistant(
                [
                    {
                        "type": "thinking",
                        "thinking": "Subagent plan.",
                        "signature": "SECRET-SIG",
                    }
                ],
                parent="toolu_task",
            ),
            *stream_text("answer", index=1),
            result(text="answer"),
        ],
    )

    items = reasoning(events)
    assert items
    assert {event.parent_item_id for event in items} == {"toolu_task"}
    assert items[-1].payload["reasoning_summary_text"] == "Subagent plan."
    assert events[-1].message == "answer"
