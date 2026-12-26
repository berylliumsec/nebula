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
