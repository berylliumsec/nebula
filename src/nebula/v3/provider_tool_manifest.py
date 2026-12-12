"""Core-owned, revisioned tool knowledge for provider chats.

Native declarations are the complete representation of native tools. The
instructions carry one managed section: a directory of every deferred tool,
loaded or not, so loading a schema never changes the request's leading bytes
and the provider's prompt cache keeps the conversation behind them. A loaded
definition appears once per request: in the replayed ``tool_catalog.load``
result that introduced it this turn, or else (schemas retained from earlier
turns, preloads, results cleared or folded away) in a Core-owned block on the
operator's message (``with_loaded_tools``). Both are rebuilt from the durable
manifest, never from summarizable history. Discovery and ranking never
establish schema presence. This module does not participate in native-harness
loaded-tool tracking or context delivery.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Literal

from pydantic import ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .database import EntityRow, ProviderToolManifestRow
from .domain import ChatBackend, ChatSession, NebulaModel, utc_now
from .providers import (
    InstructionSectionProvenance,
    MessageBlockProvenance,
    ModelMessage,
    ModelRequest,
    ModelToolResult,
    ToolDefinition,
)
from .storage import ConflictError, CorruptRecordError, StoreTransaction
from .tool_catalog import directory_purpose
from .tools import ToolSpec

MANIFEST_KEY = "provider_tool_manifest"
SECTION_START = "\n\nBEGIN NEBULA MANAGED TOOLS (JSON DATA)\n"
SECTION_END = "\nEND NEBULA MANAGED TOOLS"
HINTS_START = "\n\nTool relevance hints (ranking only; no schemas): "
LOADED_START = "\n\nLOADED NEBULA TOOL DEFINITIONS (Core-managed JSON data; call through tool_catalog.call)\n"
_LOADED_NOTE = "Loaded. Call through tool_catalog.call."
DIRECTORY_PURPOSE_CHARS = 120


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def definition_digest(
    *,
    name: str,
    source_id: str | None,
    description: str,
    input_schema: Mapping[str, Any],
    strict: bool = True,
) -> str:
    """Hash the complete model-facing definition, including every constraint."""

    return hashlib.sha256(
        canonical_json(
            {
                "name": name,
                "source_id": source_id,
                "description": description,
                "input_schema": input_schema,
                "strict": strict,
            }
        ).encode("utf-8")
    ).hexdigest()


def spec_digest(spec: ToolSpec) -> str:
    return definition_digest(
        name=spec.name,
        source_id=spec.source_id,
        description=spec.description,
        input_schema=spec.input_schema,
    )


class ToolKnowledge(NebulaModel):
    # ToolSpec and ToolDefinition preserve model-facing text verbatim. The
    # general domain model's string trimming must not change these bytes.
    model_config = ConfigDict(str_strip_whitespace=False)

    name: str
    source_id: str | None = None
    description: str
    input_schema: dict[str, Any]
    strict: bool = True
    definition_digest: str
    representation: Literal["native", "deferred"]
    schema_present: bool = False
    introduction_reason: str

    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=self.name,
            description=self.description,
            input_schema=self.input_schema,
            strict=self.strict,
        )


class ToolManifest(NebulaModel):
    session_id: str
    project_id: str
    revision: int = Field(default=0, ge=0)
    definitions: list[ToolKnowledge] = Field(default_factory=list)

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            canonical_json(
                [item.model_dump(mode="json") for item in self.definitions]
            ).encode("utf-8")
        ).hexdigest()

    def reference(self) -> dict[str, Any]:
        return {"revision": self.revision, "digest": self.digest}

    @property
    def present_digests(self) -> dict[str, str]:
        return {
            item.name: item.definition_digest
            for item in self.definitions
            if item.schema_present
        }


def reconcile(
    previous: ToolManifest,
    specs: Mapping[str, ToolSpec],
    *,
    native: Sequence[ToolDefinition],
    deferred: Iterable[str],
    introduce: Iterable[str] = (),
    reason: str = "preload",
    forget_deferred_schemas: bool = False,
) -> ToolManifest:
    """A full, eligible selection replaces active state; identical state is a no-op.

    Updated loaded definitions remain present with the new complete definition.
    Removing a tool removes its active definition; historical revisions and calls
    remain immutable. A re-enabled deferred tool must be loaded again.
    """

    deferred_names, introduced = set(deferred), set(introduce)
    # Only fresh on-demand turns opt in. Resume and request-loop reconciliation
    # retain exactly the loaded definitions of their current turn.
    before = {
        item.name: (
            item.model_copy(update={"schema_present": False})
            if forget_deferred_schemas and item.name in deferred_names
            else item
        )
        for item in previous.definitions
    }
    declared = {item.name: item for item in native}
    definitions: list[ToolKnowledge] = []
    for name in sorted(specs):
        spec = specs[name]
        if name not in declared and name not in deferred_names:
            continue
        definition = declared.get(name) or ToolDefinition(
            name=name,
            description=spec.description,
            input_schema=spec.input_schema,
        )
        digest = definition_digest(
            name=name,
            source_id=spec.source_id,
            description=definition.description,
            input_schema=definition.input_schema,
            strict=definition.strict,
        )
        prior = before.get(name)
        same = prior is not None and prior.definition_digest == digest
        present = (
            name in declared
            or name in introduced
            or bool(prior and prior.schema_present)
        )
        introduction = (
            prior.introduction_reason
            if prior is not None and same and prior.schema_present
            else "definition_update"
            if prior and prior.schema_present
            else "native_selection"
            if name in declared
            else reason
            if name in introduced
            else "discoverable"
        )
        definitions.append(
            ToolKnowledge(
                name=name,
                source_id=spec.source_id,
                description=definition.description,
                input_schema=definition.input_schema,
                strict=definition.strict,
                definition_digest=digest,
                representation="native" if name in declared else "deferred",
                schema_present=present,
                introduction_reason=introduction,
            )
        )
    candidate = previous.model_copy(update={"definitions": definitions}, deep=True)
    if candidate.digest != previous.digest or previous.revision == 0:
        candidate.revision = previous.revision + 1
    return candidate


def absent_candidates(
    deferred: Mapping[str, ToolSpec], manifest: ToolManifest
) -> dict[str, ToolSpec]:
    present = manifest.present_digests
    return {
        name: spec
        for name, spec in deferred.items()
        if present.get(name) != spec_digest(spec)
    }


def successful_load_names(history: Iterable[Mapping[str, Any]]) -> set[str]:
    """Only durable successful load results establish historical membership."""

    names: set[str] = set()
    for entry in history:
        if (
            entry.get("name") != "tool_catalog.load"
            or entry.get("status") != "complete"
        ):
            continue
        facts = entry.get("provider_tool_loaded")
        if isinstance(facts, Mapping):
            names.update(
                name
                for name, digest in facts.items()
                if isinstance(name, str)
                and isinstance(digest, str)
                and len(digest) == 64
                and all(char in "0123456789abcdef" for char in digest)
            )
        output = entry.get("provider_result")
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except json.JSONDecodeError:
                # diagnostic-expected: unparseable historical output is not proof of a successful tool load.
                continue
        if not isinstance(output, Mapping) or not isinstance(
            output.get("loaded"), list
        ):
            continue
        for item in output["loaded"]:
            if (
                isinstance(item, Mapping)
                and isinstance(item.get("name"), str)
                and isinstance(item.get("input_schema"), Mapping)
                and isinstance(item.get("description"), str)
            ):
                names.add(item["name"])
    return names


def catalog_load_receipt(
    output: Mapping[str, Any],
    manifest: ToolManifest,
) -> tuple[dict[str, Any], dict[str, str]] | None:
    """Record validated raw load success before ordinary result bounding.

    Full definitions already have a durable owner, even while discoverable.
    The turn records successful names/digests; its next request introduces them
    atomically from that owner. Requested names alone never establish success.
    """

    loaded = output.get("loaded")
    if not isinstance(loaded, list) or not loaded:
        return None
    definitions = {item.name: item for item in manifest.definitions}
    facts: dict[str, str] = {}
    already: list[str] = []
    for item in loaded:
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
            return None
        definition = definitions.get(item["name"])
        if (
            definition is None
            or item.get("description") != definition.description
            or item.get("input_schema") != definition.input_schema
        ):
            return None
        if definition.schema_present:
            # The request already shows this exact definition. Replaying it
            # again here would move it out of the operator's message and
            # rewrite the cached request from there.
            if definition.name not in already:
                already.append(definition.name)
            continue
        facts[definition.name] = definition.definition_digest
    return {
        "loaded": [
            *(
                {"name": name, "definition_digest": digest}
                for name, digest in facts.items()
            ),
            *({"name": name, "already_loaded": True} for name in already),
        ],
        "note": _LOADED_NOTE,
    }, facts


def legacy_present_names(
    snapshot: Mapping[str, Any],
    history: Iterable[Mapping[str, Any]],
) -> set[str]:
    """Initialize old sessions from durable selection and successful-load facts.

    The caller intersects these with current eligible definitions and introduces
    those full current definitions before the new request. Descriptions in old
    prose, suggestions, inferred names, failed loads and direct calls alone are
    deliberately insufficient evidence.
    """

    receipt = snapshot.get("tool_catalog") or snapshot.get("tool_suggestions") or {}
    deferred = set(receipt.get("deferred", []))
    selected = set(snapshot.get("available_tool_names", [])) - deferred
    preloaded = set(receipt.get("preloaded", [])) & deferred
    return selected | preloaded | successful_load_names(history)


def render_tools(manifest: ToolManifest) -> str:
    """The instructions' deterministic directory of every deferred tool.

    It lists loaded and absent tools alike and holds no schema, so it changes
    only when the eligible deferred tools or their descriptions change, never
    when a schema is loaded or forgotten. Native schemas stay native.
    """

    deferred = [
        item for item in manifest.definitions if item.representation == "deferred"
    ]
    if not deferred:
        return ""
    # One group per source instead of a source on every entry; each group
    # maps a tool's exact name to its short purpose. Groups and names are
    # sorted, so the same manifest always renders the same bytes.
    grouped: dict[str | None, dict[str, str]] = {}
    for item in deferred:
        grouped.setdefault(item.source_id, {})[item.name] = directory_purpose(
            item.description, DIRECTORY_PURPOSE_CHARS
        )
    directory = [
        {"source": source, "tools": grouped[source]}
        for source in sorted(
            grouped, key=lambda value: (value is not None, value or "")
        )
    ]
    return (
        SECTION_START
        + canonical_json(
            {
                "catalog": "Use tool_catalog.search to find tools, tool_catalog.load to load a schema, and tool_catalog.call to call a loaded tool. Loading grants no execution permission. Loaded definitions appear in tool_catalog.load results and in the LOADED NEBULA TOOL DEFINITIONS block on the operator's message. deferred groups the tools by source; tools maps each exact tool name to its short purpose.",
                "deferred": directory,
            }
        )
        + SECTION_END
    )


def _loaded_entry(item: ToolKnowledge) -> dict[str, Any]:
    return {
        "name": item.name,
        "source": item.source_id,
        "description": item.description,
        "input_schema": item.input_schema,
    }


def loaded_definitions(manifest: ToolManifest) -> list[ToolKnowledge]:
    return [
        item
        for item in manifest.definitions
        if item.representation == "deferred" and item.schema_present
    ]


def render_loaded(manifest: ToolManifest, *, exclude: Iterable[str] = ()) -> str:
    """The loaded deferred definitions the request carries outside load results."""

    skipped = set(exclude)
    loaded = [
        _loaded_entry(item)
        for item in loaded_definitions(manifest)
        if item.name not in skipped
    ]
    if not loaded:
        return ""
    return LOADED_START + canonical_json(loaded)


def covered_by_load_results(
    tool_results: Iterable[ModelToolResult], manifest: ToolManifest
) -> set[str]:
    """Loaded names whose current complete definition a replayed load result shows."""

    current = {item.name: item for item in loaded_definitions(manifest)}
    covered: set[str] = set()
    for result in tool_results:
        if (
            result.name != "tool_catalog.load"
            or result.is_error
            or not isinstance(result.output, dict)
            or not isinstance(result.output.get("loaded"), list)
        ):
            continue
        for item in result.output["loaded"]:
            if not isinstance(item, Mapping):
                continue
            definition = current.get(item.get("name"))  # type: ignore[arg-type]
            if (
                definition is not None
                and item.get("description") == definition.description
                and item.get("input_schema") == definition.input_schema
            ):
                covered.add(definition.name)
    return covered


def render_hints(receipt: Mapping[str, Any], manifest: ToolManifest) -> str:
    absent = {item.name for item in manifest.definitions if not item.schema_present}
    suggested = sorted(set(receipt.get("suggested", [])) & absent)
    source_hints = list(
        dict.fromkeys(str(item) for item in receipt.get("source_hints", []))
    )
    sources = [
        {key: item[key] for key in ("id", "name", "description") if item.get(key)}
        for item in receipt.get("sources", [])
        if isinstance(item, Mapping)
    ]
    if not suggested and not source_hints and not sources:
        return ""
    return HINTS_START + canonical_json(
        {
            "suggested_not_loaded": suggested,
            "source_hints": source_hints,
            "source_context": sources,
        }
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _owned_parts(request: ModelRequest) -> tuple[str, str]:
    """Remove only a proved Core range, preserving every surrounding byte."""

    instructions = request.instructions or ""
    proof = request.core_tools_section
    if proof is None:
        if any(
            name in request.metadata
            for name in (
                "provider_tool_manifest_revision",
                "provider_tool_manifest_digest",
            )
        ):
            raise CorruptRecordError(
                "saved provider instructions lack ownership proof; rebuild from their authoritative base"
            )
        return instructions, ""
    size = proof.end - proof.start
    if size == 0:
        # An explicit fresh base owns no text, including lookalike markers.
        return instructions, ""
    if (
        len(instructions) == proof.instructions_length
        and _sha256(instructions) == proof.instructions_sha256
    ):
        start = proof.start
        end = proof.end
        if _sha256(instructions[start:end]) != proof.sha256:
            raise CorruptRecordError("owned provider instruction digest differs")
    else:
        candidates: set[int] = set()
        # Delimiters accelerate lookup, never establish ownership. Each
        # candidate must match the persisted exact Core-owned fragment hash.
        for prefix in (SECTION_START, HINTS_START):
            offset = 0
            while (offset := instructions.find(prefix, offset)) >= 0:
                if _sha256(instructions[offset : offset + size]) == proof.sha256:
                    candidates.add(offset)
                offset += len(prefix)
        original_windows = {
            offset
            for offset in candidates
            if offset >= proof.start
            and _sha256(
                instructions[
                    offset - proof.start : offset
                    - proof.start
                    + proof.instructions_length
                ]
            )
            == proof.instructions_sha256
        }
        # Prepend/append copies preserve the original instruction window. This
        # disambiguates a genuine operator quote of the exact rendered section.
        if len(original_windows) != 1:
            raise CorruptRecordError(
                "owned provider instructions changed or became ambiguous; rebuild from their authoritative base"
            )
        start = original_windows.pop()
        end = start + size
    return instructions[:start] + instructions[end:], instructions[start:end]


def tools_instruction_base(request: ModelRequest) -> str:
    return _owned_parts(request)[0]


def _with_owned_section(request: ModelRequest, base: str, section: str) -> ModelRequest:
    instructions = base + section
    return request.model_copy(
        update={
            "instructions": instructions,
            "core_tools_section": InstructionSectionProvenance(
                start=len(base),
                end=len(instructions),
                sha256=_sha256(section),
                instructions_length=len(instructions),
                instructions_sha256=_sha256(instructions),
            ),
        }
    )


def reset_tools_instruction_base(
    request: ModelRequest, authoritative_base: str
) -> ModelRequest:
    """A named Core reconstruction supplies a fresh base; it strips no text."""

    return _with_owned_section(request, authoritative_base, "")


def map_tools_instruction_base(
    request: ModelRequest, transform: Callable[[str], str]
) -> ModelRequest:
    """Update known surrounding instructions without invalidating ownership."""

    base, section = _owned_parts(request)
    return _with_owned_section(request, transform(base), section)


def initialize_tools_instruction_base(
    request: ModelRequest,
    manifest: ToolManifest,
    *,
    receipt: Mapping[str, Any] | None = None,
) -> ModelRequest:
    """Validate resume proof or initialize only a known unrendered legacy base.

    A pre-feature request has no renderer reference. A referenced old renderer
    that produced no text also needs no deletion. Nonempty old output without
    proof has no safe textual migration, even if an operator quote looks valid.
    """

    if request.core_tools_section is not None:
        _owned_parts(request)
        return request
    revision = request.metadata.get("provider_tool_manifest_revision")
    digest = request.metadata.get("provider_tool_manifest_digest")
    if revision is None and digest is None:
        return reset_tools_instruction_base(request, request.instructions or "")
    if (
        revision == str(manifest.revision)
        and digest == manifest.digest
        and not (render_tools(manifest) + render_hints(receipt or {}, manifest))
    ):
        return reset_tools_instruction_base(request, request.instructions or "")
    raise CorruptRecordError(
        "saved provider instructions lack ownership proof and an authoritative raw base; start a new response while keeping saved tool receipts"
    )


def apply_tools_context(request: ModelRequest, manifest: ToolManifest) -> ModelRequest:
    """Shared by prepare, routing, synthesis, resume and recovery.

    The owned section holds the manifest alone. The turn's relevance hints are
    ranked from the operator's latest words, so they ride on that message
    (``with_tool_hints``): in the instructions they changed the request's
    early bytes every turn and the provider's prompt cache missed for the
    whole conversation behind them.
    """

    owned = _with_owned_section(
        request, tools_instruction_base(request), render_tools(manifest)
    )
    return owned.model_copy(
        update={
            "metadata": {
                **request.metadata,
                "provider_tool_manifest_revision": str(manifest.revision),
                "provider_tool_manifest_digest": manifest.digest,
            },
        }
    )


def with_tool_hints(
    request: ModelRequest, receipt: Mapping[str, Any] | None, manifest: ToolManifest
) -> ModelRequest:
    """``request`` with the turn's tool relevance hints on the operator's message.

    Applied once when the turn is prepared and saved with its request, so every
    step and a resumed turn send the same bytes. A request without an operator
    message is returned unchanged.
    """

    hints = render_hints(receipt or {}, manifest)
    if not hints:
        return request
    messages = list(request.messages)
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.role != "user":
            continue
        content: str | list[dict[str, Any]]
        if isinstance(message.content, str):
            content = message.content + hints
        else:
            content = [*message.content, {"type": "text", "text": hints.lstrip()}]
        messages[index] = message.model_copy(update={"content": content})
        return request.model_copy(update={"messages": messages})
    return request


def managed_load_result(
    result: ModelToolResult, manifest: ToolManifest
) -> ModelToolResult:
    """A replayed load result showing the manifest's current complete definitions.

    The result sits at its own place in the turn's history, so the schema it
    introduces arrives after the cached prefix instead of rewriting the
    instructions. The stored receipt names the tools; the definitions come
    from the durable manifest. ``with_loaded_tools`` then omits them from the
    operator's message, so the request still holds one copy.
    """

    if (
        result.name != "tool_catalog.load"
        or result.is_error
        or not isinstance(result.output, dict)
    ):
        return result
    loaded = result.output.get("loaded")
    if not isinstance(loaded, list):
        return result
    present = {item.name: item for item in loaded_definitions(manifest)}
    names: dict[str, bool] = {}
    for item in loaded:
        if isinstance(item, dict):
            name = item.get("name")
            if not isinstance(name, str):
                return result
            names[name] = names.get(name, False) or item.get("already_loaded") is True
    if not names or any(name not in present for name in names):
        return result
    return result.model_copy(
        update={
            "output": {
                "loaded": [
                    {"name": name, "already_loaded": True}
                    if already
                    else {
                        "name": name,
                        "description": present[name].description,
                        "input_schema": present[name].input_schema,
                    }
                    for name, already in names.items()
                ],
                "note": _LOADED_NOTE,
            }
        }
    )


def _owned_block_range(text: str, proof: MessageBlockProvenance) -> int | None:
    """Where the exact block Core recorded starts in ``text``, if it is there.

    Text added after the block (a turn checkpoint, completion feedback) does
    not hide it. The marker only narrows the search; the recorded hash and
    length decide.
    """

    marker = LOADED_START.strip()
    lead = len(LOADED_START) - len(LOADED_START.lstrip())
    offset = 0
    while (found := text.find(marker, offset)) >= 0:
        for begin in (found - lead, found):
            if (
                begin >= 0
                and _sha256(text[begin : begin + proof.length]) == proof.sha256
            ):
                return begin
        offset = found + len(marker)
    return None


def strip_loaded_tools(request: ModelRequest) -> ModelRequest:
    """``request`` without the block Core proved it added, wherever it now sits."""

    proof = request.core_loaded_tools
    if proof is None:
        return request
    cleared = request.model_copy(update={"core_loaded_tools": None})
    messages = list(request.messages)
    if proof.message_index >= len(messages):
        return cleared
    message = messages[proof.message_index]
    content = message.content
    if message.role != "user":
        return cleared
    remaining: str | list[dict[str, Any]]
    if isinstance(content, str):
        begin = _owned_block_range(content, proof)
        if begin is None:
            return cleared
        remaining = content[:begin] + content[begin + proof.length :]
        empty = not remaining.strip()
    else:
        index = next(
            (
                position
                for position, part in enumerate(content)
                if isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
                and len(part["text"]) == proof.length
                and _sha256(part["text"]) == proof.sha256
            ),
            None,
        )
        if index is None:
            return cleared
        remaining = [*content[:index], *content[index + 1 :]]
        empty = not remaining
    if proof.whole_message and empty:
        del messages[proof.message_index]
    else:
        messages[proof.message_index] = message.model_copy(
            update={"content": remaining}
        )
    return cleared.model_copy(update={"messages": messages})


def with_loaded_tools(request: ModelRequest, manifest: ToolManifest) -> ModelRequest:
    """``request`` carrying each loaded deferred definition exactly once.

    A definition a replayed load result already shows stays there; the rest
    (schemas retained from earlier turns, preloads, loads whose results were
    cleared or folded into the checkpoint) ride on the operator's message,
    after which only that message and what follows it change. The block is
    recomputed from the manifest on every application and replaces the one
    Core appended before, so applying this again changes nothing.
    """

    request = strip_loaded_tools(request)
    block = render_loaded(
        manifest, exclude=covered_by_load_results(request.tool_results, manifest)
    )
    if not block:
        return request
    messages = list(request.messages)
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.role != "user":
            continue
        if isinstance(message.content, str):
            content: str | list[dict[str, Any]] = message.content + block
            added = block
        else:
            added = block.lstrip()
            content = [*message.content, {"type": "text", "text": added}]
        messages[index] = message.model_copy(update={"content": content})
        return request.model_copy(
            update={
                "messages": messages,
                "core_loaded_tools": MessageBlockProvenance(
                    message_index=index, sha256=_sha256(added), length=len(added)
                ),
            }
        )
    added = block.lstrip()
    messages.append(ModelMessage(role="user", content=added))
    return request.model_copy(
        update={
            "messages": messages,
            "core_loaded_tools": MessageBlockProvenance(
                message_index=len(messages) - 1,
                sha256=_sha256(added),
                length=len(added),
                whole_message=True,
            ),
        }
    )


async def read_manifest(
    session: AsyncSession,
    *,
    project_id: str,
    session_id: str,
    revision: int | None = None,
) -> ToolManifest:
    statement = select(ProviderToolManifestRow).where(
        ProviderToolManifestRow.project_id == project_id,
        ProviderToolManifestRow.session_id == session_id,
    )
    statement = (
        statement.where(ProviderToolManifestRow.revision == revision)
        if revision is not None
        else statement.order_by(ProviderToolManifestRow.revision.desc()).limit(1)
    )
    row = await session.scalar(statement)
    if row is None:
        if revision not in (None, 0):
            raise CorruptRecordError("provider tool manifest revision is missing")
        return ToolManifest(project_id=project_id, session_id=session_id)
    manifest = ToolManifest(
        project_id=row.project_id,
        session_id=row.session_id,
        revision=row.revision,
        definitions=[ToolKnowledge.model_validate(item) for item in row.definitions],
    )
    if manifest.digest != row.digest:
        raise CorruptRecordError("provider tool manifest digest does not match")
    return manifest


async def stage_manifest(
    transaction: StoreTransaction,
    owner: ChatSession,
    candidate: ToolManifest,
) -> ToolManifest:
    """Append once under the session lock, in the request's own transaction."""

    if owner.backend != ChatBackend.PROVIDER:
        raise ValueError("native harnesses do not use provider tool manifests")
    if owner.id != candidate.session_id or owner.engagement_id != candidate.project_id:
        raise ValueError("provider tool manifest owner differs")
    await transaction.session.flush()
    # SQLite's caller uses BEGIN IMMEDIATE. PostgreSQL serializes writers for
    # this session without preventing unrelated sessions from making progress.
    locked = await transaction.session.scalar(
        select(EntityRow)
        .where(
            EntityRow.id == owner.id,
            EntityRow.kind == ChatSession.entity_kind,
            EntityRow.engagement_id == owner.engagement_id,
        )
        .with_for_update()
    )
    if locked is None:
        raise ConflictError("provider tool manifest session is missing")
    current = await read_manifest(
        transaction.session, project_id=owner.engagement_id, session_id=owner.id
    )
    if current.digest == candidate.digest and current.revision:
        return current
    if candidate.revision != current.revision + 1:
        raise ConflictError(
            "provider tool knowledge changed before the request was saved"
        )
    transaction.session.add(
        ProviderToolManifestRow(
            session_id=owner.id,
            project_id=owner.engagement_id,
            revision=candidate.revision,
            definitions=[
                item.model_dump(mode="json") for item in candidate.definitions
            ],
            digest=candidate.digest,
            created_at=utc_now(),
        )
    )
    await transaction.session.flush()
    return candidate
