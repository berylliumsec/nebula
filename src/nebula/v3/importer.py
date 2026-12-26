"""Transactional, read-only importer for Nebula 2.x engagement folders."""

from __future__ import annotations

from .diagnostics import record_caught_exception

import hashlib
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import Field, ValidationError

from .artifacts import ArtifactStore, StoredArtifact
from .domain import (
    Asset,
    Engagement,
    Evidence,
    KnowledgeSource,
    NebulaModel,
    Observation,
    ScopePolicy,
    utc_now,
)
from .knowledge import LEGACY_CHROMA, LEGACY_KNOWLEDGE_DOCUMENT, imported_knowledge
from .storage import NebulaStore

_UUID_DIRECTORY = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


MAX_PROJECT_NAME = 300


class ImportReport(NebulaModel):
    import_id: str = Field(default_factory=lambda: str(uuid4()))
    source_path: str
    target_engagement_id: str | None = None
    status: str = "running"
    started_at: datetime = Field(default_factory=utc_now)
    completed_at: datetime | None = None
    source_manifest_sha256: str | None = None
    source_file_checksums: dict[str, str] = Field(default_factory=dict)
    imported_counts: dict[str, int] = Field(default_factory=dict)
    skipped: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    source_unchanged: bool = False


class LegacyImportError(RuntimeError):
    pass


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _source_manifest(root: Path) -> tuple[dict[str, str], list[str]]:
    checksums: dict[str, str] = {}
    skipped: list[str] = []
    for current_root, directories, filenames in os.walk(root, followlinks=False):
        current = Path(current_root)
        retained_directories = []
        for name in sorted(directories):
            path = current / name
            relative = _text(path.relative_to(root).as_posix())
            if path.is_symlink():
                target = os.readlink(path)
                checksums[f"{relative}@symlink"] = hashlib.sha256(
                    f"symlink:{target}".encode("utf-8", errors="surrogateescape")
                ).hexdigest()
                skipped.append(relative)
            else:
                retained_directories.append(name)
        directories[:] = retained_directories
        for name in sorted(filenames):
            path = current / name
            relative = _text(path.relative_to(root).as_posix())
            if path.is_symlink():
                target = os.readlink(path)
                checksums[f"{relative}@symlink"] = hashlib.sha256(
                    f"symlink:{target}".encode("utf-8", errors="surrogateescape")
                ).hexdigest()
                skipped.append(relative)
            elif path.is_file():
                checksums[relative] = _sha256_file(path)
    return dict(sorted(checksums.items())), sorted(set(skipped))


def _text(value: Any) -> Any:
    """``value`` with every string in a form the database can store.

    A 2.x folder may hold names that are not UTF-8 and text with NUL bytes.
    A byte that is not UTF-8 is written ``\\xe9``, so names stay distinct.
    """

    if isinstance(value, dict):
        return {_text(key): _text(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_text(item) for item in value]
    if not isinstance(value, str):
        return value
    return re.sub(
        "[\ud800-\udfff]",
        lambda match: (
            f"\\x{code - 0xDC00:02x}"
            if 0xDC80 <= (code := ord(match[0])) <= 0xDCFF
            else f"\\u{code:04x}"
        ),
        value.replace("\x00", "\ufffd"),
    )


def _manifest_digest(checksums: dict[str, str]) -> str:
    canonical = json.dumps(checksums, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()


def _load_json(path: Path, *, required: bool = False) -> dict[str, Any]:
    if not path.exists():
        if required:
            raise LegacyImportError(f"required file is missing: {path.name}")
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        record_caught_exception(
            "storage",
            "storage.importer.caught_failure_001",
            "A handled storage operation raised an exception.",
            exc,
            stage="importer",
        )
        raise LegacyImportError(f"cannot read {path.name}: {exc}") from exc
    if not isinstance(value, dict):
        raise LegacyImportError(f"{path.name} must contain a JSON object")
    return _text(value)


def _safe_text(path: Path, limit: int = 2 * 1024 * 1024) -> tuple[str, bool]:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    truncated = len(data) > limit
    return _text(data[:limit].decode("utf-8", errors="replace")), truncated


def _address_networks(value: str) -> list[str] | None:
    """CIDRs for a single address, a network, or an ``a-b`` range; None otherwise."""

    try:
        return [str(ipaddress.ip_network(value, strict=False))]
    except ValueError:
        # diagnostic-expected: 2.x targets are also written as ranges and hostnames.
        pass
    first_text, separator, last_text = value.partition("-")
    if not separator:
        return None
    try:
        first = ipaddress.ip_address(first_text.strip())
        last = ipaddress.ip_address(last_text.strip())
    except ValueError:
        # diagnostic-expected: hostnames contain hyphens too; the domain check runs next.
        return None
    if first.version != last.version or int(last) < int(first):
        raise ValueError("address range is inverted or mixes IP versions")
    return [str(network) for network in ipaddress.summarize_address_range(first, last)]


def _domain_target(value: str) -> str | None:
    """The scope-policy form of a hostname, or None when the policy rejects it."""

    try:
        return ScopePolicy(
            engagement_id="validation", allowed_domains=[value]
        ).allowed_domains[0]
    except ValueError:
        # diagnostic-expected: rejected hostnames are skipped with a receipt warning.
        return None


def _targets(
    details: dict[str, Any],
) -> tuple[list[str], list[str], list[str], list[str]]:
    cidrs: set[str] = set()
    domains: set[str] = set()
    urls: set[str] = set()
    warnings: list[str] = []

    raw_targets = details.get("ip_addresses", [])
    if not isinstance(raw_targets, list):
        raw_targets = []
    for raw in raw_targets:
        value = str(raw).strip()
        if not value:
            continue
        try:
            networks = _address_networks(value)
        except ValueError as exc:
            # diagnostic-expected: one unusable target is reported, not fatal.
            warnings.append(f"skipped target {value!r}: {exc}")
            continue
        if networks is not None:
            cidrs.update(networks)
            continue
        domain = _domain_target(value)
        if domain is None:
            warnings.append(
                f"skipped target {value!r}: not an IP address, network, "
                "address range, or hostname; add it to the scope manually"
            )
            continue
        domains.add(domain)

    raw_urls = details.get("urls", [])
    if not isinstance(raw_urls, list):
        raw_urls = []
    for raw in raw_urls:
        value = str(raw).strip()
        if not value:
            continue
        # The warnings are kept with the import; leave out a URL's password.
        shown = re.sub(r"(^|//)[^/]*@", r"\1", value)
        try:
            [url] = ScopePolicy(
                engagement_id="validation", allowed_urls=[value]
            ).allowed_urls
        except ValidationError:
            # diagnostic-expected: one unusable URL is reported, not fatal.
            warnings.append(
                f"skipped URL {shown!r}: a scoped URL needs http or https and a "
                "hostname, without credentials or a fragment; add it to the scope "
                "manually"
            )
            continue
        urls.add(url)
        host = urlsplit(url).hostname or ""
        try:
            networks = _address_networks(host)
        except ValueError:
            # diagnostic-expected: a host that only looks like an address is a name.
            networks = None
        if networks is not None:
            cidrs.update(networks)
            continue
        domain = _domain_target(host)
        if domain is None:
            warnings.append(
                f"kept URL {shown!r} but not its host: {host!r} is not a hostname "
                "the scope accepts"
            )
            continue
        domains.add(domain)
    return sorted(cidrs), sorted(domains), sorted(urls), warnings


def _iter_regular_files(root: Path) -> Iterable[Path]:
    if not root.exists() or not root.is_dir():
        return
    for current_root, directories, filenames in os.walk(root, followlinks=False):
        current = Path(current_root)
        directories[:] = sorted(
            name for name in directories if not (current / name).is_symlink()
        )
        for name in sorted(filenames):
            path = current / name
            if path.is_file() and not path.is_symlink():
                yield path


def _chroma_files(chroma_root: Path, engagement_root: Path) -> Iterable[Path]:
    """Select raw Chroma files without misclassifying a whole engagement as Chroma."""

    if chroma_root == engagement_root:
        sqlite_path = chroma_root / "chroma.sqlite3"
        if sqlite_path.is_file():
            yield sqlite_path
        for child in sorted(chroma_root.iterdir()):
            if child.is_dir() and _UUID_DIRECTORY.fullmatch(child.name):
                for _entity in _iter_regular_files(child):
                    yield _entity
        return
    for _entity in _iter_regular_files(chroma_root):
        yield _entity


def _read_chroma_documents(database_path: Path) -> list[tuple[str, dict[str, Any]]]:
    """Read legacy Chroma document metadata without touching the source.

    A database left with a write-ahead log or a hot journal is read from a
    private copy: an immutable handle ignores both, which loses committed
    documents, and any other handle would write beside the source.
    """

    if not database_path.is_file():
        return []
    sidecars = [
        sidecar
        for suffix in ("-wal", "-journal")
        if (sidecar := Path(f"{database_path}{suffix}")).is_file()
        and sidecar.stat().st_size
    ]
    if sidecars:
        with tempfile.TemporaryDirectory(prefix="nebula-chroma-") as private:
            for path in (database_path, *sidecars):
                shutil.copyfile(path, Path(private) / path.name)
            return _chroma_documents(
                sqlite3.connect(Path(private) / database_path.name)
            )
    uri = f"{database_path.resolve().as_uri()}?mode=ro&immutable=1"
    return _chroma_documents(sqlite3.connect(uri, uri=True))


def _chroma_documents(
    connection: sqlite3.Connection,
) -> list[tuple[str, dict[str, Any]]]:
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "embedding_metadata" not in tables:
            return []
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(embedding_metadata)")
        }
        if not {"id", "key"}.issubset(columns):
            return []
        value_columns = [
            name
            for name in ("string_value", "int_value", "float_value", "bool_value")
            if name in columns
        ]
        if not value_columns:
            return []
        query = f"SELECT id, key, {', '.join(value_columns)} FROM embedding_metadata ORDER BY id, key"
        grouped: dict[Any, dict[str, Any]] = defaultdict(dict)
        for row in connection.execute(query):
            identifier, key, *values = row
            value = next((item for item in values if item is not None), None)
            grouped[identifier][key] = value
        documents = []
        for values in grouped.values():
            document = values.pop("chroma:document", None)
            if isinstance(document, str):
                documents.append((_text(document), _text(values)))
        return documents
    finally:
        connection.close()


class LegacyEngagementImporter:
    """Import a 2.x folder as new v3 records while proving source immutability."""

    def __init__(
        self,
        store: NebulaStore,
        artifact_store: ArtifactStore,
        *,
        allow_external_chroma: bool = False,
    ) -> None:
        self.store = store
        self.artifact_store = artifact_store
        self.allow_external_chroma = allow_external_chroma

    async def import_engagement(self, source: str | Path) -> ImportReport:
        source_path = Path(source).expanduser().resolve()
        shown_path = _text(str(source_path))
        report = ImportReport(source_path=shown_path)
        stored_blobs: list[StoredArtifact] = []
        try:
            self._validate_boundaries(source_path)
            before, symlinks = _source_manifest(source_path)
            report.source_file_checksums = before
            report.source_manifest_sha256 = _manifest_digest(before)
            report.skipped.extend(symlinks)
            if symlinks:
                report.warnings.append("symbolic links were recorded but not imported")

            details = _load_json(source_path / "engagement_details.json", required=True)
            config = _load_json(source_path / "config.json")
            engagement_id = str(uuid4())
            scope_id = str(uuid4())
            report.target_engagement_id = engagement_id
            cidrs, domains, urls, target_warnings = _targets(details)
            report.warnings.extend(target_warnings)
            selected_tools = config.get("SELECTED_TOOLS", [])
            if not isinstance(selected_tools, list):
                selected_tools = []

            scope = ScopePolicy(
                id=scope_id,
                engagement_id=engagement_id,
                allowed_cidrs=cidrs,
                allowed_domains=domains,
                allowed_urls=urls,
            )
            name = (
                str(details.get("engagement_name") or "").strip()
                or _text(source_path.name).strip()
                or "Imported"
            )
            if len(name) > MAX_PROJECT_NAME:
                report.warnings.append(
                    f"the project name was shortened to {MAX_PROJECT_NAME} "
                    f"characters: {name}"
                )
            engagement = Engagement(
                id=engagement_id,
                name=name[:MAX_PROJECT_NAME],
                description="Imported read-only from a Nebula 2.x engagement.",
                scope_policy_id=scope_id,
                metadata={
                    "legacy": {
                        "source_path": shown_path,
                        "source_manifest_sha256": report.source_manifest_sha256,
                        "model": details.get("model"),
                        "ollama_url": details.get("ollama_url"),
                        "lookout_items": details.get("lookout_items", []),
                        "selected_tools": [str(tool) for tool in selected_tools],
                    }
                },
            )
            from .setup import default_host_policy

            # The same execution policy a newly created Project gets. Without
            # it the project falls back to Docker mode, and a Core with no
            # prepared container runtime gives its chats no command tools.
            entities: list[Any] = [
                engagement,
                scope,
                default_host_policy(engagement_id),
            ]
            counts: Counter[str] = Counter({"engagements": 1, "scope_policies": 1})

            for cidr in cidrs:
                network = ipaddress.ip_network(cidr)
                entities.append(
                    Asset(
                        engagement_id=engagement_id,
                        asset_type="host"
                        if network.prefixlen == network.max_prefixlen
                        else "network",
                        name=cidr,
                        address=cidr,
                        metadata={"legacy_import": True},
                    )
                )
                counts["assets"] += 1
            for domain in domains:
                entities.append(
                    Asset(
                        engagement_id=engagement_id,
                        asset_type="domain",
                        name=domain,
                        hostname=domain,
                        metadata={"legacy_import": True},
                    )
                )
                counts["assets"] += 1

            captured_paths: set[Path] = set()
            for filename in ("engagement_details.json", "config.json"):
                path = source_path / filename
                if path.is_file():
                    self._capture(
                        path,
                        "settings",
                        source_path,
                        engagement_id,
                        entities,
                        stored_blobs,
                        counts,
                    )
                    captured_paths.add(path.resolve())

            history = source_path / "history.txt"
            if history.is_file():
                artifact = self._capture(
                    history,
                    "command_history",
                    source_path,
                    engagement_id,
                    entities,
                    stored_blobs,
                    counts,
                    evidence=True,
                )
                text, truncated = _safe_text(history)
                entities.append(
                    Observation(
                        engagement_id=engagement_id,
                        observation_type="legacy_command_history",
                        title="Nebula 2.x command history",
                        body=text,
                        evidence_ids=[],
                        source=artifact.id,
                        metadata={"truncated_preview": truncated},
                    )
                )
                counts["observations"] += 1
                captured_paths.add(history.resolve())

            categories = {
                "command_output": ("tool_output", True),
                "screenshots": ("screenshot", True),
                "suggestions_notes": ("note", True),
            }
            for directory, (category, make_evidence) in categories.items():
                for path in _iter_regular_files(source_path / directory):
                    artifact = self._capture(
                        path,
                        category,
                        source_path,
                        engagement_id,
                        entities,
                        stored_blobs,
                        counts,
                        evidence=make_evidence,
                    )
                    captured_paths.add(path.resolve())
                    if category == "note":
                        text, truncated = _safe_text(path)
                        entities.append(
                            Observation(
                                engagement_id=engagement_id,
                                observation_type="legacy_note",
                                title=_text(path.stem),
                                body=text,
                                source=artifact.id,
                                metadata={"truncated_preview": truncated},
                            )
                        )
                        counts["observations"] += 1

            chroma_value = details.get("chromadb_dir") or config.get("CHROMA_DB_PATH")
            if chroma_value:
                chroma_root = Path(str(chroma_value)).expanduser()
                if not chroma_root.is_absolute():
                    chroma_root = source_path / chroma_root
                chroma_root = chroma_root.resolve()
                inside_source = (
                    chroma_root == source_path or source_path in chroma_root.parents
                )
                if not inside_source and not self.allow_external_chroma:
                    report.warnings.append(
                        "external Chroma path was not imported without explicit approval"
                    )
                elif chroma_root.is_dir():
                    chroma_artifacts = []
                    for path in _chroma_files(chroma_root, source_path):
                        if path.resolve() in captured_paths:
                            continue
                        artifact = self._capture(
                            path,
                            "chroma_snapshot",
                            chroma_root,
                            engagement_id,
                            entities,
                            stored_blobs,
                            counts,
                        )
                        chroma_artifacts.append(artifact)
                        captured_paths.add(path.resolve())
                    sqlite_path = chroma_root / "chroma.sqlite3"
                    documents = _read_chroma_documents(sqlite_path)
                    for index, (document, metadata) in enumerate(documents, start=1):
                        entities.append(
                            Observation(
                                engagement_id=engagement_id,
                                observation_type=LEGACY_KNOWLEDGE_DOCUMENT,
                                title=f"Imported Chroma document {index}",
                                body=document,
                                source="chroma.sqlite3",
                                metadata={"chroma_metadata": metadata},
                            )
                        )
                    counts["chroma_documents"] += len(documents)
                    counts["observations"] += len(documents)
                    source_id = str(uuid4())
                    chunk_count, index = (
                        imported_knowledge(
                            [document for document, _ in documents],
                            source_id=source_id,
                            artifact=chroma_artifacts[0],
                        )
                        if chroma_artifacts
                        else (0, {})
                    )
                    entities.append(
                        KnowledgeSource(
                            id=source_id,
                            engagement_id=engagement_id,
                            name="Nebula 2.x Chroma snapshot",
                            source_type=LEGACY_CHROMA,
                            artifact_id=chroma_artifacts[0].id
                            if chroma_artifacts
                            else None,
                            document_count=chunk_count,
                            metadata={
                                "artifact_ids": [item.id for item in chroma_artifacts],
                                **index,
                            },
                        )
                    )
                    counts["knowledge"] += 1
                else:
                    report.warnings.append(
                        f"configured Chroma directory was not found: {chroma_root}"
                    )

            after, _ = _source_manifest(source_path)
            report.source_unchanged = before == after
            if not report.source_unchanged:
                raise LegacyImportError(
                    "source changed during import; no database records were committed"
                )

            async with self.store.transaction() as transaction:
                (await transaction.add_all(entities))
            report.imported_counts = dict(sorted(counts.items()))
            report.status = "completed"
        except Exception as exc:
            record_caught_exception(
                "storage",
                "storage.importer.caught_failure_004",
                "A handled storage operation raised an exception.",
                exc,
                stage="importer",
            )
            for stored in reversed(stored_blobs):
                try:
                    self.artifact_store.discard_new_blob(stored)
                except Exception as cleanup_error:
                    record_caught_exception(
                        "storage",
                        "storage.importer.caught_failure_005",
                        "A handled storage operation raised an exception.",
                        cleanup_error,
                        stage="importer",
                    )
                    report.warnings.append(f"artifact cleanup failed: {cleanup_error}")
            report.status = "failed"
            report.errors.append(str(exc))
            if source_path.is_dir():
                try:
                    current, _ = _source_manifest(source_path)
                    if report.source_file_checksums:
                        report.source_unchanged = (
                            current == report.source_file_checksums
                        )
                except Exception as verify_error:
                    record_caught_exception(
                        "storage",
                        "storage.importer.caught_failure_006",
                        "A handled storage operation raised an exception.",
                        verify_error,
                        stage="importer",
                    )
                    report.warnings.append(
                        f"could not verify source after failure: {verify_error}"
                    )
        report.completed_at = utc_now()
        return report

    def _validate_boundaries(self, source: Path) -> None:
        if not source.is_dir():
            raise LegacyImportError(
                f"source engagement directory does not exist: {source}"
            )
        if (
            self.artifact_store.root == source
            or source in self.artifact_store.root.parents
        ):
            raise LegacyImportError(
                "artifact destination must be outside the source engagement"
            )
        database_path = self.store.database.engine.url.database
        if database_path and database_path != ":memory:":
            destination = Path(database_path).expanduser().resolve()
            if destination == source or source in destination.parents:
                raise LegacyImportError(
                    "database destination must be outside the source engagement"
                )

    def _capture(
        self,
        path: Path,
        category: str,
        relative_root: Path,
        engagement_id: str,
        entities: list[Any],
        stored_blobs: list[StoredArtifact],
        counts: Counter[str],
        *,
        evidence: bool = False,
    ) -> Any:
        relative = _text(path.relative_to(relative_root).as_posix())
        stored = self.artifact_store.put_file_with_status(
            path,
            engagement_id=engagement_id,
            filename=_text(path.name),
            source=f"nebula-2x:{relative}",
            metadata={
                "legacy_category": category,
                "legacy_relative_path": relative,
            },
        )
        stored_blobs.append(stored)
        artifact = stored.artifact
        entities.append(artifact)
        counts["artifacts"] += 1
        counts[f"artifact_{category}"] += 1
        if evidence:
            entities.append(
                Evidence(
                    engagement_id=engagement_id,
                    evidence_type=category,
                    title=_text(path.name),
                    artifact_id=artifact.id,
                    sha256=artifact.sha256,
                    source_version="nebula-2.x",
                    metadata={"legacy_relative_path": relative},
                )
            )
            counts["evidence"] += 1
        return artifact


async def import_2x_engagement(
    source: str | Path,
    store: NebulaStore,
    artifact_store: ArtifactStore,
    *,
    allow_external_chroma: bool = False,
) -> ImportReport:
    """Functional entry point used by ``nebula import-2x``."""

    return await LegacyEngagementImporter(
        store,
        artifact_store,
        allow_external_chroma=allow_external_chroma,
    ).import_engagement(source)
