"""Route every harness tool call through Core's gateway.

A harness profile with ``tool_routing="nebula"`` gives its sessions none of
the vendor's built-in tools. Built-in tools put raw output straight into the
model's context; gateway calls store it and return a receipt the model can
search with ``tool_output.search`` and ``tool_output.read``.

The choice is frozen on the session as ``harness_tool_routing`` and
resynchronized from the profile at each turn boundary, like the harness
permission mode.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from .domain import HarnessProfile, HarnessSession, HarnessTurn
from .storage import NotFoundError

if TYPE_CHECKING:
    from .harnesses import HarnessRuntimeService


ROUTED_INSTRUCTIONS = (
    "Nebula routes every tool call in this session through its tools; your built-in tools are off. "
    "Project operations, including shell commands and file edits, use the supplied Nebula tools (run_command for commands); their project root is cwd '.'. "
    "A read-only sandbox or approval setting your harness reports applies only to its built-in tools: run_command can write to the project, so make requested changes with it. "
    "Results come back as receipts with the raw output stored: search or read it with tool_output.search and tool_output.read instead of re-running a command to see more. "
    "If a built-in tool is refused, do not retry it or ask the operator to enable it; use the matching Nebula tool. A refusal may not say why. "
)

# Appended to Claude's refusal of a built-in tool, which the model reads.
NATIVE_DENIAL_HINT = (
    "; use the matching Nebula tool instead "
    "(nebula__run_command for shell commands and file edits)"
)


def nebula_routed_session(session: HarnessSession) -> bool:
    """Whether this session's tool calls all go through Core's gateway."""

    return session.metadata.get("harness_tool_routing") == "nebula"


async def _profile_tool_routing(
    runtime: HarnessRuntimeService, session: HarnessSession
) -> Literal["native", "nebula"] | None:
    if session.metadata.get("analysis_only") is True:
        return None
    try:
        profile = await runtime.store.get(HarnessProfile, session.harness_profile_id)
    except NotFoundError:
        # diagnostic-expected: a deleted profile fails later with its own error.
        return None
    return profile.tool_routing


async def sync_tool_routing(
    runtime: HarnessRuntimeService, session: HarnessSession, turn: HarnessTurn
) -> HarnessSession:
    """Apply the profile's current routing before the turn's process opens.

    Vendor tool configuration is fixed when the process opens, so a changed
    choice discards the open connection and its cached gateway components.
    """

    routing = await _profile_tool_routing(runtime, session)
    if (
        routing is None
        or session.metadata.get("harness_tool_routing", "native") == routing
    ):
        return session
    existing = runtime._connections.get(session.id)
    if existing is not None:
        await runtime._discard_connection(
            session.id, existing, reason="harness_tool_routing_changed"
        )
    runtime._gateway_oci_components.pop(session.id, None)
    runtime._gateway_core_components.pop(turn.id, None)
    return await runtime.store.update(
        HarnessSession,
        session.id,
        {"metadata": {**session.metadata, "harness_tool_routing": routing}},
        expected_revision=session.revision,
    )
