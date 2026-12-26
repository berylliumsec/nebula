"""Write-once values split out of chat records Core rewrites on every step.

Storage rewrites a whole entity on each update. A provider turn is updated
several times per routing step and its goal once per model call, yet the
largest parts of both are fixed when they are written: the turn's request
snapshot (model request, MCP catalogs, host and skill snapshots) and the
goal's attached skill instructions. Those values are kept in
``ChatSnapshotPart`` records instead, one per distinct value in a
conversation, and the owning row keeps a reference to each.

Readers that need a split-out value resolve it here. Rows written before the
split keep their values inline and resolve unchanged, and a value written
inline after the split takes precedence over its part.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping
from uuid import NAMESPACE_URL, uuid5

from .domain import ChatSnapshotPart
from .storage import CorruptRecordError, NebulaStore, NotFoundError, StoreTransaction

SNAPSHOT_PARTS_KEY = "snapshot_parts"
"""Request-snapshot entry mapping each split-out key to its part id."""

REQUEST_SNAPSHOT_PART_KEYS = (
    "model_request",
    "mcp_snapshot",
    "mcp_catalog_snapshot",
    "ssh_environment_snapshot",
    "skill_snapshots",
    "hook_snapshots",
    "citations",
    "reference_material",
)
"""Write-once request-snapshot keys that only turn resume reads back."""

HARNESS_REQUEST_SNAPSHOT_PART_KEYS = ("mcp_snapshot", "mcp_catalog_snapshot")
"""A harness turn's split-out keys: its MCP profile snapshots, the bulk of it.

Its other snapshot keys stay inline, where harness hooks and tool gateways
read them.
"""

REASONING_PARTS_KEY = "reasoning_parts"
"""Request-snapshot entry listing a turn's sealed reasoning, oldest first.

Each entry is ``{"part_id": ..., "chars": ...}``; the turn row keeps only the
thinking written since the last seal.
"""

SKILL_PART_KEY = "part_id"
"""Key of the part holding a goal skill snapshot's full content."""

SKILL_PART_FIELDS = ("instructions",)
"""Skill snapshot fields a goal keeps only in the part: the bulk of each."""

MIN_PART_BYTES = 1024
"""Smaller values stay inline: a lookup would cost more than it saves."""

ALWAYS_SPLIT_KEYS = frozenset({"reference_material"})
"""Keys split out at any size: project bundles carry turn rows but no parts."""

TOOLS_OWNERSHIP_KEY = "provider_tools_ownership_version"
"""Bounded compatibility projection retained beside split request parts."""


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    ).encode("utf-8")


def snapshot_part_id(session_id: str, sha256: str) -> str:
    """One conversation's id for a value, so repeated values share a record."""

    return str(uuid5(NAMESPACE_URL, f"nebula:chat-snapshot-part:{session_id}:{sha256}"))


def _part(encoded: bytes, *, engagement_id: str, session_id: str) -> ChatSnapshotPart:
    digest = hashlib.sha256(encoded).hexdigest()
    return ChatSnapshotPart(
        id=snapshot_part_id(session_id, digest),
        engagement_id=engagement_id,
        session_id=session_id,
        sha256=digest,
        value=json.loads(encoded),
    )


def snapshot_part(
    value: Any, *, engagement_id: str, session_id: str
) -> ChatSnapshotPart:
    """The part holding ``value`` in one conversation."""

    return _part(_canonical(value), engagement_id=engagement_id, session_id=session_id)


def split_request_snapshot(
    snapshot: Mapping[str, Any],
    *,
    engagement_id: str,
    session_id: str,
    keys: Iterable[str] = REQUEST_SNAPSHOT_PART_KEYS,
) -> tuple[dict[str, Any], list[ChatSnapshotPart]]:
    """Return ``snapshot`` with its large write-once values replaced by part ids.

    Only ``keys`` are split out. The parts must be stored with (or before)
    the row that references them.
    """

    compact = dict(snapshot)
    request = compact.get("model_request")
    if isinstance(request, Mapping) and request.get("core_tools_section") is not None:
        from .providers import InstructionSectionProvenance

        proof = InstructionSectionProvenance.model_validate(
            request["core_tools_section"]
        )
        compact[TOOLS_OWNERSHIP_KEY] = proof.version
    references = dict(compact.get(SNAPSHOT_PARTS_KEY) or {})
    parts: list[ChatSnapshotPart] = []
    for key in keys:
        if key not in compact:
            continue
        encoded = _canonical(compact[key])
        if len(encoded) < MIN_PART_BYTES and key not in ALWAYS_SPLIT_KEYS:
            continue
        part = _part(encoded, engagement_id=engagement_id, session_id=session_id)
        parts.append(part)
        references[key] = part.id
        del compact[key]
    if references:
        compact[SNAPSHOT_PARTS_KEY] = references
    return compact, parts


async def load_snapshot_part(
    store: NebulaStore, part_id: str, *, session_id: str
) -> Any:
    """The verified value of one of ``session_id``'s parts.

    A missing or altered part, or one stored for another conversation, is
    corruption: an owner only ever references parts of its own conversation.
    """

    try:
        part = await store.get(ChatSnapshotPart, part_id)
    except NotFoundError as exc:
        raise CorruptRecordError(f"chat snapshot part is missing: {part_id}") from exc
    if part.session_id != session_id:
        raise CorruptRecordError(
            f"chat snapshot part belongs to another conversation: {part_id}"
        )
    if hashlib.sha256(_canonical(part.value)).hexdigest() != part.sha256:
        raise CorruptRecordError(
            f"chat snapshot part failed its integrity check: {part_id}"
        )
    return part.value


async def resolve_request_snapshot(
    store: NebulaStore, snapshot: Mapping[str, Any], *, session_id: str
) -> dict[str, Any]:
    """A request snapshot of ``session_id``'s turn with split-out values read back."""

    resolved = {
        key: value for key, value in snapshot.items() if key != SNAPSHOT_PARTS_KEY
    }
    references = snapshot.get(SNAPSHOT_PARTS_KEY)
    if not isinstance(references, Mapping):
        return resolved
    for key, part_id in references.items():
        if key not in resolved:
            resolved[key] = await load_snapshot_part(
                store, str(part_id), session_id=session_id
            )
    return resolved


def split_skill_snapshots(
    snapshots: Iterable[Mapping[str, Any]], *, engagement_id: str, session_id: str
) -> tuple[list[dict[str, Any]], list[ChatSnapshotPart]]:
    """Return goal skill entries that keep everything but instructions inline.

    Each entry keeps the snapshot's identity, digest and resource list, which
    the goal panel and API show, plus the id of the part holding the whole
    snapshot. Entries must be full snapshots; resolve another conversation's
    entries before splitting them into this one.
    """

    entries: list[dict[str, Any]] = []
    parts: list[ChatSnapshotPart] = []
    for snapshot in snapshots:
        full = dict(snapshot)
        if "instructions" not in full:
            raise ValueError("a skill snapshot must be resolved before it is split")
        part = _part(
            _canonical(full), engagement_id=engagement_id, session_id=session_id
        )
        parts.append(part)
        entries.append(
            {
                **{
                    key: value
                    for key, value in full.items()
                    if key not in SKILL_PART_FIELDS
                },
                SKILL_PART_KEY: part.id,
            }
        )
    return entries, parts


async def resolve_skill_snapshots(
    store: NebulaStore, entries: Iterable[Mapping[str, Any]], *, session_id: str
) -> list[dict[str, Any]]:
    """Full skill snapshots for ``session_id``'s goal entries, split or inline."""

    resolved: list[dict[str, Any]] = []
    for entry in entries:
        part_id = entry.get(SKILL_PART_KEY)
        if "instructions" in entry or not isinstance(part_id, str):
            resolved.append(dict(entry))
            continue
        value = await load_snapshot_part(store, part_id, session_id=session_id)
        if not isinstance(value, dict):
            raise CorruptRecordError(f"skill snapshot part is not an object: {part_id}")
        resolved.append(value)
    return resolved


async def stage_snapshot_parts(
    transaction: StoreTransaction, parts: Iterable[ChatSnapshotPart]
) -> None:
    """Add each part not yet stored; a stored id already holds the same value."""

    for part in parts:
        (await transaction.add_absent(part))


__all__ = [
    "HARNESS_REQUEST_SNAPSHOT_PART_KEYS",
    "MIN_PART_BYTES",
    "REASONING_PARTS_KEY",
    "REQUEST_SNAPSHOT_PART_KEYS",
    "SKILL_PART_FIELDS",
    "SKILL_PART_KEY",
    "SNAPSHOT_PARTS_KEY",
    "load_snapshot_part",
    "resolve_request_snapshot",
    "resolve_skill_snapshots",
    "snapshot_part",
    "snapshot_part_id",
    "split_request_snapshot",
    "split_skill_snapshots",
    "stage_snapshot_parts",
]
