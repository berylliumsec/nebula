"""Symlink-safe engagement workspace browsing, promotion, and reset."""

from __future__ import annotations

from .async_utils import finish_cleanup

from .async_utils import MaybeAsync

from .async_utils import call_async

from .diagnostics import record_caught_exception

import asyncio
import codecs
import errno
import hashlib
import hmac
import json

# The locked parser does not publish a py.typed marker.
import json5  # type: ignore[import-untyped]
import mimetypes
import os
import re
import shlex
import shutil
import stat
import subprocess
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal
from uuid import uuid4

from pydantic import ConfigDict, Field, field_validator

from .artifacts import ArtifactStore, StoredArtifact
from .domain import (
    Engagement,
    Evidence,
    NebulaModel,
    OperatorExecution,
    OperatorExecutionStatus,
)
from .executions import ExecutionServiceError

from .storage import NebulaStore
from .runtime_platform import RuntimePlatform
from .tool_results import WORKSPACE_SEARCH_EXCLUDES

MAX_PREVIEW_BYTES = 256 * 1024
# How far into a file a preview looks for the line it was asked for: as far as
# a search reads.
MAX_PREVIEW_SEEK_BYTES = 64 * 1024 * 1024
PREVIEW_LEAD_LINES = 20
PREVIEW_LEAD_BYTES = 32 * 1024
MAX_SEARCH_FILE_BYTES = 1024 * 1024
MAX_SEARCH_SCANNED_FILES = 5_000
# Larger files (logs, captures, bundles) are read line by line after all others,
# the smallest first, up to this much in one search. The result names the rest.
MAX_SEARCH_LARGE_BYTES = 64 * 1024 * 1024
MAX_SEARCH_LINE_BYTES = 4 * 1024 * 1024
MAX_SEARCH_NAMED_FILES = 20
# The search list shows about 30 characters of a line; a match further along is
# shown with this much of the text before it.
SEARCH_PREVIEW_VISIBLE = 28
SEARCH_PREVIEW_LEAD = 12
RIPGREP_SEARCH_BATCH_FILES = 64
RIPGREP_SEARCH_MIN_FILE_BYTES = 16 * 1024
RIPGREP_SEARCH_TIMEOUT_SECONDS = 5.0
_RIPGREP_EXCEPTIONAL_BYTES = r"(?-u:[\x80-\xff\r\x0b\x0c\x1c-\x1e])"
MAX_SOURCE_CONTROL_FILES = 500
MAX_SOURCE_CONTROL_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_SOURCE_CONTROL_DIFF_BYTES = 512 * 1024
MAX_VSCODE_CONFIGURATION_BYTES = 128 * 1024
SOURCE_CONTROL_TIMEOUT_SECONDS = 8.0
_BUSY_STATUSES = {
    OperatorExecutionStatus.QUEUED,
    OperatorExecutionStatus.RUNNING,
    OperatorExecutionStatus.CANCELLING,
}


def _write_refusal(exc: OSError) -> ExecutionServiceError | None:
    """Explain a host filesystem refusal the operator can act on, if it is one."""

    if exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
        return ExecutionServiceError(
            "workspace_permission_denied",
            "The host does not allow this change. Check the permissions of the "
            "file and its folder, then try again.",
            status_code=403,
        )
    if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
        return ExecutionServiceError(
            "workspace_storage_full",
            "The host has no space left for this change. Free some space, then "
            "try again.",
            status_code=507,
        )
    if exc.errno == errno.ENAMETOOLONG:
        return ExecutionServiceError(
            "workspace_name_too_long",
            "That name is too long for the host. Use a shorter name.",
            status_code=422,
        )
    return None


@contextmanager
def _explain_write_refusals() -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        refusal = _write_refusal(exc)
        if refusal is None:
            raise
        record_caught_exception(
            "workspace",
            "workspace.workspace.write_refused",
            "The host refused a workspace change.",
            exc,
            stage="workspace",
        )
        raise refusal from exc


class WorkspaceEntry(NebulaModel):
    path: str
    name: str
    kind: Literal["file", "directory", "symlink", "other"]
    size: int = Field(ge=0)
    modified_at: datetime


class WorkspaceEntryState(NebulaModel):
    engagement_id: str
    path: str
    kind: Literal["file", "directory"]
    size: int = Field(ge=0)
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    entry_identity: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class WorkspaceListing(NebulaModel):
    engagement_id: str
    path: str
    entries: list[WorkspaceEntry]
    offset: int = Field(ge=0)
    next_offset: int | None = Field(default=None, ge=0)
    total: int = Field(ge=0)


class WorkspaceSearchMatch(NebulaModel):
    path: str
    kind: Literal["path", "directory", "content"]
    line: int | None = Field(default=None, ge=1)
    column: int | None = Field(default=None, ge=1)
    preview: str = Field(default="", max_length=500)


class WorkspaceSearchResult(NebulaModel):
    engagement_id: str
    query: str
    mode: Literal["files", "text"]
    matches: list[WorkspaceSearchMatch]
    scanned_files: int = Field(ge=0)
    skipped_directories: int = Field(default=0, ge=0)
    # Files too large to read, or to read to their end; the first few by name.
    unsearched_count: int = Field(default=0, ge=0)
    unsearched_files: list[str] = Field(default_factory=list)
    truncated: bool = False


WorkspaceTaskKind = Literal["test", "build", "run", "lint", "custom"]
WorkspaceTaskSource = Literal[
    "package.json",
    "Makefile",
    "pytest",
    "go.mod",
    "Cargo.toml",
    ".vscode/tasks.json",
]


class WorkspaceTask(NebulaModel):
    id: str = Field(pattern=r"^[0-9a-f]{64}$")
    label: str = Field(min_length=1, max_length=300)
    command: str = Field(min_length=1, max_length=20_000)
    kind: WorkspaceTaskKind
    source: WorkspaceTaskSource
    detail: str = Field(max_length=1_000)
    path: str | None = Field(default=None, max_length=4096)
    supported: bool = True
    unsupported_reason: str | None = Field(default=None, max_length=1_000)


class WorkspaceTaskList(NebulaModel):
    engagement_id: str
    tasks: list[WorkspaceTask] = Field(default_factory=list, max_length=300)
    scanned_entries: int = Field(ge=0)
    truncated: bool = False


class WorkspaceDebugConfiguration(NebulaModel):
    id: str = Field(pattern=r"^[0-9a-f]{64}$")
    name: str = Field(min_length=1, max_length=300)
    path: str | None = Field(default=None, max_length=4096)
    arguments: list[str] = Field(default_factory=list, max_length=50)
    source: Literal[".vscode/launch.json"] = ".vscode/launch.json"
    detail: str = Field(max_length=1_000)
    supported: bool = True
    unsupported_reason: str | None = Field(default=None, max_length=1_000)


class WorkspaceDebugConfigurationList(NebulaModel):
    engagement_id: str
    active_path: str
    configurations: list[WorkspaceDebugConfiguration] = Field(
        default_factory=list, max_length=100
    )
    truncated: bool = False


SourceControlFileStatus = Literal[
    "unmodified",
    "modified",
    "added",
    "deleted",
    "renamed",
    "copied",
    "unmerged",
    "untracked",
    "ignored",
    "unknown",
]


class SourceControlFile(NebulaModel):
    path: str = Field(min_length=1, max_length=4096)
    index_status: SourceControlFileStatus
    worktree_status: SourceControlFileStatus
    original_path: str | None = Field(default=None, max_length=4096)


class SourceControlStatus(NebulaModel):
    engagement_id: str
    state: Literal["ready", "not_repository", "unavailable"]
    branch: str | None = Field(default=None, max_length=500)
    head: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,64}$")
    files: list[SourceControlFile] = Field(default_factory=list)
    truncated: bool = False
    detail: str = Field(max_length=2_000)


class SourceControlDiff(NebulaModel):
    engagement_id: str
    path: str = Field(min_length=1, max_length=4096)
    staged: bool = False
    text: str
    truncated: bool = False
    head: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,64}$")


class WorkspacePreview(NebulaModel):
    model_config = ConfigDict(
        extra="forbid",
        validate_assignment=True,
        populate_by_name=True,
        protected_namespaces=(),
        str_strip_whitespace=False,
    )

    engagement_id: str
    path: str
    text: str
    bytes_returned: int = Field(ge=0)
    truncated: bool
    preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Where the text starts in the file, and whether that is inside a line.
    first_line: int = Field(default=1, ge=1)
    starts_inside_line: bool = False
    # Where the asked line and column are in ``text``, in UTF-16 units as
    # browsers count; absent when the file no longer has that line.
    match_offset: int | None = Field(default=None, ge=0)


class WorkspacePromotionRequest(NebulaModel):
    path: str = Field(min_length=1, max_length=4096)
    title: str | None = Field(default=None, max_length=500)
    description: str = Field(default="", max_length=20_000)


class WorkspaceResetRequest(NebulaModel):
    engagement_name: str = Field(min_length=1, max_length=300)


class WorkspaceResetStatus(NebulaModel):
    engagement_id: str
    can_reset: bool
    active_terminal_count: int = Field(ge=0)
    active_execution_count: int = Field(ge=0)
    reason_code: Literal["workspace_busy", "linked_workspace"] | None = None
    detail: str


class WorkspaceRenameRequest(NebulaModel):
    path: str = Field(min_length=1, max_length=4096)
    new_name: str = Field(min_length=1, max_length=255)
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_entry_identity: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("new_name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        if (
            not value.strip()
            or "/" in value
            or "\\" in value
            or "\0" in value
            or value in {".", ".."}
        ):
            raise ValueError("new name must be one non-empty workspace path segment")
        return value


class WorkspaceMutationResult(NebulaModel):
    engagement_id: str
    path: str
    previous_path: str | None = None


class WorkspaceCreateDirectoryRequest(NebulaModel):
    path: str = Field(min_length=1, max_length=4096)
    expected_parent_identity: str = Field(pattern=r"^[0-9a-f]{64}$")


class WorkspaceResetResult(NebulaModel):
    engagement_id: str
    removed_entries: int = Field(ge=0)


class WorkspaceUploadResult(NebulaModel):
    engagement_id: str
    path: str
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    overwritten: bool = False


class WorkspaceDownload:
    def __init__(
        self, stream: BinaryIO, *, filename: str, media_type: str, size: int
    ) -> None:
        self.stream = stream
        self.filename = filename
        self.media_type = media_type
        self.size = size

    def chunks(self, size: int = 64 * 1024) -> Iterator[bytes]:
        try:
            while True:
                chunk = self.stream.read(size)
                if not chunk:
                    break
                yield chunk
        finally:
            self.stream.close()


class WorkspaceService:
    def __init__(
        self,
        *,
        store: NebulaStore,
        artifact_store: ArtifactStore,
        tool_platform: RuntimePlatform,
        operator_id: (MaybeAsync[[], str] | None) = None,
    ) -> None:
        self.store = store
        self.artifact_store = artifact_store
        self.tool_platform = tool_platform
        self.operator_id = operator_id or (lambda: "system")
        self._upload_locks: dict[str, asyncio.Lock] = {}

    async def list(
        self,
        engagement_id: str,
        path: str = "",
        *,
        offset: int = 0,
        limit: int = 100,
    ) -> WorkspaceListing:
        (await self.store.get(Engagement, engagement_id))
        relative = _relative_parts(path)
        descriptor = await self._open_directory(engagement_id, relative)

        def read_entries() -> WorkspaceListing:
            try:
                rows: list[WorkspaceEntry] = []
                with os.scandir(descriptor) as entries:
                    for entry in entries:
                        try:
                            metadata = entry.stat(follow_symlinks=False)
                        except OSError:  # diagnostic-expected: a terminal or execution removed the entry while it was being listed
                            continue
                        mode = metadata.st_mode
                        kind: Literal["file", "directory", "symlink", "other"]
                        if stat.S_ISLNK(mode):
                            kind = "symlink"
                        elif stat.S_ISDIR(mode):
                            kind = "directory"
                        elif stat.S_ISREG(mode):
                            kind = "file"
                        else:
                            kind = "other"
                        name = _displayable(entry.name)
                        if name != entry.name:
                            # No request can carry the raw name, so nothing can
                            # open this entry: list it without offering to.
                            kind = "other"
                        entry_path = PurePosixPath(*relative, name).as_posix()
                        rows.append(
                            WorkspaceEntry(
                                path=entry_path,
                                name=name,
                                kind=kind,
                                size=metadata.st_size,
                                modified_at=datetime.fromtimestamp(
                                    metadata.st_mtime, tz=timezone.utc
                                ),
                            )
                        )
            finally:
                os.close(descriptor)
            rows.sort(
                key=lambda row: (row.kind != "directory", row.name.casefold(), row.name)
            )
            page = rows[offset : offset + limit]
            next_offset = offset + len(page) if offset + len(page) < len(rows) else None
            return WorkspaceListing(
                engagement_id=engagement_id,
                path=PurePosixPath(*relative).as_posix() if relative else "",
                entries=page,
                offset=offset,
                next_offset=next_offset,
                total=len(rows),
            )

        return await finish_cleanup(asyncio.to_thread(read_entries))

    @staticmethod
    def _directory_identity(metadata: os.stat_result, *, root: bool = False) -> str:
        if not stat.S_ISDIR(metadata.st_mode):
            raise ExecutionServiceError(
                "workspace_path_invalid",
                "workspace entry is not a directory",
                status_code=422,
            )
        # RuntimePlatform re-applies root permissions on every workspace access,
        # which changes root ctime without changing its entries. A child
        # directory still includes ctime so a rename invalidates its token.
        parts = [metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns]
        if not root:
            parts.append(metadata.st_ctime_ns)
        return hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()

    @classmethod
    def _require_directory_identity(cls, parent: int, name: str, expected: str) -> None:
        metadata = os.stat(name, dir_fd=parent, follow_symlinks=False)
        actual = cls._directory_identity(metadata)
        if not hmac.compare_digest(actual, expected):
            raise ExecutionServiceError(
                "workspace_directory_changed",
                "workspace directory changed after it was selected",
                status_code=412,
            )

    async def inspect_entry(self, engagement_id: str, path: str) -> WorkspaceEntryState:
        """Read an exact regular file digest or opaque directory revision."""

        (await self.store.get(Engagement, engagement_id))
        relative = _relative_parts(path)
        normalized = PurePosixPath(*relative).as_posix() if relative else ""
        if not relative:
            descriptor = await self._open_directory(engagement_id, ())
            try:
                metadata = os.fstat(descriptor)
            finally:
                os.close(descriptor)
            return WorkspaceEntryState(
                engagement_id=engagement_id,
                path="",
                kind="directory",
                size=metadata.st_size,
                entry_identity=self._directory_identity(metadata, root=True),
            )
        parent = await self._open_directory(engagement_id, relative[:-1])

        def inspect_file() -> WorkspaceEntryState:
            try:
                try:
                    metadata = os.stat(
                        relative[-1], dir_fd=parent, follow_symlinks=False
                    )
                except FileNotFoundError as exc:
                    raise ExecutionServiceError(
                        "workspace_path_missing",
                        "workspace entry does not exist",
                        status_code=404,
                    ) from exc
                if stat.S_ISDIR(metadata.st_mode):
                    return WorkspaceEntryState(
                        engagement_id=engagement_id,
                        path=normalized,
                        kind="directory",
                        size=metadata.st_size,
                        entry_identity=self._directory_identity(metadata),
                    )
                if not stat.S_ISREG(metadata.st_mode):
                    raise ExecutionServiceError(
                        "workspace_path_invalid",
                        "workspace entry is not a regular file or directory",
                        status_code=422,
                    )
                descriptor = os.open(
                    relative[-1],
                    os.O_RDONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_NONBLOCK", 0),
                    dir_fd=parent,
                )
                try:
                    before = os.fstat(descriptor)
                    if not stat.S_ISREG(before.st_mode) or (
                        before.st_dev,
                        before.st_ino,
                    ) != (metadata.st_dev, metadata.st_ino):
                        raise ExecutionServiceError(
                            "workspace_file_changed",
                            "workspace file changed while reading",
                            status_code=412,
                        )
                    digest = hashlib.sha256()
                    size = 0
                    while chunk := os.read(descriptor, 64 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                    after = os.fstat(descriptor)
                    selected = os.stat(
                        relative[-1], dir_fd=parent, follow_symlinks=False
                    )

                    def identity(row: os.stat_result) -> tuple[int, int, int, int, int]:
                        return (
                            row.st_dev,
                            row.st_ino,
                            row.st_size,
                            row.st_mtime_ns,
                            row.st_ctime_ns,
                        )

                    if (
                        identity(before) != identity(after)
                        or identity(after) != identity(selected)
                        or size != before.st_size
                    ):
                        raise ExecutionServiceError(
                            "workspace_file_changed",
                            "workspace file changed while reading",
                            status_code=412,
                        )
                    return WorkspaceEntryState(
                        engagement_id=engagement_id,
                        path=normalized,
                        kind="file",
                        size=size,
                        sha256=digest.hexdigest(),
                    )
                finally:
                    os.close(descriptor)
            finally:
                os.close(parent)

        return await finish_cleanup(asyncio.to_thread(inspect_file))

    async def tasks(self, engagement_id: str) -> WorkspaceTaskList:
        """Discover declarative project tasks without evaluating project code."""
        (await self.store.get(Engagement, engagement_id))
        tasks: list[WorkspaceTask] = []

        def add(
            label: str,
            command: str,
            kind: WorkspaceTaskKind,
            source: WorkspaceTaskSource,
            detail: str,
            path: str | None = None,
            supported: bool = True,
            unsupported_reason: str | None = None,
        ) -> None:
            identity = hashlib.sha256(
                f"{source}\0{path or ''}\0{label}\0{command}".encode()
            ).hexdigest()
            tasks.append(
                WorkspaceTask(
                    id=identity,
                    # The command and path stay whole; a long path keeps its end.
                    label=label if len(label) <= 300 else "…" + label[-299:],
                    command=command,
                    kind=kind,
                    source=source,
                    detail=detail,
                    path=path,
                    supported=supported,
                    unsupported_reason=unsupported_reason,
                )
            )

        vscode_tasks, vscode_tasks_error = await self._read_vscode_manifest(
            engagement_id, ".vscode/tasks.json"
        )
        if vscode_tasks_error:
            add(
                "VS Code tasks need attention",
                ":",
                "custom",
                ".vscode/tasks.json",
                "Nebula could not read .vscode/tasks.json.",
                supported=False,
                unsupported_reason=vscode_tasks_error,
            )
        elif vscode_tasks is not None:
            try:
                parsed_tasks = json5.loads(vscode_tasks, allow_duplicate_keys=False)
            except (RecursionError, ValueError):
                # diagnostic-expected: the invalid manifest is returned as a visible,
                # disabled task with an in-place recovery instruction.
                add(
                    "VS Code tasks need attention",
                    ":",
                    "custom",
                    ".vscode/tasks.json",
                    "Nebula could not parse .vscode/tasks.json.",
                    supported=False,
                    unsupported_reason=(
                        "Fix the JSON-with-comments syntax or duplicate keys, then refresh."
                    ),
                )
            else:
                declared = (
                    parsed_tasks.get("tasks")
                    if isinstance(parsed_tasks, dict)
                    else None
                )
                if isinstance(declared, list):
                    for index, task in enumerate(declared[:200]):
                        normalized = self._normalize_vscode_task(task, index)
                        if normalized is None:
                            continue
                        add(*normalized)

        package = await self._read_task_manifest(engagement_id, "package.json")
        if package is not None:
            try:
                parsed = json.loads(package)
            except json.JSONDecodeError:
                # diagnostic-expected: an invalid optional package manifest is
                # ignored while other bounded task sources remain available.
                parsed = None
            scripts = parsed.get("scripts") if isinstance(parsed, dict) else None
            if isinstance(scripts, dict):
                for name, value in list(scripts.items())[:200]:
                    if (
                        not isinstance(name, str)
                        or not isinstance(value, str)
                        or not name
                        or len(name) > 200
                    ):
                        continue
                    kind: WorkspaceTaskKind = (
                        "test"
                        if name == "test" or name.startswith("test:")
                        else "build"
                        if name == "build" or name.startswith("build:")
                        else "lint"
                        if name == "lint" or name.startswith("lint:")
                        else "run"
                        if name in {"start", "dev"}
                        else "custom"
                    )
                    add(
                        f"npm: {name}",
                        f"npm run {shlex.quote(name)}",
                        kind,
                        "package.json",
                        value[:1_000],
                    )

        makefile = await self._read_task_manifest(engagement_id, "Makefile")
        if makefile is not None:
            for target in re.findall(
                r"(?m)^([A-Za-z0-9][A-Za-z0-9_.-]*):(?:\s|$)", makefile
            ):
                if target.startswith(".") or any(
                    task.command == f"make {target}" for task in tasks
                ):
                    continue
                kind = (
                    "test"
                    if "test" in target
                    else "build"
                    if target in {"all", "build", "dist", "release"}
                    else "lint"
                    if target in {"lint", "check"}
                    else "custom"
                )
                add(
                    f"make: {target}",
                    f"make {target}",
                    kind,
                    "Makefile",
                    "Declared Make target",
                )

        root = await self._workspace_root(engagement_id)

        def discover_tests() -> tuple[int, bool]:
            scanned = 0
            truncated = False
            pytest_files: list[str] = []
            for directory, names, files in os.walk(root, followlinks=False):
                names[:] = [
                    name
                    for name in names
                    if name
                    not in {
                        ".git",
                        "node_modules",
                        ".venv",
                        "venv",
                        "dist",
                        "build",
                        "__pycache__",
                    }
                    and not (Path(directory) / name).is_symlink()
                ]
                for filename in files:
                    scanned += 1
                    if scanned > 5_000:
                        truncated = True
                        break
                    candidate = Path(directory) / filename
                    if candidate.is_symlink():
                        continue
                    relative = candidate.relative_to(root).as_posix()
                    if _displayable(relative) != relative:
                        # A command naming this file could not be sent or run.
                        continue
                    if (
                        filename.startswith("test_") or filename.endswith("_test.py")
                    ) and filename.endswith(".py"):
                        pytest_files.append(relative)
                if truncated:
                    break
            if pytest_files:
                add(
                    "pytest: all discovered tests",
                    "python -m pytest",
                    "test",
                    "pytest",
                    f"{len(pytest_files)} test files discovered",
                )
                for path in sorted(pytest_files)[:100]:
                    add(
                        f"pytest: {path}",
                        f"python -m pytest {shlex.quote(path)}",
                        "test",
                        "pytest",
                        "Run this discovered test file",
                        path,
                    )
            return scanned, truncated

        scanned, truncated = await asyncio.to_thread(discover_tests)
        if (await self._read_task_manifest(engagement_id, "go.mod")) is not None:
            add(
                "Go: test workspace",
                "go test ./...",
                "test",
                "go.mod",
                "Go module test suite",
            )
        if (await self._read_task_manifest(engagement_id, "Cargo.toml")) is not None:
            add(
                "Cargo: test workspace",
                "cargo test",
                "test",
                "Cargo.toml",
                "Cargo workspace test suite",
            )
        return WorkspaceTaskList(
            engagement_id=engagement_id,
            tasks=tasks[:300],
            scanned_entries=scanned,
            truncated=truncated or len(tasks) > 300,
        )

    @staticmethod
    def _normalize_vscode_task(
        task: object, index: int
    ) -> (
        tuple[
            str,
            str,
            WorkspaceTaskKind,
            WorkspaceTaskSource,
            str,
            str | None,
            bool,
            str | None,
        ]
        | None
    ):
        if not isinstance(task, dict):
            return None
        label = task.get("label")
        command = task.get("command")
        if not isinstance(label, str) or not label.strip() or len(label) > 300:
            return None
        label = label.strip()
        source: WorkspaceTaskSource = ".vscode/tasks.json"
        detail = f"VS Code task #{index + 1}"

        def unsupported(
            reason: str,
        ) -> tuple[
            str,
            str,
            WorkspaceTaskKind,
            WorkspaceTaskSource,
            str,
            str | None,
            bool,
            str | None,
        ]:
            return (label, ":", "custom", source, detail, None, False, reason)

        task_type = task.get("type", "shell")
        if task_type not in {"shell", "process"}:
            return unsupported(
                f"Task type {str(task_type)[:200]!r} requires a VS Code extension and is not executed by Nebula."
            )
        if not isinstance(command, str) or not command or len(command) > 10_000:
            return unsupported("The task command must be a non-empty bounded string.")
        args = task.get("args", [])
        if (
            not isinstance(args, list)
            or len(args) > 50
            or any(
                not isinstance(value, str) or "\x00" in value or len(value) > 4096
                for value in args
            )
        ):
            return unsupported("Task arguments must be at most 50 bounded strings.")
        if task.get("dependsOn") is not None:
            return unsupported(
                "Compound dependsOn tasks require orchestration; run their reviewed tasks individually."
            )
        if task.get("isBackground") is True:
            return unsupported(
                "Background tasks are disabled because reviewed executions must reach a terminal result."
            )
        options = task.get("options", {})
        if not isinstance(options, dict):
            return unsupported("Task options must be an object.")
        if options.get("shell") is not None:
            return unsupported(
                "Custom task shells cannot replace Nebula's isolated reviewed runtime."
            )

        def substitute(value: str) -> str | None:
            resolved = value.replace("${workspaceFolder}", "/workspace")
            return None if re.search(r"\$\{[^}]+\}", resolved) else resolved

        resolved_command = substitute(command)
        resolved_args = [substitute(value) for value in args]
        if resolved_command is None or any(value is None for value in resolved_args):
            return unsupported(
                "Only the ${workspaceFolder} VS Code variable is supported in reviewed tasks."
            )
        command_line = (
            shlex.quote(resolved_command)
            if task_type == "process"
            else resolved_command
        )
        command_line += "".join(
            f" {shlex.quote(value)}" for value in resolved_args if value is not None
        )
        env = options.get("env", {})
        if not isinstance(env, dict) or len(env) > 100:
            return unsupported("Task environment must be a bounded object.")
        environment: list[str] = []
        for key, value in env.items():
            if (
                not isinstance(key, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                or not isinstance(value, str)
                or "\x00" in value
                or len(value) > 4096
            ):
                return unsupported(
                    "Task environment keys and values must be bounded shell-safe strings."
                )
            resolved = substitute(value)
            if resolved is None:
                return unsupported(
                    "Only the ${workspaceFolder} VS Code variable is supported in task environment values."
                )
            environment.append(f"{key}={shlex.quote(resolved)}")
        if environment:
            command_line = f"env {' '.join(environment)} {command_line}"
        cwd = options.get("cwd")
        if cwd is not None:
            if not isinstance(cwd, str):
                return unsupported("Task working directory must be a string.")
            resolved_cwd = substitute(cwd)
            if resolved_cwd is None or not (
                resolved_cwd == "/workspace" or resolved_cwd.startswith("/workspace/")
            ):
                return unsupported(
                    "Task working directory must remain inside ${workspaceFolder}."
                )
            relative = PurePosixPath(resolved_cwd).relative_to("/workspace")
            if any(part in {"", ".", ".."} for part in relative.parts):
                return unsupported(
                    "Task working directory must remain inside ${workspaceFolder}."
                )
            # ``&&`` would guard only the first part of ``a; b`` or ``a || b``.
            command_line = (
                f"cd -- {shlex.quote(resolved_cwd)} || exit 1\n{command_line}"
            )
        if len(command_line) > 20_000 or "\x00" in command_line:
            return unsupported("The normalized task command exceeds Nebula's limit.")
        group = task.get("group")
        group_kind = group.get("kind") if isinstance(group, dict) else group
        kind: WorkspaceTaskKind = (
            "test"
            if group_kind == "test"
            else "build"
            if group_kind == "build"
            else "lint"
            if "lint" in label.casefold()
            else "run"
        )
        detail = f"VS Code {task_type} task"
        return (label, command_line, kind, source, detail, None, True, None)

    async def _read_task_manifest(
        self, engagement_id: str, path: str, *, max_bytes: int = 512 * 1024
    ) -> str | None:
        try:
            stream, metadata = await self._open_regular(engagement_id, (path,))
        except ExecutionServiceError as exc:
            if exc.status_code == 404:
                return None
            raise

        def read_manifest() -> str | None:
            with stream:
                if metadata.st_size > max_bytes:
                    return None
                payload = stream.read(max_bytes + 1)
            if len(payload) > max_bytes or b"\0" in payload:
                return None
            try:
                return payload.decode("utf-8")
            except UnicodeDecodeError:
                # diagnostic-expected: non-UTF-8 optional task manifests are unsupported.
                return None

        return await finish_cleanup(asyncio.to_thread(read_manifest))

    async def _read_vscode_manifest(
        self, engagement_id: str, path: str
    ) -> tuple[str | None, str | None]:
        try:
            stream, metadata = await self._open_regular(engagement_id, (path,))
        except ExecutionServiceError as exc:
            if exc.status_code == 404:
                return None, None
            raise

        def read_manifest() -> tuple[str | None, str | None]:
            with stream:
                if metadata.st_size > MAX_VSCODE_CONFIGURATION_BYTES:
                    return None, (
                        f"{path} exceeds Nebula's {MAX_VSCODE_CONFIGURATION_BYTES // 1024} KiB configuration limit."
                    )
                payload = stream.read(MAX_VSCODE_CONFIGURATION_BYTES + 1)
            if len(payload) > MAX_VSCODE_CONFIGURATION_BYTES:
                return None, (
                    f"{path} exceeds Nebula's {MAX_VSCODE_CONFIGURATION_BYTES // 1024} KiB configuration limit."
                )
            if b"\0" in payload:
                return None, f"{path} must be a plain-text configuration file."
            try:
                return payload.decode("utf-8"), None
            except UnicodeDecodeError:
                # diagnostic-expected: the caller renders this exact configuration error.
                return None, f"{path} must use UTF-8 text."

        return await finish_cleanup(asyncio.to_thread(read_manifest))

    async def debug_configurations(
        self, engagement_id: str, active_path: str
    ) -> WorkspaceDebugConfigurationList:
        """Read bounded Python launch profiles without allowing runtime overrides."""
        (await self.store.get(Engagement, engagement_id))
        active = PurePosixPath(
            *_relative_parts(active_path, require_value=True)
        ).as_posix()
        configurations: list[WorkspaceDebugConfiguration] = []

        def add(
            name: str,
            path: str | None,
            arguments: list[str],
            detail: str,
            *,
            supported: bool = True,
            unsupported_reason: str | None = None,
        ) -> None:
            identity = hashlib.sha256(
                json.dumps(
                    [len(configurations), name, path, arguments],
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            configurations.append(
                WorkspaceDebugConfiguration(
                    id=identity,
                    name=name,
                    path=path,
                    arguments=arguments,
                    detail=detail,
                    supported=supported,
                    unsupported_reason=unsupported_reason,
                )
            )

        manifest, manifest_error = await self._read_vscode_manifest(
            engagement_id, ".vscode/launch.json"
        )
        if manifest_error:
            add(
                "VS Code launch profiles need attention",
                None,
                [],
                "Nebula could not read .vscode/launch.json.",
                supported=False,
                unsupported_reason=manifest_error,
            )
            return WorkspaceDebugConfigurationList(
                engagement_id=engagement_id,
                active_path=active,
                configurations=configurations,
            )
        if manifest is None:
            return WorkspaceDebugConfigurationList(
                engagement_id=engagement_id,
                active_path=active,
            )
        try:
            parsed = json5.loads(manifest, allow_duplicate_keys=False)
        except (RecursionError, ValueError):
            # diagnostic-expected: the invalid manifest becomes a visible disabled
            # launch profile with an in-place recovery instruction.
            add(
                "VS Code launch profiles need attention",
                None,
                [],
                "Nebula could not parse .vscode/launch.json.",
                supported=False,
                unsupported_reason=(
                    "Fix the JSON-with-comments syntax or duplicate keys, then retry."
                ),
            )
            return WorkspaceDebugConfigurationList(
                engagement_id=engagement_id,
                active_path=active,
                configurations=configurations,
            )
        declared = parsed.get("configurations") if isinstance(parsed, dict) else None
        if not isinstance(declared, list):
            return WorkspaceDebugConfigurationList(
                engagement_id=engagement_id,
                active_path=active,
            )
        for index, configuration in enumerate(declared[:100]):
            if not isinstance(configuration, dict):
                continue
            name = configuration.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 300:
                continue
            name = name.strip()

            def reject(reason: str) -> None:
                add(
                    name,
                    None,
                    [],
                    f"VS Code launch profile #{index + 1}",
                    supported=False,
                    unsupported_reason=reason,
                )

            if configuration.get("type") not in {"debugpy", "python"}:
                reject("Only Python debugpy launch profiles are supported.")
                continue
            if configuration.get("request") != "launch":
                reject("Attach profiles cannot cross Nebula's isolated debug boundary.")
                continue
            restricted = next(
                (
                    key
                    for key in (
                        "code",
                        "module",
                        "python",
                        "pythonArgs",
                        "env",
                        "envFile",
                        "preLaunchTask",
                        "postDebugTask",
                    )
                    if configuration.get(key) is not None
                ),
                None,
            )
            if restricted:
                reject(
                    f"{restricted} would change the reviewed launch boundary and is not imported."
                )
                continue
            cwd = configuration.get("cwd", "${workspaceFolder}")
            if cwd not in {"${workspaceFolder}", "/workspace"}:
                reject("Debug working directory must be ${workspaceFolder}.")
                continue
            program = configuration.get("program", "${file}")
            if not isinstance(program, str):
                reject("Debug program must be a workspace Python path.")
                continue
            if program == "${file}":
                resolved_path = active
            elif program.startswith("${workspaceFolder}/"):
                resolved_path = program.removeprefix("${workspaceFolder}/")
            elif not program.startswith("${"):
                resolved_path = program
            else:
                reject(
                    "Only ${file} and ${workspaceFolder} program variables are supported."
                )
                continue
            try:
                resolved_path = PurePosixPath(
                    *_relative_parts(resolved_path, require_value=True)
                ).as_posix()
            except ExecutionServiceError:
                # diagnostic-expected: the profile is retained as an explicit,
                # disabled out-of-workspace configuration.
                reject("Debug program must remain inside the project workspace.")
                continue
            if not resolved_path.endswith(".py"):
                reject("Debug program must be a Python file.")
                continue
            args = configuration.get("args", [])
            if (
                not isinstance(args, list)
                or len(args) > 50
                or any(
                    not isinstance(value, str) or "\x00" in value or len(value) > 4096
                    for value in args
                )
            ):
                reject("Debug arguments must be at most 50 bounded strings.")
                continue
            resolved_args = [
                value.replace("${workspaceFolder}", "/workspace") for value in args
            ]
            if any(re.search(r"\$\{[^}]+\}", value) for value in resolved_args):
                reject("Debug arguments contain an unsupported VS Code variable.")
                continue
            if resolved_path != active:
                add(
                    name,
                    resolved_path,
                    resolved_args,
                    "VS Code Python launch profile",
                    supported=False,
                    unsupported_reason=f"Open {resolved_path} to use this profile.",
                )
                continue
            add(
                name,
                resolved_path,
                resolved_args,
                "VS Code Python launch profile; Nebula enforces its prepared runtime, read-only workspace, and disabled network.",
            )
        return WorkspaceDebugConfigurationList(
            engagement_id=engagement_id,
            active_path=active,
            configurations=configurations,
            truncated=len(declared) > 100,
        )

    async def preview(
        self,
        engagement_id: str,
        path: str,
        *,
        line: int | None = None,
        column: int = 1,
    ) -> WorkspacePreview:
        """The start of a file, or the part around ``line`` when one is named."""

        relative = _relative_parts(path, require_value=True)
        stream, metadata = await self._open_regular(engagement_id, relative)

        def read_preview() -> WorkspacePreview:
            part = _PreviewPart()
            try:
                if line is not None:
                    part = _preview_part(stream, line, column)
                    stream.seek(part.start)
                payload = stream.read(MAX_PREVIEW_BYTES + 1)
            finally:
                stream.close()
            visible = payload[:MAX_PREVIEW_BYTES]
            if b"\x00" in visible:
                raise ExecutionServiceError(
                    "unsupported_preview",
                    "binary files cannot be previewed",
                    status_code=415,
                )
            # A bounded preview may end inside a multi-byte character. Decode only
            # complete sequences and report the bytes actually decoded; a partial
            # trailing sequence is invalid only when the file really ends there.
            # Search finds lines in a log with a stray byte, so such a line opens.
            decoder = codecs.getincrementaldecoder("utf-8")(
                errors="strict" if line is None else "replace"
            )
            try:
                text = decoder.decode(visible, final=len(payload) <= MAX_PREVIEW_BYTES)
            except UnicodeDecodeError as exc:
                record_caught_exception(
                    "workspace",
                    "workspace.workspace.caught_failure_001",
                    "A handled workspace operation raised an exception.",
                    exc,
                    stage="workspace",
                )
                raise ExecutionServiceError(
                    "unsupported_preview",
                    "file is not valid UTF-8 plain text",
                    status_code=415,
                ) from exc
            visible = visible[: len(visible) - len(decoder.getstate()[0])]
            return WorkspacePreview(
                engagement_id=engagement_id,
                path=PurePosixPath(*relative).as_posix(),
                text=text,
                bytes_returned=len(visible),
                truncated=metadata.st_size > len(visible),
                preview_sha256=hashlib.sha256(visible).hexdigest(),
                first_line=part.first_line,
                starts_inside_line=part.inside_line,
                match_offset=(
                    None
                    if part.match is None
                    else len(
                        visible[: part.match - part.start]
                        .decode("utf-8", errors="replace")
                        .encode("utf-16-le")
                    )
                    // 2
                ),
            )

        return await finish_cleanup(asyncio.to_thread(read_preview))

    async def search(
        self,
        engagement_id: str,
        query: str,
        *,
        mode: Literal["files", "text"] = "files",
        path: str = "",
        limit: int = 100,
    ) -> WorkspaceSearchResult:
        """Search one workspace without following links or escaping its root."""

        (await self.store.get(Engagement, engagement_id))
        normalized_query = query.strip()
        if not normalized_query:
            raise ExecutionServiceError(
                "workspace_search_invalid",
                "workspace search requires a non-empty query",
                status_code=422,
            )
        relative = _relative_parts(path)
        root = await self._workspace_root(engagement_id)
        descriptor: int | None = await self._open_directory(engagement_id, relative)

        def search_directory() -> WorkspaceSearchResult:
            nonlocal descriptor
            needle = normalized_query.casefold()
            matches: list[WorkspaceSearchMatch] = []
            scanned_files = 0
            skipped_directories = 0
            truncated = False
            ripgrep = (
                shutil.which("rg")
                if mode == "text" and os.path.isdir("/proc/self/fd")
                else None
            )
            text_batch: list[tuple[str, int, int, int, int]] = []
            large_files: list[tuple[int, str, tuple[str, ...]]] = []
            unsearched: list[str] = []

            def search_large_files() -> None:
                nonlocal scanned_files, truncated
                remaining = MAX_SEARCH_LARGE_BYTES
                for size, entry_path, parts in sorted(large_files):
                    if truncated:
                        return
                    if size > remaining:
                        scanned_files -= 1
                        unsearched.append(entry_path)
                        continue
                    remaining -= size
                    try:
                        found, complete = _large_file_matches(
                            root, parts, entry_path, needle, size, limit - len(matches)
                        )
                    except OSError:
                        # diagnostic-expected: raced or unreadable files are omitted.
                        continue
                    matches.extend(found)
                    truncated = len(matches) >= limit
                    if not complete:
                        unsearched.append(entry_path)

            def flush_text_batch() -> None:
                nonlocal ripgrep, scanned_files, skipped_directories, truncated
                if not text_batch:
                    return
                large_descriptors = tuple(
                    item[1]
                    for item in text_batch
                    if item[4] >= RIPGREP_SEARCH_MIN_FILE_BYTES
                )
                candidates = (
                    _ripgrep_candidates(ripgrep, large_descriptors, normalized_query)
                    if ripgrep is not None and large_descriptors
                    else None
                )
                if large_descriptors and candidates is None:
                    # Keep the original search semantics when rg is absent, times out,
                    # or cannot safely prefilter this query.
                    ripgrep = None
                try:
                    for (
                        entry_path,
                        file_descriptor,
                        file_count,
                        skipped_count,
                        size,
                    ) in text_batch:
                        if (
                            size >= RIPGREP_SEARCH_MIN_FILE_BYTES
                            and candidates is not None
                            and file_descriptor not in candidates
                        ):
                            continue
                        for match in _matching_text_lines(
                            file_descriptor, entry_path, needle
                        ):
                            matches.append(match)
                            if len(matches) >= limit:
                                truncated = True
                                scanned_files = file_count
                                skipped_directories = skipped_count
                                return
                finally:
                    for _, file_descriptor, _, _, _ in text_batch:
                        os.close(file_descriptor)
                    text_batch.clear()

            # Directories wait as relative paths and are opened one at a time when
            # popped, so the walk never holds one descriptor per pending folder.
            directory_parts = relative
            pending: list[tuple[str, ...]] = []

            try:
                while not truncated:
                    if descriptor is None:
                        if not pending:
                            break
                        directory_parts = pending.pop()
                        try:
                            descriptor = _open_directory_chain(root, directory_parts)
                        except OSError as exc:
                            if exc.errno in {errno.EMFILE, errno.ENFILE}:
                                truncated = True
                                break
                            # diagnostic-expected: skip raced or unreadable folders.
                            continue
                    try:
                        with os.scandir(descriptor) as entries:
                            rows = sorted(
                                entries, key=lambda entry: entry.name.casefold()
                            )
                        for entry in rows:
                            try:
                                metadata = os.stat(
                                    entry.name, dir_fd=descriptor, follow_symlinks=False
                                )
                            except OSError:
                                # diagnostic-expected: an entry can disappear while a live
                                # Terminal is mutating the same workspace.
                                continue
                            entry_parts = (*directory_parts, entry.name)
                            entry_path = _displayable(
                                PurePosixPath(*entry_parts).as_posix()
                            )
                            if stat.S_ISDIR(metadata.st_mode) and not stat.S_ISLNK(
                                metadata.st_mode
                            ):
                                if entry.name in WORKSPACE_SEARCH_EXCLUDES:
                                    skipped_directories += 1
                                    continue
                                if mode == "files" and needle in entry_path.casefold():
                                    matches.append(
                                        WorkspaceSearchMatch(
                                            path=entry_path,
                                            kind="directory",
                                            preview=entry_path,
                                        )
                                    )
                                    if len(matches) >= limit:
                                        truncated = True
                                        break
                                pending.append(entry_parts)
                                continue
                            if not stat.S_ISREG(metadata.st_mode):
                                continue
                            scanned_files += 1
                            if scanned_files > MAX_SEARCH_SCANNED_FILES:
                                truncated = True
                                break
                            if mode == "files":
                                if needle in entry_path.casefold():
                                    matches.append(
                                        WorkspaceSearchMatch(
                                            path=entry_path,
                                            kind="path",
                                            preview=entry_path,
                                        )
                                    )
                            elif metadata.st_size > MAX_SEARCH_FILE_BYTES:
                                large_files.append(
                                    (metadata.st_size, entry_path, entry_parts)
                                )
                            else:
                                file_descriptor: int | None = None
                                try:
                                    file_descriptor = os.open(
                                        entry.name,
                                        os.O_RDONLY
                                        | getattr(os, "O_NOFOLLOW", 0)
                                        | getattr(os, "O_NONBLOCK", 0),
                                        dir_fd=descriptor,
                                    )
                                    opened = os.fstat(file_descriptor)
                                    if not stat.S_ISREG(opened.st_mode):
                                        continue
                                    if opened.st_size > MAX_SEARCH_FILE_BYTES:
                                        large_files.append(
                                            (opened.st_size, entry_path, entry_parts)
                                        )
                                        continue
                                    text_batch.append(
                                        (
                                            entry_path,
                                            file_descriptor,
                                            scanned_files,
                                            skipped_directories,
                                            opened.st_size,
                                        )
                                    )
                                    file_descriptor = None
                                except OSError:
                                    # diagnostic-expected: raced or unreadable files are
                                    # omitted from bounded text search.
                                    continue
                                finally:
                                    if file_descriptor is not None:
                                        os.close(file_descriptor)
                                if len(text_batch) >= RIPGREP_SEARCH_BATCH_FILES:
                                    flush_text_batch()
                            if truncated:
                                break
                            if len(matches) >= limit:
                                truncated = True
                                break
                    except OSError as exc:
                        # diagnostic-expected: a folder that vanished mid-walk is skipped;
                        # an exhausted descriptor table ends the search as truncated.
                        if exc.errno in {errno.EMFILE, errno.ENFILE}:
                            truncated = True
                    finally:
                        os.close(descriptor)
                        descriptor = None
                flush_text_batch()
                search_large_files()
            finally:
                if descriptor is not None:
                    os.close(descriptor)
                for _, file_descriptor, _, _, _ in text_batch:
                    os.close(file_descriptor)

            return WorkspaceSearchResult(
                engagement_id=engagement_id,
                query=normalized_query,
                mode=mode,
                matches=matches[:limit],
                scanned_files=min(scanned_files, MAX_SEARCH_SCANNED_FILES),
                skipped_directories=skipped_directories,
                unsearched_count=len(unsearched),
                unsearched_files=unsearched[:MAX_SEARCH_NAMED_FILES],
                truncated=truncated,
            )

        return await finish_cleanup(asyncio.to_thread(search_directory))

    async def source_control_status(self, engagement_id: str) -> SourceControlStatus:
        """Return bounded Git status without executing repository-configured helpers."""

        (await self.store.get(Engagement, engagement_id))
        root = (await self._workspace_root(engagement_id)).resolve(strict=True)
        executable = shutil.which("git")
        if executable is None:
            return SourceControlStatus(
                engagement_id=engagement_id,
                state="unavailable",
                detail="Git is not installed on the Nebula Core host. The workspace remains editable.",
            )

        repository = await _run_git(
            executable,
            root,
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
        )
        if repository.returncode != 0:
            return SourceControlStatus(
                engagement_id=engagement_id,
                state="not_repository",
                detail="This project folder is not a Git repository. Initialize it from Nebula Terminal if source control is needed.",
            )
        try:
            repository_root = Path(
                repository.output.decode("utf-8", errors="strict").strip()
            ).resolve()
        except (OSError, UnicodeDecodeError):
            # diagnostic-expected: invalid Git output fails closed to not_repository.
            repository_root = Path("/")
        if repository_root != root:
            return SourceControlStatus(
                engagement_id=engagement_id,
                state="not_repository",
                detail="This project folder is nested inside a parent Git repository. Nebula will not expose source-control paths outside the selected project boundary.",
            )

        status_result = await _run_git(
            executable,
            root,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--",
            ".",
        )
        if status_result.returncode != 0:
            return SourceControlStatus(
                engagement_id=engagement_id,
                state="unavailable",
                detail=_safe_git_detail(
                    status_result.output, "Git status is unavailable for this project."
                ),
            )

        branch_result, head_result = await asyncio.gather(
            _run_git(executable, root, "symbolic-ref", "--quiet", "--short", "HEAD"),
            _run_git(executable, root, "rev-parse", "--verify", "--short=12", "HEAD"),
        )
        branch = (
            _decode_git_scalar(branch_result.output)
            if branch_result.returncode == 0
            else None
        )
        head = (
            _decode_git_scalar(head_result.output)
            if head_result.returncode == 0
            else None
        )
        files, truncated = _parse_porcelain_status(status_result.output)
        return SourceControlStatus(
            engagement_id=engagement_id,
            state="ready",
            branch=branch,
            head=head,
            files=files,
            truncated=truncated,
            detail=(
                "Working tree clean."
                if not files
                else f"{len(files)} changed path{'s' if len(files) != 1 else ''}."
            ),
        )

    async def source_control_diff(
        self, engagement_id: str, path: str, *, staged: bool = False
    ) -> SourceControlDiff:
        """Render a bounded patch while disabling external diff and textconv drivers."""

        relative = _relative_parts(path, require_value=True)
        normalized = PurePosixPath(*relative).as_posix()
        status = await self.source_control_status(engagement_id)
        if status.state != "ready":
            raise ExecutionServiceError(
                "source_control_unavailable", status.detail, status_code=409
            )
        root = (await self._workspace_root(engagement_id)).resolve(strict=True)
        executable = shutil.which("git")
        if (
            executable is None
        ):  # guarded by source_control_status; retain fail-closed behavior
            raise ExecutionServiceError(
                "source_control_unavailable",
                "Git is not installed on the Nebula Core host.",
                status_code=409,
            )
        arguments = [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--unified=3",
            "--src-prefix=a/",
            "--dst-prefix=b/",
        ]
        if staged:
            arguments.append("--cached")
        arguments.extend(("--", normalized))
        result = await _run_git(
            executable,
            root,
            *arguments,
            output_limit=MAX_SOURCE_CONTROL_DIFF_BYTES,
        )
        if result.returncode != 0:
            raise ExecutionServiceError(
                "source_control_diff_failed",
                _safe_git_detail(result.output, "Git could not render this diff."),
                status_code=409,
            )
        return SourceControlDiff(
            engagement_id=engagement_id,
            path=normalized,
            staged=staged,
            text=result.output.decode("utf-8", errors="replace"),
            truncated=result.truncated,
            head=status.head,
        )

    async def download(self, engagement_id: str, path: str) -> WorkspaceDownload:
        relative = _relative_parts(path, require_value=True)
        stream, metadata = await self._open_regular(engagement_id, relative)
        filename = relative[-1]
        return WorkspaceDownload(
            stream,
            filename=filename,
            media_type=mimetypes.guess_type(filename)[0] or "application/octet-stream",
            size=metadata.st_size,
        )

    async def promote(
        self, engagement_id: str, request: WorkspacePromotionRequest
    ) -> Evidence:
        engagement = await self.store.get(Engagement, engagement_id)
        relative = _relative_parts(request.path, require_value=True)
        stream, _metadata = await self._open_regular(engagement_id, relative)
        path = PurePosixPath(*relative).as_posix()

        def promote_file() -> StoredArtifact:
            try:
                stored = self.artifact_store.put_stream_with_status(
                    stream,
                    engagement_id=engagement.id,
                    filename=relative[-1],
                    media_type=mimetypes.guess_type(relative[-1])[0],
                    source="engagement-workspace-promotion",
                    metadata={"workspace_path": path},
                )
            finally:
                stream.close()
            if not self.artifact_store.verify(stored.artifact):
                self.artifact_store.discard_new_blob(stored)
                raise ExecutionServiceError(
                    "artifact_integrity", "promoted file failed hash verification"
                )
            return stored

        stored = await finish_cleanup(asyncio.to_thread(promote_file))
        evidence = Evidence(
            engagement_id=engagement.id,
            evidence_type="workspace-file",
            title=request.title or relative[-1],
            description=request.description,
            artifact_id=stored.artifact.id,
            sha256=stored.artifact.sha256,
            captured_by=(await call_async(self.operator_id)),
            source_version="nebula.workspace-promotion/v1",
            metadata={"workspace_path": path},
        )
        try:
            (await self.store.create_many([stored.artifact, evidence]))
        except Exception as caught_error:
            record_caught_exception(
                "workspace",
                "workspace.workspace.caught_failure_002",
                "A handled workspace operation raised an exception.",
                caught_error,
                stage="workspace",
            )
            await asyncio.to_thread(self.artifact_store.discard_new_blob, stored)
            raise
        (
            await self.store.append_operation_event(
                evidence.id,
                "workspace_promotion",
                engagement.id,
                "workspace.promoted",
                {
                    "path": path,
                    "artifact_id": stored.artifact.id,
                    "evidence_id": evidence.id,
                    "sha256": stored.artifact.sha256,
                },
                actor_id=(await call_async(self.operator_id)),
                idempotency_key=f"workspace-promotion:{evidence.id}",
            )
        )
        return evidence

    async def upload(
        self,
        engagement_id: str,
        path: str,
        chunks: AsyncIterator[bytes],
        *,
        overwrite: bool = False,
        expected_sha256: str | None = None,
        expected_content_sha256: str | None = None,
        expected_parent_identity: str | None = None,
    ) -> WorkspaceUploadResult:
        """Atomically stream one regular file into an engagement workspace."""

        lock = self._upload_locks.setdefault(engagement_id, asyncio.Lock())
        async with lock:
            with _explain_write_refusals():
                return await self._upload_locked(
                    engagement_id,
                    path,
                    chunks,
                    overwrite=overwrite,
                    expected_sha256=expected_sha256,
                    expected_content_sha256=expected_content_sha256,
                    expected_parent_identity=expected_parent_identity,
                )

    async def _upload_locked(
        self,
        engagement_id: str,
        path: str,
        chunks: AsyncIterator[bytes],
        *,
        overwrite: bool,
        expected_sha256: str | None,
        expected_content_sha256: str | None,
        expected_parent_identity: str | None,
    ) -> WorkspaceUploadResult:
        """Write an upload while serializing only other API uploads."""

        (await self.store.get(Engagement, engagement_id))
        relative = _relative_parts(path, require_value=True)
        parent = await self._open_directory(engagement_id, relative[:-1])
        temporary_name = f".nebula-upload-{uuid4().hex}.tmp"
        descriptor: int | None = None
        size = 0
        digest = hashlib.sha256()
        replaced = False
        created = False
        consumed = False
        try:
            if expected_parent_identity is not None:
                actual_parent = self._directory_identity(
                    os.fstat(parent), root=len(relative) == 1
                )
                if not hmac.compare_digest(actual_parent, expected_parent_identity):
                    raise ExecutionServiceError(
                        "workspace_directory_changed",
                        "workspace directory changed before upload",
                        status_code=412,
                    )
            descriptor = os.open(
                temporary_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=parent,
            )
            created = True
            async for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(descriptor, view)
                    view = view[written:]
            os.fsync(descriptor)

            actual_sha256 = digest.hexdigest()
            if expected_content_sha256 is not None and not hmac.compare_digest(
                actual_sha256, expected_content_sha256
            ):
                raise ExecutionServiceError(
                    "workspace_upload_hash_mismatch",
                    "uploaded content did not match the expected SHA-256",
                    status_code=422,
                )

            try:
                destination = os.stat(
                    relative[-1], dir_fd=parent, follow_symlinks=False
                )
            except FileNotFoundError:
                # diagnostic-expected: an absent destination is the normal create path.
                destination = None
            if destination is not None:
                if not stat.S_ISREG(destination.st_mode):
                    raise ExecutionServiceError(
                        "workspace_path_invalid",
                        "upload destination must be a regular file",
                        status_code=422,
                    )
                if not overwrite:
                    raise ExecutionServiceError(
                        "workspace_file_exists",
                        "workspace file already exists; confirm overwrite to replace it",
                        status_code=409,
                    )
                # Saving replaces the inode, so carry the permission bits over.
                # Set-ID and sticky bits are dropped, as a plain write drops
                # set-ID; the open descriptor cannot be redirected by a rename.
                os.fchmod(descriptor, destination.st_mode & 0o777)
                os.fsync(descriptor)
                if expected_sha256 is not None:
                    self._require_file_hash(parent, relative[-1], expected_sha256)
                replaced = True
            elif expected_sha256 is not None:
                raise ExecutionServiceError(
                    "workspace_file_changed",
                    "workspace file no longer exists",
                    status_code=412,
                )

            os.close(descriptor)
            descriptor = None
            if replaced:
                os.replace(
                    temporary_name,
                    relative[-1],
                    src_dir_fd=parent,
                    dst_dir_fd=parent,
                )
                consumed = True
            else:
                os.link(
                    temporary_name,
                    relative[-1],
                    src_dir_fd=parent,
                    dst_dir_fd=parent,
                    follow_symlinks=False,
                )
                os.unlink(temporary_name, dir_fd=parent)
                consumed = True
            os.fsync(parent)
        except FileExistsError as exc:
            record_caught_exception(
                "workspace",
                "workspace.workspace.caught_failure_004",
                "A handled workspace operation raised an exception.",
                exc,
                stage="workspace",
            )
            raise ExecutionServiceError(
                "workspace_file_exists",
                "workspace file already exists; confirm overwrite to replace it",
                status_code=409,
            ) from exc
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if created and not consumed:
                try:
                    os.unlink(temporary_name, dir_fd=parent)
                except FileNotFoundError:
                    # diagnostic-expected: the private temporary file is already gone.
                    pass
            os.close(parent)

        normalized = PurePosixPath(*relative).as_posix()
        result = WorkspaceUploadResult(
            engagement_id=engagement_id,
            path=normalized,
            size=size,
            sha256=actual_sha256,
            overwritten=replaced,
        )
        operation_id = str(uuid4())
        (
            await self.store.append_operation_event(
                operation_id,
                "workspace_upload",
                engagement_id,
                "workspace.uploaded",
                result.model_dump(mode="json"),
                actor_id=(await call_async(self.operator_id)),
                idempotency_key=f"workspace-upload:{operation_id}",
            )
        )
        return result

    async def reset(
        self, engagement_id: str, request: WorkspaceResetRequest
    ) -> WorkspaceResetResult:
        engagement = await self.store.get(Engagement, engagement_id)
        if engagement.workspace_path:
            raise ExecutionServiceError(
                "linked_workspace",
                "linked host folders cannot be reset from Nebula",
                status_code=409,
            )
        if request.engagement_name != engagement.name:
            raise ExecutionServiceError(
                "confirmation_mismatch",
                "engagement name does not match",
                status_code=422,
            )
        offset = 0
        while True:
            executions = await self.store.list_entities(
                OperatorExecution,
                engagement_id=engagement_id,
                offset=offset,
                limit=1000,
            )
            if any(execution.status in _BUSY_STATUSES for execution in executions):
                raise ExecutionServiceError(
                    "workspace_busy",
                    "workspace cannot be reset while execution is queued or running",
                )
            if len(executions) < 1000:
                break
            offset += len(executions)
        root = await self._workspace_root(engagement_id)

        def reset_directory() -> int:
            descriptor = os.open(
                root,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                removed = _remove_directory_contents(descriptor)
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            return removed

        removed = await finish_cleanup(asyncio.to_thread(reset_directory))
        operation_id = str(uuid4())
        (
            await self.store.append_operation_event(
                operation_id,
                "workspace_reset",
                engagement.id,
                "workspace.reset",
                {"removed_entries": removed},
                actor_id=(await call_async(self.operator_id)),
                idempotency_key=f"workspace-reset:{operation_id}",
            )
        )
        return WorkspaceResetResult(
            engagement_id=engagement.id, removed_entries=removed
        )

    async def reset_status(
        self, engagement_id: str, *, active_terminal_count: int = 0
    ) -> WorkspaceResetStatus:
        engagement = await self.store.get(Engagement, engagement_id)
        if engagement.workspace_path:
            return WorkspaceResetStatus(
                engagement_id=engagement_id,
                can_reset=False,
                active_terminal_count=active_terminal_count,
                active_execution_count=0,
                reason_code="linked_workspace",
                detail="This project uses a linked host folder. Nebula will never reset or bulk-delete it.",
            )
        active_execution_count = 0
        offset = 0
        while True:
            executions = await self.store.list_entities(
                OperatorExecution,
                engagement_id=engagement_id,
                offset=offset,
                limit=1_000,
            )
            active_execution_count += sum(
                execution.status in _BUSY_STATUSES for execution in executions
            )
            if len(executions) < 1_000:
                break
            offset += len(executions)
        can_reset = active_terminal_count == 0 and active_execution_count == 0
        if active_terminal_count:
            detail = (
                f"Stop {active_terminal_count} active Project terminal"
                f"{'s' if active_terminal_count != 1 else ''} before resetting the workspace."
            )
        elif active_execution_count:
            detail = (
                f"Wait for or cancel {active_execution_count} active reviewed execution"
                f"{'s' if active_execution_count != 1 else ''} before resetting the workspace."
            )
        else:
            detail = "No active terminal or reviewed execution is using the workspace."
        return WorkspaceResetStatus(
            engagement_id=engagement_id,
            can_reset=can_reset,
            active_terminal_count=active_terminal_count,
            active_execution_count=active_execution_count,
            reason_code=None if can_reset else "workspace_busy",
            detail=detail,
        )

    async def create_directory(
        self, engagement_id: str, request: WorkspaceCreateDirectoryRequest
    ) -> WorkspaceMutationResult:
        (await self.store.get(Engagement, engagement_id))
        relative = _relative_parts(request.path, require_value=True)
        parent = await self._open_directory(engagement_id, relative[:-1])

        def create_entry() -> None:
            try:
                current = self._directory_identity(
                    os.fstat(parent), root=len(relative) == 1
                )
                if not hmac.compare_digest(current, request.expected_parent_identity):
                    raise ExecutionServiceError(
                        "workspace_directory_changed",
                        "workspace parent directory changed after it was selected",
                        status_code=412,
                    )
                os.mkdir(relative[-1], 0o700, dir_fd=parent)
                os.fsync(parent)
            except FileExistsError as exc:
                raise ExecutionServiceError(
                    "workspace_file_exists",
                    "a workspace entry already has that name",
                    status_code=409,
                ) from exc
            finally:
                os.close(parent)

        with _explain_write_refusals():
            await finish_cleanup(asyncio.to_thread(create_entry))
        result = WorkspaceMutationResult(
            engagement_id=engagement_id, path=PurePosixPath(*relative).as_posix()
        )
        (await self._record_mutation(engagement_id, "created_directory", result))
        return result

    async def rename(
        self, engagement_id: str, request: WorkspaceRenameRequest
    ) -> WorkspaceMutationResult:
        (await self.store.get(Engagement, engagement_id))
        relative = _relative_parts(request.path, require_value=True)
        if (
            "/" in request.new_name
            or "\\" in request.new_name
            or request.new_name in {".", ".."}
        ):
            raise ExecutionServiceError(
                "workspace_name_invalid",
                "new name must be one workspace path segment",
                status_code=422,
            )
        parent = await self._open_directory(engagement_id, relative[:-1])

        def rename_entry() -> None:
            try:
                metadata = os.stat(relative[-1], dir_fd=parent, follow_symlinks=False)
                if request.expected_sha256 is not None:
                    self._require_file_hash(
                        parent, relative[-1], request.expected_sha256
                    )
                if request.expected_entry_identity is not None:
                    if not stat.S_ISDIR(metadata.st_mode):
                        raise ExecutionServiceError(
                            "workspace_path_invalid",
                            "selected entry is not a directory",
                            status_code=422,
                        )
                    self._require_directory_identity(
                        parent, relative[-1], request.expected_entry_identity
                    )
                try:
                    os.stat(request.new_name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:  # diagnostic-expected: absence confirms the rename target is available
                    pass
                else:
                    raise ExecutionServiceError(
                        "workspace_file_exists",
                        "a workspace entry already has that name",
                        status_code=409,
                    )
                os.rename(
                    relative[-1], request.new_name, src_dir_fd=parent, dst_dir_fd=parent
                )
                os.fsync(parent)
            except FileNotFoundError as exc:
                raise ExecutionServiceError(
                    "workspace_path_missing",
                    "workspace entry does not exist",
                    status_code=404,
                ) from exc
            finally:
                os.close(parent)

        with _explain_write_refusals():
            await finish_cleanup(asyncio.to_thread(rename_entry))
        path = PurePosixPath(*relative[:-1], request.new_name).as_posix()
        result = WorkspaceMutationResult(
            engagement_id=engagement_id, path=path, previous_path=request.path
        )
        (await self._record_mutation(engagement_id, "renamed", result))
        return result

    async def delete(
        self,
        engagement_id: str,
        path: str,
        *,
        expected_sha256: str | None = None,
        expected_entry_identity: str | None = None,
    ) -> WorkspaceMutationResult:
        (await self.store.get(Engagement, engagement_id))
        relative = _relative_parts(path, require_value=True)
        parent = await self._open_directory(engagement_id, relative[:-1])

        def delete_entry() -> None:
            try:
                metadata = os.stat(relative[-1], dir_fd=parent, follow_symlinks=False)
                if expected_sha256 is not None:
                    self._require_file_hash(parent, relative[-1], expected_sha256)
                if expected_entry_identity is not None:
                    self._require_directory_identity(
                        parent, relative[-1], expected_entry_identity
                    )
                if stat.S_ISDIR(metadata.st_mode):
                    try:
                        os.rmdir(relative[-1], dir_fd=parent)
                    except OSError as exc:
                        if exc.errno == errno.ENOTEMPTY:
                            raise ExecutionServiceError(
                                "workspace_directory_not_empty",
                                "only empty workspace directories can be deleted",
                                status_code=409,
                            ) from exc
                        raise
                else:
                    os.unlink(relative[-1], dir_fd=parent)
                os.fsync(parent)
            except FileNotFoundError as exc:
                raise ExecutionServiceError(
                    "workspace_path_missing",
                    "workspace entry does not exist",
                    status_code=404,
                ) from exc
            finally:
                os.close(parent)

        with _explain_write_refusals():
            await finish_cleanup(asyncio.to_thread(delete_entry))
        result = WorkspaceMutationResult(engagement_id=engagement_id, path=path)
        (await self._record_mutation(engagement_id, "deleted", result))
        return result

    @staticmethod
    def _require_file_hash(parent: int, name: str, expected_sha256: str) -> None:
        """Reject a stale regular-file mutation before touching its directory entry."""

        try:
            descriptor = os.open(
                name,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0),
                dir_fd=parent,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ExecutionServiceError(
                    "workspace_path_invalid",
                    "a symlink cannot be changed with a file hash",
                    status_code=422,
                ) from exc
            raise
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise ExecutionServiceError(
                    "workspace_path_invalid",
                    "the selected entry is not a regular file",
                    status_code=422,
                )
            digest = hashlib.sha256()
            while chunk := os.read(descriptor, 64 * 1024):
                digest.update(chunk)
            after = os.fstat(descriptor)
            selected = os.stat(name, dir_fd=parent, follow_symlinks=False)

            def identity(row: os.stat_result) -> tuple[int, int, int, int, int]:
                return (
                    row.st_dev,
                    row.st_ino,
                    row.st_size,
                    row.st_mtime_ns,
                    row.st_ctime_ns,
                )

            if (
                identity(before) != identity(after)
                or identity(after) != identity(selected)
                or not hmac.compare_digest(digest.hexdigest(), expected_sha256)
            ):
                raise ExecutionServiceError(
                    "workspace_file_changed",
                    "workspace file changed after it was read",
                    status_code=412,
                )
        finally:
            os.close(descriptor)

    async def _record_mutation(
        self, engagement_id: str, action: str, result: WorkspaceMutationResult
    ) -> None:
        operation_id = str(uuid4())
        (
            await self.store.append_operation_event(
                operation_id,
                f"workspace_{action}",
                engagement_id,
                f"workspace.{action}",
                result.model_dump(mode="json"),
                actor_id=(await call_async(self.operator_id)),
                idempotency_key=f"workspace-{action}:{operation_id}",
            )
        )

    async def _workspace_root(self, engagement_id: str) -> Path:
        root: Path = await call_async(self.tool_platform.workspace_for, engagement_id)
        await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True, mode=0o700)
        return root

    async def _open_directory(self, engagement_id: str, parts: tuple[str, ...]) -> int:
        root = await self._workspace_root(engagement_id)

        def open_directory() -> int:
            descriptor = os.open(
                root,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                for part in parts:
                    child = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=descriptor,
                    )
                    os.close(descriptor)
                    descriptor = child
                return descriptor
            except (OSError, ValueError) as exc:
                record_caught_exception(
                    "workspace",
                    "workspace.workspace.caught_failure_006",
                    "A handled workspace operation raised an exception.",
                    exc,
                    stage="workspace",
                )
                os.close(descriptor)
                raise ExecutionServiceError(
                    "workspace_path_invalid",
                    "workspace directory is missing, invalid, or a symlink",
                    status_code=404,
                ) from exc

        return await finish_cleanup(asyncio.to_thread(open_directory))

    async def _open_regular(
        self, engagement_id: str, parts: tuple[str, ...]
    ) -> tuple[BinaryIO, os.stat_result]:
        parent = await self._open_directory(engagement_id, parts[:-1])

        def open_regular() -> tuple[BinaryIO, os.stat_result]:
            try:
                descriptor = os.open(
                    parts[-1],
                    os.O_RDONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_NONBLOCK", 0),
                    dir_fd=parent,
                )
            except OSError as exc:
                record_caught_exception(
                    "workspace",
                    "workspace.workspace.caught_failure_007",
                    "A handled workspace operation raised an exception.",
                    exc,
                    stage="workspace",
                )
                raise ExecutionServiceError(
                    "workspace_path_invalid",
                    "workspace file is missing, invalid, or a symlink",
                    status_code=404,
                ) from exc
            finally:
                os.close(parent)
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                os.close(descriptor)
                raise ExecutionServiceError(
                    "workspace_path_invalid",
                    "workspace path is not a regular file",
                    status_code=422,
                )
            return os.fdopen(descriptor, "rb"), metadata

        return await finish_cleanup(asyncio.to_thread(open_regular))


@dataclass(frozen=True)
class _PreviewPart:
    """Byte positions of the part of a file a preview shows."""

    start: int = 0
    first_line: int = 1
    inside_line: bool = False
    match: int | None = None


def _preview_part(stream: BinaryIO, line: int, column: int) -> _PreviewPart:
    """The part that shows ``line`` and ``column`` with some lines before them."""

    chunk_bytes = 1024 * 1024
    line_start = position = 0
    missing = line - 1
    while missing:
        chunk = stream.read(min(chunk_bytes, MAX_PREVIEW_SEEK_BYTES - position))
        if not chunk:
            return _PreviewPart()
        found = chunk.count(b"\n")
        if found < missing:
            missing -= found
            position += len(chunk)
            continue
        end = -1
        for _ in range(missing):
            end = chunk.index(b"\n", end + 1)
        line_start = position + end + 1
        missing = 0

    # ``surrogateescape`` keeps every byte, so characters convert back exactly.
    stream.seek(line_start)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="surrogateescape")
    match = line_start
    characters = column - 1
    while characters and match < MAX_PREVIEW_SEEK_BYTES:
        text = decoder.decode(stream.read(64 * 1024))
        if not text:
            break
        in_line, newline, _rest = text.partition("\n")
        before = in_line[:characters]
        match += len(before.encode("utf-8", errors="surrogateescape"))
        characters -= len(before)
        if newline:
            break

    if match - line_start > MAX_PREVIEW_BYTES // 2:
        start = match - PREVIEW_LEAD_BYTES
        stream.seek(start)
        # A character is at most four bytes: begin at the next whole one.
        head = stream.read(4)
        start += next(
            (index for index, byte in enumerate(head) if byte & 0xC0 != 0x80), 0
        )
        return _PreviewPart(start, line, True, match)

    lead_start = max(0, line_start - PREVIEW_LEAD_BYTES)
    stream.seek(lead_start)
    lead = stream.read(line_start - lead_start)
    start = line_start
    first_line = line
    end = len(lead) - 1
    while first_line > 1 and line - first_line < PREVIEW_LEAD_LINES:
        newline_before = lead.rfind(b"\n", 0, end)
        if newline_before < 0 and lead_start > 0:
            break
        start = lead_start + newline_before + 1
        first_line -= 1
        end = newline_before
    return _PreviewPart(start, first_line, False, match)


@dataclass(frozen=True)
class _GitResult:
    returncode: int
    output: bytes
    truncated: bool = False


# Only the start of what git reports about a failure is shown.
MAX_GIT_MESSAGE_BYTES = 16_384


async def _run_git(
    executable: str,
    root: Path,
    *arguments: str,
    output_limit: int = MAX_SOURCE_CONTROL_OUTPUT_BYTES,
) -> _GitResult:
    """Run a bounded, non-interactive Git query without a shell or global config."""

    environment = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C.UTF-8",
    }
    command = (
        executable,
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "commit.gpgSign=false",
        "-C",
        str(root),
        *arguments,
    )
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            # Read apart from the answer: git also warns there when it succeeds,
            # for example about a folder it may not open.
            stderr=asyncio.subprocess.PIPE,
            env=environment,
        )
    except OSError as exc:
        # diagnostic-expected: the caller converts this result into visible
        # source-control unavailable state and retains the bounded detail.
        return _GitResult(127, str(exc).encode("utf-8", errors="replace"))

    output = bytearray()

    async def consume() -> bool:
        assert process.stdout is not None
        while chunk := await process.stdout.read(64 * 1024):
            remaining = output_limit + 1 - len(output)
            output.extend(chunk[:remaining])
            if len(output) > output_limit:
                return True
        return False

    messages = bytearray()

    async def consume_messages() -> None:
        assert process.stderr is not None
        while chunk := await process.stderr.read(64 * 1024):
            messages.extend(chunk[: max(0, MAX_GIT_MESSAGE_BYTES - len(messages))])

    async def consume_both() -> bool:
        async with asyncio.TaskGroup() as readers:
            reading = readers.create_task(consume_messages())
            truncated = await consume()
            if truncated:
                # The rest of the output is not wanted; the caller ends git.
                reading.cancel()
        return truncated

    try:
        truncated = await asyncio.wait_for(
            consume_both(), SOURCE_CONTROL_TIMEOUT_SECONDS
        )
        if truncated and process.returncode is None:
            process.kill()
        await asyncio.wait_for(process.wait(), 1.0)
    except TimeoutError:
        # diagnostic-expected: timeout is returned as visible bounded Git detail.
        if process.returncode is None:
            process.kill()
            await process.wait()
        return _GitResult(124, b"Git query timed out before it completed.")
    if process.returncode and not truncated:
        output.extend(messages)
    return _GitResult(
        0 if truncated else process.returncode or 0,
        bytes(output[:output_limit]),
        truncated,
    )


def _decode_git_scalar(payload: bytes) -> str | None:
    try:
        value = payload.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        # diagnostic-expected: invalid optional Git scalar becomes absent metadata.
        return None
    return value[:500] or None


def _safe_git_detail(payload: bytes, fallback: str) -> str:
    detail = payload.decode("utf-8", errors="replace").strip()
    return detail[:2_000] or fallback


_GIT_STATUS_NAMES: dict[str, SourceControlFileStatus] = {
    " ": "unmodified",
    "M": "modified",
    "A": "added",
    "D": "deleted",
    "R": "renamed",
    "C": "copied",
    "U": "unmerged",
    "?": "untracked",
    "!": "ignored",
}


def _parse_porcelain_status(payload: bytes) -> tuple[list[SourceControlFile], bool]:
    records = payload.split(b"\0")
    files: list[SourceControlFile] = []
    truncated = False
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        if len(record) < 4 or record[2:3] != b" ":
            truncated = True
            continue
        try:
            x = record[0:1].decode("ascii")
            y = record[1:2].decode("ascii")
            path = record[3:].decode("utf-8", errors="strict")
            _relative_parts(path, require_value=True)
        except (UnicodeDecodeError, ExecutionServiceError):
            # diagnostic-expected: malformed Git records are omitted and the
            # response is marked truncated for the operator.
            truncated = True
            continue
        original_path: str | None = None
        if x in {"R", "C"} or y in {"R", "C"}:
            if index >= len(records):
                truncated = True
                break
            try:
                original_path = records[index].decode("utf-8", errors="strict")
                _relative_parts(original_path, require_value=True)
            except (UnicodeDecodeError, ExecutionServiceError):
                # diagnostic-expected: malformed rename provenance is omitted and
                # the response is marked truncated for the operator.
                truncated = True
                original_path = None
            index += 1
        files.append(
            SourceControlFile(
                path=path,
                index_status=_GIT_STATUS_NAMES.get(x, "unknown"),
                worktree_status=_GIT_STATUS_NAMES.get(y, "unknown"),
                original_path=original_path,
            )
        )
        if len(files) >= MAX_SOURCE_CONTROL_FILES:
            truncated = index < len(records) - 1
            break
    return files, truncated


def _open_directory_chain(root: Path, parts: tuple[str, ...]) -> int:
    """Open ``root/parts`` one ``O_NOFOLLOW`` component at a time.

    Only the final descriptor stays open; every intermediate one is closed
    before the next component is opened. ``OSError`` propagates unchanged so
    the caller can tell a raced folder from an exhausted descriptor table.
    """

    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(root, flags)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
    except OSError:
        # diagnostic-expected: the partially opened chain is released before the failure propagates.
        os.close(descriptor)
        raise
    return descriptor


def _ripgrep_candidates(
    executable: str, descriptors: tuple[int, ...], query: str
) -> set[int] | None:
    """Prefilter pinned files; exceptional bytes retain Python's exact semantics."""

    if not query.isascii() or any(not 32 <= ord(char) <= 126 for char in query):
        return None
    literal = "".join(
        f"\\{char}" if char in r"\.+*?()|[]{}^$" else char for char in query
    )
    paths = {
        f"/proc/self/fd/{descriptor}".encode(): descriptor for descriptor in descriptors
    }
    command = [
        executable,
        "--no-config",
        "--text",
        "--files-with-matches",
        "--null",
        f"--max-filesize={MAX_SEARCH_FILE_BYTES}",
        "--ignore-case",
        "-e",
        literal,
        "-e",
        _RIPGREP_EXCEPTIONAL_BYTES,
        "--",
        *(path.decode("ascii") for path in paths),
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=descriptors,
            check=False,
            timeout=RIPGREP_SEARCH_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        # diagnostic-expected: a failed optional prefilter falls back to Python scanning.
        return None
    if result.returncode not in {0, 1} or result.stderr:
        return None
    if len(result.stdout) > len(paths) * 32 or (
        result.stdout and not result.stdout.endswith(b"\x00")
    ):
        return None
    found = set(result.stdout.split(b"\x00")) - {b""}
    if not found <= paths.keys():
        return None
    return {paths[path] for path in found}


def _matching_text_lines(
    descriptor: int, entry_path: str, needle: str
) -> Iterator[WorkspaceSearchMatch]:
    """Verify an rg candidate using the original bounded UTF-8 line rules."""

    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return
        with os.fdopen(os.dup(descriptor), "rb") as stream:
            stream.seek(0)
            payload = stream.read(MAX_SEARCH_FILE_BYTES + 1)
        if len(payload) > MAX_SEARCH_FILE_BYTES or b"\x00" in payload:
            return
        content = payload.decode("utf-8", errors="strict")
    except (OSError, UnicodeDecodeError):
        # diagnostic-expected: binary, invalid UTF-8, and raced files are skipped.
        return
    for line_number, line in enumerate(content.splitlines(), 1):
        match = _line_match(entry_path, line_number, line, needle)
        if match is not None:
            yield match


def _large_file_matches(
    root: Path,
    parts: tuple[str, ...],
    entry_path: str,
    needle: str,
    size: int,
    limit: int,
) -> tuple[list[WorkspaceSearchMatch], bool]:
    """Matches of a file read line by line, and whether all of it was read.

    A log can hold a stray byte that is not UTF-8, so only a NUL makes the
    file binary.
    """

    found: list[WorkspaceSearchMatch] = []
    complete = True
    directory = _open_directory_chain(root, parts[:-1])
    try:
        descriptor = os.open(
            parts[-1],
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            dir_fd=directory,
        )
    finally:
        os.close(directory)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return [], True
        # Checked first, as the limit can end the read before a later NUL.
        if b"\x00" in stream.read(8192):
            return [], True
        stream.seek(0)
        line_number = read = 0
        # A file that grows meanwhile is read to the size it was found with.
        while read < size and len(found) < limit:
            raw = stream.readline(min(MAX_SEARCH_LINE_BYTES, size - read))
            if not raw:
                break
            line_number += 1
            read += len(raw)
            rest = raw
            while not rest.endswith(b"\n") and read < size:
                # The rest of a longer line is passed over, not held.
                rest = stream.readline(min(MAX_SEARCH_LINE_BYTES, size - read))
                if not rest:
                    break
                read += len(rest)
                complete = False
            if b"\x00" in raw:
                return [], True
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            match = _line_match(entry_path, line_number, line, needle)
            if match is not None:
                found.append(match)
    return found, complete


def _line_match(
    entry_path: str, line_number: int, line: str, needle: str
) -> WorkspaceSearchMatch | None:
    folded = line.casefold()
    position = folded.find(needle)
    if position < 0:
        return None
    if len(folded) != len(line):
        # Case folding can lengthen a character ("ß" becomes "ss").
        length = 0
        for offset, character in enumerate(line):
            length += len(character.casefold())
            if length > position:
                position = offset
                break
    start = min(len(line) - len(line.lstrip()), position)
    lead = ""
    if position + len(needle) - start > SEARCH_PREVIEW_VISIBLE:
        shown_from = max(start, position - SEARCH_PREVIEW_LEAD)
        if shown_from > start:
            start, lead = shown_from, "…"
    return WorkspaceSearchMatch(
        path=entry_path,
        kind="content",
        line=line_number,
        column=position + 1,
        preview=(lead + line[start : start + 499]).rstrip(),
    )


def _displayable(value: str) -> str:
    """Escape file-name bytes that are not UTF-8 so a response can carry them.

    The escape uses a backslash, which ``_relative_parts`` refuses, so the
    displayed path can never address a different, validly named entry.
    """

    return value.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


def _relative_parts(path: str, *, require_value: bool = False) -> tuple[str, ...]:
    if "\x00" in path or "\\" in path:
        raise ExecutionServiceError(
            "workspace_path_invalid",
            "workspace paths must use safe POSIX syntax",
            status_code=422,
        )
    candidate = PurePosixPath(path)
    parts = tuple(part for part in candidate.parts if part not in {"", "."})
    if candidate.is_absolute() or any(part == ".." for part in parts):
        raise ExecutionServiceError(
            "workspace_path_invalid",
            "workspace path escapes /workspace",
            status_code=422,
        )
    if require_value and not parts:
        raise ExecutionServiceError(
            "workspace_path_invalid", "workspace file path is required", status_code=422
        )
    return parts


def _remove_directory_contents(descriptor: int) -> int:
    removed = 0
    with os.scandir(descriptor) as entries:
        names = [entry.name for entry in entries]
    for name in names:
        metadata = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        if stat.S_ISDIR(metadata.st_mode) and not stat.S_ISLNK(metadata.st_mode):
            child = os.open(
                name,
                os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=descriptor,
            )
            try:
                removed += _remove_directory_contents(child)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=descriptor)
        else:
            os.unlink(name, dir_fd=descriptor)
        removed += 1
    return removed


__all__ = [
    "MAX_PREVIEW_BYTES",
    "SourceControlDiff",
    "SourceControlFile",
    "SourceControlStatus",
    "WorkspaceDownload",
    "WorkspaceEntry",
    "WorkspaceListing",
    "WorkspacePreview",
    "WorkspacePromotionRequest",
    "WorkspaceMutationResult",
    "WorkspaceRenameRequest",
    "WorkspaceResetRequest",
    "WorkspaceResetResult",
    "WorkspaceResetStatus",
    "WorkspaceSearchMatch",
    "WorkspaceSearchResult",
    "WorkspaceUploadResult",
    "WorkspaceService",
]
