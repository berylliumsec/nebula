from __future__ import annotations

from datetime import datetime, timedelta, timezone

from nebula.v3.turn_timing import (
    ApprovalSpan,
    ToolSpan,
    harness_turn_timing,
    provider_turn_timing,
    summarize_turns,
    union_ms,
)

T0 = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def iso(seconds: float) -> str:
    return at(seconds).isoformat()


def test_union_counts_overlaps_once() -> None:
    assert union_ms([(at(0), at(2)), (at(1), at(3)), (at(5), at(6))]) == 4000


def test_provider_turn_splits_queue_model_tools_approval_and_core() -> None:
    timing = provider_turn_timing(
        turn_id="turn-1",
        status="complete",
        complete=True,
        started_at=at(0),
        ended_at=at(20),
        queued_at=at(0),
        admitted_at=at(1),
        work_steps=[
            {"started_at": iso(1.5), "ended_at": iso(4)},
            # Final streamed answer: first output 1s after the request left.
            {
                "started_at": iso(15),
                "ended_at": iso(19.5),
                "first_output_at": iso(16),
            },
        ],
        tool_calls=[
            # Two calls of one batch ran in parallel; the slow one wins.
            ToolSpan("shell.run", at(4), at(10)),
            ToolSpan("web.search", at(4), at(6)),
            ToolSpan("files.read", at(12), at(14)),
        ],
        # The approval wait sat before files.read started.
        approvals=[ApprovalSpan(at(10), at(12))],
    )

    assert timing.total_ms == 20_000
    assert timing.parts.queued == 1_000
    assert timing.parts.model == 7_000
    assert timing.parts.tools == 8_000
    assert timing.parts.approval == 2_000
    assert timing.parts.nebula == 2_000
    assert timing.model_calls == 2
    assert timing.first_token_ms == 1_000
    assert timing.tool_calls == 3
    assert timing.slowest_tool is not None
    assert (timing.slowest_tool.name, timing.slowest_tool.ms) == ("shell.run", 6_000)
    assert timing.approvals == 1


def test_tool_free_reply_uses_saved_answer_timing() -> None:
    timing = provider_turn_timing(
        turn_id="turn-2",
        status="complete",
        complete=True,
        started_at=at(0),
        ended_at=at(5),
        queued_at=at(0),
        admitted_at=at(0.5),
        work_steps=[],
        tool_calls=[],
        approvals=[],
        answer_timing={"requested_at": iso(1), "first_output_at": iso(1.8)},
    )

    assert timing.parts.model == 4_000
    assert timing.first_token_ms == 800
    assert timing.model_calls == 1
    assert timing.parts.nebula == 500


def test_parts_never_exceed_the_turn_or_go_negative() -> None:
    timing = provider_turn_timing(
        turn_id="turn-3",
        status="running",
        complete=False,
        started_at=at(0),
        ended_at=at(3),
        queued_at=None,
        admitted_at=None,
        # A step stamped past the turn's end, and a tool still running.
        work_steps=[{"started_at": iso(0), "ended_at": iso(9)}],
        tool_calls=[ToolSpan("slow", at(1), None)],
        approvals=[],
    )

    parts = timing.parts
    assert parts.model == 3_000
    assert parts.tools == 0
    assert (
        parts.queued + parts.model + parts.tools + parts.approval + parts.nebula
        == 3_000
    )


def test_harness_turn_splits_commands_from_the_vendor_model() -> None:
    events = [
        {
            "type": "item_started",
            "item_id": "c1",
            "item_kind": "command",
            "title": "nmap",
            "occurred_at": iso(3),
        },
        {
            "type": "item_started",
            "item_id": "r1",
            "item_kind": "reasoning",
            "occurred_at": iso(2),
        },
        {
            "type": "item_completed",
            "item_id": "r1",
            "item_kind": "reasoning",
            "occurred_at": iso(3),
        },
        {"type": "approval_required", "approval_id": "a1", "occurred_at": iso(10)},
        {"type": "approval", "approval_id": "a1", "occurred_at": iso(12)},
        {
            "type": "item_completed",
            "item_id": "c1",
            "item_kind": "command",
            "occurred_at": iso(15),
        },
        {
            "type": "tool_started",
            "item_id": "t1",
            "item_kind": "tool",
            "tool_name": "web.search",
            "occurred_at": iso(16),
        },
        {
            "type": "tool_completed",
            "item_id": "t1",
            "item_kind": "tool",
            "occurred_at": iso(17),
        },
    ]
    timing = harness_turn_timing(
        turn_id="turn-4",
        status="complete",
        complete=True,
        started_at=at(0),
        ended_at=at(21),
        queued_at=at(0),
        admitted_at=at(1),
        harness_started_at=at(1),
        harness_completed_at=at(20),
        events=events,
        harness_kind="codex",
    )

    parts = timing.parts
    assert parts.queued == 1_000
    assert parts.approval == 2_000
    # nmap held 3s-15s less the 2s approval inside it, then web.search 1s.
    assert parts.tools == 11_000
    assert parts.model == 19_000 - 11_000 - 2_000
    assert parts.nebula == 1_000
    assert timing.tool_calls == 2
    assert timing.slowest_tool is not None
    assert (timing.slowest_tool.name, timing.slowest_tool.ms) == ("nmap", 12_000)
    assert timing.harness_kind == "codex"


def test_harness_startup_before_the_harness_runs_is_not_queued() -> None:
    # A direct-lane turn never waits in Core's queue; preparing it is Nebula's time.
    timing = harness_turn_timing(
        turn_id="turn-5",
        status="complete",
        complete=True,
        started_at=at(0),
        ended_at=at(30),
        queued_at=None,
        admitted_at=None,
        harness_started_at=at(10),
        harness_completed_at=at(30),
        events=[],
    )

    assert timing.parts.queued == 0
    assert timing.parts.nebula == 10_000
    assert timing.parts.model == 20_000


def test_summary_reports_percentiles_and_shares() -> None:
    timings = [
        provider_turn_timing(
            turn_id=f"turn-{index}",
            status="complete",
            complete=True,
            started_at=at(0),
            ended_at=at(10),
            queued_at=at(0),
            admitted_at=at(1),
            work_steps=[
                {
                    "started_at": iso(1),
                    "ended_at": iso(10),
                    "first_output_at": iso(1 + index),
                }
            ],
            tool_calls=[],
            approvals=[],
        )
        for index in range(1, 4)
    ]

    summary = summarize_turns(timings)
    rows = summary["rows"]
    assert summary["turns"] == 3
    assert rows["total"]["p50_ms"] == 10_000
    assert rows["first_token"]["p50_ms"] == 2_000
    assert rows["first_token"]["max_ms"] == 3_000
    assert rows["model"]["share"] == 0.9
    assert rows["queued"]["share"] == 0.1
    assert rows["total"]["share"] is None
