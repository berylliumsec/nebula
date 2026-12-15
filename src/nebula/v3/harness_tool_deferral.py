"""Keep harness tool context small: compact receipts and on-demand tools.

Harness sessions (Codex, Claude) reach Nebula through an MCP gateway. Two
things there cost context on every later request until the vendor compacts:

* A Nebula tool result is a ``nebula.tool-result/v2`` receipt. The stored
  receipt carries digests, filenames, timestamps and empty fields the model
  never acts on, and MCP results carried it twice: as text and again as
  ``structuredContent``, which Codex's code mode prints too. The model now
  gets ``compact_model_receipt``'s view once, as text, as provider chats do.
  The stored receipt is unchanged; event recording reads it by
  ``tool_call_id``.

* Every tool definition is sent with every request. Rarely used tools whose
  schemas are large (the application-model runtime tools and the research
  result query family) are offered through the on-demand catalog instead.
  A directory of their names and purposes rides on ``tool_catalog.search``'s
  description, which the vendor reads once per process, so the model knows
  they exist without searching and the cached prompt prefix stays stable.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from .tool_catalog import DEFERRED_CORE_TOOLS
from .tool_results import (
    TOOL_RESULT_SCHEMA,
    compact_model_receipt,
    serialize_model_result,
)

# Runtime (command-runtime) tools every turn may need. Other runtime tools,
# such as the application-model ``model.*`` family, are on demand.
PINNED_RUNTIME_TOOLS = frozenset({"run_command", "process_io"})

# Said once in the session instructions instead of in each tool description.
RECEIPT_GUIDANCE = (
    "Nebula tool results are nebula.tool-result/v2 receipts: use a command's "
    "redacted output_preview directly; a partial one shows only the head and "
    "tail, so read omitted lines with tool_output.read, and search stored "
    "output with tool_output.search instead of re-running a command. "
)


def runtime_tool_deferred(name: str) -> bool:
    """Whether a command-runtime tool is offered through the catalog."""

    return name not in PINNED_RUNTIME_TOOLS


def core_tool_deferred(name: str) -> bool:
    """Whether a sourceless core tool is offered through the catalog."""

    return name in DEFERRED_CORE_TOOLS


def model_facing_gateway_result(result: Any) -> Any:
    """The gateway result a harness model reads: a receipt, compact and once.

    Only results whose ``structuredContent`` is a v2 receipt change. Their
    text blocks are replaced by one compact rendering and the duplicate
    ``structuredContent`` is dropped (the gateway declares no output schema,
    so MCP does not require it). Other content blocks, such as images, stay.
    """

    if not isinstance(result, dict):
        return result
    structured = result.get("structuredContent")
    if (
        not isinstance(structured, dict)
        or structured.get("schema") != TOOL_RESULT_SCHEMA
    ):
        return result
    content = result.get("content")
    others = [
        block
        for block in (content if isinstance(content, list) else [])
        if not (isinstance(block, dict) and block.get("type") == "text")
    ]
    compact = compact_model_receipt(structured)
    text = serialize_model_result(compact) if isinstance(compact, dict) else compact
    trimmed = {
        key: value
        for key, value in result.items()
        if key not in {"content", "structuredContent"}
    }
    return {**trimmed, "content": [{"type": "text", "text": text}, *others]}


def receipt_tool_call_id(value: Any, *, depth: int = 0) -> str | None:
    """The ``tool_call_id`` of a (possibly compact) receipt in a vendor event.

    Vendors echo a gateway result in their tool events, sometimes as JSON
    text. A compact receipt does not validate as a full one, so callers load
    the stored receipt from this ID.
    """

    if depth > 6:
        return None
    if isinstance(value, str) and len(value) <= 64_000:
        try:
            value = json.loads(value)
        except (
            json.JSONDecodeError,
            TypeError,
        ):  # diagnostic-expected: untrusted text is not a receipt
            return None
    if isinstance(value, dict):
        call_id = value.get("tool_call_id")
        if value.get("schema") == TOOL_RESULT_SCHEMA and isinstance(call_id, str):
            return call_id
        items = list(value.values())
    elif isinstance(value, list):
        items = value
    else:
        return None
    for item in items:
        found = receipt_tool_call_id(item, depth=depth + 1)
        if found is not None:
            return found
    return None


def catalog_directory(deferred: Mapping[str, Any], *, purpose_chars: int = 120) -> str:
    """``tool_catalog.search`` description text naming every deferred tool."""

    if not deferred:
        return ""
    entries = []
    for name in sorted(deferred):
        description = " ".join(str(getattr(deferred[name], "description", "")).split())
        first = description.split(". ")[0].rstrip(".")
        if len(first) > purpose_chars:
            first = first[: purpose_chars - 1].rstrip() + "…"
        entries.append([name, first])
    return (
        " Tools available on demand (load by name with tool_catalog.load, then "
        "call with tool_catalog.call; no search needed when the name fits): "
        + json.dumps(entries, ensure_ascii=False, separators=(",", ":"))
    )


__all__ = [
    "DEFERRED_CORE_TOOLS",
    "PINNED_RUNTIME_TOOLS",
    "RECEIPT_GUIDANCE",
    "catalog_directory",
    "core_tool_deferred",
    "model_facing_gateway_result",
    "receipt_tool_call_id",
    "runtime_tool_deferred",
]
