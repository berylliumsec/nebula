"""Bounded Git workspace provenance for actor-scoped lifecycle hooks.

Only paths already reported dirty by Git are read.  This deliberately avoids a
workspace walk: repositories and non-Git folders remain usable even when
provenance cannot be established, and uncertainty is returned as data rather
than assigned to an arbitrary actor.
"""

from __future__ import annotations

import asyncio

import hashlib
import os
import stat
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .stored_entities import decode_stored
from .advisory_keys import per_id_key
from .diagnostics import record_caught_exception
from .database import (
    EntityRow,
    WorkspaceProvenanceIndexRow,
    WorkspaceProvenanceOwnerRow,
)
from .domain import (
    ChatSession,
    WorkspaceProvenanceObservation,
    utc_now,
)
from .storage import ConflictError, CorruptRecordError, NebulaStore, NotFoundError
from .workspace_provenance_ledger import (
    _utc,
    matching_owners,
    overlapping_scopes,
    path_key,
    remember_mutations,
    save_map,
    load_map,
    state_key,
    workspace_key,
)


PROVENANCE_SCHEMA = "nebula.workspace-provenance/v1"
# A wall-clock budget limits the cost without rejecting a checkout merely for
# containing many paths or large files. An over-budget receipt stays unsupported.
SNAPSHOT_TIME_LIMIT_SECONDS = 10.0
MAX_RECORDED_PATH_CHARS = 4_096


class _SnapshotTimeLimit(Exception):
    """The snapshot ran past its time limit."""


@dataclass(frozen=True)
class _Snapshot:
    supported: bool
    workspace_root: str
    paths: dict[str, dict[str, Any]]
    reason: str | None = None


async def actor_id_for(
    store: NebulaStore,
    *,
    owner_kind: Literal["chat", "mission", "harness", "api"],
    owner_id: str | None,
    chat_session_id: str | None,
) -> str:
    """Resolve a stable execution actor without conflating operator identity."""

    if chat_session_id:
        try:
            session = await store.get(ChatSession, chat_session_id)
        except NotFoundError:  # diagnostic-expected: non-chat owners and deleted sessions retain their explicit runtime identity
            pass
        else:
            subagent_id = session.metadata.get("subagent_id")
            if isinstance(subagent_id, str) and subagent_id.strip():
                return f"subagent:{subagent_id.strip()}"
            return f"chat:{session.id}"
    return f"{owner_kind}:{owner_id or chat_session_id or 'unknown'}"


def _observation_id(engagement_id: str, scope_kind: str, scope_id: str) -> str:
    return str(
        uuid5(
            NAMESPACE_URL,
            f"nebula:workspace-provenance:{engagement_id}:{scope_kind}:{scope_id}",
        )
    )


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _SnapshotTimeLimit()
    return remaining


def _run_git(
    workspace: Path, *arguments: str, deadline: float
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ("git", "-C", str(workspace), *arguments),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_LFS_SKIP_SMUDGE": "1"},
            timeout=_remaining(deadline),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise _SnapshotTimeLimit() from exc


def _decode_path(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def _recorded_path(path: str) -> str:
    """The name a receipt stores and shows for one path: always valid text.

    A name that is not UTF-8 is quoted as Git quotes it, with its other bytes
    as octal escapes (``"caf\\351.txt"``). A valid name is kept as it is,
    except that one starting with a double quote is quoted too, so no two
    names are ever recorded alike.
    """

    raw = path.encode("utf-8", "surrogateescape")
    if not path.startswith('"') and raw == path.encode("utf-8", "replace"):
        return path
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    quoted = '"' + "".join(
        f"\\{ord(char) - 0xDC00:03o}" if 0xDC80 <= ord(char) <= 0xDCFF else char
        for char in escaped
    )
    if len(quoted) >= MAX_RECORDED_PATH_CHARS:
        # Escapes can outgrow the stored column; the digest keeps it unique.
        quoted = f"{quoted[:4_000]}\\sha256:{hashlib.sha256(raw).hexdigest()}"
    return quoted + '"'


def _dirty_entries(output: bytes, *, deadline: float) -> dict[str, str]:
    fields = output.split(b"\0")
    entries: dict[str, str] = {}
    index = 0
    while index < len(fields):
        if index % 1024 == 0:
            _remaining(deadline)
        item = fields[index]
        index += 1
        if not item:
            continue
        if len(item) < 4 or item[2:3] != b" ":
            raise ValueError("Git returned malformed porcelain status")
        status = item[:2].decode("ascii", "replace")
        path = _decode_path(item[3:])
        entries[path] = status
        if "R" in status or "C" in status:
            if index >= len(fields) or not fields[index]:
                raise ValueError("Git returned an incomplete rename record")
            entries[_decode_path(fields[index])] = status
            index += 1
    return entries


_FileIdentity = tuple[str, int, int, int, int, int]


class _FingerprintCache:
    """Process-local SHA-256 results keyed by a file's full stat identity.

    Most dirty files in a checkout (untracked artifacts) never change between
    observed tool calls. Reusing their fingerprints keeps repeated snapshots
    proportional to what changed, and lets a snapshot that ran out of time
    keep the files it finished for the next attempt. Any rewrite changes
    ``st_ctime_ns``, even when size and mtime are restored, so a cached
    entry never stands in for altered content.
    """

    def __init__(self, maximum: int) -> None:
        self._maximum = maximum
        self._entries: OrderedDict[_FileIdentity, tuple[str, int]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, identity: _FileIdentity) -> tuple[str, int] | None:
        with self._lock:
            fingerprint = self._entries.get(identity)
            if fingerprint is not None:
                self._entries.move_to_end(identity)
            return fingerprint

    def put(self, identity: _FileIdentity, fingerprint: tuple[str, int]) -> None:
        with self._lock:
            self._entries[identity] = fingerprint
            self._entries.move_to_end(identity)
            while len(self._entries) > self._maximum:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


_FINGERPRINTS = _FingerprintCache(maximum=200_000)


def _file_identity(path: Path, file_state: os.stat_result) -> _FileIdentity:
    return (
        str(path),
        file_state.st_dev,
        file_state.st_ino,
        file_state.st_size,
        file_state.st_mtime_ns,
        file_state.st_ctime_ns,
    )


def _hash_file(path: Path, deadline: float) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            _remaining(deadline)
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _path_state(
    root: Path, relative: str, status: str, *, deadline: float
) -> dict[str, Any]:
    _remaining(deadline)
    path = root / relative
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"dirty path escaped the workspace: {relative!r}") from exc
    try:
        file_state = os.lstat(path)
        if stat.S_ISLNK(file_state.st_mode):
            data = os.readlink(path).encode("utf-8", "surrogateescape")
            kind = "symlink"
        elif stat.S_ISREG(file_state.st_mode):
            identity = _file_identity(path, file_state)
            fingerprint = _FINGERPRINTS.get(identity)
            if fingerprint is None:
                fingerprint = _hash_file(path, deadline)
                # Keep only a result whose file did not change while it was read.
                if _file_identity(path, os.lstat(path)) == identity:
                    _FINGERPRINTS.put(identity, fingerprint)
            sha256, size = fingerprint
            return {
                "status": status,
                "kind": "file",
                "sha256": sha256,
                "size": size,
            }
        else:
            data = b"directory"
            kind = "directory"
    except FileNotFoundError:
        # diagnostic-expected: a deleted dirty path is recorded as absent
        return {"status": status, "kind": "absent", "sha256": None, "size": 0}
    except OSError as exc:  # diagnostic-expected: unreadable path state is represented in the receipt without aborting the hook
        return {
            "status": status,
            "kind": "unreadable",
            "sha256": None,
            "size": 0,
            "error": type(exc).__name__,
        }
    return {
        "status": status,
        "kind": kind,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
    }


def snapshot(
    workspace: Path, *, time_limit: float = SNAPSHOT_TIME_LIMIT_SECONDS
) -> _Snapshot:
    """Fingerprint only the checkout paths Git already reports as dirty.

    Bounded by ``time_limit``; a snapshot past the budget is an unsupported
    receipt, never a partial one.
    """

    deadline = time.monotonic() + time_limit
    try:
        return _bounded_snapshot(workspace, deadline)
    except (
        _SnapshotTimeLimit
    ):  # diagnostic-expected: a slow repository becomes an explicit unsupported receipt
        return _Snapshot(
            False,
            str(workspace.resolve()),
            {},
            f"snapshot_time_limit_exceeded:{time_limit:g}s",
        )


def _bounded_snapshot(workspace: Path, deadline: float) -> _Snapshot:
    root_result = _run_git(workspace, "rev-parse", "--show-toplevel", deadline=deadline)
    if root_result.returncode:
        return _Snapshot(
            False,
            str(workspace.resolve()),
            {},
            "workspace_is_not_a_git_checkout",
        )
    try:
        root = Path(_decode_path(root_result.stdout).strip()).resolve(strict=True)
    except (
        OSError,
        ValueError,
    ):  # diagnostic-expected: an unavailable root becomes an explicit unsupported receipt
        return _Snapshot(False, str(workspace.resolve()), {}, "git_root_is_unavailable")
    status = _run_git(
        root,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignore-submodules=none",
        deadline=deadline,
    )
    if status.returncode:
        detail = status.stderr.decode("utf-8", "replace").strip()[:500]
        return _Snapshot(
            False, str(root), {}, f"git_status_failed:{detail or status.returncode}"
        )
    try:
        entries = _dirty_entries(status.stdout, deadline=deadline)
    except ValueError as exc:  # diagnostic-expected: malformed Git output becomes an explicit unsupported receipt
        return _Snapshot(False, str(root), {}, f"git_status_invalid:{exc}")
    return _Snapshot(
        True,
        str(root),
        {
            _recorded_path(relative): _path_state(
                root, relative, entries[relative], deadline=deadline
            )
            for relative in sorted(entries)
        },
    )


def _change_rows(
    before: dict[str, dict[str, Any]], after: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    return [
        {"path": path, "before": before.get(path), "after": after.get(path)}
        for path in sorted(set(before) | set(after))
        if before.get(path) != after.get(path)
    ]


class WorkspaceProvenanceService:
    """Persist and classify bounded workspace observations for local hooks."""

    def __init__(self, store: NebulaStore) -> None:
        self.store = store

    async def _hydrate(
        self,
        observation: WorkspaceProvenanceObservation,
        session: AsyncSession,
    ) -> WorkspaceProvenanceObservation:
        workspace = workspace_key(observation.engagement_id, observation.workspace_root)
        baseline = (
            (
                await load_map(
                    session, workspace, "paths", observation.baseline_snapshot_id
                )
            )
            if observation.baseline_snapshot_id
            else observation.baseline
        )
        current = (
            (
                await load_map(
                    session, workspace, "paths", observation.current_snapshot_id
                )
            )
            if observation.current_snapshot_id
            else observation.current
        )
        attribution = observation.attribution
        if observation.attribution_snapshot_id:
            labels = await load_map(
                session, workspace, "attribution", observation.attribution_snapshot_id
            )
            attribution = self._expand_attribution(current, labels)
        return observation.model_copy(
            update={
                "baseline": baseline,
                "current": current,
                "attribution": attribution,
            }
        )

    @staticmethod
    async def _lock_workspace(session: AsyncSession, workspace: str) -> None:
        if session.get_bind().dialect.name == "postgresql":
            (
                await session.execute(
                    text(f"SELECT pg_advisory_xact_lock({per_id_key('workspace')})"),
                    {"workspace": f"workspace-provenance:{workspace}"},
                )
            )

    @staticmethod
    async def _stored_observation(
        session: AsyncSession, identity: str
    ) -> WorkspaceProvenanceObservation | None:
        row = await session.get(EntityRow, identity)
        if row is None:
            return None
        if row.kind != WorkspaceProvenanceObservation.entity_kind:
            raise ConflictError(f"entity id belongs to {row.kind}: {identity}")
        return decode_stored(WorkspaceProvenanceObservation, row.payload)

    async def get(
        self,
        *,
        engagement_id: str,
        scope_kind: Literal["turn", "tool"],
        scope_id: str,
    ) -> WorkspaceProvenanceObservation:
        """Read one receipt, including its shared path chunks."""

        identity = _observation_id(engagement_id, scope_kind, scope_id)
        async with self.store.database.session() as session:
            observation = await self._stored_observation(session, identity)
            if observation is None:
                raise NotFoundError(
                    f"workspace provenance observation not found: {identity}"
                )
            return await self._hydrate(observation, session)

    async def begin(
        self,
        workspace: Path,
        *,
        engagement_id: str,
        scope_kind: Literal["turn", "tool"],
        scope_id: str,
        actor_id: str,
        owner_kind: Literal["chat", "mission", "harness", "api"],
        owner_id: str | None,
        chat_session_id: str | None,
        chat_turn_id: str | None,
    ) -> WorkspaceProvenanceObservation:
        identity = _observation_id(engagement_id, scope_kind, scope_id)
        try:
            return await self.get(
                engagement_id=engagement_id, scope_kind=scope_kind, scope_id=scope_id
            )
        except NotFoundError:  # diagnostic-expected: first observation for this scope continues to creation
            pass
        observed = await asyncio.to_thread(snapshot, workspace)
        workspace_id = workspace_key(engagement_id, observed.workspace_root)
        entity = WorkspaceProvenanceObservation(
            id=identity,
            engagement_id=engagement_id,
            workspace_root=observed.workspace_root,
            scope_kind=scope_kind,
            scope_id=scope_id,
            actor_id=actor_id,
            owner_kind=owner_kind,
            owner_id=owner_id,
            chat_session_id=chat_session_id,
            chat_turn_id=chat_turn_id,
            supported=observed.supported,
            unsupported_reason=observed.reason,
            confidence="exact" if observed.supported else "unsupported",
        )
        try:
            async with self.store.transaction(immediate=True) as transaction:
                (await self._lock_workspace(transaction.session, workspace_id))
                existing = await self._stored_observation(transaction.session, identity)
                if existing is not None:
                    return await self._hydrate(existing, transaction.session)
                baseline_id = await save_map(
                    transaction.session,
                    engagement_id,
                    workspace_id,
                    "paths",
                    observed.paths,
                )
                entity.baseline_snapshot_id = baseline_id
                (await transaction.add(entity))
                transaction.session.add(
                    WorkspaceProvenanceIndexRow(
                        observation_id=entity.id,
                        engagement_id=engagement_id,
                        workspace_key=workspace_id,
                        actor_id=entity.actor_id,
                        scope_id=entity.scope_id,
                        started_at=entity.started_at,
                        completed_at=None,
                    )
                )
        except (
            ConflictError
        ):  # diagnostic-expected: a concurrent begin won the durable scope id
            return await self.get(
                engagement_id=engagement_id, scope_kind=scope_kind, scope_id=scope_id
            )
        return entity.model_copy(update={"baseline": observed.paths})

    async def finish(
        self,
        workspace: Path,
        *,
        engagement_id: str,
        scope_kind: Literal["turn", "tool"],
        scope_id: str,
    ) -> WorkspaceProvenanceObservation:
        identity = _observation_id(engagement_id, scope_kind, scope_id)
        observation = await self.get(
            engagement_id=engagement_id, scope_kind=scope_kind, scope_id=scope_id
        )
        if observation.status == "complete":
            return observation
        observed = await asyncio.to_thread(snapshot, workspace)
        completed_at = utc_now()
        workspace_id = workspace_key(engagement_id, observation.workspace_root)
        async with self.store.transaction(immediate=True) as transaction:
            session = transaction.session
            (await self._lock_workspace(session, workspace_id))
            stored = await self._stored_observation(session, identity)
            if stored is None:
                raise NotFoundError(
                    f"workspace provenance observation not found: {identity}"
                )
            if stored.status == "complete":
                return await self._hydrate(stored, session)
            observation = await self._hydrate(stored, session)

            index = await session.get(WorkspaceProvenanceIndexRow, identity)
            if index is None:
                # An in-flight observation from before the cutover can finish
                # using its inline baseline, without loading old history.
                index = WorkspaceProvenanceIndexRow(
                    observation_id=identity,
                    engagement_id=engagement_id,
                    workspace_key=workspace_id,
                    actor_id=observation.actor_id,
                    scope_id=observation.scope_id,
                    started_at=observation.started_at,
                )
                session.add(index)

            supported = observation.supported and observed.supported
            reason = observation.unsupported_reason or observed.reason
            if supported and observed.workspace_root != observation.workspace_root:
                supported = False
                reason = "workspace_root_changed"

            concurrent: list[str] = []
            confidence = "unsupported"
            mutations: list[dict[str, Any]] = []
            attribution: dict[str, list[dict[str, Any]]] = {}
            attribution_id: str | None = None
            owners = {}
            if supported:
                concurrent = await overlapping_scopes(
                    session, observation, completed_at
                )
                confidence = "uncertain_parallel_turns" if concurrent else "exact"
                mutations = [
                    {**row, "confidence": confidence}
                    for row in _change_rows(observation.baseline, observed.paths)
                ]
                owners = await matching_owners(session, workspace_id, observed.paths)
                attribution = self._classify(
                    observation, observed.paths, mutations, confidence, owners
                )
                labels = self._compact_attribution(attribution)
                attribution_id = await save_map(
                    session, engagement_id, workspace_id, "attribution", labels
                )

            baseline_id = stored.baseline_snapshot_id or (
                await save_map(
                    session, engagement_id, workspace_id, "paths", observation.baseline
                )
            )
            current_id = await save_map(
                session, engagement_id, workspace_id, "paths", observed.paths
            )
            if supported:
                remember_mutations(
                    session, workspace_id, observation, mutations, completed_at, owners
                )
            updated = await transaction.update(
                WorkspaceProvenanceObservation,
                identity,
                {
                    "status": "complete",
                    "supported": supported,
                    "unsupported_reason": None
                    if supported
                    else reason or "unsupported",
                    "baseline_snapshot_id": baseline_id,
                    "current_snapshot_id": current_id,
                    "attribution_snapshot_id": attribution_id,
                    "baseline": {},
                    "current": {},
                    "mutations": mutations,
                    "attribution": {},
                    "confidence": confidence,
                    "concurrent_scope_ids": concurrent,
                    "completed_at": completed_at,
                },
                expected_revision=stored.revision,
            )
            index.completed_at = completed_at
        return updated.model_copy(
            update={
                "baseline": observation.baseline,
                "current": observed.paths,
                "attribution": attribution,
            }
        )

    async def settle(
        self,
        workspace: Path,
        *,
        engagement_id: str,
        scope_kind: Literal["turn", "tool"],
        scope_id: str,
    ) -> None:
        """Close the scope's observation if it is still open.

        An open observation makes every overlapping one uncertain, so a scope
        that ended is closed even when its final snapshot cannot be taken.
        """

        identity = _observation_id(engagement_id, scope_kind, scope_id)
        async with self.store.database.session() as session:
            still_open = await session.scalar(
                select(WorkspaceProvenanceIndexRow.observation_id).where(
                    WorkspaceProvenanceIndexRow.observation_id == identity,
                    WorkspaceProvenanceIndexRow.completed_at.is_(None),
                )
            )
        if still_open is None:
            return
        try:
            await self.finish(
                workspace,
                engagement_id=engagement_id,
                scope_kind=scope_kind,
                scope_id=scope_id,
            )
        except Exception as exc:
            record_caught_exception(
                "executions",
                "automation.workspace_provenance.settle_failed",
                "An ended tool's workspace changes could not be captured; its observation is closed without them.",
                exc,
                stage="workspace-provenance",
            )
            await self.abandon([identity], "capture_failed")

    async def abandon(
        self,
        observation_ids: Sequence[str],
        reason: str,
        *,
        started_before: datetime | None = None,
    ) -> None:
        """Close observations whose changes can no longer be established.

        One that was observed again at or after ``started_before`` belongs to a
        live caller and stays open.
        """

        async with self.store.transaction(immediate=True) as transaction:
            session = transaction.session
            workspaces = await session.scalars(
                select(WorkspaceProvenanceIndexRow.workspace_key)
                .where(WorkspaceProvenanceIndexRow.observation_id.in_(observation_ids))
                .distinct()
            )
            for workspace in sorted(workspaces):
                await self._lock_workspace(session, workspace)
            indexes = await session.scalars(
                select(WorkspaceProvenanceIndexRow)
                .where(
                    WorkspaceProvenanceIndexRow.observation_id.in_(observation_ids),
                    WorkspaceProvenanceIndexRow.completed_at.is_(None),
                )
                .execution_options(populate_existing=True)
            )
            for index in list(indexes):
                if started_before is not None and (
                    _utc(index.started_at) >= started_before
                ):
                    continue
                stored = await self._stored_observation(session, index.observation_id)
                if stored is None or stored.status == "complete":
                    continue
                completed_at = utc_now()
                await transaction.update(
                    WorkspaceProvenanceObservation,
                    index.observation_id,
                    {
                        "status": "complete",
                        "supported": False,
                        "unsupported_reason": reason,
                        "confidence": "unsupported",
                        "completed_at": completed_at,
                    },
                    expected_revision=stored.revision,
                )
                index.completed_at = completed_at

    async def restart(
        self,
        workspace: Path,
        *,
        engagement_id: str,
        scope_kind: Literal["turn", "tool"],
        scope_id: str,
    ) -> None:
        """Observe a paused scope again, from the workspace as it is now."""

        identity = _observation_id(engagement_id, scope_kind, scope_id)
        async with self.store.database.session() as session:
            if await session.get(WorkspaceProvenanceIndexRow, identity) is None:
                return
        observed = await asyncio.to_thread(snapshot, workspace)
        workspace_id = workspace_key(engagement_id, observed.workspace_root)
        async with self.store.transaction(immediate=True) as transaction:
            session = transaction.session
            await self._lock_workspace(session, workspace_id)
            stored = await self._stored_observation(session, identity)
            index = await session.get(WorkspaceProvenanceIndexRow, identity)
            if stored is None or index is None:
                return
            baseline_id = await save_map(
                session, engagement_id, workspace_id, "paths", observed.paths
            )
            started_at = utc_now()
            await transaction.update(
                WorkspaceProvenanceObservation,
                identity,
                {
                    "workspace_root": observed.workspace_root,
                    "status": "active",
                    "supported": observed.supported,
                    "unsupported_reason": observed.reason,
                    "confidence": "exact" if observed.supported else "unsupported",
                    "baseline_snapshot_id": baseline_id,
                    "current_snapshot_id": None,
                    "attribution_snapshot_id": None,
                    "mutations": [],
                    "concurrent_scope_ids": [],
                    "started_at": started_at,
                    "completed_at": None,
                },
                expected_revision=stored.revision,
            )
            index.workspace_key = workspace_id
            index.started_at = started_at
            index.completed_at = None

    async def open_tool_observations(self) -> list[tuple[str, str]]:
        """Every tool observation still open, newest first, as (observation id, tool call id)."""

        async with self.store.database.session() as session:
            rows = await session.execute(
                select(
                    WorkspaceProvenanceIndexRow.observation_id,
                    WorkspaceProvenanceIndexRow.scope_id,
                )
                .join(
                    EntityRow,
                    EntityRow.id == WorkspaceProvenanceIndexRow.observation_id,
                )
                .where(
                    WorkspaceProvenanceIndexRow.completed_at.is_(None),
                    EntityRow.payload["scope_kind"].as_string() == "tool",
                )
                .order_by(WorkspaceProvenanceIndexRow.started_at.desc())
            )
            return [(observation_id, scope_id) for observation_id, scope_id in rows]

    @staticmethod
    def _classify(
        observation: WorkspaceProvenanceObservation,
        current: dict[str, dict[str, Any]],
        mutations: list[dict[str, Any]],
        confidence: str,
        owners: dict[tuple[str, str], WorkspaceProvenanceOwnerRow],
    ) -> dict[str, list[dict[str, Any]]]:
        result: dict[str, list[dict[str, Any]]] = {
            "owned": [],
            "other": [],
            "preexisting": [],
            "unknown": [],
            "uncertain": [],
        }
        current_mutations = {row["path"]: row for row in mutations}
        for path, state in sorted(current.items()):
            row = current_mutations.get(path)
            if row is not None:
                item = {"path": path, "actor_id": observation.actor_id, "state": state}
                result["uncertain" if confidence != "exact" else "owned"].append(item)
                continue
            owner = owners.get((path_key(path), state_key(state)))
            if owner is not None and owner.path == path:
                item = {"path": path, "actor_id": owner.actor_id, "state": state}
                if owner.confidence != "exact":
                    result["uncertain"].append(item)
                elif owner.actor_id == observation.actor_id:
                    result["owned"].append(item)
                else:
                    result["other"].append(item)
            elif observation.baseline.get(path) == state:
                result["preexisting"].append({"path": path, "state": state})
            else:
                result["unknown"].append({"path": path, "state": state})
        return result

    @staticmethod
    def _compact_attribution(
        attribution: dict[str, list[dict[str, Any]]],
    ) -> dict[str, dict[str, str]]:
        return {
            item["path"]: {
                "bucket": bucket,
                **({"actor_id": item["actor_id"]} if "actor_id" in item else {}),
            }
            for bucket, items in attribution.items()
            if bucket != "preexisting"
            for item in items
        }

    @staticmethod
    def _expand_attribution(
        current: dict[str, dict[str, Any]], labels: dict[str, dict[str, str]]
    ) -> dict[str, list[dict[str, Any]]]:
        result: dict[str, list[dict[str, Any]]] = {
            "owned": [],
            "other": [],
            "preexisting": [],
            "unknown": [],
            "uncertain": [],
        }
        if set(labels) - set(current):
            raise CorruptRecordError(
                "workspace attribution names a missing current path"
            )
        for path, state in sorted(current.items()):
            label = labels.get(path, {"bucket": "preexisting"})
            bucket = label.get("bucket")
            if bucket not in result:
                raise CorruptRecordError("workspace attribution has an invalid bucket")
            item: dict[str, Any] = {"path": path, "state": state}
            if actor_id := label.get("actor_id"):
                item["actor_id"] = actor_id
            result[bucket].append(item)
        return result

    @staticmethod
    def receipt(observation: WorkspaceProvenanceObservation) -> dict[str, Any]:
        return {
            "schema": PROVENANCE_SCHEMA,
            "observation_id": observation.id,
            "workspace_root": observation.workspace_root,
            "scope_kind": observation.scope_kind,
            "scope_id": observation.scope_id,
            "actor_id": observation.actor_id,
            "status": observation.status,
            "supported": observation.supported,
            "unsupported_reason": observation.unsupported_reason,
            "confidence": observation.confidence,
            "current_paths": sorted(observation.current),
            "mutations": observation.mutations,
            "attribution": observation.attribution,
            "concurrent_scope_ids": observation.concurrent_scope_ids,
        }


__all__ = [
    "PROVENANCE_SCHEMA",
    "SNAPSHOT_TIME_LIMIT_SECONDS",
    "WorkspaceProvenanceService",
    "actor_id_for",
    "snapshot",
]
