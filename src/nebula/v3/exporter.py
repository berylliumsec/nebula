"""Portable, integrity-manifested Nebula 3 engagement exports."""

from __future__ import annotations

from .diagnostics import record_caught_exception

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from pydantic import BaseModel, Field
from sqlalchemy import select

from .artifacts import ArtifactStore
from .database import EntityRow
from .domain import (
    ENTITY_MODELS,
    Advisory,
    AgentAttempt,
    AgentRun,
    Approval,
    Artifact,
    ChatMessage,
    ChatSession,
    ContextSegment,
    ContextSnapshot,
    Correlation,
    Engagement,
    Entity,
    Evidence,
    Finding,
    GeneratedDraft,
    HarnessProfile,
    HarnessSession,
    KnowledgeSource,
    McpServerProfile,
    OperatorExecution,
    OperatorProfile,
    ProviderProfile,
    Report,
    ReportRender,
    ScopeImport,
    SourceSnapshot,
    utc_now,
)
from .storage import NebulaStore
from .terminal_history import TerminalCommandHistory


class ExportError(RuntimeError):
    pass


class ExportSpaceError(ExportError):
    """The Core host has too little free disk to continue an export."""


# Internal telemetry, request snapshots and export jobs, left out of every
# bundle. They are Core's own operating records rather than engagement
# content, and on a large project they are most of its size.
EXCLUDED_ENTITY_KINDS = frozenset(
    {
        "chat_snapshot_parts",
        "engagement_exports",
        "harness_quota_observations",
        "workspace_provenance_observations",
    }
)
DEFAULT_FREE_SPACE_FLOOR_BYTES = 5 << 30
ExportProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


class ExportManifest(BaseModel):
    format: str = "nebula-engagement-bundle"
    format_version: int = 3
    engagement_id: str
    exported_at: str
    entity_counts: dict[str, int] = Field(default_factory=dict)
    event_count: int = 0
    run_event_count: int = 0
    operation_event_count: int = 0
    terminal_command_count: int = 0
    excluded_entity_kinds: list[str] = Field(default_factory=list)
    artifact_files_included: bool = True
    files: dict[str, str] = Field(default_factory=dict)


def _json_bytes(value: Any) -> bytes:
    return (
        json.dumps(
            value,
            sort_keys=True,
            indent=2,
            ensure_ascii=False,
            separators=(",", ": "),
        ).encode("utf-8")
        + b"\n"
    )


_SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-csrf-token",
    }
)


def _portable_header_pairs(pairs: list[Any]) -> list[Any]:
    """Keep recorded (name, value) header pairs, redacting credential values."""

    cleaned: list[Any] = []
    for pair in pairs:
        if (
            isinstance(pair, (list, tuple))
            and len(pair) == 2
            and isinstance(pair[0], str)
        ):
            name, value = pair
            lowered = name.lower()
            if (
                lowered in _SENSITIVE_HEADER_NAMES
                or "token" in lowered
                or "secret" in lowered
            ):
                value = "[redacted]"
            cleaned.append([name, value])
        else:
            cleaned.append(_credential_free(pair))
    return cleaned


def _credential_free(value: Any) -> Any:
    """Remove machine-local auth bindings while retaining portable snapshots."""

    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            lowered = key.lower()
            if lowered == "headers" and isinstance(item, list):
                # Recorded browser traffic (intercepts, repeater tabs) keeps its
                # header pairs; only a dict-shaped headers binding is a
                # machine-local credential set.
                cleaned[key] = _portable_header_pairs(item)
                continue
            if "secret_ref" in lowered or lowered in {
                "authorization",
                "headers",
                "environment_secret_refs",
                "header_secret_refs",
            }:
                cleaned[key] = {} if isinstance(item, dict) else None
                continue
            cleaned[key] = _credential_free(item)
        return cleaned
    if isinstance(value, list):
        return [_credential_free(item) for item in value]
    return value


def _export_entity(entity: Entity) -> dict[str, Any]:
    return _credential_free(entity.model_dump(mode="json"))


# Kinds that can hold records outside the project. They are written after
# every project record, once all references to them are known.
_REFERENCE_MODELS = (
    ProviderProfile,
    HarnessProfile,
    McpServerProfile,
    OperatorProfile,
    Advisory,
    SourceSnapshot,
    Artifact,
)


class _References:
    """Records outside the project's own kinds that the bundle must carry."""

    def __init__(self) -> None:
        self.provider_ids: set[str] = set()
        # A compaction keeps the ID of the provider that wrote it, and does not
        # stop that provider from being deleted later.
        self.compactor_provider_ids: set[str] = set()
        self.harness_profile_ids: set[str] = set()
        # Drafts keep the ID of the runtime that wrote them, and do not stop
        # its harness profile from being deleted later.
        self.draft_harness_profile_ids: set[str] = set()
        self.mcp_profile_ids: set[str] = set()
        self.required_operator_ids: set[str] = set()
        self.possible_operator_ids: set[str] = set()
        self.advisory_ids: set[str] = set()
        self.artifact_ids: set[str] = set()
        self.run_ids: list[str] = []

    def collect(self, entity: Entity) -> None:
        if isinstance(entity, Engagement) and entity.owner_id:
            self.required_operator_ids.add(entity.owner_id)
        elif isinstance(entity, Evidence):
            if entity.captured_by:
                self.possible_operator_ids.add(entity.captured_by)
            if entity.artifact_id:
                self.artifact_ids.add(entity.artifact_id)
        elif isinstance(entity, Finding) and entity.verifier_id:
            self.required_operator_ids.add(entity.verifier_id)
        elif isinstance(entity, Correlation):
            self.advisory_ids.add(entity.advisory_id)
            if entity.analyst_id:
                self.required_operator_ids.add(entity.analyst_id)
        elif isinstance(entity, Report):
            if entity.signed_off_by:
                self.required_operator_ids.add(entity.signed_off_by)
            self.artifact_ids.update(entity.artifact_ids)
        elif isinstance(entity, Approval):
            self.possible_operator_ids.add(entity.requested_by)
            if entity.decided_by:
                self.possible_operator_ids.add(entity.decided_by)
        elif isinstance(entity, AgentRun):
            self.run_ids.append(entity.id)
            if entity.supervisor_provider_id:
                self.provider_ids.add(entity.supervisor_provider_id)
            if entity.harness_profile_id:
                self.harness_profile_ids.add(entity.harness_profile_id)
        elif isinstance(entity, AgentAttempt) and entity.provider_profile_id:
            self.provider_ids.add(entity.provider_profile_id)
        elif isinstance(entity, OperatorExecution):
            self.possible_operator_ids.add(entity.operator_id)
            self.artifact_ids.add(entity.source_artifact_id)
            self.artifact_ids.update(
                artifact_id
                for artifact_id in (
                    entity.stdout_artifact_id,
                    entity.stderr_artifact_id,
                    entity.redacted_stdout_artifact_id,
                    entity.redacted_stderr_artifact_id,
                    entity.manifest_artifact_id,
                )
                if artifact_id
            )
        elif isinstance(entity, GeneratedDraft):
            if entity.metadata.get("backend_kind") == "harness":
                self.draft_harness_profile_ids.add(entity.provider_profile_id)
            else:
                self.provider_ids.add(entity.provider_profile_id)
        elif isinstance(entity, ReportRender):
            self.artifact_ids.update(
                artifact_id
                for artifact_id in (entity.snapshot_artifact_id, entity.pdf_artifact_id)
                if artifact_id
            )
        elif isinstance(entity, ChatSession):
            if entity.provider_profile_id:
                self.provider_ids.add(entity.provider_profile_id)
            if entity.harness_profile_id:
                self.harness_profile_ids.add(entity.harness_profile_id)
        elif isinstance(entity, HarnessSession):
            self.harness_profile_ids.add(entity.harness_profile_id)
            self.mcp_profile_ids.update(entity.mcp_server_ids)
        elif isinstance(entity, (ContextSnapshot, ContextSegment)):
            self.compactor_provider_ids.add(entity.provider_profile_id)
        elif isinstance(entity, ChatMessage):
            if entity.provider_profile_id:
                self.provider_ids.add(entity.provider_profile_id)
            self.artifact_ids.update(
                citation.artifact_id
                for citation in entity.citations
                if citation.artifact_id
            )
            for block in entity.content_blocks:
                if block.artifact_id:
                    self.artifact_ids.add(block.artifact_id)
                preview_id = block.metadata.get("preview_artifact_id")
                if isinstance(preview_id, str):
                    self.artifact_ids.add(preview_id)
        elif isinstance(entity, KnowledgeSource) and entity.artifact_id:
            self.artifact_ids.add(entity.artifact_id)
        elif isinstance(entity, ScopeImport):
            self.artifact_ids.add(entity.artifact_id)
        elif isinstance(entity, SourceSnapshot) and entity.artifact_id:
            self.artifact_ids.add(entity.artifact_id)
        if isinstance(entity, Artifact) and entity.parent_artifact_id:
            self.artifact_ids.add(entity.parent_artifact_id)


class _HashingStream:
    """A zip entry writer that hashes what it writes."""

    def __init__(self, entry) -> None:
        self.entry = entry
        self.digest = hashlib.sha256()

    def write(self, data: bytes) -> None:
        self.digest.update(data)
        self.entry.write(data)


class _BundleWriter:
    """Writes one bundle a record page at a time; never holds a whole file.

    Every method blocks and is called from a worker thread, one at a time.
    """

    def __init__(self, temporary_path: Path, *, free_space_floor: int) -> None:
        self.temporary_path = temporary_path
        self.free_space_floor = free_space_floor
        self.files: dict[str, str] = {}
        self.archive = zipfile.ZipFile(
            temporary_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=6,
            allowZip64=True,
        )
        self._entry: _HashingStream | None = None
        self._entry_name: str | None = None
        self._entry_items = 0

    def check_space(self) -> None:
        free = shutil.disk_usage(self.temporary_path.parent).free
        if free < self.free_space_floor:
            raise ExportSpaceError(
                "The Core host is running out of disk space: "
                f"{_gib(free)} free, and exports stop before less than "
                f"{_gib(self.free_space_floor)} is left. Free space on the "
                "Core host, or export without artifact files, then export again."
            )

    def begin_array(self, name: str) -> None:
        assert self._entry is None
        self._entry = _HashingStream(
            self.archive.open(name, mode="w", force_zip64=True)
        )
        self._entry_name = name
        self._entry_items = 0
        self._entry.write(b"[")

    def write_items(self, items: list[Any]) -> None:
        assert self._entry is not None
        self.check_space()
        for item in items:
            self._entry.write(b"\n" if self._entry_items == 0 else b",\n")
            self._entry.write(
                json.dumps(
                    item,
                    sort_keys=True,
                    indent=2,
                    ensure_ascii=False,
                    separators=(",", ": "),
                ).encode("utf-8")
            )
            self._entry_items += 1

    def end_array(self) -> None:
        assert self._entry is not None and self._entry_name is not None
        self._entry.write(b"\n]\n" if self._entry_items else b"]\n")
        self._entry.entry.close()
        self.files[self._entry_name] = self._entry.digest.hexdigest()
        self._entry = None
        self._entry_name = None

    def write_array(self, name: str, items: list[Any]) -> None:
        self.begin_array(name)
        self.write_items(items)
        self.end_array()

    def write_blob(self, artifact_store: ArtifactStore, digest: str) -> None:
        self.check_space()
        name = f"blobs/sha256/{digest}"
        hashed = hashlib.sha256()
        try:
            source = artifact_store.path_for_digest(digest).open("rb")
        except OSError as exc:
            raise ExportError(
                f"artifact failed integrity verification: blob {digest} is missing"
            ) from exc
        with source, self.archive.open(name, mode="w", force_zip64=True) as entry:
            while chunk := source.read(1024 * 1024):
                hashed.update(chunk)
                entry.write(chunk)
        if hashed.hexdigest() != digest:
            raise ExportError(
                f"artifact failed integrity verification: blob {digest} changed"
            )
        self.files[name] = digest

    def finish(self, manifest: ExportManifest, destination: Path) -> None:
        self.archive.writestr(
            "manifest.json", _json_bytes(manifest.model_dump(mode="json"))
        )
        self.archive.close()
        with self.temporary_path.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(self.temporary_path, destination)

    def abort(self) -> None:
        try:
            if self._entry is not None:
                self._entry.entry.close()
            self.archive.close()
        except Exception as caught_error:  # noqa: BLE001
            # diagnostic-expected: a half-written archive is discarded below.
            record_caught_exception(
                "evidence",
                "evidence.exporter.abort_close_failed",
                "A partial export archive could not be closed before removal.",
                caught_error,
                stage="exporter",
            )
        finally:
            self.temporary_path.unlink(missing_ok=True)


def _gib(value: int) -> str:
    return f"{value / (1 << 30):.1f} GiB"


def free_space_floor_bytes() -> int:
    """Free disk an export always leaves on the Core host (default 5 GiB)."""

    raw = os.environ.get("NEBULA_EXPORT_FREE_SPACE_FLOOR_BYTES", "")
    try:
        return max(0, int(raw)) if raw else DEFAULT_FREE_SPACE_FLOOR_BYTES
    except ValueError:
        # diagnostic-expected: a malformed override keeps the default floor.
        return DEFAULT_FREE_SPACE_FLOOR_BYTES


async def _project_ids_of(
    store: NebulaStore, model: type[Entity], ids: set[str], engagement_id: str
) -> tuple[set[str], set[str]]:
    """Which of ``ids`` exist, and which of those belong to another project."""

    present: set[str] = set()
    outside: set[str] = set()
    ordered = sorted(ids)
    for start in range(0, len(ordered), 500):
        page = ordered[start : start + 500]
        async with store.database.session(bulk=True) as session:
            rows = await session.execute(
                select(EntityRow.id, EntityRow.engagement_id).where(
                    EntityRow.kind == model.entity_kind, EntityRow.id.in_(page)
                )
            )
            for row in rows:
                present.add(row.id)
                if row.engagement_id != engagement_id:
                    outside.add(row.id)
    return present, outside


class _Export:
    def __init__(
        self,
        *,
        engagement_id: str,
        store: NebulaStore,
        artifact_store: ArtifactStore,
        writer: _BundleWriter,
        include_artifact_files: bool,
        progress: ExportProgressCallback | None,
    ) -> None:
        self.engagement_id = engagement_id
        self.store = store
        self.artifact_store = artifact_store
        self.writer = writer
        self.include_artifact_files = include_artifact_files
        self.progress = progress
        self.references = _References()
        self.counts: dict[str, int] = {}
        self.blob_digests: set[str] = set()
        self.records = 0

    async def _report(self, phase: str, **detail: Any) -> None:
        if self.progress is not None:
            await self.progress({"phase": phase, "records": self.records, **detail})

    async def _write_entities(
        self,
        model: type[Entity],
        pages: AsyncIterator[list[Entity]],
        extra: list[Entity] | Callable[[], Awaitable[list[Entity]]] = (),
    ) -> None:
        """Stream one kind's project records, then ``extra`` from elsewhere.

        ``extra`` may be a coroutine function, resolved after the project's
        records have streamed (and added their references).
        """

        kind = model.entity_kind
        name = f"entities/{kind}.json"
        started = False

        async def write(entities: list[Entity]) -> None:
            nonlocal started
            for entity in entities:
                self.references.collect(entity)
                if isinstance(entity, Artifact):
                    self.blob_digests.add(entity.sha256)
            if not started:
                await asyncio.to_thread(self.writer.begin_array, name)
                started = True
            await asyncio.to_thread(
                self.writer.write_items, [_export_entity(entity) for entity in entities]
            )
            self.counts[kind] = self.counts.get(kind, 0) + len(entities)
            self.records += len(entities)
            await self._report("records", kind=kind)

        async for page in pages:
            await write(page)
        if callable(extra):
            extra = await extra()
        if extra:
            for start in range(0, len(extra), 500):
                await write(extra[start : start + 500])
        if started:
            await asyncio.to_thread(self.writer.end_array)

    def _project_pages(self, model: type[Entity]) -> AsyncIterator[list[Entity]]:
        return self.store.iter_project_entity_pages(model, self.engagement_id)

    async def _outside(
        self,
        model: type[Entity],
        ids: set[str],
        *,
        source: str,
        required: bool = True,
    ) -> list[Entity]:
        """Referenced records of another project or of no project."""

        present, outside = await _project_ids_of(
            self.store, model, ids, self.engagement_id
        )
        missing = sorted(ids - present)
        if missing and required:
            raise ExportError(
                f"{source} references missing {model.entity_kind} entity: {missing[0]}"
            )
        found = await self.store.get_many(model, outside)
        return [found[entity_id] for entity_id in sorted(found)]

    async def run(self) -> ExportManifest:
        for model in ENTITY_MODELS:
            if model.entity_kind in EXCLUDED_ENTITY_KINDS or model in _REFERENCE_MODELS:
                continue
            await self._write_entities(model, self._project_pages(model))

        run_event_count = await self._write_run_events()
        operation_event_count = await self._write_operation_events()
        terminal_count = await self._write_terminal_records()
        references = self.references

        await self._write_entities(
            ProviderProfile,
            self._project_pages(ProviderProfile),
            await self._outside(
                ProviderProfile, references.provider_ids, source="engagement data"
            )
            + await self._outside(
                ProviderProfile,
                references.compactor_provider_ids - references.provider_ids,
                source="compacted context",
                required=False,
            ),
        )
        await self._write_entities(
            HarnessProfile,
            self._project_pages(HarnessProfile),
            await self._outside(
                HarnessProfile,
                references.harness_profile_ids,
                source="engagement harness data",
            )
            + await self._outside(
                HarnessProfile,
                references.draft_harness_profile_ids - references.harness_profile_ids,
                source="execution notes",
                required=False,
            ),
        )
        await self._write_entities(
            McpServerProfile,
            self._project_pages(McpServerProfile),
            await self._outside(
                McpServerProfile,
                references.mcp_profile_ids,
                source="engagement MCP data",
            ),
        )
        # Approval requesters and event actors may be agent or system names;
        # they are included only when they are an actual operator profile.
        operators = await self._outside(
            OperatorProfile,
            references.required_operator_ids,
            source="engagement data",
        )
        operators += await self._outside(
            OperatorProfile,
            references.possible_operator_ids - references.required_operator_ids,
            source="engagement data",
            required=False,
        )
        await self._write_entities(
            OperatorProfile, self._project_pages(OperatorProfile), operators
        )

        advisories: list[Entity] = []
        if references.advisory_ids:
            wanted = sorted(references.advisory_ids)
            for start in range(0, len(wanted), 500):
                async for advisory in self.store.iter_readable_entities(
                    Advisory, {"advisory_id": wanted[start : start + 500]}
                ):
                    if getattr(advisory, "engagement_id", None) != self.engagement_id:
                        advisories.append(advisory)
        await self._write_entities(Advisory, self._project_pages(Advisory), advisories)
        snapshot_ids: set[str] = set()
        for advisory in advisories:
            if isinstance(advisory, Advisory) and advisory.source_snapshot_id:
                snapshot_ids.add(advisory.source_snapshot_id)
        await self._write_entities(
            SourceSnapshot,
            self._project_pages(SourceSnapshot),
            await self._outside(
                SourceSnapshot, snapshot_ids, source="advisory source snapshot"
            ),
        )

        # The project's own artifacts, then the ones it references outside the
        # project and their parents. Project artifacts' parents join the
        # references while they stream, so the outside set is resolved after.
        await self._write_entities(
            Artifact, self._project_pages(Artifact), self._outside_artifacts
        )

        if self.include_artifact_files:
            total = len(self.blob_digests)
            for index, digest in enumerate(sorted(self.blob_digests), start=1):
                await asyncio.to_thread(
                    self.writer.write_blob, self.artifact_store, digest
                )
                if index % 200 == 0 or index == total:
                    await self._report("files", files=index, files_total=total)

        return ExportManifest(
            engagement_id=self.engagement_id,
            exported_at=utc_now().isoformat(),
            entity_counts=dict(sorted(self.counts.items())),
            event_count=run_event_count + operation_event_count,
            run_event_count=run_event_count,
            operation_event_count=operation_event_count,
            terminal_command_count=terminal_count,
            excluded_entity_kinds=sorted(EXCLUDED_ENTITY_KINDS),
            artifact_files_included=self.include_artifact_files,
            files=dict(sorted(self.writer.files.items())),
        )

    async def _outside_artifacts(self) -> list[Entity]:
        extras: list[Entity] = []
        included: set[str] = set()
        pending = set(self.references.artifact_ids)
        while pending:
            found = [
                artifact
                for artifact in await self._outside(
                    Artifact, pending, source="engagement data"
                )
                if artifact.id not in included
            ]
            included.update(artifact.id for artifact in found)
            extras.extend(found)
            pending = {
                artifact.parent_artifact_id
                for artifact in found
                if isinstance(artifact, Artifact)
                and artifact.parent_artifact_id
                and artifact.parent_artifact_id not in included
            }
        return extras

    async def _write_run_events(self) -> int:
        count = 0
        await asyncio.to_thread(self.writer.begin_array, "events.json")
        for run_id in self.references.run_ids:
            cursor = 0
            while True:
                page = await self.store.replay_events(
                    run_id, after_sequence=cursor, limit=10_000
                )
                if not page:
                    break
                self.references.possible_operator_ids.update(
                    event.actor_id for event in page if event.actor_id is not None
                )
                await asyncio.to_thread(
                    self.writer.write_items,
                    [event.model_dump(mode="json") for event in page],
                )
                count += len(page)
                if len(page) < 10_000:
                    break
                cursor = page[-1].sequence
            await self._report("events", events=count)
        await asyncio.to_thread(self.writer.end_array)
        return count

    async def _write_operation_events(self) -> int:
        count = 0
        await asyncio.to_thread(self.writer.begin_array, "operation_events.json")
        async for page in self.store.iter_operation_event_pages(self.engagement_id):
            self.references.possible_operator_ids.update(
                event.actor_id for event in page if event.actor_id is not None
            )
            await asyncio.to_thread(
                self.writer.write_items,
                [event.model_dump(mode="json") for event in page],
            )
            count += len(page)
            await self._report("events", events=count)
        await asyncio.to_thread(self.writer.end_array)
        return count

    async def _write_terminal_records(self) -> int:
        records, artifact_ids = await TerminalCommandHistory(
            self.store.database,
            store=self.store,
            artifact_store=self.artifact_store,
        ).export_payload(self.engagement_id)
        self.references.artifact_ids.update(artifact_ids)
        await asyncio.to_thread(
            self.writer.write_array, "terminal_commands.json", records
        )
        return len(records)


async def export_engagement(
    *,
    engagement_id: str,
    destination: str | Path,
    store: NebulaStore,
    artifact_store: ArtifactStore,
    overwrite: bool = False,
    include_artifact_files: bool = True,
    progress: ExportProgressCallback | None = None,
    free_space_floor: int | None = None,
) -> ExportManifest:
    """Atomically create a ZIP bundle with per-file SHA-256 verification data.

    Records stream from the database into the archive a page at a time, so a
    project of millions of records is never held in memory. Internal
    telemetry and request snapshots (``EXCLUDED_ENTITY_KINDS``) are left out.
    The archive is written beside ``destination`` and replaces it only once
    complete; a failed or cancelled export leaves no file behind.
    """

    (await store.get(Engagement, engagement_id))
    destination_path = Path(destination).expanduser().resolve()
    if destination_path.exists() and not overwrite:
        raise ExportError(f"destination already exists: {destination_path}")
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=destination_path.parent,
        prefix=f".{destination_path.name}.",
        suffix=".tmp",
    )
    os.close(descriptor)
    writer = _BundleWriter(
        Path(temporary_name),
        free_space_floor=(
            free_space_floor_bytes() if free_space_floor is None else free_space_floor
        ),
    )
    try:
        await asyncio.to_thread(writer.check_space)
        manifest = await _Export(
            engagement_id=engagement_id,
            store=store,
            artifact_store=artifact_store,
            writer=writer,
            include_artifact_files=include_artifact_files,
            progress=progress,
        ).run()
        await asyncio.to_thread(writer.finish, manifest, destination_path)
    except BaseException:
        await asyncio.shield(asyncio.to_thread(writer.abort))
        raise
    return manifest


__all__ = [
    "EXCLUDED_ENTITY_KINDS",
    "ExportError",
    "ExportManifest",
    "ExportSpaceError",
    "export_engagement",
]
