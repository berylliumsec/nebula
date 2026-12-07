"""The copy of a tool-result receipt a provider sees on every later step."""

from __future__ import annotations

from nebula.v3.tool_results import compact_model_receipt

_STDOUT = "8fe7460b-2f14-4adf-aa75-3d3cbb15de0a"
_STDERR = "9ef67752-7ae4-40fb-be3f-8d2bd3727840"


def _artifact(artifact_id: str, kind: str, byte_count: int, **extra) -> dict:
    return {
        "artifact_id": artifact_id,
        "byte_count": byte_count,
        "filename": f"command-call.{kind}",
        "kind": kind,
        "media_type": "text/plain",
        "observed_byte_count": byte_count,
        "searchable": True,
        "sha256": "0" * 64,
        "truncated": False,
        **extra,
    }


def _receipt(**overrides) -> dict:
    return {
        "schema": "nebula.tool-result/v2",
        "tool_call_id": "call-uuid",
        "tool_name": "run_command",
        "tool_version": "1",
        "status": "completed",
        "exit_code": 0,
        "summary": "Command finished with status completed",
        "research_result": None,
        "observations": [],
        "timing": {
            "started_at": "2026-12-07T16:22:37+00:00",
            "completed_at": "2026-12-07T16:22:39+00:00",
            "duration_seconds": None,
        },
        "artifacts": [
            _artifact(_STDOUT, "stdout", 5464),
            _artifact(_STDERR, "stderr", 0),
        ],
        "output_preview": [{"artifact_id": _STDOUT, "kind": "stdout", "text": "ok\n"}],
        "truncated": False,
        "incomplete": False,
        "parser": {"artifact_id": None, "contract": None, "state": "not_configured"},
        "warnings": [],
        "next_actions": [],
        "results_url": None,
        "results_api_key": None,
        "process_id": "process-1",
        **overrides,
    }


def test_a_whole_preview_replaces_the_envelope():
    assert compact_model_receipt(_receipt()) == {
        "schema": "nebula.tool-result/v2",
        "tool_call_id": "call-uuid",
        "status": "completed",
        "exit_code": 0,
        "summary": "Command finished with status completed",
        "output_preview": [{"artifact_id": _STDOUT, "kind": "stdout", "text": "ok\n"}],
    }


def test_output_the_preview_lacks_stays_readable():
    receipt = _receipt(
        artifacts=[
            _artifact(_STDOUT, "stdout", 90_000, truncated=True),
            _artifact(_STDERR, "stderr", 40, searchable=False),
        ],
        output_preview=[
            {"artifact_id": _STDOUT, "kind": "stdout", "text": "head", "partial": True}
        ],
        incomplete=True,
        timing={"duration_seconds": 2.5},
        next_actions=["tool_output.read"],
    )

    compact = compact_model_receipt(receipt)

    assert compact["artifacts"] == [
        {
            "artifact_id": _STDOUT,
            "kind": "stdout",
            "byte_count": 90_000,
            "filename": "command-call.stdout",
            "truncated": True,
        },
        {
            "artifact_id": _STDERR,
            "kind": "stderr",
            "byte_count": 40,
            "filename": "command-call.stderr",
            "searchable": False,
        },
    ]
    # A running process can still be polled, and its timing is kept.
    assert compact["process_id"] == "process-1"
    assert compact["incomplete"] is True
    assert compact["duration_seconds"] == 2.5
    assert compact["next_actions"] == ["tool_output.read"]


def test_other_results_pass_through_unchanged():
    failure = {"schema": "nebula.tool-failure/v1", "status": "failed", "detail": "x"}

    assert compact_model_receipt(failure) is failure
    assert compact_model_receipt("plain text") == "plain text"
