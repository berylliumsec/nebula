from __future__ import annotations

import sqlite3

import pytest

from nebula.v3.knowledge_index import ChromaKnowledgeIndex
from nebula.v3.product_knowledge import search_product_knowledge


@pytest.fixture(scope="module", autouse=True)
def generated_index():
    from scripts.build_product_knowledge import ensure

    ensure()


def test_packaged_product_index_has_current_source_digest():
    from scripts.build_product_knowledge import (
        OUTPUT,
        database_bytes,
        source_digest,
        source_paths,
    )

    with sqlite3.connect(":memory:") as connection:
        connection.deserialize(database_bytes())
        metadata = dict(connection.execute("SELECT key, value FROM metadata"))
        count = connection.execute("SELECT count(*) FROM passages").fetchone()[0]
    assert metadata["schema"] == "nebula.product-knowledge/v2"
    assert metadata["source_digest"] == source_digest(source_paths())
    assert count == int(metadata["passage_count"])
    # A sanity range: a broken splitter yields a handful of passages or
    # thousands of fragments, and dense search scans every one. The file size
    # below is the real budget as the guides grow.
    assert 50 <= count <= 1_000
    # The public commit guard refuses files over 1,024,000 bytes; split the
    # index before it outgrows this margin.
    assert OUTPUT.stat().st_size < 1_020_000
    assert OUTPUT.read_text(encoding="ascii").startswith(
        "# Generated SQLite index; zlib plus base85;"
    )


def test_product_help_discovers_next_turn_mcp_context_choices(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "excluded_mcp_server_ids mcp_context_mode next turn MCP tool schemas"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "excluded_mcp_server_ids" in text
    assert "mcp_context_mode" in text
    assert "next turn" in text


def test_product_help_explains_claude_account_folders(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "separate Claude account folder CLAUDE_CONFIG_DIR claude login"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "CLAUDE_CONFIG_DIR=<folder> claude login" in text


def test_product_help_explains_adding_a_claude_harness(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge("Add Claude harness login API key")
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "add claude" in text
    assert "/login" in text
    assert "managed approvals" in text


def test_product_help_explains_butler_check_stage_labels(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler check stage label Uncertain Needs you Investigating Resolved"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "core could not confirm the repair" in text
    assert "open butler check" in text


def test_product_help_finds_running_butler_check_timer(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge("Butler check-ins running scheduled check elapsed timer")
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "running scheduled check and its elapsed time" in text


def test_product_help_finds_late_butler_check_replies(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge("Butler check-ins late reply after check closed")
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "main agent replied after it closed" in text


def test_product_help_finds_scheduled_check_goal_and_overlap_rule(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler scheduled check goal BUTLER.md overlapping checks"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "/settings#butler-check-interval-settings" in text
    assert "active butler check goal prevents overlapping checks" in text
    assert "/settings#butler-instructions-settings" in text


def test_product_help_finds_goal_models_by_work_stage(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Which model do goals use at each Work stage goal models BUTLER.md template"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "/settings#butler-goal-models-settings" in text
    assert "{{nebula.goal_models}}" in text


def test_product_help_finds_subagent_tiers_and_the_bulk_check_in(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Send proofs to a stronger subagent model and bulk sweeps to a cheap one; deep tier"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "/settings#butler-goal-models-settings" in text
    assert "bulk check-in" in text


def test_product_help_finds_a_stage_that_opens_its_own_goal(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Make work at a stage open as a goal of its own after a reviewer confirms the entry condition"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "entry_check" in text
    assert "goal of its own" in text


def test_product_help_finds_goal_runtime_lock(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Ask Butler to pin a goal to its model so quota moves leave it alone"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "/settings#butler-goal-models-settings" in text
    assert "pinned by butler" in text


def test_product_help_explains_butler_supervisor_powers(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How do I turn on Butler supervisor powers shell runner kill switch"
    )
    text = " ".join(" ".join(str(item["text"]) for item in matches).lower().split())
    assert "nebula_butler_supervisor_enabled=1" in text
    assert "kill switch" in text
    assert "independent-review" in text


def test_product_help_explains_a_chats_project_work_stage(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "What does the stage label on a conversation mean? Work stage assigned Work item"
    )
    text = " ".join(" ".join(str(item["text"]) for item in matches).lower().split())
    assert "conversation stage labels" in text
    assert "work item assigned to that chat" in text
    assert "most recently updated" in text
    assert "subproject without its own stages uses its nearest parent's" in text
    assert "subprojects list" in text


def test_product_help_explains_never_permission_bypass(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Project tool approval policy never permission bypass scope restrictions"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "never" in text
    assert "bypass" in text
    assert "scope restrictions" in text


def test_product_help_says_how_to_stop_host_pressure_holding_turns(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "chat never starts waiting for host pressure turn off a check"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "100% turns a check off" in text
    assert "host pressure admission" in text


def test_product_help_explains_the_idle_project_worker_grace(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "how long does an idle project worker stay before it retires"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "NEBULA_IDLE_WORKER_GRACE_SECONDS" in text


def test_product_help_explains_that_an_open_project_keeps_its_worker(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "why do a project's notes load without an open chat view lease"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "view lease" in text


def test_product_help_explains_safe_project_runtime_recovery(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "automatic project runtime recovery unknown tool effects"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "recovery" in text and "operator review" in text
    assert "paused" in text and "never" in text


def test_product_search_finds_enforced_memory_budgets_and_butler_actions(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge("memory budgets swap reserve worker limits")
    assert any(item["source"] == "docs/MEMORY_BUDGETS.md" for item in matches)
    actions = search_product_knowledge(
        "verify_memory_job memory_usage set_memory_budget"
    )
    assert any("verify_memory_job" in item["text"] for item in actions)


def test_product_search_finds_linked_memory_and_its_butler_actions(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge("linked memory shadow curation completed goals")
    assert any(item["source"] == "docs/LINKED_MEMORY.md" for item in matches)
    actions = search_product_knowledge("set_linked_memory expected_revision read-back")
    assert any("set_linked_memory" in item["text"] for item in actions)


def test_product_search_explains_search_service_memory_and_daemon_dependency(
    monkeypatch,
):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "web_search_service persistent search per-query reservation"
    )
    content = "\n".join(item["text"] for item in matches)
    assert "512 MiB" in content and "per-query" in content
    matches = search_product_knowledge(
        "search image download build daemon memory runner cached"
    )
    content = "\n".join(item["text"] for item in matches)
    assert "cached" in content and "daemon" in content and "held" in content
    matches = search_product_knowledge("searxng memory budget")
    assert any("memory-budget-settings" in item["text"] for item in matches)


def test_product_help_explains_durable_provider_tool_context(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "loaded schemas compaction reconnect Core restart canonical definition"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "compaction" in text and "complete" in text and "restart" in text
    matches = search_product_knowledge(
        "Jev optional eligible absent current complete digest"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "jev" in text and "optional" in text and "digest" in text


def test_product_help_explains_authoritative_native_instruction_versions(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "standing instructions authoritative native context compaction reconnect"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "authoritative" in text and "lossy summary" in text
    assert "stateless" in text and "fresh" in text


def test_product_help_finds_canonical_host_settings_and_search(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "canonical Core host Settings public web search saved engines pending receipt"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "canonical" in text and "pending" in text and "saved engines" in text


def test_product_search_finds_core_performance_telemetry(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Core performance bottlenecks latency SQL worker queue event loop"
    )
    content = "\n".join(str(item["text"]) for item in matches)
    assert "diagnostics/performance" in content
    assert "performance.json" in content


def test_product_search_finds_chat_turn_time_breakdown(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "slow chat turn time to first token where did the time go model tools queued"
    )
    content = "\n".join(str(item["text"]) for item in matches)
    assert "diagnostics/performance/turns" in content


def test_product_search_finds_postgresql_migration_and_offline_cutover(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    for question in (
        "How do I migrate my existing SQLite Core database to PostgreSQL?",
        "PostgreSQL migrate-to-postgresql empty target verification recovery",
    ):
        matches = search_product_knowledge(question)
        content = "\n".join(str(item["text"]) for item in matches)
        assert "migrate-to-postgresql" in content
        assert "empty" in content.lower()
        assert "data directory" in content.lower()


def test_product_search_finds_headless_core_and_paired_butler_cli(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    for question, expected in (
        ("How can I chat with Butler from a paired CLI terminal?", "nebula-chat"),
        ("Run Nebula Core headless without a desktop or browser", "headless"),
        ("Create a terminal pairing invitation on the Core host", "invite"),
        (
            "Use a lightweight Python terminal client for remote agent conversations",
            "nebula-client",
        ),
        ("Choose skills and goals from the terminal Assistant shell", "shell"),
        ("Full-screen terminal chat F4 commands activity", "F4"),
        (
            "What should I do after a nebula-chat goal action times out?",
            "/goal show",
        ),
        ("How do I see selectable slash commands in nebula-chat?", "type `/`"),
        ("How can I tell which nebula-chat conversations are running or idle?", "RUN"),
        (
            "Does nebula-chat show feedback while opening a selected conversation?",
            "animate",
        ),
        (
            "How do I change several settings in nebula-chat without reopening the menu?",
            "menu stays open after each change",
        ),
        (
            "How often does nebula-chat poll the selected chat status?",
            "Only the selected",
        ),
        (
            "How can I select and copy text from the nebula-chat screen?",
            "F12 Copy temporarily disables mouse reporting",
        ),
        (
            "nebula-chat standing tool-result consent",
            "standing tool-result consent",
        ),
    ):
        matches = search_product_knowledge(question)
        assert any(expected in str(item["text"]) for item in matches), question


def test_product_passages_keep_short_sentences_at_chunk_boundaries(
    tmp_path, monkeypatch
):
    from scripts import build_product_knowledge as builder

    monkeypatch.setattr(builder, "ROOT", tmp_path)
    source = tmp_path / "guide.md"
    sentence = "Butler can save a different main harness and provider subagent on the same chat."
    source.write_text(
        "# Assistant\n\n" + "Previous instruction. " * 62 + sentence,
        encoding="utf-8",
    )

    entries = builder.passages([source])
    assert len(entries) == 2
    assert any(sentence in text for _, _, _, text in entries)
    assert all(
        len(text) <= builder.MAX_CHARS + len("Assistant\n\n")
        for _, _, _, text in entries
    )


def test_product_passages_keep_phrases_words_and_code_whole(tmp_path, monkeypatch):
    from scripts import build_product_knowledge as builder

    monkeypatch.setattr(builder, "ROOT", tmp_path)
    source = tmp_path / "guide.md"
    source.write_text(
        "# Setup\n\nTurn on **Delegate longer\nwork to subagents** here.\n"
        "- first item\n  continues\n- second item\n\n"
        "```sh\n# not a heading\nrun one\n\nrun two\n```\n\n"
        + "Uncommonly-long-token " * 200,
        encoding="utf-8",
    )
    entries = builder.passages([source])
    assert {heading for _, _, heading, _ in entries} == {"Setup"}
    assert "**Delegate longer work to subagents** here." in entries[0][3]
    assert "\n- first item continues\n- second item" in entries[0][3]
    assert "# not a heading\nrun one\n\nrun two" in entries[0][3]
    for _, _, _, text in entries[1:]:
        assert text.startswith("Setup\n\nUncommonly-long-token")
        assert text.endswith("Uncommonly-long-token")


def test_changed_passage_splitter_rebuilds_the_index(tmp_path, monkeypatch):
    from scripts import build_product_knowledge as builder

    before = builder.source_digest([])
    changed = tmp_path / "builder.py"
    changed.write_text("# another splitter", encoding="utf-8")
    monkeypatch.setattr(builder, "__file__", str(changed))
    assert builder.source_digest([]) != before


def test_product_search_matches_word_stems_and_key_names(monkeypatch):
    from nebula.v3 import product_knowledge

    texts = [
        "Archiving old threads keeps them in the project",
        "Press F4 for the menu",
        "See and get what you want from every other thing",
    ]
    rows = tuple(
        {"rowid": n, "id": str(n), "source_path": "g", "heading": "", "text": text}
        for n, text in enumerate(texts, 1)
    )
    monkeypatch.setattr(product_knowledge, "_rows", lambda: rows)
    product_knowledge._lexical_bytes.cache_clear()
    try:
        ranks = product_knowledge._lexical_ranks
        assert ranks("How do I see an archived thread?") == {1: 0}
        assert ranks("What does F4 do?") == {2: 0}
        assert ranks("How can I get this?") == {}
    finally:
        product_knowledge._lexical_bytes.cache_clear()


def test_product_search_finds_docker_host_access_guidance(monkeypatch):
    # Search must work without a warmed embedding model or a network request.
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Why can't my assistant edit a host file in Docker mode?"
    )
    assert matches
    assert any(
        "docker" in str(item["text"]).lower() and "host" in str(item["text"]).lower()
        for item in matches
    )
    assert all(
        str(item["source"]).startswith(
            ("docs/", "README.md", "ui/src/settingsCatalog.ts")
        )
        for item in matches
    )
    assert search_product_knowledge(" ") == []


def test_product_search_finds_other_operator_destinations(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    for question, destination in (
        ("How do I pair a phone with Nebula?", "Paired devices"),
        ("Where do I configure an MCP server?", "MCP servers"),
        (
            "Where is project policy and network scope?",
            "Project policy and network scope",
        ),
        ("Where do I connect a storage webhook?", "Storage sources"),
    ):
        matches = search_product_knowledge(question)
        assert any(item["heading"] == destination for item in matches), question


def test_product_search_explains_mcp_directory_and_full_schema_cost(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "MCP tool directory on demand checked servers always loaded full schemas"
    )
    assert any(
        "compact" in str(item["text"]).lower()
        and "full" in str(item["text"]).lower()
        and "schema" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_explains_harness_goal_blocking(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Why does blocking a Work item not stop Core goal continuation?"
    )
    assert any(
        "goal.block" in str(item["text"]) and "work item" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_explains_goal_operator_action_requests(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How does a goal agent ask me to power-cycle a device instead of writing NEEDS YOU?"
    )
    assert any(
        "goal.request_operator_action" in str(item["text"])
        and "needs you" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_explains_approving_a_needs_you_request(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How do I approve or deny a Needs you request on the Butler board?"
    )
    content = "\n".join(str(item["text"]) for item in matches)
    assert "approve_change" in content and "**Deny**" in content


def test_product_search_explains_the_macos_memory_watchdog(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Why does my Mac SSH host show a Watchdog limit instead of a memory limit?"
    )
    content = "\n".join(str(item["text"]) for item in matches)
    assert "best-effort watchdog" in content and "kernel containment" in content


def test_product_search_finds_nebula_wide_butler_instructions(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Where do I put the Nebula-wide BUTLER.md instructions for idle projects?"
    )
    assert any(
        ".butler/BUTLER.md" in str(item["text"]) and "five minutes" in str(item["text"])
        for item in matches
    )


def test_product_search_explains_where_butler_check_summaries_post(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Why does my main Butler chat show check summaries, and how do I choose "
        "which chat receives them?"
    )
    assert any(
        "Post check summaries" in str(item["text"]) and "No change" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_direct_butler_editor_navigation(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How do I edit Butler instructions from the Settings popup?"
    )
    assert any(
        "butler" in str(item["text"]).lower()
        and "code editor" in str(item["text"]).lower()
        and "settings popup" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_explains_butler_conversation_grouping(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Where are chats Butler creates in Workbench conversations?"
    )
    assert any(
        "chats Butler creates appear below Butler" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_chat_planning_guidance(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Where is Ask for a plan first and can Butler request one?"
    )
    assert any(
        item["heading"] == "Assistant harnesses"
        and "ask for a plan" in str(item["text"]).lower()
        and "/settings#harness-settings" in str(item["text"])
        for item in matches
    )
    assert any(
        "planning_enabled" in str(item["text"])
        or "Assistant settings" in str(item["text"])
        for item in matches
    )
    codex_matches = search_product_knowledge(
        "Can providers, Codex and Grok share an advisory plan without blocking tools and give it to subagents?"
    )
    assert any(
        "Provider, Codex, and Grok agents" in str(item["text"])
        and "normal tools remain available" in str(item["text"])
        for item in codex_matches
    )
    grok_matches = search_product_knowledge(
        "Can Butler switch the main agent to Grok while keeping advisory planning and a provider subagent?"
    )
    assert any(
        "Butler can save the main runtime" in str(item["text"])
        and "provider or harness child runtime independently on the same chat"
        in str(item["text"])
        for item in grok_matches
    )


def test_product_search_finds_butler_goal_handoff(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How does Butler hand off a paused harness planning goal to DeepSeek?"
    )
    assert any("nebula.global.handoff_goal" in str(item["text"]) for item in matches)


def test_product_search_explains_pins_flags_and_butler_archive(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Where are pinned flagged chats and archived Butler chats?"
    )
    assert any(
        "Butler's own collapsed Archived section" in str(item["text"])
        and "pin or flag one chat" in str(item["text"])
        for item in matches
    )


def test_product_search_explains_bulk_chat_actions(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How do I select multiple chats and bulk archive or delete them?"
    )
    assert any(
        "Select conversations loads the full project chat list" in str(item["text"])
        and "Delete permanently" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_goal_resume_instruction_editor(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge("Where do I edit a goal resume instruction?")
    assert any(
        "Edit a goal's resume instruction" in str(item["text"]) for item in matches
    )


def test_product_search_explains_goal_closure_review(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How do I review an agent's goal completion before the goal closes?"
    )
    assert any(
        "Review a goal's completion" in str(item["text"])
        and "Approve completion" in str(item["text"])
        for item in matches
    )


def test_product_search_explains_core_goal_capacity_recovery(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Does Core retry a harness goal when the model is overloaded?"
    )
    assert any(
        "Recover a harness goal from model capacity" in str(item["text"])
        and "policy refusal" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_butler_work_agent_access_and_history(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    access = search_product_knowledge(
        "Can Butler disable Work agent tools for a project?"
    )
    assert any("nebula.work.set_work_setting" in str(item["text"]) for item in access)
    history = search_product_knowledge(
        "How does Butler read older Work check-in history?"
    )
    assert any("nebula.work.work_updates" in str(item["text"]) for item in history)


def test_product_search_finds_work_stages_and_their_butler_tools(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    define = search_product_knowledge("How do I define Work stages for a project?")
    assert any("nebula.work.set_work_stages" in str(item["text"]) for item in define)
    gaps = search_product_knowledge(
        "Which projects are missing a stage on All projects?"
    )
    assert any("Missing a stage" in str(item["text"]) for item in gaps)
    inherited = search_product_knowledge(
        "Do subprojects use their parent project's Work stages?"
    )
    assert any("nearest parent's" in str(item["text"]) for item in inherited)
    rollup = search_product_knowledge(
        "How many subprojects reached each stage on a parent project?"
    )
    assert any("Subprojects by stage" in str(item["text"]) for item in rollup)
    outcome = search_product_knowledge(
        "How do I close a Work item with an outcome and reason, and why can't a parent close?"
    )
    assert any("final outcome" in str(item["text"]) for item in outcome)
    derived = search_product_knowledge("How is a project's stage derived?")
    assert any("most advanced" in str(item["text"]) for item in derived)


def test_product_search_finds_butler_chat_rewind_guidance(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler rewind an older chat message and send a replacement?"
    )
    assert any(
        "nebula.work.chat_messages" in str(item["text"])
        and "nebula.work.rewind_chat" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_butler_notebook_guidance(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How does Butler edit a project Notebook cell and check Host consent?"
    )
    assert any(
        "nebula.notebook" in str(item["text"]) and "Host consent" in str(item["text"])
        for item in matches
    )
    runs = search_product_knowledge(
        "How does Butler execute an exact Notebook cell, check uncertain runs and interrupt it?"
    )
    assert any(
        "nebula.notebook.execute" in str(item["text"])
        and "nebula.notebook.recent_runs" in str(item["text"])
        and "nebula.notebook.interrupt" in str(item["text"])
        for item in runs
    )
    resources = search_product_knowledge(
        "Can Butler install an exact Notebook package and restart the current kernel?"
    )
    assert any(
        "installed_package" in str(item["text"])
        and "kernel_status" in str(item["text"])
        and "name==version" in str(item["text"])
        for item in resources
    )
    file_index = search_product_knowledge(
        "Can Butler connect and remove the project's Notebook file index without seeing the host path?"
    )
    assert any(
        "file_index_status" in str(item["text"])
        and "requesting browser" in str(item["text"])
        for item in file_index
    )


def test_product_search_finds_butler_project_lifecycle_and_confirmation(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler archive restore or delete a project with confirmation?"
    )
    assert any(
        "nebula.projects.list" in str(item["text"])
        and "confirmations" in str(item["text"])
        for item in matches
    )
    retry = search_product_knowledge("Butler create receipt retry ID")
    assert any(
        "request fingerprint" in str(item["text"])
        and "same transaction" in str(item["text"])
        for item in retry
    )
    linked = search_product_knowledge(
        "Can Butler create a linked project using a Nebula host folder?"
    )
    assert any(
        "nebula.projects.create_linked" in str(item["text"])
        and "host folder picker" in str(item["text"])
        for item in linked
    )
    relink = search_product_knowledge(
        "Can Butler relink an existing project to another host folder?"
    )
    assert any(
        "nebula.projects.relink" in str(item["text"])
        and "existing project" in str(item["text"])
        for item in relink
    )


def test_product_search_finds_butler_scoped_browser_mission(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler start a scoped browser automation mission for my project?"
    )
    assert any(
        "nebula.work.browser_sessions" in str(item["text"])
        and "nebula.work.start_mission" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_butler_device_transcript_export(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How does Butler export a chat transcript on my browser?"
    )
    assert any(
        "nebula.chats.export" in str(item["text"])
        and "requesting browser" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_butler_storage_token_handoff(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler rotate or revoke a storage source token on this device?"
    )
    assert any(
        "storage" in str(item["text"]).lower()
        and "requesting browser" in str(item["text"]).lower()
        and "token" in str(item["text"]).lower()
        for item in matches
    )
    configuration = search_product_knowledge(
        "Can Butler change a storage source reporting interval and edit its callback credential?"
    )
    assert any(
        "reporting" in str(item["text"]).lower()
        and "callback" in str(item["text"]).lower()
        and "requesting device" in str(item["text"]).lower()
        for item in configuration
    )


def test_product_search_finds_butler_device_pairing_boundary(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How can Butler pair a phone and revoke a paired device without seeing the pairing link?"
    )
    assert any(
        "paired" in str(item["text"]).lower()
        and "browser" in str(item["text"]).lower()
        and "pairing link" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_finds_butler_write_only_credentials(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler create a write-only credential without seeing the secret?"
    )
    assert any(
        "write-only" in str(item["text"]).lower()
        and "browser" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_finds_private_typesafe_and_vpn_handoffs(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How can Butler open private TypeSafe, VPN and MCP configuration import?"
    )
    assert any(
        all(
            word in " ".join(str(item["text"]).lower().split())
            for word in ("typesafe", "vpn", "mcp", "requesting browser", "private")
        )
        for item in matches
    )


def test_product_search_finds_butler_provider_credential_attachment(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler attach a saved credential reference to an OpenRouter provider?"
    )
    assert any(
        "provider" in str(item["text"]).lower()
        and "credential" in str(item["text"]).lower()
        and "browser" in str(item["text"]).lower()
        and "revision" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_finds_butler_harness_credential_attachment(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler attach a credential reference to an Assistant harness?"
    )
    assert any(
        "harness" in str(item["text"]).lower()
        and "credential" in str(item["text"]).lower()
        and "browser" in str(item["text"]).lower()
        and "revision" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_finds_butler_mcp_credential_attachment(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler attach a saved credential to an MCP server HTTP header?"
    )
    assert any(
        "mcp" in str(item["text"]).lower()
        and "credential" in str(item["text"]).lower()
        and "browser" in str(item["text"]).lower()
        for item in matches
    )
    scoped = search_product_knowledge(
        "Can Butler export or probe an MCP profile owned by another project?"
    )
    assert any(
        "selected project" in str(item["text"]).lower()
        and "ownership" in str(item["text"]).lower()
        and "probe" in str(item["text"]).lower()
        for item in scoped
    )


def test_product_search_finds_butler_integration_profile_lifecycle(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler create rename or delete an integration provider profile at its current revision?"
    )
    assert any(
        "profile" in str(item["text"]).lower()
        and "revision" in str(item["text"]).lower()
        and "read" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_finds_butler_runtime_trust_boundaries(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler runner executable trust and SSH standing Allow approval metadata revision"
    )
    assert any(
        "standing" in str(item["text"]).lower()
        and "browser" in str(item["text"]).lower()
        and "revision" in str(item["text"]).lower()
        for item in matches
    )
    consent = search_product_knowledge(
        "Butler follow-up cloud consent backend identity body expected_revision requesting browser"
    )
    assert any(
        "consent" in str(item["text"]).lower()
        and "backend" in str(item["text"]).lower()
        and "revision" in str(item["text"]).lower()
        for item in consent
    )


def test_product_search_finds_butler_project_sources_lifecycle(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler add a project source URL, reindex it or remove it at its current revision?"
    )
    assert any(
        "nebula.sources" in str(item["text"]).lower()
        and "browser" in str(item["text"]).lower()
        and "revision" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_explains_butler_host_policy_consent(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler grant the first Host access acknowledgment through the generic project policy Settings API?"
    )
    assert any(
        "host" in str(item["text"]).lower()
        and "requesting" in str(item["text"]).lower()
        and "consent" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_finds_butler_project_notes_lifecycle(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler create edit or delete a project note linked to a report?"
    )
    assert any(
        "notes" in str(item["text"]).lower()
        and "revision" in str(item["text"]).lower()
        and "report" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_says_butler_saves_terminal_notes_in_core(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler save a project note from the terminal or Workbench chat, and delete it there?"
    )
    text = " ".join(" ".join(str(item["text"]).split()) for item in matches)
    assert "creates or edits exact note fields in Core" in text
    assert "Core reads saved fields and links back" in text
    assert "Butler reports that the note was not deleted" in text


def test_product_search_explains_manual_note_review_and_saved_provenance(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "manual execution note draft harness operator acceptance Project Notes"
    )
    text = " ".join(" ".join(str(item["text"]).split()) for item in matches)
    assert "manual draft remains ready" in text
    assert "explicit operator acceptance" in text
    assert "operator-accepted" in text
    assert "Butler's note catalog" in text


def test_product_search_finds_butler_diagnostics_export(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler export a diagnostics support ZIP without seeing log bytes?"
    )
    assert any(
        "diagnostics" in str(item["text"]).lower()
        and "ZIP" in str(item["text"])
        and "browser" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_finds_butler_report_drafts_and_operator_signoff(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler create a report draft and sign off or export its PDF?"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "nebula.reports" in text
    assert "operator" in text.lower()
    assert "requesting" in text.lower()


def test_product_search_finds_butler_terminal_stop_boundary(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler list terminal sessions and stop a project terminal?"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "nebula.terminal.list" in text
    assert "nebula.terminal.stop" in text
    assert "WebSocket ticket" in text
    assert "requesting browser" in text


def test_product_search_finds_butler_report_deletion_boundary(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler delete a draft report and what if it has a saved PDF render?"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "nebula.reports.delete" in text
    assert "render" in text
    assert "signed" in text


def test_product_search_finds_butler_report_note_transform_review(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler transform a linked report note with AI and save the reviewed section?"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "nebula.reports.transform_note" in text
    assert "cloud consent" in text
    assert "review" in text


def test_product_search_finds_butler_evidence_file_boundary(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How can Butler upload project evidence from my device and download the original?"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "nebula.evidence.upload" in text
    assert "nebula.evidence.download" in text
    assert "requesting-browser" in text
    assert "sha-256" in text


def test_product_search_finds_butler_workspace_file_guidance(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How can Butler edit and download a project workspace file?"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "nebula.workspace.list" in text
    assert "nebula.workspace.download_file" in text
    assert "file picker" in text


def test_product_search_finds_workspace_preservation_and_reset_boundary(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler preserve an exact workspace file as Evidence and reset the workspace?"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "nebula.workspace.preserve_evidence" in text
    assert "workspace_reset_status" in text
    assert "types the exact project name" in text


def test_product_search_finds_operator_owned_workflow_reviews(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler scope document import storage plan dispatch retry sensitive diagnostic remediation checkpoint rewind"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "private scope-document import" in text
    assert "source-plan approval" in text
    assert "sensitive detail and remediation" in text
    assert "destructive checkpoint rewind" in text
    assert "does not report" in text


def test_product_search_finds_butler_device_upload_and_folder_guidance(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Can Butler upload a binary workspace file and create or delete a folder?"
    )
    assert any(
        "nebula.workspace.upload_from_device" in str(item["text"])
        and "nebula.workspace.create_directory" in str(item["text"])
        and "directory identities" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_butler_shared_library_confirmation(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How can Butler reindex or remove a shared Library item?"
    )
    assert any(
        "shared Library" in str(item["text"])
        and "revision" in str(item["text"])
        and "confirmation" in str(item["text"])
        for item in matches
    )
    handoffs = search_product_knowledge(
        "How does Butler add a file from my device or download the shared Library original?"
    )
    assert any(
        "shared Library" in str(item["text"])
        and "picker" in str(item["text"])
        and "download" in str(item["text"])
        for item in handoffs
    )


def test_product_search_finds_butler_effort_setting(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Where do I set Butler to max reasoning effort for scheduled checks?"
    )
    assert any(item["heading"] == "Butler model and effort" for item in matches)


def test_product_search_explains_butler_goal_budget_and_assistant_authority(
    monkeypatch,
):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler extend paused goal time step budget resume"
    )
    assert any(
        "Increasing an exhausted budget does not itself resume a goal"
        in str(item["text"])
        and "every saved next-turn Assistant setting" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_scheduled_history_and_grok_quota(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    history = search_product_knowledge(
        "Where can I read Butler scheduled check transcript and linked recovery goal reports?"
    )
    quota = search_product_knowledge("Where do I see Grok remaining quota?")
    credits = search_product_knowledge(
        "Can I read Grok prepaid credits or Codex credits after included quota runs out?"
    )
    assert any(item["heading"] == "Butler scheduled activity" for item in history)
    assert any(item["heading"] == "Usage and credits" for item in quota)
    assert any(item["heading"] == "Usage and credits" for item in credits)


def test_product_search_explains_blocked_checkin_dialogue(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Does Butler wait for a blocked agent reply in the same check-in?"
    )
    assert any(
        "exact saved reply" in str(item["text"])
        and "next scheduled check" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_butler_check_interval_setting(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Where do I change Butler check frequency from the five minute default?"
    )
    assert any(item["heading"] == "Butler check interval" for item in matches)


def test_product_search_explains_harness_to_provider_chat_switch(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "switch saved harness conversation to provider same chat idle goal"
    )
    assert any(
        "provider" in str(item["text"]).lower()
        and "same chat" in str(item["text"]).lower()
        for item in matches
    )


def test_product_search_finds_fresh_butler_host_load_reads(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler fresh current host-load CPU memory sample age nebula.work.host_load"
    )
    assert any("nebula.work.host_load" in str(item["text"]) for item in matches)


def test_product_search_finds_per_host_cpu_budget_configuration(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "per host CPU budget automatic custom applied inactive host-cpu-budget"
    )
    assert any(
        "host-cpu-budget" in str(item["text"]) or "CPU budget" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_terminal_animation_and_reduced_motion(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "nebula-chat animated loading spinner reduced motion running idle conversation"
    )
    assert any("NEBULA_CHAT_REDUCED_MOTION" in str(item["text"]) for item in matches)


def test_product_search_finds_full_width_terminal_and_split_pane_help(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "nebula-chat full terminal pane width split pane Shift-Command-D"
    )
    content = "\n".join(str(item["text"]) for item in matches)
    assert "fill the available terminal pane" in content
    assert "Shift-Command-D" in content
    matches = search_product_knowledge(
        "nebula-chat repeated long requests You Assistant F10 Source original messages"
    )
    content = " ".join(" ".join(str(item["text"]).split()) for item in matches)
    assert "Exact repeated long user requests" in content
    assert "F10 Source" in content


def test_product_search_explains_butler_browser_actions_in_the_terminal(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler terminal client browser action needs the Nebula web app"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "core refuses it" in text
    assert "finish it in the nebula web app" in text
    assert "client_surface" in text


def test_product_search_explains_a_terminal_newer_than_core(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "terminal newer than an older Core Butler turn refused resend upgrade Core"
    )
    text = " ".join("\n".join(str(item["text"]) for item in matches).lower().split())
    assert "sends the same turn once more without saying so" in text
    assert "upgrade core to get the terminal-aware butler" in text


def test_product_help_explains_batching_and_retrying_assistant_settings(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "save assistant settings together failed draft retry"
    )
    content = " ".join(" ".join(str(item["text"]).split()) for item in matches)
    assert "Save changes" in content
    assert "keep the selections and retry" in content
    assert "Discard changes" in content


def test_packaged_product_guidance_syncs_to_chroma_by_source_digest(tmp_path):
    from scripts.build_product_knowledge import source_digest, source_paths

    index = ChromaKnowledgeIndex(tmp_path / "chroma")
    first = index.sync_product_knowledge()
    assert first["updated"] is True
    assert first["source_digest"] == source_digest(source_paths())
    assert index._product_collection.count() == first["passage_count"]
    assert index._product_collection.metadata["source_digest"] == first["source_digest"]
    assert index.sync_product_knowledge()["updated"] is False
    index._product_collection.modify(metadata={"source_digest": "stale"})
    replaced = index.sync_product_knowledge()
    assert replaced["updated"] is True
    assert index._product_collection.metadata["source_digest"] == first["source_digest"]


def test_product_search_finds_butler_inventory_and_candidate_records(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How can Butler create inventory assets and edit candidate finding records without verification?"
    )
    assert any(
        "nebula.assets.create" in str(item["text"])
        and "nebula.findings.update" in str(item["text"])
        and "verification" in str(item["text"])
        for item in matches
    )


def test_product_search_finds_butler_saved_results_and_bookmarks(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How can Butler read saved Results JSON and set a message bookmark?"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "nebula.data.read_result" in text
    assert "nebula.data.delete_result" in text
    assert "nebula.data.set_bookmark" in text
    assert "4,096" in text
    assert "requesting" in text


def test_product_search_finds_butler_inspection_and_sensitive_original_boundary(
    monkeypatch,
):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How can Butler inspect tool output, cancel an execution and download an original artifact?"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "nebula.inspect.output" in text
    assert "nebula.inspect.cancel_execution" in text
    assert "nebula.inspect.download_artifact" in text
    assert "redacted" in text
    assert "requesting browser" in text


def test_product_search_finds_butler_core_observations_and_guide_progress(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler Core observations resource search guide progress"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "nebula.data.system" in text
    assert "nebula.data.search_resources" in text
    assert "nebula.data.guides" in text


def test_product_search_finds_butler_fixed_setup_and_terminal_egress(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler fixed runtime setup image prepare retry cancellation egress"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "candidate_id" in text
    assert "operation_id" in text
    assert "terminal_public_ip" in text


def test_product_guidance_finds_bounded_pool_and_pending_runtime_switch(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    budget = search_product_knowledge(
        "NEBULA_V3_DB_OTHER_CONNECTIONS PEAK_PROCESSES PostgreSQL connection budget"
    )
    text = "\n".join(str(item["text"]) for item in budget)
    assert "NEBULA_V3_DB_OTHER_CONNECTIONS" in text
    assert "rolling" in text.lower()
    switching = search_product_knowledge(
        "Core goal change harness provider pending runtime same chat resume"
    )
    text = "\n".join(str(item["text"]) for item in switching)
    assert "pending" in text.lower()
    assert "resume" in text.lower()
    assert "same chat" in text.lower() or "same conversation" in text.lower()


def test_product_search_explains_concurrent_butler_subagents(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Concurrent Butler checks and subagents background workers"
    )
    assert any(
        "one worker per eligible case" in str(item["text"])
        and "disabled switch remains off" in str(item["text"])
        for item in matches
    )


def test_browser_harness_guidance_retains_tools_without_attack_recipes(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Browser tools operator contract Repeater crawling traffic evidence"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "Repeater" in text and "evidence" in text.lower()

    from nebula.v3.product_knowledge import packaged_product_passages

    _, passages = packaged_product_passages()
    guidance = " ".join(
        " ".join(str(row["text"]).split())
        for row in passages
        if row["source_path"] == "docs/design/nebula-settings-assistant.md"
    )
    assert "Active testing" not in guidance
    assert (
        "Network actions and credential grants remain operator-controlled" in guidance
    )
    assert 'allowed_risk_classes=["passive"]' in guidance
    assert "Other risk classes and credential grants are refused" in guidance


def test_product_help_explains_butler_subagent_delegation(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler busy one request at a time delegate subagents reply right away"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "delegate longer work to subagents" in text
    assert "running at once" in text and "butler mode" in text


def test_product_help_explains_queueing_messages_for_butler(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "queue another message while Butler is busy answering composer"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "butler queue" in text and "follow-up queue" in text
    assert "needs review" in text


def test_product_help_finds_butler_mode_board_and_parallel_threads(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    for question in (
        "How do I see every running chat across projects and what needs me?",
        "Can I ask Butler several things at once in parallel threads?",
    ):
        matches = search_product_knowledge(question)
        assert any(item["heading"] == "Butler mode" for item in matches), question
    text = "\n".join(
        str(item["text"])
        for item in search_product_knowledge("Butler mode status board threads")
    ).lower()
    assert "/butler" in text
    assert "with a thread open, the composer always replies to it" in text
    stages = search_product_knowledge(
        "How do I get from Butler mode to every project's stages?"
    )
    assert any(
        "All projects" in str(item["text"]) and "/projects" in str(item["text"])
        for item in stages
    )


def test_product_help_finds_full_goal_instructions(tmp_path, monkeypatch):
    from nebula.v3.knowledge_index import ChromaKnowledgeIndex
    from nebula.v3.settings_assistant_tools import catalog, open_destination
    from scripts.build_product_knowledge import ensure, source_digest, source_paths

    ensure()
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Where can I copy the original goal instructions on the Butler board?"
    )
    assert any(
        item["heading"] == "Reading a goal on the Butler board"
        and "Full goal instructions" in str(item["text"])
        and "Copy original goal instructions" in str(item["text"])
        and "Done when" in str(item["text"])
        for item in matches
    )
    destination = next(item for item in catalog()["destinations"] if item["id"] == "butler-mode")
    assert "full goal instructions" in destination["aliases"]
    assert "copy original goal instructions" in destination["aliases"]
    assert open_destination({"destination_id": "butler-mode"})["client_action"] == {
        "kind": "navigate",
        "destination_id": "butler-mode",
    }

    index = ChromaKnowledgeIndex(tmp_path / "chroma")
    digest = source_digest(source_paths())
    assert index.sync_product_knowledge()["source_digest"] == digest
    assert index._product_collection.metadata["source_digest"] == digest


def test_product_help_explains_butler_board_goal_sections(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Where are paused and completed goal chats on the Butler mode board?"
    )
    assert any(item["heading"] == "Butler mode" for item in matches)
    text = "\n".join(str(item["text"]) for item in matches)
    assert "**Active**" in text and "**Idle**" in text and "**Completed**" in text
    assert "chats without a goal are not listed" in text


def test_product_help_explains_resuming_idle_goals_from_butler_board(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How do I resume all idle goals, or select several to resume, in Butler mode?"
    )
    assert any(
        item["heading"] == "Resuming idle goals from the Butler board"
        for item in matches
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "**Resume all idle**" in text and "**Select all**" in text
    assert "**Resume N**" in text and "Proposed" in text


def test_product_help_explains_holding_chats_when_priorities_shift(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "My priorities changed: how do I hold the current research chats and start new goals?"
    )
    assert any(
        item["heading"] == "Holding chats when priorities shift" for item in matches
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "**Hold all active**" in text and "**Release and send**" in text
    assert "nebula.work.hold_chats" in text


def test_product_help_explains_high_priority_chats_and_projects(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How do I mark a chat or project high priority so its work goes first?"
    )
    assert any(
        item["heading"] == "High-priority chats and projects" for item in matches
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "**High priority**" in text and "nebula.work.set_priority" in text


def test_product_help_explains_archiving_and_deleting_butler_threads(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge("How do I archive or delete a Butler thread?")
    assert any(item["heading"] == "Butler mode" for item in matches)
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "archive" in text and "archived chats" in text
    assert "delete this thread and its messages" in text


def test_product_help_explains_butler_thread_activity(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How can I see what Butler is doing in a thread while it works?"
    )
    assert any(item["heading"] == "Butler mode" for item in matches)
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "activity" in text and "queue position" in text


def test_product_help_explains_butler_proposed_goal_chats(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Butler propose goal chat spin up work operator presses Start delegate"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "nebula.work.propose_goal_chat" in text
    assert "nothing runs until the operator" in " ".join(text.split())


def test_product_search_explains_mcp_results_and_timeouts(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "What happens when an MCP tool call times out, and does the model see its output?"
    )
    assert any(
        "notifications/cancelled" in str(item["text"])
        and "output_preview" in str(item["text"])
        for item in matches
    )


def test_product_help_explains_the_butler_board_stage_filter(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How do I filter the Butler board by stage to see only goals in Recon?"
    )
    text = " ".join(" ".join(str(item["text"]) for item in matches).lower().split())
    assert "filtering the butler board by stage" in text
    assert "no stage" in text
    assert "clear stage filter" in text
    assert "hold and resume act only on these" in text


def test_product_help_explains_claude_usage_and_plan_limits(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Claude usage plan limits 5-hour weekly Usage and credits /usage"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "on demand" in text
    assert "get_usage" in text
    assert "last reported" in text
    assert "/usage" in text
    assert "no on-demand" not in text


def test_product_help_finds_the_timestamp_time_zone_setting(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "change the time zone for Butler check-in timestamps to Eastern or UTC"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "appearance-settings" in text
    assert "america/new_york" in text


def test_product_help_explains_harness_failover_at_usage_limits(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Codex Claude usage limit switch harness failover automatically"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "harness_failover" in text
    assert "claude-sonnet-5-5" in text
    assert "nebula.work.set_assistant_defaults" in text


def test_product_search_finds_butler_check_ins_list(tmp_path, monkeypatch):
    from nebula.v3.knowledge_index import ChromaKnowledgeIndex
    from nebula.v3.settings_assistant_tools import catalog, open_destination
    from scripts.build_product_knowledge import ensure, source_digest, source_paths

    ensure()
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Where can I see the Butler check-ins project roster and idle projects with no eligible goals?"
    )
    text = "\n".join(str(item["text"]) for item in matches)
    assert "butler-checkins" in text
    assert "Project roster" in text
    assert "No eligible goals" in text
    destination = next(item for item in catalog()["destinations"] if item["id"] == "butler-checkins")
    assert "butler project roster" in destination["aliases"]
    assert open_destination({"destination_id": destination["id"]})["client_action"] == {
        "kind": "navigate", "destination_id": "butler-checkins",
    }

    digest = source_digest(source_paths())
    index = ChromaKnowledgeIndex(tmp_path / "chroma")
    assert index.sync_product_knowledge()["source_digest"] == digest
    assert index._product_collection.metadata["source_digest"] == digest


def test_product_search_explains_recoverable_refusals(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "How do I stop Core blocking a goal when a tool refusal is recoverable?"
    )
    assert any(
        "recoverable_refusal.enabled" in str(item["text"])
        and "repeat_limit" in str(item["text"])
        for item in matches
    )

def test_product_help_finds_tool_follow_up_and_butler_notes(tmp_path, monkeypatch):
    from nebula.v3.settings_assistant_tools import catalog
    from scripts.build_product_knowledge import ensure, source_digest, source_paths

    ensure()
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    from nebula.v3.knowledge_index import ChromaKnowledgeIndex
    from nebula.v3.product_knowledge import packaged_product_passages

    destinations = catalog()
    note_destination = next(item for item in destinations["destinations"] if item["id"] == "butler-notes")
    assert note_destination["path"] == "/butler?section=notes"
    setting = next(item for item in destinations["settings"] if item["id"] == "follow-up")
    assert setting["label"] == "Tool follow-up"
    assert setting["url"] == "/settings#post-tool-assistant-settings"
    assert set(setting["direct_changes"]) == {"take_notes", "suggest_next_steps"}
    for question, expected in (
        ("Where are Tool follow-up Take notes and Suggest next steps?", "Review command"),
        ("How do I open project Notes in Butler mode on my phone?", "same saved project notes"),
    ):
        matches = search_product_knowledge(question)
        assert any(expected in str(item) for item in matches), question
    digest, _ = packaged_product_passages()
    assert digest == source_digest(source_paths())
    index = ChromaKnowledgeIndex(tmp_path / "chroma")
    assert index.sync_product_knowledge()["source_digest"] == digest
    assert index._product_collection.metadata["source_digest"] == digest


def test_product_help_explains_report_templates_and_limit_enforcement(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "enforce report template field limits strict before sign-off"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "limit_enforcement" in text
    assert "strict" in text and "before sign-off" in text


def test_product_help_finds_background_bundle_export(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "engagement bundle export worker stopped leave out artifact files download"
    )
    text = "\n".join(str(item["text"]) for item in matches).lower()
    assert "builds the bundle in the background" in text
    assert "next worker starts the export again" in text
    assert "leave out artifact files" in text


def test_product_help_explains_what_a_mission_time_limit_counts(monkeypatch):
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge(
        "Does the Mission duration limit count time waiting for my approval"
    )
    assert any(
        "waits for the operator to approve or reject a request does not count"
        in match["text"]
        for match in matches
    )
