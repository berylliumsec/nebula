from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)
import hashlib
import json
import zipfile

import pytest

from nebula.v3.artifacts import ArtifactStore
from nebula.v3.domain import (
    Advisory,
    AgentRun,
    ChatMessage,
    ChatRole,
    ChatSession,
    Correlation,
    ContextMemory,
    ContextOwnerType,
    ContextSnapshot,
    ContextSnapshotStatus,
    ContextSourceReference,
    Engagement,
    Evidence,
    HarnessKind,
    HarnessProfile,
    OperatorProfile,
    ProviderProfile,
    RunBackend,
    SourceSnapshot,
)
from nebula.v3.exporter import ExportError, export_engagement
from nebula.v3.storage import NebulaStore


def _sha256(value):
    return hashlib.sha256(value).hexdigest()


async def test_export_contains_entities_events_deduplicated_blobs_and_hash_manifest(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Exported engagement"))
    first = artifacts.put_bytes(
        b"immutable evidence",
        engagement_id=engagement.id,
        filename="proof.txt",
    )
    second = artifacts.put_bytes(
        b"immutable evidence",
        engagement_id=engagement.id,
        filename="copy.txt",
    )
    (await store.create(first))
    (await store.create(second))
    (
        await store.create(
            Evidence(
                engagement_id=engagement.id,
                evidence_type="command-output",
                title="Proof",
                artifact_id=first.id,
                sha256=first.sha256,
                captured_by="operator",
            )
        )
    )
    run = await store.create(
        AgentRun(engagement_id=engagement.id, objective="Export this run")
    )
    (
        await store.append_event(
            run.id,
            "run.started",
            {"objective": run.objective},
            idempotency_key="run:started",
        )
    )
    destination = tmp_path / "engagement.nebula.zip"

    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
    )

    assert manifest.format_version == 3
    assert manifest.entity_counts["engagements"] == 1
    assert manifest.entity_counts["artifacts"] == 2
    assert manifest.entity_counts["evidence"] == 1
    assert manifest.entity_counts["runs"] == 1
    assert manifest.event_count == 1
    assert manifest.run_event_count == 1
    assert manifest.operation_event_count == 0
    assert manifest.terminal_command_count == 0
    blob_name = f"blobs/sha256/{first.sha256}"
    with zipfile.ZipFile(destination) as archive:
        assert archive.namelist().count(blob_name) == 1
        assert archive.read(blob_name) == b"immutable evidence"
        archived_manifest = json.loads(archive.read("manifest.json"))
        assert archived_manifest == manifest.model_dump(mode="json")
        for name, expected_digest in manifest.files.items():
            assert _sha256(archive.read(name)) == expected_digest
        archived_events = json.loads(archive.read("events.json"))
        assert archived_events[0]["run_id"] == run.id
        assert archived_events[0]["sequence"] == 1
        assert json.loads(archive.read("operation_events.json")) == []
        assert json.loads(archive.read("terminal_commands.json")) == []


async def test_bundle_v3_includes_append_only_operation_events(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Operation event export"))
    event = await store.append_operation_event(
        "execution-1",
        "operator_execution",
        engagement.id,
        "execution.queued",
        {"status": "queued"},
        actor_id="system",
        idempotency_key="execution-1:queued",
    )
    destination = tmp_path / "operations.nebula.zip"

    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
    )

    assert manifest.format_version == 3
    assert manifest.event_count == 1
    assert manifest.run_event_count == 0
    assert manifest.operation_event_count == 1
    with zipfile.ZipFile(destination) as archive:
        archived = json.loads(archive.read("operation_events.json"))
    assert archived == [event.model_dump(mode="json")]


async def test_export_is_atomic_on_integrity_failure_and_refuses_overwrite(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Integrity failure"))
    artifact = artifacts.put_bytes(b"evidence", engagement_id=engagement.id)
    (await store.create(artifact))
    destination = tmp_path / "bundle.zip"
    artifacts.path_for(artifact).unlink()

    with pytest.raises(ExportError, match="integrity verification"):
        (
            await export_engagement(
                engagement_id=engagement.id,
                destination=destination,
                store=store,
                artifact_store=artifacts,
            )
        )
    assert not destination.exists()

    destination.write_bytes(b"existing export")
    with pytest.raises(ExportError, match="destination already exists"):
        (
            await export_engagement(
                engagement_id=engagement.id,
                destination=destination,
                store=store,
                artifact_store=artifacts,
            )
        )
    assert destination.read_bytes() == b"existing export"


async def test_export_includes_successful_and_failed_context_snapshots(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Context export"))
    provider = await store.create(
        ProviderProfile(name="Context provider", provider_type="openai")
    )
    session = await store.create(
        ChatSession(
            engagement_id=engagement.id,
            title="Exported chat",
            provider_profile_id=provider.id,
            model="model-a",
        )
    )
    message = await store.create(
        ChatMessage(
            engagement_id=engagement.id,
            session_id=session.id,
            sequence=1,
            role=ChatRole.USER,
            content="Remember CVE-2026-4242.",
        )
    )
    snapshot = await store.create(
        ContextSnapshot(
            engagement_id=engagement.id,
            owner_type=ContextOwnerType.CHAT_SESSION,
            owner_id=session.id,
            status=ContextSnapshotStatus.READY,
            compacted_through=1,
            memory=ContextMemory(summary="CVE context retained."),
            source_references=[
                ContextSourceReference(
                    source_kind="chat_message",
                    source_id=message.id,
                    sequence=message.sequence,
                )
            ],
            provider_profile_id=provider.id,
            model="model-a",
            prompt_version="nebula-context-v1",
            source_sha256="a" * 64,
        )
    )
    failed = await store.create(
        ContextSnapshot(
            engagement_id=engagement.id,
            owner_type=ContextOwnerType.CHAT_SESSION,
            owner_id=session.id,
            version=2,
            status=ContextSnapshotStatus.FAILED,
            compacted_through=1,
            source_references=[
                ContextSourceReference(
                    source_kind="chat_message",
                    source_id=message.id,
                    sequence=message.sequence,
                )
            ],
            provider_profile_id=provider.id,
            model="model-a",
            prompt_version="nebula-context-v1",
            source_sha256="b" * 64,
            error="context compaction failed",
        )
    )
    destination = tmp_path / "context.nebula.zip"

    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
    )

    assert manifest.entity_counts["context_snapshots"] == 2
    with zipfile.ZipFile(destination) as archive:
        archived = json.loads(archive.read("entities/context_snapshots.json"))
    assert {item["id"] for item in archived} == {snapshot.id, failed.id}
    ready = next(item for item in archived if item["status"] == "ready")
    assert ready["memory"]["summary"] == "CVE context retained."


async def test_export_includes_only_referenced_global_entities_and_system_blobs(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    operator = await store.create(OperatorProfile(display_name="Export Owner"))
    (await store.create(OperatorProfile(display_name="Unrelated Operator")))
    provider = await store.create(
        ProviderProfile(name="Export Provider", provider_type="openai")
    )
    (
        await store.create(
            ProviderProfile(name="Unrelated Provider", provider_type="openai")
        )
    )
    engagement = await store.create(
        Engagement(name="Referenced globals", owner_id=operator.id)
    )
    (
        await store.create(
            AgentRun(
                engagement_id=engagement.id,
                objective="Use the configured provider",
                supervisor_provider_id=provider.id,
            )
        )
    )
    system_artifact = artifacts.put_bytes(
        b"raw advisory feed",
        engagement_id="system:vulnerability-intelligence",
        filename="feed.json",
    )
    (await store.create(system_artifact))
    snapshot = await store.create(
        SourceSnapshot(
            source="test-feed",
            sha256=system_artifact.sha256,
            artifact_id=system_artifact.id,
        )
    )
    advisory = await store.create(
        Advisory(
            advisory_id="CVE-2099-0001",
            source="test-feed",
            title="Referenced advisory",
            source_snapshot_id=snapshot.id,
        )
    )
    (
        await store.create(
            Advisory(
                advisory_id="CVE-2099-9999",
                source="test-feed",
                title="Unrelated advisory",
            )
        )
    )
    (
        await store.create(
            Correlation(
                engagement_id=engagement.id,
                advisory_id=advisory.advisory_id,
                method="purl",
                confidence=1,
                rationale="Exact package match",
                analyst_id=operator.id,
            )
        )
    )
    destination = tmp_path / "globals.zip"

    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
    )

    assert manifest.entity_counts["operator_profiles"] == 1
    assert manifest.entity_counts["providers"] == 1
    assert manifest.entity_counts["advisories"] == 1
    assert manifest.entity_counts["source_snapshots"] == 1
    assert manifest.entity_counts["artifacts"] == 1
    with zipfile.ZipFile(destination) as archive:
        assert [
            item["id"]
            for item in json.loads(archive.read("entities/operator_profiles.json"))
        ] == [operator.id]
        assert [
            item["id"] for item in json.loads(archive.read("entities/providers.json"))
        ] == [provider.id]
        assert [
            item["id"] for item in json.loads(archive.read("entities/advisories.json"))
        ] == [advisory.id]
        assert archive.read(f"blobs/sha256/{system_artifact.sha256}") == (
            b"raw advisory feed"
        )


async def test_export_global_advisory_lookup_is_paginated(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Paginated intelligence"))
    (
        await store.create_many(
            [
                Advisory(
                    advisory_id=f"CVE-2098-{index:04d}",
                    source="unrelated",
                    title=f"Unrelated advisory {index}",
                )
                for index in range(1_001)
            ]
        )
    )
    referenced = await store.create(
        Advisory(
            advisory_id="CVE-2099-4242",
            source="last-page",
            title="Referenced advisory",
        )
    )
    (
        await store.create(
            Correlation(
                engagement_id=engagement.id,
                advisory_id=referenced.advisory_id,
                method="purl",
                confidence=1,
                rationale="Exact match",
            )
        )
    )
    destination = tmp_path / "paginated.zip"

    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
    )

    assert manifest.entity_counts["advisories"] == 1
    with zipfile.ZipFile(destination) as archive:
        archived = json.loads(archive.read("entities/advisories.json"))
    assert [item["id"] for item in archived] == [referenced.id]


async def test_export_rejects_missing_required_global_reference_without_output(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Dangling provider"))
    (
        await store.create(
            AgentRun(
                engagement_id=engagement.id,
                objective="Cannot be made portable",
                supervisor_provider_id="missing-provider",
            )
        )
    )
    destination = tmp_path / "dangling.zip"

    with pytest.raises(ExportError, match="missing providers entity"):
        (
            await export_engagement(
                engagement_id=engagement.id,
                destination=destination,
                store=store,
                artifact_store=artifacts,
            )
        )

    assert not destination.exists()


async def test_export_keeps_recorded_browser_headers_with_credentials_redacted(
    tmp_path,
):
    from datetime import timedelta

    from nebula.v3.domain import BrowserInterceptItem, utc_now

    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Browser evidence"))
    (
        await store.create(
            BrowserInterceptItem(
                engagement_id=engagement.id,
                session_id="browser-session",
                tab_id="tab-1",
                identity_id="identity-1",
                transaction_id="txn-1",
                phase="request",
                method="GET",
                url="https://example.test/login",
                headers=[
                    ("host", "example.test"),
                    ("authorization", "Bearer secret-token"),
                    ("cookie", "sid=abc"),
                ],
                expires_at=utc_now() + timedelta(hours=1),
            )
        )
    )
    destination = tmp_path / "browser.nebula.zip"

    (
        await export_engagement(
            engagement_id=engagement.id,
            destination=destination,
            store=store,
            artifact_store=artifacts,
        )
    )

    with zipfile.ZipFile(destination) as archive:
        (item,) = json.loads(archive.read("entities/browser_intercepts.json"))
    assert item["headers"] == [
        ["host", "example.test"],
        ["authorization", "[redacted]"],
        ["cookie", "[redacted]"],
    ]


async def test_export_includes_temporary_assistant_sessions_with_their_messages(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    engagement = await store.create(Engagement(name="Popup export"))
    provider = await store.create(
        ProviderProfile(name="Local", provider_type="vllm", is_local=True)
    )
    popup = await store.create(
        ChatSession(
            engagement_id=engagement.id,
            title="Ask Nebula",
            provider_profile_id=provider.id,
            model="model-a",
            metadata={"temporary_assistant": True},
        )
    )
    (
        await store.create(
            ChatMessage(
                engagement_id=engagement.id,
                session_id=popup.id,
                sequence=1,
                role=ChatRole.USER,
                content="What does this mean?",
            )
        )
    )
    destination = tmp_path / "popup.nebula.zip"

    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
    )

    assert manifest.entity_counts["chat_messages"] == 1
    assert manifest.entity_counts["chat_sessions"] == 1
    with zipfile.ZipFile(destination) as archive:
        sessions = json.loads(archive.read("entities/chat_sessions.json"))
    assert [item["id"] for item in sessions] == [popup.id]


async def test_export_keeps_harness_profile_for_run_with_supervisor_provider(tmp_path):
    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    provider = await store.create(
        ProviderProfile(name="Supervisor provider", provider_type="openai")
    )
    harness = await store.create(
        HarnessProfile(
            name="Export harness",
            kind=HarnessKind.CODEX_APP_SERVER,
            executable="/usr/bin/codex",
        )
    )
    engagement = await store.create(Engagement(name="Harness run with supervisor"))
    (
        await store.create(
            AgentRun(
                engagement_id=engagement.id,
                objective="Supervised harness run",
                backend=RunBackend.HARNESS,
                supervisor_provider_id=provider.id,
                harness_profile_id=harness.id,
            )
        )
    )
    destination = tmp_path / "harness-run.zip"

    manifest = await export_engagement(
        engagement_id=engagement.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
    )

    assert manifest.entity_counts.get("providers", 0) == 1
    assert manifest.entity_counts.get("harnesses", 0) == 1
    with zipfile.ZipFile(destination) as archive:
        assert [
            item["id"] for item in json.loads(archive.read("entities/harnesses.json"))
        ] == [harness.id]


pytestmark = pytest.mark.anyio


async def test_export_survives_the_deletion_of_a_provider_that_only_compacted(
    tmp_path,
):
    store = NebulaStore(tmp_path / "nebula.db")
    engagement = await store.create(Engagement(name="Compacted elsewhere"))
    provider = await store.create(
        ProviderProfile(name="Compactor", provider_type="openai")
    )
    current = await store.create(
        ProviderProfile(name="Current", provider_type="openai")
    )
    session = await store.create(
        ChatSession(
            engagement_id=engagement.id,
            title="Moved on",
            provider_profile_id=current.id,
            model="model-b",
        )
    )
    await store.create(
        ContextSnapshot(
            engagement_id=engagement.id,
            owner_type=ContextOwnerType.CHAT_SESSION,
            owner_id=session.id,
            status=ContextSnapshotStatus.READY,
            compacted_through=1,
            memory=ContextMemory(summary="Kept."),
            source_references=[
                ContextSourceReference(
                    source_kind="chat_message", source_id="message", sequence=1
                )
            ],
            source_sha256="0" * 64,
            provider_profile_id=provider.id,
            model="model-a",
            prompt_version="test",
        )
    )
    # Nothing else names the provider, so the delete guard lets it go.
    assert not await store.provider_has_history_references(provider.id)

    async def exported(name: str) -> dict[str, int]:
        manifest = await export_engagement(
            engagement_id=engagement.id,
            destination=tmp_path / name,
            store=store,
            artifact_store=ArtifactStore(tmp_path / "artifacts"),
        )
        return manifest.entity_counts

    assert (await exported("before.zip"))["providers"] == 2
    await store.delete(ProviderProfile, provider.id)
    counts = await exported("after.zip")
    assert counts["context_snapshots"] == 1
    assert counts["providers"] == 1


async def test_export_carries_project_records_kept_outside_the_entity_table(tmp_path):
    from sqlalchemy import insert

    from nebula.v3.application_model.persistence import edits, graphs
    from nebula.v3.butler_memory import ButlerMemoryService
    from nebula.v3.database import (
        ButlerMemoryItemRow,
        ChatTurnStepEventRow,
        LinkedMemoryCardRow,
        LinkedMemoryCardSourceRow,
        LinkedMemoryLinkRow,
        ResourceRelationRow,
    )
    from nebula.v3.domain import ChatTurn, utc_now

    store = NebulaStore(tmp_path / "nebula.db")
    artifacts = ArtifactStore(tmp_path / "artifacts")
    memory = ButlerMemoryService(tmp_path / "butler-memory.sqlite3")
    own = await store.create(Engagement(name="Exported"))
    other = await store.create(Engagement(name="Another client"))
    provider = await store.create(
        ProviderProfile(name="Provider", provider_type="openai")
    )
    stamp = utc_now().isoformat()
    for project in (own, other):
        chat = await store.create(
            ChatSession(
                engagement_id=project.id,
                title="Chat",
                model="model",
                provider_profile_id=provider.id,
            )
        )
        turn = await store.create(
            ChatTurn(
                engagement_id=project.id,
                session_id=chat.id,
                provider_profile_id=provider.id,
                model="model",
            )
        )
        name = project.name
        async with store.database.session() as session:
            # More steps than one page, so paging shows.
            for number in range(1, 252 if project is own else 2):
                session.add(
                    ChatTurnStepEventRow(
                        id=f"{turn.id}-{number}",
                        turn_id=turn.id,
                        sequence=number,
                        step=number,
                        event_type="tool.completed",
                        payload={
                            "name": "http.request",
                            "arguments": {
                                "headers": {
                                    "Accept": "text/html",
                                    "X-Api-Key": "step-api-key-value",
                                    "X-Note": "Bearer abcdefghijklmnop1234",
                                }
                            },
                            "provider_result": f"result of {name}",
                            "reasoning_state": {"opaque": "replay-only"},
                            "provider_call": {
                                "function": {
                                    "name": "http.request",
                                    "arguments": '{"headers": {"X-Pin": "4821"}}',
                                }
                            },
                        },
                        idempotency_key=f"step-{number}",
                    )
                )
            card = dict(
                engagement_id=project.id,
                scope="project",
                kind="fact",
                title=f"Card of {name}",
                summary="Summary",
                authority="observed",
                audience="all",
                state="active",
                curator_version="1",
                curator_model="model",
                verified_at=stamp,
                created_at=stamp,
                updated_at=stamp,
                revision=1,
            )
            for suffix in ("a", "b"):
                session.add(
                    LinkedMemoryCardRow(
                        id=f"{suffix}-{project.id}", content_hash=suffix * 64, **card
                    )
                )
            session.add(
                LinkedMemoryCardSourceRow(
                    id=f"s-{project.id}",
                    card_id=f"a-{project.id}",
                    engagement_id=project.id,
                    kind="message",
                    ref={"session_id": chat.id},
                    excerpt=f"Quote of {name}",
                    excerpt_hash="c" * 64,
                    captured_at=stamp,
                )
            )
            session.add(
                LinkedMemoryLinkRow(
                    id=f"l-{project.id}",
                    engagement_id=project.id,
                    from_card=f"a-{project.id}",
                    to_card=f"b-{project.id}",
                    type="supports",
                    state="active",
                    reason="Synthetic",
                    basis="curator",
                    confidence=80,
                    curator_version="1",
                    curator_model="model",
                    created_at=stamp,
                    updated_at=stamp,
                )
            )
            session.add(
                ResourceRelationRow(
                    id=f"r-{project.id}",
                    project_id=project.id,
                    source_kind="findings",
                    source_id="finding",
                    predicate="supported_by",
                    target_kind="evidence",
                    target_id="evidence",
                    provenance={"secret_ref": "keyring:entry"},
                )
            )
            await session.execute(
                insert(graphs).values(
                    project_id=project.id, revision=1, payload={"owner": name}
                )
            )
            await session.execute(
                insert(edits).values(
                    project_id=project.id,
                    revision=1,
                    idempotency_key="edit",
                    digest="d" * 64,
                    payload={"owner": name},
                )
            )
        for scope in ("project_lesson", "global_lesson"):
            await memory._save(
                source_project_id=project.id,
                scope=scope,
                content=f"The {scope} saved while working on {project.id}.",
                source_kind="verified_core_result",
                source_label="Synthetic",
                source_ref=None,
            )

    destination = tmp_path / "records.nebula.zip"
    manifest = await export_engagement(
        engagement_id=own.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
        butler_memory_path=memory.path,
    )

    with zipfile.ZipFile(destination) as archive:
        assert set(manifest.record_counts) <= set(manifest.files)
        content = {
            name: json.loads(archive.read(name)) for name in manifest.record_counts
        }
        for name, digest in manifest.files.items():
            assert _sha256(archive.read(name)) == digest
    assert manifest.record_counts == {
        "chat_turn_steps.json": 251,
        "resource_relations.json": 1,
        "application_graphs.json": 1,
        "application_graph_edits.json": 1,
        "linked_memory_cards.json": 2,
        "linked_memory_card_sources.json": 1,
        "linked_memory_links.json": 1,
        "butler_project_memory.json": 1,
    }
    assert {name: len(rows) for name, rows in content.items()} == manifest.record_counts
    assert [step["sequence"] for step in content["chat_turn_steps.json"]] == list(
        range(1, 252)
    )
    assert content["chat_turn_steps.json"][0]["payload"] == {
        "name": "http.request",
        "arguments": {
            "headers": {
                "Accept": "text/html",
                "X-Api-Key": "[redacted]",
                "X-Note": "[redacted]",
            }
        },
        "provider_result": "result of Exported",
    }
    assert content["resource_relations.json"][0]["provenance"] == {"secret_ref": None}
    assert content["application_graphs.json"][0]["payload"] == {"owner": "Exported"}
    assert content["butler_project_memory.json"][0]["scope_key"] == own.id
    everything = json.dumps(content)
    assert "Another client" not in everything and other.id not in everything
    assert "butler_global_memory" in manifest.excluded_records

    # A supervised Core keeps the same memory in the database.
    async with store.database.session() as session:
        row = content["butler_project_memory.json"][0]
        session.add(ButlerMemoryItemRow(**{**row, "content": "From the database."}))
    manifest = await export_engagement(
        engagement_id=own.id,
        destination=destination,
        store=store,
        artifact_store=artifacts,
        overwrite=True,
    )
    with zipfile.ZipFile(destination) as archive:
        (lesson,) = json.loads(archive.read("butler_project_memory.json"))
    assert lesson["content"] == "From the database."


async def test_export_keeps_header_dicts_without_their_credentials(tmp_path):
    from nebula.v3.domain import McpServerProfile, Observation
    from nebula.v3.exporter import _export_entity

    note = Observation(
        engagement_id="project",
        observation_type="note",
        title="Recorded request",
        metadata={
            "headers": {
                "Host": "example.test",
                "Content-Type": "text/html",
                "Cookie": "sid=private",
                "X-Acme-Auth": "private",
                "X-Forwarded-Host": "example.test",
                "X-Forwarded-Author": "someone",
                "Set-Cookie": ["a=private", "b=private"],
                "Accept": ["text/html", "text/plain"],
            },
            "response_headers": {"X-CSRF-Token": "private", "Server": "nginx"},
        },
    )
    assert _export_entity(note)["metadata"] == {
        "headers": {
            "Host": "example.test",
            "Content-Type": "text/html",
            "Cookie": "[redacted]",
            "X-Acme-Auth": "[redacted]",
            "X-Forwarded-Host": "example.test",
            "X-Forwarded-Author": "[redacted]",
            "Set-Cookie": "[redacted]",
            "Accept": ["text/html", "text/plain"],
        },
        "response_headers": {"X-CSRF-Token": "[redacted]", "Server": "nginx"},
    }
    # A profile's headers configure this installation; they never leave it.
    profile = McpServerProfile.model_construct(metadata={"headers": {"X-Site": "a"}})
    assert _export_entity(profile)["metadata"] == {"headers": {}}


_NAMES = (
    "Authorization Cookie Set-Cookie X-Api-Key X-AuthKey X-Pwd X-Sid SID X-CSRF DPoP "
    "X-Otp X-Bearer X-Oauth X-Pin X-Anything"
).split()


@pytest.mark.parametrize("name", _NAMES)
@pytest.mark.parametrize(
    "field",
    ["headers", "header", "requestHeaders", "request-headers", "raw_headers"],
)
def test_export_keeps_only_harmless_header_values_in_every_shape(field, name):
    from nebula.v3.export_redaction import clean

    secret = "s3cretletters"
    shapes = [
        {"Host": "example.test", name: secret},
        {"Host": "example.test", name: [secret]},
        {"Host": "example.test", name: {"value": secret}},
        [["Host", "example.test"], [name, secret]],
        [("Host", "example.test"), (name, secret)],
        ["Host", "example.test", name, "secretletters"],
        [{"name": "Host", "value": "example.test"}, {"name": name, "value": secret}],
        [{"Key": "Host", "Value": "example.test"}, {"Key": name, "Value": [secret]}],
        ["Host: example.test", f"{name}: {secret}"],
        f"Host: example.test\r\n{name}: {secret}",
        f"GET /path HTTP/1.1\nHost: example.test\n{name}:{secret}\n",
        f"< Host: example.test\n< {name}: Basic {secret}\n folded {secret}",
        json.dumps({"Host": "example.test", name: secret}),
    ]
    for shape in shapes:
        for text in (False, True):
            kept = json.dumps(clean({"a": [{field: shape}]}, text=text))
            assert "example.test" in kept and name in kept, shape
            assert "secret" not in kept and "s3cret" not in kept, (shape, kept)


@pytest.mark.parametrize(
    "value",
    [
        "Basic dTpw",
        "https://example.test/?access_token=abc",
        "https://example.test/#id_token=abc&x=1",
        "https://user:abc@example.test/",
        "example.test\r\nX-Pin: abc",
    ],
)
def test_export_cleans_the_values_of_harmless_headers(value):
    from nebula.v3.export_redaction import clean

    for headers in ({"Referer": value}, [["Referer", value]], f"Referer: {value}"):
        kept = json.dumps(clean({"headers": headers}))
        assert "abc" not in kept and "dTpw" not in kept, kept


def test_export_keeps_what_is_no_credential():
    from nebula.v3.export_redaction import clean

    record = {
        "headers": {
            "Host": "example.test",
            "Accept": "text/html;q=0.9",
            "Location": "https://example.test/next?page=2",
            "Content-Length": 12,
        },
        "column_headers": ["Host", "Open ports", "Severity"],
        "has_cookies": True,
        "session_id": "chat-1",
        "text": "SID: S-1-5-21-1004\nNote: open\nHost: example.test\n[1] done",
        "json": '{"b": 1.50, "session_id": "chat-1"}',
        "command": "grep -H 'a1' f; ldapsearch -H ldap://192.0.2.1 -u",
        "time": "HTTP/1.1 200 OK\nServer: nginx\n\nTotal: 3",
    }
    assert clean(record, text=True) == record


@pytest.mark.parametrize(
    "cookies",
    [
        {"sid": "abc"},
        {"sid": {"value": "abc", "path": "/"}},
        [{"name": "sid", "value": "abc", "domain": "example.test"}],
        ["sid=abc"],
        "sid=abc",
    ],
)
def test_export_removes_cookie_values(cookies):
    from nebula.v3.export_redaction import clean

    for field in ("cookies", "cookie", "setCookie", "cookie_jar"):
        assert "abc" not in json.dumps(clean({field: cookies}))


@pytest.mark.parametrize(
    "text",
    [
        '{"headers": {"X-Pin": "abc"}}',
        '{"call": "{\\"headers\\": {\\"X-Pin\\": \\"abc\\"}}"}',
        '[{"name": "Cookie", "value": "abc"}]',
        '{"cut": {"Authorization": "Digest user=\\"abc\\", nonce=\\"abc\\"", "b',
        '"{\\"Authorization\\": \\"Basic abc\\", \\"b',
        'before\n{"headers": {"X-Pin": "abc"}}\nafter',
        'x = {"name": "X-Pin", "value": "abc"}; {',
        "> GET / HTTP/1.1\n> Host: example.test\n> SID: abc\n>\n< HTTP/2 200\n< Token: abc",
        "Cookie: sid=abc; b=abc",
        "b'GET / HTTP/1.1\\r\\nCookie: sid=abc\\r\\n\\r\\n'",
        "curl -H 'X-Pin: abc' -H \"Authorization: Basic abc\" https://example.test",
        "curl -H X-Pin:abc --cookie 'sid=abc; b=abc' -u user:abc https://example.test",
        "requests.get(url, headers={'Authorization': 'Basic abc', 'Cookie': 'abc'})",
        "session.headers['X-Pin'] = 'abc'",
        "https://example.test/?access_token=abc4567890123456",
        "git clone https://user:abc@example.test/repo",
        "curl -sSu user:abc https://example.test",
        "* [HTTP/2] [1] [authorization: Bearer abc]\n* [HTTP/2] [1] [cookie: sid=abc]",
        "iwr https://example.test -Headers @{Authorization='Bearer abc'}",
        '{"password": "abc", "token": "abc"}',
    ],
)
def test_export_removes_header_credentials_from_tool_text(text):
    from nebula.v3.export_redaction import clean

    for record in (
        {"provider_result": text},
        {"artifacts": [{"preview": text}]},
        {"response_text": f"I ran this:\n{text}"},
    ):
        kept = json.dumps(clean(record, text=True))
        assert "abc" not in kept, kept


async def test_export_reads_large_rows_in_small_pages(tmp_path, monkeypatch):
    from nebula.v3 import exporter
    from nebula.v3.database import ChatTurnStepEventRow
    from nebula.v3.domain import ChatTurn

    store = NebulaStore(tmp_path / "nebula.db")
    engagement = await store.create(Engagement(name="Large steps"))
    provider = await store.create(ProviderProfile(name="P", provider_type="openai"))
    chat = await store.create(
        ChatSession(
            engagement_id=engagement.id,
            title="Chat",
            model="model",
            provider_profile_id=provider.id,
        )
    )
    turn = await store.create(
        ChatTurn(
            engagement_id=engagement.id,
            session_id=chat.id,
            provider_profile_id=provider.id,
            model="model",
        )
    )
    async with store.database.session() as session:
        for number in range(1, 41):
            session.add(
                ChatTurnStepEventRow(
                    id=f"step-{number}",
                    turn_id=turn.id,
                    sequence=number,
                    step=number,
                    event_type="tool.completed",
                    payload={"provider_result": "x " * 5_000},
                    idempotency_key=f"step-{number}",
                )
            )
    monkeypatch.setattr(exporter, "_ROW_PAGE_CHARACTERS", 100_000, raising=False)
    pages = []
    write_items = exporter._BundleWriter.write_items

    def written(self, items):
        if items and "sequence" in items[0] and "step" in items[0]:
            pages.append([item["sequence"] for item in items])
        write_items(self, items)

    monkeypatch.setattr(exporter._BundleWriter, "write_items", written)
    await export_engagement(
        engagement_id=engagement.id,
        destination=tmp_path / "large.nebula.zip",
        store=store,
        artifact_store=ArtifactStore(tmp_path / "artifacts"),
    )
    assert [number for page in pages for number in page] == list(range(1, 41))
    assert max(map(len, pages)) <= 10


def test_export_keeps_report_values_whatever_their_field_is_called():
    from nebula.v3.domain import Report
    from nebula.v3.exporter import _export_entity

    values = {
        "table_header": "Quarter results: north",
        "page_header": ["First page", "Second page"],
        "fortune_cookie": "Good news",
        "secret_ref_note": "None used",
    }
    report = Report(
        engagement_id="one",
        title="Synthetic",
        field_values=values,
        metadata={"request_headers": {"X-Pin": "abc"}},
    )
    exported = _export_entity(report)
    assert exported["field_values"] == values
    assert exported["metadata"] == {"request_headers": {"X-Pin": "[redacted]"}}
