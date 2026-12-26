import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import asyncio
import hashlib
import json
import os
import sqlite3
from types import SimpleNamespace

from nebula.v3.artifacts import ArtifactStore
from nebula.v3.chat import ChatService
from nebula.v3.domain import (
    Artifact,
    Asset,
    Engagement,
    KnowledgeSource,
    Observation,
    ScopePolicy,
)
from nebula.v3.importer import LegacyEngagementImporter
from nebula.v3.interrupted_indexes import InterruptedIndexes
from nebula.v3 import knowledge as knowledge_module
from nebula.v3.knowledge import index_imported_knowledge, reindex_document
from nebula.v3.storage import NebulaStore, StoreTransaction


def _make_legacy_engagement(root):
    root.mkdir()
    details = {
        "engagement_name": "Legacy Acme",
        "ip_addresses": ["10.0.0.5", "10.0.1.0/24"],
        "urls": ["https://app.example.com/login"],
        "lookout_items": ["passwords"],
        "model": "legacy-model",
        "ollama_url": "http://127.0.0.1:11434",
        "chromadb_dir": str(root),
    }
    (root / "engagement_details.json").write_text(json.dumps(details))
    (root / "config.json").write_text(json.dumps({"SELECTED_TOOLS": ["nmap", "nikto"]}))
    (root / "history.txt").write_text("nmap -sV 10.0.0.5\n")
    (root / "command_output").mkdir()
    (root / "command_output" / "nmap.txt").write_text("80/tcp open http")
    (root / "screenshots").mkdir()
    (root / "screenshots" / "proof.png").write_bytes(b"\x89PNG\r\nproof")
    (root / "suggestions_notes").mkdir()
    (root / "suggestions_notes" / "ai_notes.html").write_text(
        "<p>Investigate the HTTP service</p>"
    )
    connection = sqlite3.connect(root / "chroma.sqlite3")
    connection.execute(
        "CREATE TABLE embedding_metadata "
        "(id INTEGER, key TEXT, string_value TEXT, int_value INTEGER, float_value REAL, bool_value INTEGER)"
    )
    connection.execute(
        "INSERT INTO embedding_metadata(id, key, string_value) VALUES (1, 'chroma:document', 'legacy knowledge')"
    )
    connection.execute(
        "INSERT INTO embedding_metadata(id, key, string_value) VALUES (1, 'source', 'notes.txt')"
    )
    connection.commit()
    connection.close()


def _checksums(root):
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


async def test_import_is_side_by_side_typed_and_source_preserving(tmp_path):
    source = tmp_path / "legacy"
    _make_legacy_engagement(source)
    before = _checksums(source)
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")

    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    assert report.status == "completed"
    assert report.source_unchanged is True
    assert _checksums(source) == before
    assert report.source_file_checksums == before
    assert report.imported_counts["engagements"] == 1
    assert report.imported_counts["assets"] == 3
    assert report.imported_counts["evidence"] == 4
    assert "tool_selections" not in report.imported_counts
    assert report.imported_counts["chroma_documents"] == 1

    engagement = await store.get(Engagement, report.target_engagement_id)
    assert engagement.name == "Legacy Acme"
    assert engagement.metadata["legacy"]["selected_tools"] == ["nmap", "nikto"]
    assert len((await store.list_entities(Asset, engagement_id=engagement.id))) == 3
    observations = await store.list_entities(Observation, engagement_id=engagement.id)
    assert any(item.body == "legacy knowledge" for item in observations)
    assert any("Investigate the HTTP service" in item.body for item in observations)
    for artifact in await store.list_entities(Artifact, engagement_id=engagement.id):
        assert artifacts.verify(artifact)


async def test_import_gives_the_project_the_new_project_execution_policy(tmp_path):
    from nebula.v3.domain import AutomationProjectPolicy
    from nebula.v3.setup import default_host_policy

    source = tmp_path / "legacy"
    _make_legacy_engagement(source)
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")

    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    assert report.status == "completed"
    engagement_id = report.target_engagement_id
    policies = await store.list_entities(
        AutomationProjectPolicy, engagement_id=engagement_id
    )
    expected = default_host_policy(engagement_id)
    assert [item.id for item in policies] == [expected.id]
    assert policies[0].execution_mode == "host"
    assert policies[0].host_access_acknowledged is False
    assert policies[0].network_enabled is False


async def test_invalid_legacy_data_rolls_back_and_reports_failure(tmp_path):
    source = tmp_path / "legacy"
    source.mkdir()
    (source / "engagement_details.json").write_text("not-json")
    before = _checksums(source)
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")

    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    assert report.status == "failed"
    assert report.errors
    assert report.source_unchanged is True
    assert _checksums(source) == before
    assert (await store.count(Engagement)) == 0
    assert list(artifacts.iter_digests()) == []


async def test_database_failure_compensates_new_artifacts(tmp_path, monkeypatch):
    source = tmp_path / "legacy"
    _make_legacy_engagement(source)
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")

    def fail_commit(self, entities):
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(StoreTransaction, "add_all", fail_commit)
    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    assert report.status == "failed"
    assert "simulated database failure" in report.errors[0]
    assert report.source_unchanged is True
    assert (await store.count(Engagement)) == 0
    assert list(artifacts.iter_digests())


async def test_importer_refuses_to_place_destination_inside_source(tmp_path):
    source = tmp_path / "legacy"
    _make_legacy_engagement(source)
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(source / "v3-artifacts")
    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)
    assert report.status == "failed"
    assert "outside the source engagement" in report.errors[0]


def _write_details(root, details):
    root.mkdir()
    (root / "engagement_details.json").write_text(json.dumps(details))


async def test_legacy_targets_expand_ranges_and_skip_unusable_values_with_warnings(
    tmp_path,
):
    source = tmp_path / "legacy"
    _write_details(
        source,
        {
            "engagement_name": "Ranges",
            "ip_addresses": [
                "10.0.0.1-10.0.0.4",
                "10.0.0.5:8080",
                "10.0.0.0/24 (DMZ)",
                "app.example.com",
            ],
        },
    )
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")

    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    assert report.status == "completed", report.errors
    engagement = await store.get(Engagement, report.target_engagement_id)
    scope = await store.get(ScopePolicy, engagement.scope_policy_id)
    assert scope.allowed_cidrs == ["10.0.0.1/32", "10.0.0.2/31", "10.0.0.4/32"]
    assert scope.allowed_domains == ["app.example.com"]
    assert any("10.0.0.5:8080" in warning for warning in report.warnings)
    assert any("10.0.0.0/24 (DMZ)" in warning for warning in report.warnings)
    assets = await store.list_entities(Asset, engagement_id=engagement.id)
    assert sorted(item.address for item in assets if item.address) == [
        "10.0.0.1/32",
        "10.0.0.2/31",
        "10.0.0.4/32",
    ]
    assert [item.hostname for item in assets if item.asset_type == "domain"] == [
        "app.example.com"
    ]
    assert report.imported_counts["assets"] == 4


async def test_legacy_ipv6_networks_are_typed_by_prefix_length(tmp_path):
    source = tmp_path / "legacy"
    _write_details(
        source,
        {
            "engagement_name": "IPv6",
            "ip_addresses": ["2001:db8::/32", "2001:db8::1", "10.0.0.5"],
        },
    )
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")

    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    assert report.status == "completed", report.errors
    assets = await store.list_entities(Asset, engagement_id=report.target_engagement_id)
    assert {item.address: item.asset_type for item in assets} == {
        "2001:db8::/32": "network",
        "2001:db8::1/128": "host",
        "10.0.0.5/32": "host",
    }


async def test_legacy_receipt_counts_observations_and_omits_fabricated_entries(
    tmp_path,
):
    source = tmp_path / "legacy"
    _make_legacy_engagement(source)
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")

    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    assert report.status == "completed", report.errors
    observations = await store.list_entities(
        Observation, engagement_id=report.target_engagement_id
    )
    assert len(observations) == 3
    assert report.imported_counts["observations"] == 3
    assert report.imported_counts["chroma_documents"] == 1
    assert "tool_selections" not in report.imported_counts


async def test_legacy_external_chroma_refusal_warns_once_without_a_sentinel_path(
    tmp_path,
):
    external = tmp_path / "external-chroma"
    external.mkdir()
    source = tmp_path / "legacy"
    _write_details(
        source,
        {
            "engagement_name": "External knowledge",
            "ip_addresses": ["10.0.0.5"],
            "chromadb_dir": str(external),
        },
    )
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")

    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    assert report.status == "completed", report.errors
    assert report.warnings == [
        "external Chroma path was not imported without explicit approval"
    ]
    assert "knowledge" not in report.imported_counts
    assert "chroma_documents" not in report.imported_counts


pytestmark = pytest.mark.anyio


async def test_legacy_urls_the_scope_rejects_are_skipped_with_a_warning(tmp_path):
    root = tmp_path / "legacy"
    _make_legacy_engagement(root)
    unusable = [
        "example.com/login",
        "ftp://files.example.com/",
        "http://[bad",
        "https://h.example.com:port/",
        "https://user:hunter2@h.example.com/",
        "https://h.example.com/#part",
    ]
    details = json.loads((root / "engagement_details.json").read_text())
    details["urls"] = [
        "https://app.example.com/login",
        "https://my_host.example.com/",
        "https://10.0.9.9/x",
        *unusable,
    ]
    (root / "engagement_details.json").write_text(json.dumps(details))
    store = NebulaStore(tmp_path / "import.db")

    report = await LegacyEngagementImporter(
        store, ArtifactStore(tmp_path / "artifacts")
    ).import_engagement(root)

    assert report.status == "completed", report.errors
    scope = (await store.list_entities(ScopePolicy))[0]
    assert scope.allowed_urls == [
        "https://10.0.9.9/x",
        "https://app.example.com/login",
        "https://my_host.example.com/",
    ]
    assert scope.allowed_domains == ["app.example.com"]
    assert "10.0.9.9/32" in scope.allowed_cidrs
    skipped = [item for item in report.warnings if item.startswith("skipped URL")]
    assert len(skipped) == len(unusable)
    assert any("my_host.example.com" in item for item in report.warnings)
    assert "hunter2" not in " ".join(report.warnings)


async def test_chroma_documents_still_in_the_write_ahead_log_are_imported(tmp_path):
    """2.x was killed before SQLite moved its last writes into the database."""

    source = tmp_path / "legacy"
    _make_legacy_engagement(source)
    writer = sqlite3.connect(source / "chroma.sqlite3")
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(
            "INSERT INTO embedding_metadata(id, key, string_value) "
            "VALUES (2, 'chroma:document', 'late finding')"
        )
        writer.commit()
        before = _checksums(source)
        store = NebulaStore(tmp_path / "nebula.db")
        report = await LegacyEngagementImporter(
            store, ArtifactStore(tmp_path / "artifacts")
        ).import_engagement(source)
        assert report.status == "completed", report.errors
        assert report.imported_counts["chroma_documents"] == 2
        assert _checksums(source) == before
    finally:
        writer.close()


async def _search(store, engagement_id, *terms):
    service = ChatService.__new__(ChatService)
    service.store, service.knowledge_index = store, None
    return await service._retrieve_legacy_candidates(
        engagement_id, query_terms=[set(terms)], redact=False
    )


async def test_imported_knowledge_is_found_by_a_search(tmp_path):
    source = tmp_path / "legacy"
    _make_legacy_engagement(source)
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")
    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    [found] = await _search(store, report.target_engagement_id, "knowledge")
    assert "legacy knowledge" in found.citation.excerpt
    [knowledge] = await store.list_entities(KnowledgeSource)
    assert (knowledge.status, knowledge.document_count) == ("ready", 1)
    again = await reindex_document(
        store=store, artifact_store=artifacts, source_id=knowledge.id
    )
    assert again.source_type == "legacy_chroma"
    assert await _search(store, report.target_engagement_id, "knowledge")


class _Index:
    descriptor = {"index_backend": "fake"}
    library_descriptor = descriptor
    status = SimpleNamespace(state="ready")

    def __init__(self):
        self.written = []

    def upsert_source(self, source, chunks):
        self.written.append([chunk["text"] for chunk in chunks])


@pytest.mark.parametrize("indexed", [True, False])
async def test_knowledge_imported_by_an_earlier_core_is_filled_once(tmp_path, indexed):
    source = tmp_path / "legacy"
    _make_legacy_engagement(source)
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")
    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)
    [knowledge] = await store.list_entities(KnowledgeSource)
    await store.update(
        KnowledgeSource,
        knowledge.id,
        {"metadata": {"artifact_ids": knowledge.metadata["artifact_ids"]}},
        expected_revision=knowledge.revision,
    )
    index = _Index() if indexed else None

    assert await index_imported_knowledge(store, artifacts, index) == 1
    if indexed:
        resumed = InterruptedIndexes(store, artifacts, index, KnowledgeSource)
        await resumed.start()
        try:
            for _ in range(500):
                [knowledge] = await store.list_entities(KnowledgeSource)
                if knowledge.status == "ready":
                    break
                await asyncio.sleep(0.01)
        finally:
            await resumed.close()
        assert index.written == [["legacy knowledge"]]
        assert knowledge.status == "ready" and "chunks" not in knowledge.metadata
    else:
        assert await _search(store, report.target_engagement_id, "knowledge")
    assert await index_imported_knowledge(store, artifacts, index) == 0


async def test_one_damaged_import_stops_neither_core_nor_the_others(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")
    importer = LegacyEngagementImporter(store, artifacts)
    for name in ("first", "second"):
        _make_legacy_engagement(tmp_path / name)
        (tmp_path / name / "extra.txt").write_text(name)
        await importer.import_engagement(tmp_path / name)
    sources = await store.list_entities(KnowledgeSource)
    assert len(sources) == 2
    for item in sources:
        await store.update(
            KnowledgeSource,
            item.id,
            {"metadata": {"artifact_ids": item.metadata["artifact_ids"]}},
            expected_revision=item.revision,
        )
    read = knowledge_module.saved_document
    failed = []

    async def damaged_once(*args):
        if not failed:
            failed.append(True)
            raise RuntimeError("damaged")
        return await read(*args)

    monkeypatch.setattr(knowledge_module, "saved_document", damaged_once)
    assert await index_imported_knowledge(store, artifacts, None) == 1
    assert await index_imported_knowledge(store, artifacts, None) == 1


async def test_names_the_database_cannot_hold_do_not_stop_an_import(tmp_path):
    source = tmp_path / "legacy"
    _make_legacy_engagement(source)
    details = json.loads((source / "engagement_details.json").read_text())
    details["engagement_name"] = "A" * 400
    details["lookout_items"] = ["a\x00b", "\ud800"]
    (source / "engagement_details.json").write_text(json.dumps(details))
    (source / "history.txt").write_bytes(b"printf 'a\x00b'\n")
    for name in (b"caf\xe9.txt", b"caf\xe8.txt"):
        path = os.fsencode(source / "command_output") + b"/" + name
        try:
            with open(path, "wb") as stream:
                stream.write(name)
        except OSError:
            pytest.skip("this file system only takes UTF-8 names")
    store = NebulaStore(tmp_path / "v3.db")
    artifacts = ArtifactStore(tmp_path / "artifact-store")

    report = await LegacyEngagementImporter(store, artifacts).import_engagement(source)

    assert (report.status, report.errors) == ("completed", [])
    assert report.source_unchanged is True
    report.model_dump_json()
    engagement = await store.get(Engagement, report.target_engagement_id)
    assert engagement.name == "A" * 300
    assert any("shortened" in item for item in report.warnings)
    names = {item.filename for item in await store.list_entities(Artifact)}
    assert {r"caf\xe9.txt", r"caf\xe8.txt"} <= names
    assert r"command_output/caf\xe9.txt" in report.source_file_checksums
    observations = await store.find_entities(
        Observation, {"observation_type": "legacy_command_history"}
    )
    assert [item.body for item in observations] == ["printf 'a\ufffdb'"]
