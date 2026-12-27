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

* A server selected for a Claude chat is normally sent in full. Claude Code
  compacts within a fixed window and cannot compact tool definitions, so
  servers whose definitions would take most of that window are offered
  through the same catalog (``attached_servers_on_demand``).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from .domain import McpServerProfile
from .mcp import mcp_tool_runtime_name, usable_mcp_tools
from .tool_catalog import DEFERRED_CORE_TOOLS, tool_directory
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


# The part of Claude Code's compaction window that selected MCP servers may
# fill with full tool definitions. The rest holds the system prompt, Nebula's
# own tools (about 35k tokens) and the conversation.
ATTACHED_TOOLS_WINDOW_SHARE = 0.25
# Tool-definition JSON measured about 3.5 characters per token; 3 errs on the
# side of deferring.
_DEFINITION_CHARS_PER_TOKEN = 3


def attached_servers_on_demand(
    profiles: Sequence[McpServerProfile],
    *,
    window_tokens: int,
    bypass_permissions: bool = False,
    allowed: Collection[str] | None = None,
) -> frozenset[str]:
    """Selected servers too large to send in full within ``window_tokens``.

    The smallest servers stay in full while they fit the budget together; the
    others go on demand whole, so an agent finds all of a server's tools in
    one place. ``allowed`` counts only the tools a subagent was given.
    """

    budget = window_tokens * ATTACHED_TOOLS_WINDOW_SHARE * _DEFINITION_CHARS_PER_TOKEN
    sizes = {
        profile.id: sum(
            len(tool.name)
            + len(tool.description)
            + len(json.dumps(tool.input_schema, ensure_ascii=False))
            for tool in usable_mcp_tools(profile, bypass_permissions=bypass_permissions)
            if allowed is None
            or mcp_tool_runtime_name(profile.id, tool.name) in allowed
        )
        for profile in profiles
    }
    deferred: set[str] = set()
    used = 0
    for server_id, size in sorted(sizes.items(), key=lambda item: (item[1], item[0])):
        used += size
        if used > budget:
            deferred.add(server_id)
    return frozenset(deferred)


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


def catalog_directory(deferred: Mapping[str, Any]) -> str:
    """``tool_catalog.search`` description text: the shared tool directory.

    It is the same directory provider chats get each turn; a large source is
    one line with its tool count, searched with its id.
    """

    if not deferred:
        return ""
    return (
        " Tools available on demand (load by name with tool_catalog.load, then "
        "call with tool_catalog.call; no search needed when the name fits; a "
        "source shown with only a tool_count is searched with its id as "
        "source): "
        + json.dumps(
            tool_directory(deferred, deferred),
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )


__all__ = [
    "ATTACHED_TOOLS_WINDOW_SHARE",
    "DEFERRED_CORE_TOOLS",
    "PINNED_RUNTIME_TOOLS",
    "RECEIPT_GUIDANCE",
    "attached_servers_on_demand",
    "catalog_directory",
    "core_tool_deferred",
    "model_facing_gateway_result",
    "receipt_tool_call_id",
    "runtime_tool_deferred",
]
