"""Harness tool context: compact receipts once, rarely used tools on demand."""

from __future__ import annotations

from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import json
from types import SimpleNamespace

import pytest

from nebula.v3.application_model.tools import DESCRIPTIONS, INPUTS
from nebula.v3.automation_tools import command_specs
from nebula.v3.domain import HarnessSession, RiskClass
from nebula.v3.harnesses import HarnessEvent
from nebula.v3.harness_tool_deferral import (
    catalog_directory,
    model_facing_gateway_result,
    receipt_tool_call_id,
)
from nebula.v3.tool_catalog import ToolCatalogBroker
from nebula.v3.tools import ToolExecutionResult, ToolSpec


def _receipt() -> dict:
    return {
        "schema": "nebula.tool-result/v2",
        "tool_call_id": "call-1",
        "tool_name": "run_command",
        "tool_version": "1",
        "status": "completed",
        "exit_code": 0,
        "summary": "Command finished with status completed",
        "research_result": None,
        "observations": [],
        "timing": {"started_at": "t0", "completed_at": "t1", "duration_seconds": None},
        "artifacts": [
            {
                "artifact_id": "out-1",
                "kind": "stdout",
                "filename": "command.stdout",
                "media_type": "text/plain",
                "byte_count": 6,
                "observed_byte_count": 6,
                "sha256": "a" * 64,
                "searchable": True,
                "truncated": False,
            },
            {
                "artifact_id": "err-1",
                "kind": "stderr",
                "filename": "command.stderr",
                "media_type": "text/plain",
                "byte_count": 0,
                "observed_byte_count": 0,
                "sha256": "b" * 64,
                "searchable": True,
                "truncated": False,
            },
        ],
        "output_preview": [
            {"artifact_id": "out-1", "kind": "stdout", "text": "hello\n"}
        ],
        "truncated": False,
        "incomplete": False,
        "parser": {"state": "not_configured", "artifact_id": None, "contract": None},
        "warnings": [],
        "next_actions": [],
        "results_url": None,
    }


def test_receipt_reaches_the_model_once_and_compact():
    receipt = _receipt()
    result = model_facing_gateway_result(
        {
            "content": [{"type": "text", "text": json.dumps(receipt)}],
            "structuredContent": receipt,
            "isError": False,
        }
    )

    assert "structuredContent" not in result
    assert result["isError"] is False
    [block] = result["content"]
    seen = json.loads(block["text"])
    assert seen["output_preview"][0]["text"] == "hello\n"
    assert seen["tool_call_id"] == "call-1"
    assert "sha256" not in block["text"] and "timing" not in seen
    assert "artifacts" not in seen  # the whole stdout is in the preview
    assert len(block["text"]) < len(json.dumps(receipt)) / 2
    # The compact echo still names the stored receipt for event recording.
    assert receipt_tool_call_id({"result": {"content": [block]}}) == "call-1"


def test_non_receipt_results_pass_through():
    value = {"content": [{"type": "text", "text": "{}"}], "structuredContent": {}}
    assert model_facing_gateway_result(value) is value
    assert receipt_tool_call_id({"text": '{"tool_call_id": "x"}'}) is None


def _deferred_specs() -> dict[str, ToolSpec]:
    specs = {
        name: ToolSpec(
            name=name,
            description=DESCRIPTIONS[name],
            input_schema=schema.model_json_schema(),
            output_schema={"type": "object"},
            risk_class=RiskClass.PASSIVE,
        )
        for name, schema in INPUTS.items()
    }
    specs.update(
        {
            name: spec
            for name, spec in command_specs().items()
            if name.startswith("research_result_")
        }
    )
    return specs


# What a model would type when it wants each deferred tool.
SEARCHES = [
    ("save objects and relationships to the application model", "model.transact"),
    ("search existing objects in the project graph", "model.search"),
    ("valid relationship types between two objects", "model.relationship_options"),
    ("discover schema categories and typed fields", "model.discover_schema"),
    ("edit history after a revision", "model.get_updates"),
    ("browse recorded evidence metadata", "model.list_evidence"),
    (
        "describe collections and fields of a research result",
        "research_result_describe",
    ),
    ("query a research result collection", "research_result_query"),
    ("read one research result match", "research_result_read"),
]


@pytest.mark.parametrize(("query", "expected"), SEARCHES)
def test_catalog_search_ranks_the_intended_tool_first(query, expected):
    broker = ToolCatalogBroker(_deferred_specs())
    matches = broker._search({"query": query, "limit": 3})["matches"]
    assert matches[0]["name"] == expected, matches


def test_search_description_names_every_deferred_tool():
    specs = _deferred_specs()
    directory = catalog_directory(specs)
    (group,) = json.loads(directory[directory.index("[{") :])
    entries = dict(group["tools"])
    assert set(entries) == set(specs)
    assert entries["model.transact"].startswith("Submit application-model objects")
    assert all(len(purpose) <= 120 for purpose in entries.values())


def test_a_large_source_is_one_line_and_searchable_by_id():
    from nebula.v3.tool_catalog import (
        CatalogReceipt,
        MAX_LISTED_TOOLS_PER_SOURCE,
        catalog_instructions,
    )

    big = {
        f"mcp_gh_{n}": ToolSpec(
            name=f"mcp_gh_{n}",
            description=f"GitHub operation number {n}: list repository items.",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            risk_class=RiskClass.PASSIVE,
            source_id="mcp:github",
            display_name=f"GitHub · op {n}",
        )
        for n in range(MAX_LISTED_TOOLS_PER_SOURCE + 28)
    }
    big["mcp_gh_7"] = big["mcp_gh_7"].model_copy(
        update={"description": "Create a pull request review comment."}
    )
    specs = {**_deferred_specs(), **big}
    listed = catalog_directory(specs)
    provider = catalog_instructions(
        CatalogReceipt(deferred=sorted(specs)).model_dump(), specs
    )
    for text in (listed, provider):
        assert '"source":"GitHub","id":"mcp:github","tool_count":40' in text
        assert "mcp_gh_3" not in text
        assert "model.transact" in text  # small sources stay listed
    # 40 tools cost one line, not 40.
    assert len(listed) < len(catalog_directory(_deferred_specs())) + 120

    broker = ToolCatalogBroker(specs)
    found = broker._search(
        {"query": "pull request review comment", "source": "mcp:github"}
    )
    assert found["matches"][0]["name"] == "mcp_gh_7"
    assert found["total_on_demand_tools"] == 40
    assert {m["name"] for m in found["matches"]} <= set(big)


class _RankingIndex:
    """A ready embedding index that ranks every tool it is asked about."""

    status = SimpleNamespace(state="ready")

    def __init__(self):
        self.documents, self.ranked = {}, []

    def index_tools(self, documents):
        self.documents.update(documents)

    def rank_tools(self, query, fingerprints, *, limit):
        self.ranked.append(query)
        named = sorted(
            fingerprints, key=lambda key: "model.search" not in self.documents[key]
        )
        return [(key, 0.9 - 0.1 * rank) for rank, key in enumerate(named[:limit])]


class _RecordingBroker:
    """A runtime broker that reserves its ledger row, as real ones do."""

    def __init__(self, store, specs):
        self.store, self.specs, self.calls = store, specs, []

    async def execute(self, invocation, scope, *, approval=None):
        del scope, approval
        from nebula.v3.tools import StoreToolLedger

        self.calls.append(invocation)
        await StoreToolLedger(self.store).reserve(
            invocation, self.specs[invocation.tool_name]
        )
        return ToolExecutionResult(output={"objects": []})


def _runtime_spec(name: str) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=f"{name} capability.",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string"}},
        },
        output_schema={"type": "object"},
        risk_class=RiskClass.LOCAL_READ,
    )


@pytest.mark.anyio
async def test_rare_runtime_tools_are_unlisted_named_and_callable(tmp_path):
    from tests.v3.test_harnesses import _runtime

    store, engagement, profile, _mcp, _, runtime = await _runtime(tmp_path)
    _chat, _chat_turn, turn = await runtime.prepare_chat(
        engagement_id=engagement.id,
        profile_id=profile.id,
        model=None,
        prompt="Map the application",
        chat_session_id=None,
        harness_session_id=None,
        mcp_server_ids=[],
    )
    session = await store.get(HarnessSession, turn.harness_session_id)
    specs = {
        "run_command": _runtime_spec("run_command"),
        "model.search": _runtime_spec("model.search"),
    }
    broker = _RecordingBroker(store, specs)
    runtime._gateway_oci_components[session.id] = SimpleNamespace(
        specs=specs,
        broker=broker,
        scope=None,
        workspace=tmp_path,
    )
    # The kernel attaches the index at startup, before any tool listing.
    index = _RankingIndex()
    runtime.tool_index = lambda: index
    try:
        listed = {
            item["name"]: item
            for item in (await runtime._gateway_catalog(session, turn=turn))["tools"]
        }
        runtime_names = {name for name in listed if name.startswith("runtime_")}
        assert any(name.endswith("run_command") for name in runtime_names)
        assert not any("model" in name for name in runtime_names)
        assert "model.search" in listed["tool_catalog.search"]["description"]
        # No per-tool receipt paragraph: the session instructions say it once.
        command = next(listed[name] for name in runtime_names)
        assert "output_preview" not in command["description"]

        # The gateway serves calls only for the session's running turn.
        runtime._active[session.id] = SimpleNamespace(turn_id=turn.id)

        # Harness searches rank with the same local embedding index as
        # provider chats, and find runtime tools as well as core ones.
        # Core tools run only while the harness and chat turns are live.
        from nebula.v3.domain import ChatTurn, ChatTurnStatus, HarnessTurnStatus
        from nebula.v3.harnesses import HarnessTurn

        for kind, ident, status in (
            (HarnessTurn, turn.id, HarnessTurnStatus.RUNNING),
            (ChatTurn, turn.chat_turn_id, ChatTurnStatus.ROUTING),
        ):
            current = await store.get(kind, ident)
            await store.update(
                kind,
                ident,
                {"status": status},
                expected_revision=current.revision,
            )
        found = await runtime._gateway_call(
            session, "tool_catalog.search", {"query": "graph objects"}
        )
        found = found["structuredContent"]
        assert found["search"] == "semantic"
        assert found["matches"][0]["name"] == "model.search"
        assert index.ranked == ["graph objects"]
        result = await runtime._gateway_call(
            session,
            "tool_catalog.call",
            {"name": "model.search", "arguments": {"query": "login"}},
        )
        # The vendor echoes the compact text it was given; Core still links
        # the event to the stored, complete receipt.
        seen = model_facing_gateway_result(result)
        assert "structuredContent" not in seen
        event = await runtime._record_tool_event(
            turn,
            session,
            HarnessEvent(
                type="tool_completed",
                item_id="call-echo",
                item_kind="tool",
                server_id="nebula",
                tool_name="tool_catalog.call",
                payload={"result": seen},
            ),
        )
    finally:
        await runtime.shutdown()

    stored = result["structuredContent"]
    assert event.tool_call_id == stored["tool_call_id"]
    assert event.payload["receipt"]["tool_name"] == "model.search"

    assert not result.get("isError"), result
    assert [call.tool_name for call in broker.calls] == ["model.search"]
    assert broker.calls[0].arguments == {"query": "login"}


def test_provider_chats_defer_research_result_tools_too():
    from nebula.v3.tool_catalog import (
        CatalogReceipt,
        catalog_instructions,
        deferrable_specs,
    )

    specs = command_specs()
    deferred = deferrable_specs(specs)
    assert {name for name in specs if name.startswith("research_result_")} <= set(
        deferred
    )
    assert "run_command" not in deferred
    text = catalog_instructions(
        CatalogReceipt(deferred=sorted(deferred)).model_dump(), specs
    )
    assert '"source":"Nebula"' in text.replace(" ", "")
