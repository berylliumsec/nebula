import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
from pathlib import Path

from nebula.v3.operator_help import (
    CORPUS_ID,
    operator_help_articles,
    search_operator_help,
)
from nebula.v3.domain import RiskClass
from nebula.v3.tool_failures import failure_receipt_text, tool_failure
from nebula.v3.tool_results import serialize_model_result
from nebula.v3.tools import ToolSpec
from scripts.context_retention_eval import DEFAULT_SEED, SCENARIOS, build_scenario


ROOT = Path(__file__).resolve().parents[2]


def test_bundled_operator_help_is_complete_auditable_and_documented():
    articles = operator_help_articles()

    assert CORPUS_ID == "nebula.operator-help/v1"
    assert [article.article_id for article in articles] == [
        "core-startup",
        "diagnostics",
        "runner-setup",
        "workstation-image",
        "human-terminal",
        "automation-runtime",
        "scope-approval",
        "provider-model",
        "reviewed-execution",
        "workspace-limits",
        "context-compaction",
        "migration-import-export",
        "mcp-servers",
        "release-boundary",
        "host-capacity",
    ]
    assert len({article.source_id for article in articles}) == len(articles)
    assert len({article.chunk_id for article in articles}) == len(articles)
    assert all(article.keywords and article.sources for article in articles)
    assert all(
        "Implementation references:" in article.reference_text for article in articles
    )

    guide = (ROOT / "docs/NEBULA3.md").read_text(encoding="utf-8")
    assert "Built-in operator help" in guide
    assert "../src/nebula/v3/operator_help.md" in guide


def test_host_capacity_help_explains_saved_deferral_and_recovery():
    matches = search_operator_help(
        ["Nebula chats and Butler jobs are queued because host CPU capacity is busy"]
    )
    article = next(
        match.article
        for match in matches
        if match.article.article_id == "host-capacity"
    )
    # Host pressure became saved, configurable thresholds in 8c49457 and #958
    # (0d95449): Butler reads host_pressure, and the old sampler wording is gone.
    assert "queues new work" in article.body
    assert "permits admission" in article.body
    assert "persist across restarts" in article.body
    assert "nebula.settings.api_request" in article.body
    assert "nebula.work.host_load" in article.body
    assert "nebula.global.host_pressure" in article.body
    assert "Unknown metrics do not count as pressure" in article.body


def test_operator_help_search_requires_product_or_failure_intent_and_ranks_details():
    assert search_operator_help(["What port is relevant?"]) == ()
    assert search_operator_help(["Nebula runner unavailable"], limit=0) == ()

    runner = search_operator_help(
        ["Nebula says no supported rootless container runner is available"]
    )
    terminal = search_operator_help(["terminal disconnected after ten minutes"])
    nmap = search_operator_help(["nmap failed with operation not permitted"])
    restore = search_operator_help(["How do I restore a Nebula zip export?"])
    mcp = search_operator_help(
        ["How do I import MCP servers from my claude_desktop_config.json?"]
    )

    assert runner[0].article.article_id == "runner-setup"
    assert terminal[0].article.article_id == "human-terminal"
    assert nmap[0].article.article_id == "human-terminal"
    assert restore[0].article.article_id == "migration-import-export"
    assert mcp[0].article.article_id == "mcp-servers"
    assert all(
        match.score >= 6 for match in [*runner, *terminal, *nmap, *restore, *mcp]
    )


def _articles(question: str) -> list[str]:
    return [
        match.article.article_id
        for match in search_operator_help(
            [question], limit=len(operator_help_articles())
        )
    ]


def test_one_strong_match_leaves_out_the_weakly_related_tail():
    # Every runbook shares product vocabulary, so each of these questions used
    # to pull in three to seven more articles that only mention its words.
    assert _articles(
        "Nebula says no rootless container runner is available. "
        "What should I check first?"
    ) == ["runner-setup"]
    assert _articles("nmap failed with operation not permitted") == ["human-terminal"]
    assert _articles("terminal disconnected after ten minutes") == ["human-terminal"]
    assert _articles("Why was my command denied by scope approval?") == [
        "scope-approval"
    ]
    assert _articles("Core is offline and the desktop is blank") == ["core-startup"]
    # A keyword inside another word ("apt" in "adapter") scores, but does not
    # put an article on topic.
    assert _articles("The adapter for the model provider failed") == ["provider-model"]
    # An observed failure, as final synthesis searches it, still finds its runbook.
    assert _articles(
        '{"error":"podman unavailable: no rootless runtime was detected"}'
    ) == ["runner-setup"]


def test_each_problem_a_question_names_keeps_its_runbook():
    assert _articles(
        "The terminal disconnected and importing MCP servers from "
        "claude_desktop_config.json failed"
    ) == ["mcp-servers", "human-terminal"]
    assert _articles(
        "The workstation image failed to build and the provider says model unavailable"
    ) == ["workstation-image", "provider-model"]
    assert _articles("context compaction failed and the terminal stopped") == [
        "context-compaction",
        "human-terminal",
    ]
    # Two equally strong matches on shared words alone are both kept.
    assert _articles(
        "The model provider returned 429 and the docker runner is unhealthy"
    ) == ["runner-setup", "provider-model"]
    # Restoring an export: the recovery runbook, and the release boundary that
    # says engagement bundle restore is not available.
    assert _articles("How do I restore a Nebula zip export?") == [
        "migration-import-export",
        "release-boundary",
    ]


def test_chat_sends_at_most_three_runbooks():
    from nebula.v3.chat import ChatService

    question = (
        "context compaction failed, terminal stopped, workstation image failed "
        "and model unavailable"
    )
    assert len(_articles(question)) == 4

    chunks = ChatService._retrieve_operator_help([question], token_budget=100_000)

    assert [chunk.citation.source_id for chunk in chunks] == [
        f"nebula-help:{article}" for article in _articles(question)[:3]
    ]


def test_ordinary_project_conversation_gets_no_operator_help():
    # The retention eval's turns are ordinary project conversation: status
    # notes that mention a storage migration and a vendor comparison, and
    # questions about planted facts. Their length made some runbook share
    # dozens of words with them, and the best of those was sent with two of
    # them (mcp-servers and runner-setup, about 5.6K characters).
    for name in SCENARIOS:
        for turn in build_scenario(name, DEFAULT_SEED).turns:
            assert _articles(turn.content) == [], (name, turn.role)
    assert (
        _articles(
            "Here is the storage migration plan for the audit log store: move to "
            "PostgreSQL next sprint, and keep the old export until the model "
            "review is done."
        )
        == []
    )
    assert _articles("What port is relevant?") == []


def test_a_postgresql_question_about_nebula_gets_the_migration_runbook():
    # PostgreSQL names the runbook's topic only beside a Nebula surface: a
    # project's own database is not a question about Nebula's.
    assert (
        _articles(
            "Our client's app runs PostgreSQL behind docker; the import job is fine."
        )
        == []
    )
    for question in (
        "move Nebula to PostgreSQL",
        "Move Nebula to PostgreSQL.",
        "How do I migrate Nebula from SQLite to PostgreSQL?",
        "How do I set up PostgreSQL for Nebula Core?",
        "Core cannot connect to PostgreSQL",
        "PostgreSQL migration failed",
    ):
        assert _articles(question) == ["migration-import-export"], question


def test_a_chatty_runbook_question_still_gets_its_runbook():
    assert _articles(
        "Hi! I've been trying all morning and I keep seeing that Nebula says no "
        "rootless container runner is available, even though I installed Docker "
        "yesterday following the guide. What should I check first?"
    ) == ["runner-setup"]
    assert _articles(
        "My terminal keeps disconnecting every ten minutes or so while I'm "
        "running long scans, is that expected?"
    ) == ["human-terminal"]
    assert _articles(
        "Can you help? The assistant says the model is unavailable for the "
        "provider I configured this morning."
    ) == ["provider-model"]
    assert _articles(
        "Why does my command keep waiting for approval? It is a simple port "
        "scan on the target in scope."
    ) == ["scope-approval"]


def test_a_failed_tool_receipt_is_searched_for_its_recovery_procedure():
    # Final synthesis searches Core's own receipts of the turn's failed steps.
    # They are not conversation and name no topic of their own; the failure is
    # the reason to look, and Settings > Diagnostics is where an error
    # reference is inspected.
    spec = ToolSpec(
        name="safe_read",
        description="Return one bounded value.",
        input_schema={
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        },
        output_schema={"type": "object", "additionalProperties": True},
        risk_class=RiskClass.LOCAL_READ,
    )
    receipt = serialize_model_result(
        tool_failure(
            spec,
            {"value": "a"},
            RuntimeError("the probe failed"),
            phase="after_execution",
            call_id="call-1",
        )
    )

    assert search_operator_help([receipt]) == ()
    observed = search_operator_help(
        [failure_receipt_text(receipt)], observed_failure=True
    )
    assert observed[0].article.article_id == "diagnostics"


async def test_chat_attaches_no_help_to_a_status_note_but_keeps_it_for_a_failed_step(
    tmp_path,
):

    from nebula.v3.chat import ChatCompletionRequest, ChatService
    from nebula.v3.domain import Engagement
    from nebula.v3.providers import ToolCall
    from nebula.v3.storage import NebulaStore
    from tests.v3.test_chat import FakeProvider, _profile
    from tests.v3.test_chat_tool_loop import RecordingBroker, _prepared, _response

    store = NebulaStore(tmp_path / "status-note.db")
    engagement = await store.create(Engagement(id="eng-notes", name="Status notes"))
    profile = await store.create(_profile(local=True))
    provider = FakeProvider(profile.id, local=True)
    note = build_scenario("s1", DEFAULT_SEED).turns[0].content
    prepared = await ChatService(store, provider_factory=lambda _: provider).prepare(
        ChatCompletionRequest(
            engagement_id=engagement.id,
            provider_id=profile.id,
            include_knowledge=False,
            messages=[{"role": "user", "content": note}],
        )
    )
    assert prepared.citations == []
    assert prepared.reference_material == ""
    assert prepared.model_request.messages[-1].content == note

    class FailingBroker(RecordingBroker):
        async def execute(self, invocation, scope, *, approval=None):
            del scope, approval
            self.calls.append(invocation)
            raise RuntimeError("the probe failed")

    _, service, turn, scripted = await _prepared(
        tmp_path / "failed-step",
        [
            _response(
                calls=[
                    ToolCall(id="call-1", name="safe_read", arguments={"value": "a"})
                ]
            ),
            _response(),
            _response(text="The read failed."),
        ],
        FailingBroker(),
    )
    completion = await service.complete(turn)

    assert [citation.source_id for citation in completion.citations] == [
        "nebula-help:diagnostics"
    ]
    final = [request for request in scripted.requests if not request.metadata]
    assert "nebula-help:diagnostics" in (final[-1].instructions or "")


async def _prepare_with_selection(tmp_path, question: str, selected: str):
    import hashlib

    from nebula.v3.chat import ChatCompletionRequest, ChatService
    from nebula.v3.domain import Engagement
    from nebula.v3.storage import NebulaStore
    from tests.v3.test_chat import FakeProvider, _profile

    store = NebulaStore(tmp_path / "selection.db")
    engagement = await store.create(Engagement(id="eng-selection", name="Selection"))
    profile = await store.create(_profile(local=True))
    provider = FakeProvider(profile.id, local=True)
    return await ChatService(store, provider_factory=lambda _: provider).prepare(
        ChatCompletionRequest(
            engagement_id=engagement.id,
            provider_id=profile.id,
            include_knowledge=False,
            messages=[{"role": "user", "content": question}],
            context_attachments=[
                {
                    "source_kind": "document",
                    "source_label": "Selected text",
                    "text": selected,
                    "sha256": hashlib.sha256(selected.encode("utf-8")).hexdigest(),
                }
            ],
        )
    )


async def test_selected_context_neither_hides_nor_invents_a_runbook_question(tmp_path):
    # Whether a turn is about operating Nebula is decided by the operator's
    # own words. A large selection used to dilute a runbook question below
    # the topic share, and a selection that mentions a runner must not turn
    # an ordinary note into one.
    note = build_scenario("s1", DEFAULT_SEED).turns[0].content
    selection = (note * 2)[:9_000]
    question = (
        "Nebula says no rootless container runner is available. "
        "What should I check first?"
    )

    prepared = await _prepare_with_selection(tmp_path / "question", question, selection)

    assert [item.source_id for item in prepared.citations] == [
        "nebula-help:runner-setup"
    ]
    current = prepared.model_request.messages[-1].content
    assert isinstance(current, str) and "BEGIN SELECTED CONTEXT" in current

    ordinary = await _prepare_with_selection(
        tmp_path / "note",
        "Keep this for later.",
        "Runner unavailable: the rootless docker runner was not detected on the "
        "build host, so the podman machine took over.",
    )

    assert ordinary.citations == []
    assert ordinary.reference_material == ""


def _receipt(name: str, error: BaseException) -> str:
    spec = ToolSpec(
        name=name,
        description="Run one bounded command.",
        input_schema={
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
        output_schema={"type": "object", "additionalProperties": True},
        risk_class=RiskClass.LOCAL_READ,
    )
    return serialize_model_result(
        tool_failure(
            spec,
            {"command": "ls"},
            error,
            phase="after_execution",
            call_id="call-1",
        )
    )


def test_a_failure_receipt_is_searched_by_what_it_says_not_its_schema():
    from nebula.v3.tool_failures import failure_receipt_text

    receipt = _receipt("run_command", RuntimeError("the probe failed"))
    # The receipt repeats the tool's input schema for the model. Searched
    # whole, its words ("properties", "required", "type") ranked the MCP
    # article above the one about the failure.
    whole = search_operator_help([receipt], limit=8, observed_failure=True)
    assert whole[0].article.article_id == "mcp-servers"

    text = failure_receipt_text(receipt)
    assert text is not None
    assert "could not complete" in text
    assert "properties" not in text
    assert [
        match.article.article_id
        for match in search_operator_help([text], limit=8, observed_failure=True)
    ] == ["diagnostics"]
    # Anything that is not a failure receipt is searched as it is.
    assert failure_receipt_text('{"result_count": 1}') is None
    assert failure_receipt_text("nmap: operation not permitted") is None


async def test_a_failed_step_is_answered_with_its_runbook_and_not_the_mcp_article(
    tmp_path,
):

    from tests.v3.test_chat_tool_loop import RecordingBroker, _prepared, _response
    from nebula.v3.providers import ToolCall

    class FailingBroker(RecordingBroker):
        async def execute(self, invocation, scope, *, approval=None):
            del scope, approval
            self.calls.append(invocation)
            raise RuntimeError("the probe failed")

    store, service, prepared, scripted = await _prepared(
        tmp_path,
        [
            _response(
                calls=[
                    ToolCall(id="call-1", name="safe_read", arguments={"value": "a"})
                ]
            ),
            _response(),
            _response(text="The read failed."),
        ],
        FailingBroker(),
    )
    # A window large enough that the help budget never trims what matched.
    prepared.provider_profile = prepared.provider_profile.model_copy(
        update={
            "metadata": {
                "model_descriptors": [
                    {
                        "id": "model-a",
                        "context_window": 200_000,
                        "max_output_tokens": 4_096,
                    }
                ]
            }
        }
    )

    completion = await service.complete(prepared)

    assert [citation.source_id for citation in completion.citations] == [
        "nebula-help:diagnostics"
    ]


FAILURE_LOG = "\n".join(
    [
        "2026-09-26T10:00:01Z automation task queued",
        "2026-09-26T10:00:02Z preparing workspace",
        "Error: podman unavailable: no rootless runtime was detected",
        "2026-09-26T10:00:03Z task ended",
    ]
)


async def test_a_troubleshooting_question_about_a_selected_nebula_failure_gets_its_runbook(
    tmp_path,
):
    from nebula.v3.operator_help import help_subject

    # The operator's words name nothing of Nebula; the failure is in what
    # they selected, and they ask about it.
    prepared = await _prepare_with_selection(
        tmp_path / "log", "why does this fail?", FAILURE_LOG
    )
    assert [item.source_id for item in prepared.citations] == [
        "nebula-help:runner-setup"
    ]

    # A large selection does not drown the one failing line in it.
    note = build_scenario("s1", DEFAULT_SEED).turns[0].content
    selection = (
        note[:4_000]
        + "\nWorkstation image preparation failed: image pull failed (exit 1).\n"
        + note[4_000:8_000]
    )
    prepared = await _prepare_with_selection(
        tmp_path / "large", "what's wrong here?", selection
    )
    assert [item.source_id for item in prepared.citations] == [
        "nebula-help:workstation-image"
    ]

    # Only the failing lines join the operator's words, a few at most.
    assert help_subject("why does this fail?", [FAILURE_LOG]) == [
        "why does this fail?",
        "Error: podman unavailable: no rootless runtime was detected",
    ]
    many = "\n".join(f"runner {index} unavailable" for index in range(20))
    assert len(help_subject("why?", [many])) == 6


async def test_a_selection_joins_the_subject_only_for_a_nebula_failure_question(
    tmp_path,
):
    from nebula.v3.operator_help import help_subject

    # Not a troubleshooting question: the operator's words alone decide.
    assert help_subject("Summarise this selection.", [FAILURE_LOG]) == [
        "Summarise this selection."
    ]
    summary = await _prepare_with_selection(
        tmp_path / "summary", "Summarise this selection.", FAILURE_LOG
    )
    assert summary.citations == []

    # A failure of the operator's own project, named without a Nebula
    # surface, stays theirs.
    build = await _prepare_with_selection(
        tmp_path / "build",
        "why does this fail?",
        "docker build failed: missing base image python:3.12-slim",
    )
    assert build.citations == []

    # A question about a selection that reports no failure.
    note = build_scenario("s1", DEFAULT_SEED).turns[0].content
    ordinary = await _prepare_with_selection(
        tmp_path / "ordinary", "why does this fail?", note[:6_000]
    )
    assert ordinary.citations == []


pytestmark = pytest.mark.anyio
