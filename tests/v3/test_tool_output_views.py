"""tool_output.search queries outputs by structure, not only by text.

Agents spent tokens paging through base64 envelopes, one-line JSON and
disassembly listings with text search. Command streams reported in base64
are decoded at capture; JSON, disassembly and symbol tables can be queried
as records (view + where) and read by subtree or function.
"""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import base64
import io
import json
import sqlite3
from pathlib import Path

import pytest

from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import Engagement, RiskClass, ToolCall
from nebula.v3.output_views import json_view
from nebula.v3.output_views.disassembly import DisassemblyView
from nebula.v3.storage import NebulaStore
from nebula.v3.tool_results import (
    MAX_EXCERPT_BYTES,
    ToolOutputQueryError,
    ToolOutputService,
    compact_model_receipt,
    model_result_bytes,
)
from nebula.v3.tools import (
    StoreToolEvidenceRecorder,
    ToolExecutionResult,
    ToolInvocation,
    ToolSpec,
)

OWNER = "mission-owner"

OBJDUMP = """
/tmp/demo:	file format mach-o arm64

Disassembly of section __TEXT,__text:

0000000100003f40 <_helper>:
100003f40: ff 43 00 d1 \tsub\tsp, sp, #16
100003f44: e0 0f 00 b9 \tstr\tw0, [sp, #12]
100003f48: ff 43 00 91 \tadd\tsp, sp, #16
100003f4c: c0 03 5f d6 \tret

0000000100003f50 <_main>:
100003f50: fd 7b bf a9 \tstp\tx29, x30, [sp, #-16]!
100003f54: fd 03 00 91 \tmov\tx29, sp
100003f58: fa ff ff 97 \tbl\t0x100003f40 <_helper>
100003f5c: 12 00 00 94 \tbl\t0x100003fa4 <_printf+0x100003fa4>
100003f60: 00 00 80 52 \tmov\tw0, #0
100003f64: fd 7b c1 a8 \tldp\tx29, x30, [sp], #16
100003f68: c0 03 5f d6 \tret
"""


async def _recorded(tmp_path: Path, result: ToolExecutionResult, name: str):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Views"))
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    call = await store.create(
        ToolCall(
            engagement_id=engagement.id,
            run_id=OWNER,
            tool_name=name,
            risk_class=RiskClass.LOCAL_READ,
        )
    )
    spec = ToolSpec(
        name=name,
        description="fixture tool",
        input_schema={"type": "object"},
        output_schema={"type": "object", "additionalProperties": True},
        risk_class=RiskClass.LOCAL_READ,
    )
    invocation = ToolInvocation(
        id=call.id,
        engagement_id=engagement.id,
        run_id=OWNER,
        tool_name=name,
        workspace=workspace,
    )
    recorded = await StoreToolEvidenceRecorder(store, artifacts).record(
        call, invocation, spec, result
    )
    service = ToolOutputService(store, artifacts)
    return recorded.receipt, service, engagement.id, call.id


def _mcp(*blocks: dict) -> ToolExecutionResult:
    return ToolExecutionResult(
        output={},
        exit_code=0,
        mcp_content_blocks=list(blocks),
        execution={"runtime": "mcp"},
    )


async def test_base64_command_streams_are_decoded_and_searchable(tmp_path):
    stdout = "".join(f"entry {n:04d} /usr/lib/libfoo.dylib\n" for n in range(400))
    stdout += "needle: com.example.secretd\n"
    envelope = {
        "exit_code": 0,
        "stdout_base64": base64.b64encode(stdout.encode()).decode(),
        "stderr_base64": base64.b64encode(b"warning: slow\n").decode(),
        "stdout_truncated": True,
    }
    receipt, service, engagement, call = await _recorded(
        tmp_path,
        _mcp({"type": "structured_content", "value": {"result": envelope}}),
        "mcp.macos.run_shell",
    )
    kinds = {item.kind for item in receipt.output_preview}
    assert "stdout" in kinds
    assert "the MCP server truncated stdout before returning it" in receipt.warnings
    # The envelope only holds base64; the hint points at nothing useful.
    assert not any(ref.views for ref in receipt.artifacts)
    result = await service.search(
        engagement_id=engagement,
        owner_id=OWNER,
        tool_call_id=call,
        query="com.example.secretd",
    )
    [match] = result["matches"]
    assert match["stream"] == "stdout"
    assert "needle: com.example.secretd" in match["context"][0]["text"]
    assert result["source"]["tool"] == "mcp.macos.run_shell"


async def test_json_view_finds_nodes_and_reads_one_subtree(tmp_path):
    document = {
        "items": [
            {"name": f"svc-{n}", "port": 8000 + n, "tags": ["a", "b"]}
            for n in range(400)
        ]
    }
    document["items"][321]["name"] = "target-service"
    receipt, service, engagement, call = await _recorded(
        tmp_path,
        _mcp(
            {"type": "text", "text": "ok"},
            {"type": "structured_content", "value": document},
        ),
        "mcp.inventory.list",
    )
    [ref] = [ref for ref in receipt.artifacts if ref.views]
    assert ref.views == ["json"]
    assert receipt.next_actions == ["tool_output.search view=json"]
    assert compact_model_receipt(receipt.as_model_result())["artifacts"][0][
        "views"
    ] == ["json"]

    result = await service.search(
        engagement_id=engagement,
        owner_id=OWNER,
        tool_call_id=call,
        view="json",
        where=[{"field": "value", "op": "eq", "value": "target-service"}],
    )
    assert result["schema"] == "nebula.tool-output.search/v2"
    [record] = result["records"]
    assert record["json_path"] == "$.value.items[321].name"

    page = await service.read(
        engagement_id=engagement,
        owner_id=OWNER,
        artifact_id=ref.artifact_id,
        json_path="$.value.items[321]",
    )
    text = "\n".join(line["text"] for line in page["lines"])
    assert '"port": 8321' in text
    assert page["rendering"] == "json_path"

    # Text search over minified JSON matches pretty-printed lines, not one line.
    found = await service.search(
        engagement_id=engagement,
        owner_id=OWNER,
        tool_call_id=call,
        query="target-service",
    )
    [match] = found["matches"]
    assert match["rendering"] == "pretty_json"
    assert len(json.dumps(match["context"])) < 300

    with pytest.raises(ToolOutputQueryError, match="keys: type, value"):
        await service.read(
            engagement_id=engagement,
            owner_id=OWNER,
            artifact_id=ref.artifact_id,
            json_path="$.missing",
        )


async def test_disassembly_view_finds_callers_and_reads_a_function(tmp_path):
    listing = OBJDUMP + "".join(
        f"\n00000001000{n:05x}0 <_filler{n}>:\n1000{n:05x}0: c0 03 5f d6 \tret\n"
        for n in range(1, 200)
    )
    receipt, service, engagement, call = await _recorded(
        tmp_path, _mcp({"type": "text", "text": listing}), "mcp.re.objdump"
    )
    [ref] = [ref for ref in receipt.artifacts if "disassembly" in ref.views]
    assert "tool_output.search view=disassembly" in receipt.next_actions

    callers = await service.search(
        engagement_id=engagement,
        owner_id=OWNER,
        tool_call_id=call,
        view="disassembly",
        where=[{"field": "target_symbol", "op": "eq", "value": "_printf"}],
    )
    assert callers["kind"] == "instruction"
    [record] = callers["records"]
    assert record["function"] == "_main"
    assert record["address"] == "0x100003f5c"

    containing = await service.search(
        engagement_id=engagement,
        owner_id=OWNER,
        tool_call_id=call,
        view="disassembly",
        where=[{"field": "address", "op": "covers", "value": "0x100003f44"}],
    )
    assert [item["function"] for item in containing["records"]] == ["_helper"]

    page = await service.read(
        engagement_id=engagement,
        owner_id=OWNER,
        artifact_id=ref.artifact_id,
        function="_main",
    )
    texts = [line["text"] for line in page["lines"]]
    assert texts[0] == "0000000100003f50 <_main>:"
    assert texts[-1].startswith("100003f68")
    assert page["function"]["function"] == "_main"


async def test_symbols_view_filters_undefined_imports(tmp_path):
    table = (
        "".join(f"0000000100{n:06x} T _local_{n}\n" for n in range(50))
        + "                 U _SecItemCopyMatching\n                 U _printf\n"
    )
    receipt, service, engagement, call = await _recorded(
        tmp_path, _mcp({"type": "text", "text": table}), "mcp.re.nm"
    )
    result = await service.search(
        engagement_id=engagement,
        owner_id=OWNER,
        tool_call_id=call,
        view="symbols",
        where=[{"field": "defined", "op": "eq", "value": False}],
        query="SecItem",
    )
    assert [item["name"] for item in result["records"]] == ["_SecItemCopyMatching"]


async def test_query_misuse_is_corrected_or_explained(tmp_path):
    lines = "".join(f"line {n}\n" for n in range(3000)) + "alpha here\nbeta there\n"
    receipt, service, engagement, call = await _recorded(
        tmp_path, _mcp({"type": "text", "text": lines}), "mcp.fixture.run"
    )
    result = await service.search(
        engagement_id=engagement,
        owner_id=OWNER,
        tool_call_id=call,
        query="alpha|beta",
        context_lines=40,
        match_limit=500,
    )
    assert result["mode"] == "regex"
    assert len(result["matches"]) == 2
    assert any("context_lines 40 was lowered" in note for note in result["warnings"])
    assert any("match_limit 500 was lowered" in note for note in result["warnings"])

    artifact_id = receipt.artifacts[0].artifact_id
    page = await service.read(
        engagement_id=engagement, owner_id=OWNER, artifact_id=artifact_id
    )
    with pytest.raises(
        ToolOutputQueryError, match="tool_output.read continuation_cursor"
    ):
        await service.search(
            engagement_id=engagement,
            owner_id=OWNER,
            tool_call_id=call,
            query="line",
            cursor=page["continuation_cursor"],
        )
    # A cursor with starting_line is no longer an error: the cursor wins.
    resumed = await service.read(
        engagement_id=engagement,
        owner_id=OWNER,
        artifact_id=artifact_id,
        starting_line=7,
        continuation_cursor=page["continuation_cursor"],
    )
    assert resumed["lines"][0]["line"] == page["continuation"]["starting_line"]
    assert "starting_line was ignored" in resumed["warnings"][0]
    assert len(json.dumps(resumed).encode()) <= MAX_EXCERPT_BYTES + 512


async def test_completed_calls_record_the_result_size(tmp_path):
    from nebula.v3.domain import ToolCallStatus
    from nebula.v3.tools import StoreToolLedger

    store = NebulaStore(tmp_path / "nebula.db")
    engagement = await store.create(Engagement(name="Sizes"))
    call = await store.create(
        ToolCall(
            engagement_id=engagement.id,
            run_id=OWNER,
            tool_name="fixture",
            risk_class=RiskClass.LOCAL_READ,
        )
    )
    ledger = StoreToolLedger(store)
    running = await ledger.transition(call, ToolCallStatus.RUNNING)
    done = await ledger.transition(
        running, ToolCallStatus.COMPLETE, result={"text": "x" * 100}
    )
    assert done.metadata["result_bytes"] == model_result_bytes({"text": "x" * 100})


def test_retrieval_errors_reach_the_model_with_their_fix():
    from nebula.v3.tool_failures import tool_failure

    spec = ToolSpec(
        name="tool_output.read",
        description="read",
        input_schema={
            "type": "object",
            "properties": {"artifact_id": {}, "continuation_cursor": {}},
        },
        output_schema={"type": "object"},
        risk_class=RiskClass.LOCAL_READ,
    )
    failure = tool_failure(
        spec,
        {"artifact_id": "a", "continuation_cursor": "x"},
        ToolOutputQueryError(
            "this is a tool_output.search cursor; pass it to tool_output.search as cursor"
        ),
        phase="execution",
    )
    assert "pass it to tool_output.search as cursor" in failure["problem"]


async def test_small_structured_results_are_shown_whole(tmp_path):
    value = {"hosts": [{"address": "203.0.113.7", "open": [22, 443]}]}
    receipt, *_ = await _recorded(
        tmp_path,
        _mcp(
            {"type": "text", "text": "1 host"},
            {"type": "structured_content", "value": value},
        ),
        "mcp.scanner.hosts",
    )
    kinds = [item.kind for item in receipt.output_preview]
    assert kinds == ["mcp_text", "mcp_json"]
    shown = receipt.output_preview[1]
    assert json.loads(shown.text) == value
    assert shown.partial is False
    # Everything is in the receipt, so no follow-up search is suggested.
    assert receipt.next_actions == []


async def test_a_base64_envelope_is_not_previewed_as_json(tmp_path):
    envelope = {
        "exit_code": 0,
        "stdout_base64": base64.b64encode(b"hello\n").decode(),
    }
    receipt, *_ = await _recorded(
        tmp_path,
        _mcp({"type": "structured_content", "value": envelope}),
        "mcp.macos.run_shell",
    )
    assert [item.kind for item in receipt.output_preview] == ["stdout"]
    assert receipt.output_preview[0].text == "hello\n"


def test_harness_agents_get_the_same_retrieval_descriptions():
    from nebula.v3.harnesses import _GATEWAY_RETRIEVAL_DESCRIPTIONS
    from nebula.v3.tool_results import (
        tool_output_read_description,
        tool_output_search_description,
    )

    assert _GATEWAY_RETRIEVAL_DESCRIPTIONS == {
        "tool_output.search": tool_output_search_description(),
        "tool_output.read": tool_output_read_description(),
    }
    assert "view" in _GATEWAY_RETRIEVAL_DESCRIPTIONS["tool_output.search"]


async def test_json_view_reads_text_cut_through_an_emoji():
    # JavaScript leaves half a surrogate pair when it cuts a string there.
    data = b'{"title": "ok \\ud83d", "whole": "\\ud83d\\ude00"}'

    document = json_view.load_document(io.BytesIO(data), len(data))

    assert document == {"title": "ok \ufffd", "whole": "\U0001f600"}
    assert json_view.pretty_bytes(document)
    database = sqlite3.connect(":memory:")
    json_view.JSON_VIEW.build(io.BytesIO(data), database, deadline=float("inf"))
    assert database.execute("SELECT value FROM nodes ORDER BY path").fetchall() == [
        ("ok \ufffd",),
        ("\U0001f600",),
    ]


async def test_disassembly_view_skips_wrapped_instruction_bytes():
    listing = (
        b"\n0000000000401000 <main>:\n"
        b"  401000:\t48 b8 ff ff ff ff ff \tmovabs $0xffffffffffffffff,%rax\n"
        b"  401007:\tff ff ff \n"
        b"  40100a:\tc3                   \tret\n"
    )
    database = sqlite3.connect(":memory:")
    database.row_factory = sqlite3.Row

    DisassemblyView().build(io.BytesIO(listing), database, deadline=float("inf"))

    rows = database.execute("SELECT mnemonic FROM instructions ORDER BY id").fetchall()
    assert [row["mnemonic"] for row in rows] == ["movabs", "ret"]
